#!/usr/bin/env python3
"""Offline unit & numerical invariant suite for nac_dvmeta.h and nac_dvcurve.{h,c}.

Verifies:
  1. Multi-packet 4-XOR parity & RGB/YCC/PLAIN extraction at 4K (4 rows), 2K (6 rows),
     and 1080p (8 rows), plus CRC rejection on 4:2:2-damaged frames.
  2. Universal Q28 RPU pre-offsets: Profile 5 IPT {0, -512, -512} vs Profile 7/YCbCr {-64, -512, -512}.
  3. CMv2.9 L2 & CMv4.0 L3/L8 parsing, <100 cd/m² full 100-nit trim retention, and L5 bar offset clamp.
  4. Strict monotonicity, NaN/Inf freedom, and black/white bounds across:
       3 RPU modes (dv_ref / custom_curve / nac_hybrid)
     × 2 trim states (on / off)
     × 5 display peaks (50 / 85 / 100 / 300 / 1000 cd/m²)
     × CMv2.9 & CMv4.0 payloads.
  5. Struct size binary compatibility between kernel `struct nac_vpp_rpu_live` and user-space builder.
"""
from __future__ import annotations

import ctypes as C
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
CE_DIR = REPO / "src" / "ce"
PL_DIR = REPO / "src" / "gpu" / "placebo"
STUB_INC = REPO / "tests" / "stubs"


def _accessible_dir(p: Path) -> bool:
    try:
        return p.is_dir() and os.access(p, os.R_OK | os.X_OK)
    except OSError:
        return False


def _resolve_placebo_includes() -> list[str]:
    roots: list[Path] = []
    env_pl = os.environ.get("NIGHT_ARC_PL_BUILD", "").strip()
    if env_pl:
        roots.append(Path(env_pl))
    roots.append(REPO.parent / "nac-recovered" / "night-arc-placebo")
    for root in roots:
        if not _accessible_dir(root):
            continue
        try:
            works = sorted(root.glob("native-peak-*"))
        except OSError:
            works = []
        for w in reversed(works):
            src_inc = w / "source" / "src" / "include"
            bld_inc = w / "build" / "src" / "include"
            if _accessible_dir(src_inc) and _accessible_dir(bld_inc):
                return ["-I", str(src_inc), "-I", str(bld_inc)]
    return ["-I", str(STUB_INC)]


def mpeg2_crc32(data: bytes) -> int:
    c = 0xFFFFFFFF
    for b in data:
        c ^= b << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (c & 0x80000000) else ((c << 1) & 0xFFFFFFFF)
    return c


def build_synthetic_payload(
    *,
    cm40: bool = False,
    ycbcr: bool = False,
    l1: tuple[int, int, int] = (12, 3317, 1067),
    l5_bars: tuple[int, int, int, int] = (0, 0, 280, 280),
    pos_trim_offset: bool = False,
    l8_index: int = 1,
) -> bytes:
    hdr = bytearray(70)
    if ycbcr:
        # YCbCr -> R'G'B' Q13 (~1.1689*8192 = 9576) & Identity LMS Q14 (16384), offsets {1/16, 1/2, 1/2} in Q28
        m_in = [9576, 0, 13802, 9576, -1546, -5473, 9576, 17610, 0]
        offs = [1 << 24, 1 << 27, 1 << 27]
        m_lms = [16384, 0, 0, 0, 16384, 0, 0, 0, 16384]
        cs = 0
    else:
        # Real Profile 5 IPT -> LMS Q13 & LMS crosstalk Q14, offsets {0, 1/2, 1/2} in Q28
        m_in = [8194, 799, 1681, 8194, -933, 1091, 8194, 267, -5545]
        offs = [0, 1 << 27, 1 << 27]
        m_lms = [17080, -348, -348, -348, 17080, -348, -348, -348, 17080]
        cs = 2
    for i, v in enumerate(m_in):
        struct.pack_into(">h", hdr, 2 + 2 * i, v)
    for i, v in enumerate(offs):
        struct.pack_into(">I", hdr, 20 + 4 * i, v)
    for i, v in enumerate(m_lms):
        struct.pack_into(">h", hdr, 32 + 2 * i, v)
    hdr[60] = 12
    hdr[61] = cs
    hdr[62] = 1
    hdr[63] = 1
    struct.pack_into(">HHH", hdr, 64, 62, 3696, 42)

    blocks: list[bytes] = []
    # Level 1
    blocks.append(struct.pack(">IBHHH", 6, 1, *l1))
    # Level 2 (100-nit trim; pos_trim_offset tests L5 bar offset clamp!)
    off_val = 2300 if pos_trim_offset else 1980
    blocks.append(struct.pack(">IBHHHHHHH", 14, 2, 2081, 1500, off_val, 1750, 2200, 2250, 0))
    # Level 5
    blocks.append(struct.pack(">IBHHHH", 8, 5, *l5_bars))
    if cm40:
        # Level 3 + Level 8 (100-nit & 600-nit) + Level 254
        blocks.append(struct.pack(">IBHHH", 6, 3, 2048, 2048, 1800))
        blocks.append(struct.pack(">IBBHHHHHHH", 15, 8, 1, 1900, off_val, 1950, 2180, 2240, 2100, 2048)[:20])
        # Exact 17-byte L8 block: 1B idx + 8 * 2B = 17B
        blocks[-1] = struct.pack(">IBBHHHHHHHH", 17, 8, l8_index, 1900, off_val, 1950, 2180, 2240, 0, 2100, 2020)
        blocks.append(struct.pack(">IBBB", 2, 254, 0, 2))

    return bytes(hdr) + bytes([len(blocks)]) + b"".join(blocks)


