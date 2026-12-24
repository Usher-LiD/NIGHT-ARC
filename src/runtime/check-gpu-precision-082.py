#!/usr/bin/env python3
"""Offline unit & structural verification suite for NIGHT ARC Candidate-08.2:
GPU 81^3 Precision Upgrade (1024-pt 1D LUT, RGBA32F input knots, dual-gear FP32
tetrahedral interpolation with OSD/budget guards, and 10/12-bit cosited 4:2:2 chroma).
"""
import hashlib
import math
import os
from pathlib import Path
import random
import runpy
import struct
import sys
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
PLAYER = HERE / "player"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(PLAYER) not in sys.path:
    sys.path.insert(0, str(PLAYER))

import nac_ll422_carrier as carrier


def fp16(x: float) -> float:
    return struct.unpack("<e", struct.pack("<e", max(-65504.0, min(65504.0, x))))[0]


def fp32(x: float) -> float:
    return struct.unpack("<f", struct.pack("<f", x))[0]


def glsl_tetra_weights_and_steps(fx: float, fy: float, fz: float):
    """Exact Python twin of ATLAS_SHADER sampleVolume() 6-subtetrahedra branch."""
    if fx >= fy:
        if fy >= fz:
            s1, s2, f1, f2, f3 = (1, 0, 0), (1, 1, 0), fx, fy, fz
        elif fx >= fz:
            s1, s2, f1, f2, f3 = (1, 0, 0), (1, 0, 1), fx, fz, fy
        else:
            s1, s2, f1, f2, f3 = (0, 0, 1), (1, 0, 1), fz, fx, fy
    else:
        if fx >= fz:
            s1, s2, f1, f2, f3 = (0, 1, 0), (1, 1, 0), fy, fx, fz
        elif fy >= fz:
            s1, s2, f1, f2, f3 = (0, 1, 0), (0, 1, 1), fy, fz, fx
        else:
            s1, s2, f1, f2, f3 = (0, 0, 1), (0, 1, 1), fz, fy, fx
    w0 = 1.0 - f1
    w1 = f1 - f2
    w2 = f2 - f3
    w3 = f3
    return (w0, w1, w2, w3), ((0, 0, 0), s1, s2, (1, 1, 1)), (f1, f2, f3)


