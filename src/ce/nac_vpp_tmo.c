// SPDX-License-Identifier: GPL-2.0
/*
 * NIGHT ARC (NAC) Candidate-08 VPP VD1_HDR2 Real-Time DTM & Genlock Engine.
 *
 * Evaluates 128-bin VD1_HDR2 hardware histograms and ST 2094-40 HDR10+ dynamic
 * metadata on VSYNC, interpolates libplacebo-generated 2D OGAIN/OETF/CGAIN
 * tables and Pre-Blend 3x3 Gamut matrices in integer arithmetic, and trims
 * the T7 HDMI PLL fractional divider via a bumpless PI Genlock servo.
 */

#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/spinlock.h>
#include <linux/string.h>
#include <linux/slab.h>
#include <linux/math64.h>
#include <linux/jiffies.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/amvecm/amvecm.h>
#include <linux/amlogic/media/registers/regs/viu_regs.h>

#include "arch/vpp_regs.h"
#include "arch/vpp_hdr_regs.h"
#include "reg_helper.h"
#include "set_hdr2_v0.h"
#include "amcsc.h"
#include "nac_vpp_tmo.h"

extern u32 hist_maxrgb_luminance[128];
extern void set_oetf_lut(enum hdr_module_sel module_sel,
			 struct hdr_proc_lut_param_s *hdr_lut_param,
			 enum vpp_index_e vpp_index);
extern void set_c_gain(enum hdr_module_sel module_sel,
		       struct hdr_proc_lut_param_s *hdr_lut_param,
		       enum vpp_index_e vpp_index);
extern u32 hd21_read_reg(u32 vaddr);
extern void hd21_write_reg(u32 vaddr, u32 val);
extern u32 get_tvin_delay(void);
extern void vpp_dither_bits_comp_mode(bool mode);
extern bool nac_hdmitx21_is_rgb(void);

#define NAC_HPLL_CTRL0          ((5u << 24) + (0x70u << 2))
#define NAC_HPLL_CTRL1          ((5u << 24) + (0x71u << 2))
#define NAC_ENCP_MAX_LNCNT_REG  0x1bae
#define NAC_ENCP_INFO_READ_REG  0x271d
#define NAC_GL_PLL_MAX          6500

/* Double-buffered LUT storage in BSS (~96 KB total, zero IRQ alloc risk). */
static struct nac_vpp_blob nac_vpp_blobs[2];
static int nac_vpp_active_slot = -1;
static DEFINE_SPINLOCK(nac_vpp_cfg_lock);

static struct {
	int enable;
	int lldv_dtm;
	int hdr10p_mode;   /* 0 = authored ST 2094-40, 1 = manual libplacebo */
	int output_range;  /* 0 = sdr, 1 = hdr10_peak */
	int adapt_speed;   /* 0 = normal, 1 = calm, 2 = fast */
	int genlock_en;    /* 1 = on (default), 0 = off */
	int dither_8bit;   /* 0 = 10/12-bit, 1 = 8-bit VPP dither */
	int gamut_mode;    /* 0 = bt2020, 1 = bt709, 2 = p3_d65 */
	int ll422_carrier; /* 1 only during active GPU 81³ 12-bit YUV422 byte-carrier */
	int tx_rgb;        /* -1 = auto from live hdmitx21, 0 = YUV TX, 1 = RGB TX */
	int policy_dirty;
	u32 peak_nits;
} nac_cfg = {
	.enable = 0,
	.lldv_dtm = 0,
	.hdr10p_mode = 0,
	.output_range = 0,
	.adapt_speed = 0,
	.genlock_en = 1,
	.dither_8bit = 0,
	.gamut_mode = 0,
	.ll422_carrier = 0,
	.tx_rgb = -1,
	.peak_nits = 100,
};

static struct {
	int active;
	int signal_mode; /* 0=none, 1=sdr, 2=hdr10, 3=hdr10plus, 4=hlg, 5=lldv */
	int hdr10p_active;
	int applied_dither;
	u32 smooth_peak_q8;
	u32 smooth_avg_q8;
	u32 prev_hist[128];
	bool have_hist;
	u32 cut_count;
	u64 frames;
	unsigned long last_vsync_jiffies;
} nac_rt;

/* Integer PI Genlock servo state */
static DEFINE_SPINLOCK(nac_gl_lock);
static struct {
	u32 pll_base;
	u32 pll_last;
	int pll_ofs;
	s64 tgt_u;
	s64 integ;
	s64 phase_u;
	s64 win_min;
	u64 win_step_sum;
	int win_cnt;
	int prev_line;
	u32 prev_vtotal;
	int err_lines;
	int good_streak;
	int far_streak;
	int lock_state; /* 0 = off, 1 = pulling in, 2 = locked */
	bool tgt_valid;
	int was_on;
} nac_gl = {
	.pll_last = ~0u,
	.prev_line = -1,
};

static u8 *nac_staging_buf;
static size_t nac_staging_len;
static DEFINE_MUTEX(nac_staging_mtx);

