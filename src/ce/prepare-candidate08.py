#!/usr/bin/env python3
"""Apply NIGHT ARC Candidate-08 VPP hardware DTM, Genlock, LLDV gate, and T7 HDCP Repeater hooks."""
from pathlib import Path
import shutil


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    cnt = text.count(old)
    if cnt != 1:
        raise ValueError(f"{path}: expected 1 occurrence of {old[:80]!r}, got {cnt}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def main() -> None:
    here = Path(__file__).resolve().parent
    media = Path("common_drivers/drivers/media")
    amvecm = media / "enhancement/amvecm"
    vdin = media / "vin/tvin/vdin"
    hdmirx = media / "vin/tvin/hdmirx"
    hdmitx21 = media / "vout/hdmitx21"

    # 1. Copy nac_vpp_tmo.h and nac_vpp_tmo.c into amvecm
    shutil.copyfile(here / "nac_vpp_tmo.h", amvecm / "nac_vpp_tmo.h")
    shutil.copyfile(here / "nac_vpp_tmo.c", amvecm / "nac_vpp_tmo.c")

    # 2. amvecm/Makefile
    replace_once(
        amvecm / "Makefile",
        "$(MEDIA_MODULE_NAME)-$(CONFIG_AMLOGIC_MEDIA_ENHANCEMENT_VECM) += enhancement/amvecm/amve_v2.o\n",
        "$(MEDIA_MODULE_NAME)-$(CONFIG_AMLOGIC_MEDIA_ENHANCEMENT_VECM) += enhancement/amvecm/amve_v2.o\n"
        "$(MEDIA_MODULE_NAME)-$(CONFIG_AMLOGIC_MEDIA_ENHANCEMENT_VECM) += enhancement/amvecm/nac_vpp_tmo.o\n",
    )

    # 3. amvecm/amvecm.c: expose /sys/class/amvecm/nac_vpp_cfg & nac_vpp_status and init
    replace_once(
        amvecm / "amvecm.c",
        '#include "set_hdr2_v0.h"\n',
        '#include "set_hdr2_v0.h"\n#include "nac_vpp_tmo.h"\n',
    )
    replace_once(
        amvecm / "amvecm.c",
        "static struct class_attribute amvecm_class_attrs[] = {\n",
        "static struct class_attribute amvecm_class_attrs[] = {\n"
        "\t__ATTR(nac_vpp_cfg, 0644, nac_vpp_cfg_show, nac_vpp_cfg_store),\n"
        "\t__ATTR(nac_vpp_status, 0444, nac_vpp_status_show, NULL),\n",
    )
    replace_once(
        amvecm / "amvecm.c",
        "\tif (class_create_file(devp->clsp, &amvecm_class_attrs[i]) < 0)\n"
        "\t\t\tgoto fail_class_create_file;\n\t}\n",
        "\tif (class_create_file(devp->clsp, &amvecm_class_attrs[i]) < 0)\n"
        "\t\t\tgoto fail_class_create_file;\n\t}\n"
        "\tnac_vpp_tmo_init();\n",
    )

    # 4. amvecm/amcsc.c & amcsc_pip.c: VSYNC LUT commit, HDR10+ authored/manual, HLG hist, HDR10 Peak policy
    replace_once(
        amvecm / "amcsc.c",
        '#include "set_hdr2_v0.h"\n',
        '#include "set_hdr2_v0.h"\n#include "nac_vpp_tmo.h"\n',
    )
    replace_once(
        amvecm / "amcsc.c",
        "\tif (flags & CSC_FLAG_FORCE_SIGNAL)\n"
        "\t\tsignal_change_flag |= SIG_FORCE_CHG;\n",
        "\tif ((flags & CSC_FLAG_FORCE_SIGNAL) ||\n"
        "\t    (vd_path == VD1_PATH && nac_vpp_consume_policy_dirty()))\n"
        "\t\tsignal_change_flag |= SIG_FORCE_CHG;\n",
    )
    replace_once(
        amvecm / "amcsc.c",
        "\t\tif (csc_type == VPP_MATRIX_BT2020YUV_BT2020RGB_DYNAMIC ||\n"
        "\t\t\tcsc_type == VPP_MATRIX_BT2020YUV_BT2020RGB ||\n"
        "\t\t\tcsc_type == VPP_MATRIX_BT2020YUV_BT2020RGB_CUVA) {\n",
        "\t\tif (csc_type == VPP_MATRIX_BT2020YUV_BT2020RGB_DYNAMIC ||\n"
        "\t\t\tcsc_type == VPP_MATRIX_BT2020YUV_BT2020RGB ||\n"
        "\t\t\tcsc_type == VPP_MATRIX_BT2020YUV_BT2020RGB_CUVA ||\n"
        "\t\t\t(vd_path == VD1_PATH && nac_vpp_dtm_enabled())) {\n",
    )
    replace_once(
        amvecm / "amcsc.c",
        "\thdr10_plus_ootf_gen(panel_lumin,\n"
        "\t\t\t    force_source_lumin,\n"
        "\t\t\t    &hdr10pgen_param);\n",
        "\tif (vd_path == VD1_PATH && nac_vpp_dtm_enabled())\n"
        "\t\tpanel_lumin = (int)nac_vpp_target_peak_nits();\n"
        "\thdr10_plus_ootf_gen(panel_lumin,\n"
        "\t\t\t    force_source_lumin,\n"
        "\t\t\t    &hdr10pgen_param);\n",
    )
    replace_once(
        amvecm / "amcsc.c",
        "\t\t\thdr10_tm_sbtm_process_update(vinfo, vd_path, vpp_index);\n\t}\n",
        "\t\t\thdr10_tm_sbtm_process_update(vinfo, vd_path, vpp_index);\n"
        "\t\tif (vd_path == VD1_PATH && (nac_vpp_dtm_enabled() || nac_vpp_sdr_lut3d_enabled() || nac_vpp_post_lut3d_needs_service()))\n"
        "\t\t\tnac_vpp_on_vsync_frame(vf, source_format[vd_path],\n"
        "\t\t\t\t\t       hdr_process_mode[vd_path],\n"
        "\t\t\t\t\t       hdr10_plus_process_mode[vd_path],\n"
        "\t\t\t\t\t       vpp_index);\n\t}\n",
    )
    replace_once(
        amvecm / "amcsc.c",
        "\tif (vd_path == VD1_PATH) {\n\t\tif (is_amdv_on()) {\n",
        "\tif (vd_path == VD1_PATH && nac_vpp_post_lut3d_needs_teardown())\n"
        "\t\tnac_vpp_disable_post_lut3d_vsync(vpp_index);\n"
        "\tif (vd_path == VD1_PATH) {\n\t\tif (is_amdv_on()) {\n",
    )
    replace_once(
        amvecm / "amcsc.c",
        "\t} else if (vf_rpt &&\n"
        "\t\t(is_video_layer_on(vd_path) ||\n"
        "\t\tvideo_layer_wait_on(vd_path) ? 1 : video_layer_wait_on[vd_path])) {" if False else
        "\t} else if (vf_rpt &&\n"
        "\t\t(is_video_layer_on(vd_path) ||\n"
        "\t\tvideo_layer_wait_on[vd_path])) {\n"
        "\t\tif ((video_process_flags[vd_path] & PROC_FLAG_FORCE_PROCESS) ||\n"
        "\t\t    cap_changed) {\n",
        "\t} else if (vf_rpt &&\n"
        "\t\t(is_video_layer_on(vd_path) ||\n"
        "\t\tvideo_layer_wait_on[vd_path])) {\n"
        "\t\tif ((video_process_flags[vd_path] & PROC_FLAG_FORCE_PROCESS) ||\n"
        "\t\t    cap_changed ||\n"
        "\t\t    (vd_path == VD1_PATH && nac_vpp_peek_policy_dirty())) {\n",
    )
    replace_once(
        amvecm / "amcsc.c",
        "\t} else if (last_vf[vd_path] &&\n"
        "\t\t(is_video_layer_on(vd_path) ||\n"
        "\t\tvideo_layer_wait_on[vd_path])) {\n"
        "\t\tif (video_process_flags[vd_path] & PROC_FLAG_FORCE_PROCESS ||\n"
        "\t\t    cap_changed) {\n",
        "\t} else if (last_vf[vd_path] &&\n"
        "\t\t(is_video_layer_on(vd_path) ||\n"
        "\t\tvideo_layer_wait_on[vd_path])) {\n"
        "\t\tif (video_process_flags[vd_path] & PROC_FLAG_FORCE_PROCESS ||\n"
        "\t\t    cap_changed ||\n"
        "\t\t    (vd_path == VD1_PATH && nac_vpp_peek_policy_dirty())) {\n",
    )

    replace_once(
        amvecm / "amcsc_pip.c",
        '#include "set_hdr2_v0.h"\n',
        '#include "set_hdr2_v0.h"\n#include "nac_vpp_tmo.h"\n',
    )
    replace_once(
        amvecm / "amcsc_pip.c",
        "\nout:\n\tpr_csc(4, \"am_vecm: sdr_process_mode[vd_path]=%d,",
        "\nout:\n"
        "\tif (vd_path == VD1_PATH && nac_vpp_dtm_enabled() &&\n"
        "\t    (source_format[vd_path] == HDRTYPE_HDR10 ||\n"
        "\t     source_format[vd_path] == HDRTYPE_HDR10PLUS ||\n"
        "\t     source_format[vd_path] == HDRTYPE_HLG ||\n"
        "\t     source_format[vd_path] == HDRTYPE_CUVA_HDR ||\n"
        "\t     source_format[vd_path] == HDRTYPE_CUVA_HLG)) {\n"
        "\t\thdr_process_mode[vd_path] = PROC_HDR_TO_SDR;\n"
        "\t\thlg_process_mode[vd_path] = PROC_HLG_TO_SDR;\n"
        "\t\thdr10_plus_process_mode[vd_path] = PROC_HDRP_TO_SDR;\n"
        "\t\tcuva_hdr_process_mode[vd_path] = PROC_CUVA_TO_SDR;\n"
        "\t\tcuva_hlg_process_mode[vd_path] = PROC_CUVAHLG_TO_SDR;\n"
        "\t\tif (nac_vpp_output_range_mode() == 1)\n"
        "\t\t\ttarget_format[vd_path] = BT2020_PQ;\n"
        "\t\telse\n"
        "\t\t\ttarget_format[vd_path] = (nac_vpp_gamut_mode_get() == 0) ? BT2020 : BT709;\n"
        "\t}\n"
        "\tpr_csc(4, \"am_vecm: sdr_process_mode[vd_path]=%d,",
    )
    replace_once(
        amvecm / "amcsc_pip.c",
        "\t\t\thdr_data->luminance[0] = hdr_data->luminance[0] / 10000;\n"
        "\t\t\thdr_data->present_flag = 1;\n\t\t}\n\t}\n}\n",
        "\t\t\thdr_data->luminance[0] = hdr_data->luminance[0] / 10000;\n"
        "\t\t\thdr_data->present_flag = 1;\n\t\t}\n\t}\n"
        "\tif (vd_path == VD1_PATH && nac_vpp_dtm_enabled() &&\n"
        "\t\tnac_vpp_output_range_mode() == 1) {\n"
        "\t\tu32 nac_pk = nac_vpp_target_peak_nits();\n\n"
        "\t\tif (!hdr_data->present_flag) {\n"
        "\t\t\tmemcpy(hdr_data->primaries, bt2020_primaries, sizeof(u32) * 6);\n"
        "\t\t\tmemcpy(hdr_data->white_point, bt2020_white_point, sizeof(u32) * 2);\n"
        "\t\t\thdr_data->luminance[1] = 50;\n"
        "\t\t\thdr_data->present_flag = 1;\n"
        "\t\t}\n"
        "\t\thdr_data->luminance[0] = nac_pk;\n"
        "\t\thdr_data->max_content = nac_pk;\n"
        "\t\tif (hdr_data->max_frame_average == 0 || hdr_data->max_frame_average > nac_pk)\n"
        "\t\t\thdr_data->max_frame_average = nac_pk;\n"
        "\t}\n}\n",
    )
    replace_once(
        amvecm / "set_hdr2_v0.c",
        '#include "set_hdr2_v0.h"\n',
        '#include "set_hdr2_v0.h"\n#include "nac_vpp_tmo.h"\n',
    )
    replace_once(
        amvecm / "set_hdr2_v0.c",
        "\t\tif (hdr_mtx_param->mtx_only == MTX_ONLY &&\n"
        "\t\t    !hdr_mtx_param->mtx_on)\n"
        "\t\t\tVSYNC_WRITE_VPP_REG_VPP_SEL(MATRIXI_EN_CTRL, 1, vpp_sel);\n",
        "\t\tif (hdr_mtx_param->mtx_only == MTX_ONLY &&\n"
        "\t\t    !hdr_mtx_param->mtx_on) {\n"
        "\t\t\tu32 nac_mtxi_en = 1;\n\n"
        "\t\t\t/* Preserve OSD1_HDR2_MATRIXI_EN_CTRL=0 ONLY during active T7\n"
        "\t\t\t * 12-bit YUV422 byte-carrier transport (ll422_carrier=1 and\n"
        "\t\t\t * 0x2743 == 0x800008). Normal YUV444 and RGB HDMI TX modes also\n"
        "\t\t\t * have (0x2743 & 0x3) == 0 and MUST keep MATRIXI_EN_CTRL=1!\n"
        "\t\t\t */\n"
        "\t\t\tif (module_sel == OSD1_HDR &&\n"
        "\t\t\t    get_cpu_type() == MESON_CPU_MAJOR_ID_T7 &&\n"
        "\t\t\t    nac_vpp_ll422_carrier_active() &&\n"
        "\t\t\t    (READ_VPP_REG(0x2743) & 0x3) == 0)\n"
        "\t\t\t\tnac_mtxi_en = 0;\n"
        "\t\t\tVSYNC_WRITE_VPP_REG_VPP_SEL(MATRIXI_EN_CTRL, nac_mtxi_en, vpp_sel);\n"
        "\t\t}\n",
    )

    # 5. vdin: LLDV VPP 10-bit YUV422 gate (leaving TV-LED, GPU 81³, and unmapped LLDV untouched)
    replace_once(
        vdin / "vdin_ctl.c",
        "bool vdin_is_dolby_signal_in(struct vdin_dev_s *devp)\n{\n",
        "extern bool nac_vpp_lldv_dtm_enabled(void);\n"
        "bool vdin_is_dolby_signal_in(struct vdin_dev_s *devp)\n{\n"
        "\tif (devp && devp->index == 0 && !devp->nac_ext_pool &&\n"
        "\t    devp->dv.dv_flag && devp->dv.low_latency &&\n"
        "\t    nac_vpp_lldv_dtm_enabled())\n"
        "\t\treturn false;\n",
    )
    replace_once(
        vdin / "vdin_hdr.c",
        "bool vdin_dv_is_need_tunnel(struct vdin_dev_s *devp)\n{\n",
        "extern bool nac_vpp_lldv_dtm_enabled(void);\n"
        "bool vdin_dv_is_need_tunnel(struct vdin_dev_s *devp)\n{\n"
        "\tif (devp && devp->index == 0 && !devp->nac_ext_pool &&\n"
        "\t    devp->dv.dv_flag && devp->dv.low_latency &&\n"
        "\t    nac_vpp_lldv_dtm_enabled())\n"
        "\t\treturn false;\n",
    )
    replace_once(
        vdin / "vdin_ctl.c",
        "void vdin_set_drm_data(struct vdin_dev_s *devp,\n"
        "\t\t       struct vframe_s *vf)\n{\n"
        "\tstruct vframe_master_display_colour_s *vf_dp =\n"
        "\t\t&vf->prop.master_display_colour;\n"
        "\tu32 val = 0;\n",
        "void vdin_set_drm_data(struct vdin_dev_s *devp,\n"
        "\t\t       struct vframe_s *vf)\n{\n"
        "\tstruct vframe_master_display_colour_s *vf_dp =\n"
        "\t\t&vf->prop.master_display_colour;\n"
        "\tu32 val = 0;\n\n"
        "\tif (devp && devp->index == 0 && !devp->nac_ext_pool &&\n"
        "\t    devp->dv.dv_flag && devp->dv.low_latency &&\n"
        "\t    nac_vpp_lldv_dtm_enabled()) {\n"
        "\t\tvf->dv_input = 0;\n"
        "\t\tvf_dp->present_flag = false;\n"
        "\t\tvf->signal_type = (1U << 29) | (9U << 16) | (16U << 8) | 9U;\n"
        "\t\treturn;\n"
        "\t}\n",
    )

    # 6. vdin_canvas.c & vdin_drv.c: OP-TEE buffer protection for hardware VFM vdin0 sessions + Genlock VSYNC hook
    replace_once(
        vdin / "vdin_canvas.c",
        "#if IS_ENABLED(CONFIG_AMLOGIC_TEE)\n"
        "\t\tif (devp->secure_en) {\n",
        "#if IS_ENABLED(CONFIG_AMLOGIC_TEE)\n"
        "\t\tif (devp->index == 0 && !devp->nac_ext_pool && !devp->set_canvas_manual)\n"
        "\t\t\tdevp->secure_en = true;\n"
        "\t\tif (devp->secure_en) {\n",
    )
    replace_once(
        vdin / "vdin_canvas.c",
        "\t\tif (devp->secure_en && devp->mem_protected) {\n"
        "\t\t\ttee_unprotect_mem(devp->secure_handle);\n"
        "\t\t\tdevp->mem_protected = 0;\n"
        "\t\t}\n",
        "\t\tif (devp->secure_en && devp->mem_protected) {\n"
        "\t\t\ttee_unprotect_mem(devp->secure_handle);\n"
        "\t\t\tdevp->mem_protected = 0;\n"
        "\t\t}\n"
        "\t\tif (devp->index == 0 && !devp->nac_ext_pool)\n"
        "\t\t\tdevp->secure_en = false;\n",
    )
    replace_once(
        vdin / "vdin_drv.c",
        "\tisr_log(devp->vfp);\n\tdevp->irq_cnt++;\n",
        "\t{ extern void nac_vpp_on_vdin0_vsync(void); "
        "if (devp->index == 0 && !devp->nac_ext_pool) nac_vpp_on_vdin0_vsync(); }\n"
        "\tisr_log(devp->vfp);\n\tdevp->irq_cnt++;\n",
    )
    replace_once(
        vdin / "vdin_drv.c",
        "\tvdin_dolby_addr_release(devp, devp->vfp->size);\n",
        "\tvdin_dolby_addr_release(devp, devp->vfp->size);\n"
        "\tif (IS_HDMI_SRC(devp->parm.port) && devp->frontend &&\n"
        "\t    devp->frontend->sm_ops && devp->frontend->sm_ops->hdmi_dv_config)\n"
        "\t\tdevp->frontend->sm_ops->hdmi_dv_config(false, devp->frontend,\n"
        "\t\t\t\t\t\t       devp->port_type);\n"
        "\tif (devp->index == 0 && !devp->nac_ext_pool) {\n"
        "\t\tdevp->dv.dv_flag = 0;\n"
        "\t\tdevp->dv.low_latency = 0;\n"
        "\t\tdevp->prop.dolby_vision = 0;\n"
        "\t\tdevp->prop.low_latency = 0;\n"
        "\t}\n",
    )

    # 7. hdmitx21: export downstream HDCP auth telemetry & prevent spurious encryption when upstream is unencrypted
    replace_once(
        hdmitx21 / "hdmi_tx_hdcp.c",
        "void hdmitx21_enable_hdcp(struct hdmitx_dev *hdev)\n{\n",
        "extern bool nac_hdmirx_hdcp_active(void);\n"
        "void hdmitx21_enable_hdcp(struct hdmitx_dev *hdev)\n{\n"
        "\tif (hdev && hdev->tx_hw.base.hdcp_repeater_en &&\n"
        "\t    hdev->lstore == 0 && !nac_hdmirx_hdcp_active())\n"
        "\t\treturn;\n",
    )
    replace_once(
        hdmitx21 / "hdmi_tx_hdcp.c",
        "\t\tif (hdmitx21_get_hdcp_mode() == 0) {\n"
        "\t\t\tpr_hdcp_info(L_1, \"%s, exit hdmirx, need to enable hdcp\\n\", __func__);\n"
        "\t\t\thdmitx21_enable_hdcp(hdev);\n"
        "\t\t\tmutex_unlock(&stream_type_mutex);\n"
        "\t\t\tmutex_unlock(&hdev->tx_comm.hdmimode_mutex);\n"
        "\t\t\treturn;\n"
        "\t\t}\n",
        "\t\tif (hdev->tx_hw.base.hdcp_repeater_en && !nac_hdmirx_hdcp_active()) {\n"
        "\t\t\tif (hdmitx21_get_hdcp_mode() != 0)\n"
        "\t\t\t\thdmitx21_disable_hdcp(hdev);\n"
        "\t\t\tmutex_unlock(&stream_type_mutex);\n"
        "\t\t\tmutex_unlock(&hdev->tx_comm.hdmimode_mutex);\n"
        "\t\t\treturn;\n"
        "\t\t}\n"
        "\t\tif (hdmitx21_get_hdcp_mode() == 0) {\n"
        "\t\t\tpr_hdcp_info(L_1, \"%s, exit hdmirx, need to enable hdcp\\n\", __func__);\n"
        "\t\t\thdmitx21_enable_hdcp(hdev);\n"
        "\t\t\tmutex_unlock(&stream_type_mutex);\n"
        "\t\t\tmutex_unlock(&hdev->tx_comm.hdmimode_mutex);\n"
        "\t\t\treturn;\n"
        "\t\t}\n",
    )
    replace_once(
        hdmitx21 / "hdmi_tx_hdcp.c",
        "u8 hdmitx_reauth_request(u8 hdcp_version)\n{\n",
        "extern void nac_hdmirx_rpt_on_reauth_req(u8 hdcp_version);\n"
        "static u32 nac_tx_reauth_cnt;\n"
        "u8 hdmitx_reauth_request(u8 hdcp_version)\n{\n",
    )
    replace_once(
        hdmitx21 / "hdmi_tx_hdcp.c",
        "\tp_hdcp->rx_update_flag = hdcp_version;\n",
        "\tnac_tx_reauth_cnt++;\n"
        "\tnac_hdmirx_rpt_on_reauth_req(hdcp_version);\n"
        "\tp_hdcp->rx_update_flag = hdcp_version;\n",
    )
    replace_once(
        hdmitx21 / "hdmi_tx_hdcp.c",
        "EXPORT_SYMBOL(hdmitx_reauth_request);\n",
        "EXPORT_SYMBOL(hdmitx_reauth_request);\n\n"
        "void nac_hdmitx_get_hdcp_diag(u8 *tx_ver, u8 *tx_auth, u8 *rpt_rdy, u8 *tx_lstore, u32 *reauth_cnt)\n"
        "{\n"
        "\t*tx_lstore = (get_hdcp1_lstore() ? 1 : 0) | (get_hdcp2_lstore() ? 2 : 0);\n"
        "\tif (!p_hdcp) {\n"
        "\t\t*tx_ver = 0; *tx_auth = 0; *rpt_rdy = 0; *reauth_cnt = nac_tx_reauth_cnt;\n"
        "\t\treturn;\n"
        "\t}\n"
        "\t*tx_auth = (p_hdcp->ds_auth && p_hdcp->encryption_enabled) ? 1 : 0;\n"
        "\tif (p_hdcp->hdcp_type == HDCP_VER_HDCP2X)\n"
        "\t\t*tx_ver = 22;\n"
        "\telse if (p_hdcp->hdcp_type == HDCP_VER_HDCP1X)\n"
        "\t\t*tx_ver = 14;\n"
        "\telse\n"
        "\t\t*tx_ver = 0;\n"
        "\t*rpt_rdy = p_hdcp->rpt_ready ? 1 : 0;\n"
        "\t*reauth_cnt = nac_tx_reauth_cnt;\n"
        "}\n"
        "EXPORT_SYMBOL(nac_hdmitx_get_hdcp_diag);\n\n"
        "bool nac_hdmitx21_is_rgb(void)\n"
        "{\n"
        "\tstruct hdmitx_dev *hdev = get_hdmitx21_device();\n\n"
        "\treturn hdev &&\n"
        "\t       hdev->tx_comm.fmt_para.cs == HDMI_COLORSPACE_RGB &&\n"
        "\t       hdev->tx_comm.hdmi_current_eotf_type != EOTF_T_DOLBYVISION;\n"
        "}\n"
        "EXPORT_SYMBOL(nac_hdmitx21_is_rgb);\n\n"
        "bool nac_hdmitx21_is_hdr_or_dv(void)\n"
        "{\n"
        "\tstruct hdmitx_dev *hdev = get_hdmitx21_device();\n"
        "\tenum eotf_type et;\n\n"
        "\tif (!hdev)\n"
        "\t\treturn false;\n"
        "\tet = hdev->tx_comm.hdmi_current_eotf_type;\n"
        "\treturn et == EOTF_T_DOLBYVISION ||\n"
        "\t       et == EOTF_T_LL_MODE ||\n"
        "\t       et == EOTF_T_DV_AHEAD ||\n"
        "\t       et == EOTF_T_HDR10;\n"
        "}\n"
        "EXPORT_SYMBOL(nac_hdmitx21_is_hdr_or_dv);\n",
    )
    replace_once(
        hdmitx21 / "hdmi_tx_main.c",
        "static void hdmitx_up_hdcp_timeout_handler(struct work_struct *work)\n{\n"
        "\tstruct hdmitx_dev *hdev = container_of((struct delayed_work *)work,\n"
        "\t\tstruct hdmitx_dev, work_up_hdcp_timeout);\n\n"
        "\tif (hdcp_need_control_by_upstream(hdev)) {\n",
        "extern bool nac_hdmirx_hdcp_active(void);\n"
        "static void hdmitx_up_hdcp_timeout_handler(struct work_struct *work)\n{\n"
        "\tstruct hdmitx_dev *hdev = container_of((struct delayed_work *)work,\n"
        "\t\tstruct hdmitx_dev, work_up_hdcp_timeout);\n\n"
        "\tif (hdev->tx_hw.base.hdcp_repeater_en && !nac_hdmirx_hdcp_active()) {\n"
        "\t\tmutex_lock(&hdev->tx_comm.hdmimode_mutex);\n"
        "\t\tif (hdev->tx_comm.ready && hdev->tx_comm.hpd_state)\n"
        "\t\t\thdmitx_hw_cntl_misc(&hdev->tx_hw.base, MISC_AVMUTE_OP, CLR_AVMUTE);\n"
        "\t\tif (hdmitx21_get_hdcp_mode() != 0)\n"
        "\t\t\thdmitx21_disable_hdcp(hdev);\n"
        "\t\tmutex_unlock(&hdev->tx_comm.hdmimode_mutex);\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tif (hdcp_need_control_by_upstream(hdev)) {\n",
    )
    replace_once(
        hdmitx21 / "hdmi_tx_main.c",
        "\t\t\tif (hdcp_need_control_by_upstream(hdev)) {\n",
        "\t\t\tif (hdcp_need_control_by_upstream(hdev) ||\n"
        "\t\t\t    (hdev->tx_hw.base.hdcp_repeater_en && !nac_hdmirx_hdcp_active())) {\n",
    )

    # 8. hdmirx: T7 BL31 key init, AVR HDCP 2.2 repeater race fixes, preserve NAC custom EDID, and nac_hdcp_diag
    replace_once(
        hdmirx / "hdmi_rx_repeater.c",
        "\tcase HDMITX_PLUG:\n"
        "\t\tif (wait_event_interruptible_timeout(tx_wait_queue, !rx_info.suspend_flag,\n"
        "\t\t\tmsecs_to_jiffies(1000)) <= 0) {\n"
        "\t\t\tret = NOTIFY_STOP;\n"
        "\t\t\tbreak;\n"
        "\t\t}\n"
        "\t\tif (log_level & EDID_LOG)\n"
        "\t\t\trx_pr(\"%s, HDMITX_PLUG\\n\", __func__);\n"
        "\t\tif (p) {\n"
        "\t\t\trx_pr(\"update EDID from HDMITX\\n\");\n"
        "\t\t\trx_update_tx_edid_with_audio_block(p, rx_audio_block);\n"
        "\t\t}\n"
        "\t\trx_irq_en(false, rx_info.main_port);\n"
        "\t\trx_set_cur_hpd(0, 4, rx_info.main_port);\n"
        "\t\tif (!rx_info.main_port_open)\n"
        "\t\t\tport_hpd_rst_flag = 7;\n"
        "\t\t//if (hdmirx_repeat_support())\n"
        "\t\trx[rx_info.main_port].hdcp.repeat = true;\n"
        "\t\tfsm_restart(rx_info.main_port);\n"
        "\t\tret = NOTIFY_OK;\n"
        "\t\tbreak;\n"
        "\tcase HDMITX_UNPLUG:\n"
        "\t\tif (log_level & EDID_LOG)\n"
        "\t\t\trx_pr(\"%s, HDMITX_UNPLUG, recover primary EDID\\n\",\n"
        "\t\t\t      __func__);\n"
        "\t\trx[rx_info.main_port].hdcp.repeat = false;\n"
        "\t\tif (rpt_only_mode == 1) {\n"
        "\t\t\trx_force_hpd_rxsense_cfg(0);\n"
        "\t\t} else {\n"
        "\t\t\trx_update_tx_edid_with_audio_block(NULL, NULL);\n"
        "\t\t\thdmi_rx_top_edid_update();\n"
        "\t\t\thdcp_init_t7(rx_info.main_port);\n"
        "\t\t}\n"
        "\t\t//rx_irq_en(false, rx_info.main_port);\n"
        "\t\t//rx_set_cur_hpd(0, 4);\n"
        "\t\t//fsm_restart();\n"
        "\t\tret = NOTIFY_OK;\n"
        "\t\tbreak;\n"
        "\tcase HDMITX_HDR_PRIORITY:\n"
        "\t\ttx_hdr_priority = *((u32 *)p);\n"
        "\t\tif (log_level & EDID_LOG)\n"
        "\t\t\trx_pr(\"tx_hdr_priority = %d\\n\", tx_hdr_priority);\n"
        "\t\trx_irq_en(false, rx_info.main_port);\n"
        "\t\trx_set_cur_hpd(0, 4, rx_info.main_port);\n"
        "\t\tif (!rx_info.main_port_open)\n"
        "\t\t\tport_hpd_rst_flag = 7;\n"
        "\t\tfsm_restart(rx_info.main_port);\n"
        "\t\tret = NOTIFY_OK;\n"
        "\t\tbreak;\n",
        "\tcase HDMITX_PLUG:\n"
        "\t\t/* Preserve NAC userspace-synthesized EDID; enable HDCP repeater flag only. */\n"
        "\t\trx[rx_info.main_port].hdcp.repeat = true;\n"
        "\t\tret = NOTIFY_OK;\n"
        "\t\tbreak;\n"
        "\tcase HDMITX_UNPLUG:\n"
        "\t\trx[rx_info.main_port].hdcp.repeat = false;\n"
        "\t\tret = NOTIFY_OK;\n"
        "\t\tbreak;\n"
        "\tcase HDMITX_HDR_PRIORITY:\n"
        "\t\tif (p)\n"
        "\t\t\ttx_hdr_priority = *((u32 *)p);\n"
        "\t\tret = NOTIFY_OK;\n"
        "\t\tbreak;\n",
    )

    replace_once(
        hdmirx / "hdmi_rx_hw.c",
        "void rx_esm_reset(int level)\n{\n"
        "\tif (rx_info.chip_id >= CHIP_ID_T7 || !hdcp22_on)\n"
        "\t\treturn;\n",
        "void rx_esm_reset(int level)\n{\n"
        "\tif (rx_info.chip_id == CHIP_ID_T7) {\n"
        "\t\tif (level == 0) {\n"
        "\t\t\textern void nac_t7_hdcp_on_sig_unready(u8 port);\n"
        "\t\t\tnac_t7_hdcp_on_sig_unready(rx_info.main_port);\n"
        "\t\t}\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tif (rx_info.chip_id >= CHIP_ID_T7 || !hdcp22_on)\n"
        "\t\treturn;\n",
    )
    replace_once(
        hdmirx / "hdmi_rx_hw_t7.c",
        "\tif ((is_rx_hdcp22key_loaded_t7() && is_rx_hdcp22key_crc0_pass()) || hdcp_22_en)\n",
        "\tif ((is_rx_hdcp22key_loaded_t7() && is_rx_hdcp22key_crc0_pass()) || hdcp_22_en || hdcp22_on)\n",
    )
    replace_once(
        hdmirx / "hdmi_rx_hw_t7.c",
        "\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0x83, port);\n"
        "\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0x80, port);\n",
        "\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0x83, port);\n"
        "\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0x80, port);\n"
        "\t/* Keep HDCP 2.2 repeater cipher in step with upstream SKE (disable RPT_EARLY_AUTH bit 4) */\n"
        "\tif (hdmirx_repeat_support())\n"
        "\t\thdmirx_wr_cor(0x1d00, hdmirx_rd_cor(0x1d00, port) & ~0x10, port);\n"
        "\t{ extern void nac_hdmirx_rpt_on_reauth_req(u8 hdcp_version); nac_hdmirx_rpt_on_reauth_req(0); }\n",
    )
    replace_once(
        hdmirx / "hdmi_rx_hw_t7.c",
        "\tif (rx[port].hdcp.topo_updated > 0) {\n"
        "\t\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0xe4, port);\n"
        "\t\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0xe0, port);\n"
        "\t}\n",
        "\t{ extern void nac_hdmirx_rpt_kick_xfer(u8 port); nac_hdmirx_rpt_kick_xfer(port); }\n",
    )
    replace_once(
        hdmirx / "hdmi_rx_hw_t7.c",
        "u8 rx_get_stream_manage_info(u8 port)\n{\n"
        "\tu8 stream_type_hi, stream_type_low, k;\n",
        "#include <linux/workqueue.h>\n"
        "#include <linux/jiffies.h>\n"
        "extern int hdcp14_on;\n"
        "extern void nac_hdmitx_get_hdcp_diag(u8 *tx_ver, u8 *tx_auth, u8 *rpt_rdy, u8 *tx_lstore, u32 *reauth_cnt);\n"
        "static int nac_rpt_last_seq_m = -1;\n"
        "static int nac_rpt_pending_ms = 1000;\n"
        "static u8 nac_rpt_pulse_port;\n"
        "static u8 nac_prev_hdcp_ver;\n"
        "static unsigned long nac_hdcp_hs_deadline;\n"
        "static u32 nac_rpt_pulses, nac_rpt_smng_reauth;\n\n"
        "static void nac_rpt_pulse_xfer(u8 port)\n"
        "{\n"
        "\tu8 c0 = hdmirx_rd_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, port) & 0xe0;\n"
        "\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, c0 | 0x04, port);\n"
        "\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, c0, port);\n"
        "\tnac_rpt_pulses++;\n"
        "}\n\n"
        "static void nac_rpt_pulse_work_fn(struct work_struct *work)\n"
        "{\n"
        "\tu8 port = nac_rpt_pulse_port;\n"
        "\tif (nac_rpt_pending_ms >= 1000)\n"
        "\t\treturn;\n"
        "\tif (hdmirx_rd_cor(0x1e0b, port) == 0x2b) {\n"
        "\t\tnac_rpt_pulse_xfer(port);\n"
        "\t\tnac_rpt_pending_ms = 1000;\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tnac_rpt_pending_ms += 10;\n"
        "\tif (nac_rpt_pending_ms < 1000)\n"
        "\t\tschedule_delayed_work((struct delayed_work *)work, msecs_to_jiffies(10));\n"
        "}\n"
        "static DECLARE_DELAYED_WORK(nac_rpt_pulse_work, nac_rpt_pulse_work_fn);\n\n"
        "void nac_hdmirx_rpt_on_reauth_req(u8 hdcp_version)\n"
        "{\n"
        "\tif (hdcp_version == UPSTREAM_INACTIVE) {\n"
        "\t\tnac_rpt_last_seq_m = -1;\n"
        "\t\tnac_rpt_pending_ms = 1000;\n"
        "\t\tnac_hdcp_hs_deadline = 0;\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tif ((hdcp_version & 0xf0) == 0) {\n"
        "\t\tu8 port = rx_info.main_port;\n"
        "\t\tnac_rpt_last_seq_m = -1;\n"
        "\t\tnac_rpt_pending_ms = 1000;\n"
        "\t\tnac_hdcp_hs_deadline = jiffies + 4 * HZ;\n"
        "\t\tif (rx_info.chip_id == CHIP_ID_T7 && hdmirx_repeat_support()) {\n"
        "\t\t\tu8 v = hdmirx_rd_cor(0x1d00, port);\n"
        "\t\t\tif (v & 0x10)\n"
        "\t\t\t\thdmirx_wr_cor(0x1d00, v & ~0x10, port);\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
        "EXPORT_SYMBOL(nac_hdmirx_rpt_on_reauth_req);\n\n"
        "void nac_hdmirx_rpt_kick_xfer(u8 port)\n"
        "{\n"
        "\tif (rx[port].hdcp.topo_updated > 0) {\n"
        "\t\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0xe4, port);\n"
        "\t\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0xe0, port);\n"
        "\t\treturn;\n"
        "\t}\n"
        "\tif (hdmirx_rd_cor(0x1e1e, port) |\n"
        "\t    hdmirx_rd_cor(0x1e1f, port) |\n"
        "\t    hdmirx_rd_cor(0x1e20, port))\n"
        "\t\treturn;\n"
        "\tif (hdmirx_rd_cor(0x1e0b, port) == 0x2b) {\n"
        "\t\tnac_rpt_pending_ms = 1000;\n"
        "\t\tnac_rpt_pulse_xfer(port);\n"
        "\t} else {\n"
        "\t\tnac_rpt_pulse_port = port;\n"
        "\t\tnac_rpt_pending_ms = 0;\n"
        "\t\tschedule_delayed_work(&nac_rpt_pulse_work, msecs_to_jiffies(10));\n"
        "\t}\n"
        "}\n\n"
        "static void nac_sync_t7_hdcp22_rx_ctrl(u8 port)\n"
        "{\n"
        "\tif (hdcp22_on && (hdmirx_rd_cor(RX_HDCP2x_CTRL_PWD_IVCRX, port) & 0x1))\n"
        "\t\treturn;\n"
        "\tif (is_rx_hdcp22key_loaded_t7() && is_rx_hdcp22key_crc0_pass()) {\n"
        "\t\thdcp22_on = 1;\n"
        "\t\tif (!(hdmirx_rd_cor(RX_HDCP2x_CTRL_PWD_IVCRX, port) & 0x1))\n"
        "\t\t\thdmirx_wr_cor(RX_HDCP2x_CTRL_PWD_IVCRX, 0x1, port);\n"
        "\t}\n"
        "}\n\n"
        "void nac_t7_hdcp_on_sig_unready(u8 port)\n"
        "{\n"
        "\tu8 data8;\n\n"
        "\tif (rx_info.chip_id != CHIP_ID_T7)\n"
        "\t\treturn;\n"
        "\tnac_rpt_last_seq_m = -1;\n"
        "\tnac_rpt_pending_ms = 1000;\n"
        "\tnac_prev_hdcp_ver = HDCP_VER_NONE;\n"
        "\tnac_hdcp_hs_deadline = 0;\n"
        "\trx[port].cur.hdcp22_state = 0;\n"
        "\trx[port].cur.hdcp14_state = 0;\n"
        "\trx[port].cur.hdcp_type = 0;\n"
        "\trx[port].hdcp.hdcp_version = HDCP_VER_NONE;\n"
        "\trx[port].hdcp.topo_updated = 0;\n"
        "\tnac_sync_t7_hdcp22_rx_ctrl(port);\n"
        "\tdata8 = (hdmirx_repeat_support() && rx[port].hdcp.repeat) ? 0x2 : 0x0;\n"
        "\thdmirx_wr_cor(CP2PAX_CTRL_0_HDCP2X_IVCRX, data8, port);\n"
        "\thdmirx_wr_cor(CP2PAX_RPT_DEPTH_HDCP2X_IVCRX, 0, port);\n"
        "\thdmirx_wr_cor(CP2PAX_RPT_DEVCNT_HDCP2X_IVCRX, 0, port);\n"
        "\thdmirx_wr_cor(CP2PAX_RPT_DETAIL_HDCP2X_IVCRX, 0, port);\n"
        "\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0x83, port);\n"
        "\thdmirx_wr_cor(CP2PAX_RX_CTRL_0_HDCP2X_IVCRX, 0x80, port);\n"
        "\thdmirx_wr_cor(RX_PWD_SRST2_PWD_IVCRX, 0x8, port);\n"
        "\thdmirx_wr_cor(RX_PWD_SRST2_PWD_IVCRX, 0x2, port);\n"
        "\tif (hdmirx_repeat_support()) {\n"
        "\t\thdmirx_wr_cor(0x1d00, hdmirx_rd_cor(0x1d00, port) & ~0x10, port);\n"
        "\t\thdmitx_reauth_request(UPSTREAM_INACTIVE);\n"
        "\t}\n"
        "}\n"
        "EXPORT_SYMBOL(nac_t7_hdcp_on_sig_unready);\n\n"
        "static bool nac_hdcp_in_handshake(u8 port, u8 st22)\n"
        "{\n"
        "\tu8 ver = rx[port].hdcp.hdcp_version;\n\n"
        "\tif (ver != nac_prev_hdcp_ver) {\n"
        "\t\tnac_prev_hdcp_ver = ver;\n"
        "\t\tif (ver != HDCP_VER_NONE)\n"
        "\t\t\tnac_hdcp_hs_deadline = jiffies + 4 * HZ;\n"
        "\t\telse\n"
        "\t\t\tnac_hdcp_hs_deadline = 0;\n"
        "\t}\n"
        "\tif (st22 > 0 && st22 < 0x2b)\n"
        "\t\treturn true;\n"
        "\tif (ver != HDCP_VER_NONE && nac_hdcp_hs_deadline &&\n"
        "\t    time_before(jiffies, nac_hdcp_hs_deadline))\n"
        "\t\treturn true;\n"
        "\treturn false;\n"
        "}\n\n"
        "bool nac_hdmirx_hdcp_active(void)\n"
        "{\n"
        "\tu8 port = rx_info.main_port;\n"
        "\tu8 st22;\n\n"
        "\tnac_sync_t7_hdcp22_rx_ctrl(port);\n"
        "\tif (rx[port].state < FSM_SIG_STABLE || !rx[port].cableclk_stb_flg)\n"
        "\t\treturn false;\n"
        "\tst22 = hdmirx_rd_cor(0x1e0b, port);\n"
        "\treturn (rx[port].cur.hdcp22_state & 2) != 0 ||\n"
        "\t       (rx[port].cur.hdcp14_state & 2) != 0 ||\n"
        "\t       nac_hdcp_in_handshake(port, st22);\n"
        "}\n"
        "EXPORT_SYMBOL(nac_hdmirx_hdcp_active);\n\n"
        "ssize_t nac_hdmirx_t7_hdcp_diag_show(char *buf)\n"
        "{\n"
        "\tu8 port = rx_info.main_port;\n"
        "\tu8 tx_ver = 0, tx_auth = 0, rpt_rdy = 0, tx_lstore = 0;\n"
        "\tu32 reauth_cnt = 0;\n"
        "\tint hdcp_sts = 0, hdcp_ver = 0, handshake = 0, allm = 0;\n"
        "\tint key14 = 0, key22 = 0;\n"
        "\tu8 st22 = 0;\n"
        "\tbool sig_locked, in_hs;\n\n"
        "\tnac_sync_t7_hdcp22_rx_ctrl(port);\n"
        "\tsig_locked = (rx[port].state >= FSM_SIG_STABLE && rx[port].cableclk_stb_flg);\n"
        "\tif (sig_locked)\n"
        "\t\tst22 = hdmirx_rd_cor(0x1e0b, port);\n"
        "\tin_hs = sig_locked && nac_hdcp_in_handshake(port, st22);\n"
        "\tnac_hdmitx_get_hdcp_diag(&tx_ver, &tx_auth, &rpt_rdy, &tx_lstore, &reauth_cnt);\n"
        "\tkey14 = hdcp14_on ? 1 : 0;\n"
        "\tkey22 = (hdcp22_on || (is_rx_hdcp22key_loaded_t7() && is_rx_hdcp22key_crc0_pass())) ? 1 : 0;\n"
        "\tif (sig_locked) {\n"
        "\t\tif (rx[port].cur.hdcp22_state & 2) {\n"
        "\t\t\thdcp_sts = 1;\n"
        "\t\t\thdcp_ver = 22;\n"
        "\t\t} else if (rx[port].cur.hdcp14_state & 2) {\n"
        "\t\t\thdcp_sts = 1;\n"
        "\t\t\thdcp_ver = 14;\n"
        "\t\t} else if (in_hs && (rx[port].hdcp.hdcp_version == HDCP_VER_14 ||\n"
        "\t\t\t\t     (rx[port].hdcp.hdcp_version != HDCP_VER_22 &&\n"
        "\t\t\t\t      rx[port].cur.hdcp14_state > 0))) {\n"
        "\t\t\thandshake = 1;\n"
        "\t\t\thdcp_ver = 14;\n"
        "\t\t} else if (in_hs) {\n"
        "\t\t\thandshake = 1;\n"
        "\t\t\thdcp_ver = 22;\n"
        "\t\t}\n"
        "\t\tallm = (rx[port].vs_info_details.hdmi_allm || rx[port].vs_info_details.dv_allm) ? 1 : 0;\n"
        "\t}\n"
        "\treturn scnprintf(buf, PAGE_SIZE,\n"
        "\t\t\"hdcp_sts=%d\\n\"\n"
        "\t\t\"hdcp_ver=%d\\n\"\n"
        "\t\t\"handshake_active=%d\\n\"\n"
        "\t\t\"allm=%d\\n\"\n"
        "\t\t\"rx_key14=%d\\n\"\n"
        "\t\t\"rx_key22=%d\\n\"\n"
        "\t\t\"tx_lstore=%u\\n\"\n"
        "\t\t\"tx_auth=%u\\n\"\n"
        "\t\t\"tx_ver=%u\\n\"\n"
        "\t\t\"rpt_ready=%u\\n\"\n"
        "\t\t\"reauth_cnt=%u\\n\"\n"
        "\t\t\"rpt_pulses=%u\\n\"\n"
        "\t\t\"rpt_smng_reauth=%u\\n\",\n"
        "\t\thdcp_sts, hdcp_ver, handshake, allm, key14, key22, tx_lstore,\n"
        "\t\ttx_auth, tx_ver, rpt_rdy, reauth_cnt, nac_rpt_pulses, nac_rpt_smng_reauth);\n"
        "}\n\n"
        "u8 rx_get_stream_manage_info(u8 port)\n{\n"
        "\tu8 stream_type_hi, stream_type_low, k;\n"
        "\tint seq_m = (int)hdmirx_rd_cor(0x1e21, port) |\n"
        "\t\t    ((int)hdmirx_rd_cor(0x1e22, port) << 8) |\n"
        "\t\t    ((int)hdmirx_rd_cor(0x1e23, port) << 16);\n"
        "\tif (nac_rpt_last_seq_m >= 0 && seq_m <= nac_rpt_last_seq_m) {\n"
        "\t\tnac_rpt_smng_reauth++;\n"
        "\t\trx_hdcp_22_sent_reauth(port);\n"
        "\t\tnac_rpt_last_seq_m = -1;\n"
        "\t} else {\n"
        "\t\tnac_rpt_last_seq_m = seq_m;\n"
        "\t}\n",
    )

    replace_once(
        hdmirx / "hdmi_rx_drv.c",
        "static DEVICE_ATTR_RO(nac_phy_diag);\nstatic DEVICE_ATTR_RW(nac_phy_bw4_eq);\n",
        "extern ssize_t nac_hdmirx_t7_hdcp_diag_show(char *buf);\n"
        "static ssize_t nac_hdcp_diag_show(struct device *dev,\n"
        "\t\t\t\t  struct device_attribute *attr, char *buf)\n"
        "{\n"
        "\tif (rx_info.chip_id != CHIP_ID_T7)\n"
        "\t\treturn scnprintf(buf, PAGE_SIZE, \"hdcp_sts=0\\nhdcp_ver=0\\n\");\n"
        "\treturn nac_hdmirx_t7_hdcp_diag_show(buf);\n"
        "}\n"
        "static DEVICE_ATTR_RO(nac_phy_diag);\n"
        "static DEVICE_ATTR_RW(nac_phy_bw4_eq);\n"
        "static DEVICE_ATTR_RO(nac_hdcp_diag);\n",
    )
    replace_once(
        hdmirx / "hdmi_rx_drv.c",
        "\tif (device_create_file(hdevp->dev, &dev_attr_nac_phy_bw4_eq) < 0)\n"
        "\t\trx_pr(\"hdmirx: fail to create nac_phy_bw4_eq file\\n\");\n",
        "\tif (device_create_file(hdevp->dev, &dev_attr_nac_phy_bw4_eq) < 0)\n"
        "\t\trx_pr(\"hdmirx: fail to create nac_phy_bw4_eq file\\n\");\n"
        "\tif (device_create_file(hdevp->dev, &dev_attr_nac_hdcp_diag) < 0)\n"
        "\t\trx_pr(\"hdmirx: fail to create nac_hdcp_diag file\\n\");\n",
    )
    replace_once(
        hdmirx / "hdmi_rx_drv.c",
        "\tdevice_remove_file(hdevp->dev, &dev_attr_nac_phy_bw4_eq);\n",
        "\tdevice_remove_file(hdevp->dev, &dev_attr_nac_hdcp_diag);\n"
        "\tdevice_remove_file(hdevp->dev, &dev_attr_nac_phy_bw4_eq);\n",
    )


if __name__ == "__main__":
    main()
