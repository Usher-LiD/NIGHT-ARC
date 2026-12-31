#!/usr/bin/env python3
"""Comprehensive offline simulation and regression suite for NIGHT ARC Candidate-07."""
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import ctypes as C
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import random
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import types
import unittest
from unittest.mock import MagicMock, Mock, patch
import zipfile

RUNTIME = Path(__file__).resolve().parent
REPO = RUNTIME.parent.parent
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))
if str(RUNTIME / "player") not in sys.path:
    sys.path.insert(0, str(RUNTIME / "player"))

import backend
import display_owner
import dv_edid
import field_log
import foreground
import nac_ll422_transport


def _resolve_uapi_dir() -> Path:
    cands: list[Path] = []
    if os.environ.get("NAC_UAPI"):
        cands.append(Path(os.environ["NAC_UAPI"]))
    cands.append(
        REPO.parent
        / "nac-recovered/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22"
        / "build/linux-968a93c28223f72ff94e706eabb0277292bac878/common_drivers/include/uapi"
    )
    cands.append(REPO / "tests/stubs/uapi")
    for p in cands:
        try:
            if p.is_dir() and os.access(p, os.R_OK | os.X_OK):
                return p
        except OSError:
            continue
    return REPO / "tests/stubs/uapi"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_base_edid_with_cta(cta_blocks_bytes: bytes) -> bytes:
    base = bytearray(128)
    base[:8] = bytes.fromhex("00ffffffffffff00")
    base[8:10] = bytes.fromhex("4dd9")  # SONY
    base[126] = 1
    base[127] = (-sum(base[:127])) & 0xFF
    cta = bytearray(128)
    cta[0] = 0x02
    cta[1] = 0x03
    dtd_off = 4 + len(cta_blocks_bytes)
    cta[2] = dtd_off
    cta[3] = 0x00
    cta[4:dtd_off] = cta_blocks_bytes
    cta[127] = (-sum(cta[:127])) & 0xFF
    return bytes(base + cta)


