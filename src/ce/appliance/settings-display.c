/* Set up a DRM framebuffer for the independent settings process. Closing the
 * inherited DRM file description releases its framebuffer and GEM objects. */
#include <stdint.h>
#include <stdlib.h>
#include <ctype.h>
#include <string.h>
#include <stdio.h>
#include <unistd.h>
#include <fcntl.h>
#include <errno.h>
#include <sys/ioctl.h>
#include "drm.h"
#include "drm_mode.h"
#include "drm_fourcc.h"
#include "../hdmi-color.h"

const char *settings_input_gamut(int fd) { return night_arc_avi_gamut(fd); }

struct settings_surface {
    int fd;
    uint32_t width, height, pitch;
    uint64_t offset;
    struct drm_mode_crtc crtc;
    uint32_t connector;
};

static int select_display_mode(const struct drm_mode_modeinfo *modes, unsigned count,
                               unsigned width, unsigned height, unsigned refresh)
{
    int best=-1;
    uint64_t best_score=0;
    for (unsigned i=0;i<count;i++) {
        const struct drm_mode_modeinfo *v=&modes[i];
        if ((v->flags & (DRM_MODE_FLAG_INTERLACE | DRM_MODE_FLAG_3D_MASK)) || !strncmp(v->name,"dummy",5) ||
            !v->hdisplay || !v->vdisplay || v->hdisplay>4096 || v->vdisplay>2160) continue;
        if (width) {
            if (v->hdisplay==width && v->vdisplay==height && v->vrefresh==refresh) return i;
            continue;
        }
        unsigned hz=v->vrefresh>60 ? 60 : v->vrefresh;
        /* A waiting menu is 16:9. DCI 4K remains available for exact inputs
         * and for sinks which advertise DCI but no UHD mode. */
        uint64_t area=(uint64_t)v->hdisplay*v->vdisplay;
        if (v->hdisplay==4096 && v->vdisplay==2160) area=3840u*2160u-1;
        uint64_t score=area*1024 + hz*4 +
            (v->vrefresh==60 ? 2 : 0) + !!(v->type & DRM_MODE_TYPE_PREFERRED);
        if (best<0 || score>best_score) { best=i; best_score=score; }
    }
    return best;
}

static int open_display_mode(struct settings_surface *surface, unsigned width,
                             unsigned height, unsigned refresh)
{
    int fd = open("/dev/dri/card0", O_RDWR);
    if (fd < 0) { perror("DRM open"); return 1; }
    surface->fd=fd;
    struct drm_mode_modeinfo modes[128] = {0};
    struct drm_mode_get_connector con = {.connector_id=146, .count_modes=128,
        .modes_ptr=(uintptr_t)modes};
    if (ioctl(fd,DRM_IOCTL_MODE_GETCONNECTOR,&con)) return 1;
    if (con.connection!=1) { errno=ENODEV; return 1; }
    if (!con.count_modes || con.count_modes>128) { errno=ENOTSUP; return 1; }
    int best=select_display_mode(modes, con.count_modes, width, height, refresh);
    if (best<0) { errno=ENOTSUP; return 1; }
    struct drm_mode_modeinfo m=modes[best];
    if (ioctl(fd,DRM_IOCTL_SET_MASTER,0) && errno!=EINVAL) { perror("DRM master"); return 1; }
    struct drm_mode_create_dumb buf={.width=m.hdisplay,.height=m.vdisplay,.bpp=32};
    if (ioctl(fd,DRM_IOCTL_MODE_CREATE_DUMB,&buf)) return 1;
    struct drm_mode_map_dumb map={.handle=buf.handle};
    if (ioctl(fd,DRM_IOCTL_MODE_MAP_DUMB,&map)) return 1;
    struct drm_mode_fb_cmd2 fb={.width=buf.width,.height=buf.height,.pixel_format=DRM_FORMAT_ARGB8888};
    fb.handles[0]=buf.handle; fb.pitches[0]=buf.pitch;
    if (ioctl(fd,DRM_IOCTL_MODE_ADDFB2,&fb)) return 1;
    struct drm_mode_crtc crtc={.crtc_id=92,.fb_id=fb.fb_id,.mode_valid=1,.mode=m,
        .count_connectors=1,.set_connectors_ptr=(uintptr_t)&con.connector_id};
    *surface=(struct settings_surface){fd,buf.width,buf.height,buf.pitch,map.offset,crtc,con.connector_id};
    surface->crtc.set_connectors_ptr=(uintptr_t)&surface->connector;
    return 0;
}

