#!/usr/bin/env python3
"""Offline tests for multi-resolution (1080p/2K/4K, 24-30Hz) runtime and GPU pipeline."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes as C
import hashlib
import mmap
import os
from pathlib import Path
import re
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
PLAYER = HERE / "player"

for p in (str(HERE), str(PLAYER)):
    if p not in sys.path:
        sys.path.insert(0, p)

import backend
import display_owner
import foreground
import nac_ll422_carrier as carrier
import nac_ll422_panel_buffer as panel_buf
import nac_ll422_panel_shadow as panel_shadow
import nac_ll422_transport as transport
import presentation


def _page_align(n: int) -> int:
    return ((n + 4095) // 4096) * 4096


def _extract_reader_defs(path: Path, width: int, height: int) -> dict:
    src = path.read_text()
    defs_start = src.index("\nFRAME_W = ")
    defs_end = src.index("\ndef sample_raw40(lib,", defs_start)
    tail_start = src.index("\nPAIR_READER = ")
    tail_end = src.index("\nfrom pathlib import Path\n", tail_start)
    ns = {"os": os, "C": C, "fcntl": __import__("fcntl"), "mmap": mmap, "struct": struct}
    with patch.dict(os.environ, {"NAC_FRAME_WIDTH": str(width), "NAC_FRAME_HEIGHT": str(height)}, clear=False):
        exec(compile(src[defs_start:defs_end] + "\n" + src[tail_start:tail_end], str(path), "exec"), ns)
    return ns


def _make_1080p_sink(*, dv_12bit: bool = False, bt2020: bool = False) -> bytes:
    """Minimal valid 256-byte EDID for a 1080p sink (no 4K VICs or DTDs)."""
    # 1080p60 DTD: 148.5 MHz
    dtd = bytearray(18)
    struct.pack_into("<H", dtd, 0, 14850)
    dtd[2] = 1920 & 0xFF
    dtd[3] = 280 & 0xFF
    dtd[4] = ((1920 >> 8) << 4) | (280 >> 8)
    dtd[5] = 1080 & 0xFF
    dtd[6] = 45 & 0xFF
    dtd[7] = ((1080 >> 8) << 4) | (45 >> 8)
    dtd[17] = 0x1E

    b0 = bytearray(128)
    b0[0:8] = bytes.fromhex("00ffffffffffff00")
    struct.pack_into(">HH", b0, 8, 0x1234, 0x5678)
    b0[18], b0[19] = 1, 3
    b0[20], b0[24] = 0x80, 0x0A
    b0[54:72] = dtd
    b0[72:77] = bytes.fromhex("000000fc00")
    b0[77:90] = b"PROJ1080P\n   "
    b0[90:95] = bytes.fromhex("000000fd00")
    b0[95:108] = bytes([23, 60, 15, 75, 22, 0x0A]) + b" " * 7
    b0[126] = 1
    b0[127] = (-sum(b0[:127])) & 0xFF

    blocks = [
        bytes([0x40 | 3, 16, 32, 34]),  # 1080p60, 1080p24, 1080p30
        bytes([0x60 | 7, 0x03, 0x0C, 0x00, 0x10, 0x00, 0x38 if dv_12bit else 0x18, 45]),  # 225MHz, 10/12b
        bytes([0xE3, 0x06, 0x04, 0x01]),  # HDR10 PQ
    ]
    if bt2020:
        blocks.append(bytes([0xE3, 0x05, 0x40, 0x00]))
    if dv_12bit:
        # DV V2 LLDV with 422 12-bit bit0=1
        blocks.append(bytes.fromhex("eb0146d0004500825898aa5c"))

    cta = bytearray(128)
    cta[0], cta[1] = 2, 3
    pos = 4
    for blk in blocks:
        cta[pos:pos + len(blk)] = blk
        pos += len(blk)
    cta[2] = pos
    cta[3] = 0x70  # YCbCr444 + YCbCr422 + basic audio
    cta[127] = (-sum(cta[:127])) & 0xFF
    return bytes(b0 + cta)


class MultiresPipelineTests(unittest.TestCase):
    def test_amly422_and_ll422_geometry_alignment_and_seed_pattern(self):
        cases = [
            (1920, 1080, 4800, 5185536, 5760, 6221824),
            (2560, 1440, 6400, 9216000, 7680, 11059200),
            (3840, 2160, 9600, 20738048, 11520, 24883200),
        ]
        for w, h, amly_stride, amly_fb, ll_stride, ll_fb in cases:
            with self.subTest(w=w, h=h):
                for script in (HERE / "foreground-reader.py", HERE / "stream-gpu.py"):
                    ns = _extract_reader_defs(script, w, h)
                    self.assertEqual(ns["FRAME_W"], w)
                    self.assertEqual(ns["H"], h)
                    self.assertEqual(ns["PAIRS"], w // 2)
                    self.assertEqual(ns["PITCH"], amly_stride)
                    self.assertEqual(amly_stride % 64, 0)
                    self.assertEqual(ns["W"] * 4, amly_stride)
                    self.assertEqual(ns["ALLOC"], amly_stride * h)
                    self.assertEqual(_page_align(ns["ALLOC"]), amly_fb)

                    pat = ns["seed_pattern"]()
                    self.assertEqual(len(pat), ns["ALLOC"])
                    # Decode boundary pairs (first, middle, last) across rows 0, 31, and h-1
                    for row in (0, 31, h - 1):
                        row_off = row * amly_stride
                        logical = bytearray()
                        for off in range(0, amly_stride, 8):
                            logical.extend(pat[row_off + off:row_off + off + 8][::-1])
                        self.assertEqual(len(logical), amly_stride)
                        for pair in (0, 1, ns["PAIRS"] - 1):
                            raw = int.from_bytes(logical[pair * 5:(pair + 1) * 5], "big")
                            got = ((raw >> 30) & 1023, (raw >> 20) & 1023, (raw >> 10) & 1023, raw & 1023)
                            self.assertEqual(got, ns["components"](pair, row % 32))

                with patch.dict(os.environ, {"NAC_FRAME_WIDTH": str(w), "NAC_FRAME_HEIGHT": str(h)}, clear=False):
                    imp = runpy.run_path(str(PLAYER / "nac_ll422_import.py"))
                    live = runpy.run_path(str(PLAYER / "nac-ll422-live.py"))
                    self.assertEqual((imp["W"], imp["H"], imp["PAIRS"], imp["PITCH"]), (w, h, w // 2, ll_stride))
                    self.assertEqual((live["W"], live["H"], live["PAIRS"], live["PITCH"], live["HEIGHT"]),
                                     (w, h, w // 2, ll_stride, h))
                    self.assertEqual(ll_stride % 64, 0)
                    self.assertEqual(live["FRAME_BYTES"], ll_fb)

    def test_import_native_slot_and_live_chart_signal_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # Test valid and invalid slots for 1080p, 2K, 4K
            for w, h in ((1920, 1080), (2560, 1440), (3840, 2160)):
                stride = w * 3
                p = t / f"slot_{w}x{h}.bin"
                p.write_bytes(b"\x00")
                os.truncate(p, stride * h)
                with patch.dict(os.environ, {"NAC_FRAME_WIDTH": str(w), "NAC_FRAME_HEIGHT": str(h)}, clear=False):
                    imp = runpy.run_path(str(PLAYER / "nac_ll422_import.py"))
                    api = Mock(return_value=Mock(return_value=1))
                    # Avoid glGetError failing
                    def fake_api(name, *a):
                        if name == "glGetError":
                            return lambda: 0
                        if name == "eglCreateImageKHR":
                            return lambda *args: 1234
                        return lambda *args: None
                    with open(p, "rb") as fh:
                        with imp["import_native_slot"](fake_api, 1, fh.fileno(), stride, h) as tex:
                            self.assertIsNotNone(tex)
                        with self.assertRaises(ValueError):
                            with imp["import_native_slot"](fake_api, 1, fh.fileno(), w * 5 // 2, h):
                                pass
                        with self.assertRaises(ValueError):
                            with imp["import_native_slot"](fake_api, 1, fh.fileno(), stride + 64, h):
                                pass
                # Truncated file rejected
                os.truncate(p, stride * h - 1)
                with open(p, "rb") as fh:
                    with self.assertRaises(ValueError):
                        with imp["import_native_slot"](fake_api, 1, fh.fileno(), stride, h):
                            pass

            # Test chart_signal() accepts 2390..3005 across 3 dims, rejects 50/60Hz
            rx_dir = t / "rx"
            rx_dir.mkdir()
            (rx_dir / "hdmi_hdr_status").write_text("DolbyVision-Lowlatency\n")
            for w, h in ((1920, 1080), (2560, 1440), (3840, 2160)):
                with patch.dict(os.environ, {"NAC_FRAME_WIDTH": str(w), "NAC_FRAME_HEIGHT": str(h)}, clear=False):
                    live = runpy.run_path(str(PLAYER / "nac-ll422-live.py"))
                    live["chart_signal"].__globals__["RX"] = rx_dir
                    for rate in ("2397", "2400", "2500", "2997", "3000", "3005"):
                        (rx_dir / "info").write_text(
                            f"Color Space: 1-YUV422\nInterlace: 0\nHactive: {w}\nVactive: {h}\n"
                            f"Frame Rate: {rate}\nDolby Vision: 1\nHDCP14 state: 0\nHDCP22 state: 0\n"
                        )
                        self.assertTrue(live["chart_signal"](), (w, h, rate))
                    for bad_rate in ("2389", "3006", "5000", "6000"):
                        (rx_dir / "info").write_text(
                            f"Color Space: 1-YUV422\nInterlace: 0\nHactive: {w}\nVactive: {h}\n"
                            f"Frame Rate: {bad_rate}\nDolby Vision: 1\nHDCP14 state: 0\nHDCP22 state: 0\n"
                        )
                        self.assertFalse(live["chart_signal"](), (w, h, bad_rate))

    def test_backend_mapping_timing_422_and_policy(self):
        for w, h in ((1920, 1080), (2560, 1440), (3840, 2160)):
            for rate in ("2390", "2397", "2398", "2400", "2500", "2997", "3000", "3005"):
                rx = {
                    "Hactive": str(w), "Vactive": str(h),
                    "Frame Rate": rate, "Interlace": "0",
                    "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0",
                }
                self.assertTrue(backend.mapping_timing_422(rx), (w, h, rate))
                self.assertEqual(backend.input_policy(rx, "HDR10（PQ）"), "PQ · 可进入映射评估")
                rx_lldv = dict(rx, **{"Dolby Vision": "1"})
                self.assertEqual(backend.input_policy(rx_lldv, "Dolby Vision（LLDV）"), "LLDV 4:2:2 · 可进入映射评估")

            for bad_rate in ("2389", "3006", "5000", "6000"):
                rx = {
                    "Hactive": str(w), "Vactive": str(h),
                    "Frame Rate": bad_rate, "Interlace": "0",
                    "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0",
                }
                self.assertFalse(backend.mapping_timing_422(rx), (w, h, bad_rate))
                if int(bad_rate) > 3005:
                    self.assertEqual(backend.input_policy(rx, "HDR10（PQ）"), "直通 · HDMI 超过 30 Hz")

        for bad_dim in ((1280, 720), (4096, 2160), (1920, 1440), (2560, 1080)):
            rx = {
                "Hactive": str(bad_dim[0]), "Vactive": str(bad_dim[1]),
                "Frame Rate": "2400", "Interlace": "0", "Color Space": "1-YUV422",
            }
            self.assertFalse(backend.mapping_timing_422(rx), bad_dim)

        self.assertFalse(backend.mapping_timing_422({
            "Hactive": "1920", "Vactive": "1080", "Frame Rate": "2400", "Interlace": "1", "Color Space": "1-YUV422"
        }))
        self.assertFalse(backend.mapping_timing_422({
            "Hactive": "1920", "Vactive": "1080", "Frame Rate": "2400", "Interlace": "0", "Color Space": "2-YUV444"
        }))

    def test_c_controllers_selftest_and_multires_admission(self):
        ce = REPO / "src/ce"
        app = ce / "appliance"
        base = REPO / "src/controller-base"
        uapi = None
        for cand in (
            Path(os.environ["NAC_UAPI"]) if os.environ.get("NAC_UAPI") else None,
            REPO.parent / "nac-recovered/cube3-v6d-build/common_drivers_rc1/include/uapi",
            REPO / "tests/stubs/uapi",
        ):
            if cand is not None:
                try:
                    if cand.is_dir() and os.access(cand, os.R_OK | os.X_OK):
                        uapi = cand
                        break
                except OSError:
                    continue
        if uapi is None:
            self.skipTest("CoreELEC UAPI headers not present")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            variants = [
                ("native", False, ["candidate-03/prepare-native.py"]),
                ("ll422", True, ["prepare-controller.py", "prepare-capture-trial.py"]),
                ("hdr10plus", True, ["prepare-controller.py", "candidate-03/prepare-hdr10plus.py"]),
            ]
            for label, is_capture, scripts in variants:
                w = t / f"work_{label}"
                shutil.copytree(base / "src", w / "src")
                if is_capture:
                    subprocess.run(["patch", "--fuzz=0", "-p1", "-i", str(ce / "v13d1-owner.patch")],
                                   cwd=w, check=True, capture_output=True)
                    shutil.copy(ce / "v13d1-owner.inc", w / "src/v13d1-owner.inc")
                    shutil.copy(app / "tv-led.inc", w / "src/tv-led.inc")
                for f in ("keyboard-osd.inc", "osd-art.h", "hdmi-color.h"):
                    shutil.copy(ce / f, w / "src" / f)
                for f in ("overlay.inc", "navigation.inc", "menu.inc"):
                    shutil.copy(app / f, w / "src" / f)
                subprocess.run([sys.executable, str(ce / "prepare-keyboard-osd.py")], cwd=w, check=True)
                for s in scripts:
                    subprocess.run([sys.executable, str(app / s)], cwd=w, check=True)

                bin_path = t / f"host_{label}"
                subprocess.run(
                    ["cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                     "-I", str(uapi), "-I", str(base / "drm_uapi"), "-I", str(w / "src"),
                     str(w / "src/v13d1_auto.c"), str(w / "src/v13b_timing_guard.c"),
                     str(w / "src/v13d1_phy_policy.c"), "-o", str(bin_path)],
                    check=True,
                )
                res = subprocess.run([str(bin_path), "--selftest"], capture_output=True, text=True, check=True)
                self.assertIn("V13B_SELFTEST=PASS", res.stdout)

                if label == "ll422":
                    auto_src = (w / "src/v13d1_auto.c").read_text().replace(
                        "int main(int argc,char **argv)", "int orig_main(int argc,char **argv)"
                    )
                    (w / "src/unit_multires.c").write_text(auto_src + r"""