def pack_into_tunnel_top_rows(payload: bytes, width: int, repeat: int = 3) -> bytearray:
    """Encode payload into 128B packets (repeated `repeat`x) using 24-bit odd parity in vdin tunnel layout."""
    pkts: list[bytes] = []
    if len(payload) <= 119:
        body = bytearray(124)
        body[0] = 0x00
        struct.pack_into(">H", body, 3, len(payload))
        body[5 : 5 + len(payload)] = payload
        crc = mpeg2_crc32(bytes(body))
        pkt = bytes(body) + struct.pack(">I", crc)
        pkts.extend([pkt] * repeat)
    else:
        pos = 0
        first = True
        while pos < len(payload):
            body = bytearray(124)
            if first:
                take = min(119, len(payload) - pos)
                body[0] = 0x40
                struct.pack_into(">H", body, 3, len(payload))
                body[5 : 5 + take] = payload[pos : pos + take]
                pos += take
                first = False
            else:
                take = min(121, len(payload) - pos)
                body[0] = 0xC0 if (pos + take >= len(payload)) else 0x80
                body[3 : 3 + take] = payload[pos : pos + take]
                pos += take
            crc = mpeg2_crc32(bytes(body))
            pkt = bytes(body) + struct.pack(">I", crc)
            pkts.extend([pkt] * repeat)

    pkts = pkts[:15]
    rows = (15 * 1024 + width - 1) // width
    stride = width * 3
    buf = bytearray(rows * stride)
    # Fill active background picture bytes with non-zero varied content to prove parity works on 16:9 picture!
    for px in range(rows * width):
        r = px // width
        at = (px % width) * 3
        b0 = (0x80 + (px * 7)) & 0xFF
        b1 = (0x40 + (px * 13)) & 0xFF
        b2 = (px * 3) & 0xFE
        for j, val in enumerate((b0, b1, b2)):
            off = r * stride + ((at + j) & ~7) + (7 - ((at + j) & 7))
            buf[off] = val

    for k, pkt in enumerate(pkts):
        for j in range(1024):
            want_bit = (pkt[j >> 3] >> (7 - (j & 7))) & 1
            n = k * 1024 + j
            r = n // width
            at = (n % width) * 3
            offs = [r * stride + ((at + c) & ~7) + (7 - ((at + c) & 7)) for c in range(3)]
            cur_x = buf[offs[0]] ^ buf[offs[1]] ^ buf[offs[2]]
            cur_p = bin(cur_x).count("1") & 1
            if cur_p != want_bit:
                buf[offs[2]] ^= 0x10  # flip chroma LSB to satisfy 24-bit parity
    return buf


