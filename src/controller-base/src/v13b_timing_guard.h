#ifndef V13B_TIMING_GUARD_H
#define V13B_TIMING_GUARD_H
#include <stdint.h>
/* Timing-only candidate. EOTF, colorspace, bpc and HDR metadata deliberately
 * do not enter the equality predicate. This is NOT a generic format engine. */
typedef struct {
    int h, v, ht, vt, rate100, interlace;
} v13b_timing;
typedef enum {
    V13B_KEEP=0,
    V13B_HOLD=1,
    V13B_SWITCH_CONFIRMED=2,
    V13B_LOSS_CONFIRMED=3
} v13b_action;
typedef struct {
    v13b_timing baseline, candidate;
    unsigned candidate_count, invalid_count;
} v13b_guard;
#define V13B_CHANGE_CONFIRM_SAMPLES 4U
#define V13B_LOSS_CONFIRM_SAMPLES 12U
#define V13B_RATE_JITTER_100 30
void v13b_guard_init(v13b_guard *g, v13b_timing baseline);
int v13b_timing_same(const v13b_timing *a, const v13b_timing *b);
v13b_action v13b_guard_observe(v13b_guard *g, int valid, const v13b_timing *sample);
#endif