#include <assert.h>
int main(void) {
    struct tvin_info_s info = {0};
    info.status = TVIN_SIG_STATUS_STABLE;
    const int dims[3][2] = {{1920, 1080}, {2560, 1440}, {3840, 2160}};
    const int ok_rates[] = {2397, 2400, 2500, 2997, 3000, 3005};
    const int bad_rates[] = {2389, 3006, 5000, 6000};
    for (int d = 0; d < 3; d++) {
        for (int r = 0; r < 6; r++) {
            rx_info rx = {.h=dims[d][0], .v=dims[d][1], .rate100=ok_rates[r],
                          .rx_yuv422=1, .depth=10, .eotf="SMPTE_ST_2048"};
            assert(capture_signal_ok(&rx, &info) == 1);
        }
        for (int r = 0; r < 4; r++) {
            rx_info rx = {.h=dims[d][0], .v=dims[d][1], .rate100=bad_rates[r],
                          .rx_yuv422=1, .depth=10, .eotf="SMPTE_ST_2048"};
            assert(capture_signal_ok(&rx, &info) == 0);
        }
    }
    rx_info bad_dim = {.h=1280, .v=720, .rate100=2400, .rx_yuv422=1, .depth=10, .eotf="SMPTE_ST_2048"};
    assert(capture_signal_ok(&bad_dim, &info) == 0);
    /* Verify bluray_1080p_hdr_compat 4K->1080p mode selection */
    struct drm_mode_modeinfo modes[1] = {{0}};
    snprintf(modes[0].name, sizeof(modes[0].name), "1080p24hz");
    modes[0].hdisplay = 1920; modes[0].vdisplay = 1080; modes[0].vrefresh = 24;
    struct drm_mode_modeinfo picked = {0};
    rx_info rx4k = {.h=3840, .v=2160, .rate100=2398, .rx_yuv422=1, .depth=10, .eotf="SMPTE_ST_2048"};
    setenv("NAC_BLURAY_1080P_HDR_COMPAT", "1", 1);
    assert(select_controller_mode(&rx4k, modes, 1, &picked, 1) == 0);
    assert(picked.hdisplay == 1920 && picked.vdisplay == 1080);
    setenv("NAC_BLURAY_1080P_HDR_COMPAT", "0", 1);
    assert(select_controller_mode(&rx4k, modes, 1, &picked, 0) != 0);
    assert(select_controller_mode(&rx4k, modes, 1, &picked, 1) == 0);
    assert(picked.hdisplay == 1920 && picked.vdisplay == 1080);
    return 0;
}
""")
                    unit_bin = t / "unit_multires"
                    subprocess.run(
                        ["cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                         "-I", str(uapi), "-I", str(base / "drm_uapi"), "-I", str(w / "src"),
                         str(w / "src/unit_multires.c"), str(w / "src/v13b_timing_guard.c"),
                         str(w / "src/v13d1_phy_policy.c"), "-o", str(unit_bin)],
                        check=True,
                    )
                    subprocess.run([str(unit_bin)], check=True)

    def test_1080p24_native_and_bluray_1080p_compat_wiring(self):
        sink_1080_dv12 = _make_1080p_sink(dv_12bit=True, bt2020=True)
        sink_1080_10 = _make_1080p_sink(dv_12bit=False, bt2020=False)
        dc_1080 = "444,10bit\n444,8bit\n422,12bit\nrgb,10bit\nrgb,8bit\n"

        orig_path = Path
        orig_tempdir = tempfile.TemporaryDirectory
        with tempfile.TemporaryDirectory() as tmp:
            t = orig_path(tmp)
            cfg = t / "cfg"
            req_path = t / "mapping-request"
            def patched_path(*args):
                if args == ("/run/night-arc-mapping-request",):
                    return req_path
                if args == ("/run",):
                    return t
                return orig_path(*args)

            # 1) 1080p24 native 1:1 mapping
            rx_1080p24 = {
                "Hactive": "1920", "Vactive": "1080", "Frame Rate": "2398",
                "Interlace": "0", "Color Space": "1-YUV422",
            }
            film_cmds, ll_envs = [], []
            def fake_popen(cmd, **kw):
                if "env" in kw:
                    ll_envs.append(kw["env"])
                else:
                    film_cmds.append(cmd)
                p = Mock()
                p.__enter__ = lambda self_p: p
                p.__exit__ = lambda self_p, *exc: False
                p.wait.return_value = 0
                p.returncode = 0
                return p

            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(foreground, "locked_input", return_value=rx_1080p24), \
                 patch.object(backend, "downstream_edid", return_value=sink_1080_dv12), \
                 patch.object(foreground, "Path", side_effect=patched_path), \
                 patch.object(foreground.tempfile, "TemporaryDirectory", side_effect=lambda **kw: orig_tempdir(dir=tmp)), \
                 patch("nac_output_format.read_dc_cap", return_value=dc_1080), \
                 patch.object(foreground.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(foreground.subprocess, "run", side_effect=lambda cmd, **kw: (film_cmds.append(cmd) if "env" not in kw else ll_envs.append(kw["env"])) or type("R", (), {"returncode": 0})()):
                self.assertEqual(foreground.run_film(), 0)
                self.assertEqual(foreground.run_ll422(t / "player.py"), 0)

            self.assertIn("--setenv=NAC_FRAME_WIDTH=1920", film_cmds[0])
            self.assertIn("--setenv=NAC_FRAME_HEIGHT=1080", film_cmds[0])
            self.assertIn("--setenv=NAC_FRAME_RATE100=2398", film_cmds[0])
            self.assertIn("--setenv=NAC_OUTPUT_WIDTH=1920", film_cmds[0])
            self.assertIn("--setenv=NAC_OUTPUT_HEIGHT=1080", film_cmds[0])

            self.assertEqual(
                (ll_envs[0]["NAC_FRAME_WIDTH"], ll_envs[0]["NAC_FRAME_HEIGHT"],
                 ll_envs[0]["NAC_FRAME_RATE100"], ll_envs[0]["NAC_OUTPUT_WIDTH"],
                 ll_envs[0]["NAC_OUTPUT_HEIGHT"], ll_envs[0]["NAC_LL422_WIRE12"],
                 ll_envs[0]["NAC_LL422_OUTPUT_DEPTH"]),
                ("1920", "1080", "2398", "1920", "1080", "1", "12"),
            )

            # 2) bluray_1080p_hdr_compat: 2160p24 -> 1080p24 scaling disables wire12 even if sink has DV 422 12-bit!
            rx_4k24 = {
                "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2398",
                "Interlace": "0", "Color Space": "1-YUV422",
            }
            film_cmds.clear()
            ll_envs.clear()
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(foreground, "locked_input", return_value=rx_4k24), \
                 patch.object(backend, "downstream_edid", return_value=sink_1080_dv12), \
                 patch.object(foreground, "Path", side_effect=patched_path), \
                 patch.object(foreground.tempfile, "TemporaryDirectory", side_effect=lambda **kw: orig_tempdir(dir=tmp)), \
                 patch("nac_output_format.read_dc_cap", return_value=dc_1080), \
                 patch.dict(os.environ, {"NAC_BLURAY_1080P_HDR_COMPAT": "1", "NAC_LL422_AUDIT_DIR": str(t), "NAC_LL422_WIRE12": "1"}, clear=False), \
                 patch.object(foreground.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(foreground.subprocess, "run", side_effect=lambda cmd, **kw: (film_cmds.append(cmd) if "env" not in kw else ll_envs.append(kw["env"])) or type("R", (), {"returncode": 0})()):
                self.assertEqual(foreground.run_film(), 0)
                self.assertEqual(foreground.run_ll422(t / "player.py"), 0)

            self.assertIn("--setenv=NAC_FRAME_WIDTH=3840", film_cmds[0])
            self.assertIn("--setenv=NAC_FRAME_HEIGHT=2160", film_cmds[0])
            self.assertIn("--setenv=NAC_OUTPUT_WIDTH=1920", film_cmds[0])
            self.assertIn("--setenv=NAC_OUTPUT_HEIGHT=1080", film_cmds[0])
            self.assertEqual(
                (ll_envs[0]["NAC_FRAME_WIDTH"], ll_envs[0]["NAC_FRAME_HEIGHT"],
                 ll_envs[0]["NAC_OUTPUT_WIDTH"], ll_envs[0]["NAC_OUTPUT_HEIGHT"],
                 ll_envs[0]["NAC_LL422_WIRE12"], ll_envs[0]["NAC_LL422_EQUAL_LOOKUP"],
                 ll_envs[0]["NAC_LL422_TWO_PAIRS"], ll_envs[0]["NAC_LL422_CACHED_PANEL"],
                 ll_envs[0]["NAC_LL422_FILM_TILES"], ll_envs[0]["NAC_LL422_OUTPUT_DEPTH"],
                 ll_envs[0]["NAC_TX_COLORSPACE"], ll_envs[0]["NAC_TX_COLORDEPTH"]),
                ("3840", "2160", "1920", "1080", "0", "0", "0", "0", "0", "10", "2", "10"),
            )

            # 3) 2K 2560x1440@25Hz: 1:1 on 2K sink, scaled to 1080p on 1080p-only sink, and 50/60Hz rejection
            rx_2k25 = {
                "Hactive": "2560", "Vactive": "1440", "Frame Rate": "2500",
                "Interlace": "0", "Color Space": "1-YUV422",
            }
            # Build a real 256-byte 2K EDID by adding a 2560x1440@25Hz DTD to sink_1080_10's base block
            b2k = bytearray(sink_1080_10)
            dtd2k = bytearray(18)
            struct.pack_into("<H", dtd2k, 0, 10100)  # 101.00 MHz -> (2560+160)*(1440+45)*25 = 100.98 MHz
            dtd2k[2] = 2560 & 0xFF
            dtd2k[3] = 160 & 0xFF
            dtd2k[4] = ((2560 >> 8) << 4) | (160 >> 8)
            dtd2k[5] = 1440 & 0xFF
            dtd2k[6] = 45 & 0xFF
            dtd2k[7] = ((1440 >> 8) << 4) | (45 >> 8)
            dtd2k[17] = 0x1E
            b2k[54:72] = dtd2k
            b2k[127] = (-sum(b2k[:127])) & 0xFF
            sink_2k = bytes(b2k)
            ll_envs.clear()
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(foreground, "locked_input", return_value=rx_2k25), \
                 patch.object(backend, "downstream_edid", return_value=sink_2k), \
                 patch.object(foreground, "Path", side_effect=patched_path), \
                 patch.object(foreground.tempfile, "TemporaryDirectory", side_effect=lambda **kw: orig_tempdir(dir=tmp)), \
                 patch("nac_output_format.read_dc_cap", return_value=dc_1080), \
                 patch.object(foreground.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(foreground.subprocess, "run", side_effect=lambda cmd, **kw: ll_envs.append(kw["env"]) or type("R", (), {"returncode": 0})()):
                self.assertEqual(foreground.run_ll422(t / "player.py"), 0)
            self.assertEqual((ll_envs[0]["NAC_FRAME_WIDTH"], ll_envs[0]["NAC_FRAME_HEIGHT"],
                              ll_envs[0]["NAC_FRAME_RATE100"], ll_envs[0]["NAC_OUTPUT_WIDTH"],
                              ll_envs[0]["NAC_OUTPUT_HEIGHT"]),
                             ("2560", "1440", "2500", "2560", "1440"))

            ll_envs.clear()
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(foreground, "locked_input", return_value=rx_2k25), \
                 patch.object(backend, "downstream_edid", return_value=sink_1080_10), \
                 patch.object(foreground, "Path", side_effect=patched_path), \
                 patch.object(foreground.tempfile, "TemporaryDirectory", side_effect=lambda **kw: orig_tempdir(dir=tmp)), \
                 patch("nac_output_format.read_dc_cap", return_value=dc_1080), \
                 patch.object(foreground.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(foreground.subprocess, "run", side_effect=lambda cmd, **kw: ll_envs.append(kw["env"]) or type("R", (), {"returncode": 0})()):
                self.assertEqual(foreground.run_ll422(t / "player.py"), 0)
            self.assertEqual((ll_envs[0]["NAC_OUTPUT_WIDTH"], ll_envs[0]["NAC_OUTPUT_HEIGHT"]),
                             ("1920", "1080"))

            for high_hz in ("5000", "6000"):
                with patch.object(foreground, "locked_input", return_value=dict(rx_1080p24, **{"Frame Rate": high_hz})):
                    self.assertEqual(foreground.run_film(), 1)
                    self.assertEqual(foreground.run_ll422(t / "player.py"), 1)

    def test_plane_commit_and_output_pool_multires_and_compat_scaling(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            for in_w, in_h, out_w, out_h in (
                (1920, 1080, 1920, 1080),
                (2560, 1440, 2560, 1440),
                (3840, 2160, 3840, 2160),
                (3840, 2160, 1920, 1080),  # bluray_1080p_hdr_compat hardware plane 44 scale
            ):
                with self.subTest(in_w=in_w, in_h=in_h, out_w=out_w, out_h=out_h):
                    afbc_hdr = ((in_w // 32) * (in_h // 8) * 16 + 1023) // 1024 * 1024
                    expected_size = in_w * in_h * 4 + afbc_hdr
                    bufs = []
                    for j in range(2):
                        p = t / f"fb_{in_w}_{out_w}_{j}.bin"
                        p.write_bytes(b"\x00")
                        os.truncate(p, expected_size)
                        bufs.append(open(p, "r+b"))

                    add_calls = []
                    class FakeLibDrm:
                        class _Fn:
                            def __init__(self, cb):
                                self.cb = cb
                                self.argtypes = []
                            def __call__(self, *args):
                                return self.cb(*args)
                        def __init__(self):
                            self.next_fb = 500
                            self.drmPrimeFDToHandle = self._Fn(self._prime)
                            self.drmModeAddFB2 = self._Fn(self._add)
                            self.drmModeAddFB2WithModifiers = self._Fn(self._add_mod)
                        def _prime(self, drm_fd, fd, handle_ptr):
                            C.cast(handle_ptr, C.POINTER(C.c_uint32))[0] = 77
                            return 0
                        def _add(self, *args):
                            return 1
                        def _add_mod(self, drm_fd, w, h, fmt, handles, pitches, offsets, mods, fb_ptr, flags):
                            add_calls.append((w, h, pitches[0], mods[0], flags))
                            self.next_fb += 1
                            C.cast(fb_ptr, C.POINTER(C.c_uint32))[0] = self.next_fb
                            return 0

                    try:
                        with patch.object(presentation.C, "CDLL", return_value=FakeLibDrm()), \
                             patch.object(presentation.fcntl, "ioctl", return_value=0):
                            fbs = presentation.register_output_pool(
                                3, [b.fileno() for b in bufs],
                                presentation.AFBC_32X8_SPLIT_SPARSE,
                                width=in_w, height=in_h,
                            )
                        self.assertEqual(len(fbs), 2)
                        self.assertEqual(add_calls, [
                            (in_w, in_h, in_w * 4, presentation.AFBC_32X8_SPLIT_SPARSE, 2),
                            (in_w, in_h, in_w * 4, presentation.AFBC_32X8_SPLIT_SPARSE, 2),
                        ])

                        prop_names = [
                            "CRTC_ID", "FB_ID", "SRC_X", "SRC_Y", "SRC_W", "SRC_H",
                            "CRTC_X", "CRTC_Y", "CRTC_W", "CRTC_H", "zpos",
                        ]
                        props = {name: idx + 1 for idx, name in enumerate(prop_names)}
                        captured_atomic = []
                        def fake_ioctl(fd, req, arg):
                            flags, n_obj, objs_ptr, cnts_ptr, ids_ptr, vals_ptr, _, _ = struct.unpack("=II6Q", arg)
                            cnt = C.c_uint32.from_address(cnts_ptr).value
                            ids = (C.c_uint32 * cnt).from_address(ids_ptr)
                            vals = (C.c_uint64 * cnt).from_address(vals_ptr)
                            rev = {v: k for k, v in props.items()}
                            captured_atomic.append({rev[ids[i]]: vals[i] for i in range(cnt)})
                            return 0

                        commit = presentation.PlaneCommit(
                            3, 44, 92, props, fbs, 1,
                            src_width=in_w, src_height=in_h,
                            crtc_width=out_w, crtc_height=out_h,
                        )
                        with patch.object(presentation.fcntl, "ioctl", side_effect=fake_ioctl):
                            commit.check(0)
                        self.assertEqual(captured_atomic[0]["SRC_W"], in_w << 16)
                        self.assertEqual(captured_atomic[0]["SRC_H"], in_h << 16)
                        self.assertEqual(captured_atomic[0]["CRTC_W"], out_w)
                        self.assertEqual(captured_atomic[0]["CRTC_H"], out_h)
                        self.assertEqual(captured_atomic[0]["FB_ID"], fbs[0])
                    finally:
                        for b in bufs:
                            b.close()

    def test_display_owner_and_transport_vic_and_panel_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            tx_dir = t / "tx"
            tx_dir.mkdir()
            (tx_dir / "dc_cap").write_text("444,10bit\n422,12bit\nrgb,8bit\n")

            good_modes = [
                (1920, 1080, 24, "VIC: 32 1920x1080p24hz"),
                (1920, 1080, 25, "VIC: 33 1920x1080p25hz"),
                (1920, 1080, 30, "VIC: 34 1920x1080p30hz"),
                (2560, 1440, 24, "VIC: 0 2560x1440p24hz"),
                (2560, 1440, 25, "VIC: 0 2560x1440p25hzV"),
                (2560, 1440, 30, "VIC: 0 2560x1440p30hz"),
                (3840, 2160, 24, "VIC: 93 3840x2160p24hz"),
                (3840, 2160, 25, "VIC: 94 3840x2160p25hz"),
                (3840, 2160, 30, "VIC: 95 3840x2160p30hz"),
            ]
            for w, h, hz, vic_line in good_modes:
                (tx_dir / "config").write_text(
                    f"{vic_line}\nColour depth: 10-bit\nColourspace: YUV444\nEOTF: SDR\nColourimetry: BT.2020\n"
                )
                (tx_dir / "hdmitx_pkt_dump").write_text(
                    "AVI.colorspace: 444\nAVI.colorimetry: Extended\nAVI.extended_colorimetry: BT.2020\n"
                )
                with patch.object(display_owner, "fields", lambda p: backend.fields(tx_dir / "config") if "config" in str(p) else {}), \
                     patch.object(display_owner.time, "sleep", lambda _: None), \
                     patch.object(transport, "TX", tx_dir):
                    display_owner.wait_output("SDR", lambda: True, wire_primaries="bt2020", out_w=w, out_h=h, hz_tag=hz)
                    ok, _, _ = transport.check_signal(10, "444", "bt2020", out_w=w, out_h=h, hz_tag=hz)
                    self.assertTrue(ok, vic_line)

            # Reject 50/60Hz or mismatched resolution
            for bad_vic in ("VIC: 16 1920x1080p60hz", "VIC: 96 3840x2160p50hz", "VIC: 93 3840x2160p24hz"):
                (tx_dir / "config").write_text(
                    f"{bad_vic}\nColour depth: 10-bit\nColourspace: YUV444\nEOTF: SDR\nColourimetry: BT.2020\n"
                )
                with patch.object(transport, "TX", tx_dir):
                    ok, _, _ = transport.check_signal(10, "444", "bt2020", out_w=1920, out_h=1080, hz_tag=24)
                    self.assertFalse(ok, bad_vic)

            # Panel buffer accepts 1080p, 2K, 4K with exact out_w * 4 pitch and computes valid rects
            for out_w, out_h, exp_rect in (
                (1920, 1080, (48, 504, 1632, 528)),
                (2560, 1440, (48, 864, 1632, 528)),
                (3840, 2160, (96, 1008, 3264, 1056)),
            ):
                primary = t / f"primary_{out_w}.bin"
                primary.write_bytes(b"\x00")
                os.truncate(primary, out_w * 4 * out_h)
                fake_m = types.SimpleNamespace(
                    active=lambda *a: None, bind=lambda *a: None, error=lambda: 0,
                    carrier_program=1, video_carrier_program=2, program=lambda *a: None,
                    carrier_width=out_w, carrier_height=out_h,
                )
                def fake_gl(name, *a):
                    if name == "glGetUniformLocation":
                        return lambda prog, key: 0
                    if name == "glGenTextures":
                        return lambda n, ptr: C.cast(ptr, C.POINTER(C.c_uint))[0].__class__ and None
                    return lambda *args: None
                with open(primary, "r+b") as fd_obj, ExitStack() as st:
                    up = panel_buf.panel_upload(
                        st, fake_gl, fake_m, fd_obj.fileno(),
                        (out_w, out_h, out_w * 4, 0), t / f"dmg_{out_w}", cached=True,
                    )
                    self.assertEqual(len(fake_m.panel_tiles), 5)
                    self.assertEqual(panel_buf.panel_rect(out_w, out_h)[:4], exp_rect)
                    with self.assertRaises(ValueError):
                        panel_buf.panel_upload(
                            st, fake_gl, fake_m, fd_obj.fileno(),
                            (out_w, out_h, out_w * 4 + 64, 0), t / f"dmg_bad_{out_w}", cached=True,
                        )

                # Shadow geometry matches panel_rect
                with patch.dict(os.environ, {"NAC_OUTPUT_WIDTH": str(out_w), "NAC_OUTPUT_HEIGHT": str(out_h)}, clear=False):
                    sh = runpy.run_path(str(PLAYER / "nac_ll422_panel_shadow.py"))
                    self.assertEqual((sh["X"], sh["Y"], sh["W"], sh["H"]), exp_rect)

    def test_reader_hashes_and_multires_instrumentation(self):
        reader = HERE / "foreground-reader.py"
        reader_bytes = reader.read_bytes()
        reader_text = reader_bytes.decode()
        sha = hashlib.sha256(reader_bytes).hexdigest()

        with patch.dict(sys.modules, {"numpy": types.ModuleType("numpy")}):
            bench = runpy.run_path(str(PLAYER / "bench-ll422-chain.py"))
        self.assertIn(sha, bench["READER_HASHES"])

        for w, h in ((1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(w=w, h=h):
                for mode in ("daily", "pair"):
                    for output12 in (False, True):
                        inst = bench["instrument"](reader_text, mode, output12=output12)
                        compile(inst, str(reader), "exec")
                inst_carrier = carrier.instrument_carrier(
                    bench["instrument"](reader_text, "pair", output12=False),
                    split_panel=True,
                )
                compile(inst_carrier, str(reader), "exec")

                # Verify dynamic shader string instantiation (CACHE_VERTEX / ANALYSIS_SHADER / carrier_shader)
                ns = _extract_reader_defs(reader, w, h)
                self.assertIn(f"h%{w}u", ns["CACHE_VERTEX"])
                self.assertIn(f"*{h}u", ns["CACHE_VERTEX"])
                self.assertNotIn("3840u" if w != 3840 else "IMPOSSIBLE", ns["CACHE_VERTEX"])
                self.assertNotIn("2160u" if h != 2160 else "IMPOSSIBLE", ns["CACHE_VERTEX"])
                atlas_stub = "out vec4 result;\nvoid main(){\nivec2 xy=ivec2(gl_FragCoord.xy);\n}"
                glsl = carrier.carrier_shader(atlas_stub, paired=True, panel=True, reuse_equal=True, primaries="bt2020")
                self.assertIn("uniform int carrierBt709;", glsl)

    def test_ll422_chain_probe_c_multires_and_arm64_build(self):
        probe_c = REPO / "src/gpu/placebo/ll422-chain-probe.c"
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            inc = t / "include/libplacebo/shaders"
            inc.mkdir(parents=True)
            (t / "include/libplacebo/opengl.h").write_text(r"""
