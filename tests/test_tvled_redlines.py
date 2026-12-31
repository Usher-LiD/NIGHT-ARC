#!/usr/bin/env python3
"""Phase 0 Automated Red-Line & Chain-Reaction Guard Suite for NIGHT ARC TV-Led RPU.

Enforces the 5 immutable production red lines from Candidate-08.3 / Candidate-09.0-beta
plus OpenGL ES 3.x Mali-G52 texture-completeness & sysfs-path invariants:
  1. LLDV VPP 10-bit YUV422 gates in prepare-candidate08.py remain untouched & isolated.
  2. SDR native passthrough 0-frame 3D-LUT hard bypass on DV/VSIF/HDR TRCs in nac_vpp_tmo.c.
  3. GPU ll422_carrier protection against SIG_FORCE_CHG / OSD1_HDR2_MATRIXI_EN_CTRL clobber.
  4. 4K OSD anti-green-screen protection (OSD1_HDR2_CTRL 0x38a0 bit 13 == 0; IPT limited to VD1_HDR).
  5. Output format, DCI-P3 native primaries + bt709 wire handshake, and OP-TEE secure_en=true red lines.
  6. Mali-G52 OpenGL ES 3.2 invariant: GL_RGBA32F (0x8814) 3D volume texture MUST NEVER use GL_LINEAR (0x2601)
     without GL_NEAREST (0x2600), and dolby_vision_enable sysfs path must use aml_media.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import subprocess
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = REPO_ROOT / "src" / "runtime"
CE_DIR = REPO_ROOT / "src" / "ce"
sys.path.insert(0, str(RUNTIME_DIR))

import nac_output_format as nof  # noqa: E402


class TestTvLedRedLines(unittest.TestCase):
    def test_redline_1_lldv_vpp_gates_preserved(self):
        prep = (CE_DIR / "prepare-candidate08.py").read_text(encoding="utf-8")
        # Original LLDV VPP low_latency gates must remain intact and strictly gated on low_latency
        self.assertIn(
            r'devp->dv.dv_flag && devp->dv.low_latency &&\n"'
            "\n"
            r'        "\t    nac_vpp_lldv_dtm_enabled()',
            prep,
            "LLDV low_latency VPP gate in prepare-candidate08.py was altered!",
        )
        self.assertGreaterEqual(
            prep.count("devp->dv.dv_flag && devp->dv.low_latency"),
            3,
            "All 3 LLDV VPP hooks (is_dolby_signal_in, is_need_tunnel, set_drm_data) must remain intact!",
        )

    def test_redline_2_sdr_passthrough_frame0_hdr_dv_bypass(self):
        vpp_c = (CE_DIR / "nac_vpp_tmo.c").read_text(encoding="utf-8")
        self.assertIn("if (vf && (vf->dv_input || vf->vsif.size > 0))", vpp_c)
        self.assertIn("if (trc == 16u || trc == 18u || trc == 0x30u)", vpp_c)
        self.assertIn("if (nac_hdmitx21_is_hdr_or_dv())", vpp_c)

    def test_redline_3_ll422_carrier_no_sig_force_chg(self):
        vpp_c = (CE_DIR / "nac_vpp_tmo.c").read_text(encoding="utf-8")
        self.assertIn("if (policy_changed && !READ_ONCE(nac_cfg.ll422_carrier)", vpp_c)
        self.assertIn("if (READ_ONCE(nac_cfg.ll422_carrier))\n\t\treturn -1;", vpp_c)

    def test_redline_4_osd1_hdr2_green_screen_guard(self):
        prep = (CE_DIR / "prepare-candidate08.py").read_text(encoding="utf-8")
        vpp_c = (CE_DIR / "nac_vpp_tmo.c").read_text(encoding="utf-8")
        self.assertIn("module_sel == OSD1_HDR", prep)
        self.assertIn("nac_vpp_ll422_carrier_active()", prep)
        # Ensure nac_vpp_tmo.c never writes bit 13 = 1 to OSD1_HDR2_CTRL (0x38a0)
        self.assertNotRegex(
            vpp_c,
            r"WRITE_VPP_REG[^\n]*(?:OSD1_HDR2_CTRL|0x38a0)[^\n]*,\s*1\s*,\s*13",
            "Forbidden write enabling OSD1_HDR2_CTRL (0x38a0) bit 13!",
        )
        # Any HDR_IN_MTX / MATRIXI programming in nac_vpp_tmo.c must target VD1, never OSD1
        self.assertNotIn("OSD1_HDR2_MATRIXI_COEF", vpp_c)

    def test_redline_5_secure_en_and_output_format_matrix(self):
        prep = (CE_DIR / "prepare-candidate08.py").read_text(encoding="utf-8")
        self.assertIn(
            r'if (devp->index == 0 && !devp->nac_ext_pool && !devp->set_canvas_manual)\n"'
            "\n"
            r'        "\t\t\tdevp->secure_en = true;',
            prep,
            "OP-TEE TVP secure_en = true red line for VFM vdin0 was modified!",
        )

        # Snapshot matrix over negotiate_passthrough_format, negotiate_mapped_format, resolve_sdr_gamut
        dc_all = "420,10bit\n420,8bit\n444,12bit\n444,10bit\n444,8bit\n422,12bit\nrgb,12bit\nrgb,10bit\nrgb,8bit\n"
        sink_proj = {
            "max_tmds_clock_mhz": 600.0,
            "bit_depths": {8, 10, 12},
            "capabilities": {"PQ", "BT.2020", "Deep Color 30", "Deep Color 36"},
            "color_spaces": {"rgb": True, "y444": True, "y422": True, "y420": True},
            "gamuts": {"bt2020_ycc": True, "bt2020_rgb": True, "dci_p3": False},
            "hdr": {"pq": True, "hlg": True, "hdr10plus": False, "dv": False, "dv_422_12bit": False},
        }
        # 1) DCI-P3 native primaries MUST keep wire_primaries == "bt709" (never forced BT.2020 container)
        for cs in ("rgb", "y444", "y422"):
            g_mode, w_prim = nof.resolve_sdr_gamut(sink_proj, cs, "dci_p3")
            self.assertEqual((g_mode, w_prim), ("dci_p3", "bt709"))
        self.assertEqual(nof.resolve_sdr_gamut(sink_proj, "y444", "bt709"), ("bt709", "bt709"))
        self.assertEqual(nof.resolve_sdr_gamut(sink_proj, "y444", "bt2020"), ("bt2020", "bt2020"))
        self.assertEqual(nof.resolve_sdr_gamut(sink_proj, "y444", "auto"), ("bt2020", "bt2020"))

        # 2) Mapped format negotiation: LLDV/DV 4K24 -> wire12 (y422 12-bit); 4K24 HDR10 -> y444 10-bit; 4K60 -> y422 12-bit
        m_dv_24 = nof.negotiate_mapped_format(
            sink_proj, dc_all, 3840, 2160, 23.976, is_lldv=True, lldv_depth_pref="auto", sdr_gamut_pref="dci_p3"
        )
        self.assertEqual((m_dv_24.color_space, m_dv_24.bit_depth, m_dv_24.wire12, m_dv_24.gamut_mode, m_dv_24.wire_primaries),
                         ("y422", 12, True, "dci_p3", "bt709"))

        m_dv_10 = nof.negotiate_mapped_format(
            sink_proj, dc_all, 3840, 2160, 23.976, is_lldv=True, lldv_depth_pref="10", sdr_gamut_pref="auto"
        )
        self.assertEqual((m_dv_10.color_space, m_dv_10.bit_depth, m_dv_10.wire12, m_dv_10.wire_primaries),
                         ("y444", 10, False, "bt2020"))

        m_hdr_60 = nof.negotiate_mapped_format(
            sink_proj, dc_all, 3840, 2160, 59.94, is_lldv=False, sdr_gamut_pref="bt709"
        )
        self.assertEqual((m_hdr_60.color_space, m_hdr_60.bit_depth, m_hdr_60.wire_primaries),
                         ("y422", 12, "bt709"))

        # 3) Passthrough format negotiation snapshots (TV-Led, LLDV, SDR 8b, HDR10 24p/60p, 420 60p)
        p_tvled = nof.negotiate_passthrough_format(
            {"Color Space": "0-RGB", "Color Depth": "8", "Dolby Vision": "1", "hdmi_hdr_status": "DolbyVision-Std"},
            sink_proj, dc_all, 3840, 2160, 24.0,
        )
        self.assertEqual((p_tvled.color_space, p_tvled.bit_depth, p_tvled.tunnel), ("rgb", 8, "tv-led"))

        p_lldv = nof.negotiate_passthrough_format(
            {"Color Space": "1-YUV422", "Color Depth": "8", "Dolby Vision": "2", "hdmi_hdr_status": "DolbyVision-Lowlatency"},
            sink_proj, dc_all, 3840, 2160, 24.0,
        )
        self.assertEqual((p_lldv.color_space, p_lldv.bit_depth, p_lldv.tunnel), ("y422", 12, "lldv-native"))

        p_sdr24 = nof.negotiate_passthrough_format(
            {"Color Space": "1-YUV422", "Color Depth": "8", "HDR EOTF": "SDR"},
            sink_proj, dc_all, 3840, 2160, 24.0,
        )
        self.assertEqual((p_sdr24.color_space, p_sdr24.bit_depth), ("y444", 8))

        p_hdr24 = nof.negotiate_passthrough_format(
            {"Color Space": "1-YUV422", "Color Depth": "8", "HDR EOTF": "SMPTE_ST_2048"},
            sink_proj, dc_all, 3840, 2160, 24.0,
        )
        self.assertEqual((p_hdr24.color_space, p_hdr24.bit_depth), ("y444", 10))

        p_hdr60_422 = nof.negotiate_passthrough_format(
            {"Color Space": "1-YUV422", "Color Depth": "8", "HDR EOTF": "SMPTE_ST_2048"},
            sink_proj, dc_all, 3840, 2160, 60.0,
        )
        self.assertEqual((p_hdr60_422.color_space, p_hdr60_422.bit_depth), ("y422", 12))

        p_420_60 = nof.negotiate_passthrough_format(
            {"Color Space": "3-YUV420", "Color Depth": "10", "HDR EOTF": "SMPTE_ST_2048"},
            sink_proj, dc_all, 3840, 2160, 60.0,
        )
        self.assertEqual((p_420_60.color_space, p_420_60.bit_depth), ("y420", 10))

    def test_redline_6_gles_rgba32f_and_sysfs_invariants(self):
        # Never reference non-existent /sys/module/amdolby_vision/parameters/dolby_vision_enable
        for path in list(CE_DIR.rglob("*.c")) + list(CE_DIR.rglob("*.inc")) + list(CE_DIR.rglob("*.py")) + list(RUNTIME_DIR.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            self.assertNotIn(
                "/sys/module/amdolby_vision/parameters/dolby_vision_enable",
                text,
                f"Wrong sysfs path in {path} (must be /sys/module/aml_media/parameters/dolby_vision_enable)",
            )

        # Ensure foreground-reader.py never allocates a 3D texture as 0x8814 (GL_RGBA32F) with unconditional 0x2601 (GL_LINEAR)
        fr = (RUNTIME_DIR / "foreground-reader.py").read_text(encoding="utf-8")
        self.assertNotIn(
            "glTexStorage3D',None,[u,i,u,i,i,i])(target,1,0x8814,volume_side,volume_side,volume_side)\n"
            "            for key in (GL_TEXTURE_MIN_FILTER,GL_TEXTURE_MAG_FILTER):\n"
            "                param(target,key,0x2601)",
            fr,
            "GL_RGBA32F (0x8814) 3D volume texture with GL_LINEAR (0x2601) causes black screen on Mali-G52!",
        )

    def test_redline_7_multires_deepcolor_dv_tunnel_and_hotfix_invariants(self):
        prep = (CE_DIR / "prepare-candidate08.py").read_text(encoding="utf-8")
        # 1) 1080p/2K/4K 8/10/12-bit DV tunnel must force VDIN_COLOR_DEEPS_8BIT when vdin_is_dolby_signal_in && convert_to_444
        self.assertIn(
            "if (vdin_is_dolby_signal_in(devp) &&\\n\"\n"
            "        \"\\t\\t    vdin_is_convert_to_444(devp->format_convert)) {\\n\"\n"
            "        \"\\t\\t\\tbit_dep = VDIN_COLOR_DEEPS_8BIT;",
            prep,
        )
        # 2) tv-led.inc tv_led_wanted must accept RGB and YUV444 across 8/10/12-bit containers (no ping-pong loop on DV TVs)
        tvled_inc = (CE_DIR / "appliance" / "tv-led.inc").read_text(encoding="utf-8")
        self.assertIn("!rx->rx_yuv422 && (rx->rx_rgb || rx->rx_cs == 0 || rx->rx_cs == 2)", tvled_inc)
        self.assertNotIn("rx->rx_rgb && rx->depth == 8", tvled_inc)
        # 3) mapper.c must keep avg_pq_y = 0.0f on pl_color_space (no dt_exposure double-dimming) and bump dv_generation
        mapper_c = (REPO_ROOT / "src" / "gpu" / "placebo" / "mapper.c").read_text(encoding="utf-8")
        self.assertIn("m->src.color.hdr.avg_pq_y = 0.0f;", mapper_c)
        self.assertIn("m->src.color.hdr.max_fall = (float)((m->dv_generation & 0x7ffffu) + 1u);", mapper_c)
        # 4) nac_vpp_tmo.c must preserve rl->ipt_in_q10 L2/L8 sat_gain trims when rl->shot_hash == hw_shot
        vpp_c = (CE_DIR / "nac_vpp_tmo.c").read_text(encoding="utf-8")
        self.assertIn("bool live_matches_hw = !have_hw || (rl->shot_hash == hw_shot);", vpp_c)

    def test_redline_8_cross_module_audit_fixes(self):
        # 1) v13d1_tx_ready must allow HDR10 (hdr10_peak) + SDR and BT.709 + BT.2020 when tvled_vpp is active
        cap_py = (CE_DIR / "appliance" / "prepare-capture-trial.py").read_text(encoding="utf-8")
        self.assertIn('(tvled_vpp && (strstr(b,"SDR") || strstr(b,"HDR10")))', cap_py)
        self.assertIn('(tvled_vpp && (strstr(b,"BT.709") || strstr(b,"BT.2020")))', cap_py)
        self.assertIn('if((lldv || tvled_vpp) && unknown_color){', cap_py)

        # 2) vdin_set_drm_data & vdin_set_top must gate VPP TV-Led on atomic provider latch nac_vdin0_tvled_vpp_active()
        prep = (CE_DIR / "prepare-candidate08.py").read_text(encoding="utf-8")
        self.assertIn("EXPORT_SYMBOL(nac_vdin0_tvled_vpp_active);", prep)
        self.assertIn("(devp->nac_ext_pool || nac_vdin0_tvled_vpp_active())", prep)
        self.assertIn("devp->dv.dv_flag && !devp->dv.low_latency &&\\n\"\n        \"\\t    nac_vdin0_tvled_vpp_active()", prep)

        # 3) night_arc_reset & night_arc_set_source must preserve RPU metadata when rpu_active, and arm must clear last_applied_rpu_input
        mapper_c = (REPO_ROOT / "src" / "gpu" / "placebo" / "mapper.c").read_text(encoding="utf-8")
        self.assertIn("if (m->rpu_active)\n        nac_refresh_rpu_mapper_state(m);\n    else if (m->detector)", mapper_c)
        pres_py = (RUNTIME_DIR / "player" / "nac-ll422-present.py").read_text(encoding="utf-8")
        self.assertIn("m.reset(m.ctx)\n                            m.scene_key=None\n                            last_applied_rpu_input=None", pres_py)

        # 4) prepare-controller.py bluray_compat must cover DolbyVision (TV-LED & LLDV) on non-4K sinks
        ctrl_py = (CE_DIR / "appliance" / "prepare-controller.py").read_text(encoding="utf-8")
        self.assertIn('!strncmp(hdr, "DolbyVision", 11)', ctrl_py)
        self.assertIn('!strcmp(req.eotf, "SMPTE_ST_2048") || !strcmp(req.eotf, "HLG") || is_dv_hdr', ctrl_py)

        # 5) settings.py fallback must include "VPP RPU 映射" and field_log.py must capture RPU telemetry & new settings
        settings_py = (RUNTIME_DIR / "settings.py").read_text(encoding="utf-8")
        self.assertIn('display_route() in ("VPP 映射", "VPP RPU 映射")', settings_py)
        field_py = (RUNTIME_DIR / "field_log.py").read_text(encoding="utf-8")
        for key in ("nac_rpu_status", "rpu_live", "dvfix_active", "dv_rpu_mode", "dv_trims", "default_mapping", "lut3d_enabled"):
            self.assertIn(key, field_py)

    def test_redline_9_wifi_boot_warm_reboot_sdio_recovery(self):
        import wifi_boot

        # Scenario A: Already connected at boot -> zero scans, zero resets
        now = [0.0]
        cmds = []

        def fake_sleep(dt):
            now[0] += dt

        def call_ready(*args):
            if args == ("state",):
                return "  State = online\n  OfflineMode = False\n"
            if args == ("services",):
                return "*AO Wi-Fi 6  wifi_9459151ca4f0_57692d46692036_managed_psk\n"
            if args == ("services", "wifi_9459151ca4f0_57692d46692036_managed_psk"):
                return "  State = online\n  Favorite = True\n  AutoConnect = True\n  IPv4 = [ Method=dhcp, Address=192.168.32.88 ]\n"
            return ""

        res_a = wifi_boot.recover(
            call=call_ready, clock=lambda: now[0], sleep=fake_sleep,
            exec_cmd=lambda a, timeout=10: cmds.append(a) or "",
            has_saved_wifi=lambda: True, wlan_present=lambda: True, driver_name="mt7921s",
        )
        self.assertEqual(res_a, ("wifi-ready", 0, 0, 0))
        self.assertEqual(cmds, [])

        # Scenario B: Warm reboot mt7921s SDIO wedge (0 networks visible until wifi_dummy + mt7921s hardware reset)
        now[0] = 0.0
        hw_unwedged = [False]
        connected = [False]
        exec_log = []

        def fake_exec(argv, timeout=10):
            exec_log.append(tuple(argv))
            if tuple(argv) == ("modprobe", "mt7921s") and ("modprobe", "wifi_dummy") in exec_log:
                hw_unwedged[0] = True
            return ""

        def call_wedged(*args):
            if args == ("state",):
                return "  State = idle\n  OfflineMode = False\n"
            if args == ("technologies",):
                return "/net/connman/technology/wifi\n  Name = WiFi\n  Powered = True\n"
            if args == ("services",):
                if not hw_unwedged[0]:
                    return ""  # Exact symptom of boot 15767566: 0 SSIDs scanned!
                return "*A  Wi-Fi 6  wifi_9459151ca4f0_57692d46692036_managed_psk\n"
            if args == ("services", "wifi_9459151ca4f0_57692d46692036_managed_psk"):
                if connected[0]:
                    return "  State = ready\n  Favorite = True\n  AutoConnect = True\n  IPv4 = [ Method=dhcp, Address=192.168.32.88 ]\n"
                return "  State = idle\n  Favorite = True\n  AutoConnect = True\n  IPv4 = [ ]\n"
            if args == ("connect", "wifi_9459151ca4f0_57692d46692036_managed_psk"):
                connected[0] = True
                return "Connected\n"
            return ""

        reason, attempts, scans, resets = wifi_boot.recover(
            call=call_wedged, clock=lambda: now[0], sleep=fake_sleep,
            exec_cmd=fake_exec, has_saved_wifi=lambda: True,
            wlan_present=lambda: True, driver_name="mt7921s",
        )
        self.assertEqual(reason, "wifi-ready")
        self.assertEqual(attempts, 1)
        self.assertEqual(resets, 2)  # Stage 1 soft-cycle + Stage 2 SDIO hardware reset
        self.assertIn(("modprobe", "-r", "mt7921s"), exec_log)
        self.assertIn(("modprobe", "wifi_dummy"), exec_log)
        self.assertIn(("modprobe", "mt7921s"), exec_log)

        # Scenario C: Box with NO saved Wi-Fi profile never triggers SDIO hardware reset
        now[0] = 0.0
        exec_log.clear()
        reason_c, _, _, resets_c = wifi_boot.recover(
            call=lambda *a: ("  OfflineMode = False\n" if a == ("state",) else
                             "/net/connman/technology/wifi\n  Powered = True\n" if a == ("technologies",) else ""),
            clock=lambda: now[0], sleep=fake_sleep, exec_cmd=fake_exec,
            has_saved_wifi=lambda: False, wlan_present=lambda: True, driver_name="mt7921s",
        )
        self.assertEqual(resets_c, 0)
        self.assertEqual(exec_log, [])

    def test_redline_10_no_ifdef_on_kernel_enums_and_tvled_rgb_admission(self):
        # TVIN_* and VDIN_FORMAT_CONVERT_* are C enum identifiers in Linux tvin.h / vdin_ctl.h,
        # NEVER preprocessor macros; testing them with #ifdef silently compiles to 0!
        forbidden = re.compile(r"#\s*(?:if|ifdef|ifndef)\b[^\n]*\b(?:TVIN_|VDIN_FORMAT_CONVERT_)")
        for path in list(CE_DIR.rglob("*.c")) + list(CE_DIR.rglob("*.h")) + list(CE_DIR.rglob("*.inc")) + list(CE_DIR.rglob("*.py")) + list(CE_DIR.rglob("*.patch")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            self.assertIsNone(
                forbidden.search(text),
                f"Forbidden #ifdef on C enum identifier in {path}!",
            )
        prep = (CE_DIR / "prepare-candidate08.py").read_text(encoding="utf-8")
        self.assertNotIn("#ifdef TVIN_RGB444", prep)
        self.assertNotIn("#ifdef VDIN_FORMAT_CONVERT_RGB_RGB", prep)
        self.assertNotIn("#ifdef VIDTYPE_RGB_444", prep)
        self.assertIn("bool is_tvled = !d->dv.low_latency && !d->prop.low_latency &&", prep)
        # All user-facing UI/OSD/Web Console/i18n strings must use uppercase "TV-LED", never "TV-Led"
        for ui_rel in (
            "settings.py",
            "overlay.py",
            "ui-english.json",
            "lan-console/console-live.html",
            "lan-console/console-live.js",
            "lan-console/console-server.py",
        ):
            ui_txt = (RUNTIME_DIR / ui_rel).read_text(encoding="utf-8")
            self.assertNotIn("TV-Led", ui_txt, f"Mixed-case 'TV-Led' found in {ui_rel}; must be 'TV-LED'!")
        self.assertEqual(
            (RUNTIME_DIR / "backend.py").read_text(encoding="utf-8").count('"TV-Led'),
            0,
            "Mixed-case 'TV-Led' string literal found in backend.py; must be 'TV-LED'!",
        )
        # decode_rpu_input_node MUST specify .output_w and .output_h so libplacebo get_fbo()
        # never asserts 'w && h' when a 3D-LUT (.cube) intermediate FBO flush occurs!
        mapper_c = (REPO_ROOT / "src" / "gpu" / "placebo" / "mapper.c").read_text(encoding="utf-8")
        self.assertIn(".output_w = ow,\n        .output_h = oh,", mapper_c)

    def test_redline_11_gpu_to_vpp_handoff_never_aborts_claimed_vdin0_slot(self):
        # SIGTERM during GPU -> VPP hot-switch MUST NEVER raise an asynchronous SystemExit
        # mid-frame between CLAIM and RELEASE (which leaves slot->claimed=true, arc_gpu=0,
        # retired=0, quarantining vdin0 external pool until reboot and causing VPP start_dec
        # HOLD screen-flicker loops!).
        present_txt = (RUNTIME_DIR / "player" / "nac-ll422-present.py").read_text(encoding="utf-8")
        self.assertNotIn("raise SystemExit(128 + signum)", present_txt)
        self.assertIn("STOP_REQUESTED[0] = True", present_txt)
        self.assertIn("NAC_LL422_EMERGENCY_RELEASE_ERR", present_txt)
        self.assertIn("if not released:", present_txt)

        fg_txt = (RUNTIME_DIR / "foreground.py").read_text(encoding="utf-8")
        self.assertIn("proc.wait(timeout=0.9)", fg_txt)
        self.assertIn("proc.wait(timeout=1.2)", fg_txt)

        cap_trial = (CE_DIR / "appliance" / "prepare-capture-trial.py").read_text(encoding="utf-8")
        self.assertIn(
            "if(!was_internal_rearm){\n"
            "                    nac_clear_hdcp_latch();\n"
            "                    nac_vpp_reset_mapping_if_unpreserved();\n"
            "                }",
            cap_trial,
        )

    def test_redline_12_tvled_input_gamut_reported_in_gpu_and_web_console(self):
        from unittest import mock
        import backend
        import hdmi_source

        # Live RGB TV-LED AVI packet captured on Cube hdmirx0 (Y=0 RGB, C=3 Extended, EC=6 BT.2020)
        pkt_rgb_2020 = bytes.fromhex("82020d0d12e86800000000000000000000000000")
        self.assertEqual(hdmi_source.decode_avi_gamut_packet(pkt_rgb_2020), "BT.2020")

        # Idle/empty packet returns "--"
        pkt_empty = bytes.fromhex("8200000000000000000000000000000000000000")
        self.assertEqual(hdmi_source.decode_avi_gamut_packet(pkt_empty), "--")

        # GPU Precision mode pre-START_DEC or RGB tunnel with AVI C=0 still resolves BT.2020 for TV-LED & LLDV
        with mock.patch.object(hdmi_source, "live_avi_gamut", return_value="BT.2020"):
            self.assertEqual(
                backend.resolve_input_gamut("RGB   ·   Dolby Vision（TV-LED）", "--"),
                "BT.2020",
            )
        with mock.patch.object(hdmi_source, "live_avi_gamut", return_value="--"):
            self.assertEqual(
                backend.resolve_input_gamut("RGB   ·   Dolby Vision（TV-LED）", "--"),
                "BT.2020",
            )
            self.assertEqual(
                backend.resolve_input_gamut("YUV 4:2:2   ·   Dolby Vision（LLDV）", "--"),
                "BT.2020",
            )
            # Undeclared non-DV RGB SDR remains "--" ("未声明或未锁定" on OSD, omitted on Web Console)
            self.assertEqual(
                backend.resolve_input_gamut("RGB   ·   SDR", "--"),
                "--",
            )

    def test_redline_13_hdr_vivid_removed_and_non_vivid_audit_fixes_preserved(self):
        # 1) All HDR Vivid modules/files must be absent
        for removed in (
            REPO_ROOT / "src/gpu/placebo/nac_vivid.c",
            REPO_ROOT / "src/gpu/placebo/nac_vivid.h",
            CE_DIR / "appliance/nac-vivid-spy.c",
            REPO_ROOT / "tests/test_hdr_vivid_redlines.py",
        ):
            self.assertFalse(removed.exists(), f"Vivid file still exists: {removed}")

        # 2) Zero Vivid UI / EDID / curve / sysfs / ioctl hooks in runtime, kernel, or mapper
        for rel, forbidden_tokens in (
            ("src/ce/nac_vpp_tmo.h", ("NAC_VPP_VIVID", "nac_vpp_vivid", "vivid_mode", "vivid_active")),
            ("src/ce/nac_vpp_tmo.c", ("NAC_VPP_VIVID", "nac_vivid_status", "nac_vivid_raw", "vivid_mode")),
            ("src/ce/prepare-candidate08.py", ("nac_vivid_status", "nac_rx_get_latched_cuva", "nac_vpp_record_hw_vivid", "037504")),
            ("src/gpu/placebo/mapper.c", ("nac_vivid", "vivid_active", "nac_set_vivid_payload", "NAC_VPP_VIVID")),
            ("src/runtime/dv_edid.py", ("047503", "037504", "inject_vivid", "MANUAL_CUVA_VSVDB")),
            ("src/runtime/settings.py", ("EDID 注入 HDR Vivid", "VIVID_CURVE_CHOICES", "vivid_choice")),
            ("src/runtime/overlay.py", ("EDID 注入 HDR Vivid", "VIVID_CURVE_CHOICES", "vivid_choice", "live_vivid_telemetry")),
            ("src/runtime/backend.py", ("nac_vivid_status", "vivid-live.json", "VIVID_CURVE_CHOICES", "vivid_choice", "037504")),
            ("src/runtime/foreground-reader.py", ("0x80c84c79", "vivid_active", "set_vivid")),
            ("src/runtime/lan-console/console-live.html", ("vividStatusRow", "EDID 注入 HDR Vivid")),
            ("src/runtime/lan-console/console-live.js", ("vividStatusRow", "vivid_choice")),
            ("src/runtime/lan-console/console-server.py", ("vivid_choice", "live_vivid_telemetry")),
        ):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for tok in forbidden_tokens:
                self.assertNotIn(tok, txt, f"Vivid remnant '{tok}' found in {rel}")

        # 3) Candidate-08 VPP Highlight Color preset ("vivid": "鲜艳保色") must still be intact!
        self.assertIn('"vivid": "鲜艳保色"', (RUNTIME_DIR / "backend.py").read_text(encoding="utf-8"))
        self.assertIn('"vivid": "鲜艳保色"', (RUNTIME_DIR / "lan-console/console-server.py").read_text(encoding="utf-8"))

        # 4) Non-Vivid hardware & runtime audit fixes must remain intact!
        prep = (CE_DIR / "prepare-candidate08.py").read_text(encoding="utf-8")
        self.assertIn("DMA_FROM_DEVICE", prep)
        self.assertIn("static bool emp_rcvd[4];", prep)
        self.assertIn("emp_type = -1;", prep)
        self.assertIn("nac_rx_vsi_on_vsync(port);", prep)
        fr = (RUNTIME_DIR / "foreground-reader.py").read_text(encoding="utf-8")
        self.assertIn("if prepare and mapping.peak_pending:", fr)
        self.assertIn("mapping.finish_frame_stats()", fr)

        # 5) Zero hardcoded root-home developer paths anywhere in tracked repository sources/tests
        forbidden_prefix = "/" + "root" + "/"
        for sub in ("src", "tests", "tools"):
            for path in (REPO_ROOT / sub).rglob("*"):
                if "__pycache__" in path.parts or not path.is_file() or path.suffix not in (".py", ".sh", ".c", ".h", ".inc"):
                    continue
                txt = path.read_text(encoding="utf-8", errors="ignore")
                self.assertNotIn(forbidden_prefix, txt, f"Hardcoded root-home path in {path.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
