/* SPDX-License-Identifier: GPL-2.0 */
/*
 * NIGHT ARC (NAC) Dual Kernel / User-Space Standard ("TV-Led") Dolby Vision
 * HDMI Display Management Metadata Extractor & TLV Parser.
 *
 * Pure integer arithmetic (zero floating-point, zero dynamic allocation) so
 * it compiles cleanly inside Linux kernel ARM64 VSYNC / VDIN contexts AND in
 * user-space C shared libraries / diagnostic tools.
 */
#ifndef NAC_DVMETA_H
#define NAC_DVMETA_H

#ifdef __KERNEL__
#include <linux/types.h>
#include <linux/string.h>
#else
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>
typedef uint8_t  u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int16_t  s16;
typedef int32_t  s32;
typedef int64_t  s64;
#endif

#define NAC_DVM_PKT           128U
#define NAC_DVM_PKT_BITS      (NAC_DVM_PKT * 8U)
#define NAC_DVM_MAX_PKTS      15U
#define NAC_DVM_MAX_PAYLOAD   512U
#define NAC_DVM_FIRST_DATA    119U
#define NAC_DVM_NEXT_DATA     121U

/* Bit extraction modes from vdin's 8-byte reverse-word 24-bit tunnel */
#define NAC_DVM_M_YCC         1U
#define NAC_DVM_M_RGB         2U
#define NAC_DVM_M_PLAIN       4U
#define NAC_DVM_M_PARITY      8U

#define NAC_DVM_TYPE(b)       ((u32)(b) & 0xc0U)
#define NAC_DVM_SINGLE        0x00U
#define NAC_DVM_START         0x40U
#define NAC_DVM_MID           0x80U
#define NAC_DVM_TAIL          0xc0U

#define NAC_DVM_E_NOCRC       (-1)
#define NAC_DVM_E_TYPE        (-2)
#define NAC_DVM_E_SIZE        (-3)
#define NAC_DVM_E_SHORT       (-4)
#define NAC_DVM_E_MALFORMED   (-5)

#define NAC_DVM_MAX_TRIMS     8U
#define NAC_DVM_MAX_L8        8U

struct nac_dvm_meta {
	u32 raw_size;
	u8  signal_bit_depth;
	u8  signal_color_space;   /* 0 = YCbCr, 1 = RGB, 2 = IPT */
	u8  signal_chroma_format;
	u8  signal_full_range;
	u8  cm_version;           /* 29 = CMv2.9, 40 = CMv4.0 */
	u8  has_l1;
	u8  has_l3;
	u8  has_l5;
	u8  has_l6;
	u8  num_l2;
	u8  num_l8;
	u8  pad0;

	/* Header matrices & pre-offsets */
	s16 ycc_to_rgb_q13[9];    /* bytes  2..19: int16_be,  8192 = 1.0 */
	u32 ycc_to_rgb_off_q28[3];/* bytes 20..31: uint32_be, 2^28 = 1.0 */
	s16 rgb_to_lms_q14[9];    /* bytes 32..49: int16_be, 16384 = 1.0 */

	u16 source_min_pq;        /* bytes 64..65: 12-bit PQ */
	u16 source_max_pq;        /* bytes 66..67: 12-bit PQ */
	u16 source_diagonal;      /* bytes 68..69 */

	/* Level 1 & Level 3 (12-bit PQ codes 0..4095) */
	u16 l1_min, l1_max, l1_avg;
	u16 l3_min, l3_max, l3_avg;
	u16 eff_min, eff_max, eff_avg;

	/* Level 2 trims (CMv2.9): [target_pq, slope, offset, power, cw, sat] */
	u16 l2[NAC_DVM_MAX_TRIMS][6];

	/* Level 8 trims (CMv4.0): [target_idx, slope, offset, power, cw, sat, mid, clip] */
	u16 l8[NAC_DVM_MAX_L8][8];

