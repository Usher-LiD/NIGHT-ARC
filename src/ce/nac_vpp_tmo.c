// SPDX-License-Identifier: GPL-2.0
/*
 * NIGHT ARC (NAC) VPP VD1_HDR2 Real-Time DTM, TV-Led RPU & Genlock Engine.
 *
 * Evaluates 128-bin VD1_HDR2 hardware histograms, ST 2094-40 HDR10+ dynamic
 * metadata, and Standard ("TV-Led") Dolby Vision HDMI RPU payloads on VSYNC,
 * interpolates libplacebo/Dolby-reference OGAIN/OETF/CGAIN tables and
 * Pre-Blend 3x3 Gamut matrices in integer arithmetic, and trims the T7 HDMI
 * PLL fractional divider via a bumpless PI Genlock servo.
 */

#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/spinlock.h>
#include <linux/mutex.h>
#include <linux/delay.h>
#include <linux/string.h>
#include <linux/slab.h>
#include <linux/math64.h>
#include <linux/jiffies.h>
#include <linux/workqueue.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/amvecm/amvecm.h>
#include <linux/amlogic/media/registers/regs/viu_regs.h>

#include "arch/vpp_regs.h"
#include "arch/vpp_hdr_regs.h"
#include "reg_helper.h"
#include "set_hdr2_v0.h"
#include "amcsc.h"
#include "nac_vpp_tmo.h"
#include "nac_dvmeta.h"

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
extern bool nac_hdmitx21_is_hdr_or_dv(void);

#define NAC_HPLL_CTRL0          ((5u << 24) + (0x70u << 2))
#define NAC_HPLL_CTRL1          ((5u << 24) + (0x71u << 2))
#define NAC_ENCP_MAX_LNCNT_REG  0x1bae
#define NAC_ENCP_INFO_READ_REG  0x271d
#define NAC_GL_PLL_MAX          6500

#ifndef VPP_POST_MATRIX_COEF00_01
#define VPP_POST_MATRIX_COEF00_01      0x32b0
#define VPP_POST_MATRIX_COEF02_10      0x32b1
#define VPP_POST_MATRIX_COEF11_12      0x32b2
#define VPP_POST_MATRIX_COEF20_21      0x32b3
#define VPP_POST_MATRIX_COEF22         0x32b4
#define VPP_POST_MATRIX_OFFSET0_1      0x32b9
#define VPP_POST_MATRIX_OFFSET2        0x32ba
#define VPP_POST_MATRIX_PRE_OFFSET0_1  0x32bb
#define VPP_POST_MATRIX_PRE_OFFSET2    0x32bc
#define VPP_POST_MATRIX_EN_CTRL        0x32bd
#endif

#ifndef VPP_POST2_MATRIX_COEF00_01
#define VPP_POST2_MATRIX_COEF00_01     0x39a0
#define VPP_POST2_MATRIX_COEF02_10     0x39a1
#define VPP_POST2_MATRIX_COEF11_12     0x39a2
#define VPP_POST2_MATRIX_COEF20_21     0x39a3
#define VPP_POST2_MATRIX_COEF22        0x39a4
#define VPP_POST2_MATRIX_OFFSET0_1     0x39a9
#define VPP_POST2_MATRIX_OFFSET2       0x39aa
#define VPP_POST2_MATRIX_PRE_OFFSET0_1 0x39ab
#define VPP_POST2_MATRIX_PRE_OFFSET2   0x39ac
#define VPP_POST2_MATRIX_EN_CTRL       0x39ad
#endif

#ifndef VPP_LUT3D_CTRL
#define VPP_LUT3D_CTRL                 0x39d0
#define VPP_LUT3D_CBUS2RAM_CTRL        0x39d1
#define VPP_LUT3D_RAM_ADDR             0x39d2
#define VPP_LUT3D_RAM_DATA             0x39d3
#endif

/* Double-buffered LUT storage in BSS (~96 KB total, zero IRQ alloc risk). */
static struct nac_vpp_blob nac_vpp_blobs[2];
static int nac_vpp_active_slot = -1;
static DEFINE_SPINLOCK(nac_vpp_cfg_lock);

/* Double-buffered live RPU curve/matrix storage for VPP TV-Led shots. */
static struct nac_vpp_rpu_live nac_rpu_live_slots[2];
static int nac_rpu_live_slot = -1;

/* IRQ-safe pre-TVP VDIN2 hardware RPU snapshot & parser state. */
static DEFINE_SPINLOCK(nac_hw_rpu_lock);
static struct {
	u64 crc_ok_cnt;
	u64 crc_bad_cnt;
	u32 crc_bad_streak;
	u32 seq;
	u32 raw_size;
	u32 width;
	u32 height;
	int have_valid;
	u8  raw[NAC_RPU_MAX_BYTES];
	struct nac_dvm_meta meta;
	s32 ipt_in_q10[9];
	s32 ipt_pre_q10[3];
	s32 ipt_gmut_q11[9];
} nac_hw_rpu;

/* Pre-staged 17^3 3D-LUT slots in BSS (~88.5 KB total: DTM residual + SDR709 + SDR2020). */
static struct nac_vpp_lut3d_blob nac_lut3d_slots[NAC_VPP_LUT3D_NUM_SLOTS];
static int nac_lut3d_slot_valid[NAC_VPP_LUT3D_NUM_SLOTS];
static u32 nac_lut3d_slot_hash[NAC_VPP_LUT3D_NUM_SLOTS];

static struct {
	int enable;
	int lldv_dtm;
	int tvled_dtm;
	int hdr10p_mode;   /* 0 = authored ST 2094-40, 1 = manual libplacebo */
	int output_range;  /* 0 = sdr, 1 = hdr10_peak */
	int adapt_speed;   /* 0 = normal, 1 = calm, 2 = fast */
	int genlock_en;    /* 1 = on (default), 0 = off */
	int dither_8bit;   /* 0 = 10/12-bit, 1 = 8-bit VPP dither */
	int gamut_mode;    /* 0 = bt2020, 1 = bt709, 2 = p3_d65 */
	int lut3d_en;      /* 1 = enable post-DTM 17^3 hardware 3D-LUT (slot 0) */
	int sdr_lut3d_en;  /* 1 = enable direct 17^3 hardware 3D-LUT on SDR passthrough (slots 1/2) */
	int ll422_carrier; /* 1 only during active GPU 81³/97³ 12-bit YUV422 byte-carrier */
	int tx_rgb;        /* -1 = auto from live hdmitx21, 0 = YUV TX, 1 = RGB TX */
	int policy_dirty;
	u32 peak_nits;
} nac_cfg = {
	.enable = 0,
	.lldv_dtm = 0,
	.tvled_dtm = 0,
	.hdr10p_mode = 0,
	.output_range = 0,
	.adapt_speed = 0,
	.genlock_en = 1,
	.dither_8bit = 0,
	.gamut_mode = 0,
	.lut3d_en = 0,
	.sdr_lut3d_en = 0,
	.ll422_carrier = 0,
	.tx_rgb = -1,
	.peak_nits = 100,
};

static struct {
	int active;
	int signal_mode; /* 0=none, 1=sdr, 2=hdr10, 3=hdr10plus, 4=hlg, 5=lldv, 6=sdr2020, 7=tvled_dv */
	int hdr10p_active;
	int applied_dither;
	int lut3d_loaded;
	int lut3d_sram_slot;
	int lut3d_desired_slot;
	u32 lut3d_hash;
	int lut3d_hw_active;
	int lut3d_active_slot;
	int lut3d_dirty_teardown;
	int tvled_mtxi_dirty;
	u32 smooth_peak_q8;
	u32 smooth_avg_q8;
	u32 prev_hist[128];
	bool have_hist;
	u64 last_rpu_shot_hash;
	u32 cut_count;
	u64 frames;
	unsigned long last_vsync_jiffies;
	unsigned long last_lut3d_jiffies;
	s32 hw_hdr10p_ogain[NAC_VPP_OE_POINTS];
	int have_hdr10p_ogain;
	int last_hist_kind; /* 0=none, 1=hdr2_lin128, 2=vdin_code64 */
	int last_hist_sm;
	int last_hist_out_range;
	u32 last_hist_peak_nits;
	u32 last_hist_avg_nits;
	u32 last_hist_cut_count;
	u32 last_hist[128];
	u16 last_curve_65[65];
	u64 last_hist_seq;
	u64 telemetry_ticks;
	unsigned long last_hist_jiffies;
} nac_rt = {
	.lut3d_sram_slot = -1,
	.lut3d_desired_slot = -1,
	.lut3d_active_slot = -1,
};

static DEFINE_SPINLOCK(nac_hist_lock);
static u32 nac_oe_x32[NAC_VPP_OE_POINTS];
static bool nac_oe_x32_ready;

static const u32 nac_pq65_to_x32[65] = {
	0x00000000u, 0x000008fcu, 0x0000241fu, 0x00005707u, 0x0000a8d0u, 0x000121e3u,
	0x0001cc22u, 0x0002b320u, 0x0003e462u, 0x00056fa5u, 0x0007673bu, 0x0009e062u,
	0x000cf3bbu, 0x0010bdc3u, 0x00155f65u, 0x001afea2u, 0x0021c746u, 0x0029ebc7u,
	0x0033a63au, 0x003f396bu, 0x004cf223u, 0x005d289au, 0x00704223u, 0x0086b30fu,
	0x00a100ddu, 0x00bfc4c0u, 0x00e3ae80u, 0x010d87c8u, 0x013e37f9u, 0x0176c88du,
	0x01b86a26u, 0x02047a64u, 0x025c8a9eu, 0x02c267aeu, 0x033822e5u, 0x03c01c79u,
	0x045d0f8cu, 0x05122020u, 0x05e2eb51u, 0x06d39a1eu, 0x07e8f754u, 0x09288904u,
	0x0a98ae36u, 0x0c40c194u, 0x0e2941eau, 0x105c0184u, 0x12e45db4u, 0x15cf7fedu,
	0x192caa45u, 0x1d0d9170u, 0x2186c6d1u, 0x26b03599u, 0x2ca5b6b1u, 0x3387bfdcu,
	0x3b7c3366u, 0x44af56e2u, 0x4f54f8d8u, 0x5ba9ceffu, 0x69f518a3u, 0x7a8a9394u,
	0x8dccd511u, 0xa4301c39u, 0xbe3db87du, 0xdc9824ceu, 0xffffffffu,
};

