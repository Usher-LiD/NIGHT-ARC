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

void nac_vpp_tmo_init(void);
bool nac_vpp_dtm_enabled(void);
bool nac_vpp_lldv_dtm_enabled(void);
bool nac_vpp_ll422_carrier_active(void);
bool nac_vpp_consume_policy_dirty(void);
int  nac_vpp_output_range_mode(void); /* 0 = SDR, 1 = HDR10_PEAK */
int  nac_vpp_gamut_mode_get(void);    /* 0 = bt2020, 1 = bt709, 2 = p3_d65 */
int  nac_vpp_hdr10p_curve_mode(void); /* 0 = authored, 1 = manual */
u32  nac_vpp_target_peak_nits(void);
void nac_vpp_on_vdin0_vsync(void);
void nac_vpp_on_vsync_frame(struct vframe_s *vf, int source_format,
			    int hdr_proc_mode, int hdr10p_proc_mode,
			    int vpp_index);

ssize_t nac_vpp_cfg_show(struct class *cla, struct class_attribute *attr, char *buf);
ssize_t nac_vpp_cfg_store(struct class *cla, struct class_attribute *attr,
			  const char *buf, size_t count);
ssize_t nac_vpp_status_show(struct class *cla, struct class_attribute *attr, char *buf);

#endif /* NAC_VPP_TMO_H */