#pragma once
#include <stdbool.h>
#include <stddef.h>
typedef void (*pl_voidfunc_t)(void);
typedef struct pl_log_t *pl_log;
typedef struct pl_cache_t *pl_cache;
typedef struct pl_gpu_t { struct { int compute; } glsl; struct { int max_ssbo_size; } limits; } *pl_gpu;
typedef struct pl_opengl_t { pl_gpu gpu; } *pl_opengl;
struct pl_opengl_params { pl_voidfunc_t (*get_proc_addr)(const char *); int no_compute; };
#define pl_opengl_params(...) (&(struct pl_opengl_params){ __VA_ARGS__ })
struct pl_tex_params { int w, h; int sampleable; };
typedef struct pl_tex_t { struct pl_tex_params params; } *pl_tex;
struct pl_opengl_wrap_params { unsigned texture, target, iformat; int width, height; };
#define PL_API_VER 387
#define PL_LOG_INFO 3
pl_log pl_log_create(int, const void *);
void pl_log_destroy(pl_log *);
#define pl_log_params(...) ((const void *)0)
void pl_log_simple(void);
pl_opengl pl_opengl_create(pl_log, const struct pl_opengl_params *);
void pl_opengl_destroy(pl_opengl *);
pl_tex pl_opengl_wrap(pl_gpu, const struct pl_opengl_wrap_params *);
void pl_tex_destroy(pl_gpu, pl_tex *);
pl_cache pl_cache_create(const void *);
void pl_cache_destroy(pl_cache *);
#define pl_cache_params(...) ((const void *)0)
int pl_cache_load_file(pl_cache, void *);
int pl_cache_save_file(pl_cache, void *);
void pl_gpu_set_cache(pl_gpu, pl_cache);
""")
            (t / "include/libplacebo/cache.h").write_text("#pragma once\n")
            (t / "include/libplacebo/tone_mapping.h").write_text(
                "#pragma once\n#include <stddef.h>\n#include <libplacebo/shaders/colorspace.h>\n"
                "#define PL_TONE_MAP_CONSTANTS .knee_adaptation = 0.4f\n"
                "struct pl_tone_map_constants { float knee_adaptation; };\n"
                "struct pl_tone_map_function;\n"
                "struct pl_tone_map_params { const struct pl_tone_map_function *function; struct pl_tone_map_constants constants; enum pl_hdr_scaling input_scaling, output_scaling; size_t lut_size; float input_min, input_max, input_avg, output_min, output_max; void *priv; };\n"
                "struct pl_tone_map_function { const char *name, *description; int scaling; void (*map)(float *, const struct pl_tone_map_params *); void *priv; };\n"
                "extern const struct pl_tone_map_function pl_tone_map_spline;\n"
            )
            (t / "include/libplacebo/shaders/lut.h").write_text(
                "#pragma once\n#include <stdint.h>\n"
                "struct pl_custom_lut { uint64_t signature; int size[3]; const float *data; };\n"
            )
            (t / "include/libplacebo/shaders/colorspace.h").write_text(r"""
