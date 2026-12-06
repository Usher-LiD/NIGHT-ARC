/* Bounded on-device trial: establish a transparent primary at the advertised
 * film timing. Reuse the settings allocator; the temporary DRM file owns it. */
#include "appliance/settings-display.c"
#include <sys/mman.h>

int nac_open_film_panel(uint32_t width, uint32_t height, uint32_t refresh,
                        uint32_t *primary_fb, uint32_t geometry[3], uint64_t *offset)
{
    struct settings_surface s = { .fd = -1 };
    if (!width || !height || !refresh) { errno=EINVAL; return -1; }
    if (open_display_mode(&s, width, height, refresh))
        goto fail;
    size_t bytes = (size_t)s.pitch * s.height;
    void *pixels = mmap(NULL, bytes, PROT_WRITE, MAP_SHARED, s.fd, s.offset);
    if (pixels == MAP_FAILED)
        goto fail;
    memset(pixels, 0, bytes);
    if (munmap(pixels, bytes) || present_display(&s))
        goto fail;
    *primary_fb = s.crtc.fb_id;
    geometry[0] = s.width;
    geometry[1] = s.height;
    geometry[2] = s.pitch;
    *offset = s.offset;
    return s.fd;
fail:
    if (s.fd >= 0) {
        int saved = errno;
        close(s.fd);
        errno = saved;
    }
    return -1;
}

int nac_trial_open_24_panel(uint32_t *primary_fb, uint32_t geometry[3], uint64_t *offset)
{
    return nac_open_film_panel(3840, 2160, 24, primary_fb, geometry, offset);
}