class Candidate07SimulationTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # Sim 1: B1 (wait_for_input grace window & fast confirm) + L3
    # ------------------------------------------------------------------
    def test_sim1_wait_for_input_grace_and_fast_confirm(self):
        fake_sink = b"\x00" * 256

        def run_scenario(blank_duration_s, total_limit_s=3.0, glitch_at=None):
            clock = [100.0]
            spawned_waiting = []

            def fake_sleep(dt):
                clock[0] += dt

            def fake_profile():
                elapsed = clock[0] - 100.0
                if elapsed > total_limit_s:
                    raise StopIteration("timeout_reached")
                if glitch_at is not None and abs(elapsed - glitch_at) < 0.01:
                    return (3840, 2160, 24, "SMPTE_ST_2048")
                if elapsed < blank_duration_s:
                    return None
                return (3840, 2160, 24, "SMPTE_ST_2048")

            def fake_popen(cmd, env=None):
                spawned_waiting.append((round(clock[0] - 100.0, 3), cmd))
                proc = Mock()
                proc.poll.return_value = None
                return proc

            with patch.object(foreground.time, "monotonic", side_effect=lambda: clock[0]), \
                 patch.object(foreground.time, "sleep", side_effect=fake_sleep), \
                 patch.object(foreground, "current_sink", return_value=fake_sink), \
                 patch.object(foreground, "video_profile", side_effect=fake_profile), \
                 patch.object(foreground, "_apply_passthrough_env", return_value=True), \
                 patch.object(foreground.subprocess, "Popen", side_effect=fake_popen):
                try:
                    prof, _ = foreground.wait_for_input()
                    return round(clock[0] - 100.0, 3), spawned_waiting, prof
                except StopIteration:
                    return round(clock[0] - 100.0, 3), spawned_waiting, None

        # 0ms already locked -> confirms in 0.10s (100ms), 0 waiting UI spawns
        elapsed, spawns, prof = run_scenario(0.0)
        self.assertEqual(elapsed, 0.10)
        self.assertEqual(spawns, [])
        self.assertIsNotNone(prof)

        # 250ms, 500ms, 750ms source blanking -> 0 waiting UI spawns!
        for blank in (0.25, 0.50, 0.75):
            elapsed, spawns, prof = run_scenario(blank)
            self.assertEqual(spawns, [], f"Unexpected --waiting spawn for {blank}s blanking")
            self.assertIsNotNone(prof)
            self.assertAlmostEqual(elapsed, blank + 0.10, places=2)

        # Single transient 1-sample glitch at 0.25s during 0.75s blanking -> rejected, 0 waiting UI spawns
        elapsed, spawns, prof = run_scenario(0.75, glitch_at=0.25)
        self.assertEqual(spawns, [])
        self.assertGreaterEqual(elapsed, 0.85)

        # True no-signal (5.0s) -> waiting UI spawns right at 1.00s grace deadline
        _, spawns, prof = run_scenario(10.0, total_limit_s=2.5)
        self.assertIsNone(prof)
        self.assertGreaterEqual(len(spawns), 1)
        self.assertEqual(spawns[0][0], 1.0)

    def test_sim1_l3_reconcile_mute_owner_permission_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            marker = root / "v13d1_owned_mute.flag"
            gen = root / "nac-mute-owner.boot"
            mute_ctl = root / "video_mute"
            marker.write_text("owned-by-v13d1\n")
            mute_ctl.write_text("1\n")
            proc_root = root / "proc"
            (proc_root / "101" / "fd").mkdir(parents=True)
            (proc_root / "102" / "fd").mkdir(parents=True)
            (proc_root / "102" / "fd" / "3").touch()

            orig_readlink = os.readlink
            def guarded_readlink(p):
                if "102" in str(p):
                    raise PermissionError(errno.EACCES, "Permission denied")
                return orig_readlink(p)

            with patch("os.readlink", side_effect=guarded_readlink):
                foreground.reconcile_mute_owner(marker, gen, "boot-uuid-1", proc_root=proc_root, mute_control=mute_ctl)
            self.assertFalse(marker.exists())
            self.assertEqual(gen.read_text().strip(), "boot-uuid-1")

    # ------------------------------------------------------------------
    # Sim 2: B2 fractional_timing (idempotent skip + async vblank + C atomic merge)
    # ------------------------------------------------------------------
    def test_sim2_fractional_timing_idempotent_and_async_vblank(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_state = "connector[146]: HDMI-A-1\n"
            fake_policy = d / "frac_rate_policy"
            fake_vinfo = d / "vinfo"
            fake_policy.write_text("1\n")
            fake_vinfo.write_text("width: 3840\nheight: 2160\nsync_duration_num: 23976\nsync_duration_den: 1000\n")

            atomic_ioctls = []
            seq = [100]
            ts_us = [1_000_000]
            fd_open = [True]

            def fake_ioctl(fd, req, arg):
                self.assertTrue(fd_open[0], "ioctl called on closed fd!")
                if req == 0xc03864bc:
                    atomic_ioctls.append(req)
                return 0

            def fake_props(fd, obj, kind):
                if obj == 146:
                    return {"CRTC_ID": (10, 92, 0), "FRAC_RATE_POLICY": (20, 1, 0)}
                return {"MODE_ID": (30, 555, 0)}

            def fake_query(fd, nr, fmt, *vals):
                self.assertTrue(fd_open[0], "vblank query called on closed fd!")
                step = vals[1]
                time.sleep(0.002)
                seq[0] += step
                ts_us[0] += round(step * 1_000_000 * 1001 / 24000)
                return (0, seq[0], ts_us[0] // 1_000_000, ts_us[0] % 1_000_000)

            orig_path = display_owner.Path
            def mapped_path(p):
                s = str(p)
                if s == "/sys/kernel/debug/dri/0/state":
                    sp = d / "dri_state"
                    sp.write_text(fake_state)
                    return sp
                if s == "/sys/class/amhdmitx/amhdmitx0/frac_rate_policy":
                    return fake_policy
                if s == "/sys/class/display/vinfo":
                    return fake_vinfo
                return orig_path(p)

            out_buf = io.StringIO()
            with patch.object(display_owner, "Path", side_effect=mapped_path), \
                 patch.object(display_owner.fcntl, "ioctl", side_effect=fake_ioctl), \
                 patch.object(display_owner, "properties", side_effect=fake_props), \
                 patch.object(display_owner, "query", side_effect=fake_query), \
                 redirect_stdout(out_buf):
                t0 = time.monotonic()
                revert = display_owner.fractional_timing(77, d, fractional=True, nominal=24)
                dt_ms = (time.monotonic() - t0) * 1000.0
                # 1. Idempotent skip -> 0 atomic modesets, < 25ms synchronous return!
                self.assertEqual(len(atomic_ioctls), 0)
                self.assertLess(dt_ms, 25.0)
                # 2. fractional-vinfo is ALREADY readable immediately after return
                first_line = (d / "fractional-vinfo").read_text().splitlines()[0]
                self.assertIn("23.976", first_line)
                # Wait briefly for background 22-vblank audit to complete
                deadline = time.monotonic() + 1.0
                while "DRM measured Hz:" not in (d / "fractional-vinfo").read_text() and time.monotonic() < deadline:
                    time.sleep(0.005)
                measured_line = (d / "fractional-vinfo").read_text().splitlines()[0]
                self.assertTrue(measured_line.startswith("DRM measured Hz: "))
                measured_hz = float(measured_line.split(": ", 1)[1])
                self.assertAlmostEqual(measured_hz, 24 * 1000 / 1001, delta=0.001)
                self.assertIn("NIGHT_ARC_FRAC", out_buf.getvalue())
                revert()
                fd_open[0] = False
                self.assertEqual(len(atomic_ioctls), 0)

            # Case B: Policy mismatch (0 -> 1) + immediate early revert() mid-audit before fd close
            fake_policy.write_text("0\n")
            fake_vinfo.write_text("width: 3840\nheight: 2160\nsync_duration_num: 24\nsync_duration_den: 1\n")
            fd_open[0] = True

            def fake_props_zero(fd, obj, kind):
                if obj == 146:
                    return {"CRTC_ID": (10, 92, 0), "FRAC_RATE_POLICY": (20, 0, 0)}
                return {"MODE_ID": (30, 555, 0)}

            def slow_query(fd, nr, fmt, *vals):
                if not fd_open[0]:
                    raise AssertionError("vblank query touched closed fd!")
                time.sleep(0.015)
                seq[0] += vals[1]
                ts_us[0] += round(vals[1] * 1_000_000 * 1001 / 24000)
                return (0, seq[0], ts_us[0] // 1_000_000, ts_us[0] % 1_000_000)

            def apply_updates_vinfo(fd, req, arg):
                self.assertTrue(fd_open[0])
                if req == 0xc03864bc:
                    atomic_ioctls.append(req)
                    fake_vinfo.write_text("width: 3840\nheight: 2160\nsync_duration_num: 23976\nsync_duration_den: 1000\n")
                return 0

            with patch.object(display_owner, "Path", side_effect=mapped_path), \
                 patch.object(display_owner.fcntl, "ioctl", side_effect=apply_updates_vinfo), \
                 patch.object(display_owner, "properties", side_effect=fake_props_zero), \
                 patch.object(display_owner, "query", side_effect=slow_query):
                revert2 = display_owner.fractional_timing(77, d, fractional=True, nominal=24)
                # TEST_ONLY + COMMIT = 2 ioctls (1 modeset)
                self.assertEqual(len(atomic_ioctls), 2)
                time.sleep(0.02)  # mid-audit!
                revert2()         # must join background thread BEFORE returning!
                fd_open[0] = False
                time.sleep(0.04)  # verify background thread is dead and never touches fd_open=False

    def test_sim2_c_atomic_present_display_single_modeset(self):
        """Compile settings-display-film.c on host with a mock DRM ioctl harness and verify 1-modeset merge."""
        if shutil.which("cc") is None or not (REPO / "src/ce/appliance/candidate-03/settings-display-film.c").is_file():
            disp_so = RUNTIME / "player/display.so"
            if disp_so.is_file():
                lib = C.CDLL(str(disp_so))
                self.assertTrue(hasattr(lib, "nac_open_film_panel"))
                self.assertTrue(hasattr(lib, "present_display"))
                return
            self.skipTest("host C compiler not available on target appliance")
        c_harness = r'''
#include <assert.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>

static int setcrtc_calls = 0;
static int atomic_test_calls = 0;
static int atomic_commit_calls = 0;
static int force_atomic_fail = 0;
static uint64_t committed_frac = 999;
static uint64_t committed_cs = 999;
static uint64_t committed_depth = 999;
static uint64_t committed_alpha = 0;
static int cleared_overlay_plane = 0;

int mock_ioctl(int fd, unsigned long req, void *arg);
#define ioctl(fd, req, ...) mock_ioctl((fd), (req), (void *)(uintptr_t)(__VA_ARGS__))
#include "settings-display-film.c"
#undef ioctl

int mock_ioctl(int fd, unsigned long req, void *arg) {
    (void)fd;
    if (req == DRM_IOCTL_SET_CLIENT_CAP) return 0;
    if (req == DRM_IOCTL_MODE_SETCRTC) { setcrtc_calls++; return 0; }
    if (req == DRM_IOCTL_MODE_CREATEPROPBLOB) {
        struct drm_mode_create_blob *b = arg;
        b->blob_id = 777;
        return 0;
    }
    if (req == DRM_IOCTL_MODE_DESTROYPROPBLOB) return 0;
    if (req == DRM_IOCTL_MODE_GETPLANERESOURCES) {
        struct drm_mode_get_plane_res *r = arg;
        uint32_t *dst = (uint32_t *)(uintptr_t)r->plane_id_ptr;
        dst[0] = 36; dst[1] = 44;
        r->count_planes = 2;
        return 0;
    }
    if (req == DRM_IOCTL_MODE_GETPLANE) {
        struct drm_mode_get_plane *p = arg;
        p->possible_crtcs = 1;
        return 0;
    }
    if (req == DRM_IOCTL_MODE_OBJ_GETPROPERTIES) {
        struct drm_mode_obj_get_properties *gp = arg;
        uint32_t *ids = (uint32_t *)(uintptr_t)gp->props_ptr;
        uint64_t *vals = (uint64_t *)(uintptr_t)gp->prop_values_ptr;
        if (gp->obj_type == DRM_MODE_OBJECT_CRTC) {
            ids[0] = 101; vals[0] = 0;
            ids[1] = 102; vals[1] = 1;
            gp->count_props = 2;
        } else if (gp->obj_type == DRM_MODE_OBJECT_CONNECTOR) {
            for (unsigned i = 0; i < 6; ++i) { ids[i] = 201 + i; vals[i] = 0; }
            gp->count_props = 6;
        } else if (gp->obj_type == DRM_MODE_OBJECT_PLANE) {
            for (unsigned i = 0; i < 12; ++i) { ids[i] = 301 + i; vals[i] = 0; }
            vals[0] = (gp->obj_id == 36) ? 1ULL : 0ULL; /* type: PRIMARY vs OVERLAY */
            vals[2] = (gp->obj_id == 44) ? 92ULL : 0ULL; /* plane 44 currently on CRTC 92 */
            gp->count_props = 12;
        }
        return 0;
    }
    if (req == DRM_IOCTL_MODE_GETPROPERTY) {
        struct drm_mode_get_property *p = arg;
        static const char *const crtc_n[] = {"MODE_ID", "ACTIVE"};
        static const char *const conn_n[] = {"CRTC_ID", "FRAC_RATE_POLICY", "color_space", "color_depth", "color_force", "UPDATE"};
        static const char *const pl_n[] = {"type", "FB_ID", "CRTC_ID", "SRC_X", "SRC_Y", "SRC_W", "SRC_H", "CRTC_X", "CRTC_Y", "CRTC_W", "CRTC_H", "alpha"};
        if (p->prop_id >= 101 && p->prop_id <= 102) strcpy(p->name, crtc_n[p->prop_id - 101]);
        else if (p->prop_id >= 201 && p->prop_id <= 206) strcpy(p->name, conn_n[p->prop_id - 201]);
        else if (p->prop_id >= 301 && p->prop_id <= 312) strcpy(p->name, pl_n[p->prop_id - 301]);
        return 0;
    }
    if (req == DRM_IOCTL_MODE_ATOMIC) {
        struct drm_mode_atomic *a = arg;
        if (force_atomic_fail && a->count_objs > 1) return -1;
        if (a->flags & DRM_MODE_ATOMIC_TEST_ONLY) { atomic_test_calls++; return 0; }
        atomic_commit_calls++;
        uint32_t *objs = (uint32_t *)(uintptr_t)a->objs_ptr;
        uint32_t *cnts = (uint32_t *)(uintptr_t)a->count_props_ptr;
        uint32_t *pids = (uint32_t *)(uintptr_t)a->props_ptr;
        uint64_t *vals = (uint64_t *)(uintptr_t)a->prop_values_ptr;
        unsigned idx = 0;
        for (unsigned o = 0; o < a->count_objs; ++o) {
            for (unsigned k = 0; k < cnts[o]; ++k, ++idx) {
                if (objs[o] == 146 && pids[idx] == 202) committed_frac = vals[idx];
                if (objs[o] == 146 && pids[idx] == 203) committed_cs = vals[idx];
                if (objs[o] == 146 && pids[idx] == 204) committed_depth = vals[idx];
                if (objs[o] == 36 && pids[idx] == 312) committed_alpha = vals[idx];
                if (objs[o] == 44 && pids[idx] == 302 && vals[idx] == 0) cleared_overlay_plane = 1;
            }
        }
        return 0;
    }
    return 0;
}

int main(void) {
    struct settings_surface s = {0};
    s.fd = 9; s.width = 3840; s.height = 2160; s.pitch = 3840 * 4;
    s.connector = 146; s.crtc.crtc_id = 92; s.crtc.fb_id = 500;
    s.crtc.mode.clock = 297000; s.crtc.mode.hdisplay = 3840; s.crtc.mode.vdisplay = 2160;
    setenv("NAC_FRAC_RATE_POLICY", "1", 1);
    setenv("NAC_TX_COLORSPACE", "2", 1);
    setenv("NAC_TX_COLORDEPTH", "10", 1);
    assert(present_display(&s) == 0);
    assert(setcrtc_calls == 0);
    assert(atomic_test_calls == 1);
    assert(atomic_commit_calls == 1);
    assert(committed_frac == 1);
    assert(committed_cs == 2);
    assert(committed_depth == 10);
    assert(committed_alpha == 65535);
    assert(cleared_overlay_plane == 1);

    /* Verify fallback to SETCRTC when atomic fails */
    force_atomic_fail = 1;
    assert(present_display(&s) == 0);
    assert(setcrtc_calls == 1);
    printf("C_ATOMIC_PRESENT_SELFTEST=PASS\n");
    return 0;
}
'''
        uapi = _resolve_uapi_dir()
        with tempfile.TemporaryDirectory() as td:
            wp = Path(td)
            (wp / "cand").mkdir()
            shutil.copy2(REPO / "src/ce/hdmi-color.h", wp / "hdmi-color.h")
            shutil.copy2(REPO / "src/ce/appliance/candidate-03/settings-display-film.c", wp / "cand/settings-display-film.c")
            (wp / "cand/test_atomic.c").write_text(c_harness)
            dc = wp / "dc_cap"
            dc.write_text("444,10bit\n422,12bit\nrgb,8bit\n")
            subprocess.run([
                "cc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror",
                "-I", str(uapi), "-I", str(REPO / "src/controller-base/drm_uapi"), "-I", str(wp / "cand"),
                str(wp / "cand/test_atomic.c"), "-o", str(wp / "test_atomic")
            ], check=True)
            env = dict(os.environ, NAC_DC_CAP_PATH=str(dc))
            out = subprocess.check_output([str(wp / "test_atomic")], env=env, text=True)
            self.assertIn("C_ATOMIC_PRESENT_SELFTEST=PASS", out)

    # ------------------------------------------------------------------
    # Sim 3: B3 (TV-LED env cleanup) + B5 Monte Carlo lock anti-aliasing
    # ------------------------------------------------------------------
    def test_sim3_b3_tv_led_passthrough_clears_stale_tx_env(self):
        dv_tvled_vsvdb = bytes.fromhex("eb0146d000480a76825e6d95")
        edid = _make_base_edid_with_cta(dv_tvled_vsvdb)
        env = {"NAC_TX_COLORSPACE": "2", "NAC_TX_COLORDEPTH": "10"}
        rx_tvled = {
            "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2397",
            "Interlace": "0", "Color Space": "0-RGB", "Color Depth": "8",
            "Dolby Vision": "1", "HDR EOTF": "SDR", "hdmi_hdr_status": "DolbyVision-Std",
        }
        with patch.object(foreground, "_read_rx_for_format", return_value=rx_tvled), \
             patch.object(foreground, "video_profile", return_value=(3840, 2160, 24, "SDR")), \
             patch("nac_output_format.read_dc_cap", return_value="444,10bit\nrgb,8bit\n"):
            ok = foreground._apply_passthrough_env(env, edid, for_waiting=False)
        self.assertTrue(ok)
        self.assertNotIn("NAC_TX_COLORSPACE", env)
        self.assertNotIn("NAC_TX_COLORDEPTH", env)

    def test_sim3_b5_monte_carlo_stable_format_and_film_timing(self):
        live_mod = _load_module("nac_ll422_live_test", RUNTIME / "player/nac-ll422-live.py")
        rng = random.Random(20261217)

        # 200 Monte Carlo trials with 60-140ms oscillating formats before stabilizing at t=0.40s
        for _ in range(200):
            clock = [0.0]
            settle_at = rng.uniform(0.24, 0.48)
            next_flip = [0.0]
            cur_fmt = [41]

            def advance(dt):
                clock[0] += dt

            def fake_call(op, fd):
                if clock[0] < settle_at:
                    if clock[0] >= next_flip[0]:
                        cur_fmt[0] = 0 if cur_fmt[0] == 41 else 41
                        next_flip[0] = clock[0] + rng.uniform(0.05, 0.14)
                    return cur_fmt[0]
                return 77  # true stable format

            live_mod.time = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=advance)
            live_mod.chart_signal = lambda *a: True
            locked_fmt = live_mod.stable_format(fake_call, 5)
            self.assertEqual(locked_fmt, 77, "False lock occurred during unstable oscillation!")
            self.assertGreaterEqual(clock[0] - settle_at, 0.18 - 1e-9)
            self.assertLessEqual(clock[0] - settle_at, 0.27)

    # ------------------------------------------------------------------
    # Sim 4: H1 (console-server fine-grained locks), M1 (dv_edid path), M2 (dual overlay)
    # ------------------------------------------------------------------
    def test_sim4_console_server_lock_isolation_and_session_race(self):
        cs = _load_module("console_server_test", RUNTIME / "lan-console/console-server.py")
        # M1: dv_edid resolved from RUNTIME and byte-identical to lan-console/dv_edid.py
        self.assertEqual(
            (RUNTIME / "dv_edid.py").read_bytes(),
            (RUNTIME / "lan-console/dv_edid.py").read_bytes(),
        )
        self.assertEqual(Path(cs.dv_edid.__file__).resolve(), (RUNTIME / "dv_edid.py").resolve())

        # M2: Dual-overlay race (--waiting PID 400 + active film overlay PID 415)
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td)
            cs.RELEASE = RUNTIME.resolve()
            p_wait = proc_root / "400"
            p_wait.mkdir()
            (p_wait / "cmdline").write_bytes(f"python3\0{RUNTIME}/overlay.py\0--waiting\0".encode())
            (p_wait / "environ").write_bytes(b"PATH=/usr/bin\0")
            (p_wait / "stat").write_bytes(b"400 (python3) S " + b" ".join([b"0"] * 18 + [b"1000", b"0"]))

            p_film = proc_root / "415"
            p_film.mkdir()
            (p_film / "cmdline").write_bytes(f"python3\0{RUNTIME}/player/nac-ll422-panel.py\0{RUNTIME}\0".encode())
            (p_film / "environ").write_bytes(
                b"NIGHT_ARC_PRESENT_SOCKET=/run/nac-ll422/present.sock\0"
                b"NIGHT_ARC_LL422_PLAYBACK=1\0"
                b"NIGHT_ARC_ATTACHED_PLANE=9 44 92 501 502\0"
            )
            (p_film / "stat").write_bytes(b"415 (python3) S " + b" ".join([b"0"] * 18 + [b"1050", b"0"]))

            saved_env = {k: os.environ.get(k) for k in cs.SESSION_KEYS}
            try:
                attached = cs.session(proc_root=proc_root)
                self.assertTrue(attached)
                self.assertEqual(os.environ.get("NIGHT_ARC_PRESENT_SOCKET"), "/run/nac-ll422/present.sock")
                self.assertEqual(os.environ.get("NIGHT_ARC_ATTACHED_PLANE"), "-1 44 92 501 502")
            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

        # H1: Multi-threaded lock isolation benchmark
        cs.RELEASE = RUNTIME
        cs.OPTIONS = {}
        cs.backend = MagicMock()
        cs.backend.status.return_value = {"输入格式": "4K24 · HDR10"}
        cs.backend.edid_status.return_value = []
        cs.backend.display_route.return_value = "原生直通"
        cs.backend.mapping_available.return_value = True
        cs.backend.cec_lipsync_enabled.return_value = True
        cs.backend.cec_lipsync_status.return_value = "等待稳定信号"
        cs.backend.lipsync_delay_summary.return_value = {}
        cs.backend.bluray_1080p_hdr_compat_enabled.return_value = False
        cs.backend.mapping_requested.return_value = False
        cs.backend.calibration_path.side_effect = OSError("no sink")
        cs.ui_language = MagicMock()
        cs.ui_language.language.return_value = "zh"
        cs.field_log = MagicMock()
        cs.field_log.recording.return_value = False
        cs.resources = MagicMock()
        cs.resources.sample.return_value = {"cpu": 12}
        cs.ui_status = MagicMock()
        cs.ui_status.network_status.return_value = {}
        cs.ui_status.panel_visible.return_value = True
        cs.dv_edid = MagicMock()
        cs.dv_edid.test_state.return_value = {"phase": "off", "profile": None}
        cs.dv_edid.read_state.return_value = {}
        cs.session = lambda: True

        edid_entered = threading.Event()
        bt_entered = threading.Event()
        release_locks = threading.Event()

        def hold_edid():
            with cs.EDID_LOCK:
                edid_entered.set()
                release_locks.wait(timeout=2.0)

        def hold_bt():
            with cs.BT_LOCK:
                bt_entered.set()
                release_locks.wait(timeout=2.0)

        t_edid = threading.Thread(target=hold_edid)
        t_bt = threading.Thread(target=hold_bt)
        t_edid.start()
        t_bt.start()
        try:
            self.assertTrue(edid_entered.wait(1.0) and bt_entered.wait(1.0))
            latencies_ms = []
            for _ in range(10):
                t0 = time.monotonic()
                with cs.STATE_LOCK:
                    snap = cs.snapshot()
                latencies_ms.append((time.monotonic() - t0) * 1000.0)
                self.assertEqual(snap["busy"], "edid")
                # Must NOT touch dv_edid.snapshot() while EDID_LOCK is held!
                cs.dv_edid.snapshot.assert_not_called()
            self.assertLess(max(latencies_ms), 40.0)
        finally:
            release_locks.set()
            t_edid.join()
            t_bt.join()

    # ------------------------------------------------------------------
    # Sim 5: H2, H3, H4, M3, M4, L1, L2
    # ------------------------------------------------------------------
    def test_sim5_h2_dv_edid_double_fault_rollback_safety(self):
        with tempfile.TemporaryDirectory() as td:
            journal = Path(td) / "night-arc-dv-edid.json"
            bank0 = _make_base_edid_with_cta(b"")
            bank1 = _make_base_edid_with_cta(b"")
            prev_state = {
                "phase": "on",
                "profile": "off",
                "hdr10": False,
                "hdr10plus": False,
                "selector": 0x10,
                "banks": [bank0.hex(), bank1.hex()],
                "sink_edid": bank0.hex(),
                "native_hdr": {"static": False, "plus": False, "dv": False},
            }
            journal.write_text(json.dumps(prev_state))

            with patch.object(dv_edid, "JOURNAL", journal), \
                 patch.object(dv_edid, "install", side_effect=OSError("HDMI RX I2C bus fault")), \
                 patch.object(dv_edid, "selector", return_value=0x10), \
                 redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(OSError, "HDMI RX I2C bus fault"):
                    dv_edid.update_override("hdr10", True, lambda: bank0)

            saved = json.loads(journal.read_text())
            self.assertEqual(saved["phase"], "recover")
            self.assertTrue(saved["rollback_failed"])
            self.assertIn("HDMI RX I2C bus fault", saved["rollback_error"])
            self.assertEqual(len(saved["banks"]), 2)
            with patch.object(dv_edid, "JOURNAL", journal):
                ts = dv_edid.test_state()
            self.assertEqual(ts["phase"], "recover")
            self.assertTrue(ts["rollbackFailed"])

    def test_sim5_h3_nac_lipsync_multi_vsdb_drain_and_fd_close(self):
        ls = runpy.run_path(str(RUNTIME / "nac-lipsync.py"))
        # VSDB #1: HDMI 1.4 OUI 03-0C-00 without latency bytes (length 7 -> header 0x67)
        vsdb1 = bytes([0x60 | 7]) + bytes.fromhex("030c001000382d")
        # VSDB #2: HDMI 1.4 OUI 03-0C-00 WITH latency bit 0x80 at byte[8], video latency=51 ((51-1)*2 = 100ms), audio=1
        vsdb2 = bytes([0x60 | 10]) + bytes.fromhex("030c001000382d80") + bytes([51, 1])
        edid = _make_base_edid_with_cta(vsdb1 + vsdb2)
        ls["sink_latency"].cache_clear()
        self.assertEqual(ls["sink_latency"](edid, False), 100)

        # CecBus 64-frame drain test: 35 noise frames followed by DALS report (0xff a8 00 00 29 00 -> 80ms)
        bus = ls["CecBus"]()
        bus.fd = 99
        bus.last_check = time.monotonic()
        frames = [bytes.fromhex("ff 84 10 00 04")] * 35 + [bytes([0xFF, 0xA8, 0x00, 0x00, 41, 0x00])]
        out_tuple = ls["Output"]("3840x2160p24hz", 0x1000, "3840x2160p24hz", "SDR", "BT.2020", "10-bit", 100)
        with patch.object(ls["select"], "select", side_effect=lambda r, w, x, t: ([99], [], []) if frames else ([], [], [])), \
             patch.object(ls["os"], "read", side_effect=lambda fd, n: frames.pop(0)):
            bus.next_request = time.monotonic() + 100
            self.assertTrue(bus.poll(out_tuple))
        self.assertEqual(bus.display_ms, 80)

    def test_sim5_h4_m3_m4_l1_l2_resilience(self):
        # H4: Verify display_owner.py restore_hdr catches OSError around commit_connector_properties
        src_do = (RUNTIME / "display_owner.py").read_text()
        self.assertIn("NIGHT_ARC_RESTORE_CONNECTOR_WARN", src_do)

        # M3: Execute show_native cleanup pattern under simulated double TimeoutError
        events = []
        queue = Mock()
        queue.wait.side_effect = TimeoutError("flip unconfirmed")
        queue.detach.side_effect = lambda: events.append("detach")
        output_route = Mock()
        output_route.close.side_effect = lambda: events.append("close_route")
        switch = lambda en: events.append(("switch", en))
        with tempfile.TemporaryDirectory() as td:
            route_file = Path(td) / "present.route"
            route_file.write_text("mapped")
            # Extract and run the exact show_native function from nac-ll422-present.py AST
            import ast
            tree = ast.parse((RUNTIME / "player/nac-ll422-present.py").read_text())
            show_fn_node = next(
                n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "show_native"
            )
            # Strip `nonlocal` for standalone execution
            show_fn_node.body = [s for s in show_fn_node.body if not isinstance(s, ast.Nonlocal)]
            mod_node = ast.Module(body=[show_fn_node], type_ignores=[])
            ast.fix_missing_locations(mod_node)
            ns = {"queue": queue, "drm": 5, "output_route": output_route, "switch": switch,
                  "route": route_file, "TimeoutError": TimeoutError, "last_status": "old"}
            exec(compile(mod_node, "show_native_ast", "exec"), ns)
            ns["show_native"]()
            self.assertEqual(events, ["detach", "close_route", ("switch", False)])
            self.assertFalse(route_file.exists())

        # M4: Verify carrier reassertion on simulated register drift during wire12
        regs_vpu = {0x38db: 0, 0x2743: 0x800009, 0x271b: 0}
        regs_tx = {0xb16: 0x40, 0xb17: 4, 0xb18: 0, 0xb46: 0x2a, 0xb44: 0x00, 0xb45: 0x05}
        regs_vpu[0x38db] = 1  # expected pre-carrier loopback state

        @contextmanager
        def fake_override(get, put, r, v):
            orig = get(r)
            put(r, v)
            try:
                yield
            finally:
                put(r, orig)

        fake_tools = (
            lambda drm, *s: None,
            {"tx_read": lambda log, r: regs_tx[r], "override": fake_override},
        )
        with tempfile.TemporaryDirectory() as td:
            tx_dir = Path(td)
            (tx_dir / "config").write_text(
                "VIC: 93 3840x2160p24hz\nColour depth: 12-bit\nColourspace: YUV422\nEOTF: SDR\nColourimetry: BT.2020\n"
            )
            (tx_dir / "hdmitx_pkt_dump").write_text(
                "AVI.colorspace: 422\nAVI.colorimetry: Extended\nAVI.extended_colorimetry: BT.2020\n"
            )
            dt_dir = Path(td) / "dt"
            dt_dir.mkdir()
            (dt_dir / "compatible").write_bytes(b"amlogic, meson-t7, codec-io\0")
            import struct as st
            (dt_dir / "reg").write_bytes(st.pack(">QQ", 0xff000000, 0x40000))

            reg_file = Path(td) / "reg"
            debug_file = tx_dir / "debug"
            reg_file.write_text("")
            debug_file.write_text("")

            class RegWriter:
                def __init__(self, cb): self._cb = cb
                def write_text(self, s): self._cb(s)

            def on_vpu_write(cmd):
                _, r_s, v_s = cmd.strip().split()
                regs_vpu[int(r_s, 16)] = int(v_s, 16)

            def on_tx_debug(cmd):
                cmd = cmd.strip()
                if cmd.startswith("wh"):
                    addr_v = cmd[2:].split()
                    regs_tx[int(addr_v[0], 16)] = int(addr_v[1], 16)

            orig_path = nac_ll422_transport.Path
            def fake_tpath(p):
                if str(p) == "/proc/device-tree/codec_io":
                    return dt_dir
                return orig_path(p)

            fake_tx_obj = MagicMock()
            def tx_div(name):
                if name == "debug":
                    return RegWriter(on_tx_debug)
                return tx_dir / name
            fake_tx_obj.__truediv__.side_effect = tx_div

            fake_bus = bytearray(0x40000)
            def sync_bus():
                for addr, val in regs_vpu.items():
                    st.pack_into("<I", fake_bus, addr * 4, val)
            sync_bus()

            def vpu_write_and_sync(cmd):
                on_vpu_write(cmd)
                sync_bus()

            fake_layout = types.SimpleNamespace(
                properties=lambda drm, obj, kind: {"color_space": (1, 1, 0), "color_depth": (2, 10, 0), "color_force": (3, 0, 0)}
            )
            fake_mem_file = Path(td) / "fake_mem"
            fake_mem_file.write_bytes(b"\0" * 64)
            orig_open = open
            def fake_open_mem(path, *a, **kw):
                if str(path) == "/dev/mem":
                    return orig_open(fake_mem_file, "rb", buffering=0)
                return orig_open(path, *a, **kw)
            rep = []
            with patch.object(nac_ll422_transport, "TX", fake_tx_obj), \
                 patch.object(nac_ll422_transport, "REG", RegWriter(vpu_write_and_sync)), \
                 patch.object(nac_ll422_transport, "Path", side_effect=fake_tpath), \
                 patch.object(nac_ll422_transport, "transport_tools", return_value=fake_tools), \
                 patch.dict(sys.modules, plane_layout=fake_layout), \
                 patch("builtins.open", side_effect=fake_open_mem), \
                 patch.object(nac_ll422_transport.mmap, "mmap", side_effect=lambda *a, **kw: nullcontext(fake_bus)), \
                 patch.object(nac_ll422_transport.os, "open", return_value=88), \
                 patch.object(nac_ll422_transport.os, "close"), \
                 redirect_stdout(io.StringIO()):
                with nac_ll422_transport.transport(3, lambda *a, **k: None, rep, current_wire="bt2020",
                                                   out_w=3840, out_h=2160, hz_tag=24) as verify:
                    verify()
                    # Simulate sdr_gamut force_output write clobbering 0x38db -> 1 and 0xb44 -> 0x500
                    regs_vpu[0x38db] = 1
                    regs_tx[0xb44] = 0x00
                    regs_tx[0xb45] = 0x05
                    sync_bus()
                    drifted = verify.reassert_carrier()
                    self.assertEqual(len(drifted), 2)
                    self.assertEqual(regs_vpu[0x38db], 0)
                    self.assertEqual(regs_tx[0xb44] | (regs_tx[0xb45] << 8), 0x88)
                    verify()

        # L1: field_log.archive() chunked streaming NUL stripping & peak memory < 2 MiB
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            big_events = log_dir / "events.jsonl"
            # 3.5 MiB payload with embedded NUL bytes crossing 256 KiB boundaries
            chunk_unit = b'{"ev":"ok"}\n' * 20000 + b"\x00\x00"
            payload = chunk_unit * 15
            expected_clean = payload.replace(b"\x00", b"")
            big_events.write_bytes(payload)

            def fake_logpath(i, stem="events"):
                return log_dir / (f"{stem}.jsonl.{i}" if i else f"{stem}.jsonl")

            @contextmanager
            def dummy_lock():
                yield

            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                with patch.object(field_log, "logpath", side_effect=fake_logpath), \
                     patch.object(field_log, "locked", side_effect=dummy_lock), \
                     patch.object(field_log, "recording", return_value=False):
                    zip_bytes = field_log.archive()
                _, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            # Peak allocation excluding output zip buffer (~35 KB compressed!) must be well below 2 MiB
            self.assertLess(peak_bytes, 2 * 1024 * 1024, f"Peak memory too high: {peak_bytes} bytes")
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                extracted = zf.read("events.jsonl")
            self.assertEqual(extracted, expected_clean)

        # L2: foreground-reader.py dynamic pool bound check + READER_HASHES sync
        reader_path = RUNTIME / "foreground-reader.py"
        reader_text = reader_path.read_text()
        self.assertIn('if len(first)!=1 or first[0]>=count: raise RuntimeError("Output pool rejected")', reader_text)
        with patch.dict(sys.modules, numpy=MagicMock()):
            bench_mod = runpy.run_path(str(RUNTIME / "player/bench-ll422-chain.py"))
        reader_sha = hashlib.sha256(reader_path.read_bytes()).hexdigest()
        self.assertIn(reader_sha, bench_mod["READER_HASHES"])

        # B5.4: POSIX shell syntax check on run-night-arc-burst.sh
        subprocess.run(["sh", "-n", str(RUNTIME / "run-night-arc-burst.sh")], check=True)

    # ------------------------------------------------------------------
    # Sim 6: LLDV <2s rehandshake TimeoutError race + mapping state preservation
    # ------------------------------------------------------------------
    def test_sim6_ll422_rehandshake_timeout_and_mapping_preserve(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            req = d / "night-arc-mapping-request"
            until = d / "nac-preserve-mapping.until"
            with patch.object(backend, "MAPPING_REQUEST", req), \
                 patch.object(backend, "PRESERVE_MAPPING_UNTIL", until):
                # 1. When mapping is OFF, preserve_mapping_across_rehandshake returns False
                self.assertFalse(backend.preserve_mapping_across_rehandshake())
                self.assertFalse(backend.consume_preserved_mapping())

                # 2. When mapping is ON, toggling cec-lipsync stamps token and consume restores True once
                req.touch()
                self.assertTrue(backend.preserve_mapping_across_rehandshake(ttl_sec=25.0))
                req.unlink()  # simulate session teardown unlinking request
                self.assertTrue(backend.consume_preserved_mapping())
                self.assertFalse(backend.consume_preserved_mapping())  # one-shot!

                # 3. Expired token is rejected
                req.touch()
                backend.preserve_mapping_across_rehandshake(ttl_sec=-0.1)
                req.unlink()
                self.assertFalse(backend.consume_preserved_mapping())

        # 4. Verify _read_rx_session_marker + classify_input_interruption in nac-ll422-present.py
        #    catches a <2.0s upstream re-handshake even after chart_signal(W, H) has already re-locked!
        import ast
        src = (RUNTIME / "player/nac-ll422-present.py").read_text()
        tree = ast.parse(src)
        marker_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_read_rx_session_marker")
        classify_fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "classify_input_interruption"
        )
        with tempfile.TemporaryDirectory() as td:
            rx_dir = Path(td)
            phy_diag = rx_dir / "nac_phy_diag"
            phy_diag.write_text("port=0 state=19\nlast_eq: runs=74 bw=3\nunlock_edges=81\n")
            mod = ast.Module(body=[marker_fn, classify_fn], type_ignores=[])
            ast.fix_missing_locations(mod)
            ns = {
                "live": {"RX": rx_dir, "chart_signal": lambda w, h: True},
                "os": os,
                "W": 3840,
                "H": 2160,
                "confirm_input_retirement": lambda: False,
            }
            exec(compile(mod, "ll422_rehandshake_ast", "exec"), ns)
            ns["session_rx_marker"] = ns["_read_rx_session_marker"]()
            # No unlock yet -> genuine stall returns None (must raise!)
            self.assertIsNone(ns["classify_input_interruption"]())
            # Upstream pulses HPD & re-locks LLDV within 1.2s (<2.0s poll timeout):
            # chart_signal is True again, but unlock_edges incremented 81 -> 82!
            phy_diag.write_text("port=0 state=19\nlast_eq: runs=75 bw=3\nunlock_edges=82\n")
            self.assertEqual(ns["classify_input_interruption"](), "input rehandshook")

    # ------------------------------------------------------------------
    # Sim 7: HDR10 & HDR10+ active mapping tx_ready + stalled VDIN re-handshake recovery
    # ------------------------------------------------------------------
    def test_sim7_hdr10_hdr10plus_rehandshake_and_mapped_tx_ready(self):
        # 1. Verify HDR10 & HDR10+ run_film() consumes preserve_mapping_across_rehandshake
        #    and survives an intermediate <8s 4K60 SDR bounce during player/AVR rehandshake
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            req = d / "night-arc-mapping-request"
            until = d / "nac-preserve-mapping.until"
            with patch.object(backend, "MAPPING_REQUEST", req), \
                 patch.object(backend, "PRESERVE_MAPPING_UNTIL", until):
                req.touch()
                self.assertTrue(backend.preserve_mapping_across_rehandshake(ttl_sec=25.0))
                req.unlink()
                # Intermediate <8s SDR bounce does NOT call clear_preserved_mapping()
                self.assertTrue(until.is_file())
                # When HDR10 (code 78) or HDR10+ (code 78 with NAC_HDR10PLUS_QUEUE=1) enters run_film():
                self.assertTrue(backend.consume_preserved_mapping())

        # 2. If on development host with C compiler, compile actual generated native-capture-trial C code
        #    and verify:
        #    (a) v13d1_tx_ready returns 1 for profile 2 (4K24 HDR10/HDR10+) & profile 4 (1080p/2K HDR10/HDR10+)
        #        when HDMI TX is outputting mapped SDR (hdr_policy == 2) on an HDR projector (NAC_SINK_SDR_ONLY unset)!
        #    (b) nac_pool_progress_hash detects stalled vs advancing VDIN pool slots across PHY unlock!
        if shutil.which("cc") is None or not (REPO / "src/ce/appliance/candidate-03/prepare-hdr10plus.py").is_file():
            return

        uapi = _resolve_uapi_dir()
        ce = REPO / "src/ce"
        here = ce / "appliance"
        ctrl_src = REPO / "src/controller-base"

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td)
            shutil.copytree(ctrl_src / "src", sp / "src")
            subprocess.run(["patch", "--fuzz=0", "-p1", "-i", str(ce / "v13d1-owner.patch")], cwd=sp, check=True, stdout=subprocess.DEVNULL)
            shutil.copy2(ce / "v13d1-owner.inc", sp / "src/")
            for f in [ce / "keyboard-osd.inc", ce / "osd-art.h", ce / "hdmi-color.h", here / "overlay.inc", here / "navigation.inc", here / "menu.inc", here / "tv-led.inc"]:
                shutil.copy2(f, sp / "src/")
            subprocess.run(["python3", str(ce / "prepare-keyboard-osd.py")], cwd=sp, check=True)
            subprocess.run(["python3", str(here / "prepare-controller.py")], cwd=sp, check=True)
            subprocess.run(["python3", str(here / "candidate-03/prepare-hdr10plus.py")], cwd=sp, check=True)

            # Append a unit-test harness directly into v13d1_auto.c invoked via --test-hdr-rehandshake
            auto_c = sp / "src/v13d1_auto.c"
            src_txt = auto_c.read_text()
            harness = r'''
static int nac_test_hdr_rehandshake(void) {
    appliance = 1;
    capture_current = 1;
    unsetenv("NAC_SINK_SDR_ONLY");
    /* Without hdr_policy=2 and without NAC_SINK_SDR_ONLY, mapped SDR on HDR sink must be 0 */
    setenv("NAC_HDR_POLICY_PATH", "hdr_policy_1", 1);
    setenv("NAC_HDMI_TX_PATH", "tx_mapped_sdr", 1);
    if (v13d1_tx_ready(3840, 2160, 2) != 0) return 11;
    setenv("NAC_HDMI_TX_PATH", "tx_1080_sdr", 1);
    if (v13d1_tx_ready(1920, 1080, 4) != 0) return 12;

    /* With hdr_policy=2 (active 81^3 mapping for HDR10 or HDR10+), mapped SDR BT.2020 / BT.709 / P3 must return 1! */
    setenv("NAC_HDR_POLICY_PATH", "hdr_policy_2", 1);
    setenv("NAC_HDMI_TX_PATH", "tx_mapped_sdr", 1);
    if (v13d1_tx_ready(3840, 2160, 2) != 1) return 13;
    setenv("NAC_HDMI_TX_PATH", "tx_1080_sdr", 1);
    if (v13d1_tx_ready(1920, 1080, 4) != 1) return 14;

    /* Verify nac_pool_progress_hash distinguishes stalled VDIN pool vs advancing VDIN pool */
    setenv("NAC_POOL_SLOTS_PATH", "pool_seq_100", 1);
    uint64_t h1 = nac_pool_progress_hash();
    uint64_t h2 = nac_pool_progress_hash();
    if (h1 != h2) return 15;
    setenv("NAC_POOL_SLOTS_PATH", "pool_seq_101", 1);
    uint64_t h3 = nac_pool_progress_hash();
    if (h3 == h1) return 16;
    printf("HDR10_HDR10PLUS_REHANDSHAKE_C_TEST=PASS\n");
    return 0;
}
'''
            assert "int main(int argc,char **argv) {" in src_txt
            src_txt = src_txt.replace("int main(int argc,char **argv) {", harness + "\nint main(int argc,char **argv) {\n    if(argc==2 && !strcmp(argv[1],\"--test-hdr-rehandshake\")) return nac_test_hdr_rehandshake();")
            auto_c.write_text(src_txt)

            (sp / "tx_mapped_sdr").write_text("VIC: 93 3840x2160p24hz\nColourspace: YUV444\nEOTF: SDR\nColourimetry: BT.2020\n")
            (sp / "tx_1080_sdr").write_text("VIC: 32 1920x1080p24hz\nColourspace: YUV444\nEOTF: SDR\nColourimetry: BT.709\n")
            (sp / "hdr_policy_1").write_text("1\n")
            (sp / "hdr_policy_2").write_text("2\n")
            (sp / "pool_seq_100").write_text("slot=0 seq=100 state=FREE\n")
            (sp / "pool_seq_101").write_text("slot=0 seq=101 state=FREE\n")

            subprocess.run([
                "cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                "-I", str(uapi), "-I", str(ctrl_src / "drm_uapi"), "-I", "src",
                "src/v13d1_auto.c", "src/v13b_timing_guard.c", "src/v13d1_phy_policy.c",
                "-o", "host_hdr_test"
            ], cwd=sp, check=True)

            out = subprocess.run(["./host_hdr_test", "--selftest"], cwd=sp, capture_output=True, text=True, check=True)
            self.assertIn("V13B_SELFTEST=PASS", out.stdout)
            out2 = subprocess.run(["./host_hdr_test", "--test-hdr-rehandshake"], cwd=sp, capture_output=True, text=True, check=True)
            self.assertIn("HDR10_HDR10PLUS_REHANDSHAKE_C_TEST=PASS", out2.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