static inline s64 nac_clamp64(s64 v, s64 lo, s64 hi)
{
	if (v < lo)
		return lo;
	if (v > hi)
		return hi;
	return v;
}

static void nac_gl_pll_apply(int ofs)
{
	unsigned long flags;
	u32 cur, v;

	ofs = clamp(ofs, -NAC_GL_PLL_MAX, NAC_GL_PLL_MAX);
	spin_lock_irqsave(&nac_gl_lock, flags);
	cur = hd21_read_reg(NAC_HPLL_CTRL1) & 0x1ffffu;
	if (cur != nac_gl.pll_last) {
		nac_gl.pll_base = cur;
		nac_gl.pll_ofs = 0;
	}
	v = ((u32)((int)nac_gl.pll_base + ofs)) & 0x1ffffu;
	if (v != cur)
		hd21_write_reg(NAC_HPLL_CTRL1,
			       (hd21_read_reg(NAC_HPLL_CTRL1) & ~0x1ffffu) | v);
	if (((hd21_read_reg(NAC_HPLL_CTRL0) >> 30) & 3u) != 3u) {
		hd21_write_reg(NAC_HPLL_CTRL1,
			       (hd21_read_reg(NAC_HPLL_CTRL1) & ~0x1ffffu) |
			       nac_gl.pll_base);
		v = nac_gl.pll_base;
		ofs = 0;
	}
	nac_gl.pll_last = v;
	nac_gl.pll_ofs = ofs;
	spin_unlock_irqrestore(&nac_gl_lock, flags);
}

static void nac_gl_servo_decide(bool new_timing, s64 m, u32 vt)
{
	const int kp = 40, ki = 2, slew = 100;
	int on = READ_ONCE(nac_cfg.genlock_en) && READ_ONCE(nac_cfg.enable);
	int prev = READ_ONCE(nac_gl.pll_ofs);
	s64 e, integ_next, u;
	int ofs;

	if (new_timing || !on || vt < 200) {
		int need_restore = nac_gl.was_on;

		nac_gl.was_on = 0;
		nac_gl.tgt_valid = false;
		nac_gl.good_streak = 0;
		nac_gl.far_streak = 0;
		WRITE_ONCE(nac_gl.lock_state, 0);
		if (need_restore && nac_gl.pll_last != ~0u)
			nac_gl_pll_apply(0);
		return;
	}

	if (!nac_gl.tgt_valid || !nac_gl.was_on) {
		int target = (int)(vt / 6);
		s64 rem = m % (s64)vt;
		s64 base;

		if (rem < 0)
			rem += vt;
		base = m - rem;
		nac_gl.tgt_u = base + target;
		if (nac_gl.tgt_u - m > (s64)vt / 2)
			nac_gl.tgt_u -= vt;
		else if (m - nac_gl.tgt_u > (s64)vt / 2)
			nac_gl.tgt_u += vt;
		nac_gl.tgt_valid = true;
		nac_gl.integ = prev;
		nac_gl.was_on = 1;
	}

	e = m - nac_gl.tgt_u;
	if (e > (s64)vt / 2 || e < -((s64)vt / 2)) {
		if (++nac_gl.far_streak >= 5) {
			/* Mismatched RX/TX frame rates: disengage cleanly */
			nac_gl.far_streak = 0;
			nac_gl.tgt_valid = false;
			nac_gl.good_streak = 0;
			WRITE_ONCE(nac_gl.lock_state, 0);
			nac_gl_pll_apply(0);
			return;
		}
	} else {
		nac_gl.far_streak = 0;
	}

	e = nac_clamp64(e, -(s64)vt, (s64)vt);
	WRITE_ONCE(nac_gl.err_lines, (int)e);
	nac_gl.good_streak = (abs((int)e) <= 3) ? (nac_gl.good_streak + 1) : 0;
	WRITE_ONCE(nac_gl.lock_state, nac_gl.good_streak >= 4 ? 2 : 1);

	integ_next = nac_clamp64(nac_gl.integ - (s64)ki * e,
				 -NAC_GL_PLL_MAX, NAC_GL_PLL_MAX);
	u = integ_next - (s64)kp * e;
	ofs = (int)nac_clamp64(u, prev - slew, prev + slew);
	if (!((u > prev + slew || u > NAC_GL_PLL_MAX) && integ_next > nac_gl.integ) &&
	    !((u < prev - slew || u < -NAC_GL_PLL_MAX) && integ_next < nac_gl.integ))
		nac_gl.integ = integ_next;

	nac_gl_pll_apply(ofs);
}

