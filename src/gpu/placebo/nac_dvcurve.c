// SPDX-License-Identifier: GPL-2.0
/*
 * NIGHT ARC (NAC) Dolby Vision CMv2.9 / CMv4.0 RPU Curve, Trims & Matrix Engine.
 */
#include "nac_dvcurve.h"
#include "nac_dvcurve_table.h"
#include <math.h>
#include <string.h>

static const double NAC_PQ_M1 = 2610.0 / 16384.0;
static const double NAC_PQ_M2 = 2523.0 / 4096.0 * 128.0;
static const double NAC_PQ_C1 = 3424.0 / 4096.0;
static const double NAC_PQ_C2 = 2413.0 / 4096.0 * 32.0;
static const double NAC_PQ_C3 = 2392.0 / 4096.0 * 32.0;

#ifdef __aarch64__
static inline void nac_dv_pl_infer(struct pl_tone_map_params *tm)
{
    pl_tone_map_params_infer(tm);
}
static inline float nac_dv_pl_sample(float x, const struct pl_tone_map_params *tm)
{
    return pl_tone_map_sample(x, tm);
}
#else
__attribute__((weak)) void pl_tone_map_params_infer(struct pl_tone_map_params *params);
__attribute__((weak)) float pl_tone_map_sample(float x, const struct pl_tone_map_params *params);

static inline void nac_dv_pl_infer(struct pl_tone_map_params *tm)
{
    if (pl_tone_map_params_infer)
        pl_tone_map_params_infer(tm);
}

/* Host fallback spline/BT.2390 Hermite roll-off when libplacebo.so is not linked */
static float nac_dv_host_fallback_curve(float in_pq, const struct pl_tone_map_params *tm)
{
    double x = fmin(fmax((double)in_pq, 0.0), 1.0);
    double in_min = fmax((double)tm->input_min, 0.0);
    double in_max = fmax((double)tm->input_max, in_min + 1e-4);
    double out_min = fmax((double)tm->output_min, 0.0);
    double out_max = fmax((double)tm->output_max, out_min + 1e-4);

    if (in_max <= out_max + 1e-5)
        return (float)fmin(fmax(x, out_min), out_max);
    double e = (x - in_min) / (in_max - in_min);
    e = fmin(fmax(e, 0.0), 1.0);
    double max_lum = (out_max - in_min) / (in_max - in_min);
    max_lum = fmin(fmax(max_lum, 0.05), 1.0);
    double ks = fmax(1.5 * max_lum - 0.5, 0.0);
    double y_e;
    if (e <= ks || ks >= 1.0 - 1e-6) {
        y_e = fmin(e, max_lum);
    } else {
        double t = (e - ks) / (1.0 - ks);
        double t2 = t * t, t3 = t2 * t;
        y_e = (2.0 * t3 - 3.0 * t2 + 1.0) * ks
            + (t3 - 2.0 * t2 + t) * (1.0 - ks)
            + (-2.0 * t3 + 3.0 * t2) * max_lum;
    }
    double bpc = out_min + (in_max - in_min) * y_e * ((out_max - out_min) / fmax(out_max - in_min, 1e-4));
    return (float)fmin(fmax(bpc, out_min), out_max);
}

static inline float nac_dv_pl_sample(float x, const struct pl_tone_map_params *tm)
{
    if (pl_tone_map_sample)
        return pl_tone_map_sample(x, tm);
    return nac_dv_host_fallback_curve(x, tm);
}
#endif

double nac_dv_pq_to_nits(double e)
{
    if (!(e > 0.0))
        return 0.0;
    if (e >= 1.0)
        return 10000.0;
    double p = pow(e, 1.0 / NAC_PQ_M2);
    double n = (p > NAC_PQ_C1) ? (p - NAC_PQ_C1) : 0.0;
    double den = NAC_PQ_C2 - NAC_PQ_C3 * p;
    if (den <= 1e-12)
        return 10000.0;
    return fmin(10000.0, 10000.0 * pow(n / den, 1.0 / NAC_PQ_M1));
}

double nac_dv_nits_to_pq(double nits)
{
    if (!(nits > 0.0))
        return 0.0;
    if (nits >= 10000.0)
        return 1.0;
    double y = pow(nits / 10000.0, NAC_PQ_M1);
    return fmin(1.0, fmax(0.0, pow((NAC_PQ_C1 + NAC_PQ_C2 * y) / (1.0 + NAC_PQ_C3 * y), NAC_PQ_M2)));
}