	/* Level 5 active area offsets: left, right, top, bottom (pixels) */
	u16 l5_left, l5_right, l5_top, l5_bottom;

	/* Level 6 static fallback */
	u16 l6_max_lum, l6_min_lum, l6_max_cll, l6_max_fall;

	/* 64-bit FNV-1a content/shot fingerprint */
	u64 shot_hash;
};

/* Byte offset inside vdin's 64-bit word-reversed linear 24-bit tunnel row. */
static inline u32 nac_dvm_tun_at(u32 byte_pos)
{
	return (byte_pos & ~7U) | (7U - (byte_pos & 7U));
}

/* Number of top scanlines carrying up to `pkts` 1024-bit packets at `width`
 * (e.g. 15 packets -> 4 rows @ 3840, 6 rows @ 2560, 8 rows @ 1920).
 */
static inline u32 nac_dvm_lines(u32 width, u32 pkts)
{
	return width ? (pkts * NAC_DVM_PKT_BITS + width - 1U) / width : 0U;
}

static inline u32 nac_dvm_meta_rows(u32 width)
{
	return nac_dvm_lines(width, NAC_DVM_MAX_PKTS);
}

/* MPEG-2 CRC-32 (poly 0x04c11db7, init 0xffffffff, unreflected, xorout 0). */
static inline u32 nac_dvm_crc32(const u8 *p, u32 n)
{
	u32 c = 0xffffffffU;
	u32 i, k;

	for (i = 0; i < n; i++) {
		c ^= (u32)p[i] << 24;
		for (k = 0; k < 8U; k++)
			c = (c & 0x80000000U) ? ((c << 1) ^ 0x04c11db7U) : (c << 1);
	}
	return c;
}

static inline bool nac_dvm_crc_ok(const u8 *pkt)
{
	u32 want = ((u32)pkt[124] << 24) | ((u32)pkt[125] << 16) |
		   ((u32)pkt[126] << 8)  | (u32)pkt[127];

	return nac_dvm_crc32(pkt, NAC_DVM_PKT - 4U) == want;
}

/* Extract up to `max_pkts` 128-byte packets from top `lines` of a vdin tunnel frame. */
static inline u32 nac_dvm_extract(const u8 *base, u32 stride, u32 width,
				  u32 lines, u32 mpos, u8 *out_pkts, u32 max_pkts)
{
	u32 pkts, k, j;

	if (!base || !out_pkts || !width || stride < width * 3U || (stride & 7U) ||
	    (mpos != NAC_DVM_M_PARITY && ((mpos & 3U) > 2U || mpos > 7U)))
		return 0U;

	pkts = (u32)(((u64)width * (u64)lines) / NAC_DVM_PKT_BITS);
	if (pkts > max_pkts)
		pkts = max_pkts;

	for (k = 0; k < pkts; k++) {
		u8 *o = out_pkts + (size_t)k * NAC_DVM_PKT;

		for (j = 0; j < NAC_DVM_PKT_BITS; j++) {
			u32 n = k * NAC_DVM_PKT_BITS + j;
			const u8 *row = base + (size_t)(n / width) * stride;
			u32 at = (n % width) * 3U;
			bool one;

			if (!(j & 7U))
				o[j >> 3] = 0;

			if (mpos == NAC_DVM_M_PARITY) {
				u8 x = row[nac_dvm_tun_at(at)] ^
				       row[nac_dvm_tun_at(at + 1U)] ^
				       row[nac_dvm_tun_at(at + 2U)];

				x ^= (u8)(x >> 4);
				x ^= (u8)(x >> 2);
				x ^= (u8)(x >> 1);
				one = (x & 1U) != 0;
			} else {
				u8 m = row[nac_dvm_tun_at(at + (mpos & 3U))];

				one = (!(m & 0x10U)) != (!!(mpos & NAC_DVM_M_PLAIN));
			}
			if (one)
				o[j >> 3] |= (u8)(0x80U >> (j & 7U));
		}
	}
	return pkts;
}

