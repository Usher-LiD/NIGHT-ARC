#include <spawn.h>
#include <sys/wait.h>
extern char **environ;
static pid_t panel_pid;
static double resume_after;
static pid_t presenter_pid;

static void presenter_tick(v13c1_session *s)
{
    const char *script=getenv("NIGHT_ARC_DISPLAY_OWNER");
    const char *path=getenv("NIGHT_ARC_PRESENT_SOCKET");
    if(getenv("NIGHT_ARC_SELECT_FILM") && !getenv("NIGHT_ARC_FILM_ENTRY")) return;
    if(!script || !path ||
       !((s->baseline.h==3840 && s->baseline.v==2160) ||
         (s->baseline.h==2560 && s->baseline.v==1440) ||
         (s->baseline.h==1920 && s->baseline.v==1080)) ||
       s->baseline.rate100<2390 || s->baseline.rate100>3005 ||
       (access("/run/night-arc-mapping-request",F_OK) &&
        (!getenv("NIGHT_ARC_MANUAL_TRIAL") || strcmp(getenv("NIGHT_ARC_MANUAL_TRIAL"),"1")))) return;
    if(presenter_pid>0){
        if(waitpid(presenter_pid,NULL,WNOHANG)!=presenter_pid) return;
        presenter_pid=0;
    }
    char fb[16];
    snprintf(fb,sizeof(fb),"%u",s->fb.fb_id);
    char *args[]={"python3","-u",(char *)script,"201",fb,(char *)path,NULL};
    posix_spawn_file_actions_t actions;
    if(posix_spawn_file_actions_init(&actions)) return;
    int rc=posix_spawn_file_actions_adddup2(&actions,s->dfd,201);
    pid_t child=0;
    if(!rc) rc=posix_spawn(&child,"/usr/bin/python3",&actions,NULL,args,environ);
    posix_spawn_file_actions_destroy(&actions);
    if(!rc) presenter_pid=child;
}

static void stop_presenter(void)
{
    if(presenter_pid>0){
        kill(presenter_pid,SIGTERM);
        while(waitpid(presenter_pid,NULL,0)<0 && errno==EINTR){}
        presenter_pid=0;
    }
}

static void erase_overlay(v13c1_session *s)
{
    unsigned scale=s->fb.width>=3840 ? 2 : 1;
    unsigned left=s->fb.width<768*scale ? s->fb.width-720*scale : 48*scale;
    unsigned clear_top=s->fb.height>616*scale ? s->fb.height-616*scale : 0;
    unsigned max_w=s->fb.width>left ? s->fb.width-left : 0;
    unsigned width=1632*scale;
    if(width>max_w) width=max_w;
    /* Clear the full settings panel and status-card area. */
    for (unsigned y=clear_top;y+48*scale<s->fb.height;y++) {
        memset((char *)s->mem+y*s->dumb.pitch+left*4,0,width*4);
    }
}

static void stop_overlay(void)
{
    resume_after=0;
    if (panel_pid>0) {
        kill(panel_pid,SIGTERM);
        while(waitpid(panel_pid,NULL,0)<0 && errno==EINTR) {}
        panel_pid=0;
    }
}

static int open_overlay(v13c1_session *s)
{
    const char *script=getenv("NIGHT_ARC_OVERLAY");
    if(!script) script="/usr/lib/night-arc/overlay.py";
    struct drm_mode_map_dumb map={.handle=s->dumb.handle};
    if (xioctl(s->dfd,DRM_IOCTL_MODE_MAP_DUMB,&map)) return -1;
    char width[16],height[16],pitch[16],offset[32];
    snprintf(width,sizeof(width),"%u",s->fb.width);
    snprintf(height,sizeof(height),"%u",s->fb.height);
    snprintf(pitch,sizeof(pitch),"%u",s->dumb.pitch);
    snprintf(offset,sizeof(offset),"%llu",(unsigned long long)map.offset);
    char *args[]={"python3","-u",(char *)script,"201",width,height,pitch,offset,NULL};
    posix_spawn_file_actions_t actions;
    if(posix_spawn_file_actions_init(&actions)) return -1;
    int rc=posix_spawn_file_actions_adddup2(&actions,s->dfd,201);
    if(!rc) rc=posix_spawn_file_actions_adddup2(&actions,s->vfd,202);
    if(!s_panel_requested()) erase_overlay(s);
    pid_t child=0;
    if(!rc) rc=posix_spawn(&child,"/usr/bin/python3",&actions,NULL,args,environ);
    posix_spawn_file_actions_destroy(&actions);
    if(rc) return -1;
    panel_pid=child;
    printf("NIGHT_ARC_OVERLAY_OPEN fb=%u width=%s height=%s\n",s->fb.fb_id,width,height);
    return 0;
}