static double nac_sat_lerp(const double *xs, const double *ys, int n, double x)
{
    int i = 0;
    while (i < n - 2 && x > xs[i + 1])
        i++;
    return ys[i] + (ys[i + 1] - ys[i]) * (x - xs[i]) / (xs[i + 1] - xs[i]);
}

static double nac_sat_weight(double display_pq, double target_pq, double src_max_pq)
{
    static const double sk[10] = { 2055, 2185, 2315, 2445, 2575, 2705, 2835, 2965, 3095, 3225 };
    static const double tg[7] = { 2081, 2315, 2575, 2851, 3079, 3400, 3696 };
    static const double a[2][10] = {
        { 1.0375, 0.7956, 0.5724, 0.3687, 0.1799, 0.0130, 0, 0, 0, 0 },
        { 1.0232, 0.8461, 0.6851, 0.5347, 0.3990, 0.2743, 0.1646, 0.0658, 0, 0 },
    };
    static const double r[2][7] = {
        { 0.4666, 0.5607, 0.6831, 0.8445, 1.0000, 1.2282, 1.3892 },
        { 0.5462, 0.6314, 0.7443, 0.8795, 1.0000, 1.1554, 1.2585 },
    };
    double d = fmin(display_pq * 4095.0, sk[9]);
    double t = fmin(fmax(target_pq * 4095.0, tg[0]), tg[6]);
    double m = (src_max_pq > 0.0) ? fmin(1.0, fmax(0.0, (src_max_pq * 4095.0 - 3079.0) / (3696.0 - 3079.0))) : 1.0;
    double w[2];

    for (int k = 0; k < 2; k++)
        w[k] = fmin(1.0, fmax(0.0, nac_sat_lerp(sk, a[k], 10, d)) * nac_sat_lerp(tg, r[k], 7, t));
    return w[0] + m * (w[1] - w[0]);
}

static double nac_cw_per_chroma(double display_pq)
{
    static const double at[3] = { 2051.0, 2183.0, 2249.0 };
    static const double k[3]  = { 3.04, 3.33, 3.60 };
    double d = fmin(at[2], fmax(at[0], display_pq * 4095.0));

    return nac_sat_lerp(at, k, 3, d);
}

static double nac_l8_target_pq12(unsigned int index)
{
    /* Official Dolby Vision Target & Mastering Display ID database (PQ12 = round(PQ(nits)*4095)):
     *  - 48 nits   (1785): IDs 16, 18, 21 (Cinema P3 D60 / DCI-white / D65, Gamma 2.6)
     *  - 100 nits  (2081): ID 1           (Home BT.709, BT.1886)
     *  - 108 nits  (2112): ID 42          (Dolby Cinema P3 D65, ST.2084)
     *  - 300 nits  (2540): IDs 24, 25     (Home HDR P3 / BT.2020, ST.2084)
     *  - 600 nits  (2851): IDs 27, 28     (Home HDR P3 / BT.2020, ST.2084)
     *  - 1000 nits (3079): IDs 20, 48, 49 (Home / Mastering P3 / BT.2020, ST.2084)
     *  - 2000 nits (3388): IDs 30, 31, 37, 38 (Home / Mastering P3 / BT.2020, ST.2084)
     *  - 4000 nits (3696): IDs 7, 8       (Mastering P3 / BT.2020, ST.2084)
     */
    switch (index) {
    case 16: case 18: case 21: return 1785.0;          /* 48 nits */
    case 1: return 2081.0;                             /* 100 nits */
    case 42: return 2112.0;                            /* 108 nits */
    case 24: case 25: return 2540.0;                   /* 300 nits */
    case 27: case 28: return 2851.0;                   /* 600 nits */
    case 20: case 48: case 49: return 3079.0;          /* 1000 nits */
    case 30: case 31: case 37: case 38: return 3388.0; /* 2000 nits */
    case 7: case 8: return 3696.0;                     /* 4000 nits */
    default: return 0.0;
    }
}

