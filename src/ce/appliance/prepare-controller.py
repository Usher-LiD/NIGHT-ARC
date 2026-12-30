"""Adapt the tested native controller for a systemd-owned foreground process."""
from pathlib import Path

p=Path("src/v13d1_follow.inc")
s=p.read_text()
# Match the native timing first. Scale only to an advertised output at the
# source cadence; capture geometry and HDR metadata remain source-relative.
anchor="    if(select_mode(&r,modes,count,&target))return -1;"
assert s.count(anchor)==1
s="static int appliance;\n"+s
helper = '''static unsigned nac_cadence_targets(int rate100, int out[6])
{
    unsigned n = 0;
    if (rate100 >= 2450 && rate100 <= 2550) {
        out[n++] = 5000; out[n++] = 6000;
    } else if (rate100 >= 2350 && rate100 < 2450) {
        out[n++] = 4800; out[n++] = 6000; out[n++] = 5000;
    } else if (rate100 >= 2950 && rate100 <= 3050) {
        out[n++] = 6000; out[n++] = 5000;
    } else if (rate100 >= 4950 && rate100 <= 5050) {
        out[n++] = 6000; out[n++] = 5000;
    } else if (rate100 >= 5900 && rate100 <= 6050) {
        out[n++] = 6000; out[n++] = 5000;
    } else {
        out[n++] = 6000; out[n++] = 5000;
    }
    return n;
}
static int select_controller_mode(const rx_info *r, const struct drm_mode_modeinfo *modes,
                                  unsigned count, struct drm_mode_modeinfo *target, int for_appliance)
{
    rx_info req = *r;
    if (r->interlace) {
        if (!for_appliance)
            return -1;
        req.interlace = 0;
        if (req.h == 1920 && req.v == 540) req.v = 1080;
        else if (req.v == 288) req.v = 576;
        else if (req.v == 240) req.v = 480;
    }
    /* Level 1: exact 1:1 native progressive match */
    if (!select_mode(&req, modes, count, target)) {
        if (r->interlace)
            printf("NIGHT_ARC_DEINTERLACE_MODE input=%dx%di output=%s\\n",
                   r->h, r->v, target->name);
        return 0;
    }
    if (!for_appliance)
        return -1;
    int bluray_compat = (getenv("NAC_BLURAY_1080P_HDR_COMPAT") &&
                         !strcmp(getenv("NAC_BLURAY_1080P_HDR_COMPAT"), "1")) ||
                        access("/storage/.config/night-arc/bluray-1080p-hdr-compat", F_OK) == 0;
    if (req.h == 3840 && req.v == 2160 && bluray_compat) {
        int sink_has_4k = 0;
        for (unsigned i = 0; i < count; i++) {
            if (!(modes[i].flags & DRM_MODE_FLAG_INTERLACE) &&
                modes[i].hdisplay >= 3840 && modes[i].vdisplay >= 2160) {
                sink_has_4k = 1;
                break;
            }
        }
        int is_dv_hdr = v13d1_rx_is_lldv();
        if (!is_dv_hdr) {
            const char *hp = getenv("NAC_RX_HDR_PATH");
            FILE *hf = fopen(hp && *hp ? hp : "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status", "r");
            if (hf) {
                char hdr[64] = {0};
                if (fscanf(hf, "%63s", hdr) == 1 && !strncmp(hdr, "DolbyVision", 11))
                    is_dv_hdr = 1;
                fclose(hf);
            }
        }
        if (!sink_has_4k &&
            (!strcmp(req.eotf, "SMPTE_ST_2048") || !strcmp(req.eotf, "HLG") || is_dv_hdr)) {
            rx_info output = req;
            output.h = 1920;
            output.v = 1080;
            if (!select_mode(&output, modes, count, target)) {
                printf("NIGHT_ARC_BLURAY_1080P_COMPAT input=%dx%d output=%s eotf=%s\\n",
                       r->h, r->v, target->name, r->eotf);
                return 0;
            }
            int bc_cad[6];
            unsigned n_bc = nac_cadence_targets(req.rate100, bc_cad);
            for (unsigned c = 0; c < n_bc; c++) {
                output.rate100 = bc_cad[c];
                if (!select_mode(&output, modes, count, target)) {
                    printf("NIGHT_ARC_BLURAY_1080P_COMPAT input=%dx%d output=%s eotf=%s\\n",
                           r->h, r->v, target->name, r->eotf);
                    return 0;
                }
            }
        }
    }
    /* Preserve legacy 1080p HDR10 -> 4K and SD SDR exact-cadence scaling */
    if (req.h <= 1920 && req.v <= 1080) {
        const int sd_sizes[][2] = {{1920, 1080}, {1280, 720}};
        const int pq_sizes[][2] = {{3840, 2160}};
        const int (*sizes)[2] = NULL;
        unsigned size_count = 0;
        if (!strcmp(req.eotf, "SDR")) {
            sizes = sd_sizes;
            size_count = sizeof(sd_sizes) / sizeof(sd_sizes[0]);
        } else if (!strcmp(req.eotf, "SMPTE_ST_2048") && req.h == 1920 && req.v == 1080) {
            const char *hdr_path = getenv("NAC_RX_HDR_PATH");
            FILE *f = fopen(hdr_path && *hdr_path ? hdr_path : "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status", "r");
            if (f) {
                char hdr[64] = {0};
                int hdr10 = fscanf(f, "%63s", hdr) == 1 && !strcmp(hdr, "HDR10-GAMMA_ST2084");
                fclose(f);
                if (hdr10) {
                    sizes = pq_sizes;
                    size_count = sizeof(pq_sizes) / sizeof(pq_sizes[0]);
                }
            }
        }
        for (unsigned i = 0; i < size_count; i++) {
            rx_info output = req;
            output.h = sizes[i][0];
            output.v = sizes[i][1];
            if (!select_mode(&output, modes, count, target)) {
                printf("NIGHT_ARC_SCALED_NATIVE input=%dx%d output=%s eotf=%s\\n",
                       r->h, r->v, target->name, r->eotf);
                return 0;
            }
        }
    }
    /* Level 2: same normalized resolution at integer cadence multiples (e.g. 25->50->60) */
    int cadences[6];
    unsigned n_cad = nac_cadence_targets(req.rate100, cadences);
    for (unsigned i = 0; i < n_cad; i++) {
        rx_info cand = req;
        cand.rate100 = cadences[i];
        if (!select_mode(&cand, modes, count, target)) {
            printf("NIGHT_ARC_CADENCE_FALLBACK input=%dx%d@%d output=%s\\n",
                   r->h, r->v, r->rate100, target->name);
            return 0;
        }
    }
    /* Level 3: cross-resolution progressive scaling (<= in_area desc, then > in_area asc) */
    unsigned uniq_w[64], uniq_h[64], uniq_n = 0;
    for (unsigned i = 0; i < count && uniq_n < 64; i++) {
        if (modes[i].flags & DRM_MODE_FLAG_INTERLACE)
            continue;
        unsigned w = modes[i].hdisplay, h = modes[i].vdisplay;
        if (w < 640 || h < 480)
            continue;
        int dup = 0;
        for (unsigned j = 0; j < uniq_n; j++) {
            if (uniq_w[j] == w && uniq_h[j] == h) { dup = 1; break; }
        }
        if (!dup) { uniq_w[uniq_n] = w; uniq_h[uniq_n] = h; uniq_n++; }
    }
    unsigned long long in_area = (unsigned long long)req.h * (unsigned long long)req.v;
    unsigned order[64], ord_n = 0;
    /* Downscale candidates: area <= in_area, largest first */
    for (unsigned pass = 0; pass < 2; pass++) {
        unsigned start = ord_n;
        for (unsigned i = 0; i < uniq_n; i++) {
            unsigned long long a = (unsigned long long)uniq_w[i] * (unsigned long long)uniq_h[i];
            if ((pass == 0 && a <= in_area) || (pass == 1 && a > in_area))
                order[ord_n++] = i;
        }
        for (unsigned i = start; i < ord_n; i++) {
            for (unsigned j = i + 1; j < ord_n; j++) {
                unsigned long long ai = (unsigned long long)uniq_w[order[i]] * (unsigned long long)uniq_h[order[i]];
                unsigned long long aj = (unsigned long long)uniq_w[order[j]] * (unsigned long long)uniq_h[order[j]];
                if ((pass == 0 && aj > ai) || (pass == 1 && aj < ai)) {
                    unsigned tmp = order[i]; order[i] = order[j]; order[j] = tmp;
                }
            }
        }
    }
    for (unsigned i = 0; i < ord_n; i++) {
        rx_info cand = req;
        cand.h = (int)uniq_w[order[i]];
        cand.v = (int)uniq_h[order[i]];
        if (!select_mode(&cand, modes, count, target)) {
            printf("NIGHT_ARC_SCALED_NATIVE input=%dx%d output=%s eotf=%s\\n",
                   r->h, r->v, target->name, r->eotf);
            return 0;
        }
        for (unsigned c = 0; c < n_cad; c++) {
            cand.rate100 = cadences[c];
            if (!select_mode(&cand, modes, count, target)) {
                printf("NIGHT_ARC_SCALED_NATIVE input=%dx%d output=%s eotf=%s\\n",
                       r->h, r->v, target->name, r->eotf);
                return 0;
            }
        }
    }
    /* Level 4: highest-resolution progressive mode advertised by sink */
    int best = -1;
    unsigned long long best_area = 0;
    int best_delta = 100000;
    for (unsigned i = 0; i < count; i++) {
        if (modes[i].flags & DRM_MODE_FLAG_INTERLACE)
            continue;
        unsigned long long area = (unsigned long long)modes[i].hdisplay * (unsigned long long)modes[i].vdisplay;
        int delta = abs((int)modes[i].vrefresh * 100 - req.rate100);
        if (best < 0 || area > best_area || (area == best_area && delta < best_delta)) {
            best = (int)i; best_area = area; best_delta = delta;
        }
    }
    if (best >= 0) {
        *target = modes[best];
        printf("NIGHT_ARC_FALLBACK_TOP_MODE input=%dx%d output=%s\\n",
               r->h, r->v, target->name);
        return 0;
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
    ('if(!strncmp(b,"VIC:",4) && strstr(b,dim) && strstr(b,mode->name))match=1;',
     'if(!strncmp(b,"VIC:",4) && !strstr(b,"invalid")){const char *p=strstr(b,dim);if(p){const char *q=p+strlen(dim);if(*q==\'p\'||*q==\'P\'){int gh=atoi(q+1);if(gh>0 && abs(gh-(int)mode->vrefresh)<=1)match=1;}else match=1;}}'),
    ('if(vfm_write("add " ROUTE " vdin0 amvideo"))return -1;',
     'if(r.interlace){if(vfm_write("add " ROUTE " vdin0 deinterlace amvideo") && vfm_write("add " ROUTE " vdin0 amvideo"))return -1;}else{if(vfm_write("add " ROUTE " vdin0 amvideo"))return -1;}'),
    ('fclose(f);return got_w==w && got_h==h;',
     'fclose(f);return got_w==w && (got_h==h || (h<=540 && got_h==h*2));'),
    ("verify_tx_resolution(r.h,r.v)", "verify_tx_resolution(target.hdisplay,target.vdisplay)"),
    ("v13d1_tx_ready(r.h,r.v,", "v13d1_tx_ready(target.hdisplay,target.vdisplay,"),
    ("v13d1_tx_ready(session.baseline.h,session.baseline.v,",
     "v13d1_tx_ready(session.target.hdisplay,session.target.vdisplay,"),
]:
    assert s.count(old)==1,old
    s=s.replace(old,new)
# The two legacy profiles retain their IDs for the capture trial. Other
# progressive SDR/PQ/HLG/CUVA and interlaced timings use the same DRM mode selection.
anchor="    return 0;\n}\n#define V13D1_POLL_MS"
assert s.count(anchor)==1
s=s.replace(anchor,'''    if((r->interlace==0 || r->interlace==1) && r->h>=640 && r->h<=4096 &&
       r->v>=(r->interlace ? 240 : 480) && r->v<=2160 &&
       r->rate100>=2300 && r->rate100<=12050 && r->eotf[0]){
        if(!strcmp(r->eotf,"SDR"))return 3;
        if(!strcmp(r->eotf,"SMPTE_ST_2048") || strstr(r->eotf,"CUVA") || strstr(r->eotf,"HDR_VIVID"))return 4;
        if(!strcmp(r->eotf,"HLG"))return 5;
        return 3;
    }
