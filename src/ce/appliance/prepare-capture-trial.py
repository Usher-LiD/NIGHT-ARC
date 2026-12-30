"""Let the opt-in trial use one foreground session for capture and display."""
from pathlib import Path


def replace(path, old, new):
    file = Path(path)
    source = file.read_text()
    if source.count(old) != 1:
        raise ValueError(old)
    file.write_text(source.replace(old, new))


main = "src/v13d1_auto.c"
follow = "src/v13d1_follow.inc"
# For external CE 4K50/60 YUV420 modes, T7 reports horizontal sample counts
# (<=2048), while DRM modes are expressed in full horizontal pixels.
if "bool rx420" not in Path(main).read_text():
    replace(main, 'rx_info tmp={0};', 'rx_info tmp={0}; bool rx420=false;')
    anchor = 'if (!strcmp(s,"Color Space: 1-YUV422")) tmp.rx_yuv422=1;'
    replace(main, anchor, anchor + '\n            if (!strcmp(s,"Color Space: 3-YUV420")) rx420=true;')
    anchor = '        if(verbose)printf("RX_INFO_PATH='
    replace(main, anchor, '''        if (rx420 && tmp.v>=2160 && tmp.h<=2048) {
            tmp.h *= 2;
            if (tmp.ht<4000) tmp.ht *= 2;
        }
''' + anchor)
replace(main, '|| !strcmp(argv[1],"--owner-current")))',
        '|| !strcmp(argv[1],"--owner-current") || !strcmp(argv[1],"--foreground-current")))')
replace(main, 'capture_current = !strcmp(argv[1],"--owner-current");',
        '''appliance = !strcmp(argv[1],"--foreground-current");
        if (appliance) osd_profile = 99;
        capture_current = appliance || !strcmp(argv[1],"--owner-current");''')
replace("src/v13d1-owner.inc", "if (v13c1_acquire(s, &r, &info, 2))", "if (v13c1_acquire(s, &r, &info, 99))")
replace(follow, "if (capture_current) {", "if (capture_current && !appliance) {")
anchor = "static int v13c1_start("
replace(follow, anchor, "static int wait_foreground_reader(v13c1_session *, const rx_info *);\n" + anchor)
anchor = "if (stop_requested || !capture_armed || read_rx_info(&live,false)"
replace(follow, anchor, """if (wait_foreground_reader(s, &r)) return -1;
        """ + anchor)
anchor = '#include "keyboard-osd.inc"'
replace(follow, anchor, anchor + '''
static int wait_foreground_reader(v13c1_session *s, const rx_info *rx)
{
    if (!appliance || !capture_current) return 0;
    const char *ready = getenv("NIGHT_ARC_READER_READY");
    if (!ready || !*ready) return -1;
    s->baseline = *rx;
    if (s_panel_requested() && panel_pid<=0 && open_overlay(s)) return -1;
    presenter_tick(s);
    if (presenter_pid <= 0) return -1;
    for (int i=0; i<300 && !stop_requested; ++i) {
        FILE *fp = fopen(ready, "r");
        if (fp) {
            unsigned long long epoch = 0;
            int valid = fscanf(fp,"%llu",&epoch)==1 && epoch==capture_epoch;
            fclose(fp);
            return valid ? 0 : -1;
        }
        if (errno != ENOENT) return -1;
        sleep_ms(50);
    }
    return -1;
}
''')
start = "if(v13c1_start(&session,0,osd_profile ? osd_profile : 1))goto done;"
replace(follow, start, '''if (appliance && capture_current && (capture_prepare(&session) || stop_requested)) goto done;
    ''' + start + '''
    if (appliance && capture_current) {
        if (capture_verify_started()) goto done;
        printf("NAC_OWNER_WRITER_STARTED epoch=%llu\\n", capture_epoch);
        fflush(stdout);
    }''')
# This trial owns one epoch. A signal change must tear it down without
# rearming another writer or opening a new pool on the old epoch.
replace(follow, "if (expected_next_profile != 2 || transitions ||",
        "if (appliance || expected_next_profile != 2 || transitions ||")
replace(follow, "if(!appliance && elapsed>=duration)break;",
        "if((!appliance || (capture_current && !playback)) && elapsed>=duration)break;")
replace(follow, "char *end=NULL;long duration=strtol(secarg,&end,10);",
        '''const char *session_mode = getenv("NIGHT_ARC_PLAYBACK");
    bool playback = appliance && capture_current && session_mode && !strcmp(session_mode,"1");
    char *end=NULL;long duration=strtol(secarg,&end,10);''')