static int nac_l8_sorted(const struct nac_dvm_meta *m,
                         const uint16_t *at[NAC_DVM_MAX_L8],
                         double tg[NAC_DVM_MAX_L8])
{
    int n = 0;
    for (unsigned int i = 0; i < m->num_l8 && i < NAC_DVM_MAX_L8; i++) {
        double g = nac_l8_target_pq12(m->l8[i][0]);
        int k = n, same = 0;

        for (int j = 0; j < n; j++)
            same |= (tg[j] == g);
        if (g <= 0.0 || same)
            continue;
        for (; k > 0 && tg[k - 1] > g; k--) {
            tg[k] = tg[k - 1];
            at[k] = at[k - 1];
        }
        tg[k] = g;
        at[k] = m->l8[i];
        n++;
    }
    return n;
}

static void nac_l8_sat_weights(const double *tg, int n, double display_pq,
                               double src_max_pq12, double *w)
{
    static const double place[17] = {
        221.8, 247.0, 280.3, 317.6, 363.0, 418.5, 486.9, 565.8, 657.0,
        793.4, 967.1, 1190.0, 1478.2, 1891.2, 2467.8, 3350.6, 3993.8
    };
    const double sat_p = -0.64;
    double k = fmin((display_pq * 4095.0 - 2055.0) / 65.0, 16.0);
    double at[NAC_DVM_MAX_L8 + 1];
    int idx = (int)fmin(fmax(floor(k), 0.0), 15.0);
    int m = n;
    double l0 = log(place[idx]), l1 = log(place[idx + 1]);
    double g = exp((l0 + (l1 - l0) * (k - idx)) * sat_p);

    for (int j = 0; j < n; j++) {
        at[j] = pow(fmax(nac_dv_pq_to_nits(tg[j] / 4095.0), 1.0), sat_p);
        w[j] = 0.0;
    }
    double sm = fmin(src_max_pq12, 3696.0);
    if (sm > tg[n - 1])
        at[m++] = pow(fmax(nac_dv_pq_to_nits(sm / 4095.0), 1.0), sat_p);
    if (g >= at[0]) {
        w[0] = 1.0;
        return;
    }
    for (int j = 0; j + 1 < m; j++) {
        if (g > at[j] || g < at[j + 1])
            continue;
        double x = (at[j] - g) / (at[j] - at[j + 1]);
        w[j] = 1.0 - x;
        if (j + 1 < n)
            w[j + 1] = x;
        return;
    }
    if (m == n)
        w[n - 1] = 1.0;
}