void nac_vpp_on_vdin0_vsync(void)
{
	u32 line, vt;

	if (!READ_ONCE(nac_cfg.genlock_en) || !READ_ONCE(nac_cfg.enable)) {
		if (READ_ONCE(nac_gl.was_on))
			nac_gl_servo_decide(true, 0, 0);
		return;
	}
	vt = (READ_VPP_REG(NAC_ENCP_MAX_LNCNT_REG) & 0x1fffu) + 1u;
	line = (READ_VPP_REG(NAC_ENCP_INFO_READ_REG) >> 16) & 0x1fffu;
	if (vt <= 200)
		return;
	if (line >= vt)
		line %= vt;

	if (nac_gl.prev_line >= 0 && vt == nac_gl.prev_vtotal) {
		int d = (int)line - nac_gl.prev_line;

		if (d > (int)vt / 2)
			d -= (int)vt;
		else if (d < -((int)vt / 2))
			d += (int)vt;
		nac_gl.phase_u += d;
		nac_gl.win_step_sum += (u64)(d < 0 ? -d : d);
		if (!nac_gl.win_cnt || nac_gl.phase_u < nac_gl.win_min)
			nac_gl.win_min = nac_gl.phase_u;
		if (++nac_gl.win_cnt >= 60) {
			/* Heterogeneous RX/TX frame rates (avg phase step > vt/16 per frame):
			 * keep Genlock cleanly bypassed without perturbing HPLL_CTRL1. */
			bool rate_mismatch = nac_gl.win_step_sum > ((u64)vt * 60ULL) / 16ULL;
			nac_gl_servo_decide(rate_mismatch, nac_gl.win_min, vt);
			nac_gl.win_cnt = 0;
			nac_gl.win_step_sum = 0;
		}
	} else {
		nac_gl.phase_u = line;
		nac_gl.win_cnt = 0;
		nac_gl.win_step_sum = 0;
		nac_gl_servo_decide(true, 0, vt);
	}
	nac_gl.prev_vtotal = vt;
	nac_gl.prev_line = (int)line;
}
EXPORT_SYMBOL(nac_vpp_on_vdin0_vsync);

void nac_vpp_tmo_init(void)
{
	nac_rt.smooth_peak_q8 = 1000u << 8;
	nac_rt.smooth_avg_q8 = 80u << 8;
}

bool nac_vpp_dtm_enabled(void)
{
	return READ_ONCE(nac_cfg.enable) != 0 && READ_ONCE(nac_vpp_active_slot) >= 0;
}
EXPORT_SYMBOL(nac_vpp_dtm_enabled);

bool nac_vpp_lldv_dtm_enabled(void)
{
	return READ_ONCE(nac_cfg.enable) != 0 && READ_ONCE(nac_cfg.lldv_dtm) != 0;
}
EXPORT_SYMBOL(nac_vpp_lldv_dtm_enabled);

bool nac_vpp_ll422_carrier_active(void)
{
	return READ_ONCE(nac_cfg.ll422_carrier) != 0;
}
EXPORT_SYMBOL(nac_vpp_ll422_carrier_active);

static bool nac_effective_tx_rgb(void)
{
	int cfg = READ_ONCE(nac_cfg.tx_rgb);

	if (cfg >= 0)
		return cfg != 0;
	return nac_hdmitx21_is_rgb();
}

bool nac_vpp_consume_policy_dirty(void)
{
	if (!READ_ONCE(nac_cfg.policy_dirty))
		return false;
	WRITE_ONCE(nac_cfg.policy_dirty, 0);
	return true;
}
EXPORT_SYMBOL(nac_vpp_consume_policy_dirty);

int nac_vpp_output_range_mode(void)
{
	return READ_ONCE(nac_cfg.output_range);
}
EXPORT_SYMBOL(nac_vpp_output_range_mode);

int nac_vpp_gamut_mode_get(void)
{
	return READ_ONCE(nac_cfg.gamut_mode);
}
EXPORT_SYMBOL(nac_vpp_gamut_mode_get);

int nac_vpp_hdr10p_curve_mode(void)
{
	return READ_ONCE(nac_cfg.hdr10p_mode);
}
EXPORT_SYMBOL(nac_vpp_hdr10p_curve_mode);

u32 nac_vpp_target_peak_nits(void)
{
	u32 p = READ_ONCE(nac_cfg.peak_nits);

	return (p >= 20u && p <= 10000u) ? p : 100u;
}
EXPORT_SYMBOL(nac_vpp_target_peak_nits);

static void nac_find_bracket(const u16 *anchors, int n, u32 val,
			     int *i0, int *i1, u32 *w_q8)
{
	int i;

	if (val <= anchors[0]) {
		*i0 = 0;
		*i1 = 0;
		*w_q8 = 0;
		return;
	}
	if (val >= anchors[n - 1]) {
		*i0 = n - 1;
		*i1 = n - 1;
		*w_q8 = 0;
		return;
	}
	for (i = 0; i < n - 1; i++) {
		if (val >= anchors[i] && val <= anchors[i + 1]) {
			u32 span = anchors[i + 1] - anchors[i];

			*i0 = i;
			*i1 = i + 1;
			*w_q8 = span ? (((val - anchors[i]) << 8) / span) : 0;
			return;
		}
	}
	*i0 = n - 1;
	*i1 = n - 1;
	*w_q8 = 0;
}