'''+anchor)
s=s.replace("if(!t || t->interlace)return 0;",
            "if(!t)return 0;\n    if((profile==1 || profile==2) && t->interlace)return 0;")
anchor="    if(profile==2)\n        return t->h"
assert s.count(anchor)==1
s=s.replace(anchor,'''    if(profile==3 || profile==4 || profile==5)
        return (t->interlace==0 || t->interlace==1) &&
               t->h>=640 && t->h<=4096 && t->v>=(t->interlace ? 240 : 480) && t->v<=2160 &&
               t->rate100>=2300 && t->rate100<=12050;
'''+anchor)
s=s.replace(
    '((profile==2 || profile==4) && strstr(b,"HDR10")) ||\n               (lldv && strstr(b,"DV-LL"))',
    '((profile==2 || profile==4 || profile==5) && (strstr(b,"HDR10") || strstr(b,"CUVA") || strstr(b,"HDRVivid"))) ||\n               (profile==5 && strstr(b,"HLG")) ||\n               (lldv && (strstr(b,"DV-LL") || strstr(b,"HDR10")))',
)
s=s.replace(
    '((profile==2 || profile==4) && strstr(b,"BT.2020"))',
    '((profile==2 || profile==4 || profile==5) && (strstr(b,"BT.2020") || strstr(b,"BT.709")))',
)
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
    if(held_display.fb.height<576*a || dst->fb.height<576*b)return;
    unsigned old_x=held_display.fb.width<768*a ? held_display.fb.width-720*a : 48*a;
    unsigned new_x=dst->fb.width<768*b ? dst->fb.width-720*b : 48*b;
    unsigned max_src_b=(held_display.fb.width>old_x ? (held_display.fb.width-old_x)*b/a : 0);
    unsigned max_dst_b=(dst->fb.width>new_x ? dst->fb.width-new_x : 0);
    unsigned copy_w=1632*b;
    if(copy_w>max_src_b)copy_w=max_src_b;
    if(copy_w>max_dst_b)copy_w=max_dst_b;
    for(unsigned y=0;y<528*b;y++){
        const uint32_t *src=(const uint32_t *)((const char *)held_display.mem+
            (held_display.fb.height-576*a+y*a/b)*held_display.dumb.pitch)+old_x;
        uint32_t *row=(uint32_t *)((char *)dst->mem+
            (dst->fb.height-576*b+y)*dst->dumb.pitch)+new_x;
        for(unsigned x=0;x<copy_w;x++)row[x]=src[x*a/b];
    }
}
static void nac_restore_primary_plane_alpha(int fd,uint32_t crtc_id,uint32_t primary_fb_id){
    struct drm_set_client_cap cap_univ={.capability=DRM_CLIENT_CAP_UNIVERSAL_PLANES,.value=1};
    struct drm_set_client_cap cap_atom={.capability=DRM_CLIENT_CAP_ATOMIC,.value=1};
    if(xioctl(fd,DRM_IOCTL_SET_CLIENT_CAP,&cap_univ) ||
       xioctl(fd,DRM_IOCTL_SET_CLIENT_CAP,&cap_atom))return;
    uint32_t plane_list[64]={0};
    struct drm_mode_get_plane_res pres={.count_planes=64,.plane_id_ptr=(uintptr_t)plane_list};
    if(xioctl(fd,DRM_IOCTL_MODE_GETPLANERESOURCES,&pres) ||
       !pres.count_planes || pres.count_planes>64)return;
    for(unsigned i=0;i<pres.count_planes;++i){
        struct drm_mode_get_plane pl={.plane_id=plane_list[i]};
        if(xioctl(fd,DRM_IOCTL_MODE_GETPLANE,&pl))continue;
        uint32_t ids[128]={0};uint64_t values[128]={0};
        struct drm_mode_obj_get_properties props={
            .obj_id=plane_list[i],.obj_type=DRM_MODE_OBJECT_PLANE,
            .count_props=128,.props_ptr=(uintptr_t)ids,.prop_values_ptr=(uintptr_t)values
        };
        if(xioctl(fd,DRM_IOCTL_MODE_OBJ_GETPROPERTIES,&props) || props.count_props>128)continue;
        uint32_t pid_type=0,pid_fb=0,pid_crtc=0,pid_alpha=0;
        uint64_t val_type=99ULL,val_crtc=0,val_alpha=65535ULL;
        for(unsigned j=0;j<props.count_props;++j){
            struct drm_mode_get_property p={.prop_id=ids[j]};
            if(xioctl(fd,DRM_IOCTL_MODE_GETPROPERTY,&p))break;
            if(!strcmp(p.name,"type")){pid_type=ids[j];val_type=values[j];}
            else if(!strcmp(p.name,"FB_ID")){pid_fb=ids[j];}
            else if(!strcmp(p.name,"CRTC_ID")){pid_crtc=ids[j];val_crtc=values[j];}
            else if(!strcmp(p.name,"alpha")){pid_alpha=ids[j];val_alpha=values[j];}
        }
        int is_primary=(primary_fb_id && pl.fb_id==primary_fb_id && pl.crtc_id==crtc_id) ||
                       (pid_type && val_type==1ULL &&
                        (pl.crtc_id==crtc_id || val_crtc==(uint64_t)crtc_id || (pl.possible_crtcs&1U)));
        if(is_primary){
            if(pid_alpha && val_alpha!=65535ULL){
                uint32_t obj=plane_list[i],cnt=1,pid=pid_alpha;
                uint64_t val=65535ULL;
                struct drm_mode_atomic a={
                    .count_objs=1,.objs_ptr=(uintptr_t)&obj,.count_props_ptr=(uintptr_t)&cnt,
                    .props_ptr=(uintptr_t)&pid,.prop_values_ptr=(uintptr_t)&val,.flags=0
                };
                if(xioctl(fd,DRM_IOCTL_MODE_ATOMIC,&a)){
                    a.flags=DRM_MODE_ATOMIC_ALLOW_MODESET;
                    if(xioctl(fd,DRM_IOCTL_MODE_ATOMIC,&a)){
                        struct drm_mode_obj_set_property sp={
                            .value=65535ULL,.prop_id=pid_alpha,
                            .obj_id=plane_list[i],.obj_type=DRM_MODE_OBJECT_PLANE
                        };
                        (void)xioctl(fd,DRM_IOCTL_MODE_OBJ_SETPROPERTY,&sp);
                    }
                }
                printf("NIGHT_ARC_PRIMARY_ALPHA_RESTORED plane=%u prev=%llu\\n",
                       plane_list[i],(unsigned long long)val_alpha);
            }
        }else if(pid_type && val_type==0ULL && pid_fb && pid_crtc &&
                 (pl.crtc_id==crtc_id || val_crtc==(uint64_t)crtc_id) &&
                 (!primary_fb_id || pl.fb_id!=primary_fb_id)){
            uint32_t obj=plane_list[i],cnt=2,pids[2]={pid_fb,pid_crtc};
            uint64_t vals[2]={0ULL,0ULL};
            struct drm_mode_atomic a={
                .count_objs=1,.objs_ptr=(uintptr_t)&obj,.count_props_ptr=(uintptr_t)&cnt,
                .props_ptr=(uintptr_t)pids,.prop_values_ptr=(uintptr_t)vals,.flags=0
            };
            if(xioctl(fd,DRM_IOCTL_MODE_ATOMIC,&a)){
                a.flags=DRM_MODE_ATOMIC_ALLOW_MODESET;
                (void)xioctl(fd,DRM_IOCTL_MODE_ATOMIC,&a);
            }
            printf("NIGHT_ARC_STALE_OVERLAY_CLEARED plane=%u\\n",plane_list[i]);
        }
    }
}
'''+anchor)
s=s.replace("static int nac_pick_tx_color(", '''static int v13d1_rx_is_lldv(void);
static int nac_vpp_cfg_enable_state(void){
    const char *cp=getenv("NAC_VPP_CFG_PATH");
    FILE *fp=fopen(cp && *cp ? cp : "/sys/class/amvecm/nac_vpp_cfg","r");
    if(!fp)return -1;
    char tok[64];int en=-1,v=0;
    while(fscanf(fp,"%63s",tok)==1){
        if(sscanf(tok,"enable=%d",&v)==1){en=v;break;}
    }
    fclose(fp);
    return en;
}
static int nac_vpp_tx_mapping_active(void){
    int cfg_en=nac_vpp_cfg_enable_state();
    if(cfg_en==0)return 0;
    if(cfg_en==1)return 1;
    const char *rp=getenv("NAC_MAPPING_REQ_PATH");
    int req_ok=access(rp && *rp ? rp : "/run/night-arc-mapping-request",F_OK)==0;
    const char *p=getenv("NAC_VPP_POLICY_PATH");
    FILE *fp=fopen(p && *p ? p : "/run/night-arc/vpp-policy.env","r");
    if(fp){
        char line[128];int active=0;
        while(fgets(line,sizeof(line),fp)){
            if(!strncmp(line,"VPP_DTM_ACTIVE=1",16))active=1;
        }
        fclose(fp);
        if(active && (req_ok || (p && *p)))return 1;
    }
    const char *hp=getenv("NAC_HDR_POLICY_PATH");
    fp=fopen(hp && *hp ? hp : "/sys/module/aml_media/parameters/hdr_policy","r");
    if(fp){
        char buf[16]={0};
        int ok=fscanf(fp,"%15s",buf)==1 && !strcmp(buf,"2");
        fclose(fp);
        if(ok)return 1;
    }
    return 0;
}
static void nac_read_live_rx_format(int *rx_cs,int *rx_hdr,int *rx_lldv,int *rx_depth){
    *rx_cs=-1;*rx_hdr=0;*rx_lldv=v13d1_rx_is_lldv();*rx_depth=8;
    if(*rx_lldv)*rx_hdr=1;
    const char *ip=getenv("NAC_RX_INFO_PATH");
    FILE *fp=fopen(ip && *ip ? ip : "/sys/class/hdmirx/hdmirx0/info","r");
    if(!fp)return;
    int hw_ok=1;
    unsigned hw=0;
    if(!ip || !*ip){
        hw_ok=v13d1_hwinfo_read(&hw) && (hw&1U) && (hw&0x10U) && (hw&0x10000U);
    }
    if(!hw_ok){fclose(fp);return;}
    char line[256];
    int dval=0;
    while(fgets(line,sizeof(line),fp)){
        char *s=trim(line);
        if(!strcmp(s,"Color Space: 0-RGB") || !strcmp(s,"Color Space: RGB"))*rx_cs=0;
        else if(!strcmp(s,"Color Space: 1-YUV422") || !strcmp(s,"Color Space: YUV422"))*rx_cs=1;
        else if(!strcmp(s,"Color Space: 2-YUV444") || !strcmp(s,"Color Space: YUV444"))*rx_cs=2;
        else if(!strcmp(s,"Color Space: 3-YUV420") || !strcmp(s,"Color Space: YUV420"))*rx_cs=3;
        else if(!strcmp(s,"HDR EOTF: SMPTE_ST_2048") || !strcmp(s,"HDR EOTF: HLG") ||
                (!strncmp(s,"HDR EOTF:",9) && (strstr(s,"CUVA") || strstr(s,"HDR_VIVID"))))*rx_hdr=1;
        else if(value_after_colon(s,"Color Depth",&dval) && dval>=8 && dval<=12)*rx_depth=dval;
    }
    fclose(fp);
}
static int nac_read_policy_tx_format(const struct drm_mode_modeinfo *mode,int mapped,int *cs_out,int *depth_out){
    if(!mode || !mode->hdisplay || !mode->vdisplay)return -1;
    const char *p=getenv("NAC_VPP_POLICY_PATH");
    FILE *fp=fopen(p && *p ? p : "/run/night-arc/vpp-policy.env","r");
    if(!fp)return -1;
    char line[128];
    int pw=0,ph=0,phz=0,pcs=-1,pdepth=-1,mcs=-1,mdepth=-1,v=0;
    int mlo_cs=-1,mlo_depth=-1,mhi_cs=-1,mhi_depth=-1;
    while(fgets(line,sizeof(line),fp)){
        if(sscanf(line,"TX_MODE_WIDTH=%d",&v)==1)pw=v;
        else if(sscanf(line,"TX_MODE_HEIGHT=%d",&v)==1)ph=v;
        else if(sscanf(line,"TX_MODE_HZ=%d",&v)==1)phz=v;
        else if(sscanf(line,"PASSTHROUGH_TX_CS=%d",&v)==1)pcs=v;
        else if(sscanf(line,"PASSTHROUGH_TX_DEPTH=%d",&v)==1)pdepth=v;
        else if(sscanf(line,"MAPPED_TX_CS=%d",&v)==1)mcs=v;
        else if(sscanf(line,"MAPPED_TX_DEPTH=%d",&v)==1)mdepth=v;
        else if(sscanf(line,"MAPPED_TX_LO_CS=%d",&v)==1)mlo_cs=v;
        else if(sscanf(line,"MAPPED_TX_LO_DEPTH=%d",&v)==1)mlo_depth=v;
        else if(sscanf(line,"MAPPED_TX_HI_CS=%d",&v)==1)mhi_cs=v;
        else if(sscanf(line,"MAPPED_TX_HI_DEPTH=%d",&v)==1)mhi_depth=v;
    }
    fclose(fp);
    int exact=(pw==(int)mode->hdisplay && ph==(int)mode->vdisplay &&
               !(phz>0 && mode->vrefresh>0 && abs((int)mode->vrefresh-phz)>1));
    int cs=-1,depth=-1;
    if(exact){
        cs=mapped ? mcs : pcs;
        depth=mapped ? pdepth : pdepth;
        if(mapped)depth=mdepth;
    }else if(mapped){
        int hi=(mode->clock>300000U || mode->vrefresh>=47U);
        cs=hi ? mhi_cs : mlo_cs;
        depth=hi ? mhi_depth : mlo_depth;
    }
    if(cs<0 || cs>3 || !(depth==8 || depth==10 || depth==12))return -1;
    *cs_out=cs;*depth_out=depth;
    return 0;
}
static int nac_pick_tx_color(''')
tx_old='''    int cs=-1,depth=-1;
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
    }'''
