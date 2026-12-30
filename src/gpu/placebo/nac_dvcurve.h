/* SPDX-License-Identifier: GPL-2.0 */
/*
 * NIGHT ARC (NAC) Dolby Vision CMv2.9 / CMv4.0 RPU Curve, Trims & Matrix Engine
 * Shared by Engine 1 (Mali-G52 97³/81³ Single-Pass 3D-LUT) and Engine 2 (T7 VPP VD1_HDR2).
 */
#ifndef NAC_DVCURVE_H
#define NAC_DVCURVE_H

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>
#include <libplacebo/tone_mapping.h>
#include "../../ce/nac_dvmeta.h"

#define NAC_RPU_MODE_OFF          0
#define NAC_RPU_MODE_DV_REF       1 /* 杜比基准: Pure 3-anchor Hermite + L2/L8 trims */
#define NAC_RPU_MODE_CUSTOM_CURVE 2 /* 自选曲线: RPU L1/L3 shot stats + user libplacebo curve + optional trims */
#define NAC_RPU_MODE_HYBRID       3 /* 混合旗舰: Dolby shadow/midtone + C1 Hermite blend to user highlight roll-off */

struct nac_dv_shot_state {
    bool valid;
    int rpu_mode;       /* NAC_RPU_MODE_* (1..3) */
    int apply_trims;    /* 1 = apply L2/L8 trims, 0 = ignore trims */
    double display_peak_nits;
    double display_black_nits;

    struct nac_dvm_meta meta;
    const struct pl_tone_map_function *user_fn;

    /* Effective shot levels (nits & PQ [0..1]) */
    double shot_min_nits;
    double shot_max_nits;
    double shot_avg_nits;
    double shot_min_pq;
    double shot_max_pq;
    double shot_avg_pq;

    /* Interpolated CMv2.9 L2 or CMv4.0 L8 trims for display_peak_nits:
     * [0]=slope, [1]=offset, [2]=power, [3]=sat_gain, [4]=chroma_weight,
     * [5]=mid_contrast, [6]=trim_own (1 for CMv4.0), [7]=clip_trim_pq12
     */
    double trim[8];

    /* Dolby 3-anchor Hermite curve in PQ [0..1] */
    double dvc_x[3];
    double dvc_y[3];
    double dvc_s[3];

    /* Float matrices & offsets for GPU PL_HOOK_RGB_INPUT */
    float ycc_to_lms_mat[9];     /* row-major 3x3 */
    float ycc_to_lms_off[3];     /* pre-offsets in [0..1], e.g. {0, 0.5, 0.5} or {0.0625, 0.5, 0.5} */
    float lms_to_bt2020_mat[9];  /* row-major 3x3: L2R_BT2020 * M_lms */
    float sat_gain;
    float chroma_weight;
};

double nac_dv_pq_to_nits(double pq);
double nac_dv_nits_to_pq(double nits);

/* Initialize `st` from a parsed `nac_dvm_meta` + target display & user curve. */
int nac_dv_shot_init(struct nac_dv_shot_state *st,
                     const struct nac_dvm_meta *meta,
                     int rpu_mode,
                     int apply_trims,
                     double display_peak_nits,
                     double display_black_nits,
                     const struct pl_tone_map_function *user_fn);

/* Evaluate tone-mapped output in PQ [0..1] for input PQ `in_pq` [0..1]. */
double nac_dv_eval_pq(const struct nac_dv_shot_state *st, double in_pq);

/* Evaluate tone-mapped output in nits [display_black..display_peak] for `in_nits`. */
double nac_dv_eval_nits(const struct nac_dv_shot_state *st, double in_nits);

/* libplacebo custom `pl_tone_map_function.map` callback (scaling = PL_HDR_PQ,
 * `params->function->priv` points to `const struct nac_dv_shot_state`).
 */
void nac_dv_pl_tone_map_lut(float *lut, const struct pl_tone_map_params *params);

/* Build VPP hardware matrices:
 *   ipt_in_q10[9]     : 1024 = 1.0 (incorporating sat_gain on P,T columns when IPT)
 *   ipt_pre_q10[3]    : 1024 = 1.0, negative
 *   tvled_gmut_q8[9]  : 256  = 1.0 ((C_gamut_q11 * LMS->2020) with D65 row-sum=256 balance)
 */
void nac_dv_build_vpp_hw_matrices(const struct nac_dv_shot_state *st,
                                  const int32_t gmut_coef_q11[9],
                                  bool bt2020_gamut,
                                  int32_t ipt_in_q10[9],
                                  int32_t ipt_pre_q10[3],
                                  int32_t tvled_gmut_q8[9]);

#endif /* NAC_DVCURVE_H */