static void nac_program_preblend_gamut(const s32 coef[9], int gamut_mode,
				       int output_range, bool tx_rgb,
				       int vpp_index)
{
	static const s32 ycbcr_2020[9] = {
		230, 594, 52,
		-125, -323, 448,
		448, -412, -36
	};
	static const s32 ycbcr_709[9] = {
		186, 627, 63,
		-103, -345, 448,
		448, -407, -41
	};
	/* Keep 3x3 GMUT primaries uncompressed for BT.2020 / HDR10 Peak, while
	 * selecting Rec.709 RGB->YCbCr whenever HDMI TX is outputting RGB so
	 * T7 hdmitx21's fixed Rec.709 VP_CMS_CSC0 (0x0865) cancels to Identity.
	 */
	bool bt2020_gamut = (output_range == 1 || gamut_mode == 0);
	bool bt2020_ycc = !tx_rgb && bt2020_gamut;
	const s32 *m = bt2020_ycc ? ycbcr_2020 : ycbcr_709;
	int vpp_sel = vpp_index;
	s32 c[9];
	int i, r;

	if (bt2020_gamut) {
		memset(c, 0, sizeof(c));
		c[0] = 256;
		c[4] = 256;
		c[8] = 256;
	} else {
		/* T7 VD1_HDR2 runs gmt_bit_mode=1 (32-bit EOTF): GMUT_CTRL=0x18
		 * selects 8-bit fractional coefficients (256=1.0) + 33-bit OOTF.
		 * Convert mapper.c's 2048=1.0 coefficients to 256=1.0 and preserve
		 * exact D65 neutral white (row sum == 256).
		 */
		for (i = 0; i < 9; i++) {
			s32 v = (coef[i] >= 0) ? ((coef[i] + 4) / 8)
					       : ((coef[i] - 4) / 8);

			c[i] = clamp_t(s32, v, -2048, 2047);
		}
		for (r = 0; r < 3; r++) {
			s32 sum = c[r * 3 + 0] + c[r * 3 + 1] + c[r * 3 + 2];
			s32 err = 256 - sum;

			if (err >= -3 && err <= 3)
				c[r * 3 + r] = clamp_t(s32, c[r * 3 + r] + err,
						       -2048, 2047);
		}
	}

	/* Keep mode=1 (gamut before OOTF) + GMUT_CTRL=0x18 (shift=8 | oo_33bit)
	 * active even for BT.2020 bypass so T7's 33-bit OOTF datapath never wraps.
	 */
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VD1_HDR2_CTRL, 1, 6, 2, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_GMUT_CTRL, 0x18, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_GMUT_COEF0,
				    ((u32)(c[1] & 0xffff) << 16) |
				    (u32)(c[0] & 0xffff), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_GMUT_COEF1,
				    ((u32)(c[3] & 0xffff) << 16) |
				    (u32)(c[2] & 0xffff), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_GMUT_COEF2,
				    ((u32)(c[5] & 0xffff) << 16) |
				    (u32)(c[4] & 0xffff), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_GMUT_COEF3,
				    ((u32)(c[7] & 0xffff) << 16) |
				    (u32)(c[6] & 0xffff), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_GMUT_COEF4,
				    (u32)(c[8] & 0xffff), vpp_sel);

	/* Match VD1_HDR2 RGB->YCbCr output matrix & CGAIN luma weights to the
	 * active HDMI wire container (BT.2020 NCL vs BT.709).
	 */
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_CGAIN_COEF0,
				    ((u32)(m[1] << 2) << 16) |
				    (u32)(m[0] << 2), vpp_sel);
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VD1_HDR2_CGAIN_COEF1,
					 (u32)(m[2] << 2), 0, 12, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXO_COEF00_01,
				    ((u32)(m[0] & 0x1fff) << 16) |
				    (u32)(m[1] & 0x1fff), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXO_COEF02_10,
				    ((u32)(m[2] & 0x1fff) << 16) |
				    (u32)(m[3] & 0x1fff), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXO_COEF11_12,
				    ((u32)(m[4] & 0x1fff) << 16) |
				    (u32)(m[5] & 0x1fff), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXO_COEF20_21,
				    ((u32)(m[6] & 0x1fff) << 16) |
				    (u32)(m[7] & 0x1fff), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXO_COEF22,
				    (u32)(m[8] & 0x1fff), vpp_sel);
}

