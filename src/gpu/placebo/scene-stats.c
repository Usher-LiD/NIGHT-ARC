#include "scene-stats.h"

struct scene_stats night_arc_scene_stats(const uint8_t *rgba, int width, int height,
                                         const struct scene_rect *active, const uint8_t *exclude)
{
    struct scene_rect r = {0, 0, width, height};
    if (active && active->x0 >= 0 && active->y0 >= 0 && active->x1 <= width &&
        active->y1 <= height && active->x1 > active->x0 && active->y1 > active->y0)
        r = *active;
    unsigned hist[1024] = {0}, count = 0, eligible = 0;
    uint64_t sum = 0;
    for (int y = r.y0; y < r.y1; y++) {
        for (int x = r.x0; x < r.x1; x++) {
            int idx = y * width + x;
            if (exclude && exclude[idx]) continue;
            eligible++;
            unsigned code = (rgba[4*idx] << 8) | rgba[4*idx+1];
            if (code <= 655 || !rgba[4*idx+3]) continue;
            hist[code >> 6]++;
            sum += code;
            count++;
        }
    }
    if (!eligible && exclude)
        return night_arc_scene_stats(rgba,width,height,&r,0);
    if (!count) return (struct scene_stats){0.0001f,0.0001f,0};
    unsigned bin = 0, acc = 0;
    for (; bin < 1023; bin++) {
        acc += hist[bin];
        if (acc >= count - count/1000) break;
    }
    float avg = (float)sum/(65535.0f*count);
    float peak = (bin*64+63)/65535.0f;
    return (struct scene_stats){peak > avg ? peak : avg, avg, count};
}
