/* SPDX-License-Identifier: GPL-2.0 WITH Linux-syscall-note */
/*
 * Minimal standalone UAPI stub of <amlogic/tvin.h> for offline host C
 * controller self-tests when NAC_UAPI is unset.
 */
#ifndef _TVIN_H_
#define _TVIN_H_

#include <linux/ioctl.h>
#include <linux/types.h>
#include <stdbool.h>

enum tvin_port_e {
	TVIN_PORT_NULL = 0x00000000,
	TVIN_PORT_HDMI0 = 0x00004000,
	TVIN_PORT_HDMI1,
	TVIN_PORT_HDMI2,
	TVIN_PORT_HDMI3,
	TVIN_PORT_HDMI_MAX,
	TVIN_PORT_MAX = 0x80000000,
};

enum tvin_sig_fmt_e {
	TVIN_SIG_FMT_NULL = 0,
	TVIN_SIG_FMT_HDMI_1280X720P_60HZ = 0x403,
	TVIN_SIG_FMT_HDMI_1920X1080I_60HZ = 0x404,
	TVIN_SIG_FMT_HDMI_1920X1080P_60HZ = 0x40a,
	TVIN_SIG_FMT_HDMI_1280X720P_50HZ = 0x40c,
	TVIN_SIG_FMT_HDMI_1920X1080I_50HZ_A = 0x40d,
	TVIN_SIG_FMT_HDMI_1920X1080P_50HZ = 0x413,
	TVIN_SIG_FMT_HDMI_1920X1080P_24HZ = 0x414,
	TVIN_SIG_FMT_HDMI_1920X1080P_25HZ = 0x415,
	TVIN_SIG_FMT_HDMI_1920X1080P_30HZ = 0x416,
	TVIN_SIG_FMT_HDMI_3840_2160_00HZ = 0x445,
	TVIN_SIG_FMT_HDMI_4096_2160_00HZ = 0x446,
	TVIN_SIG_FMT_HDMI_2560X1440_00HZ = 0x456,
	TVIN_SIG_FMT_HDMI_HDR10 = 0xb01,
	TVIN_SIG_FMT_HDMI_HDR10PLUS = 0xb02,
	TVIN_SIG_FMT_HDMI_HLG = 0xb03,
	TVIN_SIG_FMT_HDMI_DOLBY = 0xb04,
	TVIN_SIG_FMT_MAX,
};

enum tvin_sig_status_e {
	TVIN_SIG_STATUS_NULL = 0,
	TVIN_SIG_STATUS_NOSIG,
	TVIN_SIG_STATUS_UNSTABLE,
	TVIN_SIG_STATUS_NOTSUP,
	TVIN_SIG_STATUS_STABLE,
};

enum tvin_trans_fmt {
	TVIN_TFMT_2D = 0,
};

enum tvin_color_fmt_e {
	TVIN_RGB444 = 0,
	TVIN_YUV422 = 1,
	TVIN_YUV444 = 2,
	TVIN_YUYV422 = 3,
	TVIN_YVYU422 = 4,
	TVIN_UYVY422 = 5,
	TVIN_VYUY422 = 6,
	TVIN_NV12 = 7,
	TVIN_NV21 = 8,
	TVIN_BGGR = 9,
	TVIN_RGGB = 10,
	TVIN_GBRG = 11,
	TVIN_GRBG = 12,
	TVIN_YUV420 = 13,
	TVIN_COLOR_FMT_MAX,
};

enum tvin_aspect_ratio_e {
	TVIN_ASPECT_NULL = 0,
	TVIN_ASPECT_MAX,
};

enum tvin_force_color_range_e {
	COLOR_RANGE_AUTO = 0,
	COLOR_RANGE_FULL,
	COLOR_RANGE_LIMIT,
	COLOR_RANGE_NULL,
};

enum tvin_scan_mode_e {
	TVIN_SCAN_MODE_NULL = 0,
	TVIN_SCAN_MODE_PROGRESSIVE,
	TVIN_SCAN_MODE_INTERLACED,
};