#pragma once
#include <stdbool.h>
enum pl_color_system { PL_COLOR_SYSTEM_BT_601, PL_COLOR_SYSTEM_BT_709, PL_COLOR_SYSTEM_BT_2020_NC };
enum pl_color_levels { PL_COLOR_LEVELS_LIMITED = 1 };
enum pl_color_primaries { PL_COLOR_PRIM_BT_709 = 1, PL_COLOR_PRIM_BT_2020 = 9, PL_COLOR_PRIM_DISPLAY_P3 = 12 };
enum pl_color_transfer { PL_COLOR_TRC_BT_1886 = 1, PL_COLOR_TRC_GAMMA22 = 4, PL_COLOR_TRC_GAMMA24 = 5, PL_COLOR_TRC_LINEAR = 8 };
enum pl_hdr_scaling { PL_HDR_NITS, PL_HDR_PQ };
struct pl_bit_encoding { int sample_depth, color_depth; };
struct pl_color_repr { enum pl_color_system sys; enum pl_color_levels levels; struct pl_bit_encoding bits; };
struct pl_hdr_metadata {
    struct { float x, y; } prim[4];
    float min_luma, max_luma, max_cll, max_fall, scene_avg, max_pq_y, avg_pq_y, scene_max[3];
    struct { float target_luma, knee_x, knee_y; int num_anchors; float anchors[9]; } ootf;
};
struct pl_color_space { enum pl_color_primaries primaries; enum pl_color_transfer transfer; struct pl_hdr_metadata hdr; };
static const struct pl_color_space pl_color_space_hdr10 = { .primaries = PL_COLOR_PRIM_BT_2020 };
static const struct pl_color_repr pl_color_repr_rgb = {0};
#define PL_COLOR_HDR_BLACK 1e-7f
#define PL_INTENT_RELATIVE_COLORIMETRIC 0
typedef struct { float m[3][3]; } pl_matrix3x3;
typedef struct { pl_matrix3x3 mat; float c[3]; } pl_transform3x3;
const void *pl_raw_primaries_get(enum pl_color_primaries);
pl_matrix3x3 pl_get_color_mapping_matrix(const void *, const void *, int);
struct pl_color_adjustment { float gamma; };
static const struct pl_color_adjustment pl_color_adjustment_neutral = { .gamma = 1.0f };
struct pl_color_map_params { const void *tone_mapping_function; int lut_size; };
static const struct pl_color_map_params pl_color_map_default_params = {0};
struct pl_dither_params { int dummy; };
static const struct pl_dither_params pl_dither_default_params = {0};
struct pl_peak_detect_params { int dummy; };
static const struct pl_peak_detect_params pl_peak_detect_default_params = {0};
typedef struct pl_shader_t *pl_shader;
typedef struct pl_shader_obj_t *pl_shader_obj;
struct pl_color_decode_params {
    const struct pl_color_repr *repr;
    enum pl_color_primaries primaries;
    const struct pl_color_adjustment *color_adjustment;
};
struct pl_color_map_args_s {
    struct pl_color_space src, dst;
    pl_shader_obj *state;
};
void pl_shader_obj_destroy(pl_shader_obj *);
void pl_color_space_infer_map(const struct pl_color_space *, struct pl_color_space *);
const void *pl_find_tone_map_function(const char *);
pl_transform3x3 pl_color_repr_decode_ex(struct pl_color_repr *, const void *);
void pl_hdr_metadata_merge(struct pl_hdr_metadata *, const struct pl_hdr_metadata *);
float pl_hdr_rescale(enum pl_hdr_scaling, enum pl_hdr_scaling, float);
void pl_reset_detected_peak(pl_shader_obj);
int pl_get_detected_hdr_metadata(pl_shader_obj, struct pl_hdr_metadata *);
enum pl_color_system pl_color_system_guess_ycbcr(int, int);
enum pl_color_primaries pl_color_primaries_guess(int, int);
#define pl_color_decode_args(...) (&(struct pl_color_decode_params){ __VA_ARGS__ })
void pl_shader_decode_color_ex(pl_shader, const struct pl_color_decode_params *);
int pl_shader_detect_peak(pl_shader, struct pl_color_space, pl_shader_obj *, const struct pl_peak_detect_params *);
#define pl_color_map_args(...) (&(struct pl_color_map_args_s){ __VA_ARGS__ })
void pl_shader_color_map_ex(pl_shader, const struct pl_color_map_params *, const struct pl_color_map_args_s *);
""")
            (t / "include/libplacebo/renderer.h").write_text(r"""
