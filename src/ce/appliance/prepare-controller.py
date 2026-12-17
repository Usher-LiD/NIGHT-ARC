"""Adapt the tested native controller for a systemd-owned foreground process."""
from pathlib import Path

p=Path("src/v13d1_follow.inc")
s=p.read_text()
# Match the native timing first. Scale only to an advertised output at the
# source cadence; capture geometry and HDR metadata remain source-relative.
anchor="    if(select_mode(&r,modes,count,&target))return -1;"
assert s.count(anchor)==1
s="static int appliance;\n"+s
helper = '''static int select_controller_mode(const rx_info *r, const struct drm_mode_modeinfo *modes,
                                  unsigned count, struct drm_mode_modeinfo *target, int for_appliance)
{
    if (!select_mode(r, modes, count, target))
        return 0;
    if (!for_appliance || r->interlace)
        return -1;
    int bluray_compat = (getenv("NAC_BLURAY_1080P_HDR_COMPAT") &&
                         !strcmp(getenv("NAC_BLURAY_1080P_HDR_COMPAT"), "1")) ||
                        access("/storage/.config/night-arc/bluray-1080p-hdr-compat", F_OK) == 0;
    if (r->h == 3840 && r->v == 2160 && bluray_compat && !strcmp(r->eotf, "SMPTE_ST_2048")) {
        rx_info output = *r;
        output.h = 1920;
        output.v = 1080;
        if (!select_mode(&output, modes, count, target)) {
            printf("NIGHT_ARC_BLURAY_1080P_COMPAT input=%dx%d output=%s eotf=%s\\n",
                   r->h, r->v, target->name, r->eotf);
            return 0;
        }
        return -1;
    }
    if (r->h > 1920 || r->v > 1080)
        return -1;
    const int sd_sizes[][2] = {{1920, 1080}, {1280, 720}};
    const int pq_sizes[][2] = {{3840, 2160}};
    const int (*sizes)[2] = sd_sizes;
    unsigned size_count = sizeof(sd_sizes) / sizeof(sd_sizes[0]);
    if (strcmp(r->eotf, "SDR")) {
        if (strcmp(r->eotf, "SMPTE_ST_2048") || r->h != 1920 || r->v != 1080)
            return -1;
        const char *hdr_path = getenv("NAC_RX_HDR_PATH");
        FILE *f = fopen(hdr_path && *hdr_path ? hdr_path : "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status", "r");
        if (!f)
            return -1;
        char hdr[64] = {0};
        int hdr10 = fscanf(f, "%63s", hdr) == 1 && !strcmp(hdr, "HDR10-GAMMA_ST2084");
        fclose(f);
        if (!hdr10)
            return -1;
        sizes = pq_sizes;
        size_count = sizeof(pq_sizes) / sizeof(pq_sizes[0]);
    }
    for (unsigned i = 0; i < size_count; i++) {
        rx_info output = *r;
        output.h = sizes[i][0];
        output.v = sizes[i][1];
        if (!select_mode(&output, modes, count, target)) {
            printf("NIGHT_ARC_SCALED_NATIVE input=%dx%d output=%s eotf=%s\\n",
                   r->h, r->v, target->name, r->eotf);
            return 0;
        }
    }
    return -1;
}
'''
assert s.count("static int v13c1_start(") == 1
s=s.replace("static int v13c1_start(", helper + "static int v13c1_start(")
s=s.replace(anchor, "    if(select_controller_mode(&r,modes,count,&target,appliance))return -1;")
for old,new in [
    ('snprintf(dim,sizeof(dim),"%dx%d",r->h,r->v);',
     '(void)r;snprintf(dim,sizeof(dim),"%ux%u",mode->hdisplay,mode->vdisplay);'),
    ("verify_tx_resolution(r.h,r.v)", "verify_tx_resolution(target.hdisplay,target.vdisplay)"),
    ("v13d1_tx_ready(r.h,r.v,", "v13d1_tx_ready(target.hdisplay,target.vdisplay,"),
    ("v13d1_tx_ready(session.baseline.h,session.baseline.v,",
     "v13d1_tx_ready(session.target.hdisplay,session.target.vdisplay,"),
]:
    assert s.count(old)==1,old
    s=s.replace(old,new)
