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
        # Execute the exact production gear policy & hysteresis state machine extracted from foreground-reader.py
        reader_text = (HERE / "foreground-reader.py").read_text()
        start = reader_text.index("        self.tetra_uniforms=[]")
        end = reader_text.index("        def compile_pass(", start)
        block = "\n".join(line[8:] for line in reader_text[start:end].splitlines())

        def make_harness(frame_w: int, rate100: int, pref: str = "auto", *, volume_rgba32f: bool = False, tvled_rpu_session: bool = False):
            calls = []
            obj = types.SimpleNamespace(
                table_rebuilt=False,
                volume_rgba32f=volume_rgba32f,
                tvled_rpu_session=tvled_rpu_session,
                restore=lambda: None,
                program=lambda _p: None,
            )

            def fake_fun(_lib, name, _ret, _args):
                if name == "glUniform1i":
                    return lambda _loc, val: calls.append(val)
                if name == "glUniform4i":
                    return lambda _loc, *_vals: None
                raise AssertionError(name)

            ns = {
                "self": obj,
                "os": types.SimpleNamespace(environ={"NAC_FRAME_RATE100": str(rate100), "NAC_GPU_TETRA": pref}),
                "FRAME_W": frame_w,
                "H": 2160,
                "fun": fake_fun,
                "lib": None,
                "i": int,
            }
            exec(block, ns)
            obj.tetra_uniforms.append((101, 7))
            return obj, calls

        # 1. Static resolution / refresh gear selection (including 97^3 RGBA32F lock & TV-Led 30p 81^3 Tetra)
        m97, _ = make_harness(3840, 2400, "auto", volume_rgba32f=True, tvled_rpu_session=True)
        self.assertEqual((m97.base_use_tetra, m97.tetra_auto), (1, False))
        m97.set_tetra_gear(0)
        self.assertEqual(m97.active_use_tetra, 1)
        mtv30, _ = make_harness(3840, 3000, "auto", volume_rgba32f=False, tvled_rpu_session=True)
        self.assertEqual(mtv30.base_use_tetra, 1)
        for w, r, pref, expected in (
            (1920, 3000, "auto", 1),
            (2560, 3000, "auto", 1),
            (3840, 2398, "auto", 1),
            (3840, 2400, "auto", 1),
            (3840, 2500, "auto", 1),
            (3840, 2997, "auto", 0),
            (3840, 3000, "auto", 0),
            (3840, 3000, "on", 1),
            (3840, 2400, "0", 0),
        ):
            m, _ = make_harness(w, r, pref)
            self.assertEqual(m.base_use_tetra, expected, (w, r, pref))

        # 2. Live 4K24 runtime state machine (period = 41.667ms, budget = 40.167ms, recover = 30.467ms)
        m, calls = make_harness(3840, 2400, "auto")
        self.assertAlmostEqual(m.tetra_budget_ms, (100000.0 / 2400) - 1.5, places=4)
        self.assertAlmostEqual(m.tetra_recover_ms, m.tetra_budget_ms - 9.7, places=4)

        def render_step(gpu_ms: float, *, panel_open: bool = False, rebuilt: bool = False):
            want = 0 if (panel_open or m.tetra_budget_backoff) else m.base_use_tetra
            m.set_tetra_gear(want)
            m.table_rebuilt = rebuilt
            m.note_frame_gpu_ms(gpu_ms, panel_open=panel_open)

        # Steady 37.9ms 4K24 -> stays gear 1, 0 uniform updates
        for _ in range(8):
            render_step(37.9, panel_open=False, rebuilt=False)
        self.assertEqual((m.active_use_tetra, calls, m.tetra_budget_backoff), (1, [], False))

        # 24 consecutive fade-in / dynamic peak frames with 81^3 LUT rebuild (37.9 + 4.9 = 42.8ms raw, 37.8ms steady)
        # MUST NOT falsely trip backoff!
        for _ in range(24):
            render_step(42.8, panel_open=False, rebuilt=True)
        self.assertEqual((m.active_use_tetra, m.tetra_budget_backoff, m.tetra_slow_streak), (1, False, 0))

        # Open 4K OSD (44ms while uploading OSD) -> drops temporarily to 0, does NOT latch backoff
        for _ in range(8):
            render_step(44.0, panel_open=True, rebuilt=False)
        self.assertEqual((m.active_use_tetra, m.tetra_budget_backoff), (0, False))

        # Close OSD -> immediately restores gear 1 on the very next frame!
        render_step(34.6, panel_open=False, rebuilt=False)
        self.assertEqual((m.active_use_tetra, m.tetra_budget_backoff), (1, False))

        # Five transient 41.0ms steady spikes reset by a 36ms frame -> does NOT latch backoff (threshold is 6)
        for _ in range(5):
            render_step(41.0, panel_open=False, rebuilt=False)
        render_step(36.0, panel_open=False, rebuilt=False)
        self.assertEqual((m.active_use_tetra, m.tetra_budget_backoff, m.tetra_slow_streak), (1, False, 0))

        # Heavy 16:9 IMAX film grain (44.88ms steady / 48.66ms during dynamic pan rebuild) -> latches backoff in 6 frames
        for k in range(6):
            render_step(48.66 if k % 2 else 44.88, panel_open=False, rebuilt=bool(k % 2))
        self.assertEqual((m.active_use_tetra, m.tetra_budget_backoff), (0, True))

        # Anti-oscillation dead-band: while heavy grain persists in GL_LINEAR (35.82ms or 32.06ms > 30.47ms),
        # even across 100 frames it MUST stay locked at gear 0 without oscillating!
        for _ in range(100):
            render_step(32.06, panel_open=False, rebuilt=False)
        self.assertEqual((m.active_use_tetra, m.tetra_budget_backoff, m.tetra_fast_streak), (0, True, 0))

        # Opening OSD during backoff must NOT advance recovery streak even if a frame is 28ms
        for _ in range(20):
            render_step(28.0, panel_open=True, rebuilt=False)
        self.assertEqual((m.tetra_budget_backoff, m.tetra_fast_streak), (True, 0))

        # Scene returns to normal movie shot (GL_LINEAR 28.5ms steady, or 33.4ms with LUT rebuild -> 28.4ms steady):
        # after 47 frames still backed off; on frame 48 (~2.0s) automatically upgrades back to TETRA_FP32 (gear 1)!
        for k in range(47):
            render_step(33.4 if k % 4 == 0 else 28.5, panel_open=False, rebuilt=(k % 4 == 0))
        self.assertEqual((m.active_use_tetra, m.tetra_budget_backoff, m.tetra_fast_streak), (0, True, 47))
        render_step(28.5, panel_open=False, rebuilt=False)
        self.assertEqual((m.active_use_tetra, m.tetra_budget_backoff, m.tetra_fast_streak), (1, False, 0))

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
        self.assertIn("if (codes.y!=codes.w || codes.xz!=nextCodes.xz || (u_tvledMode!=0 && (left.x+1==u_l5Rect.x || left.x+1==u_l5Rect.z)))", carrier_glsl)

        present_text = (PLAYER / "nac-ll422-present.py").read_text()
        self.assertIn('os.environ["NAC_FRAME_RATE100"]=rate_s', present_text)
        self.assertIn('panel_open=(update_panel is not None) and not getattr(m,"panel_skipped",False)', present_text)
        self.assertIn('bench["PAIR_READ_COSITED"] if cosited_12 else bench["PAIR_READ"]', present_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
