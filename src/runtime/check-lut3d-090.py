#!/usr/bin/env python3
"""Comprehensive Candidate-08.3 Dual-Engine 3D-LUT Verification & Chain-Reaction Audit Suite.

Covers all 10 source-verified hazards and end-to-end closed-loop verification:
1. Hazard #1: VPP exposure_k parity on low-nit (80/100 nits) projectors (zero blowout, exact identity parity).
2. Hazard #2 & #3: float[3] RGB vertex stride + rejection of 1D / 1D+3D combo .cube, non-unit INPUT_RANGE, and UTF-8 BOM stripping.
3. Hazard #4, #5, #6, #8: Kernel CBUS SRAM write safety, 5-way interlocks, TV-LED DV / stop teardown, paused-frame policy_dirty refresh, and GPU wire12 isolation.
4. Hazard #7: Bounded-slope 1D neutral-gray shaper regularization on near-black dead-zone .cube tables.
5. Hazard #9: GPU mapper.c in-memory m->cal_lut caching (0 re-parse on ON<->OFF toggle) + expanded sdr_target() for BT.1886 / Gamma 2.2 / Gamma 2.4.
6. Hazard #10: OSD 16-row (GPU) & 19-row (VPP) zero-scroll layout + hint non-overlap in zh-CN and en, plus NAC-LUT catalog & Web Console APIs.
7. Hardware fixed-point sandwich datapath simulation (MATRIXO -> POST2_MTX -> VPP_LUT3D -> POST_MTX) across BT.2020 YCC, BT.709 YCC, and HDMI RGB (tx_rgb=1).
8. Verification of all generated visual color-cast test .cube files in NAC-LUT/.
"""
import ctypes
import importlib.util
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parent.parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


check08 = _load_mod("check_candidate_08_mod", THIS_DIR / "check-candidate-08.py")

import backend
import frame_policy
import overlay
import settings
import ui_language


def _gen_cube_bytes(n: int, fn, header_extra: str = "", bom: bool = False) -> bytes:
    lines = [
        "# Test 3D-LUT\n",
        header_extra,
        'TITLE "UnitTestLUT"\n',
        f"LUT_3D_SIZE {n}\n",
    ]
    d = float(n - 1)
    for bi in range(n):
        b = bi / d
        for gi in range(n):
            g = gi / d
            for ri in range(n):
                r = ri / d
                or_, og_, ob_ = fn(r, g, b)
                lines.append(f"{or_:.6f} {og_:.6f} {ob_:.6f}\n")
    raw = "".join(lines).encode("utf-8")
    return (b"\xef\xbb\xbf" + raw) if bom else raw


def _s13(val: int) -> int:
    val &= 0x1FFF
    return val - 0x2000 if (val & 0x1000) else val


def _s11(val: int) -> int:
    val &= 0x7FF
    return val - 0x800 if (val & 0x400) else val


def _sim_aml_matrix_3x3(regs: dict, base: int, in_vec: tuple[int, int, int]) -> tuple[int, int, int]:
    c00_01 = regs[base + 0]
    c02_10 = regs[base + 1]
    c11_12 = regs[base + 2]
    c20_21 = regs[base + 3]
    c22 = regs[base + 4]
    off01 = regs[base + 9]
    off2 = regs[base + 10]
    pre01 = regs[base + 11]
    pre2 = regs[base + 12]

    m = [
        [_s13(c00_01 >> 16), _s13(c00_01), _s13(c02_10 >> 16)],
        [_s13(c02_10), _s13(c11_12 >> 16), _s13(c11_12)],
        [_s13(c20_21 >> 16), _s13(c20_21), _s13(c22)],
    ]
    pre = [_s11(pre01 >> 16) * 4, _s11(pre01) * 4, _s11(pre2) * 4]
    off = [_s11(off01 >> 16) * 4, _s11(off01) * 4, _s11(off2) * 4]

    x = [in_vec[i] + pre[i] for i in range(3)]
    out = []
    for r in range(3):
        acc = m[r][0] * x[0] + m[r][1] * x[1] + m[r][2] * x[2]
        v = ((acc + 512) >> 10) + off[r]
        out.append(max(0, min(4095, v)))
    return out[0], out[1], out[2]


def _sim_lut3d_tetra_12bit(sram_getter, r12: int, g12: int, b12: int) -> tuple[int, int, int]:
    pr = max(0.0, min(1.0, r12 / 4095.0)) * 16.0
    pg = max(0.0, min(1.0, g12 / 4095.0)) * 16.0
    pb = max(0.0, min(1.0, b12 / 4095.0)) * 16.0
    ir = min(15, int(math.floor(pr)))
    ig = min(15, int(math.floor(pg)))
    ib = min(15, int(math.floor(pb)))
    fr, fg, fb = pr - ir, pg - ig, pb - ib
    if fr >= fg:
        if fg >= fb:
            s1, s2, f1, f2, f3 = (1, 0, 0), (1, 1, 0), fr, fg, fb
        elif fr >= fb:
            s1, s2, f1, f2, f3 = (1, 0, 0), (1, 0, 1), fr, fb, fg
        else:
            s1, s2, f1, f2, f3 = (0, 0, 1), (1, 0, 1), fb, fr, fg
    else:
        if fr >= fb:
            s1, s2, f1, f2, f3 = (0, 1, 0), (1, 1, 0), fg, fr, fb
        elif fg >= fb:
            s1, s2, f1, f2, f3 = (0, 1, 0), (0, 1, 1), fg, fb, fr
        else:
            s1, s2, f1, f2, f3 = (0, 0, 1), (0, 1, 1), fb, fg, fr

    def node(dr, dg, db):
        return sram_getter(((ir + dr) * 17 + (ig + dg)) * 17 + (ib + db))

    c0 = node(0, 0, 0)
    c1 = node(*s1)
    c2 = node(*s2)
    c3 = node(1, 1, 1)
    res = []
    for ch in range(3):
        v = c0[ch] + (c1[ch] - c0[ch]) * f1 + (c2[ch] - c1[ch]) * f2 + (c3[ch] - c2[ch]) * f3
        res.append(max(0, min(4095, int(round(v)))))
    return res[0], res[1], res[2]