#pragma once
#include <libplacebo/opengl.h>
#include <libplacebo/shaders/colorspace.h>
struct pl_custom_lut;
enum pl_lut_type { PL_LUT_UNKNOWN = 0, PL_LUT_NATIVE = 1 };
struct pl_plane { pl_tex texture; int components; int component_mapping[4]; };
struct pl_frame { int num_planes; struct pl_plane planes[4]; struct pl_color_space color; struct pl_color_repr repr; const struct pl_custom_lut *lut; enum pl_lut_type lut_type; };
struct pl_hook_params { pl_shader sh; struct pl_color_repr repr; struct pl_color_space color; int components; int rect; };
struct pl_hook_res { bool failed; int output; pl_shader sh; struct pl_color_repr repr; struct pl_color_space color; int components; int rect; };
#define PL_HOOK_OUTPUT 1
#define PL_HOOK_RGB_INPUT 2
#define PL_HOOK_SIG_COLOR 1
struct pl_hook { int stages, input; struct pl_hook_res (*hook)(void *, const struct pl_hook_params *); void *priv; unsigned signature; };
struct pl_render_params { const struct pl_color_map_params *color_map_params; const struct pl_peak_detect_params *peak_detect_params;
    const struct pl_color_adjustment *color_adjustment; const struct pl_dither_params *dither_params; const struct pl_hook **hooks; int num_hooks; };