int open_display(struct settings_surface *surface)
{
    return open_display_mode(surface, 0, 0, 0);
}

static int nac_parse_env_int(const char *name, int min_v, int max_v, int *out)
{
    const char *raw = getenv(name);
    if (!raw || !*raw) return -1;
    char *end = NULL;
    errno = 0;
    long v = strtol(raw, &end, 10);
    if (errno || end == raw || *end || v < min_v || v > max_v) return -1;
    *out = (int)v;
    return 0;
}

static unsigned long long nac_tmds_khz(unsigned clock_khz, int cs, int depth)
{
    if (cs == 1) return (unsigned long long)clock_khz;
    if (cs == 3) return ((unsigned long long)clock_khz * (unsigned)depth) / 16ULL;
    return ((unsigned long long)clock_khz * (unsigned)depth) / 8ULL;
}

static int nac_dc_cap_has(const char *dc_cap, const char *token)
{
    size_t len = strlen(token);
    const char *p = dc_cap;
    while ((p = strstr(p, token)) != NULL) {
        int left_ok = (p == dc_cap) || isspace((unsigned char)p[-1]);
        int right_ok = !p[len] || isspace((unsigned char)p[len]);
        if (left_ok && right_ok) return 1;
        p += len;
    }
    return 0;
}

static int nac_dc_cap_supports(const char *dc_cap, int cs, int depth)
{
    if (!dc_cap || !*dc_cap) return 1;
    const char *prefix = (cs == 0) ? "rgb," : (cs == 1) ? "422," : (cs == 2) ? "444," : "420,";
    char exact[16];
    snprintf(exact, sizeof(exact), "%s%dbit", prefix, depth);
    if (nac_dc_cap_has(dc_cap, exact)) return 1;
    if (cs == 1 && (nac_dc_cap_has(dc_cap, "422,12bit") ||
                    (depth <= 10 && nac_dc_cap_has(dc_cap, "422,10bit"))))
        return 1;
    return 0;
}

static int nac_pick_tx_color(const struct drm_mode_modeinfo *mode, int *cs_out, int *depth_out)
{
    unsigned clock_khz = mode ? mode->clock : 0;
    unsigned max_tmds_khz = 600000U;
    int max_tmds_mhz = 0;
    if (nac_parse_env_int("NAC_TX_MAX_TMDS_MHZ", 50, 6000, &max_tmds_mhz) == 0)
        max_tmds_khz = (unsigned)max_tmds_mhz * 1000U;
    char dc_cap[512] = {0};
    int have_dc_cap = 0;
    const char *dc_path = getenv("NAC_DC_CAP_PATH");
    FILE *f = fopen(dc_path && *dc_path ? dc_path : "/sys/class/amhdmitx/amhdmitx0/dc_cap", "r");
    if (f) {
        size_t n = fread(dc_cap, 1, sizeof(dc_cap) - 1, f);
        fclose(f);
        dc_cap[n] = '\0';
        have_dc_cap = n > 0;
    }
    int cs = -1, depth = -1;
    if (nac_parse_env_int("NAC_TX_COLORSPACE", 0, 3, &cs) == 0 &&
        nac_parse_env_int("NAC_TX_COLORDEPTH", 8, 12, &depth) == 0 &&
        (depth == 8 || depth == 10 || depth == 12)) {
        int bw_ok = !clock_khz || nac_tmds_khz(clock_khz, cs, depth) <= max_tmds_khz;
        int cap_ok = !have_dc_cap || nac_dc_cap_supports(dc_cap, cs, depth);
        if (bw_ok && cap_ok) {
            *cs_out = cs;
            *depth_out = depth;
            return 0;
        }
    }
    if (!have_dc_cap) return -1;
    static const int order_hi[] = {2, 0, 1, 3};
    static const int order_lo[] = {2, 0, 1};
    const int *order = clock_khz > 300000U ? order_hi : order_lo;
    unsigned n = clock_khz > 300000U ? 4U : 3U;
    static const int depths[] = {10, 8, 12};
    for (unsigned i = 0; i < n; ++i) {
        for (unsigned j = 0; j < 3U; ++j) {
            if (!nac_dc_cap_supports(dc_cap, order[i], depths[j])) continue;
            if (clock_khz && nac_tmds_khz(clock_khz, order[i], depths[j]) > max_tmds_khz) continue;
            *cs_out = order[i];
            *depth_out = depths[j];
            return 0;
        }
    }
    return -1;
}