# The two legacy profiles retain their IDs for the capture trial. Other
# progressive SDR/PQ timings use the same DRM mode selection as the trial.
anchor="    return 0;\n}\n#define V13D1_POLL_MS"
assert s.count(anchor)==1
s=s.replace(anchor,'''    if(!r->interlace && r->h>=720 && r->h<=4096 && r->v>=480 && r->v<=2160 &&
       r->rate100>=2300 && r->rate100<=12035){
        if(!strcmp(r->eotf,"SDR"))return 3;
        if(!strcmp(r->eotf,"SMPTE_ST_2048"))return 4;
    }
'''+anchor)
anchor="    if(profile==2)\n        return t->h"
assert s.count(anchor)==1
s=s.replace(anchor,'''    if(profile==3 || profile==4)
        return t->h>=720 && t->h<=4096 && t->v>=480 && t->v<=2160 &&
               t->rate100>=2300 && t->rate100<=12035;
'''+anchor)
# An appliance cold start discovers the validated RX profile after opening
# VDIN; do not predict it from a stale pre-open sysfs sample.
s=s.replace('v13c1_profile(&candidate)==expected_profile',
            '(expected_profile==99 ? v13c1_profile(&candidate)>0 : v13c1_profile(&candidate)==expected_profile)')
s=s.replace('if(got_profile!=expected_profile){',
            'if(expected_profile==99)expected_profile=got_profile;\n    if(!got_profile || got_profile!=expected_profile){')
# The confirmed edge fixes geometry and cadence. Its EOTF can still describe
# the preceding menu. Choose the new profile from coherent post-open samples.
anchor="    rx_info baseline;"
assert s.count(anchor)==1
s=s.replace(anchor,anchor+"\n    rx_info rearm_timing;")
anchor="const int matching=ready && coherent &&"
assert s.count(anchor)==1
s=s.replace(anchor,anchor+"\n            (!s->rearm_timing.h || same_timing(&candidate,&s->rearm_timing)) &&")
anchor="if(streak && same_timing(&candidate,&previous))streak++;"
assert s.count(anchor)==1
s=s.replace(anchor,"if(streak && same_timing(&candidate,&previous) && !strcmp(candidate.eotf,previous.eotf))streak++;")
anchor="if(v13c1_start(&session,1,expected_next_profile)==0){ready=1;break;}"
assert s.count(anchor)==1
s=s.replace(anchor,"if(appliance){session.rearm_timing=sample; expected_next_profile=99;}\n            "+anchor)
s=s.replace('if(initial_profile!=(osd_profile ? osd_profile : 1)){',
            'if(osd_profile!=99 && initial_profile!=(osd_profile ? osd_profile : 1)){')
anchor="int expected_next_profile=3-v13c1_profile(&session.baseline);"
assert s.count(anchor)==1
s=s.replace(anchor,anchor+'''
        if(appliance){
            expected_next_profile=rxinfo_ok && !same_timing(&sample,&session.baseline)
                ? v13c1_profile(&sample) : 0;
        }''')
for old,new in [
    ("if(access(V13D1_ARM,F_OK)!=0)", "if(!appliance && access(V13D1_ARM,F_OK)!=0)"),
    ('if(system("systemctl is-active --quiet kodi.service', 'if(!appliance && system("systemctl is-active --quiet kodi.service'),
    ("alarm((unsigned)duration+20);","if (!appliance) alarm((unsigned)duration+20);"),
    (" || elapsed>=duration)", " || (!appliance && elapsed>=duration))"),
    ("if(elapsed>=duration)break;", "if(!appliance && elapsed>=duration)break;"),
    ("if(transitions>=V13D1_MAX_REARMS)", "if(!appliance && transitions>=V13D1_MAX_REARMS)"),
    ("if(transitions==V13D1_MAX_REARMS &&","if(!appliance && transitions==V13D1_MAX_REARMS &&"),
    ("v13c1_init(&session,dfd);sleep_ms(400);","v13c1_init(&session,dfd);v13d1_wait_rearm_settle(appliance);"),
]:
    if s.count(old)!=1: raise ValueError(old)
    s=s.replace(old,new)
