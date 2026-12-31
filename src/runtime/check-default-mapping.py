#!/usr/bin/env python3
"""End-to-end regression suite for per-display Default Processing Mode (default_mapping)."""
from contextlib import ExitStack
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

try:
    import PIL  # noqa: F401
except ImportError:
    pil = types.ModuleType("PIL")
    pil.Image = types.SimpleNamespace()
    pil.ImageDraw = types.SimpleNamespace()
    pil.ImageFont = types.SimpleNamespace()
    sys.modules["PIL"] = pil

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import backend
import dv_edid
import foreground
import nac_output_format
import settings
import ui_language


def _make_edid(name: str, *, supports_pq: bool = True, supports_25hz: bool = True, rgb_only: bool = False) -> bytes:
    """Construct a valid 256-byte 2-block EDID with distinct monitor name and capabilities."""
    b0 = bytearray(128)
    b0[0:8] = bytes.fromhex("00ffffffffffff00")
    b0[8:10] = b"\x38\xa3"
    b0[18:20] = b"\x01\x03"
    b0[20] = 0x80
    b0[24] = 0x02 if rgb_only else 0x1A
    # Standard 3840x2160p60 DTD in slot 0
    b0[54:72] = dv_edid.STANDARD_3840_DTDS[97]
    # Monitor name descriptor in slot 1
    padded = (name[:13] + "\n").ljust(13, " ")[:13].encode("ascii")
    b0[72:90] = bytes.fromhex("000000fc00") + padded
    b0[90:108] = b"\x00\x00\x00\x10" + b"\x00" * 14
    b0[108:126] = b"\x00\x00\x00\x10" + b"\x00" * 14
    b0[126] = 1
    b0[127] = (-sum(b0[:127])) & 0xFF

    cta = bytearray(128)
    cta[0] = 0x02
    cta[1] = 0x03
    cta[3] = 0x40 if rgb_only else 0x70  # Audio + (optional Y444 + Y422)
    vics = [97, 96, 95, 93, 16, 31, 32]
    if supports_25hz:
        vics.insert(3, 94)
    blocks = bytearray()
    blocks.append((2 << 5) | len(vics))
    blocks.extend(vics)
    # HDMI 1.4 VSDB (deep color 36/30 if not rgb_only, 300MHz)
    dc_byte = 0x00 if rgb_only else 0x38
    blocks.extend(bytes([0x67, 0x03, 0x0C, 0x00, 0x10, 0x00, dc_byte, 0x3C]))
    # HF-VSDB 600MHz
    blocks.extend(bytes([0x67, 0xD8, 0x5D, 0xC4, 0x01, 0x78, 0x80, 0x00]))
    if not rgb_only:
        # Colorimetry BT.2020
        blocks.extend(bytes([0xE3, 0x05, 0xC0, 0x00]))
    if supports_pq:
        # HDR Static Metadata (SDR + PQ)
        blocks.extend(bytes([0xE3, 0x06, 0x05, 0x01]))
    cta[2] = 4 + len(blocks)
    cta[4:4 + len(blocks)] = blocks
    cta[127] = (-sum(cta[:127])) & 0xFF
    return dv_edid.checked(bytes(b0) + bytes(cta))