/* Assemble multi-packet repeated Dolby Vision HDMI DM payload. */
static inline int nac_dvm_assemble(const u8 *pk, u32 n, u8 *payload, u32 cap)
{
	u32 rep, g, i, size = 0, got = 0;
	const u8 *p = NULL;

	if (!pk || !payload || !n)
		return NAC_DVM_E_NOCRC;

	for (rep = 1U;
	     rep < n &&
	     NAC_DVM_TYPE(pk[rep * NAC_DVM_PKT]) == NAC_DVM_TYPE(pk[0]) &&
	     NAC_DVM_TYPE(pk[0]) != NAC_DVM_MID;
	     rep++)
		;
	if (NAC_DVM_TYPE(pk[0]) == NAC_DVM_SINGLE)
		rep = n;

	for (g = 0; g * rep < n; g++) {
		p = NULL;
		for (i = 0; i < rep && g * rep + i < n; i++) {
			const u8 *cand = pk + (size_t)(g * rep + i) * NAC_DVM_PKT;

			if (nac_dvm_crc_ok(cand)) {
				p = cand;
				break;
			}
		}
		if (!p)
			return g ? NAC_DVM_E_SHORT : NAC_DVM_E_NOCRC;

		if (g == 0U) {
			u32 take;

			if (NAC_DVM_TYPE(p[0]) != NAC_DVM_SINGLE &&
			    NAC_DVM_TYPE(p[0]) != NAC_DVM_START)
				return NAC_DVM_E_TYPE;
			size = ((u32)p[3] << 8) | (u32)p[4];
			if (!size || size > NAC_DVM_MAX_PAYLOAD || size > cap ||
			    (NAC_DVM_TYPE(p[0]) == NAC_DVM_SINGLE && size > NAC_DVM_FIRST_DATA))
				return NAC_DVM_E_SIZE;
			take = (size < NAC_DVM_FIRST_DATA) ? size : NAC_DVM_FIRST_DATA;
			memcpy(payload, p + 5, take);
			got = take;
		} else {
			u32 rem = size - got;
			u32 take = (rem < NAC_DVM_NEXT_DATA) ? rem : NAC_DVM_NEXT_DATA;

			if (NAC_DVM_TYPE(p[0]) != NAC_DVM_MID &&
			    NAC_DVM_TYPE(p[0]) != NAC_DVM_TAIL)
				return NAC_DVM_E_TYPE;
			memcpy(payload + got, p + 3, take);
			got += take;
		}
		if (got >= size)
			return (int)size;
	}
	return NAC_DVM_E_SHORT;
}

/* Verify TLV extension block lengths sum exactly to `size` (guards against
 * middle-packet loss on hardware VDIN2 readings that only CRC first & tail).
 */
static inline bool nac_dvm_whole(const u8 *p, u32 size)
{
	u32 o = 70U, blocks, i;

	if (!p || size < 71U || size > NAC_DVM_MAX_PAYLOAD)
		return false;
	blocks = p[o++];
	for (i = 0; i < blocks; i++) {
		u32 len;

		if (o + 5U > size)
			return false;
		len = ((u32)p[o] << 24) | ((u32)p[o + 1U] << 16) |
		      ((u32)p[o + 2U] << 8) | (u32)p[o + 3U];
		if (len > size || o + 5U + len > size)
			return false;
		o += 5U + len;
	}
	return o == size;
}

static inline u16 nac_dvm_apply_l3(u16 l1, u16 l3)
{
	s32 x = (s32)l1 + 2 * ((s32)l3 - 2048);

	return (x < 0) ? 0U : (x > 4095 ? 4095U : (u16)x);
}

static inline u64 nac_dvm_fnv1a_u32(u64 h, u32 v)
{
	h ^= (u64)v;
	return h * 1099511628211ULL;
}