static const u32 nac_hlg65_to_x32[65] = {
	0x00000000u, 0x00055555u, 0x00155555u, 0x00300000u, 0x00555555u, 0x00855555u,
	0x00c00000u, 0x01055555u, 0x01555555u, 0x01b00000u, 0x02155555u, 0x02855555u,
	0x03000000u, 0x03855555u, 0x04155555u, 0x04b00000u, 0x05555555u, 0x06055555u,
	0x06c00000u, 0x07855555u, 0x08555555u, 0x09300000u, 0x0a155555u, 0x0b055555u,
	0x0c000000u, 0x0d055555u, 0x0e155555u, 0x0f300000u, 0x10555555u, 0x11855555u,
	0x12c00000u, 0x14055555u, 0x15555555u, 0x16ba05a9u, 0x183f470du, 0x19e812b4u,
	0x1bb7a74fu, 0x1db18f69u, 0x1fd9a851u, 0x223429abu, 0x24c5adacu, 0x27933a1du,
	0x2aa24a2cu, 0x2df8d924u, 0x319d6e21u, 0x359728d2u, 0x39edcf65u, 0x3ea9ddc2u,
	0x43d4961bu, 0x4978130cu, 0x4f9f5b58u, 0x5656777fu, 0x5daa8942u, 0x65a9e550u,
	0x6e642f50u, 0x77ea7875u, 0x824f60dbu, 0x8da73bf8u, 0x9a083857u, 0xa78a8afbu,
	0xb6489eb6u, 0xc65f47ceu, 0xd7edfc64u, 0xeb1711f1u, 0xffffffffu,
};

static void nac_ensure_oe_x32(void)
{
	int bin_num = 0, i, j;

	if (READ_ONCE(nac_oe_x32_ready))
		return;
	nac_oe_x32[0] = 0u;
	for (i = 1; i < 8; i++) {
		bin_num++;
		nac_oe_x32[i] = 1u << ((i - 1) + 4);
	}
	for (j = 11; j < 20; j++) {
		for (i = 0; i < 4; i++) {
			bin_num++;
			nac_oe_x32[bin_num] = (1u << (j - 2)) * (u32)i + (1u << j);
		}
	}
	for (j = 20; j < 31; j++) {
		for (i = 0; i < 8; i++) {
			bin_num++;
			nac_oe_x32[bin_num] = (1u << (j - 3)) * (u32)i + (1u << j);
		}
	}
	for (i = 0; i < 16; i++) {
		bin_num++;
		nac_oe_x32[bin_num] = (1u << 27) * (u32)i + (1u << 31);
	}
	nac_oe_x32[NAC_VPP_OE_POINTS - 1] = 0xffffffffu;
	smp_wmb();
	WRITE_ONCE(nac_oe_x32_ready, true);
}

static u16 nac_interp_oe149_u16(const u16 lut[NAC_VPP_OE_POINTS], u32 x)
{
	int lo = 0, hi = NAC_VPP_OE_POINTS - 1;
	u32 x0, x1, span, dx;

	while (hi - lo > 1) {
		int mid = (lo + hi) >> 1;

		if (nac_oe_x32[mid] <= x)
			lo = mid;
		else
			hi = mid;
	}
	x0 = nac_oe_x32[lo];
	x1 = nac_oe_x32[hi];
	if (x1 <= x0 || x <= x0)
		return lut[lo];
	if (x >= x1)
		return lut[hi];
	span = x1 - x0;
	dx = x - x0;
	if (lut[hi] >= lut[lo])
		return (u16)(lut[lo] + (u32)div64_u64((u64)(lut[hi] - lut[lo]) * (u64)dx + (span >> 1), span));
	return (u16)(lut[lo] - (u32)div64_u64((u64)(lut[lo] - lut[hi]) * (u64)dx + (span >> 1), span));
}

static u16 nac_interp_oe149_s32(const s32 lut[NAC_VPP_OE_POINTS], u32 x)
{
	int lo = 0, hi = NAC_VPP_OE_POINTS - 1;
	u32 x0, x1, span, dx, v0, v1;

	while (hi - lo > 1) {
		int mid = (lo + hi) >> 1;

		if (nac_oe_x32[mid] <= x)
			lo = mid;
		else
			hi = mid;
	}
	v0 = (u32)clamp_t(s32, lut[lo], 0, 4095);
	v1 = (u32)clamp_t(s32, lut[hi], 0, 4095);
	x0 = nac_oe_x32[lo];
	x1 = nac_oe_x32[hi];
	if (x1 <= x0 || x <= x0)
		return (u16)v0;
	if (x >= x1)
		return (u16)v1;
	span = x1 - x0;
	dx = x - x0;
	if (v1 >= v0)
		return (u16)(v0 + (u32)div64_u64((u64)(v1 - v0) * (u64)dx + (span >> 1), span));
	return (u16)(v0 - (u32)div64_u64((u64)(v0 - v1) * (u64)dx + (span >> 1), span));
}

static void nac_record_active_vpp_scope(const u32 hist128[128],
					const s32 ogain[NAC_VPP_OE_POINTS],
					const u16 oetf[NAC_VPP_OE_POINTS],
					bool is_hlg, int sm, int out_range,
					u32 peak_nits, u32 avg_nits, u32 cut_cnt)
{
	u16 curve_tmp[65];
	u32 unity = is_hlg ? 512u : 64u;
	unsigned long flags;
	int k;

	nac_ensure_oe_x32();
	for (k = 0; k < 65; k++) {
		u32 x = is_hlg ? nac_hlg65_to_x32[k] : nac_pq65_to_x32[k];
		u16 g = nac_interp_oe149_s32(ogain, x);
		u64 u64_val = div64_u64((u64)x * (u64)g + (unity >> 1), unity);
		u32 u_x = (u64_val > 0xffffffffULL) ? 0xffffffffu : (u32)u64_val;
		u16 out12 = nac_interp_oe149_u16(oetf, u_x);

		curve_tmp[k] = (out12 > 4095u) ? 4095u : out12;
	}

	spin_lock_irqsave(&nac_hist_lock, flags);
	memcpy(nac_rt.last_hist, hist128, sizeof(nac_rt.last_hist));
	memcpy(nac_rt.last_curve_65, curve_tmp, sizeof(nac_rt.last_curve_65));
	nac_rt.last_hist_kind = 1;
	nac_rt.last_hist_sm = sm;
	nac_rt.last_hist_out_range = out_range;
	nac_rt.last_hist_peak_nits = peak_nits;
	nac_rt.last_hist_avg_nits = avg_nits;
	nac_rt.last_hist_cut_count = cut_cnt;
	nac_rt.last_hist_jiffies = jiffies;
	nac_rt.last_hist_seq++;
	spin_unlock_irqrestore(&nac_hist_lock, flags);
}

void nac_vpp_latch_hdr10p_gain(const unsigned int *gain149)
{
	int i;

	if (!gain149)
		return;
	for (i = 0; i < NAC_VPP_OE_POINTS; i++) {
		unsigned int g = gain149[i];

		nac_rt.hw_hdr10p_ogain[i] = (s32)((g > 4095u) ? 4095u : g);
	}
	WRITE_ONCE(nac_rt.have_hdr10p_ogain, 1);
}
EXPORT_SYMBOL(nac_vpp_latch_hdr10p_gain);

static DEFINE_MUTEX(nac_lut3d_hw_mtx);
static struct work_struct nac_lut3d_sram_work;
static void nac_lut3d_sram_work_fn(struct work_struct *work);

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
static size_t nac_staging_expected;
static DEFINE_MUTEX(nac_staging_mtx);

static inline s64 nac_clamp64(s64 v, s64 lo, s64 hi)
{
	if (v < lo)
		return lo;
	if (v > hi)
		return hi;
	return v;
}

/* Approximate 12-bit PQ code (0..4095) -> nits using kernel's 128-bin PQ table. */
static u32 nac_pq12_to_nits_approx(u16 pq12)
{
	u32 bin = ((u32)pq12 * 127u + 2047u) / 4095u;

	if (bin > 127u)
		bin = 127u;
	return hist_maxrgb_luminance[bin];
}

void nac_vpp_reset_hw_rpu(void)
{
	unsigned long flags;

	spin_lock_irqsave(&nac_hw_rpu_lock, flags);
	memset(&nac_hw_rpu, 0, sizeof(nac_hw_rpu));
	spin_unlock_irqrestore(&nac_hw_rpu_lock, flags);
}
EXPORT_SYMBOL(nac_vpp_reset_hw_rpu);

void nac_vpp_record_hw_rpu(const u8 *data, u32 size, bool crc_ok,
			   u32 width, u32 height)
{
	struct nac_dvm_meta parsed;
	s32 in_q10[9], pre_q10[3], gmut_q11[9];
	unsigned long flags;
	bool valid = false;

	if (crc_ok && data && size >= 71U && size <= NAC_RPU_MAX_BYTES &&
	    nac_dvm_parse(data, size, &parsed) == 0) {
		nac_dvm_vpp_matrices(&parsed, in_q10, pre_q10, gmut_q11);
		valid = true;
	}

	spin_lock_irqsave(&nac_hw_rpu_lock, flags);
	nac_hw_rpu.width = width;
	nac_hw_rpu.height = height;
	if (valid) {
		nac_hw_rpu.crc_ok_cnt++;
		nac_hw_rpu.crc_bad_streak = 0;
		nac_hw_rpu.seq++;
		nac_hw_rpu.raw_size = size;
		memcpy(nac_hw_rpu.raw, data, size);
		nac_hw_rpu.meta = parsed;
		memcpy(nac_hw_rpu.ipt_in_q10, in_q10, sizeof(in_q10));
		memcpy(nac_hw_rpu.ipt_pre_q10, pre_q10, sizeof(pre_q10));
		memcpy(nac_hw_rpu.ipt_gmut_q11, gmut_q11, sizeof(gmut_q11));
		nac_hw_rpu.have_valid = 1;
	} else {
		nac_hw_rpu.crc_bad_cnt++;
		nac_hw_rpu.crc_bad_streak++;
	}
	spin_unlock_irqrestore(&nac_hw_rpu_lock, flags);
}
EXPORT_SYMBOL(nac_vpp_record_hw_rpu);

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
	nac_ensure_oe_x32();
	nac_rt.smooth_peak_q8 = 1000u << 8;
	nac_rt.smooth_avg_q8 = 80u << 8;
	nac_rt.lut3d_sram_slot = -1;
	nac_rt.lut3d_desired_slot = -1;
	nac_rt.lut3d_active_slot = -1;
	INIT_WORK(&nac_lut3d_sram_work, nac_lut3d_sram_work_fn);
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

bool nac_vpp_tvled_dtm_enabled(void)
{
	return READ_ONCE(nac_cfg.enable) != 0 && READ_ONCE(nac_cfg.tvled_dtm) != 0;
}
EXPORT_SYMBOL(nac_vpp_tvled_dtm_enabled);