struct tvin_info_s {
	enum tvin_trans_fmt trans_fmt;
	enum tvin_sig_fmt_e fmt;
	enum tvin_sig_status_e status;
	enum tvin_color_fmt_e cfmt;
	unsigned int fps;
	unsigned int is_dvi;
	unsigned int signal_type;
	unsigned int input_colorimetry;
	enum tvin_aspect_ratio_e aspect_ratio;
	__u8 dolby_vision;
	__u8 low_latency;
};

struct tvin_frontend_info_s {
	enum tvin_scan_mode_e scan_mode;
	enum tvin_color_fmt_e cfmt;
	unsigned int fps;
	unsigned int width;
	unsigned int height;
	unsigned int colordepth;
};

struct tvin_buf_info_s {
	unsigned int vf_size;
	unsigned int buf_count;
	unsigned int buf_width;
	unsigned int buf_height;
	unsigned int buf_size;
	unsigned int wr_list_size;
};

struct tvin_video_buf_s {
	unsigned int index;
	unsigned int reserved;
};

struct tvin_parm_s {
	int index;
	enum tvin_port_e port;
	struct tvin_info_s info;
	unsigned int hist_pow;
	unsigned int luma_sum;
	unsigned int pixel_sum;
	unsigned short histgram[64];
	unsigned int flag;
	unsigned short dest_width;
	unsigned short dest_height;
	__u8 h_reverse;
	__u8 v_reverse;
	unsigned int reserved;
};

struct vdin_event_info {
	__u32 event_sts;
};

enum tvin_sync_pol_e {
	TVIN_SYNC_POL_NULL = 0,
	TVIN_SYNC_POL_NEGATIVE,
	TVIN_SYNC_POL_POSITIVE,
};

struct tvin_format_s {
	unsigned short h_active;
	unsigned short v_active;
	unsigned short h_cnt;
	unsigned short h_cnt_offset;
	unsigned short v_cnt_offset;
	unsigned short hs_cnt;
	unsigned short hs_cnt_offset;
	unsigned short h_total;
	unsigned short v_total;
	unsigned short hs_front;
	unsigned short hs_width;
	unsigned short hs_bp;
	unsigned short vs_front;
	unsigned short vs_width;
	unsigned short vs_bp;
	enum tvin_sync_pol_e hs_pol;
	enum tvin_sync_pol_e vs_pol;
	enum tvin_scan_mode_e scan_mode;
	unsigned short pixel_clk;
	unsigned short vbi_line_start;
	unsigned short vbi_line_end;
	unsigned int duration;
};

enum port_mode {
	capture_osd_plus_video = 0,
	capture_only_video,
};

struct vdin_v4l2_param_s {
	int width;
	int height;
	int fps;
	enum tvin_color_fmt_e dst_fmt;
	int dst_width;
	int dst_height;
	unsigned int bit_order;
	enum port_mode mode;
	int bit_dep;
	__u8 secure_memory_en;
};

enum tvin_cn_type_e {
	GRAPHICS,
	PHOTO,
	CINEMA,
	GAME,
};

struct tvin_latency_s {
	__u8 allm_mode;
	__u8 it_content;
	enum tvin_cn_type_e cn_type;
};

struct vdin_set_canvas_s {
	int fd;
	int index;
};

enum tvin_sg_chg_flg {
	TVIN_SIG_CHG_NONE = 0,
	TVIN_SIG_CHG_SDR2HDR = 0x01,
	TVIN_SIG_CHG_HDR2SDR = 0x02,
	TVIN_SIG_CHG_DV2NO = 0x04,
	TVIN_SIG_CHG_NO2DV = 0x08,
	TVIN_SIG_CHG_COLOR_FMT = 0x10,
	TVIN_SIG_CHG_RANGE = 0x20,
	TVIN_SIG_CHG_BIT = 0x40,
	TVIN_SIG_CHG_VS_FRQ = 0x80,
	TVIN_SIG_CHG_DV_ALLM = 0x100,
	TVIN_SIG_CHG_AFD = 0x200,
	TVIN_SIG_CHG_VRR = 0x1000,
	TVIN_SIG_CHG_CLOSE_FE = 0x40000000,
	TVIN_SIG_CHG_STS = 0x80000000,
};