class Candidate082PrecisionTests(unittest.TestCase):
    def test_01_tetrahedral_identities_continuity_and_gray_isolation(self):
        rng = random.Random(20261224)
        # 1. Convexity & exact linear reproduction f = w0*0 + w1*s1 + w2*s2 + w3*(1,1,1)
        for _ in range(2000):
            fx, fy, fz = rng.random(), rng.random(), rng.random()
            weights, verts, _ = glsl_tetra_weights_and_steps(fx, fy, fz)
            for w in weights:
                self.assertGreaterEqual(w, -1e-12)
                self.assertLessEqual(w, 1.0 + 1e-12)
            self.assertAlmostEqual(sum(weights), 1.0, places=12)
            rec = [sum(w * v[axis] for w, v in zip(weights, verts)) for axis in range(3)]
            self.assertAlmostEqual(rec[0], fx, places=12)
            self.assertAlmostEqual(rec[1], fy, places=12)
            self.assertAlmostEqual(rec[2], fz, places=12)

        # 2. Neutral gray isolation: when fx == fy == fz == t, off-diagonal weights w1 == w2 == 0
        for k in range(257):
            t = k / 256.0
            weights, _, (f1, f2, f3) = glsl_tetra_weights_and_steps(t, t, t)
            self.assertEqual((f1, f2, f3), (t, t, t))
            self.assertAlmostEqual(weights[1], 0.0, places=15)
            self.assertAlmostEqual(weights[2], 0.0, places=15)
            # Perturbing off-axis vertices arbitrarily must produce 0.0 error on neutral gray
            c0, c1, c2, c3 = 0.25, 999.0, -777.0, 0.75
            val = c0 + (c1 - c0) * f1 + (c2 - c1) * f2 + (c3 - c2) * f3
            self.assertAlmostEqual(val, 0.25 + 0.50 * t, places=12)

        # 3. C0 continuity across all 3 internal diagonal planes (fx==fy, fy==fz, fx==fz)
        cube_vals = {(dx, dy, dz): rng.uniform(0.0, 1.0) for dx in (0, 1) for dy in (0, 1) for dz in (0, 1)}

        def eval_cell(fx, fy, fz):
            _, verts, (f1, f2, f3) = glsl_tetra_weights_and_steps(fx, fy, fz)
            c0, c1, c2, c3 = (cube_vals[v] for v in verts)
            return c0 + (c1 - c0) * f1 + (c2 - c1) * f2 + (c3 - c2) * f3

        eps = 1e-9
        for _ in range(300):
            a, b = rng.uniform(0.05, 0.95), rng.uniform(0.05, 0.95)
            self.assertAlmostEqual(eval_cell(a + eps, a - eps, b), eval_cell(a - eps, a + eps, b), places=7)
            self.assertAlmostEqual(eval_cell(b, a + eps, a - eps), eval_cell(b, a - eps, a + eps), places=7)
            self.assertAlmostEqual(eval_cell(a + eps, b, a - eps), eval_cell(a - eps, b, a + eps), places=7)

    def test_02_fp16_nodes_fp32_tetra_recovers_full_12bit_bright_ramp(self):
        # Smooth monotonic curve mapping PQ [0.5, 1.0] -> output [0.50, 1.00] (~2048 12-bit steps)
        N = 81
        nodes_fp16 = [fp16((i / (N - 1)) ** 0.85) for i in range(N)]

        distinct_fp16_filtered = set()
        distinct_fp32_tetra = set()
        ideal_codes = set()
        for k in range(8192):
            t = 0.5 + 0.5 * (k / 8191.0)
            ideal_codes.add(round((t ** 0.85) * 4095.0))
            p = t * (N - 1)
            base = min(int(math.floor(p)), N - 2)
            f = fp32(p - base)
            c0 = fp32(nodes_fp16[base])
            c3 = fp32(nodes_fp16[base + 1])
            # Mali-G52 RGBA16F GL_LINEAR rounds filtered output to FP16
            v_lin16 = fp16(c0 + (c3 - c0) * f)
            # Shader highp FP32 tetrahedral keeps full FP32 intermediate before 12-bit output
            v_tet32 = fp32(c0 + fp32(c3 - c0) * f)
            distinct_fp16_filtered.add(round(v_lin16 * 4095.0))
            distinct_fp32_tetra.add(round(v_tet32 * 4095.0))

        # Hardware FP16-rounded GL_LINEAR loses ~half the codes; FP32 tetrahedral has 0 gaps across [min..max]
        self.assertLess(len(distinct_fp16_filtered), len(ideal_codes) * 0.60)
        span_tetra = max(distinct_fp32_tetra) - min(distinct_fp32_tetra) + 1
        self.assertEqual(len(distinct_fp32_tetra), span_tetra)
        self.assertLessEqual(abs(len(distinct_fp32_tetra) - len(ideal_codes)), 1)

    def test_03_dual_gear_policy_osd_guard_and_budget_backoff(self):
        # Verify exact gear policy logic & hysteresis backoff contract
        def eval_base_gear(w: int, rate100: int, pref: str = "auto") -> int:
            p = pref.strip().lower()
            if p in ("1", "true", "on"):
                return 1
            if p in ("0", "false", "off"):
                return 0
            return 1 if (w < 3840 or rate100 <= 2550) else 0

        self.assertEqual(eval_base_gear(1920, 3000), 1)
        self.assertEqual(eval_base_gear(2560, 3000), 1)
        self.assertEqual(eval_base_gear(3840, 2398), 1)
        self.assertEqual(eval_base_gear(3840, 2400), 1)
        self.assertEqual(eval_base_gear(3840, 2500), 1)
        self.assertEqual(eval_base_gear(3840, 2997), 0)
        self.assertEqual(eval_base_gear(3840, 3000), 0)
        self.assertEqual(eval_base_gear(3840, 3000, "on"), 1)
        self.assertEqual(eval_base_gear(3840, 2400, "0"), 0)

        # Simulate runtime gear state machine (OSD toggle + 4-frame >(period-2.5ms) budget backoff)
        budget_24p = (100000.0 / 2400) - 2.5  # 39.167 ms
        state = {"active": 1, "base": 1, "streak": 0, "backoff": False, "calls": []}

        def set_gear(flag):
            g = 1 if flag else 0
            if g != state["active"]:
                state["active"] = g
                state["calls"].append(g)

        def step_frame(gpu_ms: float, panel_open: bool):
            want = 0 if (panel_open or state["backoff"]) else state["base"]
            set_gear(want)
            if not panel_open and not state["backoff"]:
                if gpu_ms > budget_24p:
                    state["streak"] += 1
                    if state["streak"] >= 4:
                        state["backoff"] = True
                        set_gear(0)
                else:
                    state["streak"] = 0

        # Steady 35ms 4K24 -> well below 39.17ms budget, stays gear 1, 0 uniform updates
        for _ in range(6):
            step_frame(35.0, panel_open=False)
        self.assertEqual((state["active"], state["calls"], state["backoff"]), (1, [], False))

        # Open 4K OSD (even if frame is 40ms while uploading OSD) -> drops to 0, does NOT latch backoff
        for _ in range(5):
            step_frame(40.2, panel_open=True)
        self.assertEqual((state["active"], state["backoff"]), (0, False))

        # Close OSD -> immediately restores gear 1!
        step_frame(26.5, panel_open=False)
        self.assertEqual((state["active"], state["backoff"]), (1, False))

        # Three transient 39.5ms spikes reset by a 26ms frame -> does NOT latch backoff
        for _ in range(3):
            step_frame(39.5, panel_open=False)
        step_frame(26.0, panel_open=False)
        self.assertEqual((state["active"], state["backoff"], state["streak"]), (1, False, 0))

        # Four consecutive >39.17ms non-OSD frames -> latches backoff=True and stays at gear 0 without oscillation
        for _ in range(4):
            step_frame(39.6, panel_open=False)
        self.assertEqual((state["active"], state["backoff"]), (0, True))
        step_frame(22.0, panel_open=False)
        self.assertEqual((state["active"], state["backoff"]), (0, True))

    def test_04_source_structure_cosited_chroma_and_reader_hashes(self):
        mapper_c = (REPO / "src/gpu/placebo/mapper.c").read_text()
        self.assertIn("m->color_map.lut_size = 1024;", mapper_c)
        # Ensure dynamic lutMaxPq was NOT introduced (protects saturated highlights from Y-peak clamping)
        reader_path = HERE / "foreground-reader.py"
        reader_bytes = reader_path.read_bytes()
        self.assertNotIn(b"\r", reader_bytes)
        reader_text = reader_bytes.decode()
        self.assertNotIn("lutMaxPq", reader_text)
        self.assertNotIn("invLutMax", reader_text)

        # Verify RGBA32F input nodes, sampleVolume(), dynamic maxPair in unpack, and cosited reader
        self.assertIn("float_nodes=self.live_volume or os.environ.get('NIGHT_ARC_FLOAT_NODES')=='1'", reader_text)
        self.assertIn("vec3 sampleVolume(vec3 p)", reader_text)
        self.assertIn("int maxPair=max(0,(textureSize(carrier,0).x*4)/5-1);", reader_text)
        self.assertIn("vec2 midChroma=vec2(c0.yw+c1.yw)*(0.5/1023.);", reader_text)

        # Verify maxPair formula for both 20x8 prime_unpack texture and 1080p/2K/4K carrier textures
        self.assertEqual(max(0, (20 * 4) // 5 - 1), 15)
        self.assertEqual(max(0, (1200 * 4) // 5 - 1), 959)
        self.assertEqual(max(0, (1600 * 4) // 5 - 1), 1279)
        self.assertEqual(max(0, (2400 * 4) // 5 - 1), 1919)

        # Verify PAIR_READ_COSITED, READER_HASHES, nac_ll422_carrier neighbor-chroma guard, and nac-ll422-present wiring
        with patch.dict(sys.modules, {"numpy": types.ModuleType("numpy")}):
            bench = runpy.run_path(str(PLAYER / "bench-ll422-chain.py"))
        sha = hashlib.sha256(reader_bytes).hexdigest()
        self.assertIn(sha, bench["READER_HASHES"])
        self.assertIn("PAIR_READ_COSITED", bench)
        self.assertIn("(e0.yz+e1.yz)*0.5", bench["PAIR_READ_COSITED"])

        atlas_stub = "out vec4 result;\nvoid main(){\nivec2 xy=ivec2(gl_FragCoord.xy);\n}"
        carrier_glsl = carrier.carrier_shader(atlas_stub, paired=True, panel=False, reuse_equal=True, primaries="bt2020")
        self.assertIn("if (codes.y!=codes.w || codes.xz!=nextCodes.xz)", carrier_glsl)

        present_text = (PLAYER / "nac-ll422-present.py").read_text()
        self.assertIn('os.environ["NAC_FRAME_RATE100"]=rate_s', present_text)
        self.assertIn('panel_open=(update_panel is not None) and not getattr(m,"panel_skipped",False)', present_text)
        self.assertIn('bench["PAIR_READ_COSITED"] if cosited_12 else bench["PAIR_READ"]', present_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