tx_new='''    int cs=-1,depth=-1;
    int live_appliance=appliance &&
        (!getenv("NIGHT_ARC_PLAYBACK") || strcmp(getenv("NIGHT_ARC_PLAYBACK"),"1")) &&
        (!getenv("NIGHT_ARC_MANUAL_TRIAL") || strcmp(getenv("NIGHT_ARC_MANUAL_TRIAL"),"1"));
    int sink_has_12=!have_dc_cap || nac_dc_cap_has(dc_cap,"rgb,12bit") ||
                    nac_dc_cap_has(dc_cap,"444,12bit") || nac_dc_cap_has(dc_cap,"420,12bit");
    if(live_appliance){
        int vpp_map=nac_vpp_tx_mapping_active();
        int rx_cs=-1,rx_hdr=0,rx_lldv=0,rx_depth=8;
        nac_read_live_rx_format(&rx_cs,&rx_hdr,&rx_lldv,&rx_depth);
        if(vpp_map){
            int pol_ok=nac_read_policy_tx_format(mode,1,&cs,&depth)==0;
            if(rx_lldv && (!pol_ok || !(cs!=1 && depth==10))){
                int try_d=sink_has_12 ? 12 : 10;
                if((!clock_khz || nac_tmds_khz(clock_khz,1,try_d)<=max_tmds_khz) &&
                   (!have_dc_cap || nac_dc_cap_supports(dc_cap,1,try_d))){
                    *cs_out=1;*depth_out=try_d;return 0;
                }
            }
            if(pol_ok){
                int bw_ok=!clock_khz || nac_tmds_khz(clock_khz,cs,depth)<=max_tmds_khz;
                int cap_ok=!have_dc_cap || nac_dc_cap_supports(dc_cap,cs,depth);
                if(bw_ok && cap_ok){*cs_out=cs;*depth_out=depth;return 0;}
            }
            if(nac_parse_env_int("NAC_VPP_TX_COLORSPACE",0,3,&cs)==0 &&
               nac_parse_env_int("NAC_VPP_TX_COLORDEPTH",8,12,&depth)==0 &&
               (depth==8 || depth==10 || depth==12) &&
               !(rx_lldv && cs!=1)){
                int bw_ok=!clock_khz || nac_tmds_khz(clock_khz,cs,depth)<=max_tmds_khz;
                int cap_ok=!have_dc_cap || nac_dc_cap_supports(dc_cap,cs,depth);
                if(bw_ok && cap_ok){*cs_out=cs;*depth_out=depth;return 0;}
            }
        }else if(rx_lldv || rx_cs>=0){
            int cand[4]={2,0,1,3};
            unsigned ncand=0;
            unsigned max_n=clock_khz>300000U ? 4U : 3U;
            static const int base_lldv[]={1,2,0,3};
            static const int base_hdr_hi[]={2,0,3,1};
            static const int base_sdr[]={2,0,1,3};
            const int *src_ord=rx_lldv ? base_lldv : (rx_hdr && clock_khz>300000U ? base_hdr_hi : base_sdr);
            int hdr422_hi=(!rx_lldv && rx_cs==1 && clock_khz>300000U && (rx_hdr || rx_depth>=10));
            static const int hdr422_ord[]={1,3,2,0};
            if(hdr422_hi){
                for(unsigned k=0;k<4U;++k)cand[ncand++]=hdr422_ord[k];
            }else if(!rx_lldv && (rx_cs==0 || rx_cs==2 || (rx_cs==3 && clock_khz>300000U))){
                cand[ncand++]=rx_cs;
                for(unsigned k=0;k<max_n;++k)if(src_ord[k]!=rx_cs)cand[ncand++]=src_ord[k];
            }else{
                for(unsigned k=0;k<max_n;++k)cand[ncand++]=src_ord[k];
            }
            int first=cand[0];
            static const int d_12[]={12,10,8};
            static const int d_10_12[]={10,12,8};
            static const int d_10_8[]={10,8};
            static const int d_8_10_12[]={8,10,12};
            static const int d_8_10[]={8,10};
            const int *d_ord;
            unsigned nd;
            int depth_first=0;
            if(rx_lldv || rx_depth>=12 || hdr422_hi){
                d_ord=sink_has_12 ? d_12 : d_10_8;
                nd=sink_has_12 ? 3U : 2U;
            }else if(rx_hdr || rx_depth>=10){
                d_ord=sink_has_12 ? d_10_12 : d_10_8;
                nd=sink_has_12 ? 3U : 2U;
                depth_first=(clock_khz>300000U && rx_cs!=3);
            }else{
                d_ord=sink_has_12 ? d_8_10_12 : d_8_10;
                nd=sink_has_12 ? 3U : 2U;
            }
            if(have_dc_cap){
                if(depth_first){
                    for(unsigned j=0;j<nd;++j){
                        for(unsigned i=0;i<ncand;++i){
                            if(!nac_dc_cap_supports(dc_cap,cand[i],d_ord[j]))continue;
                            if(clock_khz && nac_tmds_khz(clock_khz,cand[i],d_ord[j])>max_tmds_khz)continue;
                            *cs_out=cand[i];*depth_out=d_ord[j];return 0;
                        }
                    }
                }else{
                    for(unsigned i=0;i<ncand;++i){
                        for(unsigned j=0;j<nd;++j){
                            if(!nac_dc_cap_supports(dc_cap,cand[i],d_ord[j]))continue;
                            if(clock_khz && nac_tmds_khz(clock_khz,cand[i],d_ord[j])>max_tmds_khz)continue;
                            *cs_out=cand[i];*depth_out=d_ord[j];return 0;
                        }
                    }
                }
            }else if(nac_read_policy_tx_format(mode,0,&cs,&depth)==0 && cs==first){
                *cs_out=cs;*depth_out=depth;return 0;
            }
        }
    }
    int use_vpp_tx=appliance && nac_vpp_tx_mapping_active() &&
                   nac_parse_env_int("NAC_VPP_TX_COLORSPACE",0,3,&cs)==0 &&
                   nac_parse_env_int("NAC_VPP_TX_COLORDEPTH",8,12,&depth)==0;
    if((use_vpp_tx ||
        (!live_appliance &&
         nac_parse_env_int("NAC_TX_COLORSPACE",0,3,&cs)==0 &&
         nac_parse_env_int("NAC_TX_COLORDEPTH",8,12,&depth)==0)) &&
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
    static const int depths[]={10,12,8};
    for(unsigned j=0;j<3U;++j){
        for(unsigned i=0;i<n;++i){
            int pick_d=(order[i]==1 && depths[j]==10 && sink_has_12) ? 12 : depths[j];
            if(!nac_dc_cap_supports(dc_cap,order[i],pick_d))continue;
            if(clock_khz && nac_tmds_khz(clock_khz,order[i],pick_d)>max_tmds_khz)continue;
            *cs_out=order[i];*depth_out=pick_d;return 0;
        }
    }'''