bool nac_vpp_sdr_lut3d_enabled(void)
{
	return READ_ONCE(nac_cfg.enable) == 0 &&
	       READ_ONCE(nac_cfg.sdr_lut3d_en) != 0 &&
	       !READ_ONCE(nac_cfg.ll422_carrier) &&
	       (READ_ONCE(nac_lut3d_slot_valid[NAC_VPP_LUT3D_SLOT_SDR_BT709]) != 0 ||
		READ_ONCE(nac_lut3d_slot_valid[NAC_VPP_LUT3D_SLOT_SDR_BT2020]) != 0);
}
EXPORT_SYMBOL(nac_vpp_sdr_lut3d_enabled);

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

bool nac_vpp_peek_policy_dirty(void)
{
	return READ_ONCE(nac_cfg.policy_dirty) != 0;
}
EXPORT_SYMBOL(nac_vpp_peek_policy_dirty);

bool nac_vpp_consume_policy_dirty(void)
{
	if (!READ_ONCE(nac_cfg.policy_dirty))
		return false;
	WRITE_ONCE(nac_cfg.policy_dirty, 0);
	return true;
}
EXPORT_SYMBOL(nac_vpp_consume_policy_dirty);

void nac_vpp_force_bypass_post_lut3d(void)
{
	WRITE_VPP_REG(VPP_LUT3D_CBUS2RAM_CTRL, 0);
	WRITE_VPP_REG(VPP_LUT3D_CTRL, READ_VPP_REG(VPP_LUT3D_CTRL) & ~1u);
	WRITE_VPP_REG(VPP_POST2_MATRIX_EN_CTRL,
		      READ_VPP_REG(VPP_POST2_MATRIX_EN_CTRL) & ~1u);
	WRITE_VPP_REG(VPP_POST_MATRIX_EN_CTRL,
		      READ_VPP_REG(VPP_POST_MATRIX_EN_CTRL) & ~1u);
	if (READ_ONCE(nac_rt.lut3d_hw_active)) {
		WRITE_ONCE(nac_rt.lut3d_hw_active, 0);
		WRITE_ONCE(nac_rt.lut3d_active_slot, -1);
		WRITE_ONCE(nac_rt.lut3d_dirty_teardown, 1);
	}
}
EXPORT_SYMBOL(nac_vpp_force_bypass_post_lut3d);

bool nac_vpp_post_lut3d_needs_service(void)
{
	return READ_ONCE(nac_rt.lut3d_hw_active) != 0 ||
	       READ_ONCE(nac_rt.lut3d_dirty_teardown) != 0 ||
	       READ_ONCE(nac_rt.tvled_mtxi_dirty) != 0;
}
EXPORT_SYMBOL(nac_vpp_post_lut3d_needs_service);

bool nac_vpp_post_lut3d_needs_teardown(void)
{
	bool want_dtm = nac_vpp_dtm_enabled() &&
			READ_ONCE(nac_cfg.lut3d_en) != 0 &&
			READ_ONCE(nac_lut3d_slot_valid[NAC_VPP_LUT3D_SLOT_DTM_RESIDUAL]) != 0 &&
			READ_ONCE(nac_cfg.output_range) == 0 &&
			!nac_vpp_ll422_carrier_active();
	bool want_sdr = nac_vpp_sdr_lut3d_enabled();

	if (!nac_vpp_dtm_enabled() && READ_ONCE(nac_rt.tvled_mtxi_dirty) != 0)
		return true;
	return !(want_dtm || want_sdr) &&
	       (READ_ONCE(nac_rt.lut3d_hw_active) != 0 ||
		READ_ONCE(nac_rt.lut3d_dirty_teardown) != 0);
}
EXPORT_SYMBOL(nac_vpp_post_lut3d_needs_teardown);

static void nac_restore_vd1_std_bt2020_matrixi(const struct vframe_s *vf,
					       int vpp_sel);

void nac_vpp_disable_post_lut3d_vsync(int vpp_sel)
{
	if (!nac_vpp_dtm_enabled() && READ_ONCE(nac_rt.tvled_mtxi_dirty)) {
		nac_restore_vd1_std_bt2020_matrixi(NULL, vpp_sel);
		WRITE_ONCE(nac_rt.tvled_mtxi_dirty, 0);
		WRITE_ONCE(nac_cfg.policy_dirty, 1);
	}
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VPP_LUT3D_CTRL, 0, 0, 1, vpp_sel);
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VPP_POST2_MATRIX_EN_CTRL, 0, 0, 1, vpp_sel);
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VPP_POST_MATRIX_EN_CTRL, 0, 0, 1, vpp_sel);
	WRITE_ONCE(nac_rt.lut3d_hw_active, 0);
	WRITE_ONCE(nac_rt.lut3d_active_slot, -1);
	WRITE_ONCE(nac_rt.lut3d_dirty_teardown, 0);
}
EXPORT_SYMBOL(nac_vpp_disable_post_lut3d_vsync);

enum nac_post_csc_e {
	NAC_POST_CSC_BT709_LIM  = 0,
	NAC_POST_CSC_BT2020_LIM = 1,
	NAC_POST_CSC_BT601_LIM  = 2,
	NAC_POST_CSC_BT709_FULL = 3,
};

static void nac_write_post2_ycc_to_rgb(enum nac_post_csc_e in_csc, int vpp_sel)
{
	switch (in_csc) {
	case NAC_POST_CSC_BT2020_LIM:
		/* BT.2020 Limited YCbCr -> Full RGB [1197, 0, 1726; 1197, -193, -668; 1197, 2202, 0] */
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF00_01,     0x04ad0000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF02_10,     0x06be04adu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF11_12,     0x1f3f1d64u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF20_21,     0x04ad089au, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF22,        0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_OFFSET0_1,     0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_OFFSET2,       0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_PRE_OFFSET0_1, 0x07c00600u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_PRE_OFFSET2,   0x00000600u, vpp_sel);
		break;
	case NAC_POST_CSC_BT601_LIM:
		/* BT.601 Limited YCbCr -> Full RGB [1197, 0, 1641; 1197, -403, -836; 1197, 2073, -1] */
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF00_01,     0x04ad0000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF02_10,     0x066904adu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF11_12,     0x1e6d1cbcu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF20_21,     0x04ad0819u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF22,        0x00001fffu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_OFFSET0_1,     0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_OFFSET2,       0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_PRE_OFFSET0_1, 0x07c00600u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_PRE_OFFSET2,   0x00000600u, vpp_sel);
		break;
	case NAC_POST_CSC_BT709_FULL:
		/* BT.709 Full-Range YCbCr -> Full RGB [1024, 0, 1612; 1024, -192, -480; 1024, 1900, -2] */
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF00_01,     0x04000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF02_10,     0x064c0400u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF11_12,     0x1f401e20u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF20_21,     0x0400076cu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF22,        0x00001ffeu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_OFFSET0_1,     0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_OFFSET2,       0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_PRE_OFFSET0_1, 0x00000600u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_PRE_OFFSET2,   0x00000600u, vpp_sel);
		break;
	case NAC_POST_CSC_BT709_LIM:
	default:
		/* BT.709 Limited YCbCr -> Full RGB [1197, 0, 1844; 1197, -218, -547; 1197, 2172, 3] */
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF00_01,     0x04ad0000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF02_10,     0x073404adu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF11_12,     0x1f261dddu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF20_21,     0x04ad087cu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_COEF22,        0x00000003u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_OFFSET0_1,     0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_OFFSET2,       0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_PRE_OFFSET0_1, 0x07c00600u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST2_MATRIX_PRE_OFFSET2,   0x00000600u, vpp_sel);
		break;
	}
}

static void nac_write_post_rgb_to_ycc(enum nac_post_csc_e out_csc, int vpp_sel)
{
	switch (out_csc) {
	case NAC_POST_CSC_BT2020_LIM:
		/* Full RGB -> BT.2020 Limited YCbCr [230, 594, 52; -125, -323, 448; 448, -412, -36] */
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF00_01,      0x00e60252u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF02_10,      0x00341f83u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF11_12,      0x1ebd01c0u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF20_21,      0x01c01e64u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF22,         0x00001fdcu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_OFFSET0_1,      0x00400200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_OFFSET2,        0x00000200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_PRE_OFFSET0_1,  0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_PRE_OFFSET2,    0x00000000u, vpp_sel);
		break;
	case NAC_POST_CSC_BT601_LIM:
		/* Full RGB -> BT.601 Limited YCbCr [262, 514, 100; -151, -297, 448; 448, -375, -73] */
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF00_01,      0x01060202u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF02_10,      0x00641f69u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF11_12,      0x1ed701c0u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF20_21,      0x01c01e89u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF22,         0x00001fb7u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_OFFSET0_1,      0x00400200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_OFFSET2,        0x00000200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_PRE_OFFSET0_1,  0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_PRE_OFFSET2,    0x00000000u, vpp_sel);
		break;
	case NAC_POST_CSC_BT709_FULL:
		/* Full RGB -> BT.709 Full-Range YCbCr [218, 732, 74; -117, -395, 512; 512, -465, -47] */
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF00_01,      0x00da02dcu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF02_10,      0x004a1f8bu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF11_12,      0x1e750200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF20_21,      0x02001e2fu, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF22,         0x00001fd1u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_OFFSET0_1,      0x00000200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_OFFSET2,        0x00000200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_PRE_OFFSET0_1,  0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_PRE_OFFSET2,    0x00000000u, vpp_sel);
		break;
	case NAC_POST_CSC_BT709_LIM:
	default:
		/* Full RGB -> BT.709 Limited YCbCr [186, 627, 63; -103, -345, 448; 448, -407, -41] */
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF00_01,      0x00ba0273u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF02_10,      0x003f1f99u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF11_12,      0x1ea701c0u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF20_21,      0x01c01e69u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_COEF22,         0x00001fd7u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_OFFSET0_1,      0x00400200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_OFFSET2,        0x00000200u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_PRE_OFFSET0_1,  0x00000000u, vpp_sel);
		VSYNC_WRITE_VPP_REG_VPP_SEL(VPP_POST_MATRIX_PRE_OFFSET2,    0x00000000u, vpp_sel);
		break;
	}
}

