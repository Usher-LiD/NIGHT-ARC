/* V13D1 guarded, bounded native follow trial.
 * Included into the audited V13B2 source after its static hardware helpers.
 * Never runs without explicit --follow-trial <seconds> and a host wrapper.
 * This is NOT an always-on processor or proof of optical output fidelity.
 */
#define V13D1_OWNER "/storage/v13d1_owned_mute.flag"
#define V13D1_ARM "/storage/v13d1_remote_arm.flag"
#define V13D1_MUTE "/sys/class/video/video_mute"
#define V13D1_VFRAMES "/sys/class/video/vframe_states"
#define V13D1_MAX_REARMS 4

typedef struct {
    int dfd, vfd;
    int opened, started, route, created, fb_added;
    struct drm_mode_create_dumb dumb;
    struct drm_mode_fb_cmd2 fb;
    void *mem;
    rx_info baseline;
    struct drm_mode_modeinfo target;
} v13c1_session;

static void v13c1_init(v13c1_session *s,int dfd){
    memset(s,0,sizeof(*s));s->dfd=dfd;s->vfd=-1;s->mem=MAP_FAILED;
}
static int v13c1_write_one(const char *path,const char *data){
    FILE *f=fopen(path,"w");if(!f)return -1;
    int ok=(fputs(data,f)>=0 && fflush(f)==0);
    if(fclose(f)!=0)ok=0;
    return ok?0:-1;
}
/* Only release mute when our owner marker exists. The host watchdog also
 * checks this exact marker before attempting emergency unmute. */
static double v13d1_now_sec(void);
static int v13c1_mute(int on){
    if(on){
        if(access(V13D1_OWNER,F_OK)==0){printf("V13D1_MUTE_OWNERSHIP_CONFLICT=1\n");return -1;}
        /* Exclusive marker prevents silent takeover of a foreign mute owner. */
        int owner=open(V13D1_OWNER,O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC,0600);
        if(owner<0)return -1;
        const char mark[]="owned-by-v13d1\n";
        int marked=write(owner,mark,sizeof(mark)-1)==(ssize_t)(sizeof(mark)-1);
        if(close(owner)!=0)marked=0;
        if(!marked){unlink(V13D1_OWNER);return -1;}
        if(v13c1_write_one(V13D1_MUTE,"1\n")){
            unlink(V13D1_OWNER);return -1;
        }
        printf("V13D1_USER_MUTE=ON UP_SEC=%.3f\n",v13d1_now_sec());return 0;
    }
    if(access(V13D1_OWNER,F_OK)!=0)return 0;
    if(v13c1_write_one(V13D1_MUTE,"0\n")){
        printf("V13D1_USER_MUTE_RELEASE_FAILED=1\n");return -1;
    }
    unlink(V13D1_OWNER);printf("V13D1_USER_MUTE=OFF UP_SEC=%.3f\n",v13d1_now_sec());return 0;
}
static int v13c1_profile(const rx_info *r){
    /* Live-trial safety gate only. New formats stay offline until tested. */
    if(r->h==1920 && r->v==1080 && r->ht==2200 && r->vt==1125 &&
       r->interlace==0 && r->rate100>=5900 && r->rate100<=6100 &&
       strcmp(r->eotf,"SDR")==0)return 1;
    if(r->h==3840 && r->v==2160 && r->ht==5500 && r->vt==2250 &&
       r->interlace==0 && r->rate100>=2350 && r->rate100<=2450 &&
       strcmp(r->eotf,"SMPTE_ST_2048")==0)return 2;
    return 0;
}
#define V13D1_POLL_MS 200U
/* D1 speed trial: change ONLY the RX recheck and TX SETCRTC dwell.
 * Physical RX stable + exact expected profile + independent time floor
 * remain mandatory; unexpected EOTF never counts as a lock sample.
 */
#define V13D1_RX_SAMPLE_MS 180U
#define V13D1_RX_LOCK_MIN_MS 340U
#define V13D1_RX_RECHECK_LIMIT 68U
#define V13D1_TX_POLL_MS 75U
#define V13D1_TX_MIN_SETTLE_MS 350U
#define V13D1_TX_MAX_SETTLE_MS 700U
#define V13D1_TX_READY_STREAK 3U
/* Preserve ~6 s of hard loss confirmation as in V13C3's 12 x 500 ms.
 * Early invalid protection is deliberately more conservative at 8 x 200 ms
 * to avoid repeating the metadata-pulse black flashing seen in V12F32C. */
#define V13D1_LOSS_CONFIRM_TICKS 30U
#define V13D1_EARLY_INVALID_TICKS 8U
#define V13D1_PHY_BAD_TICKS 2U
#define V13D1_PRELOCK_TICKS 2U
#define V13D1_VIDEO_STATE "/sys/class/video/video_state"
#define V13D1_HWINFO "/sys/class/hdmirx/hdmirx0/hw_info"

/* Only these two *timing families* can activate early display protection.
 * EOTF is deliberately excluded: a metadata pulse without a real timing change
 * must never blank a stable movie. No speculative VDIN teardown is permitted. */
static int v13d1_expected_timing(const v13b_timing *t,int profile){
    if(!t || t->interlace)return 0;
    if(profile==1)
        return t->h==1920 && t->v==1080 && t->ht==2200 && t->vt==1125 &&
               t->rate100>=5900 && t->rate100<=6100;
    if(profile==2)
        return t->h==3840 && t->v==2160 && t->ht==5500 && t->vt==2250 &&
               t->rate100>=2350 && t->rate100<=2450;
    return 0;
}
/* Pure policy predicate used both by the native trial and by selftests. */
static int v13d1_protect_now(const v13b_guard *g,int live,int next_profile){
    return g && ((live && g->candidate_count>=1 &&
             v13d1_expected_timing(&g->candidate,next_profile)) ||
             g->invalid_count>=V13D1_EARLY_INVALID_TICKS);
}
/* Independent PHY confirmation. The existing RX sysfs info may be stale
 * when the port is closed, so never use a timing field without verified OPEN.
 * hw_info bits were identified from the pinned Cube3 RX driver's show handler:
 * [0:3] 5V, [4:7] opened, bit 16 signal stable. Require equal two reads;
 * a single metadata pulse cannot qualify. */