static void nac_compute_trims(const struct nac_dvm_meta *m,
                              int apply_trims,
                              double display_peak_nits,
                              double t[8])
{
    bool has_bars = m->has_l5 && ((m->l5_left | m->l5_right | m->l5_top | m->l5_bottom) != 0);
    double d = nac_dv_nits_to_pq(display_peak_nits);

    t[0] = 1.0; t[1] = 0.0; t[2] = 1.0; t[3] = 1.0;
    t[4] = 0.0; t[5] = 0.0; t[6] = 0.0; t[7] = 0.0;
    if (!apply_trims)
        return;

    if (m->cm_version >= 40) {
        const uint16_t *at[NAC_DVM_MAX_L8];
        double tg[NAC_DVM_MAX_L8], w[NAC_DVM_MAX_L8], v[2][5] = { { 0 }, { 0 } };
        static const int from[5] = { 1, 2, 3, 6, 7 };
        double dc = d * 4095.0, sat = 0.0, cw = 0.0;
        double sm = (m->source_max_pq <= 4095) ? (double)m->source_max_pq : 0.0;
        int n = nac_l8_sorted(m, at, tg), lo = -1, hi = -1;

        if (n > 0) {
            for (int i = 0; i < n; i++) {
                if (tg[i] <= dc)
                    lo = i;
                if (tg[i] >= dc && hi < 0)
                    hi = i;
            }
            double pa = (lo >= 0) ? tg[lo] : tg[hi];
            double pb = (hi >= 0) ? tg[hi] : fmax(sm, pa);
            for (int k = 0; k < 5; k++) {
                v[0][k] = (double)at[lo >= 0 ? lo : hi][from[k]] - 2048.0;
                v[1][k] = (hi >= 0) ? ((double)at[hi][from[k]] - 2048.0) : 0.0;
            }
            double x = (pb > pa) ? fmin(1.0, fmax(0.0, (dc - pa) / (pb - pa))) : 0.0;
            double mv[5];
            for (int k = 0; k < 5; k++)
                mv[k] = v[0][k] + x * (v[1][k] - v[0][k]);

            t[0] = fmin(2.0, fmax(0.25, 1.0 + mv[0] / 2048.0));
            t[1] = fmin(0.5, fmax(-0.5, mv[1] / 2048.0));
            t[2] = fmin(2.0, fmax(0.25, 1.0 + mv[2] / 2048.0));
            if (has_bars && t[1] > 0.0)
                t[1] = 0.0;
            t[5] = mv[3] / 4096.0;
            t[6] = 1.0;
            t[7] = mv[4];

            nac_l8_sat_weights(tg, n, d, sm, w);
            for (int i = 0; i < n; i++) {
                cw  += w[i] * ((double)at[i][4] - 2048.0) / 4096.0;
                sat += w[i] * ((double)at[i][5] - 2048.0) / 4096.0;
            }
            t[3] = fmin(2.0, fmax(0.25, 1.0 + sat));
            t[4] = fmin(1.0, fmax(-1.0, round(nac_cw_per_chroma(d) * cw * 256.0) / 256.0));
            return;
        }
    }

    if (m->num_l2 == 0)
        return;

    double best_lo = -1.0, best_hi = 2.0;
    int lo = -1, hi = -1, top = -1;
    for (unsigned int i = 0; i < m->num_l2 && i < NAC_DVM_MAX_TRIMS; i++) {
        uint16_t tpq = m->l2[i][0];
        if (tpq == 0 || tpq > 4095)
            continue;
        double tg = (double)tpq / 4095.0;
        if (top < 0 || tpq > m->l2[top][0])
            top = (int)i;
        if (tg <= d && tg > best_lo) { best_lo = tg; lo = (int)i; }
        if (tg >= d && tg < best_hi) { best_hi = tg; hi = (int)i; }
    }
    if (lo < 0 && hi < 0)
        return;

    double a[3] = { 1.0, 0.0, 1.0 }, b[3] = { 1.0, 0.0, 1.0 }, pa, pb;
    #define NAC_L2_VEC(idx, dst) do { \
        (dst)[0] = (double)m->l2[idx][1] / 4096.0 + 0.5; \
        (dst)[1] = (double)m->l2[idx][2] / 4096.0 - 0.5; \
        (dst)[2] = (double)m->l2[idx][3] / 4096.0 + 0.5; \
    } while (0)

    if (lo >= 0 && hi >= 0) {
        NAC_L2_VEC(lo, a);
        NAC_L2_VEC(hi, b);
        pa = best_lo;
        pb = best_hi;
    } else if (hi >= 0) {
        /* Display < 100 nits (e.g. 50 / 85 cd/m² projector): retain 100% of lowest target trim */
        NAC_L2_VEC(hi, a);
        NAC_L2_VEC(hi, b);
        pa = pb = best_hi;
    } else {
        double sm = (m->source_max_pq > 0 && m->source_max_pq <= 4095)
                  ? ((double)m->source_max_pq / 4095.0) : 0.0;
        NAC_L2_VEC(lo, a);
        pa = best_lo;
        pb = (sm > best_lo) ? sm : best_lo;
    }
    #undef NAC_L2_VEC

    double w = (pb > pa) ? fmin(1.0, fmax(0.0, (d - pa) / (pb - pa))) : 0.0;
    for (int k = 0; k < 3; k++)
        t[k] = a[k] + w * (b[k] - a[k]);
    if (has_bars && t[1] > 0.0)
        t[1] = 0.0;
    t[0] = fmin(2.0, fmax(0.25, t[0]));
    t[1] = fmin(0.5, fmax(-0.5, t[1]));
    t[2] = fmin(2.0, fmax(0.25, t[2]));

    if (top >= 0) {
        double sm = (m->source_max_pq <= 4095) ? ((double)m->source_max_pq / 4095.0) : 0.0;
        double sw = nac_sat_weight(d, (double)m->l2[top][0] / 4095.0, sm);
        if (m->l2[top][5] <= 4095) {
            double sg = 1.0 + ((double)m->l2[top][5] - 2048.0) / 4096.0 * sw;
            t[3] = fmin(2.0, fmax(0.25, sg));
        }
        if (m->l2[top][4] <= 4095) {
            double cw = nac_cw_per_chroma(d) * ((double)m->l2[top][4] - 2048.0) / 4096.0 * sw;
            t[4] = fmin(1.0, fmax(-1.0, round(cw * 256.0) / 256.0));
        }
    }
}

