/* Standard DV uses the T7 Dolby core to repack the HDMI input. The Meson
 * connector takes 444/8 internally; the Dolby transmitter signals RGB/full. */
#define NAC_DV_PARAMS "/sys/module/aml_media/parameters/"
#define NAC_DV_CLASS "/sys/class/amdolby_vision/"
#define NAC_TX "/sys/class/amhdmitx/amhdmitx0/"
#define NAC_RX_HDR "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status"
#define NAC_DV_DRAIN "/run/nac-tv-led-drain"

struct tv_led_session {
    bool active;
    char enable[8];
    uint32_t ids[4];
    uint64_t saved[4];
};

static bool tv_led_line(const char *path, const char *text)
{
    FILE *f = fopen(path, "r");
    if (!f) return false;
    char line[256];
    bool found = false;
    while (fgets(line, sizeof(line), f)) {
        if (!strcmp(trim(line), text)) { found = true; break; }
    }
    fclose(f);
    return found;
}

static bool tv_led_mapping_requested(void)
{
    const char *rp = getenv("NAC_MAPPING_REQ_PATH");
    if (access(rp && *rp ? rp : "/run/night-arc-mapping-request", F_OK) == 0)
        return true;
    const char *pp = getenv("NAC_PRESERVE_MAPPING_PATH");
    if (access(pp && *pp ? pp : "/run/nac-preserve-mapping.until", F_OK) == 0)
        return true;
    const char *mp = getenv("NAC_MANUAL_PASSTHROUGH_PATH");
    bool manual_pt = (access(mp && *mp ? mp : "/run/night-arc/manual-passthrough-override", F_OK) == 0);
    const char *pol = getenv("NAC_VPP_POLICY_PATH");
    FILE *fp = fopen(pol && *pol ? pol : "/run/night-arc/vpp-policy.env", "r");
    bool map_en = false, def_map = false;
    if (fp) {
        char line[128];
        while (fgets(line, sizeof(line), fp)) {
            if (!strncmp(line, "MAPPING_ENABLED=1", 17)) map_en = true;
            else if (!strncmp(line, "DEFAULT_MAPPING=1", 17)) def_map = true;
        }
        fclose(fp);
    }
    return map_en || (!manual_pt && def_map);
}

static bool tv_led_wanted(const rx_info *rx)
{
    const char *hdr_p = getenv("NAC_RX_HDR_PATH");
    return !tv_led_mapping_requested() &&
        rx && !rx->rx_yuv422 && (rx->rx_rgb || rx->rx_cs == 0 || rx->rx_cs == 2) &&
        tv_led_line(hdr_p && *hdr_p ? hdr_p : NAC_RX_HDR, "DolbyVision-Std") &&
        tv_led_line(NAC_TX "dv_cap", "DV_RGB_444_8BIT");
}

static bool tv_led_wire_ready(void)
{
    return tv_led_line(NAC_TX "config", "EOTF: DV-Std") &&
        tv_led_line(NAC_TX "config", "Colour depth: 8-bit") &&
        tv_led_line(NAC_TX "hdmitx_pkt_dump", "AVI.colorspace: RGB") &&
        tv_led_line(NAC_TX "hdmi_hdr_status", "DolbyVision-Std");
}

static int tv_led_properties(int fd, struct tv_led_session *dv)
{
    const char *names[] = {"color_space", "color_depth", "color_force", "UPDATE"};
    uint32_t ids[128];
    uint64_t values[128];
    struct drm_set_client_cap atomic = {.capability=DRM_CLIENT_CAP_ATOMIC, .value=1};
    struct drm_mode_obj_get_properties props = {.obj_id=HDMI_CONN,
        .obj_type=DRM_MODE_OBJECT_CONNECTOR, .count_props=128,
        .props_ptr=(uintptr_t)ids, .prop_values_ptr=(uintptr_t)values};
    if (xioctl(fd, DRM_IOCTL_SET_CLIENT_CAP, &atomic) ||
        xioctl(fd, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, &props) || props.count_props>128)
        return -1;
    for (unsigned i=0; i<props.count_props; ++i) {
        struct drm_mode_get_property p = {.prop_id=ids[i]};
        if (xioctl(fd, DRM_IOCTL_MODE_GETPROPERTY, &p)) return -1;
        for (unsigned j=0; j<4; ++j) {
            if (strcmp(names[j],p.name)) continue;
            dv->ids[j]=ids[i]; dv->saved[j]=values[i];
        }
    }
    return dv->ids[0] && dv->ids[1] && dv->ids[2] && dv->ids[3] ? 0 : -1;
}

