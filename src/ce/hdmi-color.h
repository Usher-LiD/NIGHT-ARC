#pragma once
#include <sys/ioctl.h>
#include <amlogic/tvin.h>

static inline const char *night_arc_avi_gamut(int fd)
{
    struct tvin_info_s info = {0};
    if (fd < 0 || ioctl(fd, TVIN_IOC_G_SIG_INFO, &info) ||
        info.status != TVIN_SIG_STATUS_STABLE || info.is_dvi)
        return "--";
    unsigned int c = (info.input_colorimetry >> 8) & 15;
    unsigned int ec = (info.input_colorimetry >> 12) & 15;
    if (c == 1) return "BT.601";
    if (c == 2) return "BT.709";
    if (c != 3) return "--";
    static const char *const ext[] = {
        "xvYCC601", "xvYCC709", "sYCC601", "opYCC601", "opRGB",
        "BT.2020 CL", "BT.2020"
    };
    return ec < sizeof(ext)/sizeof(ext[0]) ? ext[ec] : "Extended";
}