static int nac_apply_tx_color(int fd, uint32_t connector_id, const struct drm_mode_modeinfo *mode)
{
    int cs = -1, depth = -1;
    if (nac_pick_tx_color(mode, &cs, &depth)) return 0;
    const char *names[] = {"color_space", "color_depth", "color_force", "UPDATE"};
    uint32_t prop_ids[4] = {0};
    uint32_t ids[128] = {0};
    uint64_t values[128] = {0};
    struct drm_set_client_cap atomic = {.capability = DRM_CLIENT_CAP_ATOMIC, .value = 1};
    struct drm_mode_obj_get_properties props = {
        .obj_id = connector_id,
        .obj_type = DRM_MODE_OBJECT_CONNECTOR,
        .count_props = 128,
        .props_ptr = (uintptr_t)ids,
        .prop_values_ptr = (uintptr_t)values
    };
    if (ioctl(fd, DRM_IOCTL_SET_CLIENT_CAP, &atomic) ||
        ioctl(fd, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, &props) ||
        props.count_props > 128)
        return 0;
    for (unsigned i = 0; i < props.count_props; ++i) {
        struct drm_mode_get_property p = {.prop_id = ids[i]};
        if (ioctl(fd, DRM_IOCTL_MODE_GETPROPERTY, &p)) return -1;
        for (unsigned j = 0; j < 4; ++j) {
            if (!strcmp(names[j], p.name)) prop_ids[j] = ids[i];
        }
    }
    if (!prop_ids[0] || !prop_ids[1]) return 0;
    uint32_t send_ids[4] = {0};
    uint64_t send_vals[4] = {0};
    uint32_t count = 0;
    send_ids[count] = prop_ids[0]; send_vals[count++] = (uint64_t)cs;
    send_ids[count] = prop_ids[1]; send_vals[count++] = (uint64_t)depth;
    if (prop_ids[2]) { send_ids[count] = prop_ids[2]; send_vals[count++] = 1; }
    if (prop_ids[3]) { send_ids[count] = prop_ids[3]; send_vals[count++] = 1; }
    struct drm_mode_atomic a = {
        .count_objs = 1,
        .objs_ptr = (uintptr_t)&connector_id,
        .count_props_ptr = (uintptr_t)&count,
        .props_ptr = (uintptr_t)send_ids,
        .prop_values_ptr = (uintptr_t)send_vals,
        .flags = DRM_MODE_ATOMIC_ALLOW_MODESET | DRM_MODE_ATOMIC_TEST_ONLY
    };
    if (ioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a)) return -1;
    a.flags = DRM_MODE_ATOMIC_ALLOW_MODESET;
    return ioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a);
}

int present_display(struct settings_surface *surface)
{
    if (ioctl(surface->fd, DRM_IOCTL_MODE_SETCRTC, &surface->crtc)) return -1;
    return nac_apply_tx_color(surface->fd, surface->connector, &surface->crtc.mode);
}

size_t surface_size(void) { return sizeof(struct settings_surface); }