static const struct pl_render_params pl_render_fast_params = {0};
struct pl_render_errors { int errors; };
typedef struct pl_renderer_t *pl_renderer;
pl_renderer pl_renderer_create(pl_log, pl_gpu);
void pl_renderer_destroy(pl_renderer *);
int pl_render_image(pl_renderer, const struct pl_frame *, const struct pl_frame *, const struct pl_render_params *);
struct pl_render_errors pl_renderer_get_errors(pl_renderer);
int pl_renderer_get_hdr_metadata(pl_renderer, struct pl_hdr_metadata *);
void pl_renderer_reset(pl_renderer);
""")
            (t / "include/libplacebo/dispatch.h").write_text(r"""
#pragma once
#include <libplacebo/shaders/colorspace.h>
typedef struct pl_dispatch_t *pl_dispatch;
struct pl_dispatch_params { pl_shader *shader; pl_tex target; };
struct pl_dispatch_compute_params { pl_shader *shader; int width, height; };
#define pl_dispatch_params(...) (&(struct pl_dispatch_params){ __VA_ARGS__ })
#define pl_dispatch_compute_params(...) (&(struct pl_dispatch_compute_params){ __VA_ARGS__ })
pl_dispatch pl_dispatch_create(pl_log, pl_gpu);
void pl_dispatch_destroy(pl_dispatch *);
pl_shader pl_dispatch_begin(pl_dispatch);
void pl_dispatch_abort(pl_dispatch, pl_shader *);
int pl_dispatch_finish(pl_dispatch, const struct pl_dispatch_params *);
int pl_dispatch_compute(pl_dispatch, const struct pl_dispatch_compute_params *);
""")
            (t / "include/libplacebo/shaders/custom.h").write_text(r"""