static double nac_dv_mid_offset(double a, double e, double c)
{
    if (e <= 0.0)
        return 0.0;
    double fa = (a - DVC_A0) / DVC_AS;
    double fc = (c - DVC_C0) / DVC_CS;
    int i = (int)fmin(fmax(floor(fa), 0.0), DVC_NA - 2);
    int k = (int)fmin(fmax(floor(fc), 0.0), DVC_NC - 2);
    double wa = fmin(fmax(fa - i, 0.0), 1.0);
    double wc = fc - k;
    double v[2];

    for (int n = 0; n < 2; n++) {
        const uint16_t *E = DVC_E[k + n];
        int j = 0;
        while (j < DVC_NG - 2 && E[j + 1] < e)
            j++;
        double we = (E[j + 1] > E[j]) ? fmax((e - E[j]) / (double)(E[j + 1] - E[j]), 0.0) : 1.0;
        const uint16_t *r0 = DVC_D[k + n][j];
        const uint16_t *r1 = DVC_D[k + n][j + 1];
        double d0 = r0[i] + (double)(r0[i + 1] - r0[i]) * wa;
        double d1 = r1[i] + (double)(r1[i + 1] - r1[i]) * wa;
        v[n] = d0 + (d1 - d0) * we;
    }
    return fmin(fmax((v[0] + (v[1] - v[0]) * wc) / DVC_Q, 0.0), e);
}

static double nac_dv_lift(double a, double u, double c)
{
    if (u <= 0.0)
        return 0.0;
    double fa = fmin(fmax((a - DVC_LA0) / DVC_LAS, 0.0), DVC_NLA - 1);
    double fu = fmin(fmax(u / DVC_LUS, 0.0), DVC_NLU - 1);
    double fc = fmin(fmax((c - DVC_LC0) / DVC_LCS, 0.0), DVC_NLC - 1);
    int i = (int)fmin(fa, DVC_NLA - 2);
    int j = (int)fmin(fu, DVC_NLU - 2);
    int k = (int)fmin(fc, DVC_NLC - 2);
    double wa = fa - i, wu = fu - j, wc = fc - k;
    double v[2];

    for (int n = 0; n < 2; n++) {
        const uint16_t *r0 = DVC_L[k + n][j];
        const uint16_t *r1 = DVC_L[k + n][j + 1];
        double d0 = r0[i] + (double)(r0[i + 1] - r0[i]) * wa;
        double d1 = r1[i] + (double)(r1[i + 1] - r1[i]) * wa;
        v[n] = d0 + (d1 - d0) * wu;
    }
    return fmin(fmax((v[0] + (v[1] - v[0]) * wc) / DVC_Q, 0.0), u);
}

static double nac_dv_hermite_sample(const struct nac_dv_shot_state *st, double x)
{
    const double *X = st->dvc_x, *Y = st->dvc_y, *S = st->dvc_s;
    double y;

    if (x <= X[0]) {
        y = Y[0] + S[0] * (x - X[0]);
    } else if (x >= X[2]) {
        y = Y[2] + S[2] * (x - X[2]);
    } else {
        int g = (x > X[1]) ? 1 : 0;
        double xa = X[g], xb = X[g + 1];
        double ya = Y[g], yb = Y[g + 1];
        double ma = S[g], mb = S[g + 1];
        double h = xb - xa;
        double t = (h > 1e-9) ? ((x - xa) / h) : 0.0;
        double t2 = t * t, t3 = t2 * t;

        y = ya * (2.0 * t3 - 3.0 * t2 + 1.0)
          + h * (t - 2.0 * t2 + t3) * ma
          + yb * (3.0 * t2 - 2.0 * t3)
          + h * (t3 - t2) * mb;
    }
    return fmin(fmax(y, 0.0), 1.0);
}

static double nac_dv_apply_trim_pq(const struct nac_dv_shot_state *st, double y_pq)
{
    const double *t = st->trim;
    double black_pq = nac_dv_nits_to_pq(st->display_black_nits);
    double peak_pq  = nac_dv_nits_to_pq(st->display_peak_nits);

    if (t[0] == 1.0 && t[1] == 0.0 && t[2] == 1.0)
        return fmin(peak_pq, fmax(black_pq, y_pq));

    double lo = 0.0, range = 1.0;
    if (t[6] > 0.0) {
        lo = black_pq;
        range = fmax(peak_pq - lo, 1e-6);
    }
    double x = (y_pq - lo) / range * t[0] + t[1];
    double p = (x > 0.0) ? pow(fmin(x, 1.0), t[2]) : 0.0;
    double out = lo + range * p;
    return fmin(peak_pq, fmax(black_pq, out));
}