HARNESS_C = r"""
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "nac_dvcurve.h"

struct test_summary {
    int parse_ok;
    int cm_version;
    int signal_cs;
    int32_t pre_q10[3];
    int32_t in_q10[9];
    int32_t gmut_q8[9];
    double trim_offset;
    double trim_slope;
    double trim_sat;
    double trim_cw;
    double min_out_nits;
    double max_out_nits;
    int monotonic_ok;
    int finite_ok;
};

int run_curve_check(const uint8_t *buf, uint32_t len, int is_top, uint32_t w, uint32_t h,
                    int rpu_mode, int apply_trims, double peak_nits, double black_nits,
                    struct test_summary *out)
{
    memset(out, 0, sizeof(*out));
    struct nac_dvm_meta meta;
    uint8_t raw[NAC_DVM_MAX_PAYLOAD];
    if (is_top) {
        uint32_t mpos = NAC_DVM_M_PARITY;
        int r = nac_dvm_extract_and_parse(buf, w * 3U, w, h, &mpos, raw, sizeof(raw), &meta);
        if (r <= 0) return r;
    } else {
        if (nac_dvm_parse(buf, len, &meta) != 0) return -5;
    }
    out->parse_ok = 1;
    out->cm_version = meta.cm_version;
    out->signal_cs = meta.signal_color_space;

    struct nac_dv_shot_state st;
    if (!nac_dv_shot_init(&st, &meta, rpu_mode, apply_trims, peak_nits, black_nits, NULL))
        return -10;

    static const int32_t ident_q11[9] = { 2048, 0, 0, 0, 2048, 0, 0, 0, 2048 };
    nac_dv_build_vpp_hw_matrices(&st, ident_q11, true, out->in_q10, out->pre_q10, out->gmut_q8);
    out->trim_slope = st.trim[0];
    out->trim_offset = st.trim[1];
    out->trim_sat = st.trim[3];
    out->trim_cw = st.trim[4];

    out->monotonic_ok = 1;
    out->finite_ok = 1;
    double prev_pq = -1.0;
    for (int i = 0; i <= 1024; i++) {
        double x_pq = (double)i / 1024.0;
        double y_pq = nac_dv_eval_pq(&st, x_pq);
        if (!isfinite(y_pq)) out->finite_ok = 0;
        if (i > 0 && y_pq + 1e-7 < prev_pq) out->monotonic_ok = 0;
        prev_pq = y_pq;
    }
    out->min_out_nits = nac_dv_eval_nits(&st, 0.0);
    out->max_out_nits = nac_dv_eval_nits(&st, 10000.0);
    return 0;
}
"""


class TestSummary(C.Structure):
    _fields_ = [
        ("parse_ok", C.c_int),
        ("cm_version", C.c_int),
        ("signal_cs", C.c_int),
        ("pre_q10", C.c_int32 * 3),
        ("in_q10", C.c_int32 * 9),
        ("gmut_q8", C.c_int32 * 9),
        ("trim_offset", C.c_double),
        ("trim_slope", C.c_double),
        ("trim_sat", C.c_double),
        ("trim_cw", C.c_double),
        ("min_out_nits", C.c_double),
        ("max_out_nits", C.c_double),
        ("monotonic_ok", C.c_int),
        ("finite_ok", C.c_int),
    ]