static void nac_measure_scene_hist(const u32 hist[128], u32 max_cap_nits,
				   u32 *out_peak, u32 *out_avg, bool *out_cut)
{
	u64 total = 0, weighted_sum = 0, diff_sum = 0;
	u64 thresh_995, acc = 0;
	u32 peak = 1000, avg = 80;
	int i;

	for (i = 0; i < 128; i++) {
		u32 cnt = hist[i];
		u32 lum = hist_maxrgb_luminance[i];

		if (lum > max_cap_nits)
			lum = max_cap_nits;
		total += cnt;
		weighted_sum += (u64)cnt * (u64)lum;
		if (nac_rt.have_hist) {
			u32 prev = nac_rt.prev_hist[i];

			diff_sum += (cnt > prev) ? (cnt - prev) : (prev - cnt);
		}
		nac_rt.prev_hist[i] = cnt;
	}

	if (total < 1024) {
		*out_peak = nac_rt.smooth_peak_q8 >> 8;
		*out_avg = nac_rt.smooth_avg_q8 >> 8;
		*out_cut = false;
		return;
	}

	thresh_995 = div64_u64(total * 995ULL, 1000ULL);
	for (i = 0; i < 128; i++) {
		acc += hist[i];
		if (acc >= thresh_995) {
			peak = hist_maxrgb_luminance[i];
			break;
		}
	}
	if (peak > max_cap_nits)
		peak = max_cap_nits;
	if (peak < 100)
		peak = 100;

	avg = (u32)div64_u64(weighted_sum, total);
	if (avg < 5)
		avg = 5;
	if (avg > 400)
		avg = 400;

	*out_cut = nac_rt.have_hist && (div64_u64(diff_sum * 100ULL, total) >= 42ULL);
	nac_rt.have_hist = true;
	*out_peak = peak;
	*out_avg = avg;
}