# The foreground capture supervisor terminates a single stable timing after
# checking the reader, audit and final flip. The four-edge test is independent.
anchor = "    if(hold_to_end)printf("
replace(follow, anchor, """    if(appliance && capture_current && stop_requested && transitions==0){
        rc=0;
        goto done;
    }
""" + anchor)

# Select the movie owner at a confirmed input transition, before opening a
# native movie route or issuing its modeset. Code 78 is returned only after
# the menu owner released its resources. The original entry points are kept
# for diagnostics and for native fallback after a movie setup failure.
anchor = "static int v13c1_start("
replace(follow, anchor, '''static int film_entry;
static int film_kind;
static void nac_vpp_read_policy(int *force_vpp, int *auto_allm, int *map_en)
{
    *force_vpp = 0; *auto_allm = 0; *map_en = 0;
    const char *p = getenv("NAC_VPP_POLICY_PATH");
    FILE *fp = fopen(p && *p ? p : "/run/night-arc/vpp-policy.env", "r");
    if (fp) {
        char line[128];
        while (fgets(line, sizeof(line), fp)) {
            if (!strncmp(line, "VPP_MODE=force", 14)) *force_vpp = 1;
            else if (!strncmp(line, "VPP_MODE=auto_allm", 18)) *auto_allm = 1;
            else if (!strncmp(line, "MAPPING_ENABLED=1", 17)) *map_en = 1;
        }
        fclose(fp);
        return;
    }
    if (p && *p) return;
    fp = fopen("/storage/.config/night-arc/vpp-low-latency", "r");
    if (fp) {
        char mode[32] = {0};
        if (fscanf(fp, "%31s", mode) == 1) {
            if (!strcmp(mode, "force")) *force_vpp = 1;
            else if (!strcmp(mode, "auto_allm")) *auto_allm = 1;
        }
        fclose(fp);
    }
    const char *rp = getenv("NAC_MAPPING_REQ_PATH");
    if (access(rp && *rp ? rp : "/run/night-arc-mapping-request", F_OK) == 0)
        *map_en = 1;
}
static void nac_clear_hdcp_latch(void)
{
    const char *latch = getenv("NAC_HDCP_LATCH_PATH");
    unlink(latch && *latch ? latch : "/run/night-arc/hdcp-session-latched");
}
static void nac_hdcp_read_diag(int *hdcp_active, int *hdcp_sts_only, int *allm_active)
{
    *hdcp_active = 0; *hdcp_sts_only = 0; *allm_active = 0;
    const char *latch = getenv("NAC_HDCP_LATCH_PATH");
    if (access(latch && *latch ? latch : "/run/night-arc/hdcp-session-latched", F_OK) == 0)
        *hdcp_active = 1;
    const char *dp = getenv("NAC_HDCP_DIAG_PATH");
    FILE *fp = fopen(dp && *dp ? dp : "/sys/class/hdmirx/hdmirx0/nac_hdcp_diag", "r");
    if (fp) {
        char line[96];
        int v = 0;
        while (fgets(line, sizeof(line), fp)) {
            if (sscanf(line, "hdcp_sts=%d", &v) == 1 && v > 0) { *hdcp_active = 1; *hdcp_sts_only = 1; }
            else if (sscanf(line, "handshake_active=%d", &v) == 1 && v > 0) *hdcp_active = 1;
            else if (sscanf(line, "allm=%d", &v) == 1 && v > 0) *allm_active = 1;
        }
        fclose(fp);
        return;
    }
    const char *ip = getenv("NAC_RX_INFO_PATH");
    fp = fopen(ip && *ip ? ip : "/sys/class/hdmirx/hdmirx0/info", "r");
    if (fp) {
        char line[160];
        int st = 0;
        while (fgets(line, sizeof(line), fp)) {
            if (value_after_colon(trim(line), "HDCP22 state", &st) && (st & 2)) {
                *hdcp_active = 1;
                *hdcp_sts_only = 1;
            } else if (value_after_colon(trim(line), "HDCP14 state", &st) && (st & 2)) {
                *hdcp_active = 1;
                *hdcp_sts_only = 1;
            }
        }
        fclose(fp);
    }
}
static int nac_vpp_lldv_dtm_cfg(void)
{
    const char *cp = getenv("NAC_VPP_CFG_PATH");
    FILE *fp = fopen(cp && *cp ? cp : "/sys/class/amvecm/nac_vpp_cfg", "r");
    if (!fp) return 0;
    char tok[64];
    int en = 0, ll = 0, v = 0;
    while (fscanf(fp, "%63s", tok) == 1) {
        if (sscanf(tok, "enable=%d", &v) == 1) en = v;
        else if (sscanf(tok, "lldv_dtm=%d", &v) == 1) ll = v;
    }
    fclose(fp);
    return (en && ll) ? 1 : 0;
}
static int nac_vpp_tvled_dtm_cfg(void)
{
    const char *cp = getenv("NAC_VPP_CFG_PATH");
    FILE *fp = fopen(cp && *cp ? cp : "/sys/class/amvecm/nac_vpp_cfg", "r");
    if (!fp) return 0;
    char tok[64];
    int en = 0, tv = 0, v = 0;
    while (fscanf(fp, "%63s", tok) == 1) {
        if (sscanf(tok, "enable=%d", &v) == 1) en = v;
        else if (sscanf(tok, "tvled_dtm=%d", &v) == 1) tv = v;
    }
    fclose(fp);
    return (en && tv) ? 1 : 0;
}
static int nac_rx_is_tvled_std(const rx_info *r)
{
    if (!r || r->rx_yuv422 || !(r->rx_rgb || r->rx_cs == 0 || r->rx_cs == 2))
        return 0;
    const char *hp = getenv("NAC_RX_HDR_PATH");
    FILE *f = fopen(hp && *hp ? hp : "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status", "r");
    if (!f) return 0;
    char hdr[64] = {0};
    int ok = (fscanf(f, "%63s", hdr) == 1 && !strcmp(hdr, "DolbyVision-Std"));
    fclose(f);
    return ok;
}
static void nac_clear_manual_passthrough_override(void)
{
    const char *mp = getenv("NAC_MANUAL_PASSTHROUGH_PATH");
    unlink(mp && *mp ? mp : "/run/night-arc/manual-passthrough-override");
}
static int nac_vpp_default_mapping_enabled(void)
{
    const char *mp = getenv("NAC_MANUAL_PASSTHROUGH_PATH");
    if (access(mp && *mp ? mp : "/run/night-arc/manual-passthrough-override", F_OK) == 0)
        return 0;
    const char *p = getenv("NAC_VPP_POLICY_PATH");
    FILE *fp = fopen(p && *p ? p : "/run/night-arc/vpp-policy.env", "r");
    if (!fp) return 0;
    char line[128];
    int def_map = 0;
    while (fgets(line, sizeof(line), fp)) {
        if (!strncmp(line, "DEFAULT_MAPPING=1", 17)) def_map = 1;
        else if (!strncmp(line, "DEFAULT_MAPPING=0", 17)) def_map = 0;
    }
    fclose(fp);
    return def_map;
}
static void nac_vpp_reset_mapping_if_unpreserved(void)
{
    const char *pp = getenv("NAC_PRESERVE_MAPPING_PATH");
    if (access(pp && *pp ? pp : "/run/nac-preserve-mapping.until", F_OK) == 0) return;
    const char *rp = getenv("NAC_MAPPING_REQ_PATH");
    const char *req_file = (rp && *rp) ? rp : "/run/night-arc-mapping-request";
    int fv = 0, aa = 0, me = 0;
    nac_vpp_read_policy(&fv, &aa, &me);
    if (access(req_file, F_OK) != 0 && !nac_vpp_lldv_dtm_cfg() && !nac_vpp_tvled_dtm_cfg() && !me)
        return;
    unlink(req_file);
    const char *cp = getenv("NAC_VPP_CFG_PATH");
    FILE *fp = fopen(cp && *cp ? cp : "/sys/class/amvecm/nac_vpp_cfg", "w");
    if (fp) {
        fputs("enable=0 lldv_dtm=0 tvled_dtm=0\\n", fp);
        fclose(fp);
    }
}
static void nac_vpp_arm_default_mapping_if_needed(int is_hdr, int is_ll, int is_tv_led)
{
    if (!is_hdr && !is_ll && !is_tv_led) {
        nac_vpp_reset_mapping_if_unpreserved();
        return;
    }
    const char *pp = getenv("NAC_PRESERVE_MAPPING_PATH");
    int preserved = access(pp && *pp ? pp : "/run/nac-preserve-mapping.until", F_OK) == 0;
    if (!preserved && !nac_vpp_default_mapping_enabled()) {
        nac_vpp_reset_mapping_if_unpreserved();
        return;
    }
    const char *rp = getenv("NAC_MAPPING_REQ_PATH");
    const char *req_file = (rp && *rp) ? rp : "/run/night-arc-mapping-request";
    int fd = open(req_file, O_WRONLY | O_CREAT, 0644);
    if (fd >= 0) close(fd);
    const char *cp = getenv("NAC_VPP_CFG_PATH");
    FILE *fp = fopen(cp && *cp ? cp : "/sys/class/amvecm/nac_vpp_cfg", "w");
    if (fp) {
        fprintf(fp, "enable=1 lldv_dtm=%d tvled_dtm=%d\\n",
                is_ll ? 1 : 0, (!is_ll && is_tv_led) ? 1 : 0);
        fclose(fp);
    }
}
static int nac_gpu_fallback_latched(void)
{
    /* Same rule as backend._gpu_fallback_vpp_latched(): latch counts only for the
     * exact input timing it was written for (WxV_iI_hzR). */
    const char *fbp = getenv("NAC_GPU_FALLBACK_VPP_PATH");
    FILE *fp = fopen(fbp && *fbp ? fbp : "/run/night-arc/gpu-fallback-vpp", "r");
    if (!fp) return 0;
    int lw = 0, lh = 0, li = 0, lhz = 0;
    int n = fscanf(fp, "%dx%d_i%d_hz%d", &lw, &lh, &li, &lhz);
    fclose(fp);
    if (n != 4) return 0;
    const char *ip = getenv("NAC_RX_INFO_PATH");
    FILE *fi = fopen(ip && *ip ? ip : "/sys/class/hdmirx/hdmirx0/info", "r");
    if (!fi) return 0;
    char line[160];
    int w = -1, h = -1, inter = 0, rate = 0, v = 0;
    while (fgets(line, sizeof(line), fi)) {
        char *s = trim(line);
        if (value_after_colon(s, "Hactive", &v)) w = v;
        else if (value_after_colon(s, "Vactive", &v)) h = v;
        else if (value_after_colon(s, "Interlace", &v)) inter = v;
        else if (value_after_colon(s, "Frame Rate", &v)) rate = v;
    }
    fclose(fi);
    if (w != lw || h != lh || inter != li || rate <= 0) return 0;
    return abs(rate - lhz * 100) <= 60;
}
static bool nac_vpp_blocks_film_owner(void)
{
    int force_vpp = 0, auto_allm = 0, map_en = 0;
    int hdcp_on = 0, hdcp_sts = 0, allm_on = 0;
    if (nac_gpu_fallback_latched())
        return true;
    nac_vpp_read_policy(&force_vpp, &auto_allm, &map_en);
    if (force_vpp) return true;
    nac_hdcp_read_diag(&hdcp_on, &hdcp_sts, &allm_on);
    if (hdcp_on || (auto_allm && allm_on)) return true;
    return false;
}
static int nac_hdr_policy_forced_sdr(void)
{
    const char *p = getenv("NAC_HDR_POLICY_PATH");
    FILE *fp = fopen(p && *p ? p : "/sys/module/aml_media/parameters/hdr_policy", "r");
    if (!fp) return 0;
    char buf[16] = {0};
    int ok = fscanf(fp, "%15s", buf) == 1 && !strcmp(buf, "2");
    fclose(fp);
    return ok;
}
static bool select_film_owner(const rx_info *r)
{
    if (!appliance || capture_current || !getenv("NIGHT_ARC_SELECT_FILM") ||
        getenv("NIGHT_ARC_SKIP_INITIAL_FILM") ||
        r->interlace != 0 ||
        nac_vpp_blocks_film_owner() ||
        !((r->h == 3840 && r->v == 2160) || (r->h == 2560 && r->v == 1440) || (r->h == 1920 && r->v == 1080)) ||
        r->rate100 < 2390 || r->rate100 > 3005)
        return false;
    const char *hp = getenv("NAC_RX_HDR_PATH");
    FILE *f = fopen(hp && *hp ? hp : "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status", "r");
    if (!f) return false;
    char hdr[64] = {0};
    bool valid = fscanf(f, "%63s", hdr) == 1;
    fclose(f);
    film_kind = 0;
    if (valid && r->rx_yuv422 && (v13c1_profile(r)==2 || v13c1_profile(r)==4) &&
        (!strcmp(hdr, "HDR10-GAMMA_ST2084") ||
         (getenv("NAC_HDR10PLUS_QUEUE") && !strcmp(hdr, "HDR10Plus"))))
        film_kind = 78;
    if (valid && r->rx_yuv422 && getenv("NIGHT_ARC_LL422_PLAYER") &&
        !strcmp(hdr, "DolbyVision-Lowlatency"))
        film_kind = 79;
    if (valid && !r->rx_yuv422 && (r->rx_rgb || r->rx_cs == 0 || r->rx_cs == 2) &&
        getenv("NIGHT_ARC_LL422_PLAYER") && !strcmp(hdr, "DolbyVision-Std") &&
        !tv_led_wanted(r))
        film_kind = 79;
    return film_kind != 0;
}
''' + anchor)
anchor = "    int got_profile=v13c1_profile(&r);"
replace(follow, anchor, '''    if (select_film_owner(&r)) { film_entry=true; return -1; }
''' + anchor)
anchor = "        double rearm_begin=v13d1_now_sec();"
replace(follow, anchor, '''        unsetenv("NIGHT_ARC_SKIP_INITIAL_FILM");
        int was_internal_rearm = nac_internal_rearm;
        nac_internal_rearm = 0;
        if(act==V13B_SWITCH_CONFIRMED && live && select_film_owner(&sample)){
            if(appliance && !capture_current){
                if(!was_internal_rearm){
                    nac_clear_hdcp_latch();
                    nac_vpp_reset_mapping_if_unpreserved();
                }
            }
            film_entry=true; goto done;
        }
        if(appliance && !capture_current && !was_internal_rearm &&
           (act==V13B_LOSS_CONFIRMED || act==V13B_SWITCH_CONFIRMED)){
            nac_clear_hdcp_latch();
            if(act==V13B_SWITCH_CONFIRMED && live){
                int np=v13c1_profile(&sample);
                int nll=v13d1_rx_is_lldv();
                int ntv=nac_rx_is_tvled_std(&sample);
                int nhdr=(nll || ntv || np==2 || np==4 || np==5) ? 1 : 0;
                if(!nhdr && !ntv && (np==1 || np==3)) nac_clear_manual_passthrough_override();
                nac_vpp_arm_default_mapping_if_needed(nhdr, nll, ntv);
            }else{
                nac_vpp_reset_mapping_if_unpreserved();
            }
            sess_had_hdr=0; sdr_exit_cnt=0; hdr_enter_cnt=0;
        }
''' + anchor)
anchor = "if(v13c1_start(&session,1,expected_next_profile)==0){ready=1;break;}"
replace(follow, anchor, anchor + "\n            if(film_entry)goto done;")
replace(follow, "if(v13c1_start(&session,1,expected_next_profile)==0){ready=1;break;}",
        "if(v13c1_start(&session,1,expected_next_profile)==0){sess_rx_lldv=v13d1_rx_is_lldv();sess_rx_tvled=nac_rx_is_tvled_std(&session.baseline);sess_rx_cs=session.baseline.rx_cs;sess_lldv_dtm=nac_vpp_lldv_dtm_cfg();sess_tvled_dtm=nac_vpp_tvled_dtm_cfg();nac_hdcp_read_diag(&d_ha,&sess_hdcp_sts,&d_al);(void)nac_pick_tx_color(&session.target,&sess_tx_cs,&sess_tx_depth);prev_vpp_block=nac_vpp_blocks_film_owner()?1:0;lldv_rearm_cnt=lldv_enter_cnt=lldv_exit_cnt=tvled_rearm_cnt=hdcp_rearm_cnt=tx_color_cnt=sdr_exit_cnt=hdr_enter_cnt=rx_cs_cnt=0;{int bp=v13c1_profile(&session.baseline);sess_had_hdr=(sess_rx_lldv||sess_rx_tvled||bp==2||bp==4||bp==5)?1:0;}ready=1;break;}")