#pragma once
#include <libplacebo/shaders/colorspace.h>
enum { PL_SHADER_SIG_COLOR = 1, PL_DESC_SAMPLED_TEX = 1, PL_TEX_SAMPLE_NEAREST = 0, PL_TEX_SAMPLE_LINEAR = 1 };
struct pl_var { const char *name; int type, dim_v, dim_m; };
struct pl_shader_var { struct pl_var var; const void *data; bool dynamic; };
static inline struct pl_var pl_var_float(const char *n) { return (struct pl_var){ .name = n, .dim_v = 1, .dim_m = 1 }; }
static inline struct pl_var pl_var_int(const char *n) { return (struct pl_var){ .name = n, .dim_v = 1, .dim_m = 1 }; }
static inline struct pl_var pl_var_vec3(const char *n) { return (struct pl_var){ .name = n, .dim_v = 3, .dim_m = 1 }; }
static inline struct pl_var pl_var_mat3(const char *n) { return (struct pl_var){ .name = n, .dim_v = 3, .dim_m = 3 }; }
struct pl_shader_desc { struct { const char *name; int type; } desc; struct { pl_tex object; int sample_mode; } binding; };
struct pl_custom_shader { int input, output, output_w, output_h, num_descriptors, num_variables;
    const struct pl_shader_desc *descriptors; const struct pl_shader_var *variables; const char *header, *body; };
bool pl_shader_custom(pl_shader, const struct pl_custom_shader *);
""")
            (t / "include/libplacebo/shaders/sampling.h").write_text(r"""
#pragma once
#include <libplacebo/shaders/colorspace.h>
struct pl_sample_src { pl_tex tex; };
#define pl_sample_src(...) (&(struct pl_sample_src){ __VA_ARGS__ })
int pl_shader_sample_direct(pl_shader, const struct pl_sample_src *);
""")
            harness = t / "probe_harness.c"
            harness.write_text(r"""
#include <assert.h>
#include <stdlib.h>
#include <stdio.h>
#include "libplacebo/opengl.h"
#include "libplacebo/cache.h"
#include "libplacebo/renderer.h"
#include "libplacebo/tone_mapping.h"
#include "libplacebo/shaders/colorspace.h"
#include "libplacebo/dispatch.h"
#include "libplacebo/shaders/custom.h"
#include "libplacebo/shaders/sampling.h"

int last_wrap_w, last_wrap_h, last_compute_w, last_compute_h, last_dst_w, last_dst_h;
unsigned last_wrap_tex;
const struct pl_tone_map_function pl_tone_map_spline = { .name = "spline" };

