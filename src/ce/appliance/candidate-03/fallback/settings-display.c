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

int main(int argc, char **argv)
{
    if (argc != 2) return 2;
    int fd = open("/dev/dri/card0", O_RDWR);
    if (fd < 0) { perror("DRM open"); return 1; }
    struct drm_mode_modeinfo modes[128] = {0};
    struct drm_mode_get_connector con = {.connector_id=146, .count_modes=128,
        .modes_ptr=(uintptr_t)modes};
    if (ioctl(fd,DRM_IOCTL_MODE_GETCONNECTOR,&con) || con.connection!=1 ||
        !con.count_modes || con.count_modes>128) return 1;
    int best=-1;
    uint64_t best_score=0;
    for (unsigned i=0;i<con.count_modes;i++) {
        const struct drm_mode_modeinfo *v=&modes[i];
        if ((v->flags & DRM_MODE_FLAG_INTERLACE) || !strncmp(v->name,"dummy",5) ||
            !v->hdisplay || !v->vdisplay || v->hdisplay>4096 || v->vdisplay>2160) continue;
        unsigned hz=v->vrefresh>60 ? 60 : v->vrefresh;
        uint64_t score=(uint64_t)v->hdisplay*v->vdisplay*1024 + hz*4 +
            (v->vrefresh==60 ? 2 : 0) + !!(v->type & DRM_MODE_TYPE_PREFERRED);
        if (best<0 || score>best_score) { best=i; best_score=score; }
    }
    if (best<0) return 1;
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
    if (ioctl(fd,DRM_IOCTL_MODE_SETCRTC,&crtc)) { perror("DRM mode"); return 1; }
    char dev[20],w[20],h[20],pitch[20],offset[32];
    snprintf(dev,sizeof dev,"%d",fd); snprintf(w,sizeof w,"%u",buf.width);
    snprintf(h,sizeof h,"%u",buf.height); snprintf(pitch,sizeof pitch,"%u",buf.pitch);
    snprintf(offset,sizeof offset,"%llu",(unsigned long long)map.offset);
    execl("/usr/bin/python3","python3","-u",argv[1],dev,w,h,pitch,offset,(char *)0);
    perror("settings"); return 1;
}