static int tv_led_commit(int fd, struct tv_led_session *dv, bool film)
{
    uint32_t connector=HDMI_CONN, count=4;
    uint64_t values[]={film ? 2 : dv->saved[0], film ? 8 : dv->saved[1],
                       film ? 1 : dv->saved[2], 1};
    struct drm_mode_atomic a = {.count_objs=1, .objs_ptr=(uintptr_t)&connector,
        .count_props_ptr=(uintptr_t)&count, .props_ptr=(uintptr_t)dv->ids,
        .prop_values_ptr=(uintptr_t)values,
        .flags=DRM_MODE_ATOMIC_ALLOW_MODESET | DRM_MODE_ATOMIC_TEST_ONLY};
    if (xioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a)) return -1;
    a.flags=DRM_MODE_ATOMIC_ALLOW_MODESET;
    return xioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a);
}

static int tv_led_drain(void)
{
    /* Clearing the enable flag first stops the vsync worker while core1
     * can still be sending IPT. Keep VDIN and the worker alive until the
     * normal force-bypass transition has actually retired the Dolby path. */
    if (v13c1_write_one(NAC_DV_DRAIN,"1") ||
        v13c1_write_one(NAC_DV_PARAMS "dolby_vision_policy","2") ||
        v13c1_write_one(NAC_DV_CLASS "dv_mode","0")) return -1;
    for (unsigned i=0; i<60; ++i) {
        if (tv_led_line(NAC_DV_PARAMS "dolby_vision_status","0") &&
            tv_led_line(NAC_DV_CLASS "dv_video_on","0")) {
            /* Entry only claims the follow-source policy. Restore it after
             * disabling the worker, so old frames cannot re-arm core1. */
            if (v13c1_write_one(NAC_DV_PARAMS "dolby_vision_enable","N") ||
                v13c1_write_one(NAC_DV_PARAMS "dolby_vision_policy","1") ||
                unlink(NAC_DV_DRAIN)) return -1;
            printf("NAC_TV_LED_CORE_BYPASS confirmed=1\n");
            return 0;
        }
        /* Shutdown must also allow the remaining vsyncs to run. */
        struct timespec wait={0,20000000L};
        while (nanosleep(&wait,&wait)<0 && errno==EINTR) {}
    }
    printf("NAC_TV_LED_CORE_BYPASS confirmed=0 deferred=1\n");
    return -1;
}

static int tv_led_leave(int fd, struct tv_led_session *dv)
{
    if (!dv->active) return 0;
    int rc=!strcmp(dv->enable,"N") ? tv_led_drain() : 0;
    if (tv_led_commit(fd,dv,false)) rc=-1;
    else dv->active=false;
    printf("NAC_TV_LED_RELEASE rc=%d\n",rc);
    return rc;
}

static int tv_led_enter(int fd, struct tv_led_session *dv)
{
    if (dv->active) return 0;
    if (tv_led_properties(fd,dv)) return -1;
    if (tv_led_line(NAC_DV_PARAMS "dolby_vision_enable","N")) strcpy(dv->enable,"N");
    else if (tv_led_line(NAC_DV_PARAMS "dolby_vision_enable","Y")) strcpy(dv->enable,"Y");
    else return -1;
    /* The normal foreground uses follow-source and standard DV by default. */
    if (!tv_led_line(NAC_DV_PARAMS "dolby_vision_policy","1") ||
        !tv_led_line(NAC_DV_PARAMS "dolby_vision_ll_policy","0")) return -1;
    dv->active=true;
    if (v13c1_write_one(NAC_DV_PARAMS "dolby_vision_enable","Y") ||
        tv_led_commit(fd,dv,true)) return -1;
    printf("NAC_TV_LED_ENTER connector=%u native_444_bits=8\n", HDMI_CONN);
    return 0;
}
