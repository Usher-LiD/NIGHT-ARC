/* V13D1: in-process 25ms RX-only fast guard; no VDIN IOCTL in worker.
 * Worker and native state machine share ONE exclusive USER_MUTE owner.
 * Only main thread tears down or rearms VDIN/KMS; worker never does.
 */
#define V13D1_FAST_INTERVAL_MS 25U
static struct {
    pthread_t worker;
    pthread_mutex_t lock;
    atomic_int active;
    atomic_int armed;
    atomic_int fast_failure;
    int held;
    unsigned long samples, schedule_gaps, triggers;
    double last_trigger;
} v13d1_guard={.lock=PTHREAD_MUTEX_INITIALIZER};
static int v13d1_mute(int on,const char *by){
    int rc=0;
    pthread_mutex_lock(&v13d1_guard.lock);
    if(on && !v13d1_guard.held){
        rc=v13c1_mute(1);
        if(rc==0){
            v13d1_guard.held=1;
            printf("V13D1_MUTE_OWNER_ACQUIRED=1 BY=%s UP_SEC=%.3f\n",by,v13d1_now_sec());
        }
    }else if(!on && v13d1_guard.held){
        rc=v13c1_mute(0);
        if(rc==0){
            v13d1_guard.held=0;
            printf("V13D1_MUTE_OWNER_RELEASED=1 BY=%s UP_SEC=%.3f\n",by,v13d1_now_sec());
        }
    }
    pthread_mutex_unlock(&v13d1_guard.lock);
    return rc;
}
static int v13d1_mute_held(void){
    pthread_mutex_lock(&v13d1_guard.lock);
    int held=v13d1_guard.held;
    pthread_mutex_unlock(&v13d1_guard.lock);
    return held;
}
/* Serialize DISARM with the worker's last-minute mute acquisition.
 * A worker that sampled an old armed state must not acquire mute after the
 * native main thread has transitioned into its final, no-rearm hold. */
static void v13d1_arm(int enable){
    pthread_mutex_lock(&v13d1_guard.lock);
    atomic_store(&v13d1_guard.armed,enable?1:0);
    pthread_mutex_unlock(&v13d1_guard.lock);
    printf("V13D1_FAST_ARM=%d UP_SEC=%.3f\n",enable?1:0,v13d1_now_sec());
}
/* Return 1 when disarmed (benign skip), 0 on acquisition, -1 on error.
 * This must run under the same lock as v13d1_arm() to close the check/write
 * race that otherwise survives a final-hold disarm. */
static int v13d1_fast_claim(void){
    pthread_mutex_lock(&v13d1_guard.lock);
    if(!atomic_load(&v13d1_guard.armed) ||
       !atomic_load(&v13d1_guard.active) || stop_requested){
        pthread_mutex_unlock(&v13d1_guard.lock);
        return 1;
    }
    atomic_store(&v13d1_guard.armed,0);
    int rc=0;
    if(!v13d1_guard.held){
        rc=v13c1_mute(1);
        if(rc==0){
            v13d1_guard.held=1;
            printf("V13D1_MUTE_OWNER_ACQUIRED=1 BY=FAST_PHY UP_SEC=%.3f\n",
                   v13d1_now_sec());
        }
    }
    pthread_mutex_unlock(&v13d1_guard.lock);
    return rc==0?0:-1;
}
static void *v13d1_fast_worker(void *unused){
    (void)unused;
    struct v13d1_phy_policy policy={0};
    struct timespec next={0};
    clock_gettime(CLOCK_MONOTONIC,&next);
    uint64_t last_ms=0;
    while(atomic_load(&v13d1_guard.active) && !stop_requested){
        next.tv_nsec+=V13D1_FAST_INTERVAL_MS*1000000L;
        if(next.tv_nsec>=1000000000L){next.tv_sec++;next.tv_nsec-=1000000000L;}
        while(clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&next,NULL)==EINTR &&
              atomic_load(&v13d1_guard.active) && !stop_requested){}
        struct timespec now={0};clock_gettime(CLOCK_MONOTONIC,&now);
        uint64_t ms=(uint64_t)now.tv_sec*1000U+(uint64_t)now.tv_nsec/1000000U;
        if(!atomic_load(&v13d1_guard.armed)){
            v13d1_phy_reset(&policy);last_ms=ms;continue;
        }
        if(last_ms && ms>last_ms+V13D1_PHY_MAX_GAP_MS){
            v13d1_guard.schedule_gaps++;
            printf("V13D1_FAST_SCHED_GAP=1 MS=%llu UP_SEC=%.3f\n",
                (unsigned long long)(ms-last_ms),v13d1_now_sec());
        }
        last_ms=ms;
        unsigned a=0,b=0;
        int ok_a=v13d1_hwinfo_read(&a);
        int ok_b=v13d1_hwinfo_read(&b);
        int valid=ok_a && ok_b && a==b;
        int open=valid && (a&0x0fU) && ((a>>4)&0x0fU);
        int phy_ok=valid && ((a&0x10000U)!=0U);
        v13d1_guard.samples++;
        if(v13d1_phy_step(&policy,open,phy_ok,ms)){
            /* Claim the right to mask atomically against disarm. */
            unsigned streak=policy.streak;
            uint64_t age_ms=ms-policy.first_ms;
            int claim=v13d1_fast_claim();
            if(claim==1){
                printf("V13D1_FAST_SUPPRESSED_AFTER_DISARM=1 UP_SEC=%.3f\n",
                    v13d1_now_sec());
                v13d1_phy_reset(&policy);
                continue;
            }
            if(claim<0){
                atomic_store(&v13d1_guard.fast_failure,1);
                printf("V13D1_FAST_MUTE_FAILED=1 REQUEST_STOP=1\n");
                break;
            }
            v13d1_guard.last_trigger=v13d1_now_sec();
            printf("V13D1_FAST_PHY_TRIGGER=1 UP_SEC=%.3f STREAK=%u AGE_MS=%llu HW=%x\n",
                v13d1_guard.last_trigger,streak,
                (unsigned long long)age_ms,a);
            v13d1_guard.triggers++;
            v13d1_phy_reset(&policy);
        }
    }
    return NULL;
}
static int v13d1_worker_start(void){
    atomic_store(&v13d1_guard.active,1);
    atomic_store(&v13d1_guard.armed,0);
    atomic_store(&v13d1_guard.fast_failure,0);
    int err=pthread_create(&v13d1_guard.worker,NULL,v13d1_fast_worker,NULL);
    if(err){atomic_store(&v13d1_guard.active,0);printf("V13D1_WORKER_START_FAIL=%d\n",err);return -1;}
    printf("V13D1_WORKER_STARTED=1 INTERVAL_MS=%u PHY_TICKS=%u MIN_MS=%u\n",
        V13D1_FAST_INTERVAL_MS,V13D1_PHY_TICKS,V13D1_PHY_MIN_MS);
    return 0;
}
static void v13d1_worker_stop(void){
    if(atomic_exchange(&v13d1_guard.active,0)){
        v13d1_arm(0);
        pthread_join(v13d1_guard.worker,NULL);
        printf("V13D1_WORKER_STOPPED=1 SAMPLES=%lu TRIGGERS=%lu GAPS=%lu FAIL=%d\n",
            v13d1_guard.samples,v13d1_guard.triggers,v13d1_guard.schedule_gaps,
            atomic_load(&v13d1_guard.fast_failure));
    }
}