# A mode change releases the old buffer. Stop its UI before teardown.
anchor="        double rearm_begin=v13d1_now_sec();"
assert s.count(anchor)==1
s=s.replace(anchor,'''        if(appliance && (act==V13B_LOSS_CONFIRMED || !expected_next_profile)){
            printf("NIGHT_ARC_HANDOFF_WAITING_OSD=1\\n");
            rc=0; goto done;
        }
'''+anchor)
s=s.replace("if(v13c1_teardown(&session)", "stop_presenter();\n        stop_overlay();\n        if(v13c1_teardown(&session)")
# The last painted panel remains scanned out while VDIN changes format.
# Transfer only DRM resources; the old input fd and route still tear down.
anchor="static int v13c1_teardown(v13c1_session *s)"
assert s.count(anchor)==1
s=s.replace(anchor,"static v13c1_session held_display;\nstatic int display_held;\n"+anchor)
anchor="        v13d1_arm(0); /* Never interpret"
assert s.count(anchor)==1
s=s.replace(anchor,'''        if(appliance && panel_pid>0 && s_panel_requested()){
            stop_overlay();
            held_display=session;
            held_display.started=held_display.route=held_display.opened=0;
            held_display.vfd=-1;
            display_held=1;
            session.fb_added=session.created=0;
            session.mem=MAP_FAILED;
        }
'''+anchor)
anchor="static int v13c1_start("
s=s.replace(anchor,'''static void v13d1_wait_rearm_settle(int for_appliance){
    if(!for_appliance){sleep_ms(400);return;}
    int streak=0;
    for(int step=0;step<20 && !stop_requested;step++){
        rx_info probe={0};
        if(read_rx_info(&probe,false)==0 && v13d1_rx_phy_ready()){
            if(++streak>=2)return;
        }else streak=0;
        sleep_ms(20);
    }
}
static int s_panel_requested(void){
    const char *path=getenv("NIGHT_ARC_PANEL_STATE");
    return path && access(path,F_OK)==0;
}
static void transfer_panel(v13c1_session *dst){
    if(!display_held || !s_panel_requested())return;
    unsigned a=held_display.fb.width>=3840?2:1,b=dst->fb.width>=3840?2:1;
    unsigned old_x=held_display.fb.width<768*a ? held_display.fb.width-720*a : 48*a;
    unsigned new_x=dst->fb.width<768*b ? dst->fb.width-720*b : 48*b;
    for(unsigned y=0;y<324*b;y++){
        const uint32_t *src=(const uint32_t *)((const char *)held_display.mem+
            (held_display.fb.height-372*a+y*a/b)*held_display.dumb.pitch)+old_x;
        uint32_t *row=(uint32_t *)((char *)dst->mem+
            (dst->fb.height-372*b+y)*dst->dumb.pitch)+new_x;
        for(unsigned x=0;x<720*b;x++)row[x]=src[x*a/b];
    }
}
'''+anchor)
anchor="    if(xioctl(s->dfd,DRM_IOCTL_MODE_SETCRTC,&crtc))return -1;"
assert s.count(anchor)==1
s=s.replace(anchor,"    transfer_panel(s);\n"+anchor+'''
    if(display_held){
        display_held=0;
        if(v13c1_teardown(&held_display))return -1;
        printf("NIGHT_ARC_PANEL_HANDOFF_COMMITTED=1\\n");
    }''')
