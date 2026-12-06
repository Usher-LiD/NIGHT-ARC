/* V12D1 HDMI RX-driven, single-shot KMS mode selection on Fire TV Cube 3.
 * Experimental control plane, not tone mapping or continuous dynamic follow.
 * Native VDIN ioctls use the exact CoreELEC common_drivers UAPI at build time.
 */
#define _GNU_SOURCE
#include <amlogic/tvin.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <pthread.h>
#include <stdatomic.h>
#include "v13d1_phy_policy.h"
#include <unistd.h>
#include "drm.h"
#include "drm_mode.h"
#include "drm_fourcc.h"
#include "v13b_timing_guard.h"

#define CARD "/dev/dri/card0"
#define VDIN "/dev/vdin0"
#define VFM "/sys/class/vfm/map"
#define HDMI_TX "/sys/class/amhdmitx/amhdmitx0/config"
#define HDMI_CONN 146U
#define HDMI_CRTC 92U
#define ROUTE "cube3_v12d1"
#define MAX_MODES 128
static volatile sig_atomic_t stop_requested;
static void on_signal(int s) { (void)s; stop_requested=1; }
static int xioctl(int fd, unsigned long request, void *arg) {
    int ret;
    do { ret=ioctl(fd, request, arg); } while(ret<0 && errno==EINTR && !stop_requested);
    return ret;
}
static void sleep_ms(unsigned ms) {
    struct timespec ts={(time_t)(ms/1000U),(long)(ms%1000U)*1000000L};
    while(!stop_requested && nanosleep(&ts,&ts)<0 && errno==EINTR) {}
}
static char *trim(char *s) {
    while(*s && isspace((unsigned char)*s))s++;
    for(size_t len=strlen(s);len>0 && isspace((unsigned char)s[len-1]);len--)s[len-1]=0;
    return s;
}
static int value_after_colon(const char *line,const char *key,int *out) {
    size_t n=strlen(key);
    if(strncasecmp(line,key,n)!=0)return 0;
    const char *p=line+n;
    while(*p && (*p==' ' || *p=='\t'))p++;
    if(*p!=':')return 0;
    p++;
    while(isspace((unsigned char)*p))p++;
    char *e=NULL; long v=strtol(p,&e,10);
    if(e==p || v<0 || v>2000000)return 0;
    *out=(int)v;return 1;
}
typedef struct { int h,v,ht,vt,rate100,interlace,depth; char eotf[64],path[256]; } rx_info;
static int read_rx_info(rx_info *r,bool verbose) {
    static const char *paths[]={
        "/sys/class/hdmirx/hdmirx0/info",
        "/sys/class/hdmirx/hdmirx/info",
        "/sys/class/hdmirx/hdmirx1/info",
        "/sys/devices/virtual/hdmirx/hdmirx0/info",
        NULL
    };
    for(int k=0;paths[k];k++) {
        FILE *f=fopen(paths[k],"r");
        if(!f)continue;
        rx_info tmp={0};
        tmp.interlace=-1;
        strncpy(tmp.path,paths[k],sizeof(tmp.path)-1);
        char line[512];
        while(fgets(line,sizeof(line),f)) {
            char *s=trim(line);
            (void)value_after_colon(s,"Hactive",&tmp.h);
            (void)value_after_colon(s,"Vactive",&tmp.v);
            (void)value_after_colon(s,"Htotal",&tmp.ht);
            (void)value_after_colon(s,"Vtotal",&tmp.vt);
            (void)value_after_colon(s,"Frame Rate",&tmp.rate100);
            (void)value_after_colon(s,"Interlace",&tmp.interlace);
            (void)value_after_colon(s,"Color Depth",&tmp.depth);
            if(!strncasecmp(s,"HDR EOTF:",9))snprintf(tmp.eotf,sizeof(tmp.eotf),"%s",trim(s+9));
        }
        fclose(f);
        if(verbose)printf("RX_INFO_PATH=%s RX_DIM=%dx%d TOTAL=%dx%d RATE100=%d INTERLACE=%d EOTF=%s\n",
                          tmp.path,tmp.h,tmp.v,tmp.ht,tmp.vt,tmp.rate100,tmp.interlace,tmp.eotf);
        if(tmp.h>=640 && tmp.h<=4096 && tmp.v>=480 && tmp.v<=2160 &&
           tmp.ht>=tmp.h && tmp.vt>=tmp.v && tmp.rate100>=2300 && tmp.rate100<=12050 &&
           tmp.interlace==0) { *r=tmp;return 0; }
    }
    return -1;
}
static v13b_timing as_timing(const rx_info *r){
    v13b_timing t={r->h,r->v,r->ht,r->vt,r->rate100,r->interlace};
    return t;
}
static int same_timing(const rx_info *a,const rx_info *b) {
    v13b_timing ta=as_timing(a),tb=as_timing(b);
    return v13b_timing_same(&ta,&tb);
}
static void print_rx_delta(const rx_info *old,const rx_info *now){
    printf("V13B_RX_DELTA BASE=%dx%d/%dx%d/%d/%d OBS=%dx%d/%dx%d/%d/%d EOTF=%s\n",
        old->h,old->v,old->ht,old->vt,old->rate100,old->interlace,
        now->h,now->v,now->ht,now->vt,now->rate100,now->interlace,now->eotf);
}
static void print_tx(const char *stage) {
    printf("=== HDMI_TX_%s ===\n",stage);
    FILE *f=fopen(HDMI_TX,"r");
    if(!f){printf("HDMI_TX_READ_ERR=%d\n",errno);return;}
    char b[512];while(fgets(b,sizeof(b),f))fputs(b,stdout);fclose(f);
}
static int drm_modes(int fd,struct drm_mode_modeinfo *modes,unsigned *mode_count,int *connected) {
    struct drm_mode_get_connector c={0};
    uint32_t encoders[32]={0};
    c.connector_id=HDMI_CONN;c.modes_ptr=(uintptr_t)modes;c.count_modes=MAX_MODES;
    c.encoders_ptr=(uintptr_t)encoders;c.count_encoders=32;
    if(xioctl(fd,DRM_IOCTL_MODE_GETCONNECTOR,&c)) {perror("GETCONNECTOR");return -1;}
    *connected=(c.connection==1);*mode_count=c.count_modes;
    printf("DRM_CONNECTOR=%u CONNECTED=%d MODE_COUNT=%u\n",HDMI_CONN,*connected,*mode_count);
    if(!*connected||c.count_modes>MAX_MODES)return -1;
    return 0;
}
static int select_mode(const rx_info *r,const struct drm_mode_modeinfo *modes,unsigned n,struct drm_mode_modeinfo *out) {
    int best=-1,bestdelta=100000;
    printf("RX_SOURCE=%dx%d RATE_MEASURED_0P01HZ=%d\n",r->h,r->v,r->rate100);
    for(unsigned i=0;i<n;i++) {
        const struct drm_mode_modeinfo *m=&modes[i];
        if(m->hdisplay!=r->h || m->vdisplay!=r->v)continue;
        const int delta=abs((int)m->vrefresh*100-r->rate100);
        printf("DRM_CANDIDATE=%s MODE_RATE100=%u DELTA100=%d CLOCK_KHZ=%u\n",m->name,m->vrefresh*100,delta,m->clock);
        if(delta<=35 && delta<bestdelta) {best=(int)i;bestdelta=delta;}
    }
    if(best<0) {printf("MODE_MATCH=NONE_ABORT_NO_SCALING_FALLBACK=1\n");return -1;}
    *out=modes[best];
    printf("MODE_MATCH=SELECTED MODE_NAME=%s MODE_WIDTH=%u MODE_HEIGHT=%u MODE_RATE_NOMINAL=%u\n",
          out->name,out->hdisplay,out->vdisplay,out->vrefresh);
    printf("EXACT_FRACTIONAL_RATE_VERIFIED=0 RX_RATE_PRECISION=0.01HZ HDMI_TX_CLOCK_UNVERIFIED=1\n");
    return 0;
}
static int vfm_write(const char *action) {
    FILE *f=fopen(VFM,"w");if(!f){perror("VFM_OPEN");return -1;}
    int ok=fprintf(f,"%s\n",action)>0 && fflush(f)==0;
    if(fclose(f)!=0)ok=0;
    if(!ok) {perror("VFM_WRITE");return -1;}return 0;
}
static int vfm_has_route(void) {
    FILE *f=fopen(VFM,"r");if(!f)return -1;
    int found=0;char b[512];while(fgets(b,sizeof(b),f))if(strstr(b,ROUTE)&&strstr(b,"{"))found=1;
    fclose(f);return found;
}
static int verify_tx_resolution(int w,int h) {
    FILE *f=fopen(HDMI_TX,"r");if(!f)return -1;
    char b[512],needle[64];snprintf(needle,sizeof(needle),"%dx%d",w,h);
    int yes=0;while(fgets(b,sizeof(b),f))if(strncmp(b,"VIC:",4)==0 && strstr(b,needle))yes=1;
    fclose(f);return yes?0:-1;
}
#include "v13d1_follow.inc"