#define TVIN_SIG_DV_CHG  (TVIN_SIG_CHG_DV2NO | TVIN_SIG_CHG_NO2DV)
#define TVIN_SIG_HDR_CHG (TVIN_SIG_CHG_SDR2HDR | TVIN_SIG_CHG_HDR2SDR)

#define _TM_T 'T'

#define TVIN_IOC_OPEN               _IOW(_TM_T, 0x01, struct tvin_parm_s)
#define TVIN_IOC_START_DEC          _IOW(_TM_T, 0x02, struct tvin_parm_s)
#define TVIN_IOC_STOP_DEC           _IO(_TM_T, 0x03)
#define TVIN_IOC_CLOSE              _IO(_TM_T, 0x04)
#define TVIN_IOC_G_PARM             _IOR(_TM_T, 0x05, struct tvin_parm_s)
#define TVIN_IOC_S_PARM             _IOW(_TM_T, 0x06, struct tvin_parm_s)
#define TVIN_IOC_G_SIG_INFO         _IOR(_TM_T, 0x07, struct tvin_info_s)
#define TVIN_IOC_G_BUF_INFO         _IOR(_TM_T, 0x08, struct tvin_buf_info_s)
#define TVIN_IOC_START_GET_BUF      _IO(_TM_T, 0x09)
#define TVIN_IOC_G_EVENT_INFO       _IOW(_TM_T, 0x0a, struct vdin_event_info)
#define TVIN_IOC_S_CANVAS_RECOVERY  _IO(_TM_T, 0x0a)
#define TVIN_IOC_GET_BUF            _IOR(_TM_T, 0x10, struct tvin_video_buf_s)
#define TVIN_IOC_CALLMASTER_SET     _IOW(_TM_T, 0x1c, enum tvin_port_e)
#define TVIN_IOC_CALLMASTER_GET     _IO(_TM_T, 0x1d)
#define TVIN_IOC_S_VDIN_V4L2START   _IOW(_TM_T, 0x25, struct vdin_v4l2_param_s)
#define TVIN_IOC_S_VDIN_V4L2STOP    _IO(_TM_T, 0x26)
#define TVIN_IOC_S_DV_DESCRAMBLE    _IOW(_TM_T, 0x28, unsigned int)
#define TVIN_IOC_PAUSE_DEC          _IO(_TM_T, 0x41)
#define TVIN_IOC_RESUME_DEC         _IO(_TM_T, 0x42)
#define TVIN_IOC_VF_REG             _IO(_TM_T, 0x43)
#define TVIN_IOC_VF_UNREG           _IO(_TM_T, 0x44)
#define TVIN_IOC_FREEZE_VF          _IO(_TM_T, 0x45)
#define TVIN_IOC_UNFREEZE_VF        _IO(_TM_T, 0x46)
#define TVIN_IOC_GET_COLOR_RANGE    _IOR(_TM_T, 0x49, enum tvin_force_color_range_e)
#define TVIN_IOC_SET_COLOR_RANGE    _IOW(_TM_T, 0x4a, enum tvin_force_color_range_e)
#define TVIN_IOC_GAME_MODE          _IOW(_TM_T, 0x4b, unsigned int)
#define TVIN_IOC_GET_LATENCY_MODE   _IOR(_TM_T, 0x4d, struct tvin_latency_s)
#define TVIN_IOC_G_FRONTEND_INFO    _IOR(_TM_T, 0x4e, struct tvin_frontend_info_s)
#define TVIN_IOC_S_CANVAS_ADDR      _IOW(_TM_T, 0x4f, struct vdin_set_canvas_s)
#define TVIN_IOC_S_PC_MODE          _IOW(_TM_T, 0x50, unsigned int)
#define TVIN_IOC_S_FRAME_WR_EN      _IOW(_TM_T, 0x51, unsigned int)
#define TVIN_IOC_G_INPUT_TIMING     _IOR(_TM_T, 0x52, struct tvin_format_s)

#endif /* _TVIN_H_ */
