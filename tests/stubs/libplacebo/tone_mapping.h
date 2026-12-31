/* SPDX-License-Identifier: LGPL-2.1-or-later */
/*
 * Minimal standalone stub of <libplacebo/tone_mapping.h> for offline host unit
 * tests (tests/test_dvmeta_and_dvcurve.py) when full libplacebo headers are not
 * installed or NIGHT_ARC_PL_BUILD is unset.
 */
#ifndef LIBPLACEBO_TONE_MAPPING_H_
#define LIBPLACEBO_TONE_MAPPING_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum pl_hdr_scaling {
    PL_HDR_PQ = 0,
    PL_HDR_NORM,
    PL_HDR_NITS,
    PL_HDR_SQRT,
    PL_HDR_SCALING_COUNT,
};

struct pl_tone_map_params;

struct pl_tone_map_function {
    const char *name;
    const char *description;
    enum pl_hdr_scaling scaling;
    void (*map)(float *lut, const struct pl_tone_map_params *params);
    void (*map_inverse)(float *lut, const struct pl_tone_map_params *params);
    void *priv;
    const char *param_desc;
    float param_min;
    float param_def;
    float param_max;
};

struct pl_tone_map_constants {
    float knee_adaptation;
    float knee_minimum;
    float knee_maximum;
    float knee_default;
    float knee_offset;
    float slope_tuning;
    float slope_offset;
    float spline_contrast;
    float reinhard_contrast;
    float linear_knee;
    float exposure;
};

#define PL_TONE_MAP_CONSTANTS  \
    .knee_adaptation   = 0.4f, \
    .knee_minimum      = 0.1f, \
    .knee_maximum      = 0.8f, \
    .knee_default      = 0.4f, \
    .knee_offset       = 1.0f, \
    .slope_tuning      = 1.5f, \
    .slope_offset      = 0.2f, \
    .spline_contrast   = 0.5f, \
    .reinhard_contrast = 0.5f, \
    .linear_knee       = 0.3f, \
    .exposure          = 1.0f,

struct pl_tone_map_params {
    const struct pl_tone_map_function *function;
    struct pl_tone_map_constants constants;
    enum pl_hdr_scaling input_scaling;
    enum pl_hdr_scaling output_scaling;
    size_t lut_size;
    float input_min;
    float input_max;
    float input_avg;
    float output_min;
    float output_max;
};

void pl_tone_map_params_infer(struct pl_tone_map_params *params);
float pl_tone_map_sample(float x, const struct pl_tone_map_params *params);

#endif /* LIBPLACEBO_TONE_MAPPING_H_ */