void nac_vpp_on_vsync_frame(struct vframe_s *vf, int source_format,
			    int hdr_proc_mode, int hdr10p_proc_mode,
			    int vpp_index)
{
	static const u16 hlg_peaks[NAC_VPP_HLG_PEAK_BINS] = {
		100, 180, 280, 400, 550, 700, 850, 1000
	};
	static const u16 hlg_avgs[NAC_VPP_HLG_AVG_BINS] = {
		10, 40, 110, 250
	};
	/* Frame-rate-normalized IIR alpha (Q8) at 60Hz reference:
	 * normal (~0.45s -> 9/256), calm (~1.2s -> 3/256), fast (~0.16s -> 24/256) */
	static const u32 base_alpha_60hz[3] = { 9, 3, 24 };
	/* Static BSS LUT work buffer keeps ARM64 VSYNC IRQ stack < 128 bytes. */
	static struct hdr_proc_lut_param_s lut_param;
	const struct nac_vpp_blob *b;
	int slot = READ_ONCE(nac_vpp_active_slot);
	bool is_hlg = (source_format == HDRTYPE_HLG) ||
		      (source_format == HDRTYPE_CUVA_HLG);
	bool is_hdr10p = (source_format == HDRTYPE_HDR10PLUS) ||
			 (vf && ((vf->signal_type >> 8) & 0xff) == 0x30);
	bool is_hdr = is_hlg || is_hdr10p ||
		      (source_format == HDRTYPE_HDR10) ||
		      (source_format == HDRTYPE_CUVA_HDR);
	bool scene_cut = false;
	u32 raw_peak, raw_avg, peak_nits, avg_nits;
	u32 fps = 60, alpha_q8;
	int speed, out_range, gamut_mode, hdr10p_manual, i;

	(void)hdr_proc_mode;
	(void)hdr10p_proc_mode;

	if (!READ_ONCE(nac_cfg.enable) || slot < 0 || !is_hdr) {
		WRITE_ONCE(nac_rt.active, 0);
		if (!is_hdr)
			WRITE_ONCE(nac_rt.signal_mode, source_format == HDRTYPE_SDR ? 1 : 0);
		return;
	}

	b = &nac_vpp_blobs[slot & 1];
	if (b->magic != NAC_VPP_BLOB_MAGIC)
		return;

	if (vf && vf->duration > 0 && vf->duration <= 9600)
		fps = clamp_t(u32, 96000u / vf->duration, 24u, 120u);

	speed = clamp_t(int, READ_ONCE(nac_cfg.adapt_speed), 0, 2);
	alpha_q8 = clamp_t(u32, (base_alpha_60hz[speed] * 60u) / fps, 2u, 128u);

	nac_measure_scene_hist(hdr_hist[NUM_HDR_HIST - 1],
			       is_hlg ? 1000u : 10000u,
			       &raw_peak, &raw_avg, &scene_cut);

	/* Incorporate static MaxCLL ceiling when available so tiny specular noise
	 * never over-dims a low-MaxCLL master, matching libplacebo peak clamp. */
	if (!is_hlg && vf && vf->prop.master_display_colour.present_flag) {
		u32 max_cll = vf->prop.master_display_colour.content_light_level.max_content;

		if (max_cll > 10000u)
			max_cll /= 10000u;
		if (max_cll >= 200u && max_cll <= 10000u && raw_peak > max_cll + 200u)
			raw_peak = max_cll;
	}

	if (scene_cut || nac_rt.frames == 0) {
		nac_rt.smooth_peak_q8 = raw_peak << 8;
		nac_rt.smooth_avg_q8 = raw_avg << 8;
		if (scene_cut)
			nac_rt.cut_count++;
	} else {
		s64 dp = (s64)(raw_peak << 8) - (s64)nac_rt.smooth_peak_q8;
		s64 da = (s64)(raw_avg << 8) - (s64)nac_rt.smooth_avg_q8;

		nac_rt.smooth_peak_q8 = (u32)((s64)nac_rt.smooth_peak_q8 +
					      ((dp * (s64)alpha_q8) >> 8));
		nac_rt.smooth_avg_q8 = (u32)((s64)nac_rt.smooth_avg_q8 +
					     ((da * (s64)alpha_q8) >> 8));
	}

	peak_nits = nac_rt.smooth_peak_q8 >> 8;
	avg_nits = nac_rt.smooth_avg_q8 >> 8;

	out_range = READ_ONCE(nac_cfg.output_range);
	gamut_mode = READ_ONCE(nac_cfg.gamut_mode);
	hdr10p_manual = READ_ONCE(nac_cfg.hdr10p_mode);

	memset(&lut_param, 0, sizeof(lut_param));
	lut_param.lut_on = 1;
	lut_param.cgain_en = 1;
	lut_param.bitdepth = 12;

	for (i = 0; i < NAC_VPP_OE_POINTS; i++)
		lut_param.oetf_lut[i] = b->oetf_lut[i];
	for (i = 0; i < NAC_VPP_CGAIN_POINTS; i++)
		lut_param.cgain_lut[i] = b->cgain_lut[i];

	/* When HDR10+ authored ST 2094-40 Bezier curve is selected, keep
	 * amvecm's native Bezier OGAIN (already written for peak_nits) and
	 * apply NAC's calibrated OETF, CGAIN, and Pre-Blend Gamut matrix. */
	if (!(is_hdr10p && hdr10p_manual == 0)) {
		int p0, p1, a0, a1;
		u32 wp, wa;

		if (is_hlg) {
			nac_find_bracket(hlg_peaks, NAC_VPP_HLG_PEAK_BINS,
					 peak_nits, &p0, &p1, &wp);
			nac_find_bracket(hlg_avgs, NAC_VPP_HLG_AVG_BINS,
					 avg_nits, &a0, &a1, &wa);
			for (i = 0; i < NAC_VPP_OE_POINTS; i++) {
				u32 g00 = b->ogain_hlg[p0][a0][i];
				u32 g01 = b->ogain_hlg[p0][a1][i];
				u32 g10 = b->ogain_hlg[p1][a0][i];
				u32 g11 = b->ogain_hlg[p1][a1][i];
				u32 g0 = ((256u - wa) * g00 + wa * g01) >> 8;
				u32 g1 = ((256u - wa) * g10 + wa * g11) >> 8;

				lut_param.ogain_lut[i] =
					((256u - wp) * g0 + wp * g1) >> 8;
			}
		} else {
			nac_find_bracket(b->peak_anchors_nits, NAC_VPP_PEAK_BINS,
					 peak_nits, &p0, &p1, &wp);
			nac_find_bracket(b->avg_anchors_nits, NAC_VPP_AVG_BINS,
					 avg_nits, &a0, &a1, &wa);
			for (i = 0; i < NAC_VPP_OE_POINTS; i++) {
				u32 g00 = b->ogain_pq[p0][a0][i];
				u32 g01 = b->ogain_pq[p0][a1][i];
				u32 g10 = b->ogain_pq[p1][a0][i];
				u32 g11 = b->ogain_pq[p1][a1][i];
				u32 g0 = ((256u - wa) * g00 + wa * g01) >> 8;
				u32 g1 = ((256u - wa) * g10 + wa * g11) >> 8;

				lut_param.ogain_lut[i] =
					((256u - wp) * g0 + wp * g1) >> 8;
			}
		}
		set_ootf_lut(VD1_HDR, &lut_param, vpp_index);
	}

	set_oetf_lut(VD1_HDR, &lut_param, vpp_index);
	set_c_gain(VD1_HDR, &lut_param, vpp_index);
	nac_program_preblend_gamut(b->gmut_coef, gamut_mode, out_range,
				   nac_effective_tx_rgb(), vpp_index);

	/* Leave OSD1_HDR2_CTRL (0x38a0) bit 13 untouched (0 = HDR_BYPASS, as
	 * programmed by amcsc_pip.c). Setting bit 13 = 1 enables the HDR2 core
	 * while MATRIXO is off, stripping the +512 Cb/Cr offset and turning
	 * the OSD menu bright green under VPP HDR10 Peak output. */

	{
		int want_dither = READ_ONCE(nac_cfg.dither_8bit) ? 1 : 0;

		if (want_dither != nac_rt.applied_dither) {
			vpp_dither_bits_comp_mode(want_dither != 0);
			nac_rt.applied_dither = want_dither;
		}
	}

	WRITE_ONCE(nac_rt.hdr10p_active, is_hdr10p ? 1 : 0);
	if (READ_ONCE(nac_cfg.lldv_dtm))
		WRITE_ONCE(nac_rt.signal_mode, 5);
	else if (is_hdr10p)
		WRITE_ONCE(nac_rt.signal_mode, 3);
	else if (is_hlg)
		WRITE_ONCE(nac_rt.signal_mode, 4);
	else
		WRITE_ONCE(nac_rt.signal_mode, 2);

	nac_rt.frames++;
	nac_rt.last_vsync_jiffies = jiffies;
	WRITE_ONCE(nac_rt.active, 1);
}
EXPORT_SYMBOL(nac_vpp_on_vsync_frame);

