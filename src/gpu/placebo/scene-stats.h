#ifndef NIGHT_ARC_SCENE_STATS_H
#define NIGHT_ARC_SCENE_STATS_H
#include <stdint.h>
/* Half-open active picture in statistics-grid coordinates. Optional exclusion
 * mask has width*height bytes in the same row order (nonzero excludes).
 * Both operate only on statistics. They never modify frame geometry. */
struct scene_rect { int x0, y0, x1, y1; };
struct scene_stats { float peak_pq, mean_pq; int included; };
struct scene_stats night_arc_scene_stats(const uint8_t *rgba, int width, int height,
                                         const struct scene_rect *active,
                                         const uint8_t *exclude);
#endif