anchor="    close(dfd);"
s=s.replace(anchor,"    if(display_held){display_held=0;v13c1_teardown(&held_display);}\n"+anchor)
p.write_text(s)
p=Path("src/v13d1_auto.c");s=p.read_text()
if "bool rx420" not in s:
    s=s.replace('rx_info tmp={0};', 'rx_info tmp={0}; bool rx420=false;')
    anchor = 'if (!strcmp(s,"Color Space: 1-YUV422")) tmp.rx_yuv422=1;'
    if anchor in s:
        s=s.replace(anchor, anchor + '\n            if (!strcmp(s,"Color Space: 3-YUV420")) rx420=true;')
    else:
        anchor = '(void)value_after_colon(s,"Interlace",&tmp.interlace);'
        assert s.count(anchor)==1
        s=s.replace(anchor, anchor + '\n            if (!strcmp(s,"Color Space: 3-YUV420")) rx420=true;')
    anchor = '        if(verbose)printf("RX_INFO_PATH='
    assert s.count(anchor)==1
    s=s.replace(anchor, '''        if (rx420 && tmp.v>=2160 && tmp.h<=2048) {
            tmp.h *= 2;
            if (tmp.ht<4000) tmp.ht *= 2;
        }
''' + anchor)
s=s.replace('if(m->hdisplay!=r->h || m->vdisplay!=r->v)continue;',
            'if((m->flags & DRM_MODE_FLAG_INTERLACE) || m->hdisplay!=r->h || m->vdisplay!=r->v)continue;')
s=s.replace('if(argc==3 && !strcmp(argv[1],"--keyboard-osd"))','if(argc==3 && (!strcmp(argv[1],"--keyboard-osd") || !strcmp(argv[1],"--appliance")))')
s=s.replace('        osd_profile=!strcmp','        appliance=!strcmp(argv[1],"--appliance");\n        osd_profile=!strcmp')
s=s.replace('!strcmp(argv[2],"menu") ? 1 : 0','!strcmp(argv[2],"menu") ? 1 : appliance && !strcmp(argv[2],"auto") ? 99 : 0')
s=s.replace('if(!osd_profile || (keyboard=osd_open_keyboard())<0)return 2;', 'keyboard=appliance ? -1 : osd_open_keyboard();\n        if(!osd_profile || (keyboard<0 && !appliance))return 2;')
p.write_text(s)
p=Path("src/keyboard-osd.inc");s=p.read_text()
s=s.replace('case KEY_ENTER: case KEY_KPENTER:', 'case KEY_OK: case KEY_ENTER: case KEY_KPENTER:')
s=s.replace('case KEY_ESC:', 'case KEY_BACK: case KEY_ESC:')
s=s.replace("static int osd_tick(", '#include "overlay.inc"\nstatic int osd_tick(')
s=s.replace("    while (read(keyboard", """    if(appliance) { visible=0; presenter_tick(s); }
    const char *state=getenv("NIGHT_ARC_PANEL_STATE");
    if (appliance && !panel_pid && state && !access(state,F_OK) && v13d1_now_sec()>=resume_after) {
        resume_after=v13d1_now_sec()+1.0;
        if(!open_overlay(s)) return 0;
    }
    if (panel_pid>0) {
        int status;
        pid_t ended=waitpid(panel_pid,&status,WNOHANG);
        if(ended==0 || (ended<0 && errno==EINTR)) return 0;
        panel_pid=0;
        while(read(keyboard,&ev,sizeof(ev))==(ssize_t)sizeof(ev)) {}
        erase_overlay(s);
        page=STATUS; settings_selected=0; visible=0;
        changed=1;
        printf("NIGHT_ARC_OVERLAY_CLOSED fb=%u\\n",s->fb.fb_id);
    }
    while (read(keyboard""")
s=s.replace('#include "overlay.inc"', '#include "overlay.inc"\n#include "navigation.inc"\n#include "menu.inc"')
s=s.replace("read(keyboard,&ev,sizeof(ev))","read_navigation(keyboard,&ev)")
s=s.replace("if (ev.code==KEY_F10) return 1;", """if (appliance) {
            int handled = appliance_key(s,ev.code);
            if (handled==2) return 0;
            if (handled) {
                changed=1;
                printf("NIGHT_ARC_MENU key=%u visible=%d page=%d selection=%d\\n",
                       ev.code,visible,page,settings_selected);
            }
            continue;
        }
        if (ev.code==KEY_F10) return 1;""")
p.write_text(s)