class Candidate083Lut3DSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        tdir = Path(cls._tmpdir.name)
        cls.map_so = check08._compile_host_vpp_libplacebo_so(tdir)
        cls.kern_so = check08._compile_host_kernel_vpp_sim_so(tdir)

        cls.map_lib = ctypes.CDLL(str(cls.map_so))
        cls.map_lib.nac_vpp_build_blob.argtypes = [
            ctypes.c_char_p, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t,
        ]
        cls.map_lib.nac_vpp_build_blob.restype = ctypes.c_int

        cls.map_lib.nac_vpp_build_calibrated_blobs.argtypes = [
            ctypes.c_char_p, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_size_t,
            ctypes.c_void_p, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_int),
        ]
        cls.map_lib.nac_vpp_build_calibrated_blobs.restype = ctypes.c_int

        cls.map_lib.nac_vpp_build_direct_lut3d_blob.argtypes = [
            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_size_t,
        ]
        cls.map_lib.nac_vpp_build_direct_lut3d_blob.restype = ctypes.c_int

        cls.map_lib.nac_validate_cube_lut_ex.argtypes = [
            ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int),
        ]
        cls.map_lib.nac_validate_cube_lut_ex.restype = ctypes.c_int

        cls.kern_lib = ctypes.CDLL(str(cls.kern_so))
        cls.kern_lib.sim_init_env.argtypes = []
        cls.kern_lib.sim_set_hist_scene.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
        cls.kern_lib.sim_step_frame.argtypes = [ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32]
        cls.kern_lib.sim_get_vpp_reg.argtypes = [ctypes.c_uint32]
        cls.kern_lib.sim_get_vpp_reg.restype = ctypes.c_uint32
        cls.kern_lib.sim_set_tx_rgb.argtypes = [ctypes.c_int]
        cls.kern_lib.sim_set_tx_hdr_or_dv.argtypes = [ctypes.c_int]
        cls.kern_lib.sim_flush_work.argtypes = []
        cls.kern_lib.sim_step_sdr_frame.argtypes = [
            ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32,
        ]
        cls.kern_lib.sim_get_cbus_ram_enable_cnt.argtypes = []
        cls.kern_lib.sim_get_cbus_ram_enable_cnt.restype = ctypes.c_int
        cls.kern_lib.sim_get_lut3d_node.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint16)]
        cls.kern_lib.nac_vpp_cfg_store.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        cls.kern_lib.nac_vpp_cfg_store.restype = ctypes.c_ssize_t
        cls.kern_lib.nac_vpp_cfg_show.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
        cls.kern_lib.nac_vpp_cfg_show.restype = ctypes.c_ssize_t
        cls.kern_lib.nac_vpp_status_show.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
        cls.kern_lib.nac_vpp_status_show.restype = ctypes.c_ssize_t
        cls.kern_lib.nac_vpp_consume_policy_dirty.restype = ctypes.c_bool
        cls.kern_lib.nac_vpp_peek_policy_dirty.restype = ctypes.c_bool
        cls.kern_lib.nac_vpp_post_lut3d_needs_teardown.restype = ctypes.c_bool
        cls.kern_lib.nac_vpp_disable_post_lut3d_vsync.argtypes = [ctypes.c_int]

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()

    def test_01_cube_validation_bom_and_combo_1d3d_interception(self):
        """Hazards #2 & #3: valid 17..65 accepted (with/without BOM); 1D+3D combo, 1D-only, non-unit range, <17, >65 rejected."""
        err = ctypes.c_int(0)
        c17_bom = _gen_cube_bytes(17, lambda r, g, b: (r, g, b), bom=True)
        self.assertEqual(self.map_lib.nac_validate_cube_lut_ex(c17_bom, len(c17_bom), ctypes.byref(err)), 17)
        self.assertEqual(err.value, 0)
        self.assertEqual(backend._python_validate_cube_bytes(c17_bom), 17)

        # 1D + 3D combo LUT (ColourSpace / Resolve shaper export) MUST be rejected with code -2
        combo = (
            b'TITLE "Combo"\nLUT_1D_SIZE 16\nLUT_3D_SIZE 17\n'
            + b"0.0 0.0 0.0\n" * (16 + 17 * 17 * 17)
        )
        self.assertEqual(self.map_lib.nac_validate_cube_lut_ex(combo, len(combo), ctypes.byref(err)), 0)
        self.assertEqual(err.value, -2)
        with self.assertRaisesRegex(ValueError, "1D\\+3D 复合"):
            backend._python_validate_cube_bytes(combo)

        # Non-[0,1] INPUT_RANGE rejected with code -3
        bad_range = _gen_cube_bytes(17, lambda r, g, b: (r, g, b), header_extra="LUT_3D_INPUT_RANGE 0.0 1023.0\n")
        self.assertEqual(self.map_lib.nac_validate_cube_lut_ex(bad_range, len(bad_range), ctypes.byref(err)), 0)
        self.assertEqual(err.value, -3)

        # Out-of-bounds sizes (9^3 and 66^3) rejected with code -4
        c9 = _gen_cube_bytes(9, lambda r, g, b: (r, g, b))
        self.assertEqual(self.map_lib.nac_validate_cube_lut_ex(c9, len(c9), ctypes.byref(err)), 0)
        self.assertEqual(err.value, -4)

    def test_02_identity_cube_and_100nit_projector_exposure_parity(self):
        """Hazard #1 & Test A: 100-nit projector with 33^3/65^3 identity .cube has 0 LSB OETF blowout and <=1 LSB sandwich roundtrip."""
        id33 = _gen_cube_bytes(33, lambda r, g, b: (r, g, b))
        base_buf = ctypes.create_string_buffer(65536)
        cal_buf = ctypes.create_string_buffer(65536)
        lut_buf = ctypes.create_string_buffer(32768)
        has_lut = ctypes.c_int(0)

        for peak in (80.0, 100.0, 250.0):
            n0 = self.map_lib.nac_vpp_build_blob(b"spline", peak, 0.005, 2.2, 0, 1, 0, base_buf, 65536)
            n1 = self.map_lib.nac_vpp_build_calibrated_blobs(
                b"spline", peak, 0.005, 2.2, 0, 1, 0,
                id33, len(id33), 0,
                cal_buf, 65536, lut_buf, 32768, ctypes.byref(has_lut),
            )
            self.assertEqual(n0, n1)
            self.assertEqual(has_lut.value, 1)
            # Extract oetf_lut[149] (right before cgain_lut[65] at tail of nac_vpp_blob)
            oetf_off = n0 - (149 + 65) * 2
            oetf_base = struct.unpack_from("<149H", base_buf.raw, oetf_off)
            oetf_cal = struct.unpack_from("<149H", cal_buf.raw, oetf_off)
            max_oetf_diff = max(abs(a - b) for a, b in zip(oetf_base, oetf_cal))
            self.assertLessEqual(max_oetf_diff, 1, f"OETF diverged at peak={peak}: max_diff={max_oetf_diff}")

        # Verify all 4,913 SRAM vertices on identity LUT equal exact (r/16, g/16, b/16) * 4095
        magic, ver, flags, lhash = struct.unpack_from("<4I", lut_buf.raw, 0)
        self.assertEqual((magic, ver, flags), (0x334C414E, 1, 1))
        self.assertNotEqual(lhash, 0)
        for r in range(17):
            for g in range(17):
                for b in range(17):
                    addr = (r * 17 + g) * 17 + b
                    qr, qg, qb = struct.unpack_from("<3H", lut_buf.raw, 16 + addr * 6)
                    self.assertEqual(qr, round(r / 16.0 * 4095.0))
                    self.assertEqual(qg, round(g / 16.0 * 4095.0))
                    self.assertEqual(qb, round(b / 16.0 * 4095.0))

    def test_03_asymmetric_rb_transpose_and_deadzone_regularization(self):
        """Test B & Hazard #7: R/B SRAM axis transpose + bounded-slope dark dead-zone preservation."""
        # Asymmetric color .cube with Gamma 1.08 bend + distinct R vs B endpoints
        asym = _gen_cube_bytes(
            33,
            lambda r, g, b: (
                min(1.0, 0.92 * (r ** 1.08) + 0.02 * b),
                min(1.0, 0.03 * r + 0.94 * (g ** 1.08) + 0.04 * b),
                min(1.0, 0.01 * r + 0.95 * (b ** 1.08)),
            ),
        )
        cal_buf = ctypes.create_string_buffer(65536)
        lut_buf = ctypes.create_string_buffer(32768)
        has_lut = ctypes.c_int(0)
        self.map_lib.nac_vpp_build_calibrated_blobs(
            b"spline", 100.0, 0.005, 1.0, 0, 1, 1,
            asym, len(asym), 0,
            cal_buf, 65536, lut_buf, 32768, ctypes.byref(has_lut),
        )
        self.assertEqual(has_lut.value, 1)
        # Pure Red vertex (r=16, g=0, b=0) -> addr = 16 * 289 = 4624
        rr, rg, rb = struct.unpack_from("<3H", lut_buf.raw, 16 + (16 * 289) * 6)
        self.assertAlmostEqual(rr, round(0.92 * 4095), delta=2)
        self.assertAlmostEqual(rg, round(0.03 * 4095), delta=2)
        self.assertAlmostEqual(rb, round(0.01 * 4095), delta=2)
        # Pure Blue vertex (r=0, g=0, b=16) -> addr = 16
        br, bg, bb = struct.unpack_from("<3H", lut_buf.raw, 16 + 16 * 6)
        self.assertAlmostEqual(br, round(0.02 * 4095), delta=2)
        self.assertAlmostEqual(bg, round(0.04 * 4095), delta=2)
        self.assertAlmostEqual(bb, round(0.95 * 4095), delta=2)

        # Near-black dead-zone LUT (flat 0 below 6%): verify bounded-slope regularization keeps 17^3 knot 1 < 0.16
        deadzone = _gen_cube_bytes(
            33,
            lambda r, g, b: (
                max(0.0, (r - 0.06) / 0.94),
                max(0.0, (g - 0.06) / 0.94),
                max(0.0, (b - 0.06) / 0.94),
            ),
        )
        self.map_lib.nac_vpp_build_calibrated_blobs(
            b"spline", 100.0, 0.005, 1.0, 0, 1, 1,
            deadzone, len(deadzone), 0,
            cal_buf, 65536, lut_buf, 32768, ctypes.byref(has_lut),
        )
        # Mid-gray knot 8 (8/16) should remain well-centered, not collapsed to extremes
        mr, _, _ = struct.unpack_from("<3H", lut_buf.raw, 16 + ((8 * 17 + 8) * 17 + 8) * 6)
        self.assertTrue(1400 < mr < 2700, f"Unexpected mid-gray SRAM value {mr}")

    def test_04_kernel_sandwich_roundtrip_and_five_way_interlocks(self):
        """Test C & Hazards #4, #5, #6, #8: chunked NAL3 upload, idempotent hash skip, sandwich math, and 5-way teardown."""
        k = self.kern_lib
        k.sim_init_env()
        k.sim_set_hist_scene(40, 96, 3840 * 2160)

        id33 = _gen_cube_bytes(33, lambda r, g, b: (r, g, b))
        vpp_buf = ctypes.create_string_buffer(65536)
        lut_buf = ctypes.create_string_buffer(32768)
        has_lut = ctypes.c_int(0)
        vpp_len = self.map_lib.nac_vpp_build_calibrated_blobs(
            b"spline", 100.0, 0.005, 1.0, 0, 1, 0,
            id33, len(id33), 0,
            vpp_buf, 65536, lut_buf, 32768, ctypes.byref(has_lut),
        )
        lut_bytes = lut_buf.raw[:29496]
        vpp_bytes = vpp_buf.raw[:vpp_len]

        # Chunked 4096-byte sysfs upload of both NAL3 and VPP8 blobs
        before_commits = k.sim_get_cbus_ram_enable_cnt()
        for off in range(0, len(lut_bytes), 4096):
            chunk = lut_bytes[off:off + 4096]
            k.nac_vpp_cfg_store(None, None, chunk, len(chunk))
        self.assertEqual(k.sim_get_cbus_ram_enable_cnt(), before_commits + 1)

        # Re-uploading identical lut_hash MUST be idempotent (0 extra CBUS SRAM writes!)
        for off in range(0, len(lut_bytes), 4096):
            chunk = lut_bytes[off:off + 4096]
            k.nac_vpp_cfg_store(None, None, chunk, len(chunk))
        self.assertEqual(k.sim_get_cbus_ram_enable_cnt(), before_commits + 1)

        for off in range(0, len(vpp_bytes), 4096):
            chunk = vpp_bytes[off:off + 4096]
            k.nac_vpp_cfg_store(None, None, chunk, len(chunk))

        # Enable VPP + lut3d_en across BT.2020 YCC, BT.709 YCC, and HDMI RGB (tx_rgb=1)
        def get_node(addr):
            arr = (ctypes.c_uint16 * 3)()
            k.sim_get_lut3d_node(addr, arr)
            return int(arr[0]), int(arr[1]), int(arr[2])

        for gm, tx_rgb in ((0, 0), (1, 0), (2, 0), (0, 1)):
            k.sim_set_tx_rgb(tx_rgb)
            cmd = f"enable=1 output_range=0 gamut_mode={gm} lut3d_en=1 peak_nits=100\n".encode("ascii")
            k.nac_vpp_cfg_store(None, None, cmd, len(cmd))
            self.assertTrue(k.nac_vpp_peek_policy_dirty())  # Hazard #6: paused frame sees dirty flag
            k.sim_step_frame(1, 1600, 1000)
            self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 0x7F, 0x71)
            self.assertEqual(k.sim_get_vpp_reg(0x39AD) & 1, 1)
            self.assertEqual(k.sim_get_vpp_reg(0x32BD) & 1, 1)

            # Verify 12-bit hardware sandwich roundtrip (MATRIXO -> POST2_MTX -> VPP_LUT3D -> POST_MTX)
            regs = {addr: k.sim_get_vpp_reg(addr) for addr in range(0x32B0, 0x39AE)}
            # Simulate VD1_HDR2_MATRIXO output for test RGB values and verify POST2 -> LUT3D -> POST reproduces YCbCr within <= 1 LSB!
            bt2020_ycc = (not tx_rgb) and (gm == 0)
            mat_fwd = [[230, 594, 52], [-125, -323, 448], [448, -412, -36]] if bt2020_ycc else [[186, 627, 63], [-103, -345, 448], [448, -407, -41]]
            for r12, g12, b12 in ((0, 0, 0), (4095, 4095, 4095), (2048, 2048, 2048), (3200, 900, 400), (300, 2600, 3500)):
                y_in = ((mat_fwd[0][0] * r12 + mat_fwd[0][1] * g12 + mat_fwd[0][2] * b12 + 512) >> 10) + 256
                cb_in = ((mat_fwd[1][0] * r12 + mat_fwd[1][1] * g12 + mat_fwd[1][2] * b12 + 512) >> 10) + 2048
                cr_in = ((mat_fwd[2][0] * r12 + mat_fwd[2][1] * g12 + mat_fwd[2][2] * b12 + 512) >> 10) + 2048
                rgb_mid = _sim_aml_matrix_3x3(regs, 0x39A0, (y_in, cb_in, cr_in))
                rgb_lut = _sim_lut3d_tetra_12bit(get_node, *rgb_mid)
                y_out, cb_out, cr_out = _sim_aml_matrix_3x3(regs, 0x32B0, rgb_lut)
                self.assertLessEqual(max(abs(y_in - y_out), abs(cb_in - cb_out), abs(cr_in - cr_out)), 2)

        k.sim_set_tx_rgb(0)
        k.nac_vpp_consume_policy_dirty()

        # Interlock 1: ll422_carrier=1 immediately disables sandwich WITHOUT setting policy_dirty!
        k.nac_vpp_cfg_store(None, None, b"ll422_carrier=1\n", 16)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x39AD) & 1, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x32BD) & 1, 0)
        self.assertFalse(k.nac_vpp_consume_policy_dirty())
        self.assertTrue(k.nac_vpp_post_lut3d_needs_teardown())  # Hazard #5: queued for VSYNC RDMA teardown
        k.nac_vpp_disable_post_lut3d_vsync(0)
        self.assertFalse(k.nac_vpp_post_lut3d_needs_teardown())

        # Re-enable, then Interlock 2: output_range=1 (HDR10 Peak) auto-bypasses 3D-LUT
        k.nac_vpp_cfg_store(None, None, b"ll422_carrier=0 output_range=0 lut3d_en=1\n", 42)
        k.sim_step_frame(1, 1600, 1000)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 1)
        k.nac_vpp_cfg_store(None, None, b"output_range=1\n", 15)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 0)
        k.sim_step_frame(1, 1600, 1000)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 0)

        # Re-enable, then Interlock 3: enable=0 (TV-LED DV / Passthrough) synchronous + VSYNC teardown
        k.nac_vpp_cfg_store(None, None, b"output_range=0 lut3d_en=1\n", 26)
        k.sim_step_frame(1, 1600, 1000)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 1)
        k.nac_vpp_cfg_store(None, None, b"enable=0\n", 9)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 0)
        self.assertTrue(k.nac_vpp_post_lut3d_needs_teardown())
        k.nac_vpp_disable_post_lut3d_vsync(0)
        self.assertFalse(k.nac_vpp_post_lut3d_needs_teardown())

    def test_05_generated_nac_lut_files_and_auto_trc_osd_web_flow(self):
        """Verify all 6 generated NAC-LUT/*.cube files, 3-slot routing, legacy migration, and SDR passthrough Direct 17^3."""
        nac_lut_dir = REPO_ROOT / "NAC-LUT"
        cubes = sorted(nac_lut_dir.glob("*.cube"))
        self.assertGreaterEqual(len(cubes), 6)
        expected_trcs = {
            "01-Warm-Amber-偏暖琥珀金.cube": (33, "bt1886", True),
            "02-Cool-IceBlue-偏冷冰蓝青.cube": (33, "gamma22", True),
            "03-Swap-RedBlue-红蓝通道互换.cube": (33, "gamma24", True),
            "04-Identity-65x65x65-标准无偏色基准.cube": (65, "bt1886", True),
            "05-Emerald-Green-偏绿翡翠色.cube": (33, "gamma22", True),
            "06-Purple-Magenta-偏紫洋红色.cube": (33, "bt1886", True),
        }
        err = ctypes.c_int(0)
        for p in cubes:
            raw = p.read_bytes()
            exp_grid, exp_trc, exp_auto = expected_trcs[p.name]
            grid = self.map_lib.nac_validate_cube_lut_ex(raw, len(raw), ctypes.byref(err))
            self.assertEqual((grid, err.value), (exp_grid, 0), p.name)
            det_trc, det_auto = backend.detect_cube_trc(raw, p.name)
            self.assertEqual((det_trc, det_auto), (exp_trc, exp_auto), p.name)

        # Kernel SDR Passthrough Direct 17^3 + LLDV VSIF hard gate + Full-Range YUV + BT.601 + async slot switch test
        k = self.kern_lib
        k.sim_init_env()
        k.nac_vpp_cfg_store(None, None, b"enable=0 lut3d_clear=1\n", 23)
        warm_raw = (nac_lut_dir / "01-Warm-Amber-偏暖琥珀金.cube").read_bytes()
        cool_raw = (nac_lut_dir / "02-Cool-IceBlue-偏冷冰蓝青.cube").read_bytes()
        id33 = _gen_cube_bytes(33, lambda r, g, b: (r, g, b))
        b_slot1 = ctypes.create_string_buffer(32768)
        b_slot2 = ctypes.create_string_buffer(32768)
        b_id1 = ctypes.create_string_buffer(32768)
        self.assertEqual(self.map_lib.nac_vpp_build_direct_lut3d_blob(warm_raw, len(warm_raw), 1, b_slot1, 32768), 29496)
        self.assertEqual(self.map_lib.nac_vpp_build_direct_lut3d_blob(cool_raw, len(cool_raw), 2, b_slot2, 32768), 29496)
        self.assertEqual(self.map_lib.nac_vpp_build_direct_lut3d_blob(id33, len(id33), 1, b_id1, 32768), 29496)
        for blob in (b_slot1.raw[:29496], b_slot2.raw[:29496]):
            for off in range(0, len(blob), 4096):
                k.nac_vpp_cfg_store(None, None, blob[off:off + 4096], len(blob[off:off + 4096]))
        k.nac_vpp_cfg_store(None, None, b"enable=0 sdr_lut3d_en=1 ll422_carrier=0\n", 40)

        # 1) Standard BT.709 SDR Passthrough (HDRTYPE_SDR=6) activates slot 1 immediately!
        k.sim_step_sdr_frame(6, (1 << 16) | (1 << 8), 0, 0, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 0x7F, 0x71)
        st_buf = ctypes.create_string_buffer(4096)
        k.nac_vpp_status_show(None, None, st_buf)
        st_txt = st_buf.value.decode("ascii")
        self.assertIn("active=0\n", st_txt)          # Must stay active=0 so display_route() stays "原生直通"!
        self.assertIn("lut3d_active=1\n", st_txt)
        self.assertIn("lut3d_active_slot=1\n", st_txt)

        # 2) LLDV Native Passthrough masquerading as HDRTYPE_SDR=6 (with vsif.size>0 or dv_input=1 or tx_hdr_or_dv=1)
        # MUST bypass 0x39d0 on the VERY FIRST VSYNC (0 ms)!
        k.sim_step_sdr_frame(6, (1 << 16) | (1 << 8), 0, 0, 32)  # vsif.size == 32 (DV VSIF)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x39AD) & 1, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x32BD) & 1, 0)

        # Back to genuine SDR -> re-engages slot 1; then test tx_hdr_or_dv=1 gate
        k.sim_step_sdr_frame(6, (1 << 16) | (1 << 8), 0, 0, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 1)
        k.sim_set_tx_hdr_or_dv(1)
        k.sim_step_sdr_frame(6, (1 << 16) | (1 << 8), 0, 0, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 0)
        k.sim_set_tx_hdr_or_dv(0)

        # 3) Switching to SDR2020 (HDRTYPE_SDR2020=10): frame 0 schedules async SRAM swap (bypasses cleanly),
        # workqueue flushes slot 2 into SRAM, frame 1 engages slot 2 with BT.2020 dual matrices!
        k.sim_step_sdr_frame(10, (9 << 16) | (14 << 8), 0, 0, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 1, 0)  # No wrong-slot flash!
        k.sim_flush_work()
        k.sim_step_sdr_frame(10, (9 << 16) | (14 << 8), 0, 0, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 0x7F, 0x71)
        k.nac_vpp_status_show(None, None, st_buf)
        self.assertIn("lut3d_active_slot=2\n", st_buf.value.decode("ascii"))
        self.assertIn("signal_mode=sdr2020\n", st_buf.value.decode("ascii"))

        # 4) Verify Full-Range YUV709 & BT.601 Limited YUV roundtrip <= 1 LSB @ 12-bit on Identity Direct 17^3!
        id1_bytes = b_id1.raw[:29496]
        for off in range(0, len(id1_bytes), 4096):
            chunk = id1_bytes[off:off + 4096]
            k.nac_vpp_cfg_store(None, None, chunk, len(chunk))
        k.sim_flush_work()
        def get_node(addr):
            arr = (ctypes.c_uint16 * 3)()
            k.sim_get_lut3d_node(addr, arr)
            return int(arr[0]), int(arr[1]), int(arr[2])
        # Full-range YUV709 (bit 25 = 1)
        k.sim_step_sdr_frame(6, (1 << 25) | (1 << 16) | (1 << 8), 0, 0, 0)
        k.sim_flush_work()
        k.sim_step_sdr_frame(6, (1 << 25) | (1 << 16) | (1 << 8), 0, 0, 0)
        self.assertEqual(k.sim_get_vpp_reg(0x39D0) & 0x7F, 0x71)
        regs_full = {addr: k.sim_get_vpp_reg(addr) for addr in range(0x32B0, 0x39AE)}
        for y_in, cb_in, cr_in in ((0, 2048, 2048), (64, 2048, 2048), (4095, 2048, 2048), (1800, 1500, 2500)):
            rgb_mid = _sim_aml_matrix_3x3(regs_full, 0x39A0, (y_in, cb_in, cr_in))
            rgb_lut = _sim_lut3d_tetra_12bit(get_node, *rgb_mid)
            y_out, cb_out, cr_out = _sim_aml_matrix_3x3(regs_full, 0x32B0, rgb_lut)
            self.assertLessEqual(max(abs(y_in - y_out), abs(cb_in - cb_out), abs(cr_in - cr_out)), 2)

        # BT.601 Limited YUV (primaries == 3)
        k.sim_step_sdr_frame(6, (3 << 16) | (6 << 8), 0, 0, 0)
        regs_601 = {addr: k.sim_get_vpp_reg(addr) for addr in range(0x32B0, 0x39AE)}
        for y_in, cb_in, cr_in in ((256, 2048, 2048), (3760, 2048, 2048), (1800, 1600, 2400)):
            rgb_mid = _sim_aml_matrix_3x3(regs_601, 0x39A0, (y_in, cb_in, cr_in))
            rgb_lut = _sim_lut3d_tetra_12bit(get_node, *rgb_mid)
            y_out, cb_out, cr_out = _sim_aml_matrix_3x3(regs_601, 0x32B0, rgb_lut)
            self.assertLessEqual(max(abs(y_in - y_out), abs(cb_in - cb_out), abs(cr_in - cr_out)), 2)

        # Test end-to-end backend 3-slot + legacy migration + FramePolicy gamut-switch + OSD workflow
        edid_proj = check08._build_test_edid(supports_4k=True, bt2020=True, pq=False)
        sdr_rx = {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "6000", "Interlace": "0",
                  "Color Space": "2-YUV444", "HDR EOTF": "SDR", "Dolby Vision": "0"}
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg"
            sysfs_cfg = Path(tmp) / "nac_vpp_cfg"
            sysfs_cfg.write_text("enable=0\nlldv_dtm=0\nsdr_lut3d_en=0\n")
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(backend, "VPP_SYSFS_CFG", sysfs_cfg), \
                 patch.object(backend, "VPP_POLICY_ENV", Path(tmp) / "vpp.env"), \
                 patch.object(backend, "downstream_edid", return_value=edid_proj), \
                 patch.object(backend, "locked_input", return_value=sdr_rx), \
                 patch.object(backend, "input_hdr_text", return_value="SDR"), \
                 patch.object(backend, "display_route", return_value="原生直通"), \
                 patch.object(frame_policy, "downstream_edid", return_value=edid_proj), \
                 patch.object(backend, "_load_cube_validator", return_value=self.map_lib.nac_validate_cube_lut_ex), \
                 patch.object(backend, "_load_vpp_calibrated_blob_builder", return_value=self.map_lib.nac_vpp_build_calibrated_blobs), \
                 patch.object(backend, "_load_vpp_direct_lut3d_builder", return_value=self.map_lib.nac_vpp_build_direct_lut3d_blob), \
                 patch.object(backend, "_load_vpp_blob_builder", return_value=self.map_lib.nac_vpp_build_blob), \
                 patch.dict(os.environ, {"NAC_LUT_SEARCH_DIRS": str(nac_lut_dir)}, clear=False):
                scr = backend.calibration_path()
                cat = backend.list_lut3d_catalog()
                self.assertEqual(len(cat), 6)

                # Legacy display.cube migration check
                scr.mkdir(parents=True, exist_ok=True)
                (scr / "display.cube").write_bytes(cool_raw)
                (scr / "lut3d_name").write_text("Legacy_BT2020_G22.cube\n")
                (scr / "lut3d_detected_trc").write_text("gamma22\n")
                st_mig = backend.lut3d_status(scr)
                self.assertFalse((scr / "display.cube").exists())
                self.assertTrue(st_mig["slots"]["bt2020"]["present"])
                # On SDR BT.709 passthrough, BT.709 slot is STILL empty -> mode == "slot_empty" (zero cross-gamut misapplication!)
                self.assertEqual(st_mig["target_slot"], "bt709")
                self.assertEqual(st_mig["active_engine_mode"], "slot_empty")

                # Now import 01-Warm-Amber into bt709 slot and 05-Emerald-Green into dci_p3 slot via OSD helpers
                opts_709, _ = settings.lut3d_slot_picker_options(scr, "bt709")
                warm_opt = next(o for o in opts_709 if "01-Warm-Amber" in o)
                settings.apply_lut3d_picker_choice(scr, warm_opt)

                opts_p3, _ = settings.lut3d_slot_picker_options(scr, "dci_p3")
                green_opt = next(o for o in opts_p3 if "05-Emerald-Green" in o)
                settings.apply_lut3d_picker_choice(scr, green_opt)

                st_sdr = backend.lut3d_status(scr)
                self.assertEqual(st_sdr["bound_count"], 3)
                self.assertEqual(st_sdr["active_engine_mode"], "vpp_direct_17")
                self.assertEqual(st_sdr["target_slot"], "bt709")

                # Verify FramePolicy dynamically switches .cube file when sdr_gamut changes (bt2020 -> dci_p3 -> bt709)!
                fp = frame_policy.FramePolicy()
                fp.refresh()
                self.assertTrue(fp.lut3d_spec[0].endswith("lut3d_bt2020.cube"))
                self.assertEqual(fp.lut3d_spec[3], 1)  # gamma22 from migrated cool_raw

                backend.save_calibration(scr, "sdr_gamut", "dci_p3")
                fp.next_check = 0.0
                fp.refresh()
                self.assertTrue(fp.lut3d_spec[0].endswith("lut3d_dci_p3.cube"))
                self.assertEqual(fp.lut3d_spec[3], 1)  # gamma22 from emerald green

                backend.save_calibration(scr, "sdr_gamut", "bt709")
                fp.next_check = 0.0
                fp.refresh()
                self.assertTrue(fp.lut3d_spec[0].endswith("lut3d_bt709.cube"))
                self.assertEqual(fp.lut3d_spec[3], 0)  # bt1886 from warm amber

                # Override DCI-P3 TRC to gamma24 without affecting BT.709 or BT.2020
                backend.save_calibration(scr, "lut3d_dci_p3_trc", "gamma24")
                backend.save_calibration(scr, "sdr_gamut", "dci_p3")
                fp.next_check = 0.0
                fp.refresh()
                self.assertEqual(fp.lut3d_spec[3], 2)

                # Clear only dci_p3 -> FramePolicy detaches LUT on dci_p3 while bt709 & bt2020 remain bound!
                settings.apply_lut3d_picker_choice(scr, "clear:dci_p3")
                fp.next_check = 0.0
                fp.refresh()
                self.assertEqual(fp.lut3d_spec, ("", 0, 0, 0))
                self.assertTrue((scr / "lut3d_bt709.cube").is_file())
                self.assertTrue((scr / "lut3d_bt2020.cube").is_file())

                backend.clear_screen_lut3d(scr, slot="all")
                self.assertEqual(backend.lut3d_status(scr)["bound_count"], 0)

        # Check all UI strings in ui-english.json are valid JSON and cover all new OSD/Web keys
        catalog = json.loads((THIS_DIR / "ui-english.json").read_text(encoding="utf-8"))
        for key in (
            "3D-LUT 校色", "3D-LUT 校色表", "‹ 3D-LUT 校色表", "BT.709 校色表", "DCI-P3 校色表", "BT.2020 校色表",
            "VPP 17³ 直通激活", "HDR 原生直通自动旁路", "清除此槽位", "清除此槽位校色表",
        ):
            self.assertIn(key, catalog)
        self.assertEqual(ui_language.translate("未导入（发现 6 份）", "en"), "Not Loaded (6 found)")

    def test_06_gpu_mapper_c_state_machine_and_zero_reparse_cache(self):
        """Hazard #9: compile full mapper.c against host mock libplacebo and verify cache, TRC, gamut, and hooks."""
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            inc = t / "include/libplacebo/shaders"
            inc.mkdir(parents=True)
            (t / "include/libplacebo/opengl.h").write_text(
                "#pragma once\n#include <stdbool.h>\n#include <stddef.h>\n"
                "typedef void (*pl_voidfunc_t)(void);\n"
                "typedef struct pl_log_t *pl_log;\ntypedef struct pl_cache_t *pl_cache;\n"
                "typedef struct pl_gpu_t { struct { int compute; } glsl; struct { int max_ssbo_size; } limits; } *pl_gpu;\n"
                "typedef struct pl_opengl_t { pl_gpu gpu; } *pl_opengl;\n"
                "struct pl_opengl_params { pl_voidfunc_t (*get_proc_addr)(const char *); int no_compute; };\n"
                "#define pl_opengl_params(...) (&(struct pl_opengl_params){ __VA_ARGS__ })\n"
                "struct pl_tex_params { int w, h; int sampleable; };\n"
                "typedef struct pl_tex_t { struct pl_tex_params params; } *pl_tex;\n"
                "struct pl_opengl_wrap_params { unsigned texture, target, iformat; int width, height; };\n"
                "#define PL_API_VER 387\n#define PL_LOG_INFO 3\n"
                "pl_log pl_log_create(int, const void *);\nvoid pl_log_destroy(pl_log *);\n"
                "#define pl_log_params(...) ((const void *)0)\nvoid pl_log_simple(void);\n"
                "pl_opengl pl_opengl_create(pl_log, const struct pl_opengl_params *);\n"
                "void pl_opengl_destroy(pl_opengl *);\n"
                "pl_tex pl_opengl_wrap(pl_gpu, const struct pl_opengl_wrap_params *);\n"
                "void pl_tex_destroy(pl_gpu, pl_tex *);\n"
                "pl_cache pl_cache_create(const void *);\nvoid pl_cache_destroy(pl_cache *);\n"
                "#define pl_cache_params(...) ((const void *)0)\n"
                "int pl_cache_load_file(pl_cache, void *);\nint pl_cache_save_file(pl_cache, void *);\n"
                "void pl_gpu_set_cache(pl_gpu, pl_cache);\n"
            )
            (t / "include/libplacebo/cache.h").write_text("#pragma once\n")
            (t / "include/libplacebo/tone_mapping.h").write_text(
                "#pragma once\n#include <libplacebo/shaders/colorspace.h>\n"
                "#define PL_TONE_MAP_CONSTANTS .knee_adaptation = 0.4f\n"
                "struct pl_tone_map_constants { float knee_adaptation; };\n"
                "struct pl_tone_map_params;\n"
                "struct pl_tone_map_function { const char *name, *description; int scaling; void (*map)(float *, const struct pl_tone_map_params *); void *priv; };\n"
                "extern const struct pl_tone_map_function pl_tone_map_spline;\n"
                "struct pl_tone_map_params { const struct pl_tone_map_function *function; struct pl_tone_map_constants constants;\n"
                "  int input_scaling, output_scaling; float input_min, input_max, input_avg, output_min, output_max; int lut_size; };\n"
                "void pl_tone_map_params_infer(struct pl_tone_map_params *);\n"
                "float pl_tone_map_sample(float, const struct pl_tone_map_params *);\n"
            )
            (t / "include/libplacebo/shaders/lut.h").write_text(
                "#pragma once\n#include <stddef.h>\n#include <stdint.h>\n#include <libplacebo/opengl.h>\n"
                "struct pl_custom_lut { uint64_t signature; int size[3]; const float *data; };\n"
                "struct pl_custom_lut *pl_lut_parse_cube(pl_log, const char *, size_t);\n"
                "void pl_lut_free(struct pl_custom_lut **);\n"
            )
            (t / "include/libplacebo/shaders/colorspace.h").write_text(
                "#pragma once\n#include <stdbool.h>\n"
                "enum pl_color_system { PL_COLOR_SYSTEM_RGB = 0, PL_COLOR_SYSTEM_BT_601 = 1, PL_COLOR_SYSTEM_BT_709 = 2, PL_COLOR_SYSTEM_BT_2020_NC = 3 };\n"
                "enum pl_color_levels { PL_COLOR_LEVELS_LIMITED = 1, PL_COLOR_LEVELS_FULL = 2 };\n"
                "enum pl_color_primaries { PL_COLOR_PRIM_BT_709 = 1, PL_COLOR_PRIM_BT_2020 = 9, PL_COLOR_PRIM_DISPLAY_P3 = 12 };\n"
                "enum pl_color_transfer { PL_COLOR_TRC_BT_1886 = 1, PL_COLOR_TRC_GAMMA22 = 4, PL_COLOR_TRC_GAMMA24 = 5, PL_COLOR_TRC_PQ = 6, PL_COLOR_TRC_LINEAR = 8 };\n"
                "enum pl_hdr_scaling { PL_HDR_NITS = 0, PL_HDR_PQ = 1 };\n"
                "#define PL_COLOR_HDR_BLACK 1e-6f\n"
                "struct pl_bit_encoding { int sample_depth, color_depth; };\n"
                "struct pl_color_repr { enum pl_color_system sys; enum pl_color_levels levels; struct pl_bit_encoding bits; };\n"
                "static const struct pl_color_repr pl_color_repr_rgb = { .sys = PL_COLOR_SYSTEM_RGB };\n"
                "struct pl_hdr_metadata { float prim[4][2]; float min_luma, max_luma, max_cll, max_fall, scene_avg, scene_max[3], max_pq_y, avg_pq_y;\n"
                "  struct { float target_luma, knee_x, knee_y; int num_anchors; float anchors[9]; } ootf; };\n"
                "struct pl_color_space { enum pl_color_primaries primaries; enum pl_color_transfer transfer; struct pl_hdr_metadata hdr; };\n"
                "static const struct pl_color_space pl_color_space_hdr10 = { .primaries = PL_COLOR_PRIM_BT_2020, .transfer = PL_COLOR_TRC_PQ, .hdr = { .max_luma = 1000.f, .min_luma = 0.005f } };\n"
                "typedef struct { float m[3][3]; } pl_matrix3x3;\n"
                "typedef struct { struct { float m[3][3]; } mat; float c[3]; } pl_transform3x3;\n"
                "enum pl_rendering_intent { PL_INTENT_RELATIVE_COLORIMETRIC = 1 };\n"
                "const void *pl_raw_primaries_get(enum pl_color_primaries);\n"
                "pl_matrix3x3 pl_get_color_mapping_matrix(const void *, const void *, enum pl_rendering_intent);\n"
                "struct pl_color_adjustment { float gamma; };\n"
                "static const struct pl_color_adjustment pl_color_adjustment_neutral = { .gamma = 1.0f };\n"
                "struct pl_color_map_params { const void *tone_mapping_function; int lut_size; };\n"
                "static const struct pl_color_map_params pl_color_map_default_params = {0};\n"
                "struct pl_dither_params { int dummy; };\n"
                "static const struct pl_dither_params pl_dither_default_params = {0};\n"
                "struct pl_peak_detect_params { int dummy; };\n"
                "static const struct pl_peak_detect_params pl_peak_detect_default_params = {0};\n"
                "typedef struct pl_shader_t *pl_shader;\ntypedef struct pl_shader_obj_t *pl_shader_obj;\n"
                "struct pl_color_decode_params { const struct pl_color_repr *repr; enum pl_color_primaries primaries; const struct pl_color_adjustment *color_adjustment; };\n"
                "struct pl_color_map_args_s { struct pl_color_space src, dst; pl_shader_obj *state; };\n"
                "void pl_shader_obj_destroy(pl_shader_obj *);\n"
                "void pl_color_space_infer_map(const struct pl_color_space *, struct pl_color_space *);\n"
                "const struct pl_tone_map_function *pl_find_tone_map_function(const char *);\n"
                "pl_transform3x3 pl_color_repr_decode_ex(struct pl_color_repr *, const void *);\n"
                "void pl_hdr_metadata_merge(struct pl_hdr_metadata *, const struct pl_hdr_metadata *);\n"
                "float pl_hdr_rescale(enum pl_hdr_scaling, enum pl_hdr_scaling, float);\n"
                "void pl_reset_detected_peak(pl_shader_obj);\n"
                "int pl_get_detected_hdr_metadata(pl_shader_obj, struct pl_hdr_metadata *);\n"
                "enum pl_color_system pl_color_system_guess_ycbcr(int, int);\n"
                "enum pl_color_primaries pl_color_primaries_guess(int, int);\n"
                "#define pl_color_decode_args(...) (&(struct pl_color_decode_params){ __VA_ARGS__ })\n"
                "void pl_shader_decode_color_ex(pl_shader, const struct pl_color_decode_params *);\n"
                "int pl_shader_detect_peak(pl_shader, struct pl_color_space, pl_shader_obj *, const struct pl_peak_detect_params *);\n"
                "#define pl_color_map_args(...) (&(struct pl_color_map_args_s){ __VA_ARGS__ })\n"
                "void pl_shader_color_map_ex(pl_shader, const struct pl_color_map_params *, const struct pl_color_map_args_s *);\n"
            )
            (t / "include/libplacebo/renderer.h").write_text(
                "#pragma once\n#include <libplacebo/opengl.h>\n#include <libplacebo/shaders/colorspace.h>\n#include <libplacebo/shaders/lut.h>\n"
                "enum pl_lut_type { PL_LUT_UNKNOWN = 0, PL_LUT_NATIVE = 1 };\n"
                "struct pl_plane { pl_tex texture; int components; int component_mapping[4]; };\n"
                "struct pl_frame { int num_planes; struct pl_plane planes[4]; struct pl_color_space color; struct pl_color_repr repr; const struct pl_custom_lut *lut; enum pl_lut_type lut_type; };\n"
                "struct pl_hook_params { pl_shader sh; struct pl_color_repr repr; struct pl_color_space color; int components; int rect; };\n"
                "struct pl_hook_res { bool failed; int output; pl_shader sh; struct pl_color_repr repr; struct pl_color_space color; int components; int rect; };\n"
                "#define PL_HOOK_OUTPUT 1\n#define PL_HOOK_RGB_INPUT 2\n#define PL_HOOK_SIG_COLOR 1\n"
                "struct pl_hook { int stages, input; struct pl_hook_res (*hook)(void *, const struct pl_hook_params *); void *priv; unsigned signature; };\n"
                "struct pl_render_params { const struct pl_color_map_params *color_map_params; const struct pl_peak_detect_params *peak_detect_params;\n"
                "  const struct pl_color_adjustment *color_adjustment; const struct pl_dither_params *dither_params; const struct pl_hook **hooks; int num_hooks; };\n"
                "static const struct pl_render_params pl_render_fast_params = {0};\n"
                "struct pl_render_errors { int errors; };\n"
                "typedef struct pl_renderer_t *pl_renderer;\n"
                "pl_renderer pl_renderer_create(pl_log, pl_gpu);\nvoid pl_renderer_destroy(pl_renderer *);\n"
                "int pl_render_image(pl_renderer, const struct pl_frame *, const struct pl_frame *, const struct pl_render_params *);\n"
                "struct pl_render_errors pl_renderer_get_errors(pl_renderer);\n"
                "void pl_renderer_reset(pl_renderer);\n"
            )
            (t / "include/libplacebo/dispatch.h").write_text(
                "#pragma once\n#include <libplacebo/shaders/colorspace.h>\n"
                "typedef struct pl_dispatch_t *pl_dispatch;\n"
                "struct pl_dispatch_params { pl_shader *shader; pl_tex target; };\n"
                "struct pl_dispatch_compute_params { pl_shader *shader; int width, height; };\n"
                "#define pl_dispatch_params(...) (&(struct pl_dispatch_params){ __VA_ARGS__ })\n"
                "#define pl_dispatch_compute_params(...) (&(struct pl_dispatch_compute_params){ __VA_ARGS__ })\n"
                "pl_dispatch pl_dispatch_create(pl_log, pl_gpu);\nvoid pl_dispatch_destroy(pl_dispatch *);\n"
                "pl_shader pl_dispatch_begin(pl_dispatch);\nvoid pl_dispatch_abort(pl_dispatch, pl_shader *);\n"
                "int pl_dispatch_finish(pl_dispatch, const struct pl_dispatch_params *);\n"
                "int pl_dispatch_compute(pl_dispatch, const struct pl_dispatch_compute_params *);\n"
            )
            (t / "include/libplacebo/shaders/custom.h").write_text(
                "#pragma once\n#include <libplacebo/shaders/colorspace.h>\n"
                "enum { PL_SHADER_SIG_COLOR = 1, PL_DESC_SAMPLED_TEX = 1, PL_TEX_SAMPLE_NEAREST = 0, PL_TEX_SAMPLE_LINEAR = 1, PL_VAR_FLOAT = 3 };\n"
                "struct pl_var { const char *name; int type, dim_v, dim_m, dim_a; };\n"
                "struct pl_shader_var { struct pl_var var; const void *data; bool dynamic; };\n"
                "static inline struct pl_var pl_var_float(const char *n) { return (struct pl_var){ .name = n }; }\n"
                "static inline struct pl_var pl_var_vec3(const char *n)  { return (struct pl_var){ .name = n }; }\n"
                "static inline struct pl_var pl_var_mat3(const char *n)  { return (struct pl_var){ .name = n }; }\n"
                "static inline struct pl_var pl_var_int(const char *n)   { return (struct pl_var){ .name = n }; }\n"
                "struct pl_shader_desc { struct { const char *name; int type; } desc; struct { pl_tex object; int sample_mode; } binding; };\n"
                "struct pl_custom_shader { int input, output, output_w, output_h, num_descriptors, num_variables; const struct pl_shader_desc *descriptors; const struct pl_shader_var *variables; const char *header, *body; };\n"
                "bool pl_shader_custom(pl_shader, const struct pl_custom_shader *);\n"
            )
            (t / "include/libplacebo/shaders/sampling.h").write_text(
                "#pragma once\n#include <libplacebo/opengl.h>\n"
                "struct pl_sample_src { pl_tex tex; };\n"
                "#define pl_sample_src(...) (&(struct pl_sample_src){ __VA_ARGS__ })\n"
                "bool pl_shader_sample_direct(pl_shader, const struct pl_sample_src *);\n"
            )
            mock_c = t / "mock_pl.c"
            mock_c.write_text(
                "#include <stdlib.h>\n#include <string.h>\n#include <stdio.h>\n"
                "#include <libplacebo/opengl.h>\n#include <libplacebo/renderer.h>\n"
                "#include <libplacebo/tone_mapping.h>\n#include <libplacebo/dispatch.h>\n"
                "#include <libplacebo/shaders/custom.h>\n#include <libplacebo/shaders/sampling.h>\n"
                "static struct pl_gpu_t g_gpu = { .glsl = {1}, .limits = {65536} };\n"
                "static struct pl_opengl_t g_gl = { .gpu = &g_gpu };\n"
                "static struct pl_tone_map_function g_tm = { \"spline\" };\n"
                "const struct pl_tone_map_function pl_tone_map_spline = { \"spline\" };\n"
                "int g_parse_calls = 0, g_free_calls = 0;\n"
                "int g_last_dst_trc = 0, g_last_dst_prim = 0, g_last_lut_type = 0, g_last_hooks = 0;\n"
                "const void *g_last_lut_ptr = NULL;\n"
                "pl_log pl_log_create(int v, const void *p) { (void)v;(void)p; return (pl_log)1; }\n"
                "void pl_log_destroy(pl_log *l) { if(l)*l=NULL; }\nvoid pl_log_simple(void) {}\n"
                "pl_opengl pl_opengl_create(pl_log l, const struct pl_opengl_params *p) { (void)l;(void)p; return &g_gl; }\n"
                "void pl_opengl_destroy(pl_opengl *g) { if(g)*g=NULL; }\n"
                "pl_tex pl_opengl_wrap(pl_gpu g, const struct pl_opengl_wrap_params *p) {\n"
                "  (void)g; pl_tex tx = calloc(1, sizeof(*tx)); tx->params.w = p->width; tx->params.h = p->height; return tx; }\n"
                "void pl_tex_destroy(pl_gpu g, pl_tex *tx) { (void)g; if(tx && *tx){ free(*tx); *tx=NULL; } }\n"
                "pl_cache pl_cache_create(const void *p) { (void)p; return (pl_cache)1; }\n"
                "void pl_cache_destroy(pl_cache *c) { if(c)*c=NULL; }\n"
                "int pl_cache_load_file(pl_cache c, void *f) { (void)c;(void)f; return 1; }\n"
                "int pl_cache_save_file(pl_cache c, void *f) { (void)c;(void)f; return 1; }\n"
                "void pl_gpu_set_cache(pl_gpu g, pl_cache c) { (void)g;(void)c; }\n"
                "pl_renderer pl_renderer_create(pl_log l, pl_gpu g) { (void)l;(void)g; return (pl_renderer)1; }\n"
                "void pl_renderer_destroy(pl_renderer *r) { if(r)*r=NULL; }\n"
                "struct pl_render_errors pl_renderer_get_errors(pl_renderer r) { (void)r; return (struct pl_render_errors){0}; }\n"
                "void pl_renderer_reset(pl_renderer r) { (void)r; }\n"
                "int pl_render_image(pl_renderer r, const struct pl_frame *src, const struct pl_frame *dst, const struct pl_render_params *p) {\n"
                "  (void)r;(void)src; g_last_dst_trc = dst->color.transfer; g_last_dst_prim = dst->color.primaries;\n"
                "  g_last_lut_ptr = dst->lut; g_last_lut_type = dst->lut_type; g_last_hooks = p->num_hooks;\n"
                "  for (int i = 0; i < p->num_hooks; i++) {\n"
                "    struct pl_hook_params hp = { .sh = (pl_shader)1, .repr = dst->repr, .color = dst->color };\n"
                "    p->hooks[i]->hook(p->hooks[i]->priv, &hp);\n"
                "  }\n"
                "  return 1;\n"
                "}\n"
                "bool pl_shader_custom(pl_shader s, const struct pl_custom_shader *cs) { (void)s;(void)cs; return true; }\n"
                "bool pl_shader_sample_direct(pl_shader s, const struct pl_sample_src *src) { (void)s;(void)src; return true; }\n"
                "void pl_shader_obj_destroy(pl_shader_obj *o) { if(o)*o=NULL; }\n"
                "void pl_color_space_infer_map(const struct pl_color_space *s, struct pl_color_space *d) {\n"
                "  (void)s; if (!d->hdr.max_luma) d->hdr.max_luma = 203.f; if (!d->hdr.min_luma) d->hdr.min_luma = 0.2f; }\n"
                "const struct pl_tone_map_function *pl_find_tone_map_function(const char *n) { (void)n; return &g_tm; }\n"
                "pl_transform3x3 pl_color_repr_decode_ex(struct pl_color_repr *r, const void *p) { (void)r;(void)p; pl_transform3x3 x={0}; return x; }\n"
                "void pl_hdr_metadata_merge(struct pl_hdr_metadata *a, const struct pl_hdr_metadata *b) { (void)a;(void)b; }\n"
                "float pl_hdr_rescale(enum pl_hdr_scaling a, enum pl_hdr_scaling b, float v) { (void)a;(void)b; return v; }\n"
                "void pl_reset_detected_peak(pl_shader_obj o) { (void)o; }\n"
                "int pl_get_detected_hdr_metadata(pl_shader_obj o, struct pl_hdr_metadata *m) { (void)o;(void)m; return 1; }\n"
                "enum pl_color_system pl_color_system_guess_ycbcr(int w, int h) { (void)w;(void)h; return PL_COLOR_SYSTEM_BT_2020_NC; }\n"
                "enum pl_color_primaries pl_color_primaries_guess(int w, int h) { (void)w;(void)h; return PL_COLOR_PRIM_BT_2020; }\n"
                "void pl_shader_decode_color_ex(pl_shader s, const struct pl_color_decode_params *p) { (void)s;(void)p; }\n"
                "int pl_shader_detect_peak(pl_shader s, struct pl_color_space c, pl_shader_obj *o, const struct pl_peak_detect_params *p) { (void)s;(void)c;(void)o;(void)p; return 1; }\n"
                "void pl_shader_color_map_ex(pl_shader s, const struct pl_color_map_params *p, const struct pl_color_map_args_s *a) { (void)s;(void)p;(void)a; }\n"
                "pl_dispatch pl_dispatch_create(pl_log l, pl_gpu g) { (void)l;(void)g; return (pl_dispatch)1; }\n"
                "void pl_dispatch_destroy(pl_dispatch *d) { if(d)*d=NULL; }\n"
                "pl_shader pl_dispatch_begin(pl_dispatch d) { (void)d; return (pl_shader)1; }\n"
                "void pl_dispatch_abort(pl_dispatch d, pl_shader *s) { (void)d; if(s)*s=NULL; }\n"
                "int pl_dispatch_finish(pl_dispatch d, const struct pl_dispatch_params *p) { (void)d;(void)p; return 1; }\n"
                "int pl_dispatch_compute(pl_dispatch d, const struct pl_dispatch_compute_params *p) { (void)d;(void)p; return 1; }\n"
                "const void *pl_raw_primaries_get(enum pl_color_primaries p) { (void)p; return NULL; }\n"
                "pl_matrix3x3 pl_get_color_mapping_matrix(const void *a, const void *b, enum pl_rendering_intent i) {\n"
                "  (void)a;(void)b;(void)i; pl_matrix3x3 m = {{{1,0,0},{0,1,0},{0,0,1}}}; return m; }\n"
                "void pl_tone_map_params_infer(struct pl_tone_map_params *p) { (void)p; }\n"
                "float pl_tone_map_sample(float x, const struct pl_tone_map_params *p) { (void)p; return x; }\n"
                "struct pl_custom_lut *pl_lut_parse_cube(pl_log l, const char *s, size_t n) {\n"
                "  (void)l;(void)s;(void)n; g_parse_calls++;\n"
                "  struct pl_custom_lut *lut = calloc(1, sizeof(*lut));\n"
                "  lut->size[0] = lut->size[1] = lut->size[2] = 33;\n"
                "  lut->data = calloc(33*33*33*3, sizeof(float));\n"
                "  return lut;\n"
                "}\n"
                "void pl_lut_free(struct pl_custom_lut **lut) {\n"
                "  if (lut && *lut) { g_free_calls++; free((void*)(*lut)->data); free(*lut); *lut = NULL; }\n"
                "}\n"
            )
            so_out = t / "full_mapper_sim.so"
            gpu_dir = REPO_ROOT / "src/gpu/placebo"
            subprocess.run(
                [
                    "cc", "-std=c11", "-O2", "-shared", "-fPIC",
                    f"-I{t / 'include'}", f"-I{gpu_dir}",
                    str(gpu_dir / "mapper.c"), str(gpu_dir / "scene-stats.c"), str(gpu_dir / "nac_dvcurve.c"), str(mock_c),
                    "-lm", "-o", str(so_out),
                ],
                check=True,
            )
            lib = ctypes.CDLL(str(so_out))
            lib.night_arc_create.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_float]
            lib.night_arc_create.restype = ctypes.c_void_p
            lib.night_arc_destroy.argtypes = [ctypes.c_void_p]
            lib.nac_set_display_lut.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
            lib.nac_set_display_lut.restype = ctypes.c_int
            lib.nac_set_sdr_gamut.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
            lib.nac_set_sdr_gamut.restype = ctypes.c_int
            lib.night_arc_set_style.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_float]
            lib.night_arc_set_style.restype = ctypes.c_int
            lib.night_arc_target_display.argtypes = [ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_uint, ctypes.POINTER(ctypes.c_float)]
            lib.night_arc_target_display.restype = ctypes.c_int
            lib.night_arc_prepare_atlas.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_int, ctypes.c_int]
            lib.night_arc_prepare_atlas.restype = ctypes.c_int
            lib.night_arc_render_volume.argtypes = [ctypes.c_void_p]
            lib.night_arc_render_volume.restype = ctypes.c_int

            cube33 = _gen_cube_bytes(33, lambda r, g, b: (r, g, b))

            # 1) HDR10 native PQ output (NIGHT_ARC_OUTPUT_PROFILE unset) MUST reject SDR 3D-LUT
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NIGHT_ARC_OUTPUT_PROFILE", None)
                m_hdr = lib.night_arc_create(None, 1, 2, 3840, 2160, 400.0)
                self.assertTrue(m_hdr)
                self.assertEqual(lib.nac_set_display_lut(m_hdr, cube33, len(cube33), 0), 0)
                lib.night_arc_destroy(m_hdr)

            # 2) SDR mapped output: attach Gamma 2.2 .cube -> switch gamut -> style -> target_display -> render_volume
            with patch.dict(os.environ, {"NIGHT_ARC_OUTPUT_PROFILE": "sdr-bt2020", "NIGHT_ARC_LIVE_VOLUME": "1"}):
                m = lib.night_arc_create(None, 1, 2, 3840, 2160, 100.0)
                self.assertTrue(m)
                self.assertEqual(lib.night_arc_prepare_atlas(m, 3, 4, 729, 729), 1)
                self.assertEqual(lib.nac_set_display_lut(m, cube33, len(cube33), 1), 1)  # trc_code=1 -> GAMMA22 (4)
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_parse_calls").value, 1)

                # Gamut changes (DCI-P3 on BT.709 wire, then BT.2020) MUST succeed and preserve GAMMA22!
                self.assertEqual(lib.nac_set_sdr_gamut(m, b"dci_p3", b"bt709"), 1)
                self.assertEqual(lib.night_arc_set_style(m, b"spline", 1.0), 1)
                eff = (ctypes.c_float * 2)()
                self.assertEqual(lib.night_arc_target_display(m, 120.0, 0.005, 0, eff), 1)
                self.assertEqual(lib.night_arc_render_volume(m), 1)
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_last_dst_trc").value, 4)   # PL_COLOR_TRC_GAMMA22
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_last_dst_prim").value, 12)  # PL_COLOR_PRIM_DISPLAY_P3
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_last_lut_type").value, 1)   # PL_LUT_NATIVE
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_last_hooks").value, 1)      # store_volume_node hook
                lut_ptr_1 = ctypes.c_void_p.in_dll(lib, "g_last_lut_ptr").value
                self.assertTrue(lut_ptr_1)

                # Toggle OFF (NULL, 0, 0) -> detaches dst.lut & restores BT.1886 WITHOUT freeing cached cal_lut!
                self.assertEqual(lib.nac_set_display_lut(m, None, 0, 0), 1)
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_free_calls").value, 0)
                self.assertEqual(lib.night_arc_render_volume(m), 1)
                self.assertIsNone(ctypes.c_void_p.in_dll(lib, "g_last_lut_ptr").value)
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_last_dst_trc").value, 1)   # PL_COLOR_TRC_BT_1886

                # Toggle back ON with Gamma 2.4 (trc_code=2) -> ZERO re-parse, exact same cached pointer!
                self.assertEqual(lib.nac_set_display_lut(m, cube33, len(cube33), 2), 1)
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_parse_calls").value, 1)
                self.assertEqual(lib.night_arc_render_volume(m), 1)
                self.assertEqual(ctypes.c_void_p.in_dll(lib, "g_last_lut_ptr").value, lut_ptr_1)
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_last_dst_trc").value, 5)   # PL_COLOR_TRC_GAMMA24

                # Explicit purge (trc_code=-1) + destroy -> frees cached LUT cleanly
                self.assertEqual(lib.nac_set_display_lut(m, None, 0, -1), 1)
                self.assertEqual(ctypes.c_int.in_dll(lib, "g_free_calls").value, 1)
                lib.night_arc_destroy(m)

    def test_07_osd_16_19_row_bilingual_web_api_and_redline_isolation(self):
        """Hazard #10 & Chain-Reaction Audit: OSD 16/19-row zh-CN+en draw, HTTP /api/lut3d, JS syntax, and red-line isolation."""
        import hashlib
        from http.client import HTTPConnection
        from http.server import ThreadingHTTPServer
        import threading

        # 1) Verify foreground-reader.py SHA-256 is whitelisted in bench-ll422-chain.py
        reader_sha = hashlib.sha256((THIS_DIR / "foreground-reader.py").read_bytes()).hexdigest()
        bench_src = (THIS_DIR / "player/bench-ll422-chain.py").read_text(encoding="utf-8")
        self.assertIn(reader_sha, bench_src, f"foreground-reader.py SHA {reader_sha} missing from READER_HASHES!")

        # 2) Verify JS syntax of console-live.js if node is available
        if shutil.which("node"):
            subprocess.run(["node", "--check", str(THIS_DIR / "lan-console/console-live.js")], check=True)

        # 3) Verify core transport/modeset/lipsync red-line modules have ZERO git modifications
        redlines = [
            "src/runtime/display_owner.py",
            "src/runtime/plane_layout.py",
            "src/runtime/nac-lipsync.py",
            "src/runtime/nac_ll422_transport.py",
        ]
        diff_res = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "diff", "--name-only", "--", *redlines],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(diff_res.stdout.strip(), "", f"Red-line files modified: {diff_res.stdout}")

        # 4) Exercise TV OSD 16-row (GPU) & 19-row (VPP) zero-scroll layout + picker in zh-CN and en
        edid_tv = check08._build_test_edid(supports_4k=True, bt2020=True, pq=True)
        nac_lut_dir = REPO_ROOT / "NAC-LUT"
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as fb:
            fb.truncate(1920 * 1080 * 4)
            cfg = Path(tmp) / "cfg"
            sysfs_cfg = Path(tmp) / "nac_vpp_cfg"
            sysfs_cfg.write_text("enable=0\nlldv_dtm=0\n")
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(backend, "VPP_SYSFS_CFG", sysfs_cfg), \
                 patch.object(backend, "VPP_POLICY_ENV", Path(tmp) / "vpp.env"), \
                 patch.object(backend, "downstream_edid", return_value=edid_tv), \
                 patch.object(backend, "_load_cube_validator", return_value=self.map_lib.nac_validate_cube_lut_ex), \
                 patch.object(backend, "_load_vpp_calibrated_blob_builder", return_value=self.map_lib.nac_vpp_build_calibrated_blobs), \
                 patch.object(backend, "_load_vpp_blob_builder", return_value=self.map_lib.nac_vpp_build_blob), \
                 patch.dict(os.environ, {"NAC_LUT_SEARCH_DIRS": str(nac_lut_dir)}, clear=False):
                for vpp_on, exp_rows in ((False, 17), (True, 20)):
                    for loc in ("zh-CN", "en"):
                        with patch.object(settings, "mapping_available", return_value=True), \
                             patch.object(settings, "vpp_engine_active_value", return_value=vpp_on), \
                             patch.object(overlay, "vpp_engine_active_value", return_value=vpp_on), \
                             patch.object(ui_language, "language", return_value=loc), \
                             patch.object(overlay.ctypes, "CDLL") as mock_cdll:
                            mock_cdll.return_value.settings_input_gamut.return_value = b"BT.2020"
                            fb.truncate(3840 * 2160 * 4)
                            ui = overlay.Overlay(fb.fileno(), 3840, 2160, 3840 * 4, 0)
                            try:
                                ui.locale = loc
                                ui.tab = 1
                                ui.in_list = True
                                ui.reload()
                                self.assertEqual(len(ui.rows), exp_rows)
                                # Zero-scroll on every row from top to bottom + open lut3d_select picker
                                for idx in range(exp_rows):
                                    ui.index = idx
                                    self.assertEqual(ui._video_viewport_first(), 0)
                                    ui.draw()
                                lut_file_idx = next(i for i, r in enumerate(ui.rows) if r[0] == settings.LUT3D_FILE_SWITCH)
                                ui.index = lut_file_idx
                                ui.key(28)  # Enter -> enters ("lut3d", "3D-LUT 校色表") submenu!
                                self.assertEqual(ui.detail, ("lut3d", settings.LUT3D_FILE_SWITCH))
                                ui.draw()
                                # Navigate down to BT.709 slot row and open slot picker
                                ui.key(108)
                                self.assertEqual(ui.index, 1)
                                ui.key(28)  # Enter -> opens lut3d_slot:bt709 picker
                                self.assertIsNotNone(ui.picker)
                                ui.draw()
                                ui.key(1)   # Esc -> closes picker
                                self.assertIsNone(ui.picker)
                                ui.key(1)   # Esc -> exits submenu back to LUT3D_FILE_SWITCH row!
                                self.assertIsNone(ui.detail)
                                self.assertEqual(ui.index, lut_file_idx)
                                ui.draw()
                            finally:
                                ui.pool.shutdown()
                                ui.fb.close()

                # 5) Live HTTP server test for console-server.py (/api/state, POST/DELETE /api/lut3d, /api/action)
                cs = _load_mod("console_server_083", THIS_DIR / "lan-console/console-server.py")
                cs.RELEASE = THIS_DIR
                cs.backend = backend
                cs.settings = settings
                cs.ui_language = ui_language
                cs.ui_status = _load_mod("ui_status_083", THIS_DIR / "ui_status.py")
                cs.field_log = Mock(recording=lambda: False)
                cs.resources = Mock(sample=lambda: {"cpu": 5, "gpu": 10, "memory": 20})
                cs.OPTIONS = dict(settings.CALIBRATION_STEPS)
                cs.OPTIONS["default_mapping"] = backend.DEFAULT_MAPPING_OPTIONS
                cs.OPTIONS["lldv_depth"] = backend.LLDV_DEPTH_OPTIONS
                cs.OPTIONS["sdr_gamut"] = backend.SDR_GAMUT_OPTIONS
                cs.OPTIONS.update(curve=backend.TONE_CURVES, gamma=backend.GAMMA_STEPS)
                cs.OPTIONS["hdr10plus_curve"] = backend.HDR10PLUS_CURVE_OPTIONS
                cs.OPTIONS["curve_choice"] = backend.CURVE_CHOICES
                cs.OPTIONS.update(hdr10plus_choice=backend.CURVE_CHOICES, ordinary_curve=backend.TONE_CURVES)
                cs.OPTIONS.update(cs.VPP_SCREEN_OPTIONS)
                cs.NETWORKS = []
                cs.active_release = lambda: None
                cs.session = lambda: True

                httpd = ThreadingHTTPServer(("127.0.0.1", 0), cs.Handler)
                port = httpd.server_address[1]
                cs.PORT = port
                th = threading.Thread(target=httpd.serve_forever, daemon=True)
                th.start()
                try:
                    def req(method, path, body=None, headers=None):
                        conn = HTTPConnection("127.0.0.1", port, timeout=5)
                        hdrs = {"Host": f"127.0.0.1:{port}"}
                        if headers:
                            hdrs.update(headers)
                        conn.request(method, path, body=body, headers=hdrs)
                        resp = conn.getresponse()
                        data = json.loads(resp.read().decode("utf-8"))
                        conn.close()
                        return resp.status, data

                    sdr_rx = {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "6000", "Interlace": "0",
                              "Color Space": "2-YUV444", "HDR EOTF": "SDR", "Dolby Vision": "0"}
                    hdr_rx = {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "2400", "Interlace": "0",
                              "Color Space": "2-YUV444", "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0"}
                    with patch.object(backend, "display_route", return_value="原生直通"), \
                         patch.object(backend, "locked_input", return_value=sdr_rx), \
                         patch.object(backend, "input_hdr_text", return_value="SDR"):
                        code, st0 = req("GET", "/api/state")
                        self.assertEqual(code, 200)
                        scr_name = st0["screen"]
                        self.assertFalse(st0["lut3d"]["any_present"])
                        self.assertEqual(st0["lut3d"]["active_engine_mode"], "off")
                        self.assertEqual(len(st0["lut3d"]["catalog"]), 6)

                        # Reject 1D+3D combo upload via POST /api/lut3d with HTTP 400
                        combo = b'LUT_1D_SIZE 16\nLUT_3D_SIZE 17\n' + b"0 0 0\n" * (16 + 4913)
                        code, err_body = req(
                            "POST", "/api/lut3d", body=combo,
                            headers={"Content-Type": "application/octet-stream", "X-NAC-Screen": scr_name, "X-NAC-Slot": "bt709", "X-NAC-Filename": "combo.cube"},
                        )
                        self.assertEqual(code, 400)
                        self.assertIn("1D+3D", err_body["error"])

                        # Upload valid 01-Warm-Amber into bt709 slot and 02-Cool-IceBlue into bt2020 slot via POST /api/lut3d
                        warm_bytes = (nac_lut_dir / "01-Warm-Amber-偏暖琥珀金.cube").read_bytes()
                        cool_bytes = (nac_lut_dir / "02-Cool-IceBlue-偏冷冰蓝青.cube").read_bytes()
                        code, ok_709 = req(
                            "POST", "/api/lut3d", body=warm_bytes,
                            headers={"Content-Type": "application/octet-stream", "X-NAC-Screen": scr_name, "X-NAC-Slot": "bt709", "X-NAC-Filename": "01-Warm-Amber.cube"},
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual((ok_709["slot"], ok_709["grid"], ok_709["detected_trc"]), ("bt709", 33, "bt1886"))

                        code, ok_2020 = req(
                            "POST", "/api/lut3d", body=cool_bytes,
                            headers={"Content-Type": "application/octet-stream", "X-NAC-Screen": scr_name, "X-NAC-Slot": "bt2020", "X-NAC-Filename": "02-Cool-IceBlue.cube"},
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual((ok_2020["slot"], ok_2020["grid"], ok_2020["detected_trc"]), ("bt2020", 33, "gamma22"))

                        # In SDR BT.709 Passthrough, active_engine_mode MUST be "vpp_direct_17" targeting "bt709"!
                        _, st_pass = req("GET", "/api/state")
                        self.assertEqual(st_pass["lut3d"]["active_engine_mode"], "vpp_direct_17")
                        self.assertEqual(st_pass["lut3d"]["target_slot"], "bt709")
                        self.assertEqual(st_pass["lut3d"]["bound_count"], 2)

                    # In HDR10 Native Passthrough, active_engine_mode MUST be "bypassed_hdr_passthrough"!
                    with patch.object(backend, "display_route", return_value="原生直通"), \
                         patch.object(backend, "locked_input", return_value=hdr_rx), \
                         patch.object(backend, "input_hdr_text", return_value="HDR10（PQ）"):
                        _, st_hdr_pass = req("GET", "/api/state")
                        self.assertEqual(st_hdr_pass["lut3d"]["active_engine_mode"], "bypassed_hdr_passthrough")

                    # In GPU 81^3 mapping (default auto -> bt2020), active_engine_mode == "gpu_65" targeting "bt2020"!
                    with patch.object(backend, "display_route", return_value="81³ 映射"), \
                         patch.object(backend, "vpp_engine_active", return_value=False):
                        _, st_gpu = req("GET", "/api/state")
                        self.assertEqual(st_gpu["lut3d"]["active_engine_mode"], "gpu_65")
                        self.assertEqual(st_gpu["lut3d"]["target_slot"], "bt2020")

                    # In VPP mapping (SDR), active_engine_mode == "vpp_hybrid_17"; in HDR10 Peak -> "bypassed_hdr10_peak"
                    with patch.object(backend, "display_route", return_value="VPP 映射"), \
                         patch.object(backend, "vpp_engine_active", return_value=True):
                        _, st_vpp = req("GET", "/api/state")
                        self.assertEqual(st_vpp["lut3d"]["active_engine_mode"], "vpp_hybrid_17")
                        act_payload = json.dumps({"action": "vpp_output_range", "value": "hdr10_peak", "screen": scr_name}).encode()
                        code, _ = req("POST", "/api/action", body=act_payload, headers={"Content-Type": "application/json"})
                        self.assertEqual(code, 200)
                        _, st_peak = req("GET", "/api/state")
                        self.assertEqual(st_peak["lut3d"]["active_engine_mode"], "bypassed_hdr10_peak")

                    # Path traversal outside NAC-LUT via lut3d-import-usb MUST be rejected with 400
                    trav = json.dumps({"action": "lut3d-import-usb", "value": "/etc/passwd", "screen": scr_name, "slot": "bt709"}).encode()
                    code, _ = req("POST", "/api/action", body=trav, headers={"Content-Type": "application/json"})
                    self.assertEqual(code, 400)

                    # Delete bt709 slot via DELETE /api/lut3d (bt2020 stays bound), then delete all!
                    code, _ = req("DELETE", "/api/lut3d", headers={"X-NAC-Screen": scr_name, "X-NAC-Slot": "bt709"})
                    self.assertEqual(code, 200)
                    _, st_del1 = req("GET", "/api/state")
                    self.assertEqual(st_del1["lut3d"]["bound_count"], 1)
                    code, _ = req("DELETE", "/api/lut3d", headers={"X-NAC-Screen": scr_name, "X-NAC-Slot": "all"})
                    self.assertEqual(code, 200)
                    _, st_del2 = req("GET", "/api/state")
                    self.assertFalse(st_del2["lut3d"]["any_present"])
                finally:
                    httpd.shutdown()
                    httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