replace(
    follow,
    'int allow_sdr=((profile==2 || profile==4) && sdr_sink && !strcmp(sdr_sink,"1")) || lldv;',
    'int fv=0,aa=0,me=0; if(appliance)nac_vpp_read_policy(&fv,&aa,&me);\n'
    '    int tvled_vpp=nac_vpp_tvled_dtm_cfg();\n'
    '    int allow_sdr=((profile==2 || profile==4 || profile==5) && ((sdr_sink && !strcmp(sdr_sink,"1")) || (appliance && (nac_hdr_policy_forced_sdr() || me)))) || lldv || tvled_vpp;',
)
replace(
    follow,
    '(lldv && (strstr(b,"DV-LL") || strstr(b,"HDR10")))',
    '(lldv && (strstr(b,"DV-LL") || strstr(b,"HDR10"))) ||\n               (tvled_vpp && (strstr(b,"SDR") || strstr(b,"HDR10")))',
)
replace(
    follow,
    '(lldv && (strstr(b,"BT.709") || strstr(b,"BT.2020")))',
    '(lldv && (strstr(b,"BT.709") || strstr(b,"BT.2020"))) ||\n               (tvled_vpp && (strstr(b,"BT.709") || strstr(b,"BT.2020")))',
)
replace(
    follow,
    'if(lldv && unknown_color){',
    'if((lldv || tvled_vpp) && unknown_color){',
)
# HDR metadata can arrive after the new native timing is already visible.
# The native OSD stays unavailable until the movie owner takes this signal.
anchor = "    unsigned ticks=0, recovered=0,"
replace(follow, anchor, "    unsigned film_samples=0;\n" + anchor)
# SDR menus and HDR movies can have the same geometry and cadence. The
# hardware switches its output EOTF without reopening VDIN in that case.
# Qualify unmuting against consecutive samples of the live native profile.
anchor = "    unsigned film_samples=0;"
replace(follow, anchor, "    int recovery_profile=0;\n    int sess_rx_lldv=v13d1_rx_is_lldv();\n    int sess_rx_tvled=nac_rx_is_tvled_std(&session.baseline);\n    int sess_rx_cs=session.baseline.rx_cs, rx_cs_cnt=0;\n    int sess_lldv_dtm=nac_vpp_lldv_dtm_cfg(), lldv_rearm_cnt=0, lldv_enter_cnt=0, lldv_exit_cnt=0;\n    int sess_tvled_dtm=nac_vpp_tvled_dtm_cfg(), tvled_rearm_cnt=0;\n    int sess_tx_cs=-1, sess_tx_depth=-1, tx_color_cnt=0;\n    int d_ha=0, sess_hdcp_sts=0, d_al=0, hdcp_rearm_cnt=0;\n    int prev_vpp_block=nac_vpp_blocks_film_owner()?1:0;\n    int nac_internal_rearm=0, sdr_exit_cnt=0, hdr_enter_cnt=0;\n    int sess_had_hdr=(sess_rx_lldv || sess_rx_tvled || initial_profile==2 || initial_profile==4 || initial_profile==5) ? 1 : 0;\n    (void)nac_pick_tx_color(&session.target,&sess_tx_cs,&sess_tx_depth);\n    nac_hdcp_read_diag(&d_ha,&sess_hdcp_sts,&d_al);\n" + anchor)
anchor = "            if(mute_owned && prev_candidate){recovered=0;}"
replace(follow, anchor, '''            int profile=v13c1_profile(&session.baseline);
            if(appliance && !capture_current)profile=v13c1_profile(&sample);
            if(prev_candidate || profile!=recovery_profile)recovered=0;
            recovery_profile=profile;''')