static bool nac_ensure_lut3d_slot_in_sram_irq(int target_slot)
{
	u32 want_hash;

	if (target_slot < 0 || target_slot >= (int)NAC_VPP_LUT3D_NUM_SLOTS)
		return false;
	if (!READ_ONCE(nac_lut3d_slot_valid[target_slot]))
		return false;
	want_hash = READ_ONCE(nac_lut3d_slot_hash[target_slot]);
	if (READ_ONCE(nac_rt.lut3d_loaded) &&
	    READ_ONCE(nac_rt.lut3d_sram_slot) == target_slot &&
	    READ_ONCE(nac_rt.lut3d_hash) == want_hash)
		return true;

	WRITE_ONCE(nac_rt.lut3d_desired_slot, target_slot);
	schedule_work(&nac_lut3d_sram_work);
	return false;
}

static void nac_program_post_lut3d_sandwich_vsync(enum nac_post_csc_e in_csc,
						  enum nac_post_csc_e out_csc,
						  int active_slot,
						  bool want_on,
						  int vpp_sel)
{
	if (!want_on) {
		if (READ_ONCE(nac_rt.lut3d_hw_active) ||
		    READ_ONCE(nac_rt.lut3d_dirty_teardown))
			nac_vpp_disable_post_lut3d_vsync(vpp_sel);
		return;
	}

	nac_write_post2_ycc_to_rgb(in_csc, vpp_sel);
	nac_write_post_rgb_to_ycc(out_csc, vpp_sel);

	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VPP_POST2_MATRIX_EN_CTRL, 1, 0, 1, vpp_sel);
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VPP_POST_MATRIX_EN_CTRL,  1, 0, 1, vpp_sel);
	/* Enable reg_lut3d_en (bit 0) + reg_lut3d_extend_en (bits [6:4] = 0x7) */
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VPP_LUT3D_CTRL, (0x7u << 4) | 1u, 0, 7, vpp_sel);
	WRITE_ONCE(nac_rt.lut3d_hw_active, 1);
	WRITE_ONCE(nac_rt.lut3d_active_slot, active_slot);
	WRITE_ONCE(nac_rt.lut3d_dirty_teardown, 0);
	WRITE_ONCE(nac_rt.last_lut3d_jiffies, jiffies);
}

static void nac_program_post_lut3d_vsync(int gamut_mode, int output_range,
					 bool tx_rgb, bool allow_active,
					 int vpp_sel)
{
	bool want_on = allow_active &&
		       READ_ONCE(nac_cfg.enable) != 0 &&
		       READ_ONCE(nac_cfg.lut3d_en) != 0 &&
		       output_range == 0 &&
		       !nac_vpp_ll422_carrier_active() &&
		       nac_ensure_lut3d_slot_in_sram_irq(NAC_VPP_LUT3D_SLOT_DTM_RESIDUAL);
	enum nac_post_csc_e csc = (!tx_rgb && gamut_mode == 0)
				  ? NAC_POST_CSC_BT2020_LIM
				  : NAC_POST_CSC_BT709_LIM;

	nac_program_post_lut3d_sandwich_vsync(csc, csc,
					      NAC_VPP_LUT3D_SLOT_DTM_RESIDUAL,
					      want_on, vpp_sel);
}

static void nac_program_sdr_passthrough_lut3d_vsync(struct vframe_s *vf,
						    int source_format,
						    int vpp_sel)
{
	bool is_sdr2020 = (source_format == HDRTYPE_SDR2020);
	bool is_sdr709  = (source_format == HDRTYPE_SDR);
	bool is_dv_or_hdr = false;
	int target_slot;
	bool tx_rgb, full_ycc, is_601, want_on;
	enum nac_post_csc_e in_csc, out_csc;
	u32 sig_type = vf ? vf->signal_type : 0;
	u32 prim = (sig_type >> 16) & 0xffu;
	u32 trc  = (sig_type >> 8) & 0xffu;

	if (vf && (vf->dv_input || vf->vsif.size > 0))
		is_dv_or_hdr = true;
	if (trc == 16u || trc == 18u || trc == 0x30u)
		is_dv_or_hdr = true;
	if (nac_hdmitx21_is_hdr_or_dv())
		is_dv_or_hdr = true;

	if (!(is_sdr709 || is_sdr2020) || is_dv_or_hdr ||
	    READ_ONCE(nac_cfg.enable) != 0 ||
	    READ_ONCE(nac_cfg.sdr_lut3d_en) == 0 ||
	    nac_vpp_ll422_carrier_active()) {
		nac_program_post_lut3d_sandwich_vsync(NAC_POST_CSC_BT709_LIM,
						      NAC_POST_CSC_BT709_LIM,
						      -1, false, vpp_sel);
		return;
	}

	target_slot = is_sdr2020 ? (int)NAC_VPP_LUT3D_SLOT_SDR_BT2020
				 : (int)NAC_VPP_LUT3D_SLOT_SDR_BT709;
	want_on = nac_ensure_lut3d_slot_in_sram_irq(target_slot);

	tx_rgb = nac_effective_tx_rgb();
	full_ycc = vf && ((((sig_type >> 25) & 1u) != 0) ||
			  ((vf->type & VIDTYPE_RGB_444) != 0));
	is_601 = !is_sdr2020 && (prim == 3u || prim == 5u || prim == 6u);

	if (is_sdr2020) {
		in_csc  = NAC_POST_CSC_BT2020_LIM;
		out_csc = tx_rgb ? NAC_POST_CSC_BT709_LIM : NAC_POST_CSC_BT2020_LIM;
	} else if (full_ycc) {
		in_csc  = NAC_POST_CSC_BT709_FULL;
		out_csc = tx_rgb ? NAC_POST_CSC_BT709_LIM : NAC_POST_CSC_BT709_FULL;
	} else if (is_601) {
		in_csc  = NAC_POST_CSC_BT601_LIM;
		out_csc = tx_rgb ? NAC_POST_CSC_BT709_LIM : NAC_POST_CSC_BT601_LIM;
	} else {
		in_csc  = NAC_POST_CSC_BT709_LIM;
		out_csc = NAC_POST_CSC_BT709_LIM;
	}

	nac_program_post_lut3d_sandwich_vsync(in_csc, out_csc, target_slot,
					      want_on, vpp_sel);
}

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