/* Parse a complete HDMI DM payload into `struct nac_dvm_meta` and compute its
 * 64-bit FNV-1a shot_hash. Returns 0 on success or NAC_DVM_E_MALFORMED.
 */
static inline int nac_dvm_parse(const u8 *p, u32 size, struct nac_dvm_meta *m)
{
	u32 o = 70U, blocks, i, k;
	bool bad_off = false;
	u64 h = 14695981039346656037ULL;

	if (!m)
		return NAC_DVM_E_MALFORMED;
	memset(m, 0, sizeof(*m));
	if (!nac_dvm_whole(p, size))
		return NAC_DVM_E_MALFORMED;

	m->raw_size = size;
	m->cm_version = 29U;

	for (i = 0; i < 9U; i++) {
		m->ycc_to_rgb_q13[i] = (s16)(((u16)p[2U + 2U * i] << 8) | p[3U + 2U * i]);
		m->rgb_to_lms_q14[i] = (s16)(((u16)p[32U + 2U * i] << 8) | p[33U + 2U * i]);
		h = nac_dvm_fnv1a_u32(h, (u16)m->ycc_to_rgb_q13[i]);
		h = nac_dvm_fnv1a_u32(h, (u16)m->rgb_to_lms_q14[i]);
	}
	for (i = 0; i < 3U; i++) {
		u32 off = ((u32)p[20U + 4U * i] << 24) | ((u32)p[21U + 4U * i] << 16) |
			  ((u32)p[22U + 4U * i] << 8)  | (u32)p[23U + 4U * i];

		if (off > (1U << 28))
			bad_off = true;
		m->ycc_to_rgb_off_q28[i] = off;
	}
	if (bad_off) {
		m->ycc_to_rgb_off_q28[0] = 0U;
		m->ycc_to_rgb_off_q28[1] = 1U << 27; /* 0.5 in Q28 */
		m->ycc_to_rgb_off_q28[2] = 1U << 27;
	}
	for (i = 0; i < 3U; i++)
		h = nac_dvm_fnv1a_u32(h, m->ycc_to_rgb_off_q28[i]);

	m->signal_bit_depth = p[60];
	m->signal_color_space = p[61];
	m->signal_chroma_format = p[62];
	m->signal_full_range = p[63];
	m->source_min_pq = (u16)(((u16)p[64] << 8) | p[65]);
	m->source_max_pq = (u16)(((u16)p[66] << 8) | p[67]);
	m->source_diagonal = (u16)(((u16)p[68] << 8) | p[69]);

	h = nac_dvm_fnv1a_u32(h, m->signal_color_space);
	h = nac_dvm_fnv1a_u32(h, m->source_min_pq);
	h = nac_dvm_fnv1a_u32(h, m->source_max_pq);

	blocks = p[o++];
	for (i = 0; i < blocks; i++) {
		u32 len = ((u32)p[o] << 24) | ((u32)p[o + 1U] << 16) |
			  ((u32)p[o + 2U] << 8) | (u32)p[o + 3U];
		u32 level = p[o + 4U];
		u16 v[6] = { 0, 0, 0, 0, 0, 0 };

		for (k = 0; k < 6U && 2U * k + 1U < len; k++)
			v[k] = (u16)(((u16)p[o + 5U + 2U * k] << 8) | p[o + 6U + 2U * k]);

		if (level == 1U && k >= 3U) {
			m->l1_min = v[0];
			m->l1_max = v[1];
			m->l1_avg = v[2];
			m->has_l1 = 1U;
		} else if (level == 2U && k >= 6U && m->num_l2 < NAC_DVM_MAX_TRIMS) {
			for (k = 0; k < 6U; k++)
				m->l2[m->num_l2][k] = v[k];
			m->num_l2++;
		} else if (level == 3U && k >= 3U) {
			m->l3_min = v[0];
			m->l3_max = v[1];
			m->l3_avg = v[2];
			m->has_l3 = 1U;
		} else if (level == 5U && k >= 4U) {
			m->l5_left = v[0];
			m->l5_right = v[1];
			m->l5_top = v[2];
			m->l5_bottom = v[3];
			m->has_l5 = 1U;
		} else if (level == 6U && k >= 4U) {
			m->l6_max_lum = v[0];
			m->l6_min_lum = v[1];
			m->l6_max_cll = v[2];
			m->l6_max_fall = v[3];
			m->has_l6 = 1U;
		} else if (level == 8U || level == 254U) {
			m->cm_version = 40U;
			if (level == 8U && len >= 13U && p[o + 5U] && m->num_l8 < NAC_DVM_MAX_L8) {
				u16 *t = m->l8[m->num_l8++];

				t[0] = p[o + 5U];
				for (k = 0; k < 5U; k++)
					t[1U + k] = (u16)(((u16)p[o + 6U + 2U * k] << 8) |
							  p[o + 7U + 2U * k]);
				t[6] = (len >= 15U) ? (u16)(((u16)p[o + 18U] << 8) | p[o + 19U]) : 2048U;
				t[7] = (len >= 17U) ? (u16)(((u16)p[o + 20U] << 8) | p[o + 21U]) : 2048U;
			}
		}
		o += 5U + len;
	}

	if (m->has_l3 && (m->l1_min || m->l1_max || m->l1_avg)) {
		m->eff_min = nac_dvm_apply_l3(m->l1_min, m->l3_min);
		m->eff_max = nac_dvm_apply_l3(m->l1_max, m->l3_max);
		if (!m->eff_max)
			m->eff_max = 1U;
		m->eff_avg = nac_dvm_apply_l3(m->l1_avg, m->l3_avg);
	} else {
		m->eff_min = m->l1_min;
		m->eff_max = m->l1_max;
		m->eff_avg = m->l1_avg;
	}

	h = nac_dvm_fnv1a_u32(h, m->cm_version);
	h = nac_dvm_fnv1a_u32(h, m->eff_min);
	h = nac_dvm_fnv1a_u32(h, m->eff_max);
	h = nac_dvm_fnv1a_u32(h, m->eff_avg);
	for (i = 0; i < m->num_l2; i++)
		for (k = 0; k < 6U; k++)
			h = nac_dvm_fnv1a_u32(h, m->l2[i][k]);
	for (i = 0; i < m->num_l8; i++)
		for (k = 0; k < 8U; k++)
			h = nac_dvm_fnv1a_u32(h, m->l8[i][k]);
	if (m->has_l5) {
		h = nac_dvm_fnv1a_u32(h, m->l5_left);
		h = nac_dvm_fnv1a_u32(h, m->l5_right);
		h = nac_dvm_fnv1a_u32(h, m->l5_top);
		h = nac_dvm_fnv1a_u32(h, m->l5_bottom);
	}
	m->shot_hash = h ? h : 1ULL;
	return 0;
}