static int v13d1_hwinfo_read(unsigned *word){
    FILE *f=fopen(V13D1_HWINFO,"r");if(!f)return 0;
    char b[96]={0};int ok=fgets(b,sizeof(b),f)!=NULL;
    fclose(f);if(!ok)return 0;
    errno=0;char *end=NULL;unsigned long v=strtoul(b,&end,16);
    if(errno || end==b || v>0xffffffffUL)return 0;
    while(*end==' ' || *end=='\r' || *end=='\n' || *end=='\t')end++;
    if(*end)return 0;
    *word=(unsigned)v;return 1;
}
static int v13d1_phy_bad(int live,unsigned hw_before,unsigned hw_after,int both_valid){
    return both_valid && !live && hw_before==hw_after &&
           (hw_after & 0x0fU) && ((hw_after>>4)&0x0fU) &&
           !(hw_after & 0x10000U);
}
/* Physical signal instability or a fresh, coherent prelock timing is an
 * early protection request. It MUST NOT request VDIN teardown. */
static int v13d1_prelock_new(int live,int read_ok,unsigned hw_before,
                            unsigned hw_after,int both_valid,
                            const v13b_timing *candidate,int next_profile){
    return !live && read_ok && both_valid && hw_before==hw_after &&
           (hw_after&0x0fU) && ((hw_after>>4)&0x0fU) &&
           v13d1_expected_timing(candidate,next_profile);
}
/* Verify actual new VD1 geometry rather than treating advancing VPTS as
 * proof that the old scaler/frame geometry has already been replaced. */
