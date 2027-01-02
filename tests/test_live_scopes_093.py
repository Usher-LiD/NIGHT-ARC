#!/usr/bin/env python3
"""End-to-end verification suite for NIGHT ARC Candidate-09.3:
Full-Stack Live Telemetry Scopes, Kernel Dual-Source Histogram, C Pixel Unpacker,
12-bit wire12 Mini HUD Scissor & 81^3 Tetrahedral Preservation, and Web/OSD UI.
"""
from pathlib import Path
from unittest.mock import patch
import ctypes
import importlib.util
import json
import mmap
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = REPO_ROOT / "src/runtime"
PLAYER_DIR = RUNTIME_DIR / "player"
WEB_DIR = RUNTIME_DIR / "lan-console"
for _p in (RUNTIME_DIR, PLAYER_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Install PIL host shim on headless CI containers before importing overlay/settings
_CHK08_MOD = _load_mod("chk08_sim", RUNTIME_DIR / "check-candidate-08.py")

import backend
import overlay
import settings
import ui_language
import ui_status


def _compile_host_scope_c_so(out_dir: Path) -> Path:
    """Compile mapper.c scope helpers + nac_dvcurve.c on host x86_64 with -Wall -Werror.
    Uses real upstream libplacebo v7.387.0 when accessible, or self-contained C stubs in non-root CI.
    """
    try:
        return _CHK08_MOD._compile_host_vpp_libplacebo_so(out_dir)
    except unittest.SkipTest:
        pass
    stub_inc = out_dir / "stub_inc"
    (stub_inc / "libplacebo/shaders").mkdir(parents=True, exist_ok=True)
    (stub_inc / "libplacebo/shaders/lut.h").write_text(
        "#pragma once\n"
        "typedef void *pl_log;\n"
        "struct pl_custom_lut { int size[3]; const float *data; };\n",
        encoding="utf-8",
    )
    (stub_inc / "libplacebo/colorspace.h").write_text(
        "#pragma once\n"
        "#include <libplacebo/tone_mapping.h>\n"
        "#define PL_COLOR_SDR_WHITE 203.0f\n"
        "#define PL_COLOR_HDR_BLACK 0.005f\n"
        "enum pl_color_primaries { PL_COLOR_PRIM_BT_709 = 1, PL_COLOR_PRIM_BT_2020 = 2, PL_COLOR_PRIM_DISPLAY_P3 = 3 };\n"
        "enum pl_rendering_intent { PL_INTENT_RELATIVE_COLORIMETRIC = 1 };\n"
        "typedef struct { float m[3][3]; } pl_matrix3x3;\n"
        "typedef struct { float x, y; } pl_cie_xy;\n"
        "struct pl_raw_primaries { pl_cie_xy red, green, blue, white; };\n"
        "static inline const struct pl_raw_primaries *pl_raw_primaries_get(enum pl_color_primaries p) {\n"
        "    static const struct pl_raw_primaries dummy = {0}; (void)p; return &dummy;\n"
        "}\n"
        "static inline pl_matrix3x3 pl_get_color_mapping_matrix(const struct pl_raw_primaries *a, const struct pl_raw_primaries *b, enum pl_rendering_intent i) {\n"
        "    (void)a; (void)b; (void)i;\n"
        "    return (pl_matrix3x3){ .m = {{1.f,0.f,0.f},{0.f,1.f,0.f},{0.f,0.f,1.f}} };\n"
        "}\n"
        "static inline const struct pl_tone_map_function *pl_find_tone_map_function(const char *name) {\n"
        "    static const struct pl_tone_map_function dummy = { .name = \"spline\" }; (void)name; return &dummy;\n"
        "}\n"
        "static inline float pl_hdr_rescale(enum pl_hdr_scaling from, enum pl_hdr_scaling to, float x) {\n"
        "    if (from == to) return x;\n"
        "    const float m1 = 2610.f/16384.f, m2 = 2523.f/4096.f*128.f;\n"
        "    const float c1 = 3424.f/4096.f, c2 = 2413.f/4096.f*32.f, c3 = 2392.f/4096.f*32.f;\n"
        "    float nits = x;\n"
        "    if (from == PL_HDR_PQ) {\n"
        "        float p = powf(fmaxf(x, 0.f), 1.f/m2);\n"
        "        nits = 10000.f * powf(fmaxf(p - c1, 0.f) / fmaxf(c2 - c3 * p, 1e-6f), 1.f/m1);\n"
        "    } else if (from == PL_HDR_NORM) { nits = x * PL_COLOR_SDR_WHITE; }\n"
        "    if (to == PL_HDR_NITS) return nits;\n"
        "    if (to == PL_HDR_NORM) return nits / PL_COLOR_SDR_WHITE;\n"
        "    float y = powf(fminf(fmaxf(nits / 10000.f, 0.f), 1.f), m1);\n"
        "    return powf((c1 + c2 * y) / (1.f + c3 * y), m2);\n"
        "}\n",
        encoding="utf-8",
    )
    stubs = REPO_ROOT / "tests/stubs"
    mapper_text = (REPO_ROOT / "src/gpu/placebo/mapper.c").read_text(encoding="utf-8")
    vpp_sec = mapper_text[mapper_text.index("#ifdef PL_TONE_MAP_CONSTANTS"):]
    cfile = out_dir / "host_scope_mapper.c"
    cfile.write_text(
        "#define _GNU_SOURCE\n"
        "#include <math.h>\n#include <stdbool.h>\n#include <stdint.h>\n#include <stdlib.h>\n#include <string.h>\n"
        "#include <libplacebo/colorspace.h>\n"
        "#include <libplacebo/tone_mapping.h>\n"
        "#include \"nac_dvcurve.h\"\n"
        + vpp_sec,
        encoding="utf-8",
    )
    so_path = out_dir / "host-scope-map.so"
    subprocess.run(
        [
            "cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror",
            f"-I{stub_inc}", f"-I{stubs}",
            f"-I{REPO_ROOT / 'src/gpu/placebo'}", f"-I{REPO_ROOT / 'src/ce'}",
            str(REPO_ROOT / "src/gpu/placebo/nac_dvcurve.c"),
            str(cfile),
            "-lm", "-pthread", "-o", str(so_path),
        ],
        check=True,
    )
    return so_path


def _pack_t7_12bit_row(width: int, cb12: int, y0_12: int, cr12: int, y1_12: int) -> bytes:
    pitch = width * 3
    logical = bytearray(pitch)
    n0 = ((cb12 & 0xF) << 4) | (y0_12 & 0xF)
    n1 = ((cr12 & 0xF) << 4) | (y1_12 & 0xF)
    for px in range(width // 2):
        b = px * 6
        logical[b + 0] = (cb12 >> 4) & 0xFF
        logical[b + 1] = (y0_12 >> 4) & 0xFF
        logical[b + 2] = n0
        logical[b + 3] = (cr12 >> 4) & 0xFF
        logical[b + 4] = (y1_12 >> 4) & 0xFF
        logical[b + 5] = n1
    phys = bytearray(pitch)
    for off in range(pitch):
        phys[off ^ 7] = logical[off]
    return bytes(phys)


def _pack_amly_10bit_row(width: int, y0_10: int, cb_10: int, y1_10: int, cr_10: int) -> bytes:
    pairs = width // 2
    pitch = pairs * 5
    logical = bytearray(pitch)
    word40 = ((y0_10 & 1023) << 30) | ((cb_10 & 1023) << 20) | ((y1_10 & 1023) << 10) | (cr_10 & 1023)
    pair_bytes = word40.to_bytes(5, "big")
    for px in range(pairs):
        logical[px * 5:(px + 1) * 5] = pair_bytes
    phys = bytearray(pitch)
    for off in range(pitch):
        phys[off ^ 7] = logical[off]
    return bytes(phys)


def _make_identity_cube(size: int = 17, r_scale: float = 1.0) -> bytes:
    lines = ["TITLE \"NAC Scope Test\"", f"LUT_3D_SIZE {size}", "DOMAIN_MIN 0.0 0.0 0.0", "DOMAIN_MAX 1.0 1.0 1.0"]
    n1 = size - 1
    for b in range(size):
        for g in range(size):
            for r in range(size):
                lines.append(f"{(r / n1) * r_scale:.6f} {g / n1:.6f} {b / n1:.6f}")
    return ("\n".join(lines) + "\n").encode("ascii")


class LiveScopes093Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.work = Path(cls._tmp.name)
        cls.scope_so = _compile_host_scope_c_so(cls.work)
        cls.c_lib = ctypes.CDLL(str(cls.scope_so))
        cls.chk08 = _CHK08_MOD
        cls.k_so = cls.chk08._compile_host_kernel_vpp_sim_so(cls.work)
        cls.k_lib = ctypes.CDLL(str(cls.k_so))
        cls.k_lib.sim_init_env()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_01_c_pixel_unpack_t7_12bit_amly_10bit_and_cube_uv6(self):
        """Verify 12-bit T7 & 10-bit AMLY offset^7 unpackers, L5 crop, and .cube linearized CIE 1976 u'v'."""
        fn = self.c_lib.nac_scope_analyze_t7_rows
        fn.argtypes = [
            ctypes.c_void_p, ctypes.c_size_t,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint16),
            ctypes.POINTER(ctypes.c_uint16),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        fn.restype = ctypes.c_int

        # 1. 12-bit limited-range BT.2020 PQ neutral ~1000 nits (PQ=0.7518 -> Y12 = 256 + 0.7518*3504 = 2890, Cb=Cr=2048)
        w = 384
        row12 = _pack_t7_12bit_row(w, 2048, 2890, 2048, 2890)
        buf12 = row12 * 16
        hist = (ctypes.c_uint32 * 128)()
        par = (ctypes.c_uint16 * 576)()
        uv = (ctypes.c_uint16 * 1280)()
        st = (ctypes.c_uint32 * 2)()
        uv_n = fn(buf12, len(buf12), w, 16, w * 3, 0, w, 0, None, 0, 0, 1, hist, par, uv, st)
        self.assertGreaterEqual(uv_n, 1)
        self.assertTrue(94 <= max(range(128), key=lambda i: hist[i]) <= 97)
        self.assertTrue(930 <= st[0] <= 1080, st[0])
        # Neutral D65 white point u' ~ 0.1978, v' ~ 0.4683
        self.assertAlmostEqual(uv[0] / 10000.0, 0.1978, delta=0.004)
        self.assertAlmostEqual(uv[1] / 10000.0, 0.4683, delta=0.004)

        # 2. 10-bit AMLY 40-bit packed row (Y10 = 64 + round(0.7518*876) = 723, Cb10=Cr10=512)
        row10 = _pack_amly_10bit_row(w, 723, 512, 723, 512)
        buf10 = row10 * 16
        uv_n10 = fn(buf10, len(buf10), w, 16, (w // 2) * 5, 0, w, 0, None, 0, 0, 1, hist, par, uv, st)
        self.assertGreaterEqual(uv_n10, 1)
        self.assertTrue(94 <= max(range(128), key=lambda i: hist[i]) <= 97)
        self.assertAlmostEqual(uv[0] / 10000.0, 0.1978, delta=0.004)
        self.assertAlmostEqual(uv[1] / 10000.0, 0.4683, delta=0.004)

        # 3. .cube 6-vertex linearized CIE 1976 u'v' polygon + 65-point grayscale
        uv6_fn = self.c_lib.nac_scope_cube_gamut_uv6
        uv6_fn.argtypes = [
            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(ctypes.c_uint16),
        ]
        uv6_fn.restype = ctypes.c_int
        cube_raw = _make_identity_cube(17, r_scale=0.88)
        out_uv12 = (ctypes.c_uint16 * 12)()
        out_g65 = (ctypes.c_uint16 * 65)()
        self.assertEqual(uv6_fn(cube_raw, len(cube_raw), 0, 0, out_uv12, out_g65), 1)
        # Yellow vertex (R=0.88^2.4, G=1.0, B=0) differs between gamma 2.4 vs gamma 2.2 linearization!
        out_uv12_g22 = (ctypes.c_uint16 * 12)()
        self.assertEqual(uv6_fn(cube_raw, len(cube_raw), 1, 0, out_uv12_g22, out_g65), 1)
        self.assertNotEqual(out_uv12[2], out_uv12_g22[2])
        self.assertEqual(out_g65[0], 0)
        self.assertGreater(out_g65[64], 3800)

    def test_02_kernel_nac_vpp_hist_dual_source_and_hdr10p_latch(self):
        """Verify kernel nac_vpp_hist exports VD1_HDR2 128-bin + curve65, HDR10+ Bezier latch, and VDIN0 64-bin fallback."""
        k = self.k_lib
        k.sim_init_env()
        store_cfg = getattr(k, "nac_vpp_cfg_store")
        store_cfg.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        store_cfg.restype = ctypes.c_long

        # Upload valid VPP8 blob in 4096-byte chunks just like real sysfs
        raw_blob = bytearray(48224)
        struct.pack_into("<8I", raw_blob, 0, 0x38505056, 1, 100, 5, 0, 1, 0, 0)
        for i in range(16):
            struct.pack_into("<H", raw_blob, 68 + i * 2, 100 + i * 600)
        for i in range(8):
            struct.pack_into("<H", raw_blob, 100 + i * 2, 10 + i * 100)
        for idx in range(16 * 8 * 149):
            struct.pack_into("<H", raw_blob, 116 + idx * 2, 64)
        oetf_off = 116 + 38144 + 9536
        for i in range(149):
            struct.pack_into("<H", raw_blob, oetf_off + i * 2, int(round(i * 4095 / 148)))
        blob_bytes = bytes(raw_blob)
        for off in range(0, len(blob_bytes), 4096):
            chunk = blob_bytes[off:off + 4096]
            self.assertEqual(store_cfg(None, None, chunk, len(chunk)), len(chunk))
        ctrl = b"enable=1 lldv_dtm=0 tvled_dtm=0 hdr10p_mode=0 output_range=0 adapt_speed=0 genlock=1 peak_nits=100\n"
        self.assertEqual(store_cfg(None, None, ctrl, len(ctrl)), len(ctrl))
        k.sim_set_hist_scene(60, 96, 100000)
        k.sim_step_frame(1, 4000, 1000)  # HDRTYPE_HDR10

        show_hist = getattr(k, "nac_vpp_hist_show")
        show_hist.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
        show_hist.restype = ctypes.c_long
        out_buf = ctypes.create_string_buffer(4096)
        n = show_hist(None, None, out_buf)
        self.assertGreater(n, 100)
        txt = out_buf.value.decode("ascii")
        self.assertIn("active=1", txt)
        self.assertIn("hist_kind=1", txt)
        self.assertIn("hw_curve=", txt)
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            tf.write(txt)
            tmp_p = Path(tf.name)
        try:
            with patch.object(backend, "VPP_SYSFS_HIST", tmp_p):
                parsed = backend.vpp_hist_sysfs()
                self.assertEqual(parsed["active"], 1)
                self.assertEqual(parsed["hist_kind"], 1)
                self.assertEqual(len(parsed["bins"]), 128)
                self.assertEqual(len(parsed["curve65"]), 65)
                self.assertGreater(parsed["bins"][60], 0)
                self.assertEqual(parsed["curve65"][-1], 4095)

                # Exercise full backend.read_live_scope_snapshot() across VPP mapped, SDR 3D-LUT passthrough & Waiting
                fake_edid = self.chk08._build_test_edid(pq=True, bt2020=True)
                with tempfile.TemporaryDirectory() as cfg_td:
                    cfg_p = Path(cfg_td)
                    with patch.object(backend, "CONFIG_DIR", cfg_p), \
                         patch.object(backend, "downstream_edid", return_value=fake_edid), \
                         patch.object(backend, "_load_scope_curve_sampler", return_value=self.c_lib.nac_scope_sample_curve_65), \
                         patch.object(backend, "_load_scope_cube_uv6", return_value=self.c_lib.nac_scope_cube_gamut_uv6):
                        # (a) Waiting / no input
                        with patch.object(backend, "locked_input", return_value={}), \
                             patch.object(backend, "display_route", return_value="尚未确认"):
                            w_snap = backend.read_live_scope_snapshot(touch_lease=False)
                            self.assertFalse(w_snap["valid"])
                            self.assertEqual(w_snap["route"], "等待信号")
                        # (b) VPP Mapped HDR10
                        rx_vpp = {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "6000", "Interlace": "0",
                                  "Color Space": "2-YUV444", "HDR EOTF": "PQ", "Dolby Vision": "0"}
                        with patch.object(backend, "locked_input", return_value=rx_vpp), \
                             patch.object(backend, "input_hdr_text", return_value="HDR10（PQ）"), \
                             patch.object(backend, "display_route", return_value="VPP 映射"):
                            v_snap = backend.read_live_scope_snapshot(touch_lease=False)
                            self.assertTrue(v_snap["valid"])
                            self.assertEqual(v_snap["engine"], "vpp")
                            self.assertGreater(v_snap["hist_128"][60], 0.5)
                            self.assertEqual(len(v_snap["curve"]["pts_active_65"]), 65)
                        # (c) SDR Native Passthrough with BT.709 3D-LUT active
                        scr = backend.calibration_path()
                        scr.mkdir(parents=True, exist_ok=True)
                        (scr / "lut3d_bt709.cube").write_bytes(_make_identity_cube(17, r_scale=0.9))
                        rx_sdr = {"Hactive": "1920", "Vactive": "1080", "Frame Rate": "2400", "Interlace": "0",
                                  "Color Space": "2-YUV444", "HDR EOTF": "SDR", "Dolby Vision": "0"}
                        with patch.object(backend, "locked_input", return_value=rx_sdr), \
                             patch.object(backend, "input_hdr_text", return_value="SDR"), \
                             patch.object(backend, "display_route", return_value="原生直通"):
                            s_snap = backend.read_live_scope_snapshot(touch_lease=False)
                            self.assertTrue(s_snap["valid"])
                            self.assertEqual(s_snap["domain"], "sdr")
                            self.assertTrue(s_snap["cie_uv"]["lut_active"])
                            self.assertEqual(len(s_snap["cie_uv"]["lut_polygon_uv"]), 6)
                            self.assertEqual(s_snap["curve"]["mode"], "lut3d_sdr")
        finally:
            tmp_p.unlink(missing_ok=True)

    def test_03_lease_demand_zero_overhead_and_gpu_forbidden_locked_input(self):
        """Verify 0.00% idle gate when scope.lease is expired, Cortex-A53 worker output, and GPU locked_input ban."""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            lease_p = td_p / "scope.lease"
            live_p = td_p / "scope-live.json"
            with patch.object(ui_status, "SCOPE_LEASE_PATH", lease_p), \
                 patch.object(ui_status, "SCOPE_LIVE_PATH", live_p), \
                 patch.object(backend, "SCOPE_LIVE_JSON", live_p):
                ui_status._last_lease_touch_ns = 0
                ui_status._lease_check_cache[:] = [0, False]
                self.assertFalse(ui_status.scope_demand_active())

                w, h = 384, 64
                pitch = w * 3
                sampler = ui_status.GpuScopeSampler(self.c_lib, w, h, pitch, nominal_fps=23.976, is_tvled=False)
                try:
                    # Without lease: maybe_capture MUST return False before touching slot_fd or slot_mmap!
                    self.assertFalse(sampler.maybe_capture(0, -1, None))
                    self.assertFalse(live_p.exists())

                    # Activate lease & verify forbidden locked_input() inside GPU film session
                    with patch.dict(os.environ, {
                        "NIGHT_ARC_LL422_PLAYBACK": "1",
                        "NIGHT_ARC_PRESENT_SOCKET": "/run/night-arc-present/present.sock",
                    }), patch.object(backend, "locked_input", side_effect=AssertionError("Forbidden locked_input in GPU session!")), \
                         patch.object(backend, "display_route", return_value="81³ 映射"):
                        warm_snap = backend.read_live_scope_snapshot(touch_lease=True)
                        self.assertEqual(warm_snap["engine"], "gpu")
                        self.assertTrue(ui_status.scope_demand_active())

                        # Feed synthetic frame buffer (mocking DMA_BUF_IOCTL_SYNC on regular file fd)
                        raw_frame = _pack_t7_12bit_row(w, 2048, 2890, 2048, 2890) * h
                        frame_file = td_p / "slot0.bin"
                        frame_file.write_bytes(raw_frame)
                        with frame_file.open("r+b") as ff, mmap.mmap(ff.fileno(), len(raw_frame), access=mmap.ACCESS_READ) as mm:
                            with patch("ui_status.fcntl.ioctl", return_value=0):
                                sampler.note_gpu_ms(16.8)
                                ok = sampler.maybe_capture(
                                    0, ff.fileno(), mm,
                                    grid=81, route_label="81³ 映射", curve_name="spline",
                                    gamma=1.0, dst_peak=100.0, dst_black=0.005,
                                    src_peak=1000.0, src_avg=120.0,
                                )
                                self.assertTrue(ok)
                        deadline = time.monotonic() + 1.5
                        while time.monotonic() < deadline and not live_p.is_file():
                            time.sleep(0.02)
                        self.assertTrue(live_p.is_file())
                        live_snap = backend.read_live_scope_snapshot(touch_lease=True)
                        self.assertTrue(live_snap["valid"])
                        self.assertEqual(live_snap["gpu_ms_ring"], [16.8])
                        self.assertTrue(live_snap["parade_64"]["avail"])
                        self.assertTrue(live_snap["cie_uv"]["avail"])

                        # Unmapped GPU passthrough (LLDV / HDR10 manual passthrough):
                        # must report 1:1 linear curve & engine='passthrough' while keeping real histogram/Parade
                        live_p.unlink(missing_ok=True)
                        with frame_file.open("r+b") as ff, mmap.mmap(ff.fileno(), len(raw_frame), access=mmap.ACCESS_READ) as mm:
                            with patch("ui_status.fcntl.ioctl", return_value=0):
                                ok2 = sampler.maybe_capture(
                                    6, ff.fileno(), mm,
                                    grid=81, route_label="原生直通", curve_name="spline",
                                    gamma=1.0, dst_peak=100.0, dst_black=0.005,
                                    src_peak=1000.0, src_avg=120.0,
                                )
                                self.assertTrue(ok2)
                        deadline = time.monotonic() + 1.5
                        while time.monotonic() < deadline and not live_p.is_file():
                            time.sleep(0.02)
                        self.assertTrue(live_p.is_file())
                        pass_snap = backend.read_live_scope_snapshot(touch_lease=True)
                        self.assertEqual(pass_snap["engine"], "passthrough")
                        self.assertEqual(pass_snap["curve"]["mode"], "passthrough")
                        self.assertEqual(pass_snap["curve"]["pts_active_65"], [round(k / 64.0, 4) for k in range(65)])
                        self.assertTrue(pass_snap["parade_64"]["avail"])

                    # Even when TV OSD is closed (no NIGHT_ARC_LL422_PLAYBACK / NIGHT_ARC_MANUAL_TRIAL in env),
                    # a fresh scope-live.json MUST still be consumed without calling locked_input()!
                    with patch.object(backend, "locked_input", side_effect=AssertionError("Must not call locked_input while scope-live.json is fresh!")), \
                         patch.object(backend, "display_route", return_value="未知"):
                        osd_closed_snap = backend.read_live_scope_snapshot(touch_lease=True)
                        self.assertTrue(osd_closed_snap["valid"])
                        self.assertEqual(osd_closed_snap["route"], "原生直通")
                finally:
                    sampler.close()

    def test_04_wire12_mini_hud_scissor_50x_switch_and_tetrahedral_preservation(self):
        """Verify 50 rapid full_menu <-> mini_hud <-> hidden switches have zero PanelWrites errors & preserve 81^3 tetra."""
        import nac_ll422_panel_buffer as pbuf
        import nac_ll422_panel_shadow as pshadow

        bound_calls = []
        class FakeM:
            vert = 1
            carrier_program = 10
            video_carrier_program = 11
            panel_tiles = []
            carrier_width = 3840
            carrier_height = 2160
            base_use_tetra = 1
            tetra_budget_backoff = False
            def active(self, *_): pass
            def bind(self, *_): pass
            def program(self, *_): pass
            def error(self): return 0

        def fake_api(name, ret, *types):
            if name == "glGenTextures":
                def _gen(n, ptr): ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint))[0] = 7
                return _gen
            if name == "glGetUniformLocation":
                return lambda prog, key: 1
            return lambda *a: 0

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            marker = td_p / "present.damage"
            panel_json = td_p / "panel.json"
            fb_file = td_p / "fb.bin"
            w, h = 3840, 2160
            fb_file.write_bytes(b"\x00" * (w * h * 4))
            m = FakeM()
            from contextlib import ExitStack
            with ExitStack() as stack, fb_file.open("r+b") as fbf:
                orig_bind = sys.modules.get("nac_ll422_carrier")
                import nac_ll422_carrier as carrier
                real_bind = carrier.bind_panel
                def spy_bind(m_obj, api_fn, tex, rect, origin=(0, 0), width=None, height=None):
                    bound_calls.append((rect, origin))
                    return real_bind(m_obj, api_fn, tex, rect, origin=origin, width=width, height=height)

                with patch.object(carrier, "bind_panel", side_effect=spy_bind), \
                     patch.object(backend, "CONFIG_DIR", td_p), \
                     patch.object(overlay.ctypes, "CDLL", return_value=type("_D", (), {"settings_input_gamut": staticmethod(lambda _: b"BT.2020")})()), \
                     patch.dict(os.environ, {"NIGHT_ARC_PANEL_STATE": str(panel_json)}):
                    update = pbuf.panel_upload(stack, fake_api, m, fbf.fileno(), (w, h, w * 4, 0), marker, cached=True)
                    dmg = stack.enter_context(marker.open("r+b", buffering=0))
                    shadow = stack.enter_context(mmap.mmap(dmg.fileno(), pshadow.SIZE))
                    TrackedCls = pbuf.track_paint(overlay.WaitingOverlay, dmg.fileno(), shadow)
                    ui = TrackedCls(fbf.fileno(), w, h, w * 4, 0)
                    stack.callback(ui.fb.close)
                    stack.callback(ui.pool.shutdown)

                    backend.set_osd_scope_mode("mini_hud")
                    for i in range(50):
                        mode_cycle = i % 3
                        if mode_cycle == 0:
                            ui.view = "menu"
                            ui.tab = 0
                            ui.draw()
                            update(True)
                            self.assertEqual(m.panel_mode, 1)
                            self.assertFalse(m.panel_skipped)
                        elif mode_cycle == 1:
                            # 1st BACK collapses menu -> mini_hud!
                            ui.in_list = False
                            ui.detail = None
                            ui.key(1)
                            self.assertEqual(ui.view, "mini_hud")
                            ui.draw()
                            ui.draw_scope()
                            update(True)
                            self.assertEqual(m.panel_mode, 2)
                            self.assertFalse(m.panel_skipped)
                            # Verify 81^3 tetrahedral gear stays 1 when panel_mode == 2!
                            panel_open = not m.panel_skipped
                            full_panel_open = panel_open and int(m.panel_mode) == 1
                            want_tetra = 0 if (w >= 3840 and (full_panel_open or m.tetra_budget_backoff)) else m.base_use_tetra
                            self.assertEqual(want_tetra, 1)
                            # Verify mini_rect shrinks area by >87%
                            last_rect, last_origin = bound_calls[-1]
                            self.assertEqual((last_rect[2], last_rect[3]), (576 * 2, 192 * 2))
                            self.assertEqual(last_origin, (0, 336 * 2))
                        else:
                            # 2nd BACK mutes mini_hud -> hidden!
                            ui.key(1)
                            self.assertEqual(ui.view, "hidden")
                            self.assertFalse(panel_json.exists())
                            ui.draw()
                            update(True)
                            self.assertEqual(m.panel_mode, 0)
                            self.assertTrue(m.panel_skipped)

        # Also verify 1920x1080 and 2560x1440 wire12 cached=True shadow size parity
        for sub_w, sub_h in ((1920, 1080), (2560, 1440)):
            with tempfile.TemporaryDirectory() as sub_td:
                sub_p = Path(sub_td)
                sub_marker = sub_p / "present.damage"
                sub_panel = sub_p / "panel.json"
                sub_fb = sub_p / "fb.bin"
                sub_fb.write_bytes(b"\x00" * (sub_w * sub_h * 4))
                sub_m = FakeM()
                sub_m.carrier_width, sub_m.carrier_height = sub_w, sub_h
                from contextlib import ExitStack
                import nac_ll422_carrier as carrier
                with ExitStack() as st2, sub_fb.open("r+b") as fbf2, \
                     patch.object(backend, "CONFIG_DIR", sub_p), \
                     patch.object(overlay.ctypes, "CDLL", return_value=type("_D", (), {"settings_input_gamut": staticmethod(lambda _: b"BT.2020")})()), \
                     patch.dict(os.environ, {"NIGHT_ARC_PANEL_STATE": str(sub_panel)}):
                    upd2 = pbuf.panel_upload(st2, fake_api, sub_m, fbf2.fileno(), (sub_w, sub_h, sub_w * 4, 0), sub_marker, cached=True)
                    _, _, sw, sh = pshadow.shadow_geometry(sub_w, sub_h)
                    self.assertEqual(sub_marker.stat().st_size, pshadow.PIXELS + 4 * sw * sh)
                    dmg2 = st2.enter_context(sub_marker.open("r+b", buffering=0))
                    shd2 = st2.enter_context(mmap.mmap(dmg2.fileno(), pshadow.PIXELS + 4 * sw * sh))
                    Trk2 = pbuf.track_paint(overlay.WaitingOverlay, dmg2.fileno(), shd2)
                    ui2 = Trk2(fbf2.fileno(), sub_w, sub_h, sub_w * 4, 0)
                    st2.callback(ui2.fb.close)
                    st2.callback(ui2.pool.shutdown)
                    backend.set_osd_scope_mode("mini_hud")
                    ui2.locale = "en"
                    ui2.view = "mini_hud"
                    ui2.draw()
                    ui2.draw_scope()
                    upd2(True)
                    self.assertEqual(sub_m.panel_mode, 2)

    def test_05_hdr_tx_anti_glare_clamp_allm_autohide_and_multires_osd(self):
        """Verify <= 0x94 (148) RGB clamp under HDR TX, ALLM auto-hide, and 720p..4096x2160 OSD rendering."""
        pal_hdr = overlay.scope_ink(True)
        for k, val in pal_hdr.items():
            if isinstance(val, tuple) and len(val) >= 3:
                self.assertLessEqual(max(val[:3]), 148, (k, val))

        # Verify Dolby Vision VSIF passthrough (where amhdmitx0/config EOTF is SDR while hdmi_hdr_status is DolbyVision-Std)
        # triggers tx_hdr_dim_active() so OSD/scopes never glare on DV TVs!
        with tempfile.TemporaryDirectory() as tx_td:
            tx_p = Path(tx_td)
            (tx_p / "hdmi_hdr_status").write_text("DolbyVision-Std\n", encoding="utf-8")
            backend._TX_HDR_DIM_CACHE[:] = [0.0, False]
            with patch.object(backend, "HDMITX", tx_p), \
                 patch.object(backend, "fields", return_value={"EOTF": "SDR"}):
                self.assertTrue(backend.tx_hdr_dim_active())
            backend._TX_HDR_DIM_CACHE[:] = [0.0, False]

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            panel_json = td_p / "panel.json"
            with patch.object(backend, "CONFIG_DIR", td_p), \
                 patch.object(overlay.ctypes, "CDLL", return_value=type("_D", (), {"settings_input_gamut": staticmethod(lambda _: b"BT.2020")})()), \
                 patch.dict(os.environ, {"NIGHT_ARC_PANEL_STATE": str(panel_json)}):
                backend.set_osd_scope_mode("mini_hud")
                for w, h in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160), (4096, 2160)):
                    with tempfile.TemporaryFile() as fbf:
                        fbf.truncate(w * h * 4)
                        ui = overlay.WaitingOverlay(fbf.fileno(), w, h, w * 4, 0)
                        try:
                            ui.view = "menu"
                            ui.tab = 0
                            ui.draw()
                            if (w, h) in ((1920, 1080), (3840, 2160)):
                                ui.fb.seek(0)
                                after_draw = ui.fb.read(w * h * 4)
                                ui.draw_scope()
                                ui.fb.seek(0)
                                after_scope = ui.fb.read(w * h * 4)
                                self.assertEqual(after_draw, after_scope, f"Alpha/pixel mismatch between draw() and draw_scope() at {w}x{h}")
                            else:
                                ui.draw_scope()
                            # Collapse to mini_hud
                            ui.key(1)
                            self.assertEqual(ui.view, "mini_hud")
                            ui.draw()
                            ui.draw_scope()
                            # ALLM gaming auto-hides Mini HUD on prepare_refresh()
                            with patch.object(backend, "hdcp_diag", return_value={"allm": 1}):
                                self.assertFalse(ui.prepare_refresh())
                                self.assertEqual(ui.view, "hidden")
                        finally:
                            ui.pool.shutdown()
                            ui.fb.close()

    def test_06_web_console_js_syntax_csp_and_100_percent_english_catalog(self):
        """Verify JS syntax, 0 ms 12-curve + RPU evaluator, CSP compliance (no inline style/onclick), and bilingual coverage."""
        html_text = (WEB_DIR / "console-live.html").read_text(encoding="utf-8")
        self.assertNotRegex(html_text, r"\sstyle\s*=")
        self.assertNotRegex(html_text, r"\son[a-z]+\s*=")
        # Preserve existing 3-tab structure & key selectors
        self.assertEqual(len(re.findall(r'data-tab="(status|picture|system)"', html_text)), 4)  # 3 nav + 1 summaryCal btn
        self.assertIn('id="nacScopeDeck"', html_text)
        self.assertIn('id="nacCurveInspector"', html_text)
        self.assertIn('id="osd_scope_mode"', html_text)

        node_bin = shutil.which("node")
        if node_bin:
            for js_name in ("console-curves.js", "console-live.js"):
                subprocess.run([node_bin, "--check", str(WEB_DIR / js_name)], check=True)
            # Run NacScopes.evalPreviewCurve65 across all 12 libplacebo curves + 3 RPU modes + HLG domain in Node!
            # Notice rpu_math uses mapper.c's exact schema:
            # [has_rpu=1, cm_version=40, eff_min=16, eff_avg=1950, eff_max=3450, has_trims=1,
            #  slope*10000=10800, offs*10000=-250, power*10000=9400, dvc_x1=1950, dvc_y1=1650, knee*10=650]
            eval_script = (
                (WEB_DIR / "console-curves.js").read_text(encoding="utf-8")
                + "\nconst snap={engine:'gpu',domain:'pq',output_range:'sdr',curve:{"
                + "mode:'dv_ref',curve_name:'spline',trims_enabled:true,gamma:1.0,"
                + "target_peak_nits:100,target_black_nits:0.005,l1_max_nits:2000,l1_avg_nits:150,"
                + "rpu_math:[1,40,16,1950,3450,1,10800,-250,9400,1950,1650,650],"
                + "pts_active_65:Array.from({length:65},(_,k)=>k/64)}};"
                + "for(const c of ['spline','bt2390','mobius','bt2446a','st2094-40','st2094-10','reinhard','hable','gamma','linear','linearlight','clip']){"
                + "  const p=NacScopes.evalPreviewCurve65(snap,{isTvled:false,curve:c,gamma:1.05,peak:120,black:0.005});"
                + "  if(p.length!==65||p.some(v=>!(v>=0&&v<=1)))throw Error('bad curve '+c);"
                + "}"
                + "for(const rm of ['dv_ref','hybrid','custom']){"
                + "  const p1=NacScopes.evalPreviewCurve65(snap,{isTvled:true,rpuMode:rm,trimsOn:true,curve:'bt2390',gamma:1.0,peak:150,black:0.005});"
                + "  const p0=NacScopes.evalPreviewCurve65(snap,{isTvled:true,rpuMode:rm,trimsOn:false,curve:'bt2390',gamma:1.0,peak:150,black:0.005});"
                + "  if(p1.length!==65||p0.length!==65)throw Error('bad rpu '+rm);"
                + "  if(p1[64]<0.85||p0[64]<0.85)throw Error('rpu highlight collapsed '+rm+' '+p1[64]);"
                + "  if(rm==='dv_ref' && JSON.stringify(p1)===JSON.stringify(p0))throw Error('trims had no effect');"
                + "}"
                + "const hlgSnap={...snap,domain:'hlg'};"
                + "const ph=NacScopes.evalPreviewCurve65(hlgSnap,{isTvled:false,curve:'bt2390',gamma:1.0,peak:150,black:0.005});"
                + "if(ph.length!==65||ph[0]>0.02||ph[64]<0.95)throw Error('bad hlg preview');"
            )
            subprocess.run([node_bin, "-e", eval_script], check=True)

        # Verify every Chinese text node in console-live.html translates cleanly to English
        catalog = json.loads((RUNTIME_DIR / "ui-english.json").read_text(encoding="utf-8"))
        # Strip HTML tags and inspect visible text chunks
        visible_chunks = [
            re.sub(r"&[a-z]+;", "&", chunk).strip()
            for chunk in re.split(r"<[^>]+>", html_text)
            if re.search(r"[\u4e00-\u9fff]", chunk)
        ]
        for chunk in visible_chunks:
            translated = ui_language.translate(chunk, "en")
            self.assertIsNone(
                re.search(r"[\u4e00-\u9fff]", translated),
                f"Untranslated HTML Chinese text: {chunk!r} -> {translated!r}",
            )
        for label_cn in (
            settings.OSD_SCOPE_SWITCH,
            *settings.OSD_SCOPE_OPTIONS.values(),
            "亮度直方图 & 动态曲线",
            "实时曲线 & 亮度分布",
            "CIE 1976 u'v' 色域矢量",
            "RGB 三通道分量示波器 (Parade)",
            "GPU 帧预算示波器 (60 帧)",
            "HPLL 帧同步锁相误差 (Genlock)",
            "按返回键隐藏浮窗",
            "确定: 菜单 · 返回: 隐藏",
        ):
            tr_en = ui_language.translate(label_cn, "en")
            self.assertIn(label_cn, catalog, label_cn)
            self.assertIsNone(re.search(r"[\u4e00-\u9fff]", tr_en), (label_cn, tr_en))


if __name__ == "__main__":
    unittest.main(verbosity=2)
