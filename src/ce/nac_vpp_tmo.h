/* SPDX-License-Identifier: GPL-2.0 */
#ifndef NAC_VPP_TMO_H
#define NAC_VPP_TMO_H

#include <linux/types.h>
#include <linux/device.h>

struct vframe_s;

#define NAC_VPP_BLOB_MAGIC    0x38505056U
#define NAC_VPP_BLOB_VERSION  1U
#define NAC_VPP_PEAK_BINS     16
#define NAC_VPP_AVG_BINS      8
#define NAC_VPP_HLG_PEAK_BINS 8
#define NAC_VPP_HLG_AVG_BINS  4
#define NAC_VPP_OE_POINTS     149
#define NAC_VPP_CGAIN_POINTS  65

struct nac_vpp_blob {
	u32 magic;
	u32 version;
	u32 peak_nits;
	u32 black_microluma;
	u32 output_range;
	u32 highlight_color;
	u32 gamut_mode;
	u32 flags;
	s32 gmut_coef[9];
	u16 peak_anchors_nits[NAC_VPP_PEAK_BINS];
	u16 avg_anchors_nits[NAC_VPP_AVG_BINS];
	u16 ogain_pq[NAC_VPP_PEAK_BINS][NAC_VPP_AVG_BINS][NAC_VPP_OE_POINTS];
	u16 ogain_hlg[NAC_VPP_HLG_PEAK_BINS][NAC_VPP_HLG_AVG_BINS][NAC_VPP_OE_POINTS];
	u16 oetf_lut[NAC_VPP_OE_POINTS];
	u16 cgain_lut[NAC_VPP_CGAIN_POINTS];
};

#define NAC_VPP_LUT3D_MAGIC   0x334c414eU /* "NAL3" little-endian */
#define NAC_VPP_LUT3D_VERSION 1U
#define NAC_VPP_LUT3D_SIDE    17
#define NAC_VPP_LUT3D_NODES   (17 * 17 * 17) /* 4913 */

#define NAC_VPP_LUT3D_SLOT_DTM_RESIDUAL 0U /* Hybrid 149pt + 17^3 for VPP HDR->SDR DTM */
#define NAC_VPP_LUT3D_SLOT_SDR_BT709    1U /* Direct 17^3 for SDR BT.709/601 Passthrough */
#define NAC_VPP_LUT3D_SLOT_SDR_BT2020   2U /* Direct 17^3 for SDR BT.2020 Passthrough */
#define NAC_VPP_LUT3D_NUM_SLOTS         3U
#define NAC_VPP_LUT3D_SLOT_SHIFT        2U
#define NAC_VPP_LUT3D_SLOT_MASK         0x3U

struct nac_vpp_lut3d_blob {
	u32 magic;
	u32 version;
	u32 flags;    /* bit 0: valid 12-bit table; bits [3:2]: target slot (0..2) */
	u32 lut_hash; /* FNV-1a hash for idempotent SRAM skip */
	u16 rgb12[NAC_VPP_LUT3D_NODES][3]; /* [addr][0=R, 1=G, 2=B] in 0..4095, addr=(r*17+g)*17+b */
};

#define NAC_VPP_RPU_LIVE_MAGIC   0x5250554cU /* "LUPR" little-endian */
#define NAC_VPP_RPU_LIVE_VERSION 1U
#define NAC_RPU_MAX_BYTES        512U

struct nac_vpp_rpu_live {
	u32 magic;
	u32 version;
	u32 flags;            /* bit 0: active; bit 1: cm40; bit 2: has_bars */
	u32 peak_nits;
	u64 shot_hash;
	s32 ipt_in_q10[9];    /* VD1_HDR2_MATRIXI (1024 = 1.0) */
	s32 ipt_pre_q10[3];   /* VD1_HDR2_MATRIXI_PRE_OFFSET (1024 = 1.0) */
	s32 tvled_gmut_q8[9]; /* Merged (C_gamut * LMS->2020) in Q8 (256 = 1.0) */
	u16 l1_peak_nits;
	u16 l1_avg_nits;
	u16 l5_bars[4];       /* left, right, top, bottom */
	u16 ogain_lut[NAC_VPP_OE_POINTS];
	u16 oetf_lut[NAC_VPP_OE_POINTS];
	u16 cgain_lut[NAC_VPP_CGAIN_POINTS];
};

void nac_vpp_tmo_init(void);
bool nac_vpp_dtm_enabled(void);
bool nac_vpp_lldv_dtm_enabled(void);
bool nac_vpp_tvled_dtm_enabled(void);
bool nac_vpp_sdr_lut3d_enabled(void);
bool nac_vpp_ll422_carrier_active(void);
bool nac_vpp_peek_policy_dirty(void);
bool nac_vpp_consume_policy_dirty(void);
bool nac_vpp_post_lut3d_needs_service(void);
bool nac_vpp_post_lut3d_needs_teardown(void);
void nac_vpp_disable_post_lut3d_vsync(int vpp_index);
void nac_vpp_force_bypass_post_lut3d(void);
int  nac_vpp_output_range_mode(void); /* 0 = SDR, 1 = HDR10_PEAK */
int  nac_vpp_gamut_mode_get(void);    /* 0 = bt2020, 1 = bt709, 2 = p3_d65 */
int  nac_vpp_hdr10p_curve_mode(void); /* 0 = authored, 1 = manual */
u32  nac_vpp_target_peak_nits(void);
void nac_vpp_on_vdin0_vsync(void);
void nac_vpp_on_vsync_frame(struct vframe_s *vf, int source_format,
			    int hdr_proc_mode, int hdr10p_proc_mode,
			    int vpp_index);
void nac_vpp_record_hw_rpu(const u8 *data, u32 size, bool crc_ok,
			   u32 width, u32 height);
void nac_vpp_reset_hw_rpu(void);
void nac_vpp_latch_hdr10p_gain(const unsigned int *gain149);
void nac_vpp_sample_telemetry_vsync(int source_format, bool is_dv_tunnel,
				    const u16 *vdin_gamma64, u32 vdin_pixel_sum);

ssize_t nac_vpp_cfg_show(struct class *cla, struct class_attribute *attr, char *buf);
ssize_t nac_vpp_cfg_store(struct class *cla, struct class_attribute *attr,
			  const char *buf, size_t count);
ssize_t nac_vpp_status_show(struct class *cla, struct class_attribute *attr, char *buf);
ssize_t nac_vpp_hist_show(struct class *cla, struct class_attribute *attr, char *buf);
ssize_t nac_rpu_status_show(struct class *cla, struct class_attribute *attr, char *buf);
ssize_t nac_rpu_raw_show(struct class *cla, struct class_attribute *attr, char *buf);

#endif /* NAC_VPP_TMO_H */