static int v13d1_video_geometry_ok(int w,int h){
    FILE *f=fopen(V13D1_VIDEO_STATE,"r");if(!f)return 0;
    char b[512];int got_w=-1,got_h=-1;
    while(fgets(b,sizeof(b),f)){
        int n=0;
        if(sscanf(b,"video_input_w %d",&n)==1)got_w=n;
        if(sscanf(b,"video_input_h %d",&n)==1)got_h=n;
    }
    fclose(f);return got_w==w && got_h==h;
}
static int nac_parse_env_int(const char *name, int min_v, int max_v, int *out){
    const char *raw=getenv(name);
    if(!raw || !*raw)return -1;
    char *end=NULL;errno=0;long v=strtol(raw,&end,10);
    if(errno || end==raw || *end || v<min_v || v>max_v)return -1;
    *out=(int)v;return 0;
}
static unsigned long long nac_tmds_khz(unsigned clock_khz,int cs,int depth){
    if(cs==1)return (unsigned long long)clock_khz;
    if(cs==3)return ((unsigned long long)clock_khz*(unsigned)depth)/16ULL;
    return ((unsigned long long)clock_khz*(unsigned)depth)/8ULL;
}
static int nac_dc_cap_has(const char *dc_cap,const char *token){
    size_t len=strlen(token);
    const char *p=dc_cap;
    while((p=strstr(p,token))!=NULL){
        int left_ok=(p==dc_cap)||isspace((unsigned char)p[-1]);
        int right_ok=!p[len]||isspace((unsigned char)p[len]);
        if(left_ok && right_ok)return 1;
        p+=len;
    }
    return 0;
}
static int nac_dc_cap_supports(const char *dc_cap,int cs,int depth){
    if(!dc_cap || !*dc_cap)return 1;
    const char *prefix=(cs==0)?"rgb,":(cs==1)?"422,":(cs==2)?"444,":"420,";
    char exact[16];
    snprintf(exact,sizeof(exact),"%s%dbit",prefix,depth);
    if(nac_dc_cap_has(dc_cap,exact))return 1;
    if(cs==1 && (nac_dc_cap_has(dc_cap,"422,12bit") ||
                 (depth<=10 && nac_dc_cap_has(dc_cap,"422,10bit"))))return 1;
    return 0;
}
static int nac_pick_tx_color(const struct drm_mode_modeinfo *mode,int *cs_out,int *depth_out){
    unsigned clock_khz=mode ? mode->clock : 0;
    unsigned max_tmds_khz=600000U;
    int max_tmds_mhz=0;
    if(nac_parse_env_int("NAC_TX_MAX_TMDS_MHZ",50,6000,&max_tmds_mhz)==0)
        max_tmds_khz=(unsigned)max_tmds_mhz*1000U;
    char dc_cap[512]={0};
    int have_dc_cap=0;
    const char *dc_path=getenv("NAC_DC_CAP_PATH");
    FILE *f=fopen(dc_path && *dc_path ? dc_path : "/sys/class/amhdmitx/amhdmitx0/dc_cap","r");
    if(f){
        size_t n=fread(dc_cap,1,sizeof(dc_cap)-1,f);
        fclose(f);
        dc_cap[n]='\0';
        have_dc_cap=n>0;
    }
    int cs=-1,depth=-1;
    if(nac_parse_env_int("NAC_TX_COLORSPACE",0,3,&cs)==0 &&
       nac_parse_env_int("NAC_TX_COLORDEPTH",8,12,&depth)==0 &&
       (depth==8 || depth==10 || depth==12)){
        int bw_ok=!clock_khz || nac_tmds_khz(clock_khz,cs,depth)<=max_tmds_khz;
        int cap_ok=!have_dc_cap || nac_dc_cap_supports(dc_cap,cs,depth);
        if(bw_ok && cap_ok){*cs_out=cs;*depth_out=depth;return 0;}
    }
    if(!have_dc_cap)return -1;
    static const int order_hi[]={2,0,1,3};
    static const int order_lo[]={2,0,1};
    const int *order=clock_khz>300000U ? order_hi : order_lo;
    unsigned n=clock_khz>300000U ? 4U : 3U;
    static const int depths[]={10,8,12};
    for(unsigned i=0;i<n;++i){
        for(unsigned j=0;j<3U;++j){
            if(!nac_dc_cap_supports(dc_cap,order[i],depths[j]))continue;
            if(clock_khz && nac_tmds_khz(clock_khz,order[i],depths[j])>max_tmds_khz)continue;
            *cs_out=order[i];*depth_out=depths[j];return 0;
        }
    }
    return -1;
}
static int nac_apply_tx_color(int fd,uint32_t connector_id,const struct drm_mode_modeinfo *mode){
    int cs=-1,depth=-1;
    if(nac_pick_tx_color(mode,&cs,&depth))return 0;
    const char *names[]={"color_space","color_depth","color_force","UPDATE"};
    uint32_t prop_ids[4]={0};
    uint32_t ids[128]={0};
    uint64_t values[128]={0};
    struct drm_set_client_cap atomic={.capability=DRM_CLIENT_CAP_ATOMIC,.value=1};
    struct drm_mode_obj_get_properties props={
        .obj_id=connector_id,.obj_type=DRM_MODE_OBJECT_CONNECTOR,
        .count_props=128,.props_ptr=(uintptr_t)ids,.prop_values_ptr=(uintptr_t)values
    };
    if(xioctl(fd,DRM_IOCTL_SET_CLIENT_CAP,&atomic) ||
       xioctl(fd,DRM_IOCTL_MODE_OBJ_GETPROPERTIES,&props) ||
       props.count_props>128)return 0;
    for(unsigned i=0;i<props.count_props;++i){
        struct drm_mode_get_property p={.prop_id=ids[i]};
        if(xioctl(fd,DRM_IOCTL_MODE_GETPROPERTY,&p))return -1;
        for(unsigned j=0;j<4;++j){
            if(!strcmp(names[j],p.name))prop_ids[j]=ids[i];
        }
    }
    if(!prop_ids[0] || !prop_ids[1])return 0;
    uint32_t send_ids[4]={0};
    uint64_t send_vals[4]={0};
    uint32_t count=0;
    send_ids[count]=prop_ids[0];send_vals[count++]=(uint64_t)cs;
    send_ids[count]=prop_ids[1];send_vals[count++]=(uint64_t)depth;
    if(prop_ids[2]){send_ids[count]=prop_ids[2];send_vals[count++]=1;}
    if(prop_ids[3]){send_ids[count]=prop_ids[3];send_vals[count++]=1;}
    struct drm_mode_atomic a={
        .count_objs=1,.objs_ptr=(uintptr_t)&connector_id,
        .count_props_ptr=(uintptr_t)&count,.props_ptr=(uintptr_t)send_ids,
        .prop_values_ptr=(uintptr_t)send_vals,
        .flags=DRM_MODE_ATOMIC_ALLOW_MODESET|DRM_MODE_ATOMIC_TEST_ONLY
    };
    if(xioctl(fd,DRM_IOCTL_MODE_ATOMIC,&a))return -1;
    a.flags=DRM_MODE_ATOMIC_ALLOW_MODESET;
    return xioctl(fd,DRM_IOCTL_MODE_ATOMIC,&a);
}
static int v13d1_rx_is_lldv(void){
    const char *env_lldv=getenv("NAC_RX_LLDV");
    if(env_lldv && !strcmp(env_lldv,"1"))return 1;
    const char *hdr_path=getenv("NAC_RX_HDR_PATH");
    FILE *f=fopen(hdr_path && *hdr_path ? hdr_path : "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status","r");
    if(f){
        char hdr[64]={0};
        int ok=fscanf(f,"%63s",hdr)==1 && !strcmp(hdr,"DolbyVision-Lowlatency");
        fclose(f);
        if(ok)return 1;
    }
    const char *info_path=getenv("NAC_RX_INFO_PATH");
    FILE *fi=fopen(info_path && *info_path ? info_path : "/sys/class/hdmirx/hdmirx0/info","r");
    if(fi){
        char line[256];
        int dv=0;
        while(fgets(line,sizeof(line),fi)){
            if(value_after_colon(trim(line),"Dolby Vision",&dv) && dv==2){
                fclose(fi);
                return 1;
            }
        }
        fclose(fi);
    }
    return 0;
}
static int v13d1_tx_ready(int w,int h,int profile){
    const char *tx_path=getenv("NAC_HDMI_TX_PATH");
    FILE *f=fopen(tx_path && *tx_path ? tx_path : HDMI_TX,"r");if(!f)return 0;
    char b[512],dim[64];snprintf(dim,sizeof(dim),"%dx%d",w,h);
    const char *sdr_sink=getenv("NAC_SINK_SDR_ONLY");
    int lldv=v13d1_rx_is_lldv();
    int allow_sdr=((profile==2 || profile==4) && sdr_sink && !strcmp(sdr_sink,"1")) || lldv;
    int mode=0,have_eotf=0,have_color=0,sdr_eotf=0,sdr_gamut=0;
    int is_rgb=0,unknown_color=0;
    while(fgets(b,sizeof(b),f)){
        if(!strncmp(b,"VIC:",4) && strstr(b,dim))mode=1;
        if(!strncmp(b,"Colourspace:",12) && strstr(b,"RGB"))is_rgb=1;
        if(!strncmp(b,"EOTF:",5)){
            if(((profile==1 || profile==3) && strstr(b,"SDR")) ||
               ((profile==2 || profile==4) && strstr(b,"HDR10")) ||
               (lldv && strstr(b,"DV-LL")))have_eotf=1;
            if(strstr(b,"SDR"))sdr_eotf=1;
        }
        if(!strncmp(b,"Colourimetry:",13)){
            if(strstr(b,"unknown"))unknown_color=1;
            if(((profile==1 || profile==3) && strstr(b,"BT.709")) ||
               (profile==3 && (strstr(b,"BT.601") || strstr(b,"BT.2020"))) ||
               ((profile==2 || profile==4) && strstr(b,"BT.2020")) ||
               (lldv && (strstr(b,"BT.709") || strstr(b,"BT.2020"))))have_color=1;
            if(strstr(b,"BT.709") || strstr(b,"BT.2020"))sdr_gamut=1;
        }
    }
    fclose(f);
    if(is_rgb && unknown_color){
        have_color=1;
        sdr_gamut=1;
    }
    if(lldv && unknown_color){
        have_color=1;
        sdr_gamut=1;
    }
    return mode && ((have_eotf && have_color) || (allow_sdr && sdr_eotf && sdr_gamut));
}
/* Monotonic timestamps can be compared with dmesg uptime only within same boot;
 * they are not physical pixel/VSync timestamps. */