static void nac_parse_kv_config(const char *buf, size_t count)
{
	int was_en = READ_ONCE(nac_cfg.enable);
	bool policy_changed = false;
	char *kbuf, *cur, *line;

	kbuf = kstrndup(buf, min_t(size_t, count, 4095), GFP_KERNEL);
	if (!kbuf)
		return;
	cur = kbuf;
	while ((line = strsep(&cur, "\n; ")) != NULL) {
		char *eq = strchr(line, '=');
		int val = 0, nv;

		if (!eq)
			continue;
		*eq++ = '\0';
		if (kstrtoint(eq, 0, &val))
			continue;
		if (!strcmp(line, "enable")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.enable))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.enable, nv);
			if (!nv) {
				WRITE_ONCE(nac_rt.active, 0);
				nac_vpp_on_vdin0_vsync();
			}
		} else if (!strcmp(line, "lldv_dtm")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.lldv_dtm))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.lldv_dtm, nv);
		} else if (!strcmp(line, "hdr10p_mode")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.hdr10p_mode))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.hdr10p_mode, nv);
		} else if (!strcmp(line, "output_range")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.output_range))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.output_range, nv);
		} else if (!strcmp(line, "adapt_speed")) {
			WRITE_ONCE(nac_cfg.adapt_speed, clamp(val, 0, 2));
		} else if (!strcmp(line, "genlock")) {
			WRITE_ONCE(nac_cfg.genlock_en, val ? 1 : 0);
			if (!val && nac_gl.pll_last != ~0u)
				nac_gl_pll_apply(0);
		} else if (!strcmp(line, "dither_8bit")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.dither_8bit))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.dither_8bit, nv);
		} else if (!strcmp(line, "gamut_mode")) {
			nv = clamp(val, 0, 2);
			if (nv != READ_ONCE(nac_cfg.gamut_mode))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.gamut_mode, nv);
		} else if (!strcmp(line, "ll422_carrier")) {
			WRITE_ONCE(nac_cfg.ll422_carrier, val ? 1 : 0);
		} else if (!strcmp(line, "tx_rgb")) {
			nv = clamp(val, -1, 1);
			if (nv != READ_ONCE(nac_cfg.tx_rgb))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.tx_rgb, nv);
		} else if (!strcmp(line, "peak_nits")) {
			u32 pv = (u32)clamp(val, 20, 10000);

			if (pv != READ_ONCE(nac_cfg.peak_nits))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.peak_nits, pv);
		}
	}
	/* Never fire SIG_FORCE_CHG when VPP DTM was disabled and stays disabled,
	 * or OSD1_HDR2_MATRIXI_EN_CTRL (0x38db) will clobber an active GPU 81³
	 * 12-bit YUV422 byte-carrier session.
	 */
	if (policy_changed && (was_en || READ_ONCE(nac_cfg.enable)))
		WRITE_ONCE(nac_cfg.policy_dirty, 1);
	kfree(kbuf);
}

static bool nac_try_commit_blob(const void *data, size_t len)
{
	const struct nac_vpp_blob *src = data;
	unsigned long flags;
	int next_slot;

	if (len != sizeof(struct nac_vpp_blob))
		return false;
	if (src->magic != NAC_VPP_BLOB_MAGIC ||
	    src->version != NAC_VPP_BLOB_VERSION)
		return false;

	spin_lock_irqsave(&nac_vpp_cfg_lock, flags);
	next_slot = (nac_vpp_active_slot < 0) ? 0 : ((nac_vpp_active_slot + 1) & 1);
	memcpy(&nac_vpp_blobs[next_slot], src, sizeof(*src));
	WRITE_ONCE(nac_cfg.peak_nits, clamp_t(u32, src->peak_nits, 20u, 10000u));
	WRITE_ONCE(nac_cfg.output_range, src->output_range ? 1 : 0);
	WRITE_ONCE(nac_cfg.gamut_mode, clamp_t(int, src->gamut_mode, 0, 2));
	smp_wmb();
	WRITE_ONCE(nac_vpp_active_slot, next_slot);
	if (READ_ONCE(nac_cfg.enable))
		WRITE_ONCE(nac_cfg.policy_dirty, 1);
	spin_unlock_irqrestore(&nac_vpp_cfg_lock, flags);
	return true;
}