/* Program VD1_HDR2_MATRIXI_* ONLY (never OSD1_HDR2_*) for TV-Led IPT/YCbCr -> LMS'. */
static void nac_program_vd1_tvled_matrixi(const s32 in_q10[9],
					  const s32 pre_q10[3],
					  int vpp_sel)
{
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_EN_CTRL, 1u, vpp_sel);
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VD1_HDR2_CTRL, 1u, 4, 1, vpp_sel);
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VD1_HDR2_CTRL, 0u, 16, 1, vpp_sel);
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VD1_HDR2_CTRL, 1u, 14, 1, vpp_sel);
	VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(VD1_HDR2_CTRL, 1u, 13, 1, vpp_sel);

	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF00_01,
				    (((u32)in_q10[0] & 0x1fffu) << 16) |
				    ((u32)in_q10[1] & 0x1fffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF02_10,
				    (((u32)in_q10[2] & 0x1fffu) << 16) |
				    ((u32)in_q10[3] & 0x1fffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF11_12,
				    (((u32)in_q10[4] & 0x1fffu) << 16) |
				    ((u32)in_q10[5] & 0x1fffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF20_21,
				    (((u32)in_q10[6] & 0x1fffu) << 16) |
				    ((u32)in_q10[7] & 0x1fffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF22,
				    (u32)in_q10[8] & 0x1fffu, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_OFFSET0_1, 0u, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_OFFSET2,   0u, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_PRE_OFFSET0_1,
				    (((u32)pre_q10[0] & 0xfffu) << 16) |
				    ((u32)pre_q10[1] & 0xfffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_PRE_OFFSET2,
				    (u32)pre_q10[2] & 0xfffu, vpp_sel);
	WRITE_ONCE(nac_rt.tvled_mtxi_dirty, 1);
}

/* Restore standard Amlogic set_hdr2_v0.c VD1_HDR2_MATRIXI_* BT.2020 NCL / RGB
 * coefficients immediately upon exiting a VIDTYPE_EXT_VP_TUNNEL VFrame so stale
 * Dolby IPT-to-LMS coefficients never leak into subsequent HDR10/LLDV/Vivid/SDR frames.
 */
static void nac_restore_vd1_std_bt2020_matrixi(const struct vframe_s *vf,
					       int vpp_sel)
{
	static const s32 yuv_lim_2020[9] = {
		1197, 0, 1726,
		1197, -193, -669,
		1197, 2202, 0
	};
	static const s32 yuv_full_2020[9] = {
		1024, 0, 1510,
		1024, -169, -585,
		1024, 1927, 0
	};
	static const s32 rgb_lim[9] = {
		1192, 0, 0,
		0, 1192, 0,
		0, 0, 1192
	};
	static const s32 rgb_full[9] = {
		1024, 0, 0,
		0, 1024, 0,
		0, 0, 1024
	};
	static const s32 pre_yuv_lim[3]  = { -64, -512, -512 };
	static const s32 pre_yuv_full[3] = { 0, -512, -512 };
	static const s32 pre_rgb_lim[3]  = { -64, -64, -64 };
	static const s32 pre_rgb_full[3] = { 0, 0, 0 };
	bool is_rgb = vf && ((vf->type & VIDTYPE_RGB_444) != 0);
	bool is_full = vf && (((vf->signal_type >> 25) & 1u) != 0);
	const s32 *in_q10 = is_rgb ? (is_full ? rgb_full : rgb_lim)
				   : (is_full ? yuv_full_2020 : yuv_lim_2020);
	const s32 *pre_q10 = is_rgb ? (is_full ? pre_rgb_full : pre_rgb_lim)
				    : (is_full ? pre_yuv_full : pre_yuv_lim);

	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF00_01,
				    (((u32)in_q10[0] & 0x1fffu) << 16) |
				    ((u32)in_q10[1] & 0x1fffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF02_10,
				    (((u32)in_q10[2] & 0x1fffu) << 16) |
				    ((u32)in_q10[3] & 0x1fffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF11_12,
				    (((u32)in_q10[4] & 0x1fffu) << 16) |
				    ((u32)in_q10[5] & 0x1fffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF20_21,
				    (((u32)in_q10[6] & 0x1fffu) << 16) |
				    ((u32)in_q10[7] & 0x1fffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_COEF22,
				    (u32)in_q10[8] & 0x1fffu, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_OFFSET0_1, 0u, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_OFFSET2,   0u, vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_PRE_OFFSET0_1,
				    (((u32)pre_q10[0] & 0xfffu) << 16) |
				    ((u32)pre_q10[1] & 0xfffu), vpp_sel);
	VSYNC_WRITE_VPP_REG_VPP_SEL(VD1_HDR2_MATRIXI_PRE_OFFSET2,
				    (u32)pre_q10[2] & 0xfffu, vpp_sel);
}

static void nac_program_preblend_gamut(const s32 coef[9],
				       const s32 *direct_q8,
				       int gamut_mode,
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
	/* Keep 3x3 GMUT primaries uncompressed for BT.2020 / HDR10 Peak on YCbCr
	 * inputs, while selecting Rec.709 RGB->YCbCr whenever HDMI TX is
	 * outputting RGB so T7 hdmitx21's fixed Rec.709 VP_CMS_CSC0 cancels.
	 * When direct_q8 != NULL (TV-Led RPU), GMUT MUST run the merged
	 * (C_gamut * LMS->2020) Q8 matrix across ALL gamut_mode & HDR10 Peak!
	 */
	bool bt2020_gamut = (output_range == 1 || gamut_mode == 0);
	bool bt2020_ycc = !tx_rgb && bt2020_gamut;
	const s32 *m = bt2020_ycc ? ycbcr_2020 : ycbcr_709;
	int vpp_sel = vpp_index;
	s32 c[9];
	int i, r;

	if (direct_q8) {
		for (i = 0; i < 9; i++)
			c[i] = clamp_t(s32, direct_q8[i], -2048, 2047);
	} else if (bt2020_gamut) {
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

/* Compose fallback Q8 GMUT matrix = (C_gamut_q11 * ipt_gmut_q11) >> 14 with
 * D65 white-point row-sum=256 balance when user-space live blob is not yet aligned.
 */
static void nac_compose_tvled_gmut_q8(const s32 gmut_coef_q11[9],
				      const s32 ipt_gmut_q11[9],
				      bool bt2020_gamut,
				      s32 out_q8[9])
{
	int r, c, k;

	for (r = 0; r < 3; r++) {
		s32 sum = 0;

		for (c = 0; c < 3; c++) {
			s64 v;

			if (bt2020_gamut) {
				v = (s64)ipt_gmut_q11[r * 3 + c];
				/* Q11 -> Q8 (>> 3, rounded) */
				v = (v >= 0) ? ((v + 4) >> 3) : -(((-v) + 4) >> 3);
			} else {
				v = 0;
				for (k = 0; k < 3; k++)
					v += (s64)gmut_coef_q11[r * 3 + k] *
					     (s64)ipt_gmut_q11[k * 3 + c];
				/* Q11 * Q11 = Q22 -> Q8 (>> 14, rounded) */
				v = (v >= 0) ? ((v + (1LL << 13)) >> 14)
					     : -(((-v) + (1LL << 13)) >> 14);
			}
			out_q8[r * 3 + c] = clamp_t(s32, (s32)v, -2048, 2047);
			sum += out_q8[r * 3 + c];
		}
		if (256 - sum >= -4 && 256 - sum <= 4)
			out_q8[r * 3 + r] = clamp_t(s32, out_q8[r * 3 + r] + (256 - sum),
						    -2048, 2047);
	}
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
	static const s32 def_ipt_in_q10[9] = {
		1024, 100, 210,
		1024, -117, 136,
		1024, 33, -693
	};
	static const s32 def_ipt_pre_q10[3] = { 0, -512, -512 };
	static const s32 def_ipt_gmut_q11[9] = {
		6632, -4762, 178,
		-1473, 3846, -325,
		-6, -146, 2200
	};
	/* Frame-rate-normalized IIR alpha (Q8) at 60Hz reference:
	 * normal (~0.45s -> 9/256), calm (~1.2s -> 3/256), fast (~0.16s -> 24/256) */
	static const u32 base_alpha_60hz[3] = { 9, 3, 24 };
	/* Static BSS LUT work buffer keeps ARM64 VSYNC IRQ stack < 128 bytes. */
	static struct hdr_proc_lut_param_s lut_param;
	const struct nac_vpp_blob *b;
	int slot = READ_ONCE(nac_vpp_active_slot);
	bool is_tvled = vf && (vf->type_ext & 0x8000u) != 0;
	bool is_hlg = !is_tvled &&
		      ((source_format == HDRTYPE_HLG) ||
		       (source_format == HDRTYPE_CUVA_HLG));
	bool is_hdr10p = !is_tvled &&
			 ((source_format == HDRTYPE_HDR10PLUS) ||
			  (vf && ((vf->signal_type >> 8) & 0xff) == 0x30));
	bool is_hdr = is_tvled || is_hlg || is_hdr10p ||
		      (source_format == HDRTYPE_HDR10) ||
		      (source_format == HDRTYPE_CUVA_HDR);
	bool scene_cut = false;
	u32 raw_peak, raw_avg, peak_nits, avg_nits;
	u32 fps = 60, alpha_q8;
	int speed, out_range, gamut_mode, hdr10p_manual, i;

	(void)hdr_proc_mode;
	(void)hdr10p_proc_mode;

	if ((!is_tvled || !READ_ONCE(nac_cfg.enable) || slot < 0) &&
	    READ_ONCE(nac_rt.tvled_mtxi_dirty)) {
		nac_restore_vd1_std_bt2020_matrixi(vf, vpp_index);
		WRITE_ONCE(nac_rt.tvled_mtxi_dirty, 0);
		WRITE_ONCE(nac_cfg.policy_dirty, 1);
	}

	if (!READ_ONCE(nac_cfg.enable) || slot < 0 || !is_hdr) {
		WRITE_ONCE(nac_rt.active, 0);
		if (!is_hdr) {
			int sm = (source_format == HDRTYPE_SDR2020) ? 6
			       : (source_format == HDRTYPE_SDR)     ? 1 : 0;
			WRITE_ONCE(nac_rt.signal_mode, sm);
			nac_program_sdr_passthrough_lut3d_vsync(vf, source_format,
								vpp_index);
		} else {
			nac_program_post_lut3d_vsync(0, 0, false, false, vpp_index);
		}
		return;
	}

	b = &nac_vpp_blobs[slot & 1];
	if (b->magic != NAC_VPP_BLOB_MAGIC) {
		nac_program_post_lut3d_vsync(0, 0, false, false, vpp_index);
		return;
	}

	out_range = READ_ONCE(nac_cfg.output_range);
	gamut_mode = READ_ONCE(nac_cfg.gamut_mode);
	hdr10p_manual = READ_ONCE(nac_cfg.hdr10p_mode);

	if (is_tvled) {
		int rslot = READ_ONCE(nac_rpu_live_slot);
		const struct nac_vpp_rpu_live *rl = (rslot >= 0) ? &nac_rpu_live_slots[rslot & 1] : NULL;
		bool use_live = rl && rl->magic == NAC_VPP_RPU_LIVE_MAGIC && (rl->flags & 1u);
		s32 hw_in[9], hw_pre[3], hw_gmut_q11[9], gmut_q8[9];
		u64 hw_shot = 0;
		u16 hw_eff_max = 0, hw_eff_avg = 0;
		bool have_hw = false;
		unsigned long rflags;
		bool tx_rgb = nac_effective_tx_rgb();

		spin_lock_irqsave(&nac_hw_rpu_lock, rflags);
		if (nac_hw_rpu.have_valid) {
			memcpy(hw_in, nac_hw_rpu.ipt_in_q10, sizeof(hw_in));
			memcpy(hw_pre, nac_hw_rpu.ipt_pre_q10, sizeof(hw_pre));
			memcpy(hw_gmut_q11, nac_hw_rpu.ipt_gmut_q11, sizeof(hw_gmut_q11));
			hw_shot = nac_hw_rpu.meta.shot_hash;
			hw_eff_max = nac_hw_rpu.meta.eff_max;
			hw_eff_avg = nac_hw_rpu.meta.eff_avg;
			have_hw = true;
		}
		spin_unlock_irqrestore(&nac_hw_rpu_lock, rflags);

		memset(&lut_param, 0, sizeof(lut_param));
		lut_param.lut_on = 1;
		lut_param.cgain_en = 1;
		lut_param.bitdepth = 12;

		if (use_live) {
			bool live_matches_hw = !have_hw || (rl->shot_hash == hw_shot);

			nac_program_vd1_tvled_matrixi(live_matches_hw ? rl->ipt_in_q10 : hw_in,
						      live_matches_hw ? rl->ipt_pre_q10 : hw_pre,
						      vpp_index);
			for (i = 0; i < 9; i++)
				gmut_q8[i] = rl->tvled_gmut_q8[i];
			for (i = 0; i < NAC_VPP_OE_POINTS; i++) {
				lut_param.ogain_lut[i] = rl->ogain_lut[i];
				lut_param.oetf_lut[i]  = rl->oetf_lut[i];
			}
			for (i = 0; i < NAC_VPP_CGAIN_POINTS; i++)
				lut_param.cgain_lut[i] = rl->cgain_lut[i];
			peak_nits = clamp_t(u32, rl->l1_peak_nits, 100u, 10000u);
			avg_nits  = clamp_t(u32, rl->l1_avg_nits, 5u, 1000u);
			if (rl->shot_hash != nac_rt.last_rpu_shot_hash) {
				if (nac_rt.last_rpu_shot_hash != 0)
					nac_rt.cut_count++;
				nac_rt.last_rpu_shot_hash = rl->shot_hash;
			}
		} else {
			int p0, p1, a0, a1;
			u32 wp, wa;

			nac_program_vd1_tvled_matrixi(have_hw ? hw_in : def_ipt_in_q10,
						      have_hw ? hw_pre : def_ipt_pre_q10,
						      vpp_index);
			nac_compose_tvled_gmut_q8(b->gmut_coef,
						  have_hw ? hw_gmut_q11 : def_ipt_gmut_q11,
						  (out_range == 1 || gamut_mode == 0),
						  gmut_q8);
			peak_nits = (have_hw && hw_eff_max) ? clamp_t(u32, nac_pq12_to_nits_approx(hw_eff_max), 100u, 10000u) : 1000u;
			avg_nits  = (have_hw && hw_eff_avg) ? clamp_t(u32, nac_pq12_to_nits_approx(hw_eff_avg), 5u, 400u) : 80u;
			if (have_hw && hw_shot != nac_rt.last_rpu_shot_hash) {
				if (nac_rt.last_rpu_shot_hash != 0)
					nac_rt.cut_count++;
				nac_rt.last_rpu_shot_hash = hw_shot;
			}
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

				lut_param.ogain_lut[i] = ((256u - wp) * g0 + wp * g1) >> 8;
				lut_param.oetf_lut[i] = b->oetf_lut[i];
			}
			for (i = 0; i < NAC_VPP_CGAIN_POINTS; i++)
				lut_param.cgain_lut[i] = b->cgain_lut[i];
		}

		nac_rt.smooth_peak_q8 = peak_nits << 8;
		nac_rt.smooth_avg_q8  = avg_nits << 8;
		set_ootf_lut(VD1_HDR, &lut_param, vpp_index);
		set_oetf_lut(VD1_HDR, &lut_param, vpp_index);
		set_c_gain(VD1_HDR, &lut_param, vpp_index);
		nac_program_preblend_gamut(b->gmut_coef, gmut_q8, gamut_mode,
					   out_range, tx_rgb, vpp_index);
		nac_program_post_lut3d_vsync(gamut_mode, out_range,
					     tx_rgb, true, vpp_index);
		{
			int want_dither = READ_ONCE(nac_cfg.dither_8bit) ? 1 : 0;

			if (want_dither != nac_rt.applied_dither) {
				vpp_dither_bits_comp_mode(want_dither != 0);
				nac_rt.applied_dither = want_dither;
			}
		}
		WRITE_ONCE(nac_rt.hdr10p_active, 0);
		WRITE_ONCE(nac_rt.signal_mode, 7);
		if ((nac_rt.frames % 6ULL) == 0ULL ||
		    nac_rt.cut_count != nac_rt.last_hist_cut_count ||
		    nac_rt.last_hist_seq == 0ULL)
			nac_record_active_vpp_scope(hdr_hist[NUM_HDR_HIST - 1],
						    lut_param.ogain_lut,
						    use_live ? rl->oetf_lut : b->oetf_lut,
						    false, 7, out_range,
						    peak_nits, avg_nits,
						    nac_rt.cut_count);
		nac_rt.frames++;
		nac_rt.last_vsync_jiffies = jiffies;
		WRITE_ONCE(nac_rt.active, 1);
		return;
	}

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
	{
		bool tx_rgb = nac_effective_tx_rgb();

		nac_program_preblend_gamut(b->gmut_coef, NULL, gamut_mode,
					   out_range, tx_rgb, vpp_index);
		nac_program_post_lut3d_vsync(gamut_mode, out_range,
					     tx_rgb, true, vpp_index);
	}

	/* NOTE: Do NOT set OSD1_HDR2_CTRL (0x38a0) bit 13 to 1 under HDR10 Peak!
	 * In Amlogic T7 HDR2 hardware, bit 13 is reg_hdr2_top_en (1 = HDR core ON,
	 * 0 = HDR_BYPASS). amcsc_pip.c already configures OSD1_HDR in HDR_BYPASS
	 * (bit 13 = 0, MTX_ONLY = 1, MATRIXI = rgb2ycbcr_709, MATRIXO_EN = 0);
	 * forcing bit 13 = 1 enables the HDR core without MATRIXO +512 UV offset,
	 * zeroing Cb/Cr and turning the entire OSD menu bright green. */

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

	if ((nac_rt.frames % 6ULL) == 0ULL || scene_cut ||
	    nac_rt.last_hist_seq == 0ULL || nac_rt.last_hist_kind != 1) {
		const s32 *eff_ogain = (is_hdr10p && hdr10p_manual == 0 &&
					READ_ONCE(nac_rt.have_hdr10p_ogain))
				       ? nac_rt.hw_hdr10p_ogain
				       : lut_param.ogain_lut;

		nac_record_active_vpp_scope(hdr_hist[NUM_HDR_HIST - 1],
					    eff_ogain, b->oetf_lut,
					    is_hlg, READ_ONCE(nac_rt.signal_mode),
					    out_range, peak_nits, avg_nits,
					    nac_rt.cut_count);
	}

	nac_rt.frames++;
	nac_rt.last_vsync_jiffies = jiffies;
	WRITE_ONCE(nac_rt.active, 1);
}
EXPORT_SYMBOL(nac_vpp_on_vsync_frame);

void nac_vpp_sample_telemetry_vsync(int source_format, bool is_dv_tunnel,
				    const u16 *vdin_gamma64, u32 vdin_pixel_sum)
{
	unsigned long flags;
	int sm, i;

	if (READ_ONCE(nac_rt.active) &&
	    !time_after(jiffies, nac_rt.last_vsync_jiffies + HZ / 4))
		return;

	nac_rt.telemetry_ticks++;
	if ((nac_rt.telemetry_ticks % 6ULL) != 1ULL &&
	    READ_ONCE(nac_rt.last_hist_kind) == 2)
		return;

	if (is_dv_tunnel)
		sm = 7;
	else if (source_format == HDRTYPE_SDR2020)
		sm = 6;
	else if (source_format == HDRTYPE_SDR)
		sm = 1;
	else if (source_format == HDRTYPE_HDR10PLUS)
		sm = 3;
	else if (source_format == HDRTYPE_HLG || source_format == HDRTYPE_CUVA_HLG)
		sm = 4;
	else if (source_format == HDRTYPE_HDR10 || source_format == HDRTYPE_CUVA_HDR)
		sm = 2;
	else
		sm = 0;

	spin_lock_irqsave(&nac_hist_lock, flags);
	memset(nac_rt.last_hist, 0, sizeof(nac_rt.last_hist));
	if (vdin_gamma64 && vdin_pixel_sum > 0u) {
		for (i = 0; i < 64; i++)
			nac_rt.last_hist[i] = (u32)vdin_gamma64[i];
		nac_rt.last_hist_kind = 2;
	} else {
		nac_rt.last_hist_kind = 0;
	}
	for (i = 0; i < 65; i++)
		nac_rt.last_curve_65[i] = (u16)((i * 4095 + 32) / 64);
	nac_rt.last_hist_sm = sm;
	nac_rt.last_hist_out_range = (sm == 1 || sm == 6) ? 0 : 1;
	nac_rt.last_hist_peak_nits = (sm == 1 || sm == 6) ? 100u : (sm == 4 ? 1000u : 10000u);
	nac_rt.last_hist_avg_nits = 0u;
	nac_rt.last_hist_jiffies = jiffies;
	nac_rt.last_hist_seq++;
	spin_unlock_irqrestore(&nac_hist_lock, flags);
}
EXPORT_SYMBOL(nac_vpp_sample_telemetry_vsync);

static void nac_load_lut3d_slot_to_sram_locked(int slot)
{
	const struct nac_vpp_lut3d_blob *lb;
	u32 ctltemp;
	int i;

	if (slot < 0 || slot >= (int)NAC_VPP_LUT3D_NUM_SLOTS ||
	    !READ_ONCE(nac_lut3d_slot_valid[slot]))
		return;

	lb = &nac_lut3d_slots[slot];
	if (READ_ONCE(nac_rt.lut3d_loaded) &&
	    READ_ONCE(nac_rt.lut3d_sram_slot) == slot &&
	    READ_ONCE(nac_rt.lut3d_hash) == lb->lut_hash)
		return;

	/* Prevent VSYNC IRQ from re-enabling VPP_LUT3D_CTRL during the 16 ms
	 * drain sleep and 9,826 CBUS SRAM writes.
	 */
	WRITE_ONCE(nac_rt.lut3d_loaded, 0);
	smp_wmb();

	nac_vpp_force_bypass_post_lut3d();
	ctltemp = READ_VPP_REG(VPP_LUT3D_CTRL) & ~1u;
	WRITE_VPP_REG(VPP_LUT3D_CTRL, ctltemp);
	usleep_range(16000, 16001);

	WRITE_VPP_REG(VPP_LUT3D_CBUS2RAM_CTRL, 1);
	WRITE_VPP_REG(VPP_LUT3D_RAM_ADDR, 0);
	for (i = 0; i < NAC_VPP_LUT3D_NODES; i++) {
		u32 r = lb->rgb12[i][0] & 0xfffu;
		u32 g = lb->rgb12[i][1] & 0xfffu;
		u32 b = lb->rgb12[i][2] & 0xfffu;

		WRITE_VPP_REG(VPP_LUT3D_RAM_DATA, (g << 16) | b);
		WRITE_VPP_REG(VPP_LUT3D_RAM_DATA, r);
	}
	WRITE_VPP_REG(VPP_LUT3D_CBUS2RAM_CTRL, 0);

	WRITE_ONCE(nac_rt.lut3d_sram_slot, slot);
	WRITE_ONCE(nac_rt.lut3d_hash, lb->lut_hash);
	smp_wmb();
	WRITE_ONCE(nac_rt.lut3d_loaded, 1);
	if ((READ_ONCE(nac_cfg.enable) || READ_ONCE(nac_cfg.sdr_lut3d_en)) &&
	    !READ_ONCE(nac_cfg.ll422_carrier))
		WRITE_ONCE(nac_cfg.policy_dirty, 1);
}

static int nac_preferred_sram_slot(void)
{
	if (READ_ONCE(nac_cfg.ll422_carrier))
		return -1;
	if (READ_ONCE(nac_cfg.enable)) {
		if (READ_ONCE(nac_cfg.lut3d_en) &&
		    READ_ONCE(nac_cfg.output_range) == 0 &&
		    READ_ONCE(nac_lut3d_slot_valid[NAC_VPP_LUT3D_SLOT_DTM_RESIDUAL]))
			return (int)NAC_VPP_LUT3D_SLOT_DTM_RESIDUAL;
		return -1;
	}
	if (READ_ONCE(nac_cfg.sdr_lut3d_en)) {
		int sm = READ_ONCE(nac_rt.signal_mode);

		if (sm == 6 && READ_ONCE(nac_lut3d_slot_valid[NAC_VPP_LUT3D_SLOT_SDR_BT2020]))
			return (int)NAC_VPP_LUT3D_SLOT_SDR_BT2020;
		if (READ_ONCE(nac_lut3d_slot_valid[NAC_VPP_LUT3D_SLOT_SDR_BT709]))
			return (int)NAC_VPP_LUT3D_SLOT_SDR_BT709;
		if (READ_ONCE(nac_lut3d_slot_valid[NAC_VPP_LUT3D_SLOT_SDR_BT2020]))
			return (int)NAC_VPP_LUT3D_SLOT_SDR_BT2020;
	}
	return -1;
}

static void nac_lut3d_sram_work_fn(struct work_struct *work)
{
	int target;

	(void)work;
	mutex_lock(&nac_lut3d_hw_mtx);
	target = READ_ONCE(nac_rt.lut3d_desired_slot);
	if (target < 0 || target >= (int)NAC_VPP_LUT3D_NUM_SLOTS ||
	    !READ_ONCE(nac_lut3d_slot_valid[target]))
		target = nac_preferred_sram_slot();
	if (target >= 0)
		nac_load_lut3d_slot_to_sram_locked(target);
	mutex_unlock(&nac_lut3d_hw_mtx);
}

static void nac_parse_kv_config(const char *buf, size_t count)
{
	int was_en = READ_ONCE(nac_cfg.enable);
	int was_tvled = READ_ONCE(nac_cfg.tvled_dtm);
	int was_sdr_lut = READ_ONCE(nac_cfg.sdr_lut3d_en);
	bool policy_changed = false;
	char *kbuf, *cur, *line;
	int pref_slot;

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
				WRITE_ONCE(nac_rpu_live_slot, -1);
				nac_rt.last_rpu_shot_hash = 0;
				nac_vpp_on_vdin0_vsync();
			}
		} else if (!strcmp(line, "lldv_dtm")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.lldv_dtm))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.lldv_dtm, nv);
		} else if (!strcmp(line, "tvled_dtm")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.tvled_dtm))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.tvled_dtm, nv);
			if (!nv) {
				WRITE_ONCE(nac_rpu_live_slot, -1);
				nac_rt.last_rpu_shot_hash = 0;
			}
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
		} else if (!strcmp(line, "lut3d_en")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.lut3d_en))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.lut3d_en, nv);
		} else if (!strcmp(line, "sdr_lut3d_en")) {
			nv = val ? 1 : 0;
			if (nv != READ_ONCE(nac_cfg.sdr_lut3d_en))
				policy_changed = true;
			WRITE_ONCE(nac_cfg.sdr_lut3d_en, nv);
		} else if (!strcmp(line, "lut3d_clear")) {
			if (val) {
				int s;

				mutex_lock(&nac_lut3d_hw_mtx);
				for (s = 0; s < (int)NAC_VPP_LUT3D_NUM_SLOTS; s++) {
					WRITE_ONCE(nac_lut3d_slot_valid[s], 0);
					WRITE_ONCE(nac_lut3d_slot_hash[s], 0);
				}
				WRITE_ONCE(nac_rt.lut3d_loaded, 0);
				WRITE_ONCE(nac_rt.lut3d_sram_slot, -1);
				WRITE_ONCE(nac_rt.lut3d_desired_slot, -1);
				WRITE_ONCE(nac_rt.lut3d_hash, 0);
				mutex_unlock(&nac_lut3d_hw_mtx);
				policy_changed = true;
			}
		} else if (!strcmp(line, "lut3d_clear_slot")) {
			if (val >= 0 && val < (int)NAC_VPP_LUT3D_NUM_SLOTS) {
				mutex_lock(&nac_lut3d_hw_mtx);
				WRITE_ONCE(nac_lut3d_slot_valid[val], 0);
				WRITE_ONCE(nac_lut3d_slot_hash[val], 0);
				if (READ_ONCE(nac_rt.lut3d_sram_slot) == val) {
					WRITE_ONCE(nac_rt.lut3d_loaded, 0);
					WRITE_ONCE(nac_rt.lut3d_sram_slot, -1);
					WRITE_ONCE(nac_rt.lut3d_hash, 0);
				}
				mutex_unlock(&nac_lut3d_hw_mtx);
				policy_changed = true;
			}
		} else if (!strcmp(line, "rpu_reset")) {
			if (val)
				nac_vpp_reset_hw_rpu();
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

	pref_slot = nac_preferred_sram_slot();
	if (pref_slot < 0) {
		nac_vpp_force_bypass_post_lut3d();
	} else {
		mutex_lock(&nac_lut3d_hw_mtx);
		nac_load_lut3d_slot_to_sram_locked(pref_slot);
		mutex_unlock(&nac_lut3d_hw_mtx);
	}

	/* Never fire SIG_FORCE_CHG during an active GPU 81³/97³ 12-bit YUV422
	 * byte-carrier session, or OSD1_HDR2_MATRIXI_EN_CTRL (0x38db) will clobber
	 * the byte carrier. Only mark policy_dirty when VPP DTM or VPP SDR LUT3D
	 * was or is active outside ll422_carrier.
	 */
	if (policy_changed && !READ_ONCE(nac_cfg.ll422_carrier) &&
	    (was_en || was_tvled || was_sdr_lut ||
	     READ_ONCE(nac_cfg.enable) || READ_ONCE(nac_cfg.tvled_dtm) ||
	     READ_ONCE(nac_cfg.sdr_lut3d_en)))
		WRITE_ONCE(nac_cfg.policy_dirty, 1);
	kfree(kbuf);
}