int nac_dv_shot_init(struct nac_dv_shot_state *st,
                     const struct nac_dvm_meta *meta,
                     int rpu_mode,
                     int apply_trims,
                     double display_peak_nits,
                     double display_black_nits,
                     const struct pl_tone_map_function *user_fn)
{
    static const double l2r[9] = {
        3.06441879, -2.16597676,  0.10155818,
       -0.65612108,  1.78554118, -0.12943749,
        0.01736321, -0.04725154,  1.03004253,
    };

    if (!st || !meta || rpu_mode <= NAC_RPU_MODE_OFF)
        return 0;

    memset(st, 0, sizeof(*st));
    if (!(display_peak_nits >= 20.0 && display_peak_nits <= 10000.0))
        display_peak_nits = 100.0;
    if (!(display_black_nits >= 0.0 && display_black_nits < display_peak_nits))
        display_black_nits = 0.005;

    st->valid = true;
    st->rpu_mode = (rpu_mode >= 1 && rpu_mode <= 3) ? rpu_mode : NAC_RPU_MODE_DV_REF;
    st->apply_trims = apply_trims ? 1 : 0;
    st->display_peak_nits = display_peak_nits;
    st->display_black_nits = display_black_nits;
    st->meta = *meta;
    st->user_fn = user_fn;

    nac_compute_trims(meta, st->apply_trims, display_peak_nits, st->trim);
    st->sat_gain = (float)st->trim[3];
    st->chroma_weight = (float)st->trim[4];

    /* Decode float matrices & pre-offsets from RPU header */
    double b_lms[9];
    for (int i = 0; i < 9; i++) {
        st->ycc_to_lms_mat[i] = (float)((double)meta->ycc_to_rgb_q13[i] / 8192.0);
        b_lms[i] = (double)meta->rgb_to_lms_q14[i] / 16384.0;
    }
    for (int i = 0; i < 3; i++)
        st->ycc_to_lms_off[i] = (float)((double)meta->ycc_to_rgb_off_q28[i] / (double)(1U << 28));

    for (int r = 0; r < 3; r++) {
        for (int c = 0; c < 3; c++) {
            double v = 0.0;
            for (int k = 0; k < 3; k++)
                v += l2r[r * 3 + k] * b_lms[k * 3 + c];
            st->lms_to_bt2020_mat[r * 3 + c] = (float)v;
        }
    }

    /* Resolve shot min / max / avg in 12-bit PQ codes (with L6/source fallback if L1 absent) */
    double c_min = meta->has_l1 ? (double)meta->eff_min : (double)meta->source_min_pq;
    double c_max = (meta->has_l1 && meta->eff_max > 0) ? (double)meta->eff_max
                 : (meta->source_max_pq > 0 ? (double)meta->source_max_pq : 3079.0);
    double c_avg = (meta->has_l1 && meta->eff_avg > 0) ? (double)meta->eff_avg
                 : fmin(c_max * 0.45, 1600.0);

    if (meta->cm_version >= 40) {
        c_min = fmax(0.0, fmin(c_min, c_avg - 1.0));
        c_max = fmax(c_max, c_avg + 1.0);
        c_max = fmin(4096.0, fmax(c_max + st->trim[7], c_avg + 1.0));
    }

    st->shot_min_pq = fmin(fmax(c_min / 4096.0, 0.0), 0.90);
    st->shot_max_pq = fmin(fmax(c_max / 4096.0, 3e-4), 1.0);
    st->shot_avg_pq = fmin(fmax(c_avg / 4096.0, 2e-4), st->shot_max_pq - 1e-4);
    st->shot_min_pq = fmin(st->shot_min_pq, st->shot_avg_pq - 1e-4);
    if (st->shot_min_pq < 0.0)
        st->shot_min_pq = 0.0;

    st->shot_min_nits = nac_dv_pq_to_nits(st->shot_min_pq);
    st->shot_max_nits = nac_dv_pq_to_nits(st->shot_max_pq);
    st->shot_avg_nits = nac_dv_pq_to_nits(st->shot_avg_pq);

    /* Build 3-anchor Dolby Reference Hermite curve in PQ [0..1] */
    double black_pq = nac_dv_nits_to_pq(display_black_nits);
    double top_pq   = nac_dv_nits_to_pq(display_peak_nits);
    double *x = st->dvc_x, *y = st->dvc_y, *s = st->dvc_s;

    x[0] = st->shot_min_pq;
    x[1] = st->shot_avg_pq;
    x[2] = st->shot_max_pq;

    y[1] = x[1]
         - nac_dv_mid_offset((x[1] - black_pq) * 4096.0, (x[2] - top_pq) * 4096.0, (top_pq - black_pq) * 4096.0) / 4096.0
         + nac_dv_lift((x[1] - black_pq) * 4096.0, (black_pq - x[0]) * 4096.0, (top_pq - black_pq) * 4096.0) / 4096.0;
    y[2] = fmin(y[1] + (x[2] - x[1]), top_pq);
    y[0] = fmax(y[1] - (x[1] - x[0]), black_pq);

    double dx01 = fmax(x[1] - x[0], 1e-5);
    double dx12 = fmax(x[2] - x[1], 1e-5);
    double r0 = fmax((y[1] - y[0]) / dx01, 0.0);
    double r2 = fmax((y[2] - y[1]) / dx12, 0.0);
    s[0] = r0 * r0;
    s[1] = fmax(0.0, 1.0 - (x[1] - y[1]) + st->trim[5]);
    s[2] = r2 * r2;
    return 1;
}