int main(int argc,char **argv) {
    setvbuf(stdout,NULL,_IONBF,0);
    if(argc==2 && strcmp(argv[1],"--selftest")==0) {
        int val=0; struct drm_mode_modeinfo mock[3]={{0}},picked={0};
        rx_info one={.h=3840,.v=2160,.rate100=2399};
        rx_info two={.h=1920,.v=1080,.rate100=6000};
        snprintf(mock[0].name,sizeof(mock[0].name),"2160p24hz");
        mock[0].hdisplay=3840;mock[0].vdisplay=2160;mock[0].vrefresh=24;mock[0].clock=297000;
        snprintf(mock[1].name,sizeof(mock[1].name),"1080p60hz");
        mock[1].hdisplay=1920;mock[1].vdisplay=1080;mock[1].vrefresh=60;mock[1].clock=148500;
        snprintf(mock[2].name,sizeof(mock[2].name),"2160p30hz");
        mock[2].hdisplay=3840;mock[2].vdisplay=2160;mock[2].vrefresh=30;mock[2].clock=297000;
        if(!value_after_colon("Frame Rate: 2399","Frame Rate",&val) || val!=2399)return 90;
        if(select_mode(&one,mock,3,&picked) || strcmp(picked.name,"2160p24hz"))return 91;
        if(select_mode(&two,mock,3,&picked) || strcmp(picked.name,"1080p60hz"))return 92;
        one.rate100=5000;
        if(select_mode(&one,mock,3,&picked)==0)return 93;
        v13b_guard g;
        v13b_timing oldt={1920,1080,2200,1125,5998,0};
        v13b_timing newt={3840,2160,5500,2250,2399,0};
        v13b_guard_init(&g,oldt);
        if(v13b_guard_observe(&g,0,NULL)!=V13B_HOLD)return 94;
        if(v13b_guard_observe(&g,1,&oldt)!=V13B_KEEP)return 95;
        for(int i=0;i<3;i++)if(v13b_guard_observe(&g,1,&newt)!=V13B_HOLD)return 96;
        if(v13b_guard_observe(&g,1,&newt)!=V13B_SWITCH_CONFIRMED)return 97;
        /* V13D1: early mask only on a coherent changed timing family;
         * EOTF-only pulses do not enter the timing comparator. */
        v13b_guard v;v13b_guard_init(&v,oldt);
        if(v13d1_protect_now(&v,1,2))return 98;
        if(v13b_guard_observe(&v,1,&oldt)!=V13B_KEEP)return 99;
        if(v13d1_protect_now(&v,1,2))return 100;
        if(v13b_guard_observe(&v,1,&newt)!=V13B_HOLD)return 101;
        if(!v13d1_protect_now(&v,1,2))return 102;
        if(v13b_guard_observe(&v,1,&oldt)!=V13B_KEEP)return 103;
        if(v13d1_protect_now(&v,1,2))return 104;
        for(unsigned i=0;i<V13D1_EARLY_INVALID_TICKS-1;i++)
            (void)v13b_guard_observe(&v,0,NULL);
        if(v13d1_protect_now(&v,0,2))return 105;
        (void)v13b_guard_observe(&v,0,NULL);
        if(!v13d1_protect_now(&v,0,2))return 106;
        /* PHY must need BOTH coherent RX hardware state and physical unlock;
         * a metadata pulse while RX stays READY cannot trigger early mute. */
        if(v13d1_phy_bad(1,0x11711U,0x11711U,1))return 107;
        if(v13d1_phy_bad(0,0x11711U,0x11711U,1))return 108;
        if(!v13d1_phy_bad(0,0x1711U,0x1711U,1))return 109;
        if(v13d1_phy_bad(0,0x1711U,0x11711U,1))return 110;
        if(v13d1_phy_bad(0,0x13b01U,0x13b01U,1))return 111;
        if(!v13d1_prelock_new(0,1,0x1711U,0x1711U,1,&newt,2))return 112;
        if(v13d1_prelock_new(1,1,0x11711U,0x11711U,1,&newt,2))return 113;
        if(v13d1_prelock_new(0,1,0x1711U,0x1711U,1,&oldt,2))return 114;
        struct v13d1_phy_policy fast={0};
        for(int i=0;i<5;i++)if(v13d1_phy_step(&fast,1,0,1000U+25U*(uint64_t)i))return 115;
        if(!v13d1_phy_step(&fast,1,0,1125U))return 116;
        v13d1_phy_reset(&fast);
        if(v13d1_phy_step(&fast,0,0,1150U))return 117;
        printf("V13D1_FAST_SELFTEST=PASS SIX_PHYSICAL_UNLOCK_SAMPLES=1 NO_CLOSED_RX=1\n");
        printf("V13D1_PHY_POLICY_TEST=PASS VALIDATED_HW_OPEN_AND_READY=1 METADATA_ONLY_NO_MUTE=1\n");
        printf("V13D1_POLICY_SELFTEST=PASS POLL_MS=%u REARM_CONFIRM=%u EARLY_INVALID=%u HARD_LOSS=%u VIDEO_FORMAT_ONLY=1\n",
             V13D1_POLL_MS,V13B_CHANGE_CONFIRM_SAMPLES,
             V13D1_EARLY_INVALID_TICKS,V13D1_LOSS_CONFIRM_TICKS);
        printf("V13B_SELFTEST=PASS NOMINAL_MODE=1 DEBOUNCED_CHANGE=1 TRANSIENT_LOSS=1 HARDWARE_NOT_TESTED=1\n");return 0;
    }
    if(argc==3 && strcmp(argv[1],"--follow-trial")==0)
        return v13c1_follow_trial(argv[2]);
    int mode=0,seconds=45;
    if(argc>=2 && strcmp(argv[1],"--check")==0)mode=0;
    else if(argc>=2 && strcmp(argv[1],"--probe")==0)mode=1;
    else if(argc>=2 && strcmp(argv[1],"--run")==0){
        printf("V13D1_DIRECT_SINGLE_SHOT_DISABLED=1 USE_HOST_WATCHDOG_WRAPPER=1\n");
        return 3;
    }
    else {fprintf(stderr,"USAGE: %s --check | --probe | --run [20..70]\n",argv[0]);return 2;}
    if(mode==2 && argc>=3){char *e=NULL;long x=strtol(argv[2],&e,10);if(*e || x<20 || x>70)return 2;seconds=(int)x;}
    struct sigaction sa={0};sa.sa_handler=on_signal;sigemptyset(&sa.sa_mask);
    sigaction(SIGINT,&sa,NULL);sigaction(SIGTERM,&sa,NULL);sigaction(SIGHUP,&sa,NULL);sigaction(SIGALRM,&sa,NULL);
    alarm(mode==2?95:35);
    int dfd=-1,vfd=-1,ret=1,opened=0,started=0,route=0,created=0,fb_added=0;
    void *mem=MAP_FAILED;
    struct drm_mode_create_dumb dumb={0};struct drm_mode_fb_cmd2 fb={0};
    printf("V13B_BUILD=NATIVE_TIMING_GUARD_SOURCE_INTEGRATION_V1\n");
    printf("V13D1_BUILD=NATIVE_DUAL_EDGE_WATCHDOG_TRIAL_V1\n");
    printf("TVIN_PARM_SIZE=%zu TVIN_INFO_SIZE=%zu PORT_HDMI0=0x%x\n",
           sizeof(struct tvin_parm_s),sizeof(struct tvin_info_s),(unsigned)TVIN_PORT_HDMI0);
    dfd=open(CARD,O_RDWR|O_CLOEXEC);if(dfd<0){perror("DRM_OPEN");return 3;}
    struct drm_mode_modeinfo modes[MAX_MODES]={0},target={0};unsigned count=0;int conn=0;
    if(drm_modes(dfd,modes,&count,&conn))goto done;
    print_tx("BEFORE");
    if(mode==0) {
        rx_info info={0};
        if(read_rx_info(&info,true))printf("RX_INFO_NOT_YET_ACTIVE=1 (expected before VDIN opens)\n");
        printf("V12D1_CHECK_NO_VDIN_NO_KMS_WRITE=1\n");ret=0;goto done;
    }
    if(mode==2 && vfm_has_route()!=0) {printf("ABORT_ROUTE_ALREADY_PRESENT_OR_UNREADABLE=1\n");goto done;}
    vfd=open(VDIN,O_RDWR|O_CLOEXEC);if(vfd<0){perror("VDIN_OPEN");goto done;}
    struct tvin_parm_s parm={0};parm.index=0;parm.port=TVIN_PORT_HDMI0;
    int rc=xioctl(vfd,TVIN_IOC_OPEN,&parm);
    printf("TVIN_IOC_OPEN_RC=%d ERRNO=%d\n",rc,rc<0?errno:0);
    if(rc)goto done;
    opened=1;
    rx_info stable={0},curr={0};struct tvin_info_s ti={0};int streak=0,good=0;
    for(int k=0;k<30 && !stop_requested;k++) {
        memset(&ti,0,sizeof(ti));
        rc=xioctl(vfd,TVIN_IOC_G_SIG_INFO,&ti);
        int got=read_rx_info(&curr,false)==0;
        printf("RX_SAMPLE=%d VDIN_IOCTL_RC=%d STATUS=%u FMT=%u SYSFS_OK=%d WIDTH=%d HEIGHT=%d FPS100=%d\n",
           k,rc,(unsigned)ti.status,(unsigned)ti.fmt,got,curr.h,curr.v,curr.rate100);
        if(rc==0 && ti.status==TVIN_SIG_STATUS_STABLE && ti.fmt!=TVIN_SIG_FMT_NULL && got) {
            if(streak>0 && same_timing(&stable,&curr))streak++;
            else {stable=curr;streak=1;}
            if(streak>=3){good=1;break;}
        } else streak=0;
        sleep_ms(500);
    }
    if(!good){printf("ABORT_RX_NOT_CONFIRMED_STABLE_3_SAMPLES=1\n");goto done;}
    printf("RX_LOCK_CONFIRMED=1 FMT=%u DIM=%dx%d FPS100=%d TOTAL=%dx%d EOTF=%s SYSFS=%s\n",
           (unsigned)ti.fmt,stable.h,stable.v,stable.rate100,stable.ht,stable.vt,stable.eotf,stable.path);
    if(select_mode(&stable,modes,count,&target))goto done;
    if(mode==1) {printf("V12D1_PROBE_NO_DISPLAY_WRITE=1\n");ret=0;goto done;}
    if(xioctl(dfd,DRM_IOCTL_SET_MASTER,NULL)){
        if(errno!=EINVAL){perror("DRM_SET_MASTER KODI_NOT_RELEASED?");goto done;}
        printf("DRM_SET_MASTER_RETURNED_EINVAL_UNCERTAIN=1\n");
    }else printf("DRM_SET_MASTER=OK\n");
    dumb.width=target.hdisplay;dumb.height=target.vdisplay;dumb.bpp=32;
    if(xioctl(dfd,DRM_IOCTL_MODE_CREATE_DUMB,&dumb)){perror("CREATE_DUMB");goto done;}created=1;
    if(dumb.pitch < dumb.width*4U || dumb.size<(uint64_t)dumb.pitch*dumb.height){printf("BAD_DUMB_LAYOUT=1\n");goto done;}
    struct drm_mode_map_dumb map={.handle=dumb.handle};
    if(xioctl(dfd,DRM_IOCTL_MODE_MAP_DUMB,&map)){perror("MAP_DUMB");goto done;}
    mem=mmap(NULL,(size_t)dumb.size,PROT_READ|PROT_WRITE,MAP_SHARED,dfd,map.offset);
    if(mem==MAP_FAILED){perror("MMAP_DUMB");goto done;}
    memset(mem,0,(size_t)dumb.size);
    fb.width=dumb.width;fb.height=dumb.height;fb.pixel_format=DRM_FORMAT_ARGB8888;
    fb.handles[0]=dumb.handle;fb.pitches[0]=dumb.pitch;
    if(xioctl(dfd,DRM_IOCTL_MODE_ADDFB2,&fb)){perror("ADDFB2");goto done;}fb_added=1;
    struct drm_mode_crtc crtc={0};uint32_t con=HDMI_CONN;
    crtc.crtc_id=HDMI_CRTC;crtc.fb_id=fb.fb_id;crtc.mode_valid=1;crtc.mode=target;
    crtc.count_connectors=1;crtc.set_connectors_ptr=(uintptr_t)&con;
    if(xioctl(dfd,DRM_IOCTL_MODE_SETCRTC,&crtc)){perror("DRM_MODE_SETCRTC");goto done;}
    printf("DRM_MODESET_RETURNED_OK=1\n");sleep_ms(700);
    print_tx("AFTER_MODESET");
    if(verify_tx_resolution(stable.h,stable.v)){
        printf("ABORT_HDMI_TX_RESOLUTION_MISMATCH=1\n");goto done;
    }
    printf("HDMI_TX_RESOLUTION_MATCH=1 RATE_EXACT_NOT_VERIFIED=1\n");
    if(vfm_write("add " ROUTE " vdin0 amvideo"))goto done;
    route=1;
    if(vfm_has_route()!=1){printf("ABORT_VFM_ROUTE_UNCONFIRMED=1\n");goto done;}
    parm.info=ti;
    rc=xioctl(vfd,TVIN_IOC_START_DEC,&parm);
    printf("TVIN_IOC_START_DEC_RC=%d ERRNO=%d\n",rc,rc<0?errno:0);
    if(rc)goto done;
    started=1;
    printf("V12D1_NATIVE_ACTIVE=1 RX_DRIVEN_OUTPUT=%s\n",target.name);
    /* V13B2: only the live monitor is changed. DRM, VDIN, VFM, native
     * open/start/stop and cleanup retain the original V12D1 ordering.
     * 500ms polling; 4 coherent changed samples (>=1.5 sec) or
     * 12 consecutive invalid samples (>=5.5 sec). No metadata-only teardown.
     */
    v13b_guard guard; v13b_guard_init(&guard,as_timing(&stable));
    unsigned last_sec=0;
    for(unsigned tick=1;tick<=(unsigned)seconds*2U && !stop_requested;tick++){
        sleep_ms(500);
        if(stop_requested)break;
        rx_info latest={0};
        int valid=read_rx_info(&latest,false)==0;
        memset(&ti,0,sizeof(ti));
        int status=xioctl(vfd,TVIN_IOC_G_SIG_INFO,&ti);
        int rxready=(status==0 && ti.status==TVIN_SIG_STATUS_STABLE && ti.fmt!=TVIN_SIG_FMT_NULL);
        v13b_timing sample=as_timing(&latest);
        unsigned pre_invalid=guard.invalid_count, pre_candidate=guard.candidate_count;
        v13b_action action=v13b_guard_observe(&guard,rxready && valid,&sample);
        /* Candidate fields at the exact comparison tick: never derive a
         * frame-drop claim from sysfs or the raw ioctl status alone. */
        if(action==V13B_HOLD && (guard.candidate_count==1 || guard.invalid_count==1)){
            printf("V13B_TIMING_PENDING=1 TICK=%u RX_STABLE=%d SYSFS_VALID=%d CANDIDATE=%u INVALID=%u\n",
                tick,rxready,valid,guard.candidate_count,guard.invalid_count);
            if(valid)print_rx_delta(&stable,&latest);
        }
        if(action==V13B_KEEP && (pre_invalid || pre_candidate)){
            printf("V13B_RX_RECOVERED_SAME_TIMING=1 TICK=%u PREV_INVALID=%u PREV_CANDIDATE=%u\n",
                   tick,pre_invalid,pre_candidate);
        }
        if(action==V13B_SWITCH_CONFIRMED){
            printf("V13B_CONFIRMED_NEW_TIMING=1 TICK=%u SAMPLES=%u\n",tick,V13B_CHANGE_CONFIRM_SAMPLES);
            print_rx_delta(&stable,&latest);
            printf("INPUT_TIMING_CHANGED_OR_LOST=1 STOP_AND_REARM_REQUIRED=1 REASON=CONFIRMED_TIMING\n");
            break;
        }
        if(action==V13B_LOSS_CONFIRMED){
            printf("V13B_CONFIRMED_SUSTAINED_RX_LOSS=1 TICK=%u SAMPLES=%u\n",tick,V13B_LOSS_CONFIRM_SAMPLES);
            printf("INPUT_TIMING_CHANGED_OR_LOST=1 STOP_AND_REARM_REQUIRED=1 REASON=SUSTAINED_RX_LOSS\n");
            break;
        }
        unsigned sec=tick/2U;
        if(tick%2U==0 && sec!=last_sec && sec%5U==0){
            last_sec=sec;
            printf("LIVE_SECOND=%u RX_STABLE=%d TIMING_SAME=%d FMT=%u TX_RES_MATCH=%d V13B_CANDIDATE=%u V13B_LOSS=%u\n",
                sec,rxready,valid&&same_timing(&stable,&latest),
                (unsigned)ti.fmt,verify_tx_resolution(stable.h,stable.v)==0,
                guard.candidate_count,guard.invalid_count);
            print_tx("LIVE");
        }
    }
    printf("V12D1_RUN_FINISHED=1 AUTO_FOLLOW_ON_CHANGE_NOT_YET_IMPLEMENTED=1\n");ret=0;
done:
    if(started){int r=xioctl(vfd,TVIN_IOC_STOP_DEC,NULL);printf("STOP_DEC_RC=%d\n",r);}
    if(route){int r=vfm_write("rm " ROUTE);printf("ROUTE_CLEANUP_RC=%d\n",r);}
    if(opened){int r=xioctl(vfd,TVIN_IOC_CLOSE,NULL);printf("CLOSE_VDIN_RC=%d\n",r);}
    if(vfd>=0)close(vfd);
    if(mem!=MAP_FAILED)munmap(mem,(size_t)dumb.size);
    if(fb_added){uint32_t id=fb.fb_id;if(xioctl(dfd,DRM_IOCTL_MODE_RMFB,&id))perror("RMFB");}
    if(created){struct drm_mode_destroy_dumb x={.handle=dumb.handle};if(xioctl(dfd,DRM_IOCTL_MODE_DESTROY_DUMB,&x))perror("DESTROY_DUMB");}
    if(dfd>=0)close(dfd);
    printf("V12D1_EXIT_RC=%d\n",ret);
    return ret;
}