assert s.count(tx_old)==1
s=s.replace(tx_old,tx_new)
lldv_old='''        int ok=fscanf(f,"%63s",hdr)==1 && !strcmp(hdr,"DolbyVision-Lowlatency");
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
    }'''
lldv_new='''        int got=fscanf(f,"%63s",hdr)==1;
        fclose(f);
        if(got && !strcmp(hdr,"DolbyVision-Lowlatency"))return 1;
        if(got && !strcmp(hdr,"DolbyVision-Std"))return 0;
    }
    const char *info_path=getenv("NAC_RX_INFO_PATH");
    FILE *fi=fopen(info_path && *info_path ? info_path : "/sys/class/hdmirx/hdmirx0/info","r");
    if(fi){
        char line[256];
        int dv=0,y422=0;
        while(fgets(line,sizeof(line),fi)){
            char *t=trim(line);
            (void)value_after_colon(t,"Dolby Vision",&dv);
            if(!strcmp(t,"Color Space: 1-YUV422") || !strcmp(t,"Color Space: YUV422"))y422=1;
        }
        fclose(fi);
        if(dv==2 || (dv==1 && y422))return 1;
    }'''
assert s.count(lldv_old)==1
s=s.replace(lldv_old,lldv_new)
anchor="    if(xioctl(s->dfd,DRM_IOCTL_MODE_SETCRTC,&crtc))return -1;"
assert s.count(anchor)==1
s=s.replace(anchor,"    transfer_panel(s);\n"+anchor+'''
    nac_restore_primary_plane_alpha(s->dfd,HDMI_CRTC,s->fb.fb_id);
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
s=s.replace('if(tmp.h>=640 && tmp.h<=4096 && tmp.v>=480 && tmp.v<=2160 &&\n           tmp.ht>=tmp.h && tmp.vt>=tmp.v && tmp.rate100>=2300 && tmp.rate100<=12050 &&\n           tmp.interlace==0)',
            'if(tmp.h>=640 && tmp.h<=4096 && tmp.v>=(tmp.interlace ? 240 : 480) && tmp.v<=2160 &&\n           tmp.ht>=tmp.h && tmp.vt>=tmp.v && tmp.rate100>=2300 && tmp.rate100<=12050 &&\n           (tmp.interlace==0 || tmp.interlace==1))')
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
        if(!open_overlay(s)) { resume_after=0; return 0; }
        resume_after=v13d1_now_sec()+0.2;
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