static double nac_dv_eval_user_curve_pq(const struct nac_dv_shot_state *st, double in_pq)
{
    double black_pq = nac_dv_nits_to_pq(fmax(st->display_black_nits, 1e-6));
    double peak_pq  = nac_dv_nits_to_pq(st->display_peak_nits);
    double in_max   = fmax(st->shot_max_pq, peak_pq);
    double in_min   = fmin(st->shot_min_pq, black_pq);
    double in_avg   = fmin(fmax(st->shot_avg_pq, in_min + 1e-4), in_max - 1e-4);

    struct pl_tone_map_params tm = {
        .function = st->user_fn,
        .constants = { PL_TONE_MAP_CONSTANTS },
        .input_scaling = PL_HDR_PQ,
        .output_scaling = PL_HDR_PQ,
        .input_min = (float)in_min,
        .input_max = (float)in_max,
        .input_avg = (float)in_avg,
        .output_min = (float)black_pq,
        .output_max = (float)peak_pq,
    };
    nac_dv_pl_infer(&tm);
    double y = (double)nac_dv_pl_sample((float)fmin(fmax(in_pq, 0.0), 1.0), &tm);
    return fmin(peak_pq, fmax(black_pq, y));
}

double nac_dv_eval_pq(const struct nac_dv_shot_state *st, double in_pq)
{
    if (!st || !st->valid)
        return in_pq;
    double x = fmin(fmax(in_pq, 0.0), 1.0);
    double y_untrimmed;

    if (st->rpu_mode == NAC_RPU_MODE_CUSTOM_CURVE) {
        y_untrimmed = nac_dv_eval_user_curve_pq(st, x);
    } else if (st->rpu_mode == NAC_RPU_MODE_HYBRID) {
        double y_dv = nac_dv_hermite_sample(st, x);
        double x_a = st->dvc_x[1];
        double x_b = x_a + 0.55 * fmax(st->dvc_x[2] - x_a, 1e-3);
        if (x <= x_a) {
            y_untrimmed = y_dv;
        } else {
            double y_usr = nac_dv_eval_user_curve_pq(st, x);
            /* Maintain monotonicity when blending from Dolby midtone to user roll-off */
            double y_dv_at_a = nac_dv_hermite_sample(st, x_a);
            double y_usr_at_a = nac_dv_eval_user_curve_pq(st, x_a);
            double peak_pq = nac_dv_nits_to_pq(st->display_peak_nits);
            if (peak_pq > y_usr_at_a + 1e-5) {
                y_usr = y_dv_at_a + (y_usr - y_usr_at_a) *
                        fmax(0.0, (peak_pq - y_dv_at_a) / (peak_pq - y_usr_at_a));
            } else {
                y_usr = fmax(y_usr, y_dv_at_a);
            }
            if (x >= x_b) {
                y_untrimmed = fmax(y_usr, y_dv_at_a);
            } else {
                double t = (x - x_a) / (x_b - x_a);
                double w = t * t * (3.0 - 2.0 * t); /* C1 Hermite smoothstep */
                y_untrimmed = y_dv * (1.0 - w) + y_usr * w;
            }
        }
    } else {
        y_untrimmed = nac_dv_hermite_sample(st, x);
    }

    return nac_dv_apply_trim_pq(st, y_untrimmed);
}

