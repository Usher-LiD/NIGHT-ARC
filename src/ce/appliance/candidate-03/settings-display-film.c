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

/* A film requires an exact progressive 2D mode. The standalone settings UI
 * has no source timing and keeps its existing largest-canvas policy. */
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
    int best=-1;
    uint64_t best_score=0;
    for (unsigned i=0;i<con.count_modes;i++) {
        const struct drm_mode_modeinfo *v=&modes[i];
        if ((v->flags & DRM_MODE_FLAG_INTERLACE) || !strncmp(v->name,"dummy",5) ||
            !v->hdisplay || !v->vdisplay || v->hdisplay>4096 || v->vdisplay>2160) continue;
        if (width) {
            if (v->hdisplay!=width || v->vdisplay!=height || v->vrefresh!=refresh ||
                (v->flags & DRM_MODE_FLAG_3D_MASK)) continue;
            best=i;
            break;
        }
        unsigned hz=v->vrefresh>60 ? 60 : v->vrefresh;
        uint64_t score=(uint64_t)v->hdisplay*v->vdisplay*1024 + hz*4 +
            (v->vrefresh==60 ? 2 : 0) + !!(v->type & DRM_MODE_TYPE_PREFERRED);
        if (best<0 || score>best_score) { best=i; best_score=score; }
    }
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
    static const int depths[] = {10, 12, 8};
    for (unsigned j = 0; j < 3U; ++j) {
        for (unsigned i = 0; i < n; ++i) {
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

static int nac_find_prop_id(int fd, uint32_t obj_id, uint32_t obj_type,
                            const char *const *names, unsigned n_names,
                            uint32_t *out_ids, uint64_t *out_vals)
{
    uint32_t ids[128] = {0};
    uint64_t values[128] = {0};
    struct drm_mode_obj_get_properties props = {
        .obj_id = obj_id,
        .obj_type = obj_type,
        .count_props = 128,
        .props_ptr = (uintptr_t)ids,
        .prop_values_ptr = (uintptr_t)values
    };
    if (ioctl(fd, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, &props) || props.count_props > 128)
        return -1;
    for (unsigned i = 0; i < props.count_props; ++i) {
        struct drm_mode_get_property p = {.prop_id = ids[i]};
        if (ioctl(fd, DRM_IOCTL_MODE_GETPROPERTY, &p))
            return -1;
        for (unsigned j = 0; j < n_names; ++j) {
            if (!strcmp(names[j], p.name)) {
                out_ids[j] = ids[i];
                if (out_vals) out_vals[j] = values[i];
            }
        }
    }
    return 0;
}

static int nac_atomic_present_display(struct settings_surface *surface, int frac_want)
{
    int fd = surface->fd;
    struct drm_set_client_cap cap_univ = {.capability = DRM_CLIENT_CAP_UNIVERSAL_PLANES, .value = 1};
    struct drm_set_client_cap cap_atom = {.capability = DRM_CLIENT_CAP_ATOMIC, .value = 1};
    if (ioctl(fd, DRM_IOCTL_SET_CLIENT_CAP, &cap_univ) ||
        ioctl(fd, DRM_IOCTL_SET_CLIENT_CAP, &cap_atom))
        return -1;

    static const char *const crtc_names[] = {"MODE_ID", "ACTIVE"};
    uint32_t crtc_pids[2] = {0};
    if (nac_find_prop_id(fd, surface->crtc.crtc_id, DRM_MODE_OBJECT_CRTC,
                         crtc_names, 2, crtc_pids, NULL) ||
        !crtc_pids[0] || !crtc_pids[1])
        return -1;

    static const char *const conn_names[] = {
        "CRTC_ID", "FRAC_RATE_POLICY", "color_space", "color_depth", "color_force", "UPDATE"
    };
    uint32_t conn_pids[6] = {0};
    if (nac_find_prop_id(fd, surface->connector, DRM_MODE_OBJECT_CONNECTOR,
                         conn_names, 6, conn_pids, NULL) ||
        !conn_pids[0] || !conn_pids[1])
        return -1;

    uint32_t plane_list[32] = {0};
    struct drm_mode_get_plane_res pres = {
        .count_planes = 32,
        .plane_id_ptr = (uintptr_t)plane_list
    };
    if (ioctl(fd, DRM_IOCTL_MODE_GETPLANERESOURCES, &pres) ||
        !pres.count_planes || pres.count_planes > 32)
        return -1;

    static const char *const plane_names[] = {
        "type", "FB_ID", "CRTC_ID", "SRC_X", "SRC_Y", "SRC_W", "SRC_H",
        "CRTC_X", "CRTC_Y", "CRTC_W", "CRTC_H", "alpha"
    };
    uint32_t primary_id = 0;
    uint32_t primary_pids[12] = {0};
    uint32_t clear_planes[8] = {0};
    uint32_t clear_fb_pid[8] = {0};
    uint32_t clear_crtc_pid[8] = {0};
    unsigned n_clear = 0;

    for (unsigned i = 0; i < pres.count_planes; ++i) {
        struct drm_mode_get_plane pl = {.plane_id = plane_list[i]};
        if (ioctl(fd, DRM_IOCTL_MODE_GETPLANE, &pl))
            return -1;
        uint32_t pids[12] = {0};
        uint64_t pvals[12] = {0};
        if (nac_find_prop_id(fd, plane_list[i], DRM_MODE_OBJECT_PLANE,
                             plane_names, 12, pids, pvals))
            return -1;
        if (!primary_id && (pl.possible_crtcs & 1U) && pids[0] && pvals[0] == 1ULL) {
            primary_id = plane_list[i];
            memcpy(primary_pids, pids, sizeof(primary_pids));
        } else if (pids[1] && pids[2] && pvals[2] == (uint64_t)surface->crtc.crtc_id && n_clear < 8) {
            clear_planes[n_clear] = plane_list[i];
            clear_fb_pid[n_clear] = pids[1];
            clear_crtc_pid[n_clear] = pids[2];
            n_clear++;
        }
    }
    for (unsigned j = 1; j <= 10; ++j) {
        if (!primary_id || !primary_pids[j])
            return -1;
    }

    struct drm_mode_create_blob blob = {
        .data = (uintptr_t)&surface->crtc.mode,
        .length = sizeof(surface->crtc.mode)
    };
    if (ioctl(fd, DRM_IOCTL_MODE_CREATEPROPBLOB, &blob) || !blob.blob_id)
        return -1;

    int cs = -1, depth = -1;
    int want_color = (nac_pick_tx_color(&surface->crtc.mode, &cs, &depth) == 0 &&
                      conn_pids[2] && conn_pids[3]);

    for (int try_color = want_color; try_color >= 0; --try_color) {
        uint32_t objs[12] = {0};
        uint32_t counts[12] = {0};
        uint32_t prop_ids[48] = {0};
        uint64_t prop_vals[48] = {0};
        uint32_t n_objs = 0, n_props = 0;

        objs[n_objs] = primary_id;
        uint32_t p_start = n_props;
        prop_ids[n_props] = primary_pids[1];  prop_vals[n_props++] = surface->crtc.fb_id;
        prop_ids[n_props] = primary_pids[2];  prop_vals[n_props++] = surface->crtc.crtc_id;
        prop_ids[n_props] = primary_pids[3];  prop_vals[n_props++] = 0;
        prop_ids[n_props] = primary_pids[4];  prop_vals[n_props++] = 0;
        prop_ids[n_props] = primary_pids[5];  prop_vals[n_props++] = ((uint64_t)surface->width) << 16;
        prop_ids[n_props] = primary_pids[6];  prop_vals[n_props++] = ((uint64_t)surface->height) << 16;
        prop_ids[n_props] = primary_pids[7];  prop_vals[n_props++] = 0;
        prop_ids[n_props] = primary_pids[8];  prop_vals[n_props++] = 0;
        prop_ids[n_props] = primary_pids[9];  prop_vals[n_props++] = surface->width;
        prop_ids[n_props] = primary_pids[10]; prop_vals[n_props++] = surface->height;
        if (primary_pids[11]) {
            prop_ids[n_props] = primary_pids[11];
            prop_vals[n_props++] = 65535ULL;
        }
        counts[n_objs++] = n_props - p_start;

        for (unsigned k = 0; k < n_clear; ++k) {
            objs[n_objs] = clear_planes[k];
            prop_ids[n_props] = clear_fb_pid[k];   prop_vals[n_props++] = 0;
            prop_ids[n_props] = clear_crtc_pid[k]; prop_vals[n_props++] = 0;
            counts[n_objs++] = 2;
        }

        objs[n_objs] = surface->crtc.crtc_id;
        prop_ids[n_props] = crtc_pids[0]; prop_vals[n_props++] = blob.blob_id;
        prop_ids[n_props] = crtc_pids[1]; prop_vals[n_props++] = 1ULL;
        counts[n_objs++] = 2;

        objs[n_objs] = surface->connector;
        uint32_t c_start = n_props;
        prop_ids[n_props] = conn_pids[0]; prop_vals[n_props++] = surface->crtc.crtc_id;
        prop_ids[n_props] = conn_pids[1]; prop_vals[n_props++] = (uint64_t)frac_want;
        if (try_color) {
            prop_ids[n_props] = conn_pids[2]; prop_vals[n_props++] = (uint64_t)cs;
            prop_ids[n_props] = conn_pids[3]; prop_vals[n_props++] = (uint64_t)depth;
            if (conn_pids[4]) { prop_ids[n_props] = conn_pids[4]; prop_vals[n_props++] = 1ULL; }
            if (conn_pids[5]) { prop_ids[n_props] = conn_pids[5]; prop_vals[n_props++] = 1ULL; }
        }
        counts[n_objs++] = n_props - c_start;

        struct drm_mode_atomic a = {
            .count_objs = n_objs,
            .objs_ptr = (uintptr_t)objs,
            .count_props_ptr = (uintptr_t)counts,
            .props_ptr = (uintptr_t)prop_ids,
            .prop_values_ptr = (uintptr_t)prop_vals,
            .flags = DRM_MODE_ATOMIC_ALLOW_MODESET | DRM_MODE_ATOMIC_TEST_ONLY
        };
        if (ioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a) == 0) {
            a.flags = DRM_MODE_ATOMIC_ALLOW_MODESET;
            if (ioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a) == 0) {
                if (want_color && !try_color)
                    return nac_apply_tx_color(fd, surface->connector, &surface->crtc.mode);
                return 0;
            }
            break;
        }
    }

    struct drm_mode_destroy_blob dblob = {.blob_id = blob.blob_id};
    (void)ioctl(fd, DRM_IOCTL_MODE_DESTROYPROPBLOB, &dblob);
    return -1;
}