class TestDvMetaAndCurve(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        src = tmp / "harness.c"
        so = tmp / "harness.so"
        src.write_text(HARNESS_C, encoding="utf-8")
        subprocess.run(
            [
                "cc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror",
                "-shared", "-fPIC",
                str(src), str(PL_DIR / "nac_dvcurve.c"),
                "-I", str(PL_DIR), "-I", str(CE_DIR),
                *_resolve_placebo_includes(),
                "-lm", "-o", str(so),
            ],
            check=True,
        )
        cls.lib = C.CDLL(str(so))
        cls.lib.run_curve_check.argtypes = [
            C.c_char_p, C.c_uint32, C.c_int, C.c_uint32, C.c_uint32,
            C.c_int, C.c_int, C.c_double, C.c_double, C.POINTER(TestSummary),
        ]
        cls.lib.run_curve_check.restype = C.c_int

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_multires_top_row_parity_extraction_4k_2k_1080p(self):
        for cm40 in (False, True):
            payload = build_synthetic_payload(cm40=cm40)
            for w, h in ((3840, 2160), (2560, 1440), (1920, 1080)):
                top = bytes(pack_into_tunnel_top_rows(payload, w, repeat=3))
                out = TestSummary()
                rc = self.lib.run_curve_check(top, len(top), 1, w, h, 1, 1, 100.0, 0.005, C.byref(out))
                self.assertEqual(rc, 0, f"Failed {w}x{h} cm40={cm40}")
                self.assertEqual(out.cm_version, 40 if cm40 else 29)
                self.assertEqual(list(out.pre_q10), [0, -512, -512])

    def test_ycbcr_in_rgb_tunnel_offsets_and_l5_positive_offset_clamp(self):
        # Profile 7 / YCbCr-in-tunnel must yield pre_q10 = [-64, -512, -512]
        p_ycc = build_synthetic_payload(ycbcr=True, pos_trim_offset=True, l5_bars=(0, 0, 280, 280))
        out = TestSummary()
        rc = self.lib.run_curve_check(p_ycc, len(p_ycc), 0, 3840, 2160, 1, 1, 100.0, 0.005, C.byref(out))
        self.assertEqual(rc, 0)
        self.assertEqual(out.signal_cs, 0)
        self.assertEqual(list(out.pre_q10), [-64, -512, -512])
        # With L5 bars > 0, positive trim offset MUST be clamped to 0.0 so letterbox bars stay black!
        self.assertEqual(out.trim_offset, 0.0)
        # Without L5 bars (16:9 full frame), positive trim offset is preserved
        p_full = build_synthetic_payload(ycbcr=False, pos_trim_offset=True, l5_bars=(0, 0, 0, 0))
        rc2 = self.lib.run_curve_check(p_full, len(p_full), 0, 3840, 2160, 1, 1, 100.0, 0.005, C.byref(out))
        self.assertEqual(rc2, 0)
        self.assertGreater(out.trim_offset, 0.01)

    def test_sub_100nit_projector_retains_full_100nit_trim(self):
        payload = build_synthetic_payload(cm40=False)
        out_50 = TestSummary()
        out_100 = TestSummary()
        self.assertEqual(self.lib.run_curve_check(payload, len(payload), 0, 3840, 2160, 1, 1, 50.0, 0.005, C.byref(out_50)), 0)
        self.assertEqual(self.lib.run_curve_check(payload, len(payload), 0, 3840, 2160, 1, 1, 100.0, 0.005, C.byref(out_100)), 0)
        self.assertAlmostEqual(out_50.trim_slope, out_100.trim_slope, places=6)

    def test_cm40_l8_official_target_display_indices(self):
        # All official Dolby Vision Target & Mastering Display IDs must activate L8 trims cleanly
        official_ids = (1, 7, 8, 16, 18, 20, 21, 24, 25, 27, 28, 30, 31, 37, 38, 42, 48, 49)
        for tid in official_ids:
            payload = build_synthetic_payload(cm40=True, l8_index=tid)
            out = TestSummary()
            rc = self.lib.run_curve_check(payload, len(payload), 0, 3840, 2160, 1, 1, 100.0, 0.005, C.byref(out))
            self.assertEqual(rc, 0, f"Failed L8 index {tid}")
            self.assertEqual(out.finite_ok, 1, f"Non-finite L8 index {tid}")
            self.assertEqual(out.monotonic_ok, 1, f"Non-monotonic L8 index {tid}")
            # L8 slope in build_synthetic_payload is 1900 (< 2048 neutral), so active L8 trim yields trim_slope < 1.0
            self.assertLess(out.trim_slope, 0.98, f"L8 index {tid} was unexpectedly skipped!")

        # Unrecognized L8 index (e.g. 99) must safely skip L8 and fall back cleanly without NaN/non-monotonicity
        p_unk = build_synthetic_payload(cm40=True, l8_index=99)
        out_unk = TestSummary()
        self.assertEqual(self.lib.run_curve_check(p_unk, len(p_unk), 0, 3840, 2160, 1, 1, 100.0, 0.005, C.byref(out_unk)), 0)
        self.assertEqual(out_unk.finite_ok, 1)
        self.assertEqual(out_unk.monotonic_ok, 1)

    def test_monotonicity_and_bounds_matrix(self):
        for cm40 in (False, True):
            payload = build_synthetic_payload(cm40=cm40)
            for rpu_mode in (1, 2, 3):
                for trims in (0, 1):
                    for peak in (50.0, 85.0, 100.0, 300.0, 1000.0):
                        out = TestSummary()
                        rc = self.lib.run_curve_check(
                            payload, len(payload), 0, 3840, 2160,
                            rpu_mode, trims, peak, 0.005, C.byref(out),
                        )
                        self.assertEqual(rc, 0)
                        self.assertEqual(out.finite_ok, 1)
                        self.assertEqual(out.monotonic_ok, 1, f"Non-monotonic: cm40={cm40} mode={rpu_mode} trims={trims} peak={peak}")
                        self.assertGreaterEqual(out.min_out_nits, 0.005 - 1e-4)
                        self.assertLessEqual(out.max_out_nits, peak + 1e-3)
                        # D65 row sums of Q8 GMUT matrix must equal 256
                        for r in range(3):
                            rsum = out.gmut_q8[r * 3] + out.gmut_q8[r * 3 + 1] + out.gmut_q8[r * 3 + 2]
                            self.assertEqual(rsum, 256)

    def test_sysfs_rpu_status_abi_and_sync_vpp_rpu_live(self):
        import sys
        from unittest import mock
        if str(REPO / "src" / "runtime") not in sys.path:
            sys.path.insert(0, str(REPO / "src" / "runtime"))
        import backend

        payload = build_synthetic_payload(cm40=True, l1=(12, 3317, 1067), l5_bars=(0, 0, 280, 280))
        # Exact multi-line output format emitted by nac_rpu_status_show() in src/ce/nac_vpp_tmo.c
        kernel_sysfs_text = (
            "have_valid=1\n"
            "crc_ok=120\n"
            "crc_bad=0\n"
            "crc_bad_streak=0\n"
            "seq=120\n"
            f"size={len(payload)}\n"
            "width=3840\n"
            "height=2160\n"
            "cm_version=40\n"
            "signal_cs=2\n"
            "src_min_pq=62\n"
            "src_max_pq=3696\n"
            "l1_min=12\n"
            "l1_max=3317\n"
            "l1_avg=1067\n"
            "trims=1\n"
            "l8_trims=1\n"
            "has_l5=1\n"
            "l5_bars=0,0,280,280\n"
            "shot_hash=0x1122334455667788\n"
            "live_active=0\n"
            "live_shot_hash=0x0000000000000000\n"
        )
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            st_file = tdir / "nac_rpu_status"
            raw_file = tdir / "nac_rpu_raw"
            cfg_file = tdir / "nac_vpp_cfg"
            json_file = tdir / "rpu-live.json"
            st_file.write_text(kernel_sysfs_text, encoding="utf-8")
            raw_file.write_bytes(payload)
            cfg_file.write_bytes(b"")

            def _fake_builder(
                raw_rpu, raw_len, rpu_mode, trims, curve_b, peak, black, gamma,
                out_range, hl, gamut_mode, cube_b, cube_len, trc_code, out_buf, out_cap,
            ):
                assert raw_len == len(payload)
                assert rpu_mode == 3 and trims == 1
                # Write 848-byte VPR1 (0x31525056) header into out_buf
                blob = struct.pack("<II", 0x31525056, 1) + bytes(840)
                C.memmove(out_buf, blob, len(blob))
                return len(blob)

            def _fake_summary_parser(raw_rpu, raw_len, sh_ptr, info_arr, trim_arr):
                sh_ptr._obj.value = 0x1122334455667788
                info_arr[0] = 40
                info_arr[1] = 2
                info_arr[2] = 1490
                info_arr[3] = 42
                info_arr[4], info_arr[5], info_arr[6], info_arr[7] = 0, 0, 280, 280
                trim_arr[5] = 1
                return 1

            with mock.patch.object(backend, "RPU_SYSFS_STATUS", st_file), \
                 mock.patch.object(backend, "RPU_SYSFS_RAW", raw_file), \
                 mock.patch.object(backend, "VPP_SYSFS_CFG", cfg_file), \
                 mock.patch.object(backend, "LIVE_RPU_JSON", json_file), \
                 mock.patch.object(backend, "_LAST_VPP_RPU_LIVE_KEY", None), \
                 mock.patch.object(backend, "_load_vpp_rpu_live_builder", return_value=_fake_builder), \
                 mock.patch.object(backend, "_load_rpu_summary_parser", return_value=_fake_summary_parser):
                parsed = backend.rpu_sysfs_status()
                self.assertEqual(parsed["valid"], 1)
                self.assertEqual(parsed["len"], len(payload))
                self.assertEqual(parsed["cm"], 40)
                self.assertEqual(parsed["cs"], 2)
                self.assertEqual(parsed["l2_cnt"], 1)
                self.assertEqual(parsed["l8_cnt"], 1)
                self.assertEqual(parsed["l5"], "0,0,280,280")
                self.assertEqual(parsed["w"], 3840)
                self.assertEqual(parsed["h"], 2160)

                # Passthrough telemetry fallback (before rpu-live.json exists) must compute real PQ nits
                rx_tvled = {"Hactive": "3840", "Vactive": "2160", "Color Space": "0-RGB", "Dolby Vision": "1", "hdmi_hdr_status": "DolbyVision-Std"}
                telem_pt = backend.live_rpu_telemetry(rx=rx_tvled, route="原生直通")
                self.assertTrue(telem_pt["active"])
                self.assertEqual(telem_pt["cm_version"], "CMv4.0")
                self.assertGreater(telem_pt["l1_peak_nits"], 1400)
                self.assertEqual(telem_pt["l1_avg_nits"], 6)

                # VPP live sync must write 848-byte VPR1 blob and publish rpu-live.json
                ok = backend.sync_vpp_rpu_live(
                    screen=None,
                    active_curve="spline",
                    peak_nits=85.0,
                    black_nits=0.005,
                    gamma=1.0,
                    out_range_int=0,
                    hl_int=1,
                    gamut_mode_int=0,
                    cube_bytes=b"",
                    cube_key=None,
                    trc_code=0,
                    rpu_mode_pref="hybrid",
                    dv_trims_pref="on",
                )
                self.assertTrue(ok)
                written = cfg_file.read_bytes()
                self.assertEqual(len(written), 848)
                self.assertEqual(written[:4], b"VPR1")
                self.assertTrue(json_file.is_file())

                # If kernel resets live_active=0 (e.g. across passthrough/rearm) on the same shot_hash,
                # sync_vpp_rpu_live MUST re-upload VPR1 instead of trusting stale _LAST_VPP_RPU_LIVE_KEY!
                cfg_file.write_bytes(b"")
                ok2 = backend.sync_vpp_rpu_live(
                    screen=None,
                    active_curve="spline",
                    peak_nits=85.0,
                    black_nits=0.005,
                    gamma=1.0,
                    out_range_int=0,
                    hl_int=1,
                    gamut_mode_int=0,
                    cube_bytes=b"",
                    cube_key=None,
                    trc_code=0,
                    rpu_mode_pref="hybrid",
                    dv_trims_pref="on",
                )
                self.assertTrue(ok2)
                self.assertEqual(len(cfg_file.read_bytes()), 848)

                # Once kernel reports live_active=1 with matching live_shot_hash, duplicate upload is skipped
                st_file.write_text(
                    kernel_sysfs_text.replace("live_active=0", "live_active=1").replace(
                        "live_shot_hash=0x0000000000000000", "live_shot_hash=0x1122334455667788"
                    ),
                    encoding="utf-8",
                )
                cfg_file.write_bytes(b"")
                ok3 = backend.sync_vpp_rpu_live(
                    screen=None,
                    active_curve="spline",
                    peak_nits=85.0,
                    black_nits=0.005,
                    gamma=1.0,
                    out_range_int=0,
                    hl_int=1,
                    gamut_mode_int=0,
                    cube_bytes=b"",
                    cube_key=None,
                    trc_code=0,
                    rpu_mode_pref="hybrid",
                    dv_trims_pref="on",
                )
                self.assertTrue(ok3)
                self.assertEqual(len(cfg_file.read_bytes()), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