anchor = "if(mute_owned && ++recovered>=5 &&"
replace(follow, anchor, "if(mute_owned && profile && ++recovered>=5 &&")
anchor = "v13c1_profile(&session.baseline)) &&\n               v13d1_rx_phy_ready()"
replace(follow, anchor, "profile) &&\n               v13d1_rx_phy_ready()")
anchor = '                printf("V13D1_RECOVERED_SAME_TIMING_NO_REARM=1'
replace(follow, anchor, '''                if(appliance && !capture_current)
                    printf("NAC_NATIVE_UNMUTE input=%s profile=%d startup_profile=%d\\n",
                           sample.eotf,profile,v13c1_profile(&session.baseline));
''' + anchor)
anchor = "        }else recovered=0;"
replace(follow, anchor, anchor + '''
        if(act==V13B_KEEP && live && appliance && !capture_current){
            int now_ll=nac_vpp_lldv_dtm_cfg();
            int now_tv=nac_vpp_tvled_dtm_cfg();
            int ha=0,now_hs=0,al=0;
            int is_ll=v13d1_rx_is_lldv();
            int is_tv=nac_rx_is_tvled_std(&sample);
            int cur_prof=v13c1_profile(&sample);
            nac_hdcp_read_diag(&ha,&now_hs,&al);
            if(!sess_rx_lldv && is_ll){
                lldv_exit_cnt=0; lldv_rearm_cnt=0; hdr_enter_cnt=0;
                if(++lldv_enter_cnt>=3){
                    if(!select_film_owner(&sample)){
                        nac_vpp_arm_default_mapping_if_needed(1, 1, 0);
                    }else{
                        nac_vpp_reset_mapping_if_unpreserved();
                    }
                    lldv_enter_cnt=0; nac_internal_rearm=1;
                    act=V13B_SWITCH_CONFIRMED; expected_next_profile=cur_prof;
                }
            }else if(sess_rx_lldv && !is_ll){
                lldv_enter_cnt=0; lldv_rearm_cnt=0; hdr_enter_cnt=0;
                if(++lldv_exit_cnt>=6){
                    nac_clear_manual_passthrough_override();
                    nac_vpp_reset_mapping_if_unpreserved();
                    lldv_exit_cnt=0; sess_had_hdr=0; sdr_exit_cnt=0; sess_lldv_dtm=0;
                    nac_internal_rearm=1;
                    act=V13B_SWITCH_CONFIRMED; expected_next_profile=cur_prof;
                }
            }else if(sess_rx_lldv && is_ll){
                lldv_enter_cnt=0; lldv_exit_cnt=0; hdr_enter_cnt=0; sess_had_hdr=1; sdr_exit_cnt=0;
                if(now_ll!=sess_lldv_dtm){
                    if(++lldv_rearm_cnt>=2){
                        lldv_rearm_cnt=0; nac_internal_rearm=1;
                        act=V13B_SWITCH_CONFIRMED; expected_next_profile=cur_prof;
                    }
                }else lldv_rearm_cnt=0;
            }else if(!sess_rx_tvled && is_tv){
                if(++hdr_enter_cnt>=3){
                    hdr_enter_cnt=0; sess_had_hdr=1;
                    if(!select_film_owner(&sample)){
                        nac_vpp_arm_default_mapping_if_needed(1, 0, 1);
                    }
                    nac_internal_rearm=1;
                    act=V13B_SWITCH_CONFIRMED; expected_next_profile=cur_prof;
                }
            }else if(sess_rx_tvled && !is_tv){
                if(++sdr_exit_cnt>=6){
                    nac_clear_manual_passthrough_override();
                    nac_vpp_reset_mapping_if_unpreserved();
                    sdr_exit_cnt=0; sess_had_hdr=0; sess_tvled_dtm=0;
                    nac_internal_rearm=1;
                    act=V13B_SWITCH_CONFIRMED; expected_next_profile=cur_prof;
                }
            }else if(sess_rx_tvled && is_tv){
                sess_had_hdr=1; sdr_exit_cnt=0;
                if(now_tv!=sess_tvled_dtm){
                    if(++tvled_rearm_cnt>=2){
                        tvled_rearm_cnt=0; nac_internal_rearm=1;
                        act=V13B_SWITCH_CONFIRMED; expected_next_profile=cur_prof;
                    }
                }else tvled_rearm_cnt=0;
            }else{
                lldv_enter_cnt=0; lldv_exit_cnt=0; lldv_rearm_cnt=0; tvled_rearm_cnt=0;
                if(cur_prof==2 || cur_prof==4 || cur_prof==5){
                    sdr_exit_cnt=0;
                    if(!sess_had_hdr){
                        if(++hdr_enter_cnt>=2){
                            sess_had_hdr=1; hdr_enter_cnt=0;
                            if(!tv_led_wanted(&sample) && !select_film_owner(&sample)){
                                nac_vpp_arm_default_mapping_if_needed(1, 0, 0);
                            }
                        }
                    }else hdr_enter_cnt=0;
                }else if(sess_had_hdr && (cur_prof==1 || cur_prof==3)){
                    hdr_enter_cnt=0;
                    if(++sdr_exit_cnt>=6){
                        nac_clear_manual_passthrough_override();
                        nac_vpp_reset_mapping_if_unpreserved();
                        sess_had_hdr=0; sdr_exit_cnt=0; sess_lldv_dtm=0; sess_tvled_dtm=0;
                    }
                }else hdr_enter_cnt=0;
            }
            if(now_hs) sess_hdcp_sts=1;
            hdcp_rearm_cnt=0;
            if(act==V13B_KEEP && !tv_led.active && sample.rx_cs>=0 && sess_rx_cs>=0 && sample.rx_cs!=sess_rx_cs){
                if(++rx_cs_cnt>=2){
                    printf("NAC_RX_COLORSPACE_REARM rx_cs=%d->%d\\n",sess_rx_cs,sample.rx_cs);
                    rx_cs_cnt=0; nac_internal_rearm=1;
                    act=V13B_SWITCH_CONFIRMED; expected_next_profile=cur_prof;
                }
            }else rx_cs_cnt=0;
            if(act==V13B_KEEP && !tv_led.active){
                int want_cs=-1,want_depth=-1;
                if(nac_pick_tx_color(&session.target,&want_cs,&want_depth)==0 &&
                   (want_cs!=sess_tx_cs || want_depth!=sess_tx_depth)){
                    if(++tx_color_cnt>=2){
                        if(nac_apply_tx_color(session.dfd,HDMI_CONN,&session.target)==0){
                            printf("NAC_DYNAMIC_TX_COLOR cs=%d->%d depth=%d->%d mode=%s\\n",
                                   sess_tx_cs,want_cs,sess_tx_depth,want_depth,session.target.name);
                            sess_tx_cs=want_cs; sess_tx_depth=want_depth;
                        }
                        tx_color_cnt=0;
                    }
                }else tx_color_cnt=0;
            }
        }
        if(act==V13B_KEEP && live && appliance && !capture_current){
            int now_vpp_block=nac_vpp_blocks_film_owner()?1:0;
            const char *mreq_p=getenv("NAC_MAPPING_REQ_PATH");
            const char *pres_p=getenv("NAC_PRESERVE_MAPPING_PATH");
            if((prev_vpp_block && !now_vpp_block) ||
               access(mreq_p && *mreq_p ? mreq_p : "/run/night-arc-mapping-request", F_OK)==0 ||
               access(pres_p && *pres_p ? pres_p : "/run/nac-preserve-mapping.until", F_OK)==0){
                unsetenv("NIGHT_ARC_SKIP_INITIAL_FILM");
            }
            prev_vpp_block=now_vpp_block;
        }
        if(act==V13B_KEEP && live && !mute_owned && select_film_owner(&sample)){
            if(++film_samples>=3){film_entry=true; goto done;}
        }else film_samples=0;''')