static double v13d1_now_sec(void){
    struct timespec ts={0};
    if(clock_gettime(CLOCK_MONOTONIC,&ts))return -1.0;
    return (double)ts.tv_sec+(double)ts.tv_nsec/1000000000.;
}
#include "v13d1_fastguard.inc"
/* Avoid releasing a requested mask when the RX ioctl is briefly READY
 * but its physical link still reports unstable. No device changes here. */
static int v13d1_rx_phy_ready(void){
    unsigned a=0,b=0;
    return v13d1_hwinfo_read(&a) && v13d1_hwinfo_read(&b) && a==b &&
           (a&0x0fU) && ((a>>4)&0x0fU) && (a&0x10000U);
}
static unsigned long long v13d1_read_vpts(void){
    FILE *f=fopen(V13D1_VFRAMES,"r");if(!f)return 0;
    char b[512];unsigned long long pts=0;
    while(fgets(b,sizeof(b),f)){
        if(strncmp(b,"cur vpts=",9)==0){
            char *end=NULL;
            unsigned long long v=strtoull(b+9,&end,10);
            if(end!=b+9 && v>0)pts=v;
        }
    }
    fclose(f);return pts;
}
static int v13c1_teardown(v13c1_session *s){
    int failed=0;
    if(s->started){
        printf("V13D1_STOP_DEC_BEGIN_UP_SEC=%.3f\n",v13d1_now_sec());
        int rc=xioctl(s->vfd,TVIN_IOC_STOP_DEC,NULL);
        printf("V13D1_STOP_DEC_RC=%d STOP_DONE_UP_SEC=%.3f\n",rc,v13d1_now_sec());
        if(rc)failed=1;
        s->started=0;
    }
    if(s->route){int rc=vfm_write("rm " ROUTE);
        printf("V13D1_ROUTE_REMOVE_RC=%d\n",rc);if(rc)failed=1;s->route=0;}
    if(s->opened){int rc=xioctl(s->vfd,TVIN_IOC_CLOSE,NULL);
        printf("V13D1_CLOSE_VDIN_RC=%d\n",rc);if(rc)failed=1;s->opened=0;}
    if(s->vfd>=0){close(s->vfd);s->vfd=-1;}
    if(s->mem!=MAP_FAILED){munmap(s->mem,(size_t)s->dumb.size);s->mem=MAP_FAILED;}
    if(s->fb_added){uint32_t id=s->fb.fb_id;
        int rc=xioctl(s->dfd,DRM_IOCTL_MODE_RMFB,&id);
        printf("V13D1_RMFB_RC=%d\n",rc);if(rc)failed=1;s->fb_added=0;}
    if(s->created){struct drm_mode_destroy_dumb d={.handle=s->dumb.handle};
        int rc=xioctl(s->dfd,DRM_IOCTL_MODE_DESTROY_DUMB,&d);
        printf("V13D1_DESTROY_DUMB_RC=%d\n",rc);if(rc)failed=1;s->created=0;}
    return failed ? -1 : 0;
}
/* New RX gate: no guessed source format, no metadata-only rearm.
 * Four samples already confirmed the *transition* in the main guard;
 * here 3 coherent samples, min 340ms, and RX PHY stable are needed
 * for the newly reopened capture device. Non-matching formats reset
 * the streak and we wait rather than abort prematurely.
 */
static int v13c1_acquire(v13c1_session *s,rx_info *r,
                        struct tvin_info_s *info,int expected_profile){
    const double begin=v13d1_now_sec();
    struct tvin_parm_s parm={0};parm.index=0;parm.port=TVIN_PORT_HDMI0;
    s->vfd=open(VDIN,O_RDWR|O_CLOEXEC);
    if(s->vfd<0){perror("V13D1_OPEN_VDIN");return -1;}
    if(xioctl(s->vfd,TVIN_IOC_OPEN,&parm)){
        perror("V13D1_TVIN_IOC_OPEN");return -1;
    }
    s->opened=1;
    rx_info candidate={0},previous={0};int streak=0;
    for(unsigned i=0;i<V13D1_RX_RECHECK_LIMIT && !stop_requested;i++){
        memset(info,0,sizeof(*info));
        const int ready=xioctl(s->vfd,TVIN_IOC_G_SIG_INFO,info)==0 &&
            info->status==TVIN_SIG_STATUS_STABLE && info->fmt!=TVIN_SIG_FMT_NULL;
        const int coherent=read_rx_info(&candidate,false)==0;
        const int matching=ready && coherent &&
            v13c1_profile(&candidate)==expected_profile && v13d1_rx_phy_ready();
        if(matching){
            if(streak && same_timing(&candidate,&previous))streak++;
            else streak=1;
            previous=candidate;
            const double elapsed=(v13d1_now_sec()-begin)*1000.;
            if(streak>=3 && elapsed>=V13D1_RX_LOCK_MIN_MS){
                *r=candidate;
                printf("V13D1_TIME_STAGE=RX_RELOCK_DUR_MS VALUE=%.1f UP_SEC=%.3f SAMPLES=%d INTERVAL_MS=%u PHY_CONFIRMED=1\n",
                    elapsed,v13d1_now_sec(),streak,V13D1_RX_SAMPLE_MS);
                printf("V13D1_LOCK=PASS DIM=%dx%d RATE100=%d EOTF=%s FMT=%u\n",
                    r->h,r->v,r->rate100,r->eotf,(unsigned)info->fmt);
                return 0;
            }
        }else streak=0;
        sleep_ms(V13D1_RX_SAMPLE_MS);
    }
    printf("V13D1_LOCK_FAILED=1 UNKNOWN_OR_UNSTABLE_SIGNAL=1 EXPECTED_PROFILE=%d\n",expected_profile);
    return -1;
}
/* A minimum PLL/DRM settle time remains, but we do not sleep a blind 700ms
 * if TX has already reported the exact VIC/rate continuously.
 * This is only a control-plane check, NOT proof of optical HDMI sync.
 * End-to-end VPTS, VD1 geometry, RX PHY and EOTF release gates are unchanged.
 */