static void nac_restore_primary_plane_alpha(int fd, uint32_t crtc_id, uint32_t primary_fb_id)
{
    struct drm_set_client_cap cap_univ = {.capability = DRM_CLIENT_CAP_UNIVERSAL_PLANES, .value = 1};
    struct drm_set_client_cap cap_atom = {.capability = DRM_CLIENT_CAP_ATOMIC, .value = 1};
    if (ioctl(fd, DRM_IOCTL_SET_CLIENT_CAP, &cap_univ) ||
        ioctl(fd, DRM_IOCTL_SET_CLIENT_CAP, &cap_atom))
        return;
    uint32_t plane_list[64] = {0};
    struct drm_mode_get_plane_res pres = {
        .count_planes = 64,
        .plane_id_ptr = (uintptr_t)plane_list
    };
    if (ioctl(fd, DRM_IOCTL_MODE_GETPLANERESOURCES, &pres) ||
        !pres.count_planes || pres.count_planes > 64)
        return;
    static const char *const plane_names[] = {"type", "FB_ID", "CRTC_ID", "alpha"};
    for (unsigned i = 0; i < pres.count_planes; ++i) {
        struct drm_mode_get_plane pl = {.plane_id = plane_list[i]};
        if (ioctl(fd, DRM_IOCTL_MODE_GETPLANE, &pl))
            continue;
        uint32_t pids[4] = {0};
        uint64_t pvals[4] = {99ULL, 0ULL, 0ULL, 65535ULL};
        if (nac_find_prop_id(fd, plane_list[i], DRM_MODE_OBJECT_PLANE, plane_names, 4, pids, pvals))
            continue;
        int is_primary = (primary_fb_id && pl.fb_id == primary_fb_id && pl.crtc_id == crtc_id) ||
                         (pids[0] && pvals[0] == 1ULL &&
                          (pl.crtc_id == crtc_id || pvals[2] == (uint64_t)crtc_id || (pl.possible_crtcs & 1U)));
        if (is_primary) {
            if (pids[3] && pvals[3] != 65535ULL) {
                uint32_t obj = plane_list[i], cnt = 1, pid = pids[3];
                uint64_t val = 65535ULL;
                struct drm_mode_atomic a = {
                    .count_objs = 1,
                    .objs_ptr = (uintptr_t)&obj,
                    .count_props_ptr = (uintptr_t)&cnt,
                    .props_ptr = (uintptr_t)&pid,
                    .prop_values_ptr = (uintptr_t)&val,
                    .flags = 0
                };
                if (ioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a)) {
                    a.flags = DRM_MODE_ATOMIC_ALLOW_MODESET;
                    (void)ioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a);
                }
            }
        } else if (pids[0] && pvals[0] == 0ULL && pids[1] && pids[2] &&
                   (pl.crtc_id == crtc_id || pvals[2] == (uint64_t)crtc_id) &&
                   (!primary_fb_id || pl.fb_id != primary_fb_id)) {
            uint32_t obj = plane_list[i], cnt = 2;
            uint32_t clear_pids[2] = {pids[1], pids[2]};
            uint64_t clear_vals[2] = {0ULL, 0ULL};
            struct drm_mode_atomic a = {
                .count_objs = 1,
                .objs_ptr = (uintptr_t)&obj,
                .count_props_ptr = (uintptr_t)&cnt,
                .props_ptr = (uintptr_t)clear_pids,
                .prop_values_ptr = (uintptr_t)clear_vals,
                .flags = 0
            };
            if (ioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a)) {
                a.flags = DRM_MODE_ATOMIC_ALLOW_MODESET;
                (void)ioctl(fd, DRM_IOCTL_MODE_ATOMIC, &a);
            }
        }
    }
}

int present_display(struct settings_surface *surface)
{
    int frac_want = -1;
    if (nac_parse_env_int("NAC_FRAC_RATE_POLICY", 0, 1, &frac_want) == 0) {
        if (nac_atomic_present_display(surface, frac_want) == 0)
            return 0;
    }
    if (ioctl(surface->fd, DRM_IOCTL_MODE_SETCRTC, &surface->crtc)) return -1;
    nac_restore_primary_plane_alpha(surface->fd, surface->crtc.crtc_id, surface->crtc.fb_id);
    return nac_apply_tx_color(surface->fd, surface->connector, &surface->crtc.mode);
}

size_t surface_size(void) { return sizeof(struct settings_surface); }