ssize_t nac_vpp_cfg_show(struct class *cla, struct class_attribute *attr, char *buf)
{
	(void)cla;
	(void)attr;
	return scnprintf(buf, PAGE_SIZE,
		"enable=%d\nlldv_dtm=%d\nhdr10p_mode=%d\noutput_range=%d\n"
		"adapt_speed=%d\ngenlock=%d\ndither_8bit=%d\ngamut_mode=%d\n"
		"ll422_carrier=%d\ntx_rgb=%d\n"
		"peak_nits=%u\nblob_ready=%d\nblob_size=%zu\n",
		READ_ONCE(nac_cfg.enable),
		READ_ONCE(nac_cfg.lldv_dtm),
		READ_ONCE(nac_cfg.hdr10p_mode),
		READ_ONCE(nac_cfg.output_range),
		READ_ONCE(nac_cfg.adapt_speed),
		READ_ONCE(nac_cfg.genlock_en),
		READ_ONCE(nac_cfg.dither_8bit),
		READ_ONCE(nac_cfg.gamut_mode),
		READ_ONCE(nac_cfg.ll422_carrier),
		READ_ONCE(nac_cfg.tx_rgb),
		READ_ONCE(nac_cfg.peak_nits),
		READ_ONCE(nac_vpp_active_slot) >= 0 ? 1 : 0,
		sizeof(struct nac_vpp_blob));
}

ssize_t nac_vpp_cfg_store(struct class *cla, struct class_attribute *attr,
			  const char *buf, size_t count)
{
	(void)cla;
	(void)attr;
	if (!count)
		return 0;

	/* Direct full-blob write or chunked sysfs (PAGE_SIZE=4096) binary upload */
	if (nac_try_commit_blob(buf, count)) {
		mutex_lock(&nac_staging_mtx);
		nac_staging_len = 0;
		mutex_unlock(&nac_staging_mtx);
		return count;
	}

	mutex_lock(&nac_staging_mtx);
	if ((nac_staging_len == 0 && count >= 4 &&
	     *(const u32 *)buf == NAC_VPP_BLOB_MAGIC) ||
	    (nac_staging_len > 0 &&
	     nac_staging_len + count <= sizeof(struct nac_vpp_blob))) {
		if (!nac_staging_buf)
			nac_staging_buf = kmalloc(sizeof(struct nac_vpp_blob), GFP_KERNEL);
		if (nac_staging_buf) {
			memcpy(nac_staging_buf + nac_staging_len, buf, count);
			nac_staging_len += count;
			if (nac_staging_len == sizeof(struct nac_vpp_blob)) {
				nac_try_commit_blob(nac_staging_buf, nac_staging_len);
				nac_staging_len = 0;
			}
			mutex_unlock(&nac_staging_mtx);
			return count;
		}
	}
	nac_staging_len = 0;
	mutex_unlock(&nac_staging_mtx);

	nac_parse_kv_config(buf, count);
	return count;
}

ssize_t nac_vpp_status_show(struct class *cla, struct class_attribute *attr, char *buf)
{
	static const char * const sig_names[] = {
		"none", "sdr", "hdr10", "hdr10plus", "hlg", "lldv"
	};
	static const char * const gamut_names[] = {
		"bt2020", "bt709", "p3_d65"
	};
	int active = READ_ONCE(nac_rt.active);
	int sm = clamp_t(int, READ_ONCE(nac_rt.signal_mode), 0, 5);
	int gm = clamp_t(int, READ_ONCE(nac_cfg.gamut_mode), 0, 2);
	int out_r = READ_ONCE(nac_cfg.output_range);

	(void)cla;
	(void)attr;
	if (active && time_after(jiffies, nac_rt.last_vsync_jiffies + HZ / 2))
		active = 0;
	if (out_r == 1)
		gm = 0;

	return scnprintf(buf, PAGE_SIZE,
		"active=%d\n"
		"lldv_dtm=%d\n"
		"signal_mode=%s\n"
		"hdr10p_active=%d\n"
		"output_range=%s\n"
		"gamut_mode=%s\n"
		"scene_peak_nits=%u\n"
		"scene_avg_nits=%u\n"
		"cut_count=%u\n"
		"genlock_en=%d\n"
		"genlock_state=%d\n"
		"genlock_err_lines=%d\n"
		"walk_delay_ms=%u\n"
		"frames=%llu\n",
		active,
		READ_ONCE(nac_cfg.lldv_dtm),
		sig_names[sm],
		READ_ONCE(nac_rt.hdr10p_active),
		out_r ? "hdr10_peak" : "sdr",
		gamut_names[gm],
		nac_rt.smooth_peak_q8 >> 8,
		nac_rt.smooth_avg_q8 >> 8,
		nac_rt.cut_count,
		READ_ONCE(nac_cfg.genlock_en),
		READ_ONCE(nac_gl.lock_state),
		READ_ONCE(nac_gl.err_lines),
		get_tvin_delay(),
		nac_rt.frames);
}