static int v13d1_tx_mode_match(const rx_info *r,const struct drm_mode_modeinfo *mode){
    FILE *fp=fopen(HDMI_TX,"r");if(!fp)return 0;
    char b[512],dim[64];
    snprintf(dim,sizeof(dim),"%dx%d",r->h,r->v);
    int match=0;
    while(fgets(b,sizeof(b),fp)){
        if(!strncmp(b,"VIC:",4) && strstr(b,dim) && strstr(b,mode->name))match=1;
    }
    fclose(fp);
    return match;
}
static int v13d1_wait_tx_barrier(const rx_info *r,const struct drm_mode_modeinfo *mode){
    const double begin=v13d1_now_sec();
    unsigned streak=0;int verified=0;
    while(!stop_requested){
        const double elapsed=(v13d1_now_sec()-begin)*1000.;
        if(v13d1_tx_mode_match(r,mode))streak++;
        else streak=0;
        if(streak>=V13D1_TX_READY_STREAK && elapsed>=V13D1_TX_MIN_SETTLE_MS){
            verified=1;break;
        }
        if(elapsed>=V13D1_TX_MAX_SETTLE_MS)break;
        sleep_ms(V13D1_TX_POLL_MS);
    }
    printf("V13D1_TIME_STAGE=TX_READY_BARRIER_MS VALUE=%.1f UP_SEC=%.3f TX_STREAK=%u VERIFIED=%d MIN_MS=%u MAX_MS=%u\n",
        (v13d1_now_sec()-begin)*1000.,v13d1_now_sec(),streak,verified,
        V13D1_TX_MIN_SETTLE_MS,V13D1_TX_MAX_SETTLE_MS);
    if(!verified)printf("V13D1_ABORT_TX_READY_BARRIER_TIMEOUT=1\n");
    return verified?0:-1;
}
static int v13c1_start(v13c1_session *s,int rearm,int expected_profile){
    double start_begin=v13d1_now_sec();
    struct tvin_info_s info={0};rx_info r={0};
    if(v13c1_acquire(s,&r,&info,expected_profile))return -1;
    /* A fresh RX format is checked *before* any DRM/KMS write. The
     * deliberate live trial only permits the exact 1080 -> 4K -> 1080 path. */
    int got_profile=v13c1_profile(&r);
    if(got_profile!=expected_profile){
        printf("V13D1_ABORT_UNEXPECTED_PROFILE=1 EXPECTED=%d ACTUAL=%d NO_MODESET_ATTEMPTED=1\n",
               expected_profile,got_profile);
        return -1;
    }
    struct drm_mode_modeinfo modes[MAX_MODES]={0},target={0};
    unsigned count=0;int connected=0;
    if(drm_modes(s->dfd,modes,&count,&connected))return -1;
    if(select_mode(&r,modes,count,&target))return -1;
    double setup_begin=v13d1_now_sec();
    s->dumb.width=target.hdisplay;s->dumb.height=target.vdisplay;s->dumb.bpp=32;
    if(xioctl(s->dfd,DRM_IOCTL_MODE_CREATE_DUMB,&s->dumb))return -1;
    s->created=1;
    if(s->dumb.pitch<s->dumb.width*4U ||
       s->dumb.size<(uint64_t)s->dumb.pitch*s->dumb.height)return -1;
    struct drm_mode_map_dumb map={.handle=s->dumb.handle};
    if(xioctl(s->dfd,DRM_IOCTL_MODE_MAP_DUMB,&map))return -1;
    s->mem=mmap(NULL,(size_t)s->dumb.size,PROT_READ|PROT_WRITE,MAP_SHARED,s->dfd,map.offset);
    if(s->mem==MAP_FAILED)return -1;
    memset(s->mem,0,(size_t)s->dumb.size);
    s->fb.width=s->dumb.width;s->fb.height=s->dumb.height;
    s->fb.pixel_format=DRM_FORMAT_ARGB8888;
    s->fb.handles[0]=s->dumb.handle;s->fb.pitches[0]=s->dumb.pitch;
    if(xioctl(s->dfd,DRM_IOCTL_MODE_ADDFB2,&s->fb))return -1;
    s->fb_added=1;
    struct drm_mode_crtc crtc={0};uint32_t con=HDMI_CONN;
    crtc.crtc_id=HDMI_CRTC;crtc.fb_id=s->fb.fb_id;
    crtc.mode_valid=1;crtc.mode=target;
    crtc.count_connectors=1;crtc.set_connectors_ptr=(uintptr_t)&con;
    if(xioctl(s->dfd,DRM_IOCTL_MODE_SETCRTC,&crtc))return -1;
    printf("V13D1_TIME_STAGE=DRM_FB_AND_MODESET_MS VALUE=%.1f UP_SEC=%.3f\n",
         (v13d1_now_sec()-setup_begin)*1000.,v13d1_now_sec());
    if(nac_apply_tx_color(s->dfd,HDMI_CONN,&target))return -1;
    /* D1: bounded adaptive TX readiness, still require a >=350ms floor.
     * Never use source EOTF as an early unmute proxy here.
     * The original geometry/EOTF/VPTS gates remain AFTER VDIN START. */
    if(v13d1_wait_tx_barrier(&r,&target))return -1;
    if(stop_requested)return -1;
    if(verify_tx_resolution(r.h,r.v)){
        printf("V13D1_TX_RESOLUTION_MISMATCH=1\n");return -1;
    }
    if(stop_requested)return -1;
    if(vfm_has_route()!=0){printf("V13D1_ROUTE_CONFLICT=1\n");return -1;}
    if(vfm_write("add " ROUTE " vdin0 amvideo"))return -1;
    s->route=1;
    if(vfm_has_route()!=1)return -1;
    struct tvin_parm_s parm={0};parm.index=0;parm.port=TVIN_PORT_HDMI0;parm.info=info;
    if(xioctl(s->vfd,TVIN_IOC_START_DEC,&parm))return -1;
    s->started=1;s->baseline=r;s->target=target;
    printf("V13D1_TIME_STAGE=START_TO_VDIN_ACTIVE_MS VALUE=%.1f UP_SEC=%.3f PROFILE=%d\n",
        (v13d1_now_sec()-start_begin)*1000.,v13d1_now_sec(),expected_profile);
    printf("V13D1_NATIVE_ACTIVE=1 PROFILE=%d MODE=%s REARM=%d\n",
        v13c1_profile(&r),target.name,rearm);
    if(rearm){
        double ready_begin=v13d1_now_sec();
        /* Require VPTS *progression* after VDIN START, not only the
         * existence of a possibly stale vframe index.  This still does not
         * prove visual first-frame presentation or zero dropped frames. */
        int advances=0,ready_consecutive=0;unsigned long long last_pts=0;
        for(int i=0;i<120 && !stop_requested;i++){
            rx_info now={0};struct tvin_info_s ti={0};
            int valid=xioctl(s->vfd,TVIN_IOC_G_SIG_INFO,&ti)==0 &&
                 ti.status==TVIN_SIG_STATUS_STABLE && ti.fmt!=TVIN_SIG_FMT_NULL &&
                 read_rx_info(&now,false)==0 && same_timing(&r,&now);
            unsigned long long pts=valid?v13d1_read_vpts():0;
            if(pts>0 && last_pts>0 && pts>last_pts)advances++;
            else if(!valid || !pts || (last_pts && pts<last_pts))advances=0;
            if(pts)last_pts=pts;
            int geometry_ok=valid && v13d1_video_geometry_ok(r.h,r.v);
            int tx_ok=valid && v13d1_tx_ready(r.h,r.v,expected_profile);
            int phy_ok=valid && v13d1_rx_phy_ready();
            if(advances>=3 && geometry_ok && tx_ok && phy_ok)ready_consecutive++;
            else ready_consecutive=0;
            if(ready_consecutive>=2){
                printf("V13D1_TIME_STAGE=POST_START_READY_GATE_MS VALUE=%.1f UP_SEC=%.3f PROFILE=%d\n",
                      (v13d1_now_sec()-ready_begin)*1000.,v13d1_now_sec(),expected_profile);
                printf("V13D1_VPTS_PROGRESS_GATE=PASS ADVANCES=%d LAST_PTS=%llu NOT_PIXEL_PROOF=1\n",
                       advances,last_pts);
                printf("V13D1_GEOMETRY_TX_GATE=PASS DIM=%dx%d PROFILE=%d STREAK=%d UP_SEC=%.3f NOT_HDMI_PIXEL_PROOF=1\n",
                       r.h,r.v,expected_profile,ready_consecutive,v13d1_now_sec());
                if(v13d1_mute(0,"MAIN_GATED_RELEASE"))return -1;
                return 0;
            }
            if(i%10==0)printf("V13D1_GATE_PENDING=1 VPTS=%d GEOMETRY=%d TX_META=%d UP_SEC=%.3f\n",
                advances,geometry_ok,tx_ok,v13d1_now_sec());
            sleep_ms(100);
        }
        printf("V13D1_FIRST_FRAME_PROXY=FAIL MUTE_WILL_BE_RELEASED_BY_CLEANUP=1\n");
        return -1;
    }
    return 0;
}
static int v13c1_follow_trial(const char *secarg){
    char *end=NULL;long duration=strtol(secarg,&end,10);
    if(!secarg[0] || *end || duration<80 || duration>440){
        fprintf(stderr,"V13D1_USAGE=--follow-trial [80..440]\n");return 2;}
    /* Deliberate authorization gate: refuse direct use until a separate
     * host-side watchdog is armed. Only the V13D1 wrapper may create it. */
    if(access(V13D1_ARM,F_OK)!=0){printf("V13D1_ABORT_REMOTE_WATCHDOG_NOT_ARMED=1\n");return 3;}
    if(system("systemctl is-active --quiet kodi.service >/dev/null 2>&1")==0){
        printf("V13D1_ABORT_KODI_STILL_ACTIVE=1\n");return 3;
    }
    if(access(V13D1_OWNER,F_OK)==0){printf("V13D1_ABORT_STALE_MUTE_OWNERSHIP=1\n");return 3;}
    if(vfm_has_route()!=0){printf("V13D1_ABORT_FOREIGN_ROUTE=1\n");return 3;}
    struct sigaction sa={0};sa.sa_handler=on_signal;sigemptyset(&sa.sa_mask);
    sigaction(SIGINT,&sa,NULL);sigaction(SIGTERM,&sa,NULL);
    sigaction(SIGHUP,&sa,NULL);sigaction(SIGALRM,&sa,NULL);
    alarm((unsigned)duration+20);
    int dfd=open(CARD,O_RDWR|O_CLOEXEC);if(dfd<0)return 4;
    int rc=1, mute_owned=0, transitions=0, hold_to_end=0, worker_started=0;
    v13c1_session session;v13c1_init(&session,dfd);
    if(xioctl(dfd,DRM_IOCTL_SET_MASTER,NULL)){
        if(errno!=EINVAL){perror("V13D1_DRM_MASTER");goto done;}
        printf("V13D1_DRM_MASTER_EINVAL_UNCERTAIN=1\n");
    }
    printf("V13D1_TRIAL_STARTED=1 UP_SEC=%.3f MAX_SEC=%ld MAX_REARMS=%d POLL_MS=%u FORMAT_GATE=1080SDR_OR_4K24PQ_TWO_CYCLES\n",
        v13d1_now_sec(),duration,V13D1_MAX_REARMS,V13D1_POLL_MS);
    if(v13c1_start(&session,0,1))goto done;
    const int initial_profile=v13c1_profile(&session.baseline);
    /* This trial starts on the 1080p60 SDR player menu. In case the
     * source changed after the host probe, abort before a KMS mode write. */
    if(initial_profile!=1){
        printf("V13D1_ABORT_INITIAL_PROFILE_NOT_1080P_SDR=1 PROFILE=%d\n",initial_profile);
        goto done;
    }
    if(v13d1_worker_start())goto done;
    worker_started=1;
    v13d1_arm(1);
    v13b_guard guard;v13b_guard_init(&guard,as_timing(&session.baseline));
    struct timespec monotonic_start={0},monotonic_now={0};
    if(clock_gettime(CLOCK_MONOTONIC,&monotonic_start)!=0)goto done;
    unsigned ticks=0, recovered=0,phy_bad_streak=0,prelock_streak=0;
    while(!stop_requested){
        if(clock_gettime(CLOCK_MONOTONIC,&monotonic_now)!=0)goto done;
        if(monotonic_now.tv_sec-monotonic_start.tv_sec>=duration)break;
        sleep_ms(V13D1_POLL_MS);if(stop_requested)break;ticks++;
        rx_info sample={0};struct tvin_info_s ti={0};
        unsigned hw_a=0,hw_b=0;
        int hw_a_ok=v13d1_hwinfo_read(&hw_a);
        int ioctl_ok=xioctl(session.vfd,TVIN_IOC_G_SIG_INFO,&ti)==0;
        int rxinfo_ok=read_rx_info(&sample,false)==0;
        int hw_b_ok=v13d1_hwinfo_read(&hw_b);
        int live=ioctl_ok && ti.status==TVIN_SIG_STATUS_STABLE &&
                 ti.fmt!=TVIN_SIG_FMT_NULL && rxinfo_ok;
        int hw_consistent=hw_a_ok && hw_b_ok;
        if(atomic_load(&v13d1_guard.fast_failure)){
            printf("V13D1_ABORT_FAST_WORKER_FAILURE=1\n");goto done;
        }
        mute_owned=v13d1_mute_held();
        v13b_timing timing=as_timing(&sample);
        unsigned prev_candidate=guard.candidate_count;
        v13b_action act=v13b_guard_observe(&guard,live,&timing);
        /* V13B legacy guard reaches HARD LOSS at 12 samples. At the new
         * 200ms cadence that would be only 2.4sec; keep the previous ~6s
         * confirmation budget without changing the validated V13B module. */
        if(act==V13B_LOSS_CONFIRMED &&
           guard.invalid_count<V13D1_LOSS_CONFIRM_TICKS)act=V13B_HOLD;
        int expected_next_profile=(transitions%2==0)?2:1;
        int early_timing_candidate=(guard.candidate_count>=1 && live &&
             v13d1_expected_timing(&guard.candidate,expected_next_profile));
        /* This independent pre-mask does not alter the four-sample timing
         * confirmation or its six-second hard-loss threshold. */
        if(v13d1_phy_bad(live,hw_a,hw_b,hw_consistent))phy_bad_streak++;
        else phy_bad_streak=0;
        if(v13d1_prelock_new(live,rxinfo_ok,hw_a,hw_b,hw_consistent,
                             &timing,expected_next_profile))prelock_streak++;
        else prelock_streak=0;
        int phy_early=(phy_bad_streak>=V13D1_PHY_BAD_TICKS);
        int prelock_early=(prelock_streak>=V13D1_PRELOCK_TICKS);
        /* A sustained RX invalid streak, or coherent changed timing, can
         * acquire mute. One metadata pulse or one transient invalid sample
         * must NOT blank the picture. The guard still independently confirms
         * changes before it tears down VDIN. */
        if(act==V13B_HOLD && !mute_owned &&
           (v13d1_protect_now(&guard,live,expected_next_profile) ||
            phy_early || prelock_early)){
            const char *reason=early_timing_candidate?"VALID_NEW_TIMING":
                (prelock_early?"PRELOCK_NEW_TIMING":
                (phy_early?"RX_PHYSICAL_UNLOCK":"PERSISTENT_RX_INVALID"));
            if(v13d1_mute(1,"MAIN_FALLBACK"))goto done;
            mute_owned=1;
            printf("V13D1_EARLY_MUTE=ON REASON=%s CANDIDATE=%u LOSS=%u PHY_STREAK=%u PRELOCK_STREAK=%u HW_A=%x HW_B=%x UP_SEC=%.3f NEXT_PROFILE=%d\n",
                   reason,guard.candidate_count,guard.invalid_count,
                   phy_bad_streak,prelock_streak,hw_a,hw_b,v13d1_now_sec(),
                   expected_next_profile);
        }
        if(act==V13B_KEEP){
            if(mute_owned && prev_candidate){recovered=0;}
            if(mute_owned && ++recovered>=5 &&
               v13d1_video_geometry_ok(session.baseline.h,session.baseline.v) &&
               v13d1_tx_ready(session.baseline.h,session.baseline.v,
                              v13c1_profile(&session.baseline)) &&
               v13d1_rx_phy_ready()){
                if(v13d1_mute(0,"MAIN_GATED_RELEASE"))goto done;
                mute_owned=0;recovered=0;
                v13d1_arm(1);
                printf("V13D1_RECOVERED_SAME_TIMING_NO_REARM=1\n");
            }
        }else recovered=0;
        if(ticks%25==0){
            printf("V13D1_LIVE_TICK=%u RX_STABLE=%d CANDIDATE=%u LOSS=%u TRANSITIONS=%d\n",
                ticks,live,guard.candidate_count,guard.invalid_count,transitions);
        }
        if(act==V13B_SWITCH_CONFIRMED){
            printf("V13D1_CONFIRMED_TIMING_CHANGE=1 FROM=%dx%d TO=%dx%d RATE100=%d UP_SEC=%.3f\n",
                session.baseline.h,session.baseline.v,sample.h,sample.v,sample.rate100,v13d1_now_sec());
        }else if(act==V13B_LOSS_CONFIRMED){
            printf("V13D1_CONFIRMED_RX_LOSS=1 SAMPLES=%u UP_SEC=%.3f\n",
                   guard.invalid_count,v13d1_now_sec());
        }else continue;
        double rearm_begin=v13d1_now_sec();
        if(!mute_owned){if(v13d1_mute(1,"MAIN_FALLBACK"))goto done;mute_owned=1;}
        v13d1_arm(0); /* Never interpret expected CLOSE/OPEN as a physical edge. */
        if(v13c1_teardown(&session)!=0){
            printf("V13D1_FAIL_TEARDOWN_ERRORS_DO_NOT_REARM=1\n");goto done;}
        if(vfm_has_route()!=0){printf("V13D1_FAIL_ROUTE_CLEANUP_UNVERIFIED=1\n");goto done;}
        if(transitions>=V13D1_MAX_REARMS){
            printf("V13D1_MAX_REARMS_REACHED=1\n");goto done;}
        /* The source may still be transitioning; wait for up to 2 controlled
         * reopen attempts, never trigger a hotplug or player action. */
        int ready=0;
        printf("V13D1_EXPECTED_NEXT_PROFILE=%d AFTER_TRANSITIONS=%d\n",
               expected_next_profile,transitions);
        for(int attempt=1;attempt<=2 && !stop_requested;attempt++){
            v13c1_init(&session,dfd);sleep_ms(400);
            printf("V13D1_REARM_ATTEMPT=%d\n",attempt);
            if(v13c1_start(&session,1,expected_next_profile)==0){ready=1;break;}
            if(v13c1_teardown(&session)!=0){
                printf("V13D1_FAIL_ATTEMPT_CLEANUP=1\n");goto done;}
        }
        if(!ready){printf("V13D1_ABORT_REARM_FAILED=1\n");goto done;}
        mute_owned=v13d1_mute_held();
        if(mute_owned){printf("V13D1_NEW_ROUTE_STILL_MUTED=1\n");goto done;}
        transitions++;
        printf("V13D1_REARM_COMPLETED=1 COUNT=%d PROFILE=%d\n",
             transitions,v13c1_profile(&session.baseline));
        printf("V13D1_TIME_STAGE=CONFIRM_TO_RELEASE_MS VALUE=%.1f UP_SEC=%.3f EDGE=%d\n",
             (v13d1_now_sec()-rearm_begin)*1000.,v13d1_now_sec(),transitions);
        v13b_guard_init(&guard,as_timing(&session.baseline));
        ticks=0;phy_bad_streak=0;prelock_streak=0;
        /* The bounded four-edge trial has no handler for a fifth rearm. In V13C7,
         * FAST_ARM=1 here allowed a late unlock to acquire USER_MUTE, then
         * the 12s final hold did not service its recovery. Disarm and join
         * the worker BEFORE entering final hold; never release an unverified
         * held mute, and never let a late trigger race with our decision. */
        if(transitions==V13D1_MAX_REARMS &&
           v13c1_profile(&session.baseline)==1){
            v13d1_arm(0);
            if(worker_started){v13d1_worker_stop();worker_started=0;}
            if(v13d1_mute_held()){
                printf("V13D1_ABORT_FINAL_HOLD_MUTE_UNEXPECTED=1\n");
                goto done;
            }
            printf("V13D1_FINAL_HOLD_GUARD=DISARMED WORKER_STOPPED=1\n");
            hold_to_end=1;
            for(int i=0;i<24 && !stop_requested;i++)sleep_ms(500);
            break;
        }
        /* More transitions remain: do not disarm before the fourth confirmed edge. */
        v13d1_arm(1);
    }
    if(hold_to_end)printf("V13D1_FINAL_1080_HOLD=12_SECONDS_REQUESTED\n");
    if(!stop_requested && transitions==V13D1_MAX_REARMS && hold_to_end){
        rc=0;printf("V13D1_NATIVE_FOLLOW_COMPLETED=1 TRANSITIONS=%d\n",transitions);
    }else{
        rc=22;printf("V13D1_EXPECTED_FOUR_EDGES_NOT_COMPLETE=1 TRANSITIONS=%d HOLD=%d\n",
                     transitions,hold_to_end);
    }
done:
    if(worker_started)v13d1_worker_stop();
    mute_owned=v13d1_mute_held();
    if(v13c1_teardown(&session)!=0 && rc==0)rc=7;
    if(mute_owned || access(V13D1_OWNER,F_OK)==0){
        if(v13d1_mute(0,"MAIN_GATED_RELEASE"))printf("V13D1_EMERGENCY_RELEASE_NEEDED=1\n");
    }
    close(dfd);
    printf("V13D1_EXIT_RC=%d TRANSITIONS=%d UP_SEC=%.3f\n",rc,transitions,v13d1_now_sec());
    return rc;
}