pl_log pl_log_create(int a, const void *b) { (void)a; (void)b; return (pl_log)calloc(1, 8); }
void pl_log_destroy(pl_log *l) { free(*l); *l = NULL; }
void pl_log_simple(void) {}
pl_opengl pl_opengl_create(pl_log l, const struct pl_opengl_params *p) {
    (void)l; (void)p;
    pl_opengl gl = calloc(1, sizeof(*gl));
    gl->gpu = calloc(1, sizeof(*gl->gpu));
    gl->gpu->glsl.compute = 1;
    gl->gpu->limits.max_ssbo_size = 1024;
    return gl;
}
void pl_opengl_destroy(pl_opengl *g) { if (*g) { free((*g)->gpu); free(*g); *g = NULL; } }
pl_tex pl_opengl_wrap(pl_gpu g, const struct pl_opengl_wrap_params *p) {
    (void)g;
    pl_tex tex = calloc(1, sizeof(*tex));
    tex->params.w = p->width;
    tex->params.h = p->height;
    tex->params.sampleable = 1;
    last_wrap_w = p->width;
    last_wrap_h = p->height;
    last_wrap_tex = p->texture;
    if (p->texture == 999) { last_dst_w = p->width; last_dst_h = p->height; }
    return tex;
}
void pl_tex_destroy(pl_gpu g, pl_tex *t) { (void)g; free(*t); *t = NULL; }
pl_cache pl_cache_create(const void *p) { (void)p; return NULL; }
void pl_cache_destroy(pl_cache *c) { (void)c; }
int pl_cache_load_file(pl_cache c, void *f) { (void)c; (void)f; return 0; }
int pl_cache_save_file(pl_cache c, void *f) { (void)c; (void)f; return 0; }
void pl_gpu_set_cache(pl_gpu g, pl_cache c) { (void)g; (void)c; }
void pl_shader_obj_destroy(pl_shader_obj *o) { (void)o; }
void pl_color_space_infer_map(const struct pl_color_space *s, struct pl_color_space *d) { (void)s; d->hdr.max_luma = 100; d->hdr.min_luma = 0.005f; }
const void *pl_find_tone_map_function(const char *n) { (void)n; return &pl_tone_map_spline; }
const void *pl_raw_primaries_get(enum pl_color_primaries p) { (void)p; return NULL; }
pl_matrix3x3 pl_get_color_mapping_matrix(const void *a, const void *b, int i) { (void)a; (void)b; (void)i; return (pl_matrix3x3){ .m = {{1,0,0},{0,1,0},{0,0,1}} }; }
pl_transform3x3 pl_color_repr_decode_ex(struct pl_color_repr *r, const void *x) { (void)r; (void)x; pl_transform3x3 t = {0}; return t; }
void pl_hdr_metadata_merge(struct pl_hdr_metadata *a, const struct pl_hdr_metadata *b) { (void)a; (void)b; }
float pl_hdr_rescale(enum pl_hdr_scaling a, enum pl_hdr_scaling b, float v) { (void)a; (void)b; return v; }
void pl_reset_detected_peak(pl_shader_obj o) { (void)o; }
int pl_get_detected_hdr_metadata(pl_shader_obj o, struct pl_hdr_metadata *m) { (void)o; (void)m; return 1; }
enum pl_color_system pl_color_system_guess_ycbcr(int w, int h) { (void)w; (void)h; return PL_COLOR_SYSTEM_BT_2020_NC; }
enum pl_color_primaries pl_color_primaries_guess(int w, int h) { (void)w; (void)h; return PL_COLOR_PRIM_BT_2020; }
void pl_shader_decode_color_ex(pl_shader s, const struct pl_color_decode_params *a) { (void)s; (void)a; }
int pl_shader_detect_peak(pl_shader s, struct pl_color_space c, pl_shader_obj *o, const struct pl_peak_detect_params *p) { (void)s; (void)c; (void)o; (void)p; return 1; }
void pl_shader_color_map_ex(pl_shader s, const struct pl_color_map_params *m, const struct pl_color_map_args_s *a) { (void)s; (void)m; (void)a; }
pl_renderer pl_renderer_create(pl_log l, pl_gpu g) { (void)l; (void)g; return (pl_renderer)calloc(1, 8); }
void pl_renderer_destroy(pl_renderer *r) { free(*r); *r = NULL; }
int pl_render_image(pl_renderer r, const struct pl_frame *s, const struct pl_frame *d, const struct pl_render_params *p) { (void)r; (void)s; (void)d; (void)p; return 1; }
struct pl_render_errors pl_renderer_get_errors(pl_renderer r) { (void)r; struct pl_render_errors e = {0}; return e; }
int pl_renderer_get_hdr_metadata(pl_renderer r, struct pl_hdr_metadata *m) { (void)r; m->max_pq_y = 0.7f; return 1; }
void pl_renderer_reset(pl_renderer r) { (void)r; }
pl_dispatch pl_dispatch_create(pl_log l, pl_gpu g) { (void)l; (void)g; return (pl_dispatch)calloc(1, 8); }
void pl_dispatch_destroy(pl_dispatch *d) { free(*d); *d = NULL; }
pl_shader pl_dispatch_begin(pl_dispatch d) { (void)d; return (pl_shader)calloc(1, 8); }
void pl_dispatch_abort(pl_dispatch d, pl_shader *s) { (void)d; free(*s); *s = NULL; }
int pl_dispatch_finish(pl_dispatch d, const struct pl_dispatch_params *p) { (void)d; (void)p; return 1; }
int pl_dispatch_compute(pl_dispatch d, const struct pl_dispatch_compute_params *p) {
    (void)d;
    last_compute_w = p->width;
    last_compute_h = p->height;
    free(*p->shader); *p->shader = NULL;
    return 1;
}
bool pl_shader_custom(pl_shader s, const struct pl_custom_shader *c) { (void)s; (void)c; return true; }
int pl_shader_sample_direct(pl_shader s, const struct pl_sample_src *src) { (void)s; (void)src; return 1; }
""")
            stub_c = t / "probe_test.c"
            stub_c.write_text(f'#include <assert.h>\n#include "{probe_c}"\n' + r"""
extern int last_wrap_w, last_wrap_h, last_compute_w, last_compute_h, last_dst_w, last_dst_h;
int main(void) {
    const int dims[3][2] = {{1920, 1080}, {2560, 1440}, {3840, 2160}};
    for (int i = 0; i < 3; i++) {
        int w = dims[i][0], h = dims[i][1];
        struct mapper *m = night_arc_create(NULL, 1, 2, w, h, 100.0f);
        assert(m != NULL);
        assert(night_arc_prepare_native_peak(m, 3) == 1);
        assert(nac_probe_input12(m, 10, 1) == 1);
        assert(last_wrap_w == w / 2 && last_wrap_h == h);
        assert(nac_probe_pair_peak(m) == 1);
        assert(last_compute_w == w && last_compute_h == h);
        pl_renderer ref = nac_probe_ref_create(m);
        float res[6] = {0};
        assert(nac_probe_full(ref, m, 999, res) == 1);
        assert(last_dst_w == w && last_dst_h == h);
        assert(nac_probe_input12(m, 11, 0) == 1);
        assert(last_wrap_w == w && last_wrap_h == h);
        nac_probe_ref_destroy(ref);
        night_arc_destroy(m);
    }
    return 0;
}
""")
            bin_path = t / "probe_unit"
            subprocess.run(
                ["cc", "-std=c11", "-Wall", "-Werror", "-O2",
                 "-I", str(t / "include"), "-I", str(REPO / "src/gpu/placebo"),
                 str(harness), str(stub_c),
                 str(REPO / "src/gpu/placebo/scene-stats.c"),
                 str(REPO / "src/gpu/placebo/nac_dvcurve.c"),
                 "-lm", "-o", str(bin_path)],
                check=True,
            )
            subprocess.run([str(bin_path)], check=True)

        artifacts_dir = Path(
            os.environ.get("NAC_ARTIFACTS_DIR")
            or (REPO.parent / "nac-recovered/candidate-08-artifacts")
        )
        arm64_chain = artifacts_dir / "player/chain.so"
        tc = Path(
            os.environ.get("NIGHT_ARC_CE_TOOLCHAIN")
            or (REPO.parent / "nac-recovered/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22/toolchain")
        )
        nm = tc / "bin/aarch64-libreelec-linux-gnu-nm"
        try:
            has_arm64 = arm64_chain.is_file() and nm.exists()
        except OSError:
            has_arm64 = False
        if has_arm64:
            info = subprocess.check_output(["file", str(arm64_chain)], text=True)
            self.assertIn("ARM aarch64", info)
            nm_env = {**os.environ, "LD_LIBRARY_PATH": f"{tc}/x86_64-linux-gnu/aarch64-libreelec-linux-gnu/lib:{tc}/lib"}
            syms = subprocess.check_output([str(nm), "-D", "--defined-only", str(arm64_chain)], text=True, env=nm_env)
            for req in ("nac_probe_input12", "nac_probe_pair_peak", "nac_probe_full", "nac_set_sdr_gamut", "nac_set_output_bit_depth"):
                self.assertRegex(syms, rf"\bT {req}\b")


if __name__ == "__main__":
    unittest.main()