/* Pure integer conversion of RPU matrices & pre-offsets into T7 VD1_HDR2 format:
 *   ipt_in_q10[9]   : 1024 = 1.0 (for VD1_HDR2_MATRIXI_COEF*)
 *   ipt_pre_q10[3]  : 1024 = 1.0, negative (0,-512,-512 for IPT; -64,-512,-512 for YCbCr)
 *   ipt_gmut_q11[9] : 2048 = 1.0 (L2R_BT2020 * M_lms, before gamut reduction)
 */
static inline void nac_dvm_vpp_matrices(const struct nac_dvm_meta *m,
					s32 ipt_in_q10[9],
					s32 ipt_pre_q10[3],
					s32 ipt_gmut_q11[9])
{
	/* LMS -> BT.2020 RGB in Q20 (1 << 20 = 1048576 = 1.0), matching libplacebo */
	static const s64 l2r_q20[9] = {
		3213276LL, -2271191LL,  106491LL,
		-687993LL,  1872276LL, -135725LL,
		  18207LL,   -49547LL, 1080078LL,
	};
	int i, r, c, k;

	for (i = 0; i < 9; i++) {
		s32 a = (s32)m->ycc_to_rgb_q13[i];

		ipt_in_q10[i] = (a >= 0) ? ((a + 4) >> 3) : -(((-a) + 4) >> 3);
	}
	for (i = 0; i < 3; i++) {
		u64 o = (u64)m->ycc_to_rgb_off_q28[i];
		s32 pre = -(s32)((o * 1024ULL + (1ULL << 27)) >> 28);

		if (pre < -1024)
			pre = -1024;
		else if (pre > 0)
			pre = 0;
		ipt_pre_q10[i] = pre;
	}
	for (r = 0; r < 3; r++) {
		for (c = 0; c < 3; c++) {
			s64 v = 0;

			for (k = 0; k < 3; k++)
				v += l2r_q20[r * 3 + k] * (s64)m->rgb_to_lms_q14[k * 3 + c];
			/* Q20 * Q14 = Q34 -> Q11 (shift 23, rounded) */
			ipt_gmut_q11[r * 3 + c] = (v >= 0)
				? (s32)((v + (1LL << 22)) >> 23)
				: -(s32)(((-v) + (1LL << 22)) >> 23);
		}
	}
}