anchor = "    if(v13c1_teardown(&session)!=0 && rc==0)rc=7;"
replace(follow, anchor, '''    if(film_entry)rc=0;
''' + anchor)
anchor = "    close(dfd);"
replace(follow, anchor, '''    if(film_entry && !rc && vfm_has_route()==0 && access(V13D1_OWNER,F_OK)!=0)
        rc=film_kind;
''' + anchor)

# Hold the Dolby core and connector only for the active standard-DV input.
replace(main, "depth,rx_yuv422;", "depth,rx_yuv422,rx_rgb,rx_cs;")
replace(main, "tmp.interlace=-1;", "tmp.interlace=-1; tmp.rx_cs=-1;")
anchor = 'if (!strcmp(s,"Color Space: 1-YUV422")) tmp.rx_yuv422=1;'
replace(main, anchor, anchor+'\n            if (!strcmp(s,"Color Space: 1-YUV422") || !strcmp(s,"Color Space: YUV422")) tmp.rx_cs=1;\n            if (!strcmp(s,"Color Space: 0-RGB") || !strcmp(s,"Color Space: RGB")) { tmp.rx_rgb=1; tmp.rx_cs=0; }\n            if (!strcmp(s,"Color Space: 2-YUV444") || !strcmp(s,"Color Space: YUV444")) tmp.rx_cs=2;\n            if (!strcmp(s,"Color Space: 3-YUV420") || !strcmp(s,"Color Space: YUV420")) tmp.rx_cs=3;')
anchor = "static int v13d1_tx_ready("
replace(follow, anchor, '#include "tv-led.inc"\nstatic struct tv_led_session tv_led;\nstatic bool tv_led_wanted(const rx_info *);\nstatic void nac_vpp_read_policy(int *, int *, int *);\nstatic int nac_hdr_policy_forced_sdr(void);\nstatic int nac_vpp_tvled_dtm_cfg(void);\n'+anchor)
anchor = "    return mode && ((have_eotf && have_color)"
replace(follow, anchor, "    if (tv_led.active) return mode && tv_led_wire_ready();\n" + anchor)
anchor = "    if(nac_apply_tx_color(s->dfd,HDMI_CONN,&target))return -1;"
replace(follow, anchor, "    if(!(appliance && !capture_current && tv_led_wanted(&r)) && nac_apply_tx_color(s->dfd,HDMI_CONN,&target))return -1;")
anchor = "    s->started=1;"
replace(follow, anchor, anchor+'''
    if (appliance && access(NAC_DV_DRAIN,F_OK)==0 && tv_led_drain()) return -1;
    if (appliance && !capture_current && tv_led_wanted(&r) && tv_led_enter(s->dfd,&tv_led)) return -1;
    ''')
anchor = "    if(s->started){"
replace(follow, anchor, anchor+"\n        if(tv_led_leave(s->dfd,&tv_led)) failed=1;")
anchor = "    unsigned film_samples=0;"
replace(follow, anchor, "    unsigned tv_led_edge=0;\n"+anchor)
anchor = "        if(act==V13B_KEEP){"
replace(follow, anchor, '''        if(act==V13B_KEEP && live && appliance && !capture_current){
            bool standard=tv_led_wanted(&sample);
            if(standard==tv_led.active) tv_led_edge=0;
            else if(++tv_led_edge>=3){
                tv_led_edge=0;
                if(standard ? tv_led_enter(session.dfd,&tv_led) :
                              tv_led_leave(session.dfd,&tv_led)) goto done;
            }
        } else tv_led_edge=0;
''' + anchor)
