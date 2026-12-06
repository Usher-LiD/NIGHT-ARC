/* Set up a DRM framebuffer for the independent settings process. Closing the
 * inherited DRM file description releases its framebuffer and GEM objects. */
#include <stdint.h>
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

int present_display(struct settings_surface *surface)
{
    return ioctl(surface->fd,DRM_IOCTL_MODE_SETCRTC,&surface->crtc);
}

size_t surface_size(void) { return sizeof(struct settings_surface); }