static bool nac_try_commit_rpu_live(const void *buf, size_t len)
{
	const struct nac_vpp_rpu_live *rl = buf;
	unsigned long flags;
	int next_slot;

	if (len != sizeof(*rl) || rl->magic != NAC_VPP_RPU_LIVE_MAGIC ||
	    rl->version != NAC_VPP_RPU_LIVE_VERSION)
		return false;

	spin_lock_irqsave(&nac_vpp_cfg_lock, flags);
	if (!(rl->flags & 1u)) {
		WRITE_ONCE(nac_rpu_live_slot, -1);
	} else {
		next_slot = (nac_rpu_live_slot < 0) ? 0 : ((nac_rpu_live_slot + 1) & 1);
		memcpy(&nac_rpu_live_slots[next_slot], rl, sizeof(*rl));
		smp_wmb();
		WRITE_ONCE(nac_rpu_live_slot, next_slot);
	}
	spin_unlock_irqrestore(&nac_vpp_cfg_lock, flags);
	return true;
}

static bool nac_try_commit_lut3d_blob(const void *buf, size_t len)
{
	const struct nac_vpp_lut3d_blob *lb = buf;
	int slot, pref_slot;

	if (len != sizeof(*lb) || lb->magic != NAC_VPP_LUT3D_MAGIC ||
	    lb->version != NAC_VPP_LUT3D_VERSION || !(lb->flags & 1u))
		return false;

	slot = (int)((lb->flags >> NAC_VPP_LUT3D_SLOT_SHIFT) & NAC_VPP_LUT3D_SLOT_MASK);
	if (slot < 0 || slot >= (int)NAC_VPP_LUT3D_NUM_SLOTS)
		return false;

	mutex_lock(&nac_lut3d_hw_mtx);
	if (!READ_ONCE(nac_lut3d_slot_valid[slot]) ||
	    READ_ONCE(nac_lut3d_slot_hash[slot]) != lb->lut_hash) {
		memcpy(&nac_lut3d_slots[slot], lb, sizeof(*lb));
		WRITE_ONCE(nac_lut3d_slot_hash[slot], lb->lut_hash);
		smp_wmb();
		WRITE_ONCE(nac_lut3d_slot_valid[slot], 1);
	}

	pref_slot = nac_preferred_sram_slot();
	if (pref_slot == slot ||
	    (pref_slot < 0 && !READ_ONCE(nac_cfg.ll422_carrier) &&
	     (!READ_ONCE(nac_rt.lut3d_loaded) ||
	      READ_ONCE(nac_rt.lut3d_sram_slot) == slot)))
		nac_load_lut3d_slot_to_sram_locked(slot);
	mutex_unlock(&nac_lut3d_hw_mtx);
	return true;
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
		"enable=%d\nlldv_dtm=%d\ntvled_dtm=%d\nhdr10p_mode=%d\noutput_range=%d\n"
		"adapt_speed=%d\ngenlock=%d\ndither_8bit=%d\ngamut_mode=%d\n"
		"lut3d_en=%d\nsdr_lut3d_en=%d\nlut3d_loaded=%d\nlut3d_sram_slot=%d\n"
		"lut3d_slots=%d,%d,%d\nlut3d_active=%d\nlut3d_active_slot=%d\n"
		"ll422_carrier=%d\ntx_rgb=%d\n"
		"peak_nits=%u\nblob_ready=%d\nblob_size=%zu\nrpu_live_size=%zu\n",
		READ_ONCE(nac_cfg.enable),
		READ_ONCE(nac_cfg.lldv_dtm),
		READ_ONCE(nac_cfg.tvled_dtm),
		READ_ONCE(nac_cfg.hdr10p_mode),
		READ_ONCE(nac_cfg.output_range),
		READ_ONCE(nac_cfg.adapt_speed),
		READ_ONCE(nac_cfg.genlock_en),
		READ_ONCE(nac_cfg.dither_8bit),
		READ_ONCE(nac_cfg.gamut_mode),
		READ_ONCE(nac_cfg.lut3d_en),
		READ_ONCE(nac_cfg.sdr_lut3d_en),
		READ_ONCE(nac_rt.lut3d_loaded),
		READ_ONCE(nac_rt.lut3d_sram_slot),
		READ_ONCE(nac_lut3d_slot_valid[0]),
		READ_ONCE(nac_lut3d_slot_valid[1]),
		READ_ONCE(nac_lut3d_slot_valid[2]),
		READ_ONCE(nac_rt.lut3d_hw_active),
		READ_ONCE(nac_rt.lut3d_active_slot),
		READ_ONCE(nac_cfg.ll422_carrier),
		READ_ONCE(nac_cfg.tx_rgb),
		READ_ONCE(nac_cfg.peak_nits),
		READ_ONCE(nac_vpp_active_slot) >= 0 ? 1 : 0,
		sizeof(struct nac_vpp_blob),
		sizeof(struct nac_vpp_rpu_live));
}