/* Extract + assemble + parse from top lines of a linear 24-bit tunnel frame,
 * trying `*mpos_inout` (default NAC_DVM_M_PARITY) first and falling back across
 * all 5 physical encodings. Returns payload byte size (>0) or negative NAC_DVM_E_*.
 */
static inline int nac_dvm_extract_and_parse(const u8 *frame_base, u32 stride,
					    u32 width, u32 height,
					    u32 *mpos_inout,
					    u8 *raw_out, u32 raw_cap,
					    struct nac_dvm_meta *meta_out)
{
	static const u32 ways[5] = {
		NAC_DVM_M_PARITY,
		NAC_DVM_M_RGB,
		NAC_DVM_M_YCC,
		NAC_DVM_M_RGB | NAC_DVM_M_PLAIN,
		NAC_DVM_M_YCC | NAC_DVM_M_PLAIN,
	};
	u8 pkts[NAC_DVM_MAX_PKTS * NAC_DVM_PKT];
	u8 local_raw[NAC_DVM_MAX_PAYLOAD];
	u8 *dst = (raw_out && raw_cap >= NAC_DVM_MAX_PAYLOAD) ? raw_out : local_raw;
	u32 cap = (dst == raw_out) ? raw_cap : NAC_DVM_MAX_PAYLOAD;
	u32 lines = nac_dvm_meta_rows(width);
	u32 cur_m = (mpos_inout && *mpos_inout) ? *mpos_inout : NAC_DVM_M_PARITY;
	u32 n, i;
	int r;

	if (lines > height)
		lines = height;
	if (!frame_base || !lines || (stride & 7U) || stride < width * 3U)
		return NAC_DVM_E_MALFORMED;

	n = nac_dvm_extract(frame_base, stride, width, lines, cur_m, pkts, NAC_DVM_MAX_PKTS);
	r = nac_dvm_assemble(pkts, n, dst, cap);
	if (r > 0 && nac_dvm_parse(dst, (u32)r, meta_out) == 0)
		return r;

	for (i = 0; i < 5U; i++) {
		if (ways[i] == cur_m)
			continue;
		n = nac_dvm_extract(frame_base, stride, width, lines, ways[i], pkts, NAC_DVM_MAX_PKTS);
		r = nac_dvm_assemble(pkts, n, dst, cap);
		if (r > 0 && nac_dvm_parse(dst, (u32)r, meta_out) == 0) {
			if (mpos_inout)
				*mpos_inout = ways[i];
			return r;
		}
	}
	return (r < 0) ? r : NAC_DVM_E_MALFORMED;
}

#endif /* NAC_DVMETA_H */
