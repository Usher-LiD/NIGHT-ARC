/* Typed TVIN ioctls for the bounded LLDV queue acceptance reader. */
#include <errno.h>
#include <linux/ioctl.h>
#include <sys/ioctl.h>
#include <amlogic/tvin.h>

int nac_tvin_open(int fd)
{
    struct tvin_parm_s p = { .index = 0, .port = TVIN_PORT_HDMI0 };
    return ioctl(fd, TVIN_IOC_OPEN, &p);
}

int nac_tvin_format(int fd)
{
    struct tvin_info_s info = {0};
    if (ioctl(fd, TVIN_IOC_G_SIG_INFO, &info))
        return -1;
    return info.status == TVIN_SIG_STATUS_STABLE ? info.fmt : TVIN_SIG_FMT_NULL;
}

int nac_tvin_start(int fd, int expected)
{
    struct tvin_parm_s p = { .index = 0, .port = TVIN_PORT_HDMI0 };
    if (ioctl(fd, TVIN_IOC_G_SIG_INFO, &p.info))
        return -1;
    if (p.info.status != TVIN_SIG_STATUS_STABLE || p.info.fmt == TVIN_SIG_FMT_NULL ||
        (int)p.info.fmt != expected) {
        errno = EAGAIN;
        return -1;
    }
    return ioctl(fd, TVIN_IOC_START_DEC, &p);
}

int nac_tvin_stop(int fd) { return ioctl(fd, TVIN_IOC_STOP_DEC); }
int nac_tvin_close(int fd) { return ioctl(fd, TVIN_IOC_CLOSE); }