ssize_t nac_vpp_cfg_store(struct class *cla, struct class_attribute *attr,
			  const char *buf, size_t count)
{
	size_t max_blob = sizeof(struct nac_vpp_blob) > sizeof(struct nac_vpp_lut3d_blob)
			  ? sizeof(struct nac_vpp_blob)
			  : sizeof(struct nac_vpp_lut3d_blob);

	(void)cla;
	(void)attr;
	if (!count)
		return 0;

	/* Direct full-blob write or chunked sysfs (PAGE_SIZE=4096) binary upload */
	if (nac_try_commit_rpu_live(buf, count) ||
	    nac_try_commit_blob(buf, count) ||
	    nac_try_commit_lut3d_blob(buf, count)) {
		mutex_lock(&nac_staging_mtx);
		nac_staging_len = 0;
		nac_staging_expected = 0;
		mutex_unlock(&nac_staging_mtx);
		return count;
	}

	mutex_lock(&nac_staging_mtx);
	if (nac_staging_len == 0 && count >= 4) {
		u32 magic = 0;

		memcpy(&magic, buf, sizeof(magic));
		if (magic == NAC_VPP_BLOB_MAGIC)
			nac_staging_expected = sizeof(struct nac_vpp_blob);
		else if (magic == NAC_VPP_LUT3D_MAGIC)
			nac_staging_expected = sizeof(struct nac_vpp_lut3d_blob);
		else if (magic == NAC_VPP_RPU_LIVE_MAGIC)
			nac_staging_expected = sizeof(struct nac_vpp_rpu_live);
		else
			nac_staging_expected = 0;
	}
	if (nac_staging_expected > 0 &&
	    nac_staging_len + count <= nac_staging_expected) {
		if (!nac_staging_buf)
			nac_staging_buf = kmalloc(max_blob, GFP_KERNEL);
		if (nac_staging_buf) {
			memcpy(nac_staging_buf + nac_staging_len, buf, count);
			nac_staging_len += count;
			if (nac_staging_len == nac_staging_expected) {
				if (nac_staging_expected == sizeof(struct nac_vpp_blob))
					nac_try_commit_blob(nac_staging_buf, nac_staging_len);
				else if (nac_staging_expected == sizeof(struct nac_vpp_lut3d_blob))
					nac_try_commit_lut3d_blob(nac_staging_buf, nac_staging_len);
				else
					nac_try_commit_rpu_live(nac_staging_buf, nac_staging_len);
				nac_staging_len = 0;
				nac_staging_expected = 0;
			}
			mutex_unlock(&nac_staging_mtx);
			return count;
		}
	}
	nac_staging_len = 0;
	nac_staging_expected = 0;
	mutex_unlock(&nac_staging_mtx);

	nac_parse_kv_config(buf, count);
	return count;
}

