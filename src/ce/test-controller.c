/* Exercise the real controller helpers with a simulated frontend and sysfs. */
#include <amlogic/tvin.h>
#include <assert.h>
#include <fcntl.h>
#include <errno.h>
#define VDIN "/dev/vdin0"
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

typedef struct { int h,v,depth,rx_yuv422; } rx_info;
typedef struct { bool opened; int vfd; } v13c1_session;
static int stop_requested, depth, commands, seq, phase, bad_readback;
static bool opened, gpu;
static unsigned long long pool_epoch, armed_epoch;
static int v13c1_profile(const rx_info *r) { return r->h==3840 && r->v==2160 ? 2 : 1; }
static int v13c1_acquire(v13c1_session *s,rx_info *r,struct tvin_info_s *i,int profile)
{
    assert(!opened && profile==2 && seq++==0);
    opened=s->opened=true;
    *r=(rx_info){3840,2160,depth,1};
    *i=(struct tvin_info_s){.status=TVIN_SIG_STATUS_STABLE,.cfmt=TVIN_YUV422};
    return 0;
}
static int v13c1_teardown(v13c1_session *s)
{
    assert(s->opened && seq++==1);
    s->opened=opened=false;
    return 0;
}
static FILE *state_open(const char *path,const char *mode)
{
    static char buf[256];
    assert(strstr(path,"nac_mif_arm") && !strcmp(mode,"r"));
    int n=snprintf(buf,sizeof(buf),
        "active=%u epoch=%llu armed=%u arm_epoch=%llu attempted=%d writer_started=%d gpu_read=%u\n",
        pool_epoch!=0,pool_epoch,armed_epoch!=0,armed_epoch,phase>0,phase==1,gpu);
    return fmemopen(buf,(size_t)n,"r");
}
static int capture_fake_open(const char *name,int flags)
{
    assert(!strcmp(name,VDIN) && flags==(O_RDWR|O_CLOEXEC) && !opened && seq==2);
    return 17;
}
static int v13c1_write_one(const char *path,const char *cmd)
{
    int fd;
    unsigned long long epoch;
    assert(strstr(path,"capture_bind") && !opened && seq==2);
    assert(sscanf(cmd,"%d %llu",&fd,&epoch)==2 && fd==17);
    ++commands;
    if (pool_epoch) { errno=EBUSY;return -1; }
    pool_epoch=armed_epoch=epoch;
    if (bad_readback) gpu=true;
    return 0;
}
#define fopen state_open
#define open capture_fake_open
#include "v13d1-owner.inc"
#undef open
#undef fopen

static void reset(void)
{
    capture_current=false;capture_epoch=7;pool_epoch=armed_epoch=0;
    capture_armed=opened=gpu=false;
    phase=commands=seq=stop_requested=bad_readback=0;depth=10;
}
int main(void)
{
    v13c1_session s={0};
    reset();
    assert(!capture_prepare(&s) && !s.opened && s.vfd==17 && capture_armed && commands==1);
    assert(capture_cleanup()!=0); /* VDIN file has not been released */
    pool_epoch=armed_epoch=0;
    assert(!capture_cleanup());
    reset();pool_epoch=8;
    assert(capture_prepare(&s) && commands==1 && pool_epoch==8);
    reset();depth=8;
#ifdef NAC_TEST_VSYNC_MENU
    assert(!capture_prepare(&s) && capture_armed);
#else
    assert(capture_prepare(&s) && !commands && s.opened);
    assert(!v13c1_teardown(&s));
#endif
    reset();bad_readback=1;
    assert(capture_prepare(&s) && capture_armed);
    pool_epoch=armed_epoch=0;
    assert(!capture_cleanup());
    reset();assert(!capture_prepare(&s));armed_epoch=0;phase=1;
    assert(!capture_verify_started() && capture_cleanup());
    phase=2;
    assert(!capture_cleanup() && commands==1);
    reset();assert(!capture_prepare(&s));pool_epoch=armed_epoch=8;
    assert(!capture_cleanup() && armed_epoch==8 && commands==1);
    reset();capture_current=true;depth=8;
    assert(!capture_prepare(&s));
    rx_info rgb={3840,2160,8,0};
    struct tvin_info_s stable={.status=TVIN_SIG_STATUS_STABLE};
    assert(!capture_signal_ok(&rgb,&stable));
    puts("PASS: probe/close/bind order, same fd, busy pool, signal rejection, abort, quarantine, replacement pool");
}