class DefaultMappingSuite(unittest.TestCase):
    def test_01_per_display_memory_and_bilingual_ui(self):
        edid_proj = _make_edid("NAC-PROJ", supports_pq=False)
        edid_tv = _make_edid("NAC-OLED", supports_pq=True)
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            active_edid = [edid_proj]
            with patch.object(backend, "CONFIG_DIR", td / "cfg"), \
                 patch.object(backend, "VPP_POLICY_ENV", td / "vpp-policy.env"), \
                 patch.object(backend, "VPP_SYSFS_CFG", td / "vpp_cfg"), \
                 patch.object(backend, "MAPPING_REQUEST", td / "map_req"), \
                 patch.object(backend, "PRESERVE_MAPPING_UNTIL", td / "preserve"), \
                 patch.object(backend, "MANUAL_PASSTHROUGH_OVERRIDE", td / "manual_pt"), \
                 patch.object(backend, "downstream_edid", side_effect=lambda: active_edid[0]), \
                 patch.object(backend, "locked_input", return_value={}):
                # Default before configuration is passthrough on both displays
                self.assertEqual(backend.default_mapping_mode(), "passthrough")
                scr_proj = backend.calibration_path()
                backend.save_calibration(scr_proj, "default_mapping", "mapped")
                self.assertEqual(backend.default_mapping_mode(), "mapped")
                self.assertIn("DEFAULT_MAPPING=1\n", (td / "vpp-policy.env").read_text())

                # OSD rows reflect "自动映射" on projector
                rows_proj = settings.video_rows()
                self.assertEqual(rows_proj[1][0], "默认处理模式")
                self.assertEqual(rows_proj[1][1], "自动映射")

                # Hot-swap to TV -> remembers independent "passthrough" default!
                active_edid[0] = edid_tv
                self.assertEqual(backend.default_mapping_mode(), "passthrough")
                backend.sync_vpp_hardware()
                self.assertIn("DEFAULT_MAPPING=0\n", (td / "vpp-policy.env").read_text())
                rows_tv = settings.video_rows()
                self.assertEqual(rows_tv[1][0], "默认处理模式")
                self.assertEqual(rows_tv[1][1], "原生直通")

                # Swap back to projector -> still "mapped"
                active_edid[0] = edid_proj
                self.assertEqual(backend.default_mapping_mode(), "mapped")

                # Verify English translation coverage
                for zh in ("默认处理模式", "自动映射", "原生直通",
                           "入片自动套用（按显示设备记忆）",
                           "入片时自动进入映射或保持直通（按显示设备记忆）",
                           "无效的默认处理模式"):
                    en = ui_language.translate(zh, "en")
                    self.assertTrue(en.isascii(), f"Untranslated non-ASCII in {zh!r} -> {en!r}")

    def test_02_format_routing_matrix_sdr_tvled_gpu_vpp(self):
        edid_tv = _make_edid("NAC-TV-DV", supports_pq=True)
        dc_cap = "444,10bit\n444,8bit\n422,12bit\nrgb,10bit\nrgb,8bit\n"
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            map_req = td / "map_req"
            preserve = td / "preserve"
            manual_pt = td / "manual_pt"
            vpp_policy = td / "vpp-policy.env"
            vpp_cfg = td / "vpp_cfg"
            vpp_cfg.write_text("enable=0 lldv_dtm=0\n")
            hdr_file = td / "hdmi_hdr_status"
            hdr_file.write_text("SDR\n")
            live_rx = [{}]

            orig_path = Path
            def _patched_path(p):
                if str(p) == "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status":
                    return hdr_file
                if str(p) == "/run/night-arc-mapping-request":
                    return map_req
                return orig_path(p)

            with ExitStack() as st:
                st.enter_context(patch.dict(os.environ, {"NAC_NATIVE_SESSION": "1", "NIGHT_ARC_SELECT_FILM": "1"}, clear=False))
                for target, attr, val in (
                    (backend, "CONFIG_DIR", td / "cfg"),
                    (foreground, "CONFIG_DIR", td / "cfg"),
                    (backend, "VPP_POLICY_ENV", vpp_policy),
                    (backend, "VPP_SYSFS_CFG", vpp_cfg),
                    (backend, "MAPPING_REQUEST", map_req),
                    (foreground, "MAPPING_REQUEST", map_req),
                    (backend, "PRESERVE_MAPPING_UNTIL", preserve),
                    (foreground, "PRESERVE_MAPPING_UNTIL", preserve),
                    (backend, "MANUAL_PASSTHROUGH_OVERRIDE", manual_pt),
                    (backend, "HDCP_DIAG_SYSFS", td / "no_hdcp"),
                    (backend, "HDCP_SESSION_LATCH", td / "hdcp_latch"),
                    (backend, "GPU_FALLBACK_VPP_LATCH", td / "gpu_fb"),
                    (nac_output_format, "read_dc_cap", lambda: dc_cap),
                ):
                    if callable(val) and attr == "read_dc_cap":
                        st.enter_context(patch.object(target, attr, side_effect=val))
                    else:
                        st.enter_context(patch.object(target, attr, val))
                st.enter_context(patch.object(backend, "downstream_edid", return_value=edid_tv))
                st.enter_context(patch.object(backend, "locked_input", side_effect=lambda: dict(live_rx[0])))
                st.enter_context(patch.object(foreground, "locked_input", side_effect=lambda: dict(live_rx[0])))
                st.enter_context(patch.object(backend, "Path", side_effect=_patched_path))
                st.enter_context(patch.object(foreground, "Path", side_effect=_patched_path))

                scr = backend.calibration_path()
                backend.save_calibration(scr, "default_mapping", "mapped")

                # 1. SDR (8-bit & 10-bit, RGB & YUV444 & YUV422) MUST NEVER auto-map!
                for cs, depth in (("0-RGB", "8"), ("2-YUV444", "10"), ("1-YUV422", "12")):
                    backend._LAST_LIVE_HDR = (None, None, 0.0)
                    hdr_file.write_text("SDR\n")
                    live_rx[0] = {
                        "Hactive": "3840", "Vactive": "2160", "Frame Rate": "6000",
                        "Interlace": "0", "Color Space": cs, "Color Depth": depth,
                        "HDR EOTF": "SDR", "Dolby Vision": "0", "_live_hw": "1",
                    }
                    self.assertEqual(backend.active_mapping_engine(), "none")
                    self.assertFalse(backend.should_auto_enable_mapping())

                # 2. Dolby Vision TV-LED (DolbyVision-Std): 4K24 RGB/444 non-HDCP -> GPU RPU; 4K60 -> VPP RPU!
                backend._LAST_LIVE_HDR = (None, None, 0.0)
                hdr_file.write_text("DolbyVision-Std\n")
                live_rx[0] = {
                    "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2400",
                    "Interlace": "0", "Color Space": "0-RGB", "Color Depth": "8",
                    "HDR EOTF": "SDR", "Dolby Vision": "1", "_live_hw": "1",
                }
                self.assertEqual(backend.input_hdr_text(live_rx[0]), "Dolby Vision（TV-LED）")
                self.assertEqual(backend.active_mapping_engine(), "gpu")
                self.assertTrue(backend.should_auto_enable_mapping())
                live_rx[0]["Frame Rate"] = "5994"
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                self.assertTrue(backend.should_auto_enable_mapping())
                map_req.unlink(missing_ok=True)

                # 3. 4K24 YUV422 non-HDCP HDR10 -> GPU 81³: run_film pre-arms MAPPING_REQUEST!
                backend._LAST_LIVE_HDR = (None, None, 0.0)
                hdr_file.write_text("HDR10-GAMMA_ST2084\n")
                live_rx[0] = {
                    "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2398",
                    "Interlace": "0", "Color Space": "1-YUV422", "Color Depth": "8",
                    "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0", "_live_hw": "1",
                }
                self.assertEqual(backend.active_mapping_engine(), "gpu")
                self.assertTrue(backend.should_auto_enable_mapping())
                seen_in_film = []
                class _FilmProc:
                    def __enter__(self):
                        seen_in_film.append(map_req.is_file())
                        return self
                    def __exit__(self, *a): return False
                    def wait(self, timeout=None): return 0
                with patch.object(foreground.subprocess, "Popen", return_value=_FilmProc()):
                    self.assertEqual(foreground.run_film(), 0)
                self.assertEqual(seen_in_film, [True])

                # 4. 4K24 YUV422 non-HDCP LLDV -> GPU 81³: run_ll422 pre-arms MAPPING_REQUEST!
                backend._LAST_LIVE_HDR = (None, None, 0.0)
                hdr_file.write_text("DolbyVision-Lowlatency\n")
                live_rx[0] = {
                    "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2400",
                    "Interlace": "0", "Color Space": "1-YUV422", "Color Depth": "8",
                    "HDR EOTF": "SDR", "Dolby Vision": "2", "_live_hw": "1",
                }
                self.assertEqual(backend.active_mapping_engine(), "gpu")
                self.assertTrue(backend.should_auto_enable_mapping())
                seen_in_ll422 = []
                class _LL422Proc:
                    def __enter__(self):
                        seen_in_ll422.append(map_req.is_file())
                        return self
                    def __exit__(self, *a): return False
                    def wait(self, timeout=None): return 0
                orig_tmp = foreground.tempfile.TemporaryDirectory
                with patch.object(foreground.subprocess, "Popen", return_value=_LL422Proc()), \
                     patch.object(foreground.tempfile, "TemporaryDirectory",
                                  side_effect=lambda *a, **kw: orig_tmp(*a, **{**kw, "dir": str(td)})):
                    self.assertEqual(foreground.run_ll422(HERE / "player/nac-ll422-present.py"), 0)
                self.assertEqual(seen_in_ll422, [True])

                # 5. 4K60 LLDV -> VPP: run_native pre-arms MAPPING_REQUEST + VPP enable=1 + 12-bit 4:2:2 BEFORE spawn!
                live_rx[0] = {
                    "Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994",
                    "Interlace": "0", "Color Space": "1-YUV422", "Color Depth": "8",
                    "HDR EOTF": "SDR", "Dolby Vision": "2", "_live_hw": "1",
                }
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                spawned_envs = []
                class _NativeProc:
                    def __init__(self, args, env=None):
                        spawned_envs.append((dict(env or {}), map_req.is_file(), vpp_cfg.read_text()))
                    def __enter__(self): return self
                    def __exit__(self, *a): return False
                    def wait(self, timeout=None): return 0
                with patch.object(foreground.subprocess, "Popen", side_effect=_NativeProc):
                    self.assertEqual(foreground.run_native(Path("/bin/true"), {}, edid_tv), 0)
                self.assertEqual(len(spawned_envs), 1)
                env0, req_on_spawn, cfg_on_spawn = spawned_envs[0]
                self.assertTrue(req_on_spawn)
                self.assertIn("enable=1 lldv_dtm=1", cfg_on_spawn)
                self.assertEqual((env0["NAC_TX_COLORSPACE"], env0["NAC_TX_COLORDEPTH"]), ("1", "12"))

    def test_03_manual_passthrough_override_and_25p_micro_projector(self):
        edid_micro = _make_edid("XGIMI-NO25", supports_pq=False, supports_25hz=False)
        dc_cap = "444,10bit\n444,8bit\nrgb,8bit\n"
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            map_req = td / "map_req"
            preserve = td / "preserve"
            manual_pt = td / "manual_pt"
            gpu_fb = td / "gpu_fb"
            vpp_policy = td / "vpp-policy.env"
            vpp_cfg = td / "vpp_cfg"
            vpp_cfg.write_text("enable=0 lldv_dtm=0\n")
            hdr_file = td / "hdmi_hdr_status"
            live_rx = [{}]

            orig_path = Path
            def _patched_path(p):
                if str(p) == "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status":
                    return hdr_file
                if str(p) == "/run/night-arc-mapping-request":
                    return map_req
                return orig_path(p)

            with ExitStack() as st:
                st.enter_context(patch.dict(os.environ, {"NAC_NATIVE_SESSION": "1", "NIGHT_ARC_SELECT_FILM": "1"}, clear=False))
                for target, attr, val in (
                    (backend, "CONFIG_DIR", td / "cfg"),
                    (foreground, "CONFIG_DIR", td / "cfg"),
                    (backend, "VPP_POLICY_ENV", vpp_policy),
                    (backend, "VPP_SYSFS_CFG", vpp_cfg),
                    (backend, "MAPPING_REQUEST", map_req),
                    (foreground, "MAPPING_REQUEST", map_req),
                    (backend, "PRESERVE_MAPPING_UNTIL", preserve),
                    (foreground, "PRESERVE_MAPPING_UNTIL", preserve),
                    (backend, "MANUAL_PASSTHROUGH_OVERRIDE", manual_pt),
                    (backend, "HDCP_DIAG_SYSFS", td / "no_hdcp"),
                    (backend, "HDCP_SESSION_LATCH", td / "hdcp_latch"),
                    (backend, "GPU_FALLBACK_VPP_LATCH", gpu_fb),
                ):
                    st.enter_context(patch.object(target, attr, val))
                st.enter_context(patch.object(nac_output_format, "read_dc_cap", return_value=dc_cap))
                st.enter_context(patch.object(backend, "downstream_edid", return_value=edid_micro))
                st.enter_context(patch.object(backend, "locked_input", side_effect=lambda: dict(live_rx[0])))
                st.enter_context(patch.object(foreground, "locked_input", side_effect=lambda: dict(live_rx[0])))
                st.enter_context(patch.object(backend, "Path", side_effect=_patched_path))
                st.enter_context(patch.object(foreground, "Path", side_effect=_patched_path))

                scr = backend.calibration_path()
                backend.save_calibration(scr, "default_mapping", "mapped")

                # 25p LLDV on 50/60Hz-only micro-projector routes to VPP (25 -> 50Hz cadence fallback)
                hdr_file.write_text("DolbyVision-Lowlatency\n")
                live_rx[0] = {
                    "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2500",
                    "Interlace": "0", "Color Space": "1-YUV422", "Color Depth": "8",
                    "HDR EOTF": "SDR", "Dolby Vision": "2", "_live_hw": "1",
                }
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                self.assertTrue(backend.should_auto_enable_mapping())
                # Latching GPU fallback for 25p ensures C select_film_owner stays blocked
                fp = backend.latch_gpu_fallback_vpp(live_rx[0])
                self.assertEqual(fp, "3840x2160_i0_hz25")
                self.assertTrue(backend._gpu_fallback_vpp_latched(live_rx[0]))

                # Movie starts auto-mapped; mid-movie user manually switches to Native Passthrough!
                map_req.touch()
                backend.sync_vpp_hardware()
                self.assertIn("DEFAULT_MAPPING=1\n", vpp_policy.read_text())

                self.assertTrue(backend.set_mapping_requested(False))
                self.assertFalse(map_req.is_file())
                self.assertTrue(backend.manual_passthrough_overridden())
                self.assertFalse(backend.should_auto_enable_mapping())
                self.assertIn("DEFAULT_MAPPING=0\n", vpp_policy.read_text())

                # Even across a mid-movie native restart / AVR HPD re-handshake, manual passthrough holds!
                class _ShortNative:
                    def __init__(self, *a, **k): self.n = 0
                    def __enter__(self): return self
                    def __exit__(self, *a): return False
                    def wait(self, timeout=None):
                        self.n += 1
                        if self.n == 1:
                            raise subprocess.TimeoutExpired("native", 0.75)
                        return 0
                with patch.object(foreground.subprocess, "Popen", side_effect=_ShortNative):
                    foreground.run_native(Path("/bin/true"), {}, edid_micro)
                self.assertFalse(map_req.is_file())
                self.assertTrue(backend.manual_passthrough_overridden())

                # Movie ends -> returns to 4K60 SDR menu -> manual override clears automatically!
                backend._LAST_LIVE_HDR = (None, None, 0.0)
                backend._LAST_LIVE_LLDV = (None, 0.0)
                hdr_file.write_text("SDR\n")
                live_rx[0] = {
                    "Hactive": "3840", "Vactive": "2160", "Frame Rate": "6000",
                    "Interlace": "0", "Color Space": "2-YUV444", "Color Depth": "8",
                    "HDR EOTF": "SDR", "Dolby Vision": "0", "_live_hw": "1",
                }
                with patch.object(foreground.subprocess, "Popen", side_effect=_ShortNative):
                    foreground.run_native(Path("/bin/true"), {}, edid_micro)
                self.assertFalse(backend.manual_passthrough_overridden())

                # Next movie starts -> automatically enters mapping again!
                hdr_file.write_text("HDR10-GAMMA_ST2084\n")
                live_rx[0] = {
                    "Hactive": "3840", "Vactive": "2160", "Frame Rate": "6000",
                    "Interlace": "0", "Color Space": "2-YUV444", "Color Depth": "10",
                    "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0", "_live_hw": "1",
                }
                self.assertTrue(backend.should_auto_enable_mapping())

    def test_04_c_controller_default_mapping_and_cross_rate_tx_color(self):
        repo = HERE.parent.parent
        ce = repo / "src/ce"
        app = ce / "appliance"
        base = repo / "src/controller-base"
        uapi = None
        for cand in (
            Path(os.environ["NAC_UAPI"]) if os.environ.get("NAC_UAPI") else None,
            repo.parent
            / "nac-recovered/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22"
            / "build/linux-968a93c28223f72ff94e706eabb0277292bac878/common_drivers/include/uapi",
            repo / "tests/stubs/uapi",
        ):
            if cand is not None:
                try:
                    if cand.is_dir() and os.access(cand, os.R_OK | os.X_OK):
                        uapi = cand
                        break
                except OSError:
                    continue
        if uapi is None:
            self.skipTest("Kernel UAPI headers not present")

        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            work = td / "work"
            shutil.copytree(base / "src", work / "src")
            subprocess.run(["patch", "--fuzz=0", "-p1", "-i", str(ce / "v13d1-owner.patch")],
                           cwd=work, check=True, capture_output=True)
            shutil.copy2(ce / "v13d1-owner.inc", work / "src/v13d1-owner.inc")
            for fname in ("keyboard-osd.inc", "osd-art.h", "hdmi-color.h"):
                shutil.copy2(ce / fname, work / "src" / fname)
            for fname in ("overlay.inc", "navigation.inc", "menu.inc", "tv-led.inc"):
                shutil.copy2(app / fname, work / "src" / fname)
            for script in (ce / "prepare-keyboard-osd.py", app / "prepare-controller.py", app / "prepare-capture-trial.py"):
                subprocess.run([sys.executable, str(script)], cwd=work, check=True)

            auto_src = (work / "src/v13d1_auto.c").read_text(encoding="utf-8")
            auto_src = auto_src.replace("int main(int argc,char **argv)", "int orig_ctrl_main(int argc,char **argv)")
            (work / "src/c_defmap_probe.c").write_text(
                auto_src + r"""
#include <assert.h>
int main(void) {
    appliance = 1;
    capture_current = 0;
    const char *req = getenv("NAC_MAPPING_REQ_PATH");
    const char *cfg = getenv("NAC_VPP_CFG_PATH");
    const char *man = getenv("NAC_MANUAL_PASSTHROUGH_PATH");

    /* 1. SDR transition never arms mapping even with DEFAULT_MAPPING=1 */
    nac_vpp_arm_default_mapping_if_needed(0, 0, 0);
    assert(access(req, F_OK) != 0);

    /* 2. TV-LED transition arms mapping with tvled_dtm=1 and lldv_dtm=0 when DEFAULT_MAPPING=1 */
    nac_vpp_arm_default_mapping_if_needed(1, 0, 1);
    assert(access(req, F_OK) == 0);
    assert(nac_vpp_cfg_enable_state() == 1);
    assert(nac_vpp_lldv_dtm_cfg() == 0);
    assert(nac_vpp_tvled_dtm_cfg() == 1);
    unlink(req);
    { FILE *fc0 = fopen(cfg, "w"); assert(fc0); fputs("enable=0 lldv_dtm=0 tvled_dtm=0\n", fc0); fclose(fc0); }

    /* 3. 4K60 SDR menu -> 4K24 HDCP HDR10 internal switch BEFORE Python updates TX_MODE_HZ=60:
     *    arms MAPPING_REQUEST + VPP enable=1 lldv_dtm=0, and picks MAPPED_TX_LO (cs=0 RGB, depth=8)! */
    nac_vpp_arm_default_mapping_if_needed(1, 0, 0);
    assert(access(req, F_OK) == 0);
    assert(nac_vpp_cfg_enable_state() == 1);
    assert(nac_vpp_lldv_dtm_cfg() == 0);

    struct drm_mode_modeinfo m24 = {0};
    m24.hdisplay = 3840; m24.vdisplay = 2160; m24.vrefresh = 24; m24.clock = 297000;
    int cs = -1, depth = -1;
    assert(nac_pick_tx_color(&m24, &cs, &depth) == 0);
    assert(cs == 0 && depth == 8);

    /* 4. Manual passthrough override blocks auto-arming */
    FILE *fm = fopen(man, "w"); assert(fm); fputs("1\n", fm); fclose(fm);
    unlink(req);
    FILE *fc = fopen(cfg, "w"); assert(fc); fputs("enable=0 lldv_dtm=0\n", fc); fclose(fc);
    nac_vpp_arm_default_mapping_if_needed(1, 1, 0);
    assert(access(req, F_OK) != 0);
    assert(nac_vpp_cfg_enable_state() == 0);

    /* 5. Confirmed SDR exit clears manual passthrough override, restoring auto-arm for next movie */
    nac_clear_manual_passthrough_override();
    assert(access(man, F_OK) != 0);
    nac_vpp_arm_default_mapping_if_needed(1, 1, 0);
    assert(access(req, F_OK) == 0);
    assert(nac_vpp_lldv_dtm_cfg() == 1);
    printf("C_DEFMAP_PROBE_OK\n");
    return 0;
}
""",
                encoding="utf-8",
            )
            probe_bin = td / "c_defmap_probe"
            subprocess.run(
                [
                    "cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                    "-I", str(uapi), "-I", str(base / "drm_uapi"), "-I", str(work / "src"),
                    str(work / "src/c_defmap_probe.c"),
                    str(work / "src/v13b_timing_guard.c"),
                    str(work / "src/v13d1_phy_policy.c"),
                    "-o", str(probe_bin),
                ],
                check=True,
            )
            pol = td / "vpp-policy.env"
            pol.write_text(
                "VPP_MODE=auto\n"
                "DEFAULT_MAPPING=1\n"
                "MAPPING_ENABLED=0\n"
                "VPP_DTM_ACTIVE=0\n"
                "TX_MODE_WIDTH=3840\n"
                "TX_MODE_HEIGHT=2160\n"
                "TX_MODE_HZ=60\n"
                "PASSTHROUGH_TX_CS=2\n"
                "PASSTHROUGH_TX_DEPTH=8\n"
                "MAPPED_TX_CS=3\n"
                "MAPPED_TX_DEPTH=8\n"
                "MAPPED_TX_LO_CS=0\n"
                "MAPPED_TX_LO_DEPTH=8\n"
                "MAPPED_TX_HI_CS=3\n"
                "MAPPED_TX_HI_DEPTH=8\n",
                encoding="utf-8",
            )
            cfg = td / "nac_vpp_cfg"
            cfg.write_text("enable=0 lldv_dtm=0\n", encoding="utf-8")
            dc = td / "dc_cap"
            dc.write_text("rgb,8bit\n444,8bit\n420,8bit\n", encoding="utf-8")
            rxi = td / "rx_info"
            rxi.write_text(
                "Hactive: 3840\nVactive: 2160\nFrame Rate: 2400\nInterlace: 0\n"
                "Color Space: 2-YUV444\nColor Depth: 10\nHDR EOTF: SMPTE_ST_2048\nDolby Vision: 0\n",
                encoding="utf-8",
            )
            rxh = td / "rx_hdr"
            rxh.write_text("HDR10-GAMMA_ST2084\n", encoding="utf-8")
            env = dict(
                os.environ,
                NAC_NATIVE_SESSION="1",
                NIGHT_ARC_SELECT_FILM="1",
                NAC_TX_MAX_TMDS_MHZ="600",
                NAC_DC_CAP_PATH=str(dc),
                NAC_RX_INFO_PATH=str(rxi),
                NAC_RX_HDR_PATH=str(rxh),
                NAC_VPP_POLICY_PATH=str(pol),
                NAC_VPP_CFG_PATH=str(cfg),
                NAC_MAPPING_REQ_PATH=str(td / "map_req"),
                NAC_PRESERVE_MAPPING_PATH=str(td / "preserve"),
                NAC_MANUAL_PASSTHROUGH_PATH=str(td / "manual_pt"),
            )
            out = subprocess.check_output([str(probe_bin)], env=env, text=True)
            self.assertIn("C_DEFMAP_PROBE_OK", out)

    def test_05_vdin_closed_handoff_hw3b11_still_auto_maps_all_routes(self):
        """Reproduce the exact T7 /dev/vdin0 close->open handoff (hw_info=0x3b11 -> locked_input()=={})."""
        edid_tv = _make_edid("NAC-TV-DV", supports_pq=True)
        dc_cap = "444,10bit\n444,8bit\n422,12bit\nrgb,10bit\nrgb,8bit\n"
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            map_req = td / "map_req"
            preserve = td / "preserve"
            manual_pt = td / "manual_pt"
            vpp_policy = td / "vpp-policy.env"
            vpp_cfg = td / "vpp_cfg"
            vpp_cfg.write_text("enable=0 lldv_dtm=0\n")
            hw_file = td / "hw_info"
            hw_file.write_text("0x3b11\n")  # 5V + TMDS locked, VDIN closed (no 0x10000)!
            info_file = td / "rx_info"
            hdr_file = td / "hdmi_hdr_status"

            orig_path = Path
            def _patched_path(p):
                s = str(p)
                if s == "/sys/class/hdmirx/hdmirx0/hw_info":
                    return hw_file
                if s == "/sys/class/hdmirx/hdmirx0/info":
                    return info_file
                if s == "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status":
                    return hdr_file
                if s == "/run/night-arc-mapping-request":
                    return map_req
                return orig_path(p)

            orig_fields = backend.fields
            def _patched_fields(p):
                if str(p) == "/sys/class/hdmirx/hdmirx0/info":
                    return orig_fields(str(info_file))
                return orig_fields(p)

            with ExitStack() as st:
                st.enter_context(patch.dict(os.environ, {"NAC_NATIVE_SESSION": "1", "NIGHT_ARC_SELECT_FILM": "1"}, clear=False))
                for target, attr, val in (
                    (backend, "CONFIG_DIR", td / "cfg"),
                    (foreground, "CONFIG_DIR", td / "cfg"),
                    (backend, "VPP_POLICY_ENV", vpp_policy),
                    (backend, "VPP_SYSFS_CFG", vpp_cfg),
                    (backend, "MAPPING_REQUEST", map_req),
                    (foreground, "MAPPING_REQUEST", map_req),
                    (backend, "PRESERVE_MAPPING_UNTIL", preserve),
                    (foreground, "PRESERVE_MAPPING_UNTIL", preserve),
                    (backend, "MANUAL_PASSTHROUGH_OVERRIDE", manual_pt),
                    (backend, "HDCP_DIAG_SYSFS", td / "no_hdcp"),
                    (backend, "HDCP_SESSION_LATCH", td / "hdcp_latch"),
                    (backend, "GPU_FALLBACK_VPP_LATCH", td / "gpu_fb"),
                ):
                    st.enter_context(patch.object(target, attr, val))
                st.enter_context(patch.object(nac_output_format, "read_dc_cap", return_value=dc_cap))
                st.enter_context(patch.object(backend, "downstream_edid", return_value=edid_tv))
                st.enter_context(patch.object(backend, "locked_input", return_value={}))
                st.enter_context(patch.object(foreground, "locked_input", return_value={}))
                st.enter_context(patch.object(backend, "fields", side_effect=_patched_fields))
                st.enter_context(patch.object(foreground, "fields", side_effect=_patched_fields))
                st.enter_context(patch.object(backend, "Path", side_effect=_patched_path))
                st.enter_context(patch.object(foreground, "Path", side_effect=_patched_path))

                scr = backend.calibration_path()
                backend.save_calibration(scr, "default_mapping", "mapped")

                # 1. 4K24 HDR10 GPU run_film during hw_info=0x3b11 handoff -> MUST arm MAPPING_REQUEST!
                info_file.write_text(
                    "Color Space: 1-YUV422\nInterlace: 0\nHactive: 3840\nVactive: 2160\n"
                    "Frame Rate: 2399\nHDR EOTF: SMPTE_ST_2048\nDolby Vision: 0\n"
                )
                hdr_file.write_text("HDR10-GAMMA_ST2084\n")
                seen_film = []
                class _FilmProc:
                    def __enter__(self):
                        seen_film.append(map_req.is_file())
                        return self
                    def __exit__(self, *a): return False
                    def wait(self, timeout=None): return 0
                with patch.object(foreground, "_resolve_mapping_input", return_value=(3840, 2160, 2399)), \
                     patch.object(foreground.subprocess, "Popen", return_value=_FilmProc()):
                    self.assertEqual(foreground.run_film(), 0)
                self.assertEqual(seen_film, [True], "run_film failed to arm MAPPING_REQUEST when locked_input()=={}!")

                # 2. 4K24 LLDV GPU run_ll422 during hw_info=0x3b11 handoff -> MUST arm MAPPING_REQUEST!
                info_file.write_text(
                    "Color Space: 1-YUV422\nInterlace: 0\nHactive: 3840\nVactive: 2160\n"
                    "Frame Rate: 2400\nHDR EOTF: SDR\nDolby Vision: 2\n"
                )
                hdr_file.write_text("DolbyVision-Lowlatency\n")
                seen_ll = []
                class _LLProc:
                    def __enter__(self):
                        seen_ll.append(map_req.is_file())
                        return self
                    def __exit__(self, *a): return False
                    def wait(self, timeout=None): return 0
                orig_tmp = foreground.tempfile.TemporaryDirectory
                with patch.object(foreground, "_resolve_mapping_input", return_value=(3840, 2160, 2400)), \
                     patch.object(foreground.subprocess, "Popen", return_value=_LLProc()), \
                     patch.object(foreground.tempfile, "TemporaryDirectory",
                                  side_effect=lambda *a, **kw: orig_tmp(*a, **{**kw, "dir": str(td)})):
                    self.assertEqual(foreground.run_ll422(HERE / "player/nac-ll422-present.py"), 0)
                self.assertEqual(seen_ll, [True], "run_ll422 failed to arm MAPPING_REQUEST when locked_input()=={}!")

                # 3. 4K60 LLDV VPP run_native during hw_info=0x3b11 handoff -> MUST arm MAPPING_REQUEST & enable=1!
                info_file.write_text(
                    "Color Space: 1-YUV422\nInterlace: 0\nHactive: 3840\nVactive: 2160\n"
                    "Frame Rate: 5994\nHDR EOTF: SDR\nDolby Vision: 2\n"
                )
                hdr_file.write_text("DolbyVision-Lowlatency\n")
                seen_nat = []
                class _NatProc:
                    def __init__(self, args, env=None):
                        seen_nat.append((map_req.is_file(), vpp_cfg.read_text(), dict(env or {})))
                    def __enter__(self): return self
                    def __exit__(self, *a): return False
                    def wait(self, timeout=None): return 0
                with patch.object(foreground.subprocess, "Popen", side_effect=_NatProc):
                    self.assertEqual(foreground.run_native(Path("/bin/true"), {}, edid_tv), 0)
                self.assertTrue(seen_nat[0][0])
                self.assertIn("enable=1 lldv_dtm=1", seen_nat[0][1])
                self.assertEqual((seen_nat[0][2]["NAC_TX_COLORSPACE"], seen_nat[0][2]["NAC_TX_COLORDEPTH"]), ("1", "12"))


if __name__ == "__main__":
    unittest.main()