ssize_t nac_vpp_status_show(struct class *cla, struct class_attribute *attr, char *buf)
{
	static const char * const sig_names[] = {
		"none", "sdr", "hdr10", "hdr10plus", "hlg", "lldv", "sdr2020", "tvled_dv"
	};
	static const char * const gamut_names[] = {
		"bt2020", "bt709", "p3_d65"
	};
	int active = READ_ONCE(nac_rt.active);
	int lut_hw = READ_ONCE(nac_rt.lut3d_hw_active);
	int sm = clamp_t(int, READ_ONCE(nac_rt.signal_mode), 0, 7);
	int gm = clamp_t(int, READ_ONCE(nac_cfg.gamut_mode), 0, 2);
	int out_r = READ_ONCE(nac_cfg.output_range);

	(void)cla;
	(void)attr;
	if (active && time_after(jiffies, nac_rt.last_vsync_jiffies + HZ / 2))
		active = 0;
	if (lut_hw && time_after(jiffies, READ_ONCE(nac_rt.last_lut3d_jiffies) + HZ / 2))
		lut_hw = 0;
	if (out_r == 1)
		gm = 0;

	return scnprintf(buf, PAGE_SIZE,
		"active=%d\n"
		"lldv_dtm=%d\n"
		"tvled_dtm=%d\n"
		"signal_mode=%s\n"
		"hdr10p_active=%d\n"
		"output_range=%s\n"
		"gamut_mode=%s\n"
		"lut3d_en=%d\n"
		"sdr_lut3d_en=%d\n"
		"lut3d_loaded=%d\n"
		"lut3d_active=%d\n"
		"lut3d_active_slot=%d\n"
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
		READ_ONCE(nac_cfg.tvled_dtm),
		sig_names[sm],
		READ_ONCE(nac_rt.hdr10p_active),
		out_r ? "hdr10_peak" : "sdr",
		gamut_names[gm],
		READ_ONCE(nac_cfg.lut3d_en),
		READ_ONCE(nac_cfg.sdr_lut3d_en),
		READ_ONCE(nac_rt.lut3d_loaded),
		lut_hw,
		lut_hw ? READ_ONCE(nac_rt.lut3d_active_slot) : -1,
		nac_rt.smooth_peak_q8 >> 8,
		nac_rt.smooth_avg_q8 >> 8,
		nac_rt.cut_count,
		READ_ONCE(nac_cfg.genlock_en),
		READ_ONCE(nac_gl.lock_state),
		READ_ONCE(nac_gl.err_lines),
		get_tvin_delay(),
		nac_rt.frames);
}

ssize_t nac_rpu_status_show(struct class *cla, struct class_attribute *attr, char *buf)
{
	struct nac_dvm_meta m;
	unsigned long flags;
	u64 ok_cnt, bad_cnt, live_hash = 0;
	u32 streak, seq, rsize, w, h;
	int have_valid, rslot, live_active = 0;

	(void)cla;
	(void)attr;
	spin_lock_irqsave(&nac_hw_rpu_lock, flags);
	ok_cnt = nac_hw_rpu.crc_ok_cnt;
	bad_cnt = nac_hw_rpu.crc_bad_cnt;
	streak = nac_hw_rpu.crc_bad_streak;
	seq = nac_hw_rpu.seq;
	rsize = nac_hw_rpu.raw_size;
	w = nac_hw_rpu.width;
	h = nac_hw_rpu.height;
	have_valid = nac_hw_rpu.have_valid;
	m = nac_hw_rpu.meta;
	spin_unlock_irqrestore(&nac_hw_rpu_lock, flags);

	rslot = READ_ONCE(nac_rpu_live_slot);
	if (rslot >= 0 && (nac_rpu_live_slots[rslot & 1].flags & 1u)) {
		live_active = 1;
		live_hash = nac_rpu_live_slots[rslot & 1].shot_hash;
	}

	return scnprintf(buf, PAGE_SIZE,
		"have_valid=%d\n"
		"crc_ok=%llu\n"
		"crc_bad=%llu\n"
		"crc_bad_streak=%u\n"
		"seq=%u\n"
		"size=%u\n"
		"width=%u\n"
		"height=%u\n"
		"cm_version=%u\n"
		"signal_cs=%u\n"
		"src_min_pq=%u\n"
		"src_max_pq=%u\n"
		"l1_min=%u\n"
		"l1_max=%u\n"
		"l1_avg=%u\n"
		"trims=%u\n"
		"l8_trims=%u\n"
		"has_l5=%u\n"
		"l5_bars=%u,%u,%u,%u\n"
		"shot_hash=0x%016llx\n"
		"live_active=%d\n"
		"live_shot_hash=0x%016llx\n",
		have_valid,
		ok_cnt,
		bad_cnt,
		streak,
		seq,
		rsize,
		w,
		h,
		have_valid ? m.cm_version : 0u,
		have_valid ? m.signal_color_space : 0u,
		have_valid ? m.source_min_pq : 0u,
		have_valid ? m.source_max_pq : 0u,
		have_valid ? m.eff_min : 0u,
		have_valid ? m.eff_max : 0u,
		have_valid ? m.eff_avg : 0u,
		have_valid ? m.num_l2 : 0u,
		have_valid ? m.num_l8 : 0u,
		have_valid ? m.has_l5 : 0u,
		have_valid ? m.l5_left : 0u,
		have_valid ? m.l5_right : 0u,
		have_valid ? m.l5_top : 0u,
		have_valid ? m.l5_bottom : 0u,
		have_valid ? m.shot_hash : 0ULL,
		live_active,
		live_hash);
}

ssize_t nac_rpu_raw_show(struct class *cla, struct class_attribute *attr, char *buf)
{
	unsigned long flags;
	u32 n = 0;

	(void)cla;
	(void)attr;
	spin_lock_irqsave(&nac_hw_rpu_lock, flags);
	if (nac_hw_rpu.have_valid && nac_hw_rpu.raw_size <= NAC_RPU_MAX_BYTES) {
		n = nac_hw_rpu.raw_size;
		memcpy(buf, nac_hw_rpu.raw, n);
	}
	spin_unlock_irqrestore(&nac_hw_rpu_lock, flags);
	return (ssize_t)n;
}

ssize_t nac_vpp_hist_show(struct class *cla, struct class_attribute *attr, char *buf)
{
	static const char * const sig_names[] = {
		"none", "sdr", "hdr10", "hdr10plus", "hlg", "lldv", "sdr2020", "tvled_dv"
	};
	u32 hist_snap[128];
	u16 curve_snap[65];
	u64 seq_snap, age_ms = 999999ULL;
	unsigned long flags, j_snap;
	int kind, sm, out_r, active, nbins, len, i;
	u32 pk, av, cuts;

	(void)cla;
	(void)attr;
	spin_lock_irqsave(&nac_hist_lock, flags);
	seq_snap = nac_rt.last_hist_seq;
	j_snap = nac_rt.last_hist_jiffies;
	kind = nac_rt.last_hist_kind;
	sm = clamp_t(int, nac_rt.last_hist_sm, 0, 7);
	out_r = nac_rt.last_hist_out_range;
	pk = nac_rt.last_hist_peak_nits;
	av = nac_rt.last_hist_avg_nits;
	cuts = nac_rt.last_hist_cut_count;
	memcpy(hist_snap, nac_rt.last_hist, sizeof(hist_snap));
	memcpy(curve_snap, nac_rt.last_curve_65, sizeof(curve_snap));
	spin_unlock_irqrestore(&nac_hist_lock, flags);

	if (seq_snap > 0ULL && !time_after(j_snap, jiffies))
		age_ms = div64_u64((u64)(jiffies - j_snap) * 1000ULL, (u64)HZ);

	active = READ_ONCE(nac_rt.active);
	if (active && time_after(jiffies, nac_rt.last_vsync_jiffies + HZ / 2))
		active = 0;

	len = scnprintf(buf, PAGE_SIZE,
		"seq=%llu\n"
		"age_ms=%llu\n"
		"active=%d\n"
		"hist_kind=%d\n"
		"signal_mode=%s\n"
		"out_range=%s\n"
		"peak_nits=%u\n"
		"avg_nits=%u\n"
		"cut_count=%u\n"
		"genlock_en=%d\n"
		"genlock_state=%d\n"
		"genlock_err_lines=%d\n"
		"walk_delay_ms=%u\n"
		"bins=",
		seq_snap,
		age_ms,
		active,
		kind,
		sig_names[sm],
		out_r ? "hdr10_peak" : "sdr",
		pk,
		av,
		cuts,
		READ_ONCE(nac_cfg.genlock_en),
		READ_ONCE(nac_gl.lock_state),
		READ_ONCE(nac_gl.err_lines),
		get_tvin_delay());

	nbins = (kind == 1) ? 128 : ((kind == 2) ? 64 : 0);
	for (i = 0; i < nbins && len < (int)PAGE_SIZE - 16; i++)
		len += scnprintf(buf + len, PAGE_SIZE - (size_t)len,
				 i ? ",%u" : "%u", hist_snap[i]);
	len += scnprintf(buf + len, PAGE_SIZE - (size_t)len, "\nhw_curve=");
	for (i = 0; i < 65 && len < (int)PAGE_SIZE - 16; i++)
		len += scnprintf(buf + len, PAGE_SIZE - (size_t)len,
				 i ? ",%u" : "%u", curve_snap[i]);
	len += scnprintf(buf + len, PAGE_SIZE - (size_t)len, "\n");
	return len;
}