double nac_dv_eval_nits(const struct nac_dv_shot_state *st, double in_nits)
{
    double y_pq = nac_dv_eval_pq(st, nac_dv_nits_to_pq(fmax(in_nits, 0.0)));
    double y_nits = nac_dv_pq_to_nits(y_pq);
    return fmin(st->display_peak_nits, fmax(st->display_black_nits, y_nits));
}

void nac_dv_pl_tone_map_lut(float *lut, const struct pl_tone_map_params *params)
{
    if (!lut || !params || !params->function || !params->function->priv)
        return;
    const struct nac_dv_shot_state *st = (const struct nac_dv_shot_state *)params->function->priv;
    double prev = 0.0;
    for (size_t i = 0; i < params->lut_size; i++) {
        double y = nac_dv_eval_pq(st, (double)lut[i]);
        if (i > 0 && y < prev)
            y = prev; /* Guarantee strict monotonicity across 1024-point LUT */
        prev = y;
        lut[i] = (float)y;
    }
}

void nac_dv_build_vpp_hw_matrices(const struct nac_dv_shot_state *st,
                                  const int32_t gmut_coef_q11[9],
                                  bool bt2020_gamut,
                                  int32_t ipt_in_q10[9],
                                  int32_t ipt_pre_q10[3],
                                  int32_t tvled_gmut_q8[9])
{
    if (!st)
        return;

    /* 1. MATRIXI (Q10: 1024 = 1.0) + pre-offsets.
     * For IPT signals (signal_color_space == 2), fold L2/L8 sat_gain directly
     * into columns 1 & 2 (P, T) so neutral gray (column 0) stays 100% exact! */
    double sg = (st->meta.signal_color_space == 2U) ? (double)st->sat_gain : 1.0;
    for (int r = 0; r < 3; r++) {
        for (int c = 0; c < 3; c++) {
            double scale = (c == 0) ? 1.0 : sg;
            long v = lround((double)st->ycc_to_lms_mat[r * 3 + c] * scale * 1024.0);
            if (v < -4096) v = -4096;
            if (v > 4095)  v = 4095;
            ipt_in_q10[r * 3 + c] = (int32_t)v;
        }
    }
    for (int i = 0; i < 3; i++) {
        long p = -lround((double)st->ycc_to_lms_off[i] * 1024.0);
        if (p < -1024) p = -1024;
        if (p > 0)     p = 0;
        ipt_pre_q10[i] = (int32_t)p;
    }

    /* 2. Merged GMUT (Q8: 256 = 1.0) = C_gamut * M_lms_to_bt2020 with D65 row-sum=256 balance */
    for (int r = 0; r < 3; r++) {
        int32_t sum = 0;
        for (int c = 0; c < 3; c++) {
            double v = 0.0;
            if (bt2020_gamut || !gmut_coef_q11) {
                v = (double)st->lms_to_bt2020_mat[r * 3 + c] * 256.0;
            } else {
                for (int k = 0; k < 3; k++) {
                    double cg = (double)gmut_coef_q11[r * 3 + k] / 2048.0;
                    v += cg * (double)st->lms_to_bt2020_mat[k * 3 + c];
                }
                v *= 256.0;
            }
            long q = lround(v);
            if (q < -2048) q = -2048;
            if (q > 2047)  q = 2047;
            tvled_gmut_q8[r * 3 + c] = (int32_t)q;
            sum += (int32_t)q;
        }
        int32_t err = 256 - sum;
        if (err >= -4 && err <= 4) {
            int32_t diag = tvled_gmut_q8[r * 3 + r] + err;
            if (diag < -2048) diag = -2048;
            if (diag > 2047)  diag = 2047;
            tvled_gmut_q8[r * 3 + r] = diag;
        }
    }
}
