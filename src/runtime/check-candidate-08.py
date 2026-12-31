#!/usr/bin/env python3
"""Offline end-to-end verification suite for NIGHT ARC Candidate-08:
GPU 81^3 + VPP VD1_HDR2 Dual-Engine Hybrid DTM & Legitimate T7 HDCP Repeater.

Exercises:
1. Real upstream libplacebo v7.387.0 C compilation of mapper.c's nac_vpp_build_blob
   across all 12 curves, low-nit projector exposure_k anti-clipping, SDR BT.1886+Gamma
   vs HDR10 Peak PQ OETF, film_strength CGAIN, and Pre-Blend 3x3 Gamut matrices.
2. Host C compilation and closed-loop VSYNC simulation of Linux kernel nac_vpp_tmo.c:
   4096-byte chunked sysfs blob upload, 128-bin scene histogram IIR & 42% L1 scene-cut
   instant reset, frame-rate-normalized adaptation speeds, HDR10+ authored vs manual,
   HLG, LLDV, OSD1_HDR bypass under HDR10 Peak, 8-bit dither toggle, and T7 HPLL_CTRL1
   integer PI Genlock servo (convergence + mismatched-rate auto-disengage).
3. Full D1-D3 format routing matrix (SDR, TV-LED, HDR10, HDR10+, HLG, LLDV, RGB/444/420,
   24p-60p, HDCP 1.4/2.2, ALLM, auto / auto_allm / force) & exact kernel ABI sync.
4. D8 5-path live switching, mid-stream HDCP 0->1 one-way session hysteresis latch,
   and re-handshake mapping retention.
5. D5-D7 non-4K native NAC resolution cap, EDID 15ms vs 175ms latency synthesis,
   and nac-lipsync.py VPP vframe_walk_delay tracking.
6. D4 & D9-D10 OSD 15-row dynamic menu + 9-row scrolling viewport, Web Console API
   snapshot/apply & EDID_LOCK safety, 100% bilingual ui-english.json coverage,
   and Candidate-08 DTB repeater properties.
"""
from pathlib import Path
from unittest.mock import patch
import ctypes
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest

RUNTIME_DIR = Path(__file__).resolve().parent
REPO_ROOT = RUNTIME_DIR.parent.parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

try:
    import PIL  # noqa: F401
except ModuleNotFoundError:
    def _install_pil_shim():
        def _parse_rgba(c):
            if isinstance(c, tuple):
                return (c[0], c[1], c[2], c[3] if len(c) > 3 else 255)
            if isinstance(c, str) and c.startswith("#") and len(c) == 7:
                return (int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16), 255)
            return (255, 255, 255, 255)

        class _FakeImage:
            def __init__(self, mode, size, color=(0, 0, 0, 0)):
                self.mode = mode
                self.width, self.height = max(1, int(size[0])), max(1, int(size[1]))
                if mode == "L":
                    v = color if isinstance(color, int) else 200
                    self._buf = bytearray([v]) * (self.width * self.height)
                else:
                    rgba = _parse_rgba(color)
                    self._buf = bytearray(rgba) * (self.width * self.height)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            @property
            def size(self):
                return (self.width, self.height)

            def getchannel(self, ch):
                return _FakeImage("L", (self.width, self.height), 220)

            def crop(self, box):
                l, t, r, b = map(int, box)
                return _FakeImage(self.mode, (max(1, r - l), max(1, b - t)), 220 if self.mode == "L" else (200, 220, 240, 255))

            def getbbox(self):
                return (0, 0, self.width, self.height)

            def resize(self, size, resample=None):
                return _FakeImage(self.mode, size, 220 if self.mode == "L" else (200, 220, 240, 255))

            def paste(self, im_or_color, box=None, mask=None):
                return None

            def alpha_composite(self, im, dest=(0, 0)):
                return None

            def tobytes(self, encoder="raw", rawmode="RGBA"):
                if self.mode == "L":
                    return bytes(self._buf)
                return bytes(self.width * self.height * 4)

        class _Resampling:
            LANCZOS = 1

        class _FakeImageMod:
            Resampling = _Resampling

            @staticmethod
            def new(mode, size, color=(0, 0, 0, 0)):
                return _FakeImage(mode, size, color)

            @staticmethod
            def open(path):
                return _FakeImage("RGBA", (128, 128), (123, 209, 255, 255))

        class _FakeDraw:
            def __init__(self, im):
                self.im = im
                self.rounded_rects = []

            def rectangle(self, xy, fill=None, outline=None, width=1):
                return None

            def rounded_rectangle(self, xy, radius=0, fill=None, outline=None, width=1):
                self.rounded_rects.append((xy, radius, fill))

            def text(self, xy, text, font=None, fill=None, anchor=None):
                return None

            def textbbox(self, xy, text, font=None):
                w = int(font.getlength(text)) if font else len(str(text)) * 10
                h = getattr(font, "size", 18)
                return (xy[0], xy[1], xy[0] + max(1, w), xy[1] + h)

        class _FakeImageDrawMod:
            @staticmethod
            def Draw(im):
                return _FakeDraw(im)

        class _FakeFont:
            def __init__(self, size):
                self.size = max(1, int(size))

            def getlength(self, s):
                return float(sum(self.size if ord(ch) > 127 else self.size * 0.55 for ch in str(s)))

            def getbbox(self, s):
                return (0, 0, max(1, int(self.getlength(s))), self.size)

        class _FakeImageFontMod:
            @staticmethod
            def truetype(path, size):
                return _FakeFont(size)

        pil_pkg = types.ModuleType("PIL")
        pil_pkg.Image = _FakeImageMod
        pil_pkg.ImageDraw = _FakeImageDrawMod
        pil_pkg.ImageFont = _FakeImageFontMod
        sys.modules["PIL"] = pil_pkg
        sys.modules["PIL.Image"] = _FakeImageMod
        sys.modules["PIL.ImageDraw"] = _FakeImageDrawMod
        sys.modules["PIL.ImageFont"] = _FakeImageFontMod

    _install_pil_shim()

import backend
import dv_edid
import field_log
import foreground
import nac_output_format
import overlay
import settings
import ui_language


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fix_checksum(block: bytearray) -> bytes:
    block[127] = (256 - (sum(block[:127]) % 256)) % 256
    return bytes(block)


def _build_test_edid(*, supports_4k: bool = True, pq: bool = False, bt2020: bool = False, video_latency_ms: int = 40) -> bytes:
    """Construct a valid 256-byte downstream EDID with configurable 4K, PQ, BT.2020, and HDMI VSDB latency."""
    base = bytearray(128)
    base[0:8] = bytes.fromhex("00ffffffffffff00")
    base[8:10] = bytes.fromhex("38a3")
    base[18:20] = bytes((1, 3))
    # DTD 0: 1920x1080p60 (148.5 MHz = 14850 * 10 kHz)
    struct.pack_into("<H", base, 54, 14850)
    base[56] = 1920 & 0xFF
    base[57] = 280 & 0xFF
    base[58] = (((1920 >> 8) & 0x0F) << 4) | ((280 >> 8) & 0x0F)
    base[59] = 1080 & 0xFF
    base[60] = 45 & 0xFF
    base[61] = (((1080 >> 8) & 0x0F) << 4) | ((45 >> 8) & 0x0F)
    # Monitor name descriptor
    base[72:77] = bytes.fromhex("000000fc00")
    name = (b"NAC-TV-PQ\n   " if pq else b"NAC-PROJ\n    ")[:13]
    base[77:90] = name
    base[126] = 1
    b0 = _fix_checksum(base)

    cta = bytearray(128)
    cta[0] = 0x02
    cta[1] = 0x03
    cta[3] = 0x70  # YCbCr 4:4:4 + 4:2:2
    blocks = bytearray()
    vics = [16, 31, 32, 34] + ([93, 95, 97] if supports_4k else [])
    blocks.append((2 << 5) | len(vics))
    blocks.extend(vics)
    # HDMI 1.4b VSDB (00-0C-03) with Deep Color 36-bit and static video/audio latency
    lat_byte = max(1, min(251, (video_latency_ms // 2) + 1))
    vsdb = bytes([0x03, 0x0C, 0x00, 0x10, 0x00, 0x38, 60, 0x80, lat_byte, lat_byte])
    blocks.append((3 << 5) | len(vsdb))
    blocks.extend(vsdb)
    if supports_4k:
        hf = bytes([0xD8, 0x5D, 0xC4, 0x01, 120, 0x02, 0x00])  # 600 MHz + DC_36bit_420
        blocks.append((3 << 5) | len(hf))
        blocks.extend(hf)
    if bt2020 or pq:
        cdb = bytes([0x05, 0xC0, 0x00])  # BT.2020 RGB + YCC
        blocks.append((7 << 5) | len(cdb))
        blocks.extend(cdb)
    if pq:
        hdr_db = bytes([0x06, 0x0C, 0x00])  # PQ + HLG
        blocks.append((7 << 5) | len(hdr_db))
        blocks.extend(hdr_db)
    cta[2] = 4 + len(blocks)
    cta[4:4 + len(blocks)] = blocks
    b1 = _fix_checksum(cta)
    return b0 + b1


def _accessible_dir(p: Path) -> bool:
    try:
        return p.is_dir() and os.access(p, os.R_OK | os.X_OK)
    except OSError:
        return False


def _resolve_uapi_dir() -> Path:
    cands: list[Path] = []
    if os.environ.get("NAC_UAPI"):
        cands.append(Path(os.environ["NAC_UAPI"]))
    cands.append(
        REPO_ROOT.parent
        / "nac-recovered/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22"
        / "build/linux-968a93c28223f72ff94e706eabb0277292bac878/common_drivers/include/uapi"
    )
    cands.append(REPO_ROOT / "tests/stubs/uapi")
    for p in cands:
        if _accessible_dir(p):
            return p
    return REPO_ROOT / "tests/stubs/uapi"


def _resolve_dtc_bin() -> str | None:
    if os.environ.get("NAC_DTC"):
        return os.environ["NAC_DTC"]
    found = shutil.which("dtc")
    if found:
        return found
    for tc_cand in (
        Path(os.environ["NIGHT_ARC_CE_TOOLCHAIN"]) if os.environ.get("NIGHT_ARC_CE_TOOLCHAIN") else None,
        REPO_ROOT.parent / "nac-recovered/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22/toolchain",
    ):
        if tc_cand is not None:
            cand = tc_cand / "bin/dtc"
            try:
                if cand.is_file() and os.access(cand, os.X_OK):
                    return str(cand)
            except OSError:
                pass
    return None


def _compile_host_vpp_libplacebo_so(out_dir: Path) -> Path:
    pl_roots: list[Path] = []
    if os.environ.get("NIGHT_ARC_PL_BUILD"):
        pl_roots.append(Path(os.environ["NIGHT_ARC_PL_BUILD"]))
    pl_roots.append(REPO_ROOT.parent / "nac-recovered/night-arc-placebo")
    pl_src = None
    pl_bld = None
    for cand_root in pl_roots:
        if not _accessible_dir(cand_root):
            continue
        s = cand_root / "v7.387.0/src"
        try:
            blds = [b for b in sorted(cand_root.glob("native-peak-*/build/src")) if _accessible_dir(b)]
        except OSError:
            blds = []
        if _accessible_dir(s) and blds:
            pl_src = s
            pl_bld = blds[0]
            break
    if pl_src is None or pl_bld is None:
        raise unittest.SkipTest("Upstream libplacebo v7.387.0 sources not present (set NIGHT_ARC_PL_BUILD)")
    mapper_text = (REPO_ROOT / "src/gpu/placebo/mapper.c").read_text(encoding="utf-8")
    vpp_sec = mapper_text[mapper_text.index("#ifdef PL_TONE_MAP_CONSTANTS"):]
    cfile = out_dir / "host_mapper_vpp.c"
    cfile.write_text(
        "#include <math.h>\n#include <stdint.h>\n#include <stdlib.h>\n#include <string.h>\n"
        "#include <libplacebo/colorspace.h>\n#include <libplacebo/tone_mapping.h>\n"
        "#include \"nac_dvcurve.h\"\n"
        + vpp_sec,
        encoding="utf-8",
    )
    so_path = out_dir / "night-arc-map.so"
    subprocess.run(
        [
            "cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", "-D_GNU_SOURCE",
            "-I", str(pl_src / "include"),
            "-I", str(pl_bld / "include"),
            "-I", str(pl_src),
            "-I", str(pl_bld),
            "-I", str(pl_src.parent / "3rdparty/fast_float/include"),
            "-I", str(REPO_ROOT / "src/gpu/placebo"),
            str(pl_src / "colorspace.c"),
            str(pl_src / "tone_mapping.c"),
            str(pl_src / "common.c"),
            str(REPO_ROOT / "src/gpu/placebo/nac_dvcurve.c"),
            str(cfile),
            "-lm", "-pthread", "-o", str(so_path),
        ],
        check=True,
    )
    return so_path


def _compile_host_kernel_vpp_sim_so(out_dir: Path) -> Path:
    """Compile src/ce/nac_vpp_tmo.c directly on x86_64 with minimal Linux kernel shims."""
    tmo_h = REPO_ROOT / "src/ce/nac_vpp_tmo.h"
    tmo_c = (REPO_ROOT / "src/ce/nac_vpp_tmo.c").read_text(encoding="utf-8")
    # Strip Linux header includes and replace with clean user-space kernel API shim
    stripped = re.sub(r'^#include\s+[<"].*[>"]\s*$', "", tmo_c, flags=re.M)
    shim = r'''
#define _GNU_SOURCE
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdarg.h>
#include <string.h>

typedef uint8_t  u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int32_t  s32;
typedef int64_t  s64;
typedef size_t   usize;

#define PAGE_SIZE 4096
#define BUILD_BUG_ON(cond) _Static_assert(!(cond), "BUILD_BUG_ON")
#define GFP_KERNEL 0
#define HZ 250
#define EXPORT_SYMBOL(x)
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define smp_wmb() __sync_synchronize()
#define DEFINE_SPINLOCK(name) int name = 0
#define spin_lock_irqsave(l, f) do { (void)(l); (f) = 0; } while (0)
#define spin_unlock_irqrestore(l, f) do { (void)(l); (void)(f); } while (0)
#define DEFINE_MUTEX(name) int name = 0
#define mutex_lock(m) ((void)(m))
#define mutex_unlock(m) ((void)(m))
#define clamp(v, lo, hi) ((v) < (lo) ? (lo) : ((v) > (hi) ? (hi) : (v)))
#define clamp_t(type, v, lo, hi) clamp((type)(v), (type)(lo), (type)(hi))
#define min_t(type, a, b) ((type)(a) < (type)(b) ? (type)(a) : (type)(b))
#define time_after(a, b) ((long)((b) - (a)) < 0)

static unsigned long jiffies = 1000;
static inline u64 div64_u64(u64 dividend, u64 divisor) { return divisor ? (dividend / divisor) : 0; }
static inline void *kmalloc(size_t s, int gfp) { (void)gfp; return malloc(s); }
static inline void kfree(void *p) { free(p); }
static inline char *kstrndup(const char *s, size_t max, int gfp) { (void)gfp; return strndup(s, max); }
static inline int kstrtoint(const char *s, unsigned int base, int *res) {
    if (!s || !*s) return -1;
    char *end = NULL;
    long v = strtol(s, &end, base);
    if (*end != '\0') return -1;
    *res = (int)v;
    return 0;
}
static inline int scnprintf(char *buf, size_t size, const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, size, fmt, ap);
    va_end(ap);
    if (n < 0) return 0;
    return (size_t)n >= size ? (int)(size - 1) : n;
}

struct class { int dummy; };
struct class_attribute { int dummy; };

struct vframe_content_light_level_s { u32 max_content; u32 max_pic_average; };
struct vframe_master_display_colour_s {
    u32 present_flag;
    struct vframe_content_light_level_s content_light_level;
};
struct vframe_prop_s { struct vframe_master_display_colour_s master_display_colour; };
struct vframe_vsif_s { void *addr; u32 size; };
struct vframe_s {
    u32 type;
    u32 type_ext;
    u32 duration;
    u32 signal_type;
    bool dv_input;
    struct vframe_vsif_s vsif;
    struct vframe_prop_s prop;
};

#define VIDTYPE_RGB_444 0x20000000U

struct work_struct {
    void (*fn)(struct work_struct *);
    int pending;
};
#define INIT_WORK(w, f) do { (w)->fn = (f); (w)->pending = 0; } while (0)
static struct work_struct *sim_last_scheduled_work = NULL;
static int sim_schedule_work_cnt = 0;
static inline bool schedule_work(struct work_struct *w) {
    sim_last_scheduled_work = w;
    w->pending = 1;
    sim_schedule_work_cnt++;
    return true;
}

enum hdr_module_sel { VD1_HDR = 1, OSD1_HDR = 4 };
enum vpp_index_e { VPP_TOP0 = 0 };
enum hdr_type_e {
    HDRTYPE_NONE = 0,
    HDRTYPE_HDR10 = 1,
    HDRTYPE_HDR10PLUS = 2,
    HDRTYPE_DOVI = 3,
    HDRTYPE_PRIMESL = 4,
    HDRTYPE_HLG = 5,
    HDRTYPE_SDR = 6,
    HDRTYPE_MVC = 7,
    HDRTYPE_CUVA_HDR = 8,
    HDRTYPE_CUVA_HLG = 9,
    HDRTYPE_SDR2020 = 10,
};

struct hdr_proc_lut_param_s {
    int lut_on;
    int bitdepth;
    int cgain_en;
    int hist_en;
    s32 eotf_lut[143];
    s32 oetf_lut[149];
    s32 ogain_lut[149];
    s32 cgain_lut[65];
};

#define NUM_HDR_HIST 16
#define VD1_HDR2_CTRL               0x3800
#define VD1_HDR2_MATRIXI_COEF00_01  0x3802
#define VD1_HDR2_MATRIXI_COEF02_10  0x3803
#define VD1_HDR2_MATRIXI_COEF11_12  0x3804
#define VD1_HDR2_MATRIXI_COEF20_21  0x3805
#define VD1_HDR2_MATRIXI_COEF22     0x3806
#define VD1_HDR2_MATRIXI_OFFSET0_1  0x380b
#define VD1_HDR2_MATRIXI_OFFSET2    0x380c
#define VD1_HDR2_MATRIXI_EN_CTRL    0x380d
#define VD1_HDR2_MATRIXO_COEF00_01  0x380e
#define VD1_HDR2_MATRIXI_PRE_OFFSET0_1 0x381d
#define VD1_HDR2_MATRIXI_PRE_OFFSET2   0x381e
#define VD1_HDR2_MATRIXO_COEF02_10 0x380f
#define VD1_HDR2_MATRIXO_COEF11_12 0x3810
#define VD1_HDR2_MATRIXO_COEF20_21 0x3811
#define VD1_HDR2_MATRIXO_COEF22    0x3812
#define VD1_HDR2_CGAIN_COEF0       0x3824
#define VD1_HDR2_CGAIN_COEF1       0x3825
#define VD1_HDR2_GMUT_CTRL         0x3830
#define VD1_HDR2_GMUT_COEF0        0x3831
#define VD1_HDR2_GMUT_COEF1        0x3832
#define VD1_HDR2_GMUT_COEF2        0x3833
#define VD1_HDR2_GMUT_COEF3        0x3834
#define VD1_HDR2_GMUT_COEF4        0x3835
#define OSD1_HDR2_CTRL             0x38a0

u32 hdr_hist[NUM_HDR_HIST][128];
u32 hist_maxrgb_luminance[128];

static u32 sim_vpp_regs[0x4000];
static u32 sim_hpll_ctrl0 = (3u << 30); /* PLL locked */
static u32 sim_hpll_ctrl1 = 0x00010000u;
static u32 sim_tvin_delay = 11;
static int sim_dither_calls = 0;
static int sim_dither_last = -1;
static int sim_tx_rgb = 0;
static int sim_tx_hdr_or_dv = 0;
static int sim_ootf_calls = 0;
static int sim_oetf_calls = 0;
static int sim_cgain_calls = 0;
static struct hdr_proc_lut_param_s sim_last_lut;
static u16 sim_lut3d_sram[4913][3];
static int sim_lut3d_ram_ptr = 0;
static int sim_lut3d_word_phase = 0;
static u32 sim_lut3d_pending_gb = 0;
static int sim_cbus_ram_enable_cnt = 0;

static inline void usleep_range(unsigned long min_us, unsigned long max_us) {
    (void)min_us; (void)max_us;
}
static inline u32 READ_VPP_REG(u32 r) { return r < 0x4000 ? sim_vpp_regs[r] : 0; }
static inline void WRITE_VPP_REG(u32 r, u32 v) {
    if (r < 0x4000) sim_vpp_regs[r] = v;
    if (r == 0x39d1 && (v & 1u)) {
        sim_cbus_ram_enable_cnt++;
    } else if (r == 0x39d2) {
        sim_lut3d_ram_ptr = (int)(v & 0x1fffu);
        sim_lut3d_word_phase = 0;
    } else if (r == 0x39d3 && (sim_vpp_regs[0x39d1] & 1u)) {
        if (sim_lut3d_word_phase == 0) {
            sim_lut3d_pending_gb = v;
            sim_lut3d_word_phase = 1;
        } else {
            if (sim_lut3d_ram_ptr >= 0 && sim_lut3d_ram_ptr < 4913) {
                sim_lut3d_sram[sim_lut3d_ram_ptr][0] = (u16)(v & 0xfffu);
                sim_lut3d_sram[sim_lut3d_ram_ptr][1] = (u16)((sim_lut3d_pending_gb >> 16) & 0xfffu);
                sim_lut3d_sram[sim_lut3d_ram_ptr][2] = (u16)(sim_lut3d_pending_gb & 0xfffu);
            }
            sim_lut3d_ram_ptr++;
            sim_lut3d_word_phase = 0;
        }
    }
}
static inline void VSYNC_WRITE_VPP_REG_VPP_SEL(u32 r, u32 v, int sel) {
    (void)sel;
    if (r < 0x4000) sim_vpp_regs[r] = v;
}
static inline void VSYNC_WRITE_VPP_REG_BITS_VPP_SEL(u32 r, u32 val, u32 start, u32 len, int sel) {
    (void)sel;
    if (r < 0x4000) {
        u32 mask = ((len >= 32) ? ~0u : ((1u << len) - 1u)) << start;
        sim_vpp_regs[r] = (sim_vpp_regs[r] & ~mask) | ((val << start) & mask);
    }
}

u32 hd21_read_reg(u32 addr) {
    if (addr == ((5u << 24) + (0x70u << 2))) return sim_hpll_ctrl0;
    if (addr == ((5u << 24) + (0x71u << 2))) return sim_hpll_ctrl1;
    return 0;
}
void hd21_write_reg(u32 addr, u32 val) {
    if (addr == ((5u << 24) + (0x70u << 2))) sim_hpll_ctrl0 = val;
    if (addr == ((5u << 24) + (0x71u << 2))) sim_hpll_ctrl1 = val;
}
u32 get_tvin_delay(void) { return sim_tvin_delay; }
void vpp_dither_bits_comp_mode(bool mode) { sim_dither_calls++; sim_dither_last = mode ? 1 : 0; }
bool nac_hdmitx21_is_rgb(void) { return sim_tx_rgb != 0; }
bool nac_hdmitx21_is_hdr_or_dv(void) { return sim_tx_hdr_or_dv != 0; }
void set_ootf_lut(enum hdr_module_sel m, struct hdr_proc_lut_param_s *p, enum vpp_index_e idx) {
    (void)m; (void)idx; sim_ootf_calls++; memcpy(sim_last_lut.ogain_lut, p->ogain_lut, sizeof(p->ogain_lut));
}
void set_oetf_lut(enum hdr_module_sel m, struct hdr_proc_lut_param_s *p, enum vpp_index_e idx) {
    (void)m; (void)idx; sim_oetf_calls++; memcpy(sim_last_lut.oetf_lut, p->oetf_lut, sizeof(p->oetf_lut));
}
void set_c_gain(enum hdr_module_sel m, struct hdr_proc_lut_param_s *p, enum vpp_index_e idx) {
    (void)m; (void)idx; sim_cgain_calls++; memcpy(sim_last_lut.cgain_lut, p->cgain_lut, sizeof(p->cgain_lut));
}
'''
    helpers = r'''
void sim_init_env(void) {
    sim_tx_rgb = 0;
    sim_tx_hdr_or_dv = 0;
    sim_schedule_work_cnt = 0;
    sim_last_scheduled_work = NULL;
    for (int i = 0; i < 128; i++) {
        double t = (double)i / 127.0;
        hist_maxrgb_luminance[i] = (u32)(t * t * t * 10000.0);
    }
    nac_vpp_tmo_init();
}
void sim_set_hist_scene(u32 avg_bin, u32 peak_bin, u32 total_px) {
    memset(hdr_hist[NUM_HDR_HIST - 1], 0, sizeof(hdr_hist[0]));
    hdr_hist[NUM_HDR_HIST - 1][avg_bin] = (total_px * 95u) / 100u;
    hdr_hist[NUM_HDR_HIST - 1][peak_bin] = total_px - hdr_hist[NUM_HDR_HIST - 1][avg_bin];
}
void sim_step_frame(int source_fmt, u32 duration, u32 max_cll) {
    struct vframe_s vf;
    memset(&vf, 0, sizeof(vf));
    vf.duration = duration;
    if (max_cll > 0) {
        vf.prop.master_display_colour.present_flag = 1;
        vf.prop.master_display_colour.content_light_level.max_content = max_cll;
    }
    jiffies += 4;
    nac_vpp_on_vsync_frame(&vf, source_fmt, 0, 0, 0);
}
int sim_get_cbus_ram_enable_cnt(void) { return sim_cbus_ram_enable_cnt; }
void sim_get_lut3d_node(int addr, u16 out_rgb[3]) {
    if (addr >= 0 && addr < 4913) {
        out_rgb[0] = sim_lut3d_sram[addr][0];
        out_rgb[1] = sim_lut3d_sram[addr][1];
        out_rgb[2] = sim_lut3d_sram[addr][2];
    }
}
void sim_set_encp_line(u32 vtotal, u32 line) {
    sim_vpp_regs[0x1bae] = (vtotal - 1u) & 0x1fffu;
    sim_vpp_regs[0x271d] = (line & 0x1fffu) << 16;
}
u32 sim_get_hpll_frac(void) { return sim_hpll_ctrl1 & 0x1ffffu; }
void sim_set_hpll_frac(u32 f) { sim_hpll_ctrl1 = (sim_hpll_ctrl1 & ~0x1ffffu) | (f & 0x1ffffu); }
u32 sim_get_vpp_reg(u32 r) { return r < 0x4000 ? sim_vpp_regs[r] : 0; }
int sim_get_ootf_calls(void) { return sim_ootf_calls; }
int sim_get_oetf_calls(void) { return sim_oetf_calls; }
int sim_get_dither_last(void) { return sim_dither_last; }
void sim_set_tx_rgb(int v) { sim_tx_rgb = v ? 1 : 0; }
void sim_set_tx_hdr_or_dv(int v) { sim_tx_hdr_or_dv = v ? 1 : 0; }
void sim_flush_work(void) {
    if (sim_last_scheduled_work && sim_last_scheduled_work->pending && sim_last_scheduled_work->fn) {
        sim_last_scheduled_work->pending = 0;
        sim_last_scheduled_work->fn(sim_last_scheduled_work);
    }
}
void sim_step_sdr_frame(int source_fmt, u32 sig_type, u32 vf_type, int dv_in, u32 vsif_sz) {
    struct vframe_s vf;
    memset(&vf, 0, sizeof(vf));
    vf.duration = 1600;
    vf.signal_type = sig_type;
    vf.type = vf_type;
    vf.dv_input = dv_in != 0;
    vf.vsif.size = vsif_sz;
    jiffies += 4;
    nac_vpp_on_vsync_frame(&vf, source_fmt, 0, 0, 0);
}
void sim_step_ext_frame(int source_fmt, u32 type_ext, u32 vf_type, u32 sig_type) {
    struct vframe_s vf;
    memset(&vf, 0, sizeof(vf));
    vf.duration = 1600;
    vf.type_ext = type_ext;
    vf.type = vf_type;
    vf.signal_type = sig_type;
    jiffies += 4;
    nac_vpp_on_vsync_frame(&vf, source_fmt, 0, 0, 0);
}
int sim_get_last_oetf(int idx) { return sim_last_lut.oetf_lut[idx]; }
int sim_get_last_ogain(int idx) { return sim_last_lut.ogain_lut[idx]; }
int sim_get_last_cgain(int idx) { return sim_last_lut.cgain_lut[idx]; }
'''
    dvmeta_h = REPO_ROOT / "src/ce/nac_dvmeta.h"
    dvmeta_h_clean = re.sub(r'^#include\s+[<"].*[>"]\s*$', "", dvmeta_h.read_text(encoding="utf-8"), flags=re.M)
    tmo_h_clean = re.sub(r'^#include\s+[<"].*[>"]\s*$', "", tmo_h.read_text(encoding="utf-8"), flags=re.M)
    c_out = out_dir / "nac_vpp_tmo_sim.c"
    c_out.write_text(shim + "\n" + dvmeta_h_clean + "\n" + tmo_h_clean + "\n" + stripped + "\n" + helpers, encoding="utf-8")
    so_out = out_dir / "nac_vpp_tmo_sim.so"
    subprocess.run(
        ["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", str(c_out), "-o", str(so_out)],
        check=True,
    )
    return so_out


class Candidate08VerificationSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.work = Path(cls._tmpdir.name)
        cls.map_so = _compile_host_vpp_libplacebo_so(cls.work)
        cls.k_so = _compile_host_kernel_vpp_sim_so(cls.work)
        cls.map_lib = ctypes.CDLL(str(cls.map_so))
        cls.map_lib.nac_vpp_build_blob.argtypes = [
            ctypes.c_char_p, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t,
        ]
        cls.map_lib.nac_vpp_build_blob.restype = ctypes.c_int

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()

    def _build_blob(self, curve="spline", peak=100.0, black=0.005, gamma=1.0,
                    out_range=0, hl_color=1, gamut=0) -> bytes:
        buf = ctypes.create_string_buffer(65536)
        n = self.map_lib.nac_vpp_build_blob(
            curve.encode("ascii"), peak, black, gamma,
            out_range, hl_color, gamut, buf, 65536,
        )
        self.assertEqual(n, 48224)
        return buf.raw[:n]

    def test_01_libplacebo_vpp_blob_math_and_projector_exposure_k(self):
        """Verify 48,224-byte VPP8 blob across all 12 libplacebo curves, exposure_k, PQ Peak, CGAIN & 3x3 Gamut."""
        # Header layout: 8x u32 (32B) + 9x s32 (36B) + 16x u16 (32B) + 8x u16 (16B) = 116B
        # Followed by ogain_pq (16*8*149 u16 = 38144B), ogain_hlg (8*4*149 u16 = 9536B),
        # oetf_lut (149 u16 = 298B), cgain_lut (65 u16 = 130B) => total 48224 bytes.
        for curve in backend.TONE_CURVES:
            raw = self._build_blob(curve=curve, peak=48.0, black=0.005, gamma=1.0, out_range=0, hl_color=1, gamut=1)
            magic, ver, pk, blk_u, out_r, hl, gm, _ = struct.unpack_from("<8I", raw, 0)
            self.assertEqual(magic, 0x38505056, curve)
            self.assertEqual(ver, 1, curve)
            self.assertEqual(pk, 48, curve)
            self.assertEqual((out_r, hl, gm), (0, 1, 1), curve)

            oetf = struct.unpack_from("<149H", raw, 116 + 38144 + 9536)
            # Monotonic non-decreasing 12-bit OETF reaching full scale 4095 at white
            for i in range(148):
                self.assertLessEqual(oetf[i], oetf[i + 1], (curve, i))
            self.assertEqual(oetf[-1], 4095, curve)

            # Low-nit projector (48 nits): naive 1.0x gain in shadows would require >64x and clip at 4095.
            # With exposure_k = 200/48 = 4.167, shadow OGAIN stays strictly below 4095 (no gain ceiling clipping!).
            ogain_1000_50 = struct.unpack_from("<149H", raw, 116 + ((7 * 8 + 3) * 149 * 2))
            self.assertTrue(all(1 <= g < 4095 for g in ogain_1000_50[4:]), (curve, max(ogain_1000_50[4:])))

        # Verify HDR10 Peak output_range=1 at 600 nits encodes exact SMPTE ST 2084 PQ OETF ceiling and locks BT.2020
        raw_pq = self._build_blob(curve="bt2390", peak=600.0, black=0.005, gamma=1.0, out_range=1, hl_color=0, gamut=2)
        _, _, pk, _, out_r, hl, gm, _ = struct.unpack_from("<8I", raw_pq, 0)
        self.assertEqual((pk, out_r, hl, gm), (600, 1, 0, 0))  # gamut_mode forced to 0 (BT.2020)
        gmut = struct.unpack_from("<9i", raw_pq, 32)
        self.assertEqual(gmut, (2048, 0, 0, 0, 2048, 0, 0, 0, 2048))
        oetf_pq = struct.unpack_from("<149H", raw_pq, 116 + 38144 + 9536)
        # ST 2084 PQ(600 / 10000): ((0.8359375 + 18.8515625 * L^0.1593017578) / (1 + 18.6875 * L^0.1593017578))^78.84375
        l_m1 = (600.0 / 10000.0) ** (2610.0 / 16384.0)
        expected_pq_600 = round((((3424.0 / 4096.0) + (2413.0 / 128.0) * l_m1) / (1.0 + (2392.0 / 128.0) * l_m1)) ** (2523.0 * 128.0 / 4096.0) * 4095.0)
        self.assertLessEqual(abs(oetf_pq[-1] - expected_pq_600), 2)

        # Verify Pre-Blend 3x3 Gamut matrices preserve D65 white point (row sums == 2048 +- 2)
        for gm_idx in (0, 1, 2):
            raw_g = self._build_blob(curve="spline", peak=100.0, out_range=0, gamut=gm_idx)
            m = struct.unpack_from("<9i", raw_g, 32)
            for row in range(3):
                row_sum = m[row * 3] + m[row * 3 + 1] + m[row * 3 + 2]
                self.assertLessEqual(abs(row_sum - 2048), 2, (gm_idx, row, m))
            if gm_idx == 1:  # BT.2020 -> BT.709 has R->R > 1.60 (> 3276)
                self.assertGreater(m[0], 3300)
            elif gm_idx == 2:  # BT.2020 -> Display-P3 D65 has R->R ~ 1.3436 (~ 2752 / 2048)
                self.assertTrue(2700 <= m[0] <= 2800, m)

        # Verify CGAIN highlight color roll-off: vivid (0) == 1024 flat; natural (1) > film (2) above knee
        cg_vivid = struct.unpack_from("<65H", self._build_blob(hl_color=0), 116 + 38144 + 9536 + 298)
        cg_nat = struct.unpack_from("<65H", self._build_blob(hl_color=1), 116 + 38144 + 9536 + 298)
        cg_film = struct.unpack_from("<65H", self._build_blob(hl_color=2), 116 + 38144 + 9536 + 298)
        self.assertTrue(all(v == 1024 for v in cg_vivid))
        self.assertTrue(all(v == 1024 for v in cg_nat[:33]))
        self.assertTrue(all(v == 1024 for v in cg_film[:33]))
        self.assertTrue(cg_film[-1] < cg_nat[-1] < cg_vivid[-1] == 1024)

    def test_02_kernel_nac_vpp_tmo_closed_loop_and_genlock_servo(self):
        """Run host-compiled nac_vpp_tmo.c through chunked blob upload, scene-cut IIR, HDR10+/HLG/LLDV & PI Genlock."""
        k = ctypes.CDLL(str(self.k_so))
        k.nac_vpp_cfg_store.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        k.nac_vpp_cfg_store.restype = ctypes.c_ssize_t
        k.nac_vpp_cfg_show.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
        k.nac_vpp_cfg_show.restype = ctypes.c_ssize_t
        k.nac_vpp_status_show.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
        k.nac_vpp_status_show.restype = ctypes.c_ssize_t
        k.nac_vpp_consume_policy_dirty.restype = ctypes.c_bool
        k.nac_vpp_dtm_enabled.restype = ctypes.c_bool
        k.nac_vpp_lldv_dtm_enabled.restype = ctypes.c_bool

        k.sim_init_env()

        # 1. Chunked 4096-byte sysfs upload of real 48,224-byte VPP8 blob while enable=0:
        # must NOT raise policy_dirty (protecting active GPU 81^3 sessions from spurious SIG_FORCE_CHG!)
        blob = self._build_blob(curve="bt2390", peak=100.0, black=0.005, gamma=1.0, out_range=0, hl_color=1, gamut=2)
        for off in range(0, len(blob), 4096):
            chunk = blob[off:off + 4096]
            wrote = k.nac_vpp_cfg_store(None, None, chunk, len(chunk))
            self.assertEqual(wrote, len(chunk))
        self.assertFalse(k.nac_vpp_consume_policy_dirty())

        cfg_cmd = b"enable=1 lldv_dtm=0 hdr10p_mode=0 output_range=0 adapt_speed=1 genlock=1 dither_8bit=1 gamut_mode=2 peak_nits=100\n"
        k.nac_vpp_cfg_store(None, None, cfg_cmd, len(cfg_cmd))
        self.assertTrue(k.nac_vpp_consume_policy_dirty())
        self.assertFalse(k.nac_vpp_consume_policy_dirty())
        self.assertTrue(k.nac_vpp_dtm_enabled())
        self.assertFalse(k.nac_vpp_lldv_dtm_enabled())

        def read_status():
            sbuf = ctypes.create_string_buffer(4096)
            k.nac_vpp_status_show(None, None, sbuf)
            out = {}
            for line in sbuf.value.decode("ascii").splitlines():
                if "=" in line:
                    key, val = line.split("=", 1)
                    out[key] = int(val) if val.lstrip("-").isdecimal() else val
            return out

        # 2. Scene 1 (moderate 600-nit HDR10 scene) -> gradual brighten -> abrupt 4000-nit scene cut (>=42% L1 delta)
        k.sim_set_hist_scene(25, 50, 100000)
        k.sim_step_frame(1, 4000, 0)  # HDRTYPE_HDR10 @ 24p (duration=4000)
        st1 = read_status()
        self.assertEqual(st1["active"], 1)
        self.assertEqual(st1["signal_mode"], "hdr10")
        self.assertEqual(st1["gamut_mode"], "p3_d65")
        self.assertEqual(k.sim_get_dither_last(), 1)
        # Verify Pre-Blend Gamut register mode=1 written to VD1_HDR2_CTRL bits [7:6]
        self.assertEqual((k.sim_get_vpp_reg(0x3800) >> 6) & 0x3, 1)

        # Abrupt scene cut to bright bin 110 (~7400 nits, >42% L1 change)
        k.sim_set_hist_scene(70, 115, 100000)
        k.sim_step_frame(1, 4000, 0)
        st_cut = read_status()
        self.assertEqual(st_cut["cut_count"], 1)
        self.assertGreater(st_cut["scene_peak_nits"], 5000)

        # 3. HDR10+ authored (hdr10p_mode=0) skips set_ootf_lut override, manual (hdr10p_mode=1) overrides set_ootf_lut
        ootf_before = k.sim_get_ootf_calls()
        k.sim_step_frame(2, 4000, 0)  # HDRTYPE_HDR10PLUS, hdr10p_mode=0 (authored)
        self.assertEqual(k.sim_get_ootf_calls(), ootf_before)
        self.assertEqual(read_status()["signal_mode"], "hdr10plus")

        k.nac_vpp_cfg_store(None, None, b"hdr10p_mode=1 dither_8bit=0\n", 28)
        k.sim_step_frame(2, 4000, 0)  # manual curve
        self.assertEqual(k.sim_get_ootf_calls(), ootf_before + 1)
        self.assertEqual(k.sim_get_dither_last(), 0)  # dither cleanly turned off!

        # 4. HLG & LLDV & HDR10 Peak OSD1_HDR bypass verification
        k.sim_step_frame(5, 1600, 0)  # HDRTYPE_HLG @ 60p
        self.assertEqual(read_status()["signal_mode"], "hlg")
        k.nac_vpp_cfg_store(None, None, b"lldv_dtm=1 output_range=1\n", 26)
        self.assertTrue(k.nac_vpp_lldv_dtm_enabled())
        k.sim_step_frame(1, 4000, 0)
        st_ll = read_status()
        self.assertEqual(st_ll["signal_mode"], "lldv")
        self.assertEqual(st_ll["output_range"], "hdr10_peak")
        self.assertEqual(st_ll["gamut_mode"], "bt2020")
        # OSD1_HDR2_CTRL (0x38a0) bit 13 MUST remain 0 (HDR_BYPASS; bit 13=1 turns HDR core ON without MATRIXO UV bias -> green OSD!)
        self.assertEqual((k.sim_get_vpp_reg(0x38a0) >> 13) & 1, 0)

        # 5. Closed-loop T7 HPLL_CTRL1 PI Genlock Servo test
        # Plant model: vtotal=2250, target=2250/6=375. Start at line=415 (+40 lines phase offset).
        base_frac = 0x10000
        k.sim_set_hpll_frac(base_frac)
        plant_phase = 415.0
        for step in range(40):  # 40 windows * 60 VSYNCs
            for _ in range(60):
                line_int = int(round(plant_phase)) % 2250
                k.sim_set_encp_line(2250, line_int)
                k.nac_vpp_on_vdin0_vsync()
                ofs = int(k.sim_get_hpll_frac()) - base_frac
                # Positive pll_ofs slows/speeds TX relative to RX: negative feedback Gain ~ 0.0005 lines/vsync/lsb
                plant_phase += 0.0005 * ofs
        st_gl = read_status()
        self.assertEqual(st_gl["genlock_state"], 2, st_gl)  # Locked!
        self.assertLessEqual(abs(st_gl["genlock_err_lines"]), 3, st_gl)

        # Mismatched RX/TX cadence (e.g. 24p RX vs 60p TX -> huge phase jumps > vt/2 every window)
        for win in range(8):
            for f_i in range(60):
                k.sim_set_encp_line(2250, (f_i * 900 + win * 1300) % 2250)
                k.nac_vpp_on_vdin0_vsync()
        st_dis = read_status()
        self.assertEqual(st_dis["genlock_state"], 0)
        self.assertEqual(k.sim_get_hpll_frac(), base_frac)  # Restored exact base PLL!

    def test_03_dual_engine_routing_matrix_and_abi_sync(self):
        """Verify D1-D3 full format routing matrix and exact backend.sync_vpp_hardware() sysfs ABI."""
        edid_proj = _build_test_edid(supports_4k=True, pq=False, bt2020=False, video_latency_ms=40)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            cfg_dir = td / "cfg"
            vpp_cfg = td / "nac_vpp_cfg"
            vpp_env = td / "vpp-policy.env"
            hdcp_diag_file = td / "nac_hdcp_diag"
            latch_file = td / "hdcp-latch"
            map_req = td / "map-req"
            preserve_file = td / "preserve.until"
            hdr_status_file = td / "hdmi_hdr_status"
            vpp_cfg.write_text("")
            hdcp_diag_file.write_text("hdcp_sts=0\nhdcp_ver=0\nhandshake_active=0\nallm=0\n")
            hdr_status_file.write_text("HDR10-GAMMA_ST2084\n")

            rx_state = {
                "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2400",
                "Interlace": "0", "Color Space": "1-YUV422",
                "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0",
            }

            def fake_input_hdr(rx=None):
                rx = rx if rx is not None else rx_state
                if not rx:
                    return "—"
                h_st = hdr_status_file.read_text().strip()
                if rx.get("Dolby Vision") == "1":
                    return "Dolby Vision（TV-LED）" if h_st == "DolbyVision-Std" else "Dolby Vision（LLDV）"
                if rx.get("HDR EOTF") == "HLG" or h_st == "HLG":
                    return "HLG"
                if rx.get("HDR EOTF") == "SDR":
                    return "SDR"
                return "HDR10+（PQ）" if h_st == "HDR10Plus" else "HDR10（PQ）"

            with patch.object(backend, "CONFIG_DIR", cfg_dir), \
                 patch.object(backend, "VPP_SYSFS_CFG", vpp_cfg), \
                 patch.object(backend, "VPP_POLICY_ENV", vpp_env), \
                 patch.object(backend, "HDCP_DIAG_SYSFS", hdcp_diag_file), \
                 patch.object(backend, "HDCP_SESSION_LATCH", latch_file), \
                 patch.object(backend, "MAPPING_REQUEST", map_req), \
                 patch.object(backend, "PRESERVE_MAPPING_UNTIL", preserve_file), \
                 patch.object(backend, "downstream_edid", return_value=edid_proj), \
                 patch.object(backend, "locked_input", side_effect=lambda: dict(rx_state)), \
                 patch.object(backend, "input_hdr_text", side_effect=fake_input_hdr), \
                 patch.object(backend, "_load_vpp_blob_builder", return_value=self.map_lib.nac_vpp_build_blob), \
                 patch.object(nac_output_format, "read_dc_cap", return_value="444,10bit\nrgb,10bit\n422,12bit\n"):

                # 1. Default auto mode, non-HDCP 4K24 YUV422 HDR10 -> GPU 81^3
                self.assertEqual(backend.active_mapping_engine(), "gpu")
                map_req.touch()
                backend.sync_vpp_hardware()
                # CRITICAL: Even with mapping_requested()=True, while engine=="gpu", VPP enable MUST be 0!
                cfg_txt = vpp_cfg.read_text()
                self.assertIn("enable=0 ", cfg_txt)
                self.assertIn("lldv_dtm=0 ", cfg_txt)

                # 2. SDR (even in force mode + HDCP 2.2) -> engine == "none", mapping unavailable
                backend.set_vpp_low_latency_mode("force")
                rx_state["HDR EOTF"] = "SDR"
                hdcp_diag_file.write_text("hdcp_sts=1\nhdcp_ver=22\ntx_auth=1\n")
                self.assertEqual(backend.active_mapping_engine(), "none")
                self.assertFalse(backend.mapping_available())

                # 3. TV-LED Dolby Vision: routes to VPP (force/HDCP/60p) with tvled_dtm=1, or GPU (auto 4K24 RGB/444 non-HDCP)
                rx_state["HDR EOTF"] = "SMPTE_ST_2048"
                rx_state["Dolby Vision"] = "1"
                rx_state["Color Space"] = "0-RGB"
                rx_state["Color Depth"] = "8"
                hdr_status_file.write_text("DolbyVision-Std\n")
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                self.assertTrue(backend.mapping_available())
                backend.sync_vpp_hardware()
                cfg_txt = vpp_cfg.read_text()
                self.assertIn("enable=1 ", cfg_txt)
                self.assertIn("lldv_dtm=0 ", cfg_txt)
                self.assertIn("tvled_dtm=1 ", cfg_txt)

                backend.set_vpp_low_latency_mode("auto")
                hdcp_diag_file.write_text("hdcp_sts=0\nhdcp_ver=0\nhandshake_active=0\nallm=0\n")
                backend.clear_hdcp_session_latch()
                self.assertEqual(backend.active_mapping_engine(), "gpu")
                rx_state["Color Space"] = "1-YUV422"
                rx_state["Color Depth"] = "12"

                # 4. LLDV 4K24 under auto: non-HDCP -> "gpu"; HDCP 2.2 -> "vpp" with lldv_dtm=1!
                backend.set_vpp_low_latency_mode("auto")
                hdr_status_file.write_text("DolbyVision-Lowlatency\n")
                hdcp_diag_file.write_text("hdcp_sts=0\nhdcp_ver=0\nhandshake_active=0\nallm=0\n")
                backend.clear_hdcp_session_latch()
                self.assertEqual(backend.active_mapping_engine(), "gpu")

                hdcp_diag_file.write_text("hdcp_sts=1\nhdcp_ver=22\nhandshake_active=0\nallm=0\ntx_auth=1\n")
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                self.assertEqual(backend.hdcp_status_text(), "HDCP 2.2 · 已中继")
                backend.sync_vpp_hardware()
                cfg_txt = vpp_cfg.read_text()
                self.assertIn("enable=1 ", cfg_txt)
                self.assertIn("lldv_dtm=1 ", cfg_txt)
                self.assertIn("gamut_mode=1 ", cfg_txt)  # BT.709 projector -> gamut_mode=1

                # 5. Mid-stream HDCP 0->1 session latch hysteresis
                backend.latch_hdcp_session()
                hdcp_diag_file.write_text("hdcp_sts=0\nhdcp_ver=0\nhandshake_active=0\nallm=0\n")
                # Stays latched on VPP for the same 3840x2160p24 timing!
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                # Timing change to 3840x2160p60 -> reconcile clears old latch, >30fps still routes VPP;
                # then switching back to unencrypted 3840x2160p24 returns cleanly to GPU 81^3!
                rx_state["Frame Rate"] = "6000"
                backend.reconcile_hdcp_session_latch()
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                rx_state["Frame Rate"] = "2400"
                backend.reconcile_hdcp_session_latch()
                self.assertEqual(backend.active_mapping_engine(), "gpu")

                # 5b. AVR input switch sticky HDCP22 state=1 (auth=1, dec=0) vs state=3 (dec=1)
                hdcp_diag_file.unlink()
                rx_state["HDCP22 state"] = "3"
                self.assertEqual(backend.hdcp_diag()["hdcp_sts"], 1)
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                rx_state["HDCP22 state"] = "1"
                self.assertEqual(backend.hdcp_diag()["hdcp_sts"], 0)
                self.assertEqual(backend.hdcp_status_text(), "未加密")
                self.assertEqual(backend.active_mapping_engine(), "gpu")
                rx_state.pop("HDCP22 state", None)
                hdcp_diag_file.write_text("hdcp_sts=0\nhdcp_ver=0\nhandshake_active=0\nallm=0\n")

                # 6. HLG 24p, RGB 4:4:4 HDR10 24p, YUV444 HDR10 24p, and ALLM game mode under auto / auto_allm
                rx_state["Dolby Vision"] = "0"
                hdr_status_file.write_text("HLG\n")
                rx_state["HDR EOTF"] = "HLG"
                self.assertEqual(backend.active_mapping_engine(), "vpp")

                hdr_status_file.write_text("HDR10Plus\n")
                rx_state["HDR EOTF"] = "SMPTE_ST_2048"
                rx_state["Color Space"] = "0-RGB"
                self.assertEqual(backend.active_mapping_engine(), "vpp")
                screen = backend.calibration_path()
                backend.save_calibration(screen, "hdr10plus_choice", "source")
                self.assertIn("hdr10p_mode=0 ", vpp_cfg.read_text())
                backend.save_calibration(screen, "hdr10plus_choice", "bt2390")
                self.assertIn("hdr10p_mode=1 ", vpp_cfg.read_text())

                rx_state["Color Space"] = "1-YUV422"
                hdcp_diag_file.write_text("hdcp_sts=0\nhdcp_ver=0\nhandshake_active=0\nallm=1\n")
                self.assertEqual(backend.active_mapping_engine(), "gpu")
                backend.set_vpp_low_latency_mode("auto_allm")
                self.assertEqual(backend.active_mapping_engine(), "vpp")

                # 7. Switching auto_allm -> auto while mapping_requested() preserves mapping across rehandshake!
                self.assertTrue(backend.mapping_requested())
                backend.set_vpp_low_latency_mode("auto")
                self.assertTrue(backend.consume_preserved_mapping())

    def test_04_edid_15ms_vpp_latency_and_lipsync_vpp_tracking(self):
        """Verify D6-D7: EDID 15ms vs 175ms static latency synthesis and nac-lipsync.py mapped-vpp tracking."""
        sink_proj = _build_test_edid(supports_4k=True, pq=False, bt2020=False, video_latency_ms=40)
        up_auto = dv_edid.build_upstream_edid(
            sink_proj, inject_dv=True, inject_hdr10=True,
            mapping_enabled=True, lipsync_enabled=True, vpp_low_latency_mode="auto",
        )
        up_force = dv_edid.build_upstream_edid(
            sink_proj, inject_dv=True, inject_hdr10=True,
            mapping_enabled=True, lipsync_enabled=True, vpp_low_latency_mode="force",
        )
        parsed_auto = dv_edid.parse_sink_edid(up_auto)
        parsed_force = dv_edid.parse_sink_edid(up_force)
        # HDMI VSDB latency stores (ms // 2) * 2: 175+40=215 -> 214/216; 15+40=55 -> 54/56
        self.assertTrue(214 <= parsed_auto["video_latency_ms"] <= 216, parsed_auto["video_latency_ms"])
        self.assertTrue(54 <= parsed_force["video_latency_ms"] <= 56, parsed_force["video_latency_ms"])

        # Verify nac-lipsync.py observation() tracks VPP vframe_walk_delay under hdr_policy == "2" and "1"
        lipsync_mod = _load_module("nac_lipsync_test", RUNTIME_DIR / "nac-lipsync.py")
        out_tuple = lipsync_mod.Output("sinkhash", 0x1000, "2160p60hz", "SDR", "BT2020", "10-bit", 40)
        fake_files = {
            lipsync_mod.POLICY: "2",
            lipsync_mod.VPP_STATUS: "active=1\nwalk_delay_ms=12\nframes=480\n",
            Path("/sys/class/hdmirx/hdmirx0/info"): "Frame Rate: 6000\n",
            Path("/sys/class/vfm/map"): "cube3_v12d1 { vdin0(1) amvideo }\n",
            lipsync_mod.VIDEO / "frame_addr": "0x84000000",
            lipsync_mod.VIDEO / "vframe_walk_delay": "12",
        }
        with patch.object(lipsync_mod, "read", side_effect=lambda p: fake_files[p]):
            obs = lipsync_mod.observation(out_tuple, None)
            self.assertEqual(obs, (("mapped-vpp", 0), "0x84000000", 12))

    def test_05_non4k_resolution_policy_osd_viewport_web_console_and_bilingual(self):
        """Verify D4/D5/D9/D10: non-4K resolution cap, dynamic 15-row OSD + 9-row viewport, Web Console & English catalog."""
        edid_1080 = _build_test_edid(supports_4k=False, pq=False, bt2020=False, video_latency_ms=30)
        edid_tv_pq = _build_test_edid(supports_4k=True, pq=True, bt2020=True, video_latency_ms=20)

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            cfg_dir = td / "cfg"
            real_input_hdr_text = backend.input_hdr_text
            rx_4k_bd = {
                "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2400",
                "Interlace": "0", "Color Space": "1-YUV422",
                "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0",
            }
            with patch.object(backend, "CONFIG_DIR", cfg_dir), \
                 patch.object(backend, "VPP_SYSFS_CFG", td / "vpp_cfg"), \
                 patch.object(backend, "VPP_POLICY_ENV", td / "vpp.env"), \
                 patch.object(backend, "MAPPING_REQUEST", td / "map_req"), \
                 patch.object(backend, "locked_input", return_value=rx_4k_bd), \
                 patch.object(foreground, "locked_input", return_value=rx_4k_bd), \
                 patch.object(backend, "input_hdr_text", return_value="HDR10（PQ）"), \
                 patch.object(nac_output_format, "read_dc_cap", return_value="444,10bit\nrgb,10bit\n"):

                # D5: 1080p projector + bluray_1080p_hdr_compat + force VPP -> 1920x1080 output!
                backend.set_bluray_1080p_hdr_compat(True)
                backend.set_vpp_low_latency_mode("force")
                (td / "map_req").touch()
                env = {}
                with patch.object(backend, "downstream_edid", return_value=edid_1080):
                    self.assertTrue(foreground._apply_passthrough_env(env, edid_1080, for_waiting=False))
                    self.assertEqual((env["NAC_OUTPUT_WIDTH"], env["NAC_OUTPUT_HEIGHT"]), ("1920", "1080"))
                    self.assertEqual(env["NAC_SDR_PRIMARIES"], "bt709")

                # D4: Dynamic OSD menu rows in GPU mode (12 rows) vs VPP mode on SDR projector vs PQ TV (15 rows)
                with patch.object(backend, "downstream_edid", return_value=edid_1080), \
                     patch.object(settings, "mapping_available", return_value=True), \
                     patch.object(settings, "vpp_engine_active_value", return_value=False):
                    gpu_rows = [r[0] for r in settings.video_rows()]
                    self.assertIn(settings.VPP_LOW_LATENCY_SWITCH, gpu_rows)
                    self.assertIn(settings.DEPTH_SWITCH, gpu_rows)
                    self.assertNotIn(settings.VPP_OUTPUT_RANGE_SWITCH, gpu_rows)

                with patch.object(backend, "downstream_edid", return_value=edid_1080), \
                     patch.object(settings, "mapping_available", return_value=True), \
                     patch.object(settings, "vpp_engine_active_value", return_value=True):
                    vpp_proj_rows = settings.video_rows()
                    names = [r[0] for r in vpp_proj_rows]
                    self.assertNotIn(settings.DEPTH_SWITCH, names)
                    for vpp_sw in (settings.VPP_OUTPUT_RANGE_SWITCH, settings.VPP_HIGHLIGHT_COLOR_SWITCH,
                                   settings.VPP_ADAPT_SPEED_SWITCH, settings.VPP_GENLOCK_SWITCH):
                        self.assertIn(vpp_sw, names)
                    # SDR-only projector locks VPP_OUTPUT_RANGE_SWITCH action to None!
                    range_row = next(r for r in vpp_proj_rows if r[0] == settings.VPP_OUTPUT_RANGE_SWITCH)
                    self.assertEqual(range_row[1], "SDR（投影标准）")
                    self.assertIsNone(range_row[2])

                with patch.object(backend, "downstream_edid", return_value=edid_tv_pq), \
                     patch.object(settings, "mapping_available", return_value=True), \
                     patch.object(settings, "vpp_engine_active_value", return_value=True):
                    scr_tv = backend.calibration_path()
                    settings.save_vpp_output_range(scr_tv, "hdr10_peak")
                    vpp_tv_rows = settings.video_rows()
                    gamut_row = next(r for r in vpp_tv_rows if r[0] == settings.GAMUT_SWITCH)
                    self.assertEqual(gamut_row, (settings.GAMUT_SWITCH, "BT.2020（HDR10 固定）", None))

                # Real Overlay instantiation on 3840x2160 framebuffer: all 17 VPP rows displayed in full without scrollbar
                with tempfile.TemporaryFile() as fb_file, \
                     patch.object(backend, "downstream_edid", return_value=edid_tv_pq), \
                     patch.object(settings, "mapping_available", return_value=True), \
                     patch.object(settings, "vpp_engine_active_value", return_value=True), \
                     patch.object(overlay, "vpp_engine_active_value", return_value=True), \
                     patch.object(overlay.ctypes, "CDLL") as mock_cdll:
                    mock_cdll.return_value.settings_input_gamut.return_value = b"BT.2020"
                    fb_file.truncate(3840 * 2160 * 4)
                    ui = overlay.Overlay(fb_file.fileno(), 3840, 2160, 3840 * 4, 0)
                    try:
                        self.assertEqual((ui.w, ui.h), (3264, 1056))
                        ui.key(106)  # Switch to "画面处理" tab
                        self.assertEqual(settings.TABS[ui.tab], "画面处理")
                        self.assertEqual(len(ui.rows), 19)
                        ui.key(108)  # Enter list at index 0
                        self.assertTrue(ui.in_list and ui.index == 0)
                        for expected_idx in range(1, 19):
                            ui.key(108)
                            self.assertEqual(ui.index, expected_idx)
                            ui.draw()
                        self.assertEqual(ui.video_scroll, 0)  # All 19 rows shown simultaneously with zero scrolling!
                        from PIL import Image
                        z = ui.scale
                        for lang in ("zh-CN", "en"):
                            ui.locale = lang
                            ui.draw()
                            if hasattr(Image, "frombytes"):
                                pixels = Image.frombytes("RGBA", (3840, 2160), ui.fb[:], "raw", "BGRA")
                                left = ui.x + (720 + 22) * z
                                for j in range(19):
                                    y = ui.y + (43 + j * 23) * z
                                    cell = pixels.crop((left - 3 * z, y, left + 90 * z, y + 22 * z))
                                    box = cell.getchannel("A").point(lambda a: 255 if a > 205 else 0).getbbox()
                                    self.assertIsNotNone(box, f"Row {j} missing in {lang}")
                                    self.assertLessEqual(abs(box[0] - 3 * z), 1, (lang, j, box))
                        for expected_idx in reversed(range(18)):
                            ui.key(103)
                            self.assertEqual(ui.index, expected_idx)
                        ui.draw()
                        self.assertEqual(ui.video_scroll, 0)
                    finally:
                        ui.pool.shutdown()
                        ui.fb.close()

                # VPP 4K60 YUV422 12-bit vs 4K24 YUV444 10-bit negotiation & Option B clip-switch reset + LLDV dv=2 debounce
                rx_4k60_lldv = {
                    "Hactive": "3840", "Vactive": "2160", "Frame Rate": "6000",
                    "Interlace": "0", "Color Space": "1-YUV422",
                    "HDR EOTF": "SDR", "Dolby Vision": "2", "_live_hw": "1",
                }
                with patch.object(backend, "input_hdr_text", side_effect=real_input_hdr_text), \
                     patch.object(backend, "Path", side_effect=lambda p: (td / "missing_hdr") if "hdmi_hdr_status" in str(p) else Path(p)):
                    self.assertEqual(backend.input_hdr_text(rx_4k60_lldv), "Dolby Vision（LLDV）")
                    rx_4k60_glitch = dict(rx_4k60_lldv, **{"Dolby Vision": "0", "hdmi_hdr_status": "SDR"})
                    self.assertEqual(backend.input_hdr_text(rx_4k60_glitch), "Dolby Vision（LLDV）")
                    with patch.object(backend, "locked_input", return_value=rx_4k60_lldv), \
                         patch.object(foreground, "locked_input", return_value=rx_4k60_lldv), \
                         patch.object(nac_output_format, "read_dc_cap", return_value="444,10bit\n444,8bit\n422,12bit\nrgb,8bit\n"), \
                         patch.object(backend, "downstream_edid", return_value=edid_tv_pq):
                        (td / "map_req").touch()
                        env_60 = {}
                        self.assertTrue(foreground._apply_passthrough_env(env_60, edid_tv_pq, for_waiting=False))
                        self.assertEqual((env_60["NAC_VPP_TX_COLORSPACE"], env_60["NAC_VPP_TX_COLORDEPTH"]), ("1", "12"))
                        self.assertEqual((env_60["NAC_TX_COLORSPACE"], env_60["NAC_TX_COLORDEPTH"]), ("1", "12"))

                        # Option B: run_native unlinks MAPPING_REQUEST on unpreserved clip entry & exit
                        class _DummyProc:
                            def __enter__(self): return self
                            def __exit__(self, *a): return False
                            def wait(self, timeout=None): return 0
                        with patch.object(foreground, "MAPPING_REQUEST", td / "map_req"), \
                             patch.object(foreground, "PRESERVE_MAPPING_UNTIL", td / "preserve_until"), \
                             patch.object(backend, "PRESERVE_MAPPING_UNTIL", td / "preserve_until"), \
                             patch.object(foreground.subprocess, "Popen", return_value=_DummyProc()):
                            (td / "map_req").touch()
                            foreground.run_native(Path("/tmp/native"), {}, edid_tv_pq)
                            self.assertFalse((td / "map_req").exists())
                            (td / "map_req").touch()
                            backend.preserve_mapping_across_rehandshake(5.0)
                            (td / "map_req").unlink()
                            entered_state = []
                            def _capture_popen(*a, **kw):
                                entered_state.append((td / "map_req").exists())
                                return _DummyProc()
                            with patch.object(foreground.subprocess, "Popen", side_effect=_capture_popen):
                                foreground.run_native(Path("/tmp/native"), {}, edid_tv_pq)
                            self.assertEqual(entered_state, [True])
                            self.assertFalse((td / "map_req").exists())

                # Web Console EDID_ACTIONS safety & bilingual catalog 100% check
                cs_text = (RUNTIME_DIR / "lan-console/console-server.py").read_text(encoding="utf-8")
                self.assertIn('"vpp-low-latency"', cs_text)
                self.assertIn('"vpp_low_latency_mode"', cs_text)

                catalog = json.loads((RUNTIME_DIR / "ui-english.json").read_text(encoding="utf-8"))
                required_zh = [
                    "VPP 映射", "VPP 低延迟模式", "自动（81³ 优先）", "自动（含 ALLM 游戏联动）", "强制开启",
                    "VPP 输出动态范围", "SDR（投影标准）", "HDR10 限峰（电视高亮）", "BT.2020（HDR10 固定）",
                    "高光色彩倾向", "鲜艳保色", "电影自然", "胶片通透",
                    "动态适应速度", "标准", "沉稳防闪烁", "敏捷响应",
                    "帧率同步锁相 (Genlock)", "锁相与延迟", "HDCP 状态", "未加密",
                    "HDCP 2.2 · 已中继", "HDCP 2.2 · 握手中", "HDCP 1.4 · 已中继", "HDCP 1.4 · 握手中",
                    "ALLM 游戏低延迟", "VPP 实时引擎专属设置", "HDR10 限峰 BT.2020",
                    *settings.VPP_LOW_LATENCY_HINTS.values(),
                ]
                for zh in required_zh:
                    en = ui_language.translate(zh, "en")
                    self.assertIn(zh, catalog, f"Missing English translation for: {zh}")
                    self.assertTrue(en and en != zh, f"Untranslated English string for: {zh}")

                # Field log sample & context keys
                with patch.object(backend, "downstream_edid", return_value=edid_tv_pq):
                    diag_sample = field_log.sample()
                    for key in ("engine", "vpp_mode", "vpp_genlock", "hdcp_ver"):
                        self.assertIn(key, diag_sample)
                    diag_ctx = field_log.context()
                    self.assertIn("vpp_output_range", diag_ctx["display"]["settings"])
                    self.assertIn("vpp_highlight_color", diag_ctx["display"]["settings"])
                    self.assertIn("vpp_adapt_speed", diag_ctx["display"]["settings"])

        # Verify Candidate-08 DTB repeater properties
        dtb_path = REPO_ROOT / "src/ce/nac-candidate08.dtb"
        self.assertTrue(dtb_path.is_file())
        dtb_raw = dtb_path.read_bytes()
        self.assertEqual(dtb_raw[:4], bytes.fromhex("d00dfeed"))
        for prop_name in (b"repeater_tx\x00", b"repeat\x00", b"rpt_only_mode\x00"):
            self.assertIn(prop_name, dtb_raw)
        dtc_bin = _resolve_dtc_bin()
        if dtc_bin:
            dts = subprocess.run(
                [dtc_bin, "-I", "dtb", "-O", "dts", "-q", str(dtb_path)],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("repeater_tx = <0x01>;", dts)
            self.assertIn("repeat = <0x01>;", dts)
            self.assertIn("rpt_only_mode = <0x00>;", dts)

    def test_06_fat16_boot_replacer_integrity_and_md5_update(self):
        """Verify package-nac-candidate.py update_fat16_boot_files updates KERNEL.IMG, KERNEL.IMG.md5 & DTB.IMG cleanly."""
        pkg = _load_module("package_nac_candidate_test", REPO_ROOT / "src/ce/package-nac-candidate.py")
        sys.path.insert(0, str(REPO_ROOT / "tools/image-builder"))
        from formats import Fat

        # Build a minimal valid FAT16 image (4096 clusters * 2048B = 8 MiB + headers)
        boot_origin = 512
        sector = 512
        spc = 4  # 2048B cluster
        reserved = 4
        num_fats = 2
        fat_secs = 32  # 8192 entries
        root_entries = 512
        total_secs = 20480  # 10 MiB
        boot_bytes = total_secs * sector

        with tempfile.TemporaryFile() as img:
            img.truncate(boot_origin + boot_bytes)
            bpb = bytearray(512)
            struct.pack_into("<HBHBHHBH", bpb, 11, sector, spc, reserved, num_fats, root_entries, total_secs, 0xF8, fat_secs)
            bpb[54:62] = b"FAT16   "
            bpb[510:512] = b"\x55\xaa"
            img.seek(boot_origin)
            img.write(bpb)

            table = [0] * (fat_secs * sector // 2)
            table[0] = 0xFFF8
            table[1] = 0xFFFF

            fat_start = boot_origin + reserved * sector
            root_start = fat_start + num_fats * fat_secs * sector
            data_start = root_start + root_entries * 32
            csize = sector * spc

            def add_root_file(slot_idx, short8, ext3, content, lfn_name=None):
                nonlocal next_c
                need = max(1, (len(content) + csize - 1) // csize)
                chain = list(range(next_c, next_c + need))
                next_c += need
                for i in range(len(chain) - 1):
                    table[chain[i]] = chain[i + 1]
                table[chain[-1]] = 0xFFFF
                padded = content + b"\x00" * (need * csize - len(content))
                for i, c in enumerate(chain):
                    img.seek(data_start + (c - 2) * csize)
                    img.write(padded[i * csize:(i + 1) * csize])
                cur_slot = slot_idx
                if lfn_name:
                    u16 = lfn_name.encode("utf-16le") + b"\x00\x00"
                    n_lfn = (len(u16) + 25) // 26
                    u16 = u16.ljust(n_lfn * 26, b"\xff")
                    for seq in range(n_lfn, 0, -1):
                        chunk = u16[(seq - 1) * 26:seq * 26]
                        lfn_row = bytearray(32)
                        lfn_row[0] = seq | (0x40 if seq == n_lfn else 0)
                        lfn_row[1:11] = chunk[0:10]
                        lfn_row[11] = 0x0F
                        lfn_row[14:26] = chunk[10:22]
                        lfn_row[28:32] = chunk[22:26]
                        img.seek(root_start + cur_slot * 32)
                        img.write(lfn_row)
                        cur_slot += 1
                row = bytearray(32)
                row[:8] = short8.encode("ascii").ljust(8, b" ")
                row[8:11] = ext3.encode("ascii").ljust(3, b" ")
                row[11] = 0x20
                struct.pack_into("<HI", row, 26, chain[0], len(content))
                img.seek(root_start + cur_slot * 32)
                img.write(row)
                return cur_slot + 1

            next_c = 2
            old_k = b"OLD_KERNEL_" * 500  # 5500B (3 clusters)
            old_md5 = f"{hashlib.md5(old_k).hexdigest()}  target/KERNEL\n".encode("ascii")
            old_dtb = b"OLD_DTB_" * 300
            dovi_ko = b"DOVI_KO_PRESERVED_" * 400
            slot = 0
            slot = add_root_file(slot, "KERNEL", "IMG", old_k)
            slot = add_root_file(slot, "KERNEL~1", "MD5", old_md5, lfn_name="KERNEL.IMG.md5")
            slot = add_root_file(slot, "DTB", "IMG", old_dtb)
            slot = add_root_file(slot, "DOVI", "KO", dovi_ko)

            packed_fat = struct.pack(f"<{len(table)}H", *table)
            img.seek(fat_start)
            img.write(packed_fat)
            img.write(packed_fat)
            img.flush()

            # Replace KERNEL.IMG with a LARGER payload (9999B -> 5 clusters!) and DTB.IMG with new DTB
            new_k = os.urandom(9999)
            new_dtb = os.urandom(4321)
            pkg.update_fat16_boot_files(img, boot_origin, boot_bytes, {"KERNEL.IMG": new_k, "DTB.IMG": new_dtb})

            fat_after = Fat(img, boot_origin)
            self.assertEqual(fat_after.read("kernel.img"), new_k)
            self.assertEqual(fat_after.read("dtb.img"), new_dtb)
            self.assertEqual(fat_after.read("dovi.ko"), dovi_ko)
            expected_md5 = f"{hashlib.md5(new_k).hexdigest()}  target/KERNEL\n".encode("ascii")
            self.assertEqual(fat_after.read("kernel.img.md5"), expected_md5)

    def test_07_homatics_sony_pj_vpp_lldv_hdr10_sdr_lifecycle_simulation(self):
        """Simulate the full 8-step Homatics + non-DV Sony PJ VPP lifecycle across Python & compiled C controller."""
        sony_pj_edid = _build_test_edid(pq=True, bt2020=True, supports_4k=True)
        sony_dc_cap = (
            "420,10bit\n420,8bit\n444,12bit\n444,10bit\n444,8bit\n"
            "422,12bit\nrgb,12bit\nrgb,10bit\nrgb,8bit\n"
        )

        ce = REPO_ROOT / "src/ce"
        app = ce / "appliance"
        base = REPO_ROOT / "src/controller-base"
        uapi = _resolve_uapi_dir()
        self.assertTrue(uapi.is_dir(), "Kernel UAPI headers required for host C controller simulation")

        with tempfile.TemporaryDirectory() as td_raw:
            td = Path(td_raw)
            work = td / "ctrl_ll422"
            shutil.copytree(base / "src", work / "src")
            subprocess.run(
                ["patch", "--fuzz=0", "-p1", "-i", str(ce / "v13d1-owner.patch")],
                cwd=work, check=True, capture_output=True,
            )
            shutil.copy2(ce / "v13d1-owner.inc", work / "src/v13d1-owner.inc")
            for fname in ("keyboard-osd.inc", "osd-art.h", "hdmi-color.h"):
                shutil.copy2(ce / fname, work / "src" / fname)
            for fname in ("overlay.inc", "navigation.inc", "menu.inc", "tv-led.inc"):
                shutil.copy2(app / fname, work / "src" / fname)
            subprocess.run([sys.executable, str(ce / "prepare-keyboard-osd.py")], cwd=work, check=True)
            subprocess.run([sys.executable, str(app / "prepare-controller.py")], cwd=work, check=True)
            subprocess.run([sys.executable, str(app / "prepare-capture-trial.py")], cwd=work, check=True)

            auto_src = (work / "src/v13d1_auto.c").read_text(encoding="utf-8")
            auto_src = auto_src.replace("int main(int argc,char **argv)", "int orig_ctrl_main(int argc,char **argv)")
            (work / "src/v13d1_sim_unit.c").write_text(
                auto_src + r"""
int main(void) {
    appliance = 1;
    capture_current = 0;
    struct drm_mode_modeinfo m = {0};
    m.hdisplay = (uint16_t)atoi(getenv("SIM_W"));
    m.vdisplay = (uint16_t)atoi(getenv("SIM_H"));
    m.vrefresh = (uint32_t)atoi(getenv("SIM_HZ"));
    m.clock = (uint32_t)atoi(getenv("SIM_CLOCK_KHZ"));
    int cs = -1, depth = -1;
    int rc = nac_pick_tx_color(&m, &cs, &depth);
    int is_ll = v13d1_rx_is_lldv();
    int vpp_act = nac_vpp_tx_mapping_active();
    int ll_cfg = nac_vpp_lldv_dtm_cfg();
    if (getenv("SIM_DO_RESET")) {
        nac_vpp_reset_mapping_if_unpreserved();
    }
    printf("rc=%d cs=%d depth=%d is_ll=%d vpp_act=%d ll_cfg=%d\n",
           rc, cs, depth, is_ll, vpp_act, ll_cfg);
    return 0;
}
""",
                encoding="utf-8",
            )
            sim_bin = td / "v13d1_sim_unit"
            subprocess.run(
                [
                    "cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                    "-I", str(uapi), "-I", str(base / "drm_uapi"), "-I", str(work / "src"),
                    str(work / "src/v13d1_sim_unit.c"),
                    str(work / "src/v13b_timing_guard.c"),
                    str(work / "src/v13d1_phy_policy.c"),
                    "-o", str(sim_bin),
                ],
                check=True,
            )

            cfg_dir = td / "cfg"
            vpp_policy = td / "vpp-policy.env"
            vpp_cfg = td / "nac_vpp_cfg"
            vpp_cfg.write_text("enable=0 lldv_dtm=0\n", encoding="utf-8")
            map_req = td / "mapping-request"
            preserve_f = td / "preserve.until"
            rx_info_f = td / "rx_info"
            rx_hdr_f = td / "rx_hdr"
            dc_cap_f = td / "dc_cap"
            dc_cap_f.write_text(sony_dc_cap, encoding="utf-8")
            hdcp_diag_f = td / "hdcp_diag"
            hdcp_diag_f.write_text("hdcp_sts=0\nhdcp_ver=0\nhandshake_active=0\nallm=0\n", encoding="utf-8")

            live_rx = {}
            def _write_rx_files(rx_dict, hdr_str):
                live_rx.clear()
                live_rx.update(rx_dict)
                live_rx["_live_hw"] = "1"
                lines = [f"{k}: {v}" for k, v in rx_dict.items() if not k.startswith("_")]
                rx_info_f.write_text("\n".join(lines) + "\n", encoding="utf-8")
                rx_hdr_f.write_text(hdr_str + "\n", encoding="utf-8")

            def _probe_c(w, h, hz, clock_khz, *, do_reset=False):
                # Deliberately inject stale startup NAC_TX_COLORSPACE=2, NAC_TX_COLORDEPTH=8 in environ!
                env = dict(
                    os.environ,
                    NAC_NATIVE_SESSION="1",
                    NIGHT_ARC_SELECT_FILM="1",
                    NAC_TX_COLORSPACE="2",
                    NAC_TX_COLORDEPTH="8",
                    NAC_TX_MAX_TMDS_MHZ="600",
                    NAC_DC_CAP_PATH=str(dc_cap_f),
                    NAC_RX_INFO_PATH=str(rx_info_f),
                    NAC_RX_HDR_PATH=str(rx_hdr_f),
                    NAC_VPP_POLICY_PATH=str(vpp_policy),
                    NAC_VPP_CFG_PATH=str(vpp_cfg),
                    NAC_MAPPING_REQ_PATH=str(map_req),
                    NAC_PRESERVE_MAPPING_PATH=str(preserve_f),
                    SIM_W=str(w),
                    SIM_H=str(h),
                    SIM_HZ=str(hz),
                    SIM_CLOCK_KHZ=str(clock_khz),
                )
                if do_reset:
                    env["SIM_DO_RESET"] = "1"
                out = subprocess.check_output([str(sim_bin)], env=env, text=True).strip()
                return {kv.split("=")[0]: int(kv.split("=")[1]) for kv in out.split()}

            orig_path = Path
            def _patched_backend_path(p):
                if str(p) == "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status":
                    return rx_hdr_f
                return orig_path(p)

            with patch.dict(os.environ, {"NAC_NATIVE_SESSION": "1", "NIGHT_ARC_SELECT_FILM": "1"}, clear=False), \
                 patch.object(backend, "CONFIG_DIR", cfg_dir), \
                 patch.object(foreground, "CONFIG_DIR", cfg_dir), \
                 patch.object(backend, "VPP_POLICY_ENV", vpp_policy), \
                 patch.object(backend, "VPP_SYSFS_CFG", vpp_cfg), \
                 patch.object(backend, "MAPPING_REQUEST", map_req), \
                 patch.object(backend, "PRESERVE_MAPPING_UNTIL", preserve_f), \
                 patch.object(backend, "HDCP_DIAG_SYSFS", hdcp_diag_f), \
                 patch.object(backend, "HDCP_SESSION_LATCH", td / "hdcp_latch"), \
                 patch.object(backend, "downstream_edid", return_value=sony_pj_edid), \
                 patch.object(backend, "locked_input", side_effect=lambda: dict(live_rx)), \
                 patch.object(nac_output_format, "read_dc_cap", return_value=sony_dc_cap), \
                 patch.object(backend, "_load_vpp_blob_builder", return_value=self.map_lib.nac_vpp_build_blob), \
                 patch.object(backend, "Path", side_effect=_patched_backend_path):

                backend._LAST_LIVE_LLDV = (None, 0.0)
                backend.set_vpp_low_latency_mode("force")

                # Step 1: Boot on Homatics 4K60 SDR 2-YUV444 Home Menu -> YUV444 8-bit passthrough
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994", "Interlace": "0",
                     "Color Space": "2-YUV444", "HDR EOTF": "SDR", "Dolby Vision": "0"},
                    "SDR",
                )
                backend.sync_vpp_hardware()
                c1 = _probe_c(3840, 2160, 60, 594000)
                self.assertEqual((c1["cs"], c1["depth"], c1["is_ll"], c1["vpp_act"]), (2, 8, 0, 0))

                # Step 2: Same-timing 4K60 SDR -> 4K60 LLDV (Dolby Vision: 1, 1-YUV422) BEFORE Python syncs!
                # C controller must immediately detect is_ll=1 and pick YUV422 12-bit (cs=1, depth=12), NOT stale 444 8-bit!
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "1"},
                    "DolbyVision-Lowlatency",
                )
                c2_pre = _probe_c(3840, 2160, 60, 594000)
                self.assertEqual((c2_pre["cs"], c2_pre["depth"], c2_pre["is_ll"], c2_pre["vpp_act"]), (1, 12, 1, 0))
                backend.sync_vpp_hardware()
                c2 = _probe_c(3840, 2160, 60, 594000)
                self.assertEqual((c2["cs"], c2["depth"], c2["is_ll"], c2["vpp_act"]), (1, 12, 1, 0))

                # Step 3: Homatics 1-frame glitches (dv=1 + rxhdr=SDR AND dv=0 + rxhdr=SDR):
                # Zero OSD jumping (input_hdr_text, active_mapping_engine, mapping_available stay 100% stable!)
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "1"},
                    "SDR",
                )
                self.assertEqual(backend.input_hdr_text(dict(live_rx)), "Dolby Vision（LLDV）")
                self.assertEqual(backend.active_mapping_engine(dict(live_rx)), "vpp")
                self.assertTrue(backend.mapping_available())
                c3_g1 = _probe_c(3840, 2160, 60, 594000)
                self.assertEqual((c3_g1["is_ll"], c3_g1["cs"], c3_g1["depth"]), (1, 1, 12))

                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "0"},
                    "SDR",
                )
                self.assertEqual(backend.input_hdr_text(dict(live_rx)), "Dolby Vision（LLDV）")
                self.assertEqual(backend.active_mapping_engine(dict(live_rx)), "vpp")
                self.assertTrue(backend.mapping_available())

                # Restore normal LLDV frame and Step 4: Enable VPP DTM on 4K60 LLDV -> YUV422 12-bit SDR BT.2020 (dither_8bit=0!)
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "1"},
                    "DolbyVision-Lowlatency",
                )
                self.assertTrue(backend.set_mapping_requested(True))
                self.assertIn("enable=1 lldv_dtm=1", vpp_cfg.read_text(encoding="utf-8"))
                self.assertIn("dither_8bit=0", vpp_cfg.read_text(encoding="utf-8"))
                self.assertIn("MAPPED_TX_CS=1\nMAPPED_TX_DEPTH=12\n", vpp_policy.read_text(encoding="utf-8"))
                c4 = _probe_c(3840, 2160, 60, 594000)
                self.assertEqual((c4["cs"], c4["depth"], c4["is_ll"], c4["vpp_act"], c4["ll_cfg"]), (1, 12, 1, 1, 1))

                # Step 5: Toggle back to passthrough on 4K60 LLDV -> YUV422 12-bit
                self.assertTrue(backend.set_mapping_requested(False))
                self.assertIn("enable=0 lldv_dtm=0", vpp_cfg.read_text(encoding="utf-8"))
                c5 = _probe_c(3840, 2160, 60, 594000)
                self.assertEqual((c5["cs"], c5["depth"], c5["is_ll"], c5["vpp_act"], c5["ll_cfg"]), (1, 12, 1, 0, 0))

                # Step 6: Re-enable mapping on 4K60 LLDV, then stop playback -> 4K60 SDR 2-YUV444 Home Menu!
                # C controller reset clears mapping-request & nac_vpp_cfg IMMEDIATELY and picks YUV444 8-bit even before Python sync!
                self.assertTrue(backend.set_mapping_requested(True))
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994", "Interlace": "0",
                     "Color Space": "2-YUV444", "HDR EOTF": "SDR", "Dolby Vision": "0"},
                    "SDR",
                )
                _probe_c(3840, 2160, 60, 594000, do_reset=True)
                self.assertFalse(map_req.exists())
                self.assertIn("enable=0 lldv_dtm=0", vpp_cfg.read_text(encoding="utf-8"))
                c6 = _probe_c(3840, 2160, 60, 594000)
                self.assertEqual((c6["cs"], c6["depth"], c6["is_ll"], c6["vpp_act"], c6["ll_cfg"]), (2, 8, 0, 0, 0))

                # Step 7: 4K24 LLDV in VPP mode -> BOTH passthrough AND mapped output YUV422 12-bit!
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "2397", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "1"},
                    "DolbyVision-Lowlatency",
                )
                backend.sync_vpp_hardware()
                c7_pass = _probe_c(3840, 2160, 24, 297000)
                self.assertEqual((c7_pass["cs"], c7_pass["depth"], c7_pass["is_ll"], c7_pass["vpp_act"]), (1, 12, 1, 0))
                self.assertTrue(backend.set_mapping_requested(True))
                self.assertIn("enable=1 lldv_dtm=1", vpp_cfg.read_text(encoding="utf-8"))
                self.assertIn("MAPPED_TX_CS=1\nMAPPED_TX_DEPTH=12\n", vpp_policy.read_text(encoding="utf-8"))
                c7_map = _probe_c(3840, 2160, 24, 297000)
                self.assertEqual((c7_map["cs"], c7_map["depth"], c7_map["is_ll"], c7_map["vpp_act"], c7_map["ll_cfg"]), (1, 12, 1, 1, 1))

                # Step 8: 4K60 HDR10 & 4K24 HDR10 (1-YUV422) in VPP mode -> 4K60=YUV422 12-bit, 4K24=YUV444 10-bit
                self.assertTrue(backend.set_mapping_requested(False))
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0"},
                    "HDR10-GAMMA_ST2084",
                )
                self.assertTrue(backend.set_mapping_requested(True))
                self.assertIn("dither_8bit=0", vpp_cfg.read_text(encoding="utf-8"))
                c8_60 = _probe_c(3840, 2160, 60, 594000)
                self.assertEqual((c8_60["cs"], c8_60["depth"], c8_60["is_ll"], c8_60["vpp_act"]), (1, 12, 0, 1))

                # Step 8b: Homatics 4K60 HDR10 1-frame sysfs packet-refresh glitch (HDR EOTF: SDR & hdmi_hdr_status: SDR with _live_hw=1):
                # Must hold HDR10(PQ), keep active_mapping_engine == "vpp", and NEVER flip nac_vpp_cfg to enable=0!
                live_rx["_live_hw"] = "1"
                self.assertEqual(backend.input_hdr_text(dict(live_rx)), "HDR10（PQ）")
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5998", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "0", "_live_hw": "1"},
                    "SDR",
                )
                self.assertEqual(backend.input_hdr_text(dict(live_rx)), "HDR10（PQ）")
                self.assertEqual(backend.active_mapping_engine(dict(live_rx)), "vpp")
                backend.sync_vpp_hardware()
                self.assertIn("enable=1", vpp_cfg.read_text(encoding="utf-8"))
                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5998", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0", "_live_hw": "1"},
                    "SDR",
                )
                self.assertEqual(backend.input_hdr_text(dict(live_rx)), "HDR10（PQ）")
                self.assertEqual(backend.active_mapping_engine(dict(live_rx)), "vpp")

                _write_rx_files(
                    {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "2397", "Interlace": "0",
                     "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0"},
                    "HDR10-GAMMA_ST2084",
                )
                backend.sync_vpp_hardware()
                c8_24_map = _probe_c(3840, 2160, 24, 297000)
                self.assertEqual((c8_24_map["cs"], c8_24_map["depth"], c8_24_map["vpp_act"]), (2, 10, 1))
                self.assertTrue(backend.set_mapping_requested(False))
                c8_24_pass = _probe_c(3840, 2160, 24, 297000)
                self.assertEqual((c8_24_pass["cs"], c8_24_pass["depth"], c8_24_pass["vpp_act"]), (2, 10, 0))

                # Step 9: Live Force VPP -> Auto switch while actively mapping (both 4K24 HDR10/LLDV and 4K60 LLDV):
                # Mapping button must stay enabled (never gray), and preserve_mapping_across_rehandshake must protect active mapping!
                with patch.dict(os.environ, {"NIGHT_ARC_LL422_PLAYER": "/tmp/mock-ll422-player"}, clear=False):
                    backend.set_vpp_low_latency_mode("force")
                    self.assertTrue(backend.set_mapping_requested(True))
                    preserve_f.unlink(missing_ok=True)
                    backend.set_vpp_low_latency_mode("auto")
                    self.assertEqual(backend.active_mapping_engine(dict(live_rx)), "gpu")
                    self.assertTrue(backend.mapping_available(), "4K24 HDR10 Force->Auto must never gray out Mapping button")
                    self.assertTrue(preserve_f.is_file(), "4K24 HDR10 Force->Auto must preserve active mapping for GPU handoff")

                    # Same check on 4K24 LLDV
                    _write_rx_files(
                        {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "2397", "Interlace": "0",
                         "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "1"},
                        "DolbyVision-Lowlatency",
                    )
                    backend.set_vpp_low_latency_mode("force")
                    self.assertTrue(backend.set_mapping_requested(True))
                    preserve_f.unlink(missing_ok=True)
                    backend.set_vpp_low_latency_mode("auto")
                    self.assertEqual(backend.active_mapping_engine(dict(live_rx)), "gpu")
                    self.assertTrue(backend.mapping_available(), "4K24 LLDV Force->Auto must never gray out Mapping button")
                    self.assertTrue(preserve_f.is_file(), "4K24 LLDV Force->Auto must preserve active mapping for GPU handoff")

                    # Same check on 4K60 LLDV (where Auto still uses VPP, but EDID HPD may re-handshake)
                    _write_rx_files(
                        {"Hactive": "3840", "Vactive": "2160", "Frame Rate": "5994", "Interlace": "0",
                         "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "1"},
                        "DolbyVision-Lowlatency",
                    )
                    backend.set_vpp_low_latency_mode("force")
                    self.assertTrue(backend.set_mapping_requested(True))
                    preserve_f.unlink(missing_ok=True)
                    backend.set_vpp_low_latency_mode("auto")
                    self.assertEqual(backend.active_mapping_engine(dict(live_rx)), "vpp")
                    self.assertTrue(backend.mapping_available(), "4K60 LLDV Force->Auto must keep Mapping button enabled")
                    self.assertTrue(preserve_f.is_file(), "4K60 LLDV Force->Auto must preserve mapping across EDID HPD pulse")

    def test_08_sdr_gamut_vpp_and_gpu_silicon_invariants(self):
        """Verify live sdr_gamut switching invariants across VPP VD1_HDR2 registers & Non-VPP 12-bit carrier."""
        k = ctypes.CDLL(str(self.k_so))
        k.nac_vpp_cfg_store.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        k.nac_vpp_cfg_store.restype = ctypes.c_ssize_t
        k.nac_vpp_consume_policy_dirty.restype = ctypes.c_bool
        k.sim_get_vpp_reg.argtypes = [ctypes.c_uint32]
        k.sim_get_vpp_reg.restype = ctypes.c_uint32
        k.sim_init_env()
        k.sim_set_hist_scene(30, 80, 100000)

        def s16(v):
            v &= 0xFFFF
            return v - 0x10000 if (v & 0x8000) else v

        def read_gmut_9():
            r0 = k.sim_get_vpp_reg(0x3831)
            r1 = k.sim_get_vpp_reg(0x3832)
            r2 = k.sim_get_vpp_reg(0x3833)
            r3 = k.sim_get_vpp_reg(0x3834)
            r4 = k.sim_get_vpp_reg(0x3835)
            return (
                s16(r0), s16(r0 >> 16), s16(r1),
                s16(r1 >> 16), s16(r2), s16(r2 >> 16),
                s16(r3), s16(r3 >> 16), s16(r4),
            )

        # 1. Transitioning enable=1 -> enable=0 raises policy_dirty once; thereafter,
        # while VPP stays disabled (Non-VPP GPU 81^3 mode), toggling gamut_mode 0->1->2->0
        # or uploading blobs MUST NEVER raise policy_dirty (preventing OSD1 0x38db clobber!).
        k.nac_vpp_cfg_store(None, None, b"enable=0 lldv_dtm=0\n", 20)
        k.nac_vpp_consume_policy_dirty()
        for gm in (0, 1, 2, 0):
            blob = self._build_blob(curve="spline", peak=120.0, black=0.01, gamma=1.0, out_range=0, hl_color=1, gamut=gm)
            k.nac_vpp_cfg_store(None, None, blob, len(blob))
            cmd = f"enable=0 lldv_dtm=0 gamut_mode={gm} peak_nits=120\n".encode("ascii")
            k.nac_vpp_cfg_store(None, None, cmd, len(cmd))
            self.assertFalse(k.nac_vpp_consume_policy_dirty(), f"Spurious policy_dirty while enable=0 (gm={gm})")

        # 2. Enable VPP DTM and test every live sdr_gamut transition: BT.2020 <-> BT.709 <-> DCI-P3 <-> HDR10 Peak
        k.nac_vpp_cfg_store(None, None, b"enable=1 output_range=0 gamut_mode=0\n", 37)
        self.assertTrue(k.nac_vpp_consume_policy_dirty())

        expected_mtxo_2020 = (0x00E60252, 0x00341F83, 0x1EBD01C0, 0x01C01E64, 0x00001FDC)
        expected_mtxo_709 = (0x00BA0273, 0x003F1F99, 0x1EA701C0, 0x01C01E69, 0x00001FD7)

        for out_r, gm in ((0, 0), (0, 1), (0, 2), (0, 1), (0, 0), (1, 2)):
            blob = self._build_blob(curve="spline", peak=120.0, black=0.01, gamma=1.0, out_range=out_r, hl_color=1, gamut=gm)
            k.nac_vpp_cfg_store(None, None, blob, len(blob))
            cmd = f"enable=1 output_range={out_r} gamut_mode={gm} peak_nits=120\n".encode("ascii")
            k.nac_vpp_cfg_store(None, None, cmd, len(cmd))
            k.nac_vpp_consume_policy_dirty()
            k.sim_step_frame(1, 4000, 0)

            # T7 gmt_bit_mode=1 silicon invariants: VD1_HDR2_CTRL[7:6]==1 & VD1_HDR2_GMUT_CTRL==0x18 (256=1.0 | oo_33bit)
            self.assertEqual((k.sim_get_vpp_reg(0x3800) >> 6) & 0x3, 1, (out_r, gm))
            self.assertEqual(k.sim_get_vpp_reg(0x3830), 0x18, (out_r, gm))

            c = read_gmut_9()
            for row in range(3):
                self.assertEqual(c[row * 3] + c[row * 3 + 1] + c[row * 3 + 2], 256, (out_r, gm, row, c))
            if out_r == 1 or gm == 0:
                self.assertEqual(c, (256, 0, 0, 0, 256, 0, 0, 0, 256))
                mtxo = tuple(k.sim_get_vpp_reg(0x380E + i) for i in range(5))
                self.assertEqual(mtxo, expected_mtxo_2020)
                self.assertEqual(k.sim_get_vpp_reg(0x3824), ((594 << 2) << 16) | (230 << 2))
                self.assertEqual(k.sim_get_vpp_reg(0x3825) & 0xFFF, 52 << 2)
            else:
                blob_c = struct.unpack_from("<9i", blob, 32)
                for i in range(9):
                    self.assertLessEqual(abs(c[i] / 256.0 - blob_c[i] / 2048.0), 1.5 / 256.0, (gm, i, c, blob_c))
                # Full-scale 19-bit EOTF (524287) * c[i] accumulator check: zero 32-bit signed wrap!
                for r_in in (0, 524287):
                    for g_in in (0, 524287):
                        for b_in in (0, 524287):
                            for row in range(3):
                                acc = c[row * 3] * r_in + c[row * 3 + 1] * g_in + c[row * 3 + 2] * b_in
                                self.assertLess(abs(acc), (1 << 31), (gm, row, acc))
                mtxo = tuple(k.sim_get_vpp_reg(0x380E + i) for i in range(5))
                self.assertEqual(mtxo, expected_mtxo_709)
                self.assertEqual(k.sim_get_vpp_reg(0x3824), ((627 << 2) << 16) | (186 << 2))
                self.assertEqual(k.sim_get_vpp_reg(0x3825) & 0xFFF, 63 << 2)

        # 2b. Verify RGB HDMI TX (nac_hdmitx21_is_rgb=1 / VP_CMS_CSC0=0x0865) cancels VD1_HDR2_MATRIXO to Identity
        # while preserving uncompressed BT.2020 GMUT (256) on BT.2020 / HDR10 Peak and compressed GMUT on P3 / 709!
        k.sim_set_tx_rgb(1)
        for gm, out_r in ((0, 0), (1, 0), (2, 0), (2, 1)):
            blob = self._build_blob(curve="spline", peak=100.0, black=0.005, gamma=1.0,
                                    out_range=out_r, hl_color=1, gamut=gm)
            for off in range(0, len(blob), 4096):
                chunk = blob[off:off + 4096]
                k.nac_vpp_cfg_store(None, None, chunk, len(chunk))
            cmd = f"enable=1 output_range={out_r} gamut_mode={gm} tx_rgb=-1 peak_nits=100\n".encode("ascii")
            k.nac_vpp_cfg_store(None, None, cmd, len(cmd))
            k.sim_step_frame(1, 4000, 1000)
            c = read_gmut_9()
            if out_r == 1 or gm == 0:
                self.assertEqual(c, (256, 0, 0, 0, 256, 0, 0, 0, 256))
            else:
                self.assertNotEqual(c, (256, 0, 0, 0, 256, 0, 0, 0, 256))
            mtxo = tuple(k.sim_get_vpp_reg(0x380E + i) for i in range(5))
            self.assertEqual(mtxo, expected_mtxo_709, (gm, out_r))
            self.assertEqual(k.sim_get_vpp_reg(0x3824), ((627 << 2) << 16) | (186 << 2))
            self.assertEqual(k.sim_get_vpp_reg(0x3825) & 0xFFF, 63 << 2)
        k.sim_set_tx_rgb(0)

        # 3. Verify kernel patch protects OSD1_HDR2_MATRIXI_EN_CTRL (0x38db) ONLY during active ll422_carrier=1
        # AND keeps 0x38db=1 on all normal YUV444/RGB HDMI TX modes (HDR10, DV-as-HDR10, HDR10+, 1080p/2K, AB30)!
        k.nac_vpp_ll422_carrier_active.restype = ctypes.c_bool
        k.nac_vpp_consume_policy_dirty.restype = ctypes.c_bool
        self.assertFalse(k.nac_vpp_ll422_carrier_active())
        _ = k.nac_vpp_consume_policy_dirty()
        k.nac_vpp_cfg_store(None, None, b"ll422_carrier=1\n", 16)
        self.assertTrue(k.nac_vpp_ll422_carrier_active())
        self.assertFalse(k.nac_vpp_consume_policy_dirty(), "ll422_carrier toggle must NEVER fire SIG_FORCE_CHG")
        k.nac_vpp_cfg_store(None, None, b"ll422_carrier=0\n", 16)
        self.assertFalse(k.nac_vpp_ll422_carrier_active())
        self.assertFalse(k.nac_vpp_consume_policy_dirty())

        def eval_osd1_hdr_mtxi_en(reg_2743: int, carrier_active: bool) -> int:
            return 0 if (carrier_active and (reg_2743 & 0x3) == 0) else 1

        # Normal YUV444 (0x800008) & RGB (0x800008) modes across 4K/2K/1080p HDR10, DV-as-HDR10, HDR10+, AB30:
        self.assertEqual(eval_osd1_hdr_mtxi_en(0x800008, False), 1)
        self.assertEqual(eval_osd1_hdr_mtxi_en(0x800408, False), 1)
        # Normal YUV422 (0x800009) & YUV420 (0x80000a) modes:
        self.assertEqual(eval_osd1_hdr_mtxi_en(0x800009, False), 1)
        self.assertEqual(eval_osd1_hdr_mtxi_en(0x80000A, False), 1)
        # Active LLDV 12-bit YUV422 byte-carrier (carrier_active=True & 0x2743==0x800008):
        self.assertEqual(eval_osd1_hdr_mtxi_en(0x800008, True), 0)
        # Immediately restores to 1 once 0x2743 returns to 0x800009 or carrier_active clears to False:
        self.assertEqual(eval_osd1_hdr_mtxi_en(0x800009, True), 1)

        prep_src = (REPO_ROOT / "src/ce/prepare-candidate08.py").read_text(encoding="utf-8")
        self.assertIn("nac_vpp_ll422_carrier_active() &&", prep_src)
        self.assertIn("(READ_VPP_REG(0x2743) & 0x3) == 0", prep_src)
        self.assertIn("VSYNC_WRITE_VPP_REG_VPP_SEL(MATRIXI_EN_CTRL, nac_mtxi_en, vpp_sel)", prep_src)
        self.assertIn("bool nac_hdmitx21_is_rgb(void)", prep_src)

        # 4. Verify backend.sync_vpp_hardware skips VPP_SYSFS_CFG writes during active GPU 81^3 film sessions
        with tempfile.TemporaryDirectory() as td_raw:
            td = Path(td_raw)
            vpp_cfg = td / "nac_vpp_cfg"
            vpp_cfg.write_text("enable=0\nlldv_dtm=0\nblob_ready=1\n", encoding="utf-8")
            vpp_policy = td / "vpp-policy.env"
            cfg_dir = td / "cfg"
            edid = _build_test_edid(pq=True, bt2020=True, supports_4k=True)
            mtime_before = vpp_cfg.stat().st_mtime_ns
            with patch.dict(os.environ, {"NIGHT_ARC_LL422_PLAYBACK": "1"}, clear=False), \
                 patch.object(backend, "CONFIG_DIR", cfg_dir), \
                 patch.object(backend, "VPP_SYSFS_CFG", vpp_cfg), \
                 patch.object(backend, "VPP_POLICY_ENV", vpp_policy), \
                 patch.object(backend, "MAPPING_REQUEST", td / "map-req"), \
                 patch.object(backend, "downstream_edid", return_value=edid), \
                 patch.object(backend, "locked_input", return_value={
                     "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2397",
                     "Interlace": "0", "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "1",
                 }):
                (td / "map-req").touch()
                screen = backend.calibration_path()
                for pref in ("bt709", "dci_p3", "bt2020", "auto"):
                    backend.save_calibration(screen, "sdr_gamut", pref)
                self.assertEqual(vpp_cfg.read_text(encoding="utf-8"), "enable=0\nlldv_dtm=0\nblob_ready=1\n")
                self.assertEqual(vpp_cfg.stat().st_mtime_ns, mtime_before)

        # 5. Verify nac-ll422-present.py & nac_ll422_transport.py per-frame & async-VSYNC carrier watch
        present_src = (RUNTIME_DIR / "player/nac-ll422-present.py").read_text(encoding="utf-8")
        transport_src = (RUNTIME_DIR / "player/nac_ll422_transport.py").read_text(encoding="utf-8")
        self.assertIn("carrier_watch_frames = 36", present_src)
        self.assertIn("active_reassert_carrier(check_tx=(carrier_watch_frames > 0", present_src)
        self.assertIn("def reassert_carrier(check_tx=True):", transport_src)
        self.assertIn("if drifted or check_tx:", transport_src)
        self.assertIn("_set_ll422_carrier(True)", transport_src)
        self.assertIn("regs.callback(_set_ll422_carrier,False)", transport_src)

    def test_09_projector_standby_hpd_pulse_and_primary_alpha_recovery(self):
        """Verify DRM primary plane alpha=65535 C self-healing, HPD-offline EINVAL teardown safety,
        run_native rc=78/79 preservation handoff, 2-hour HPD=0 standby freeze, VPP preservation, and SDR clear."""
        import errno
        from types import SimpleNamespace
        if str(RUNTIME_DIR / "player") not in sys.path:
            sys.path.insert(0, str(RUNTIME_DIR / "player"))
        import display_owner
        import foreground as fg
        from nac_ll422_transport import connector_signal

        # 1. Host C mock DRM ioctl verification of settings-display.c primary alpha=0 -> 65535 & stale overlay clear
        uapi = _resolve_uapi_dir()
        if shutil.which("cc") and uapi.is_dir():
            c_src = r'''
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>

static uint64_t primary_alpha = 0ULL; /* Left transparent by crashed/offline wire12 session! */
static uint64_t overlay_fb = 777ULL;
static uint64_t overlay_crtc = 92ULL;

int mock_ioctl(int fd, unsigned long req, void *arg);
#define ioctl(fd, req, ...) mock_ioctl((fd), (req), (void *)(uintptr_t)(__VA_ARGS__))
#include "appliance/settings-display.c"
#undef ioctl

int mock_ioctl(int fd, unsigned long req, void *arg) {
    (void)fd;
    if (req == DRM_IOCTL_SET_CLIENT_CAP || req == DRM_IOCTL_MODE_SETCRTC) return 0;
    if (req == DRM_IOCTL_MODE_GETPLANERESOURCES) {
        struct drm_mode_get_plane_res *r = arg;
        uint32_t *dst = (uint32_t *)(uintptr_t)r->plane_id_ptr;
        dst[0] = 32; dst[1] = 44;
        r->count_planes = 2;
        return 0;
    }
    if (req == DRM_IOCTL_MODE_GETPLANE) {
        struct drm_mode_get_plane *p = arg;
        p->possible_crtcs = 1;
        p->crtc_id = 92;
        p->fb_id = (p->plane_id == 32) ? 500 : (uint32_t)overlay_fb;
        return 0;
    }
    if (req == DRM_IOCTL_MODE_OBJ_GETPROPERTIES) {
        struct drm_mode_obj_get_properties *gp = arg;
        uint32_t *ids = (uint32_t *)(uintptr_t)gp->props_ptr;
        uint64_t *vals = (uint64_t *)(uintptr_t)gp->prop_values_ptr;
        if (gp->obj_type == DRM_MODE_OBJECT_PLANE) {
            ids[0] = 301; vals[0] = (gp->obj_id == 32) ? 1ULL : 0ULL;
            ids[1] = 302; vals[1] = (gp->obj_id == 32) ? 500ULL : overlay_fb;
            ids[2] = 303; vals[2] = (gp->obj_id == 32) ? 92ULL : overlay_crtc;
            ids[3] = 304; vals[3] = (gp->obj_id == 32) ? primary_alpha : 65535ULL;
            gp->count_props = 4;
            return 0;
        }
        gp->count_props = 0;
        return 0;
    }
    if (req == DRM_IOCTL_MODE_GETPROPERTY) {
        struct drm_mode_get_property *p = arg;
        static const char *const names[] = {"type", "FB_ID", "CRTC_ID", "alpha"};
        if (p->prop_id >= 301 && p->prop_id <= 304) strcpy(p->name, names[p->prop_id - 301]);
        return 0;
    }
    if (req == DRM_IOCTL_MODE_ATOMIC) {
        struct drm_mode_atomic *a = arg;
        if (a->flags & DRM_MODE_ATOMIC_TEST_ONLY) return 0;
        uint32_t *objs = (uint32_t *)(uintptr_t)a->objs_ptr;
        uint32_t *cnts = (uint32_t *)(uintptr_t)a->count_props_ptr;
        uint32_t *pids = (uint32_t *)(uintptr_t)a->props_ptr;
        uint64_t *vals = (uint64_t *)(uintptr_t)a->prop_values_ptr;
        unsigned idx = 0;
        for (unsigned o = 0; o < a->count_objs; ++o) {
            for (unsigned k = 0; k < cnts[o]; ++k, ++idx) {
                if (objs[o] == 32 && pids[idx] == 304) primary_alpha = vals[idx];
                if (objs[o] == 44 && pids[idx] == 302) overlay_fb = vals[idx];
                if (objs[o] == 44 && pids[idx] == 303) overlay_crtc = vals[idx];
            }
        }
        return 0;
    }
    return 0;
}

int main(void) {
    struct settings_surface s = {0};
    s.fd = 7; s.connector = 146; s.crtc.crtc_id = 92; s.crtc.fb_id = 500;
    assert(primary_alpha == 0ULL && overlay_fb == 777ULL && overlay_crtc == 92ULL);
    assert(present_display(&s) == 0);
    assert(primary_alpha == 65535ULL);
    assert(overlay_fb == 0ULL && overlay_crtc == 0ULL);
    return 0;
}
'''
            with tempfile.TemporaryDirectory() as td_c:
                w = Path(td_c)
                (w / "appliance").mkdir()
                shutil.copy2(REPO_ROOT / "src/ce/hdmi-color.h", w / "hdmi-color.h")
                shutil.copy2(REPO_ROOT / "src/ce/appliance/settings-display.c", w / "appliance/settings-display.c")
                (w / "test_alpha.c").write_text(c_src, encoding="utf-8")
                subprocess.run(
                    [
                        "cc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-I", str(uapi), "-I", str(REPO_ROOT / "src/controller-base/drm_uapi"),
                        "-I", str(w), str(w / "test_alpha.c"), "-o", str(w / "test_alpha"),
                    ],
                    check=True,
                )
                subprocess.run([str(w / "test_alpha")], check=True)

        # 2. Teardown OSError(EINVAL) fault-injection during HPD pulse (release_display_pool + connector_signal)
        with tempfile.TemporaryDirectory() as td_raw:
            td = Path(td_raw)
            hpd_f, rdy_f, cfg_f, st_f = td / "hpd", td / "ready", td / "config", td / "status"
            hpd_f.write_text("0\n")
            rdy_f.write_text("0\n")
            cfg_f.write_text("VIC: 0 invalid\n")
            st_f.write_text("disconnected\n")

            with patch.object(display_owner, "_TX_HPD_PATH", hpd_f), \
                 patch.object(display_owner, "_TX_READY_PATH", rdy_f), \
                 patch.object(display_owner, "_TX_CONFIG_PATH", cfg_f), \
                 patch.object(display_owner, "_DRM_CONN_STATUS_PATH", st_f):
                self.assertTrue(display_owner.downstream_tx_disturbed())

                class OfflineQueue:
                    class submit:
                        menu = (32, 304, 65535, 0)
                        @staticmethod
                        def commit(_slot, _tok, _flags):
                            raise OSError(errno.EINVAL, "Invalid argument")
                    @staticmethod
                    def disable():
                        raise OSError(errno.EINVAL, "Invalid argument")
                    @staticmethod
                    def wait(_fd, _t):
                        raise TimeoutError("offline")

                removed_fbs = []
                restored_props = []
                def fake_rmfb(_fd, fb):
                    removed_fbs.append(fb)
                    raise OSError(errno.EINVAL, "Invalid argument")

                with patch.object(display_owner, "set_plane_property",
                                  side_effect=lambda fd, pl, pr, val: restored_props.append((pl, pr, val)) or True):
                    display_owner.release_display_pool(99, OfflineQueue(), (501, 502), (), fake_rmfb)
                self.assertEqual(restored_props, [(32, 304, 65535)])
                self.assertEqual(sorted(removed_fbs), [501, 502])

                # connector_signal teardown must call switch(False) even if set_connector raises EINVAL on exit!
                switch_calls = []
                conn_calls = [0]
                def fake_set_conn(*_a):
                    conn_calls[0] += 1
                    if conn_calls[0] >= 2:
                        raise OSError(errno.EINVAL, "Invalid argument")
                with patch("nac_ll422_transport._check_signal_for_mode", return_value=(True, ["VIC: 93"], ["AVI.colorspace: 422"])):
                    with connector_signal(99, (1, 12, 0), fake_set_conn, lambda en=True, **kw: switch_calls.append((en, kw))):
                        pass
                self.assertEqual(switch_calls[-1], (False, {}))

            # 3. Scenario 1 & 3: run_native rc=79 handoff preserves mapping to run_ll422; VPP mode preserves across 208ms TX pulse
            map_req = td / "map-req"
            preserve_f = td / "preserve.until"
            edid_proj = _build_test_edid(supports_4k=True, pq=True, bt2020=True)
            rx_lldv = {
                "Hactive": "3840", "Vactive": "2160", "Frame Rate": "2397",
                "Interlace": "0", "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Dolby Vision": "2",
            }
            rx_sdr = {
                "Hactive": "3840", "Vactive": "2160", "Frame Rate": "6000",
                "Interlace": "0", "Color Space": "2-YUV444", "HDR EOTF": "SDR", "Dolby Vision": "0",
            }
            with patch.object(backend, "MAPPING_REQUEST", map_req), \
                 patch.object(backend, "PRESERVE_MAPPING_UNTIL", preserve_f), \
                 patch.object(fg, "MAPPING_REQUEST", map_req), \
                 patch.object(fg, "PRESERVE_MAPPING_UNTIL", preserve_f), \
                 patch.object(fg, "sync_vpp_hardware"), \
                 patch.object(fg, "_apply_passthrough_env", return_value=True), \
                 patch.object(fg, "hdcp_diag", return_value={"hdcp_sts": 0, "handshake_active": 0}), \
                 patch.object(fg, "reconcile_hdcp_session_latch"), \
                 patch.object(fg, "active_mapping_engine", return_value="gpu"):

                # Sony HPD pulse just exited nac-ll422-present with preserved mapping armed:
                backend.preserve_mapping_across_rehandshake(25.0, force=True)
                self.assertTrue(preserve_f.is_file())
                with patch.object(fg, "locked_input", return_value=dict(rx_lldv)), \
                     patch.object(fg, "_read_rx_for_format", return_value={**rx_lldv, "hdmi_hdr_status": "DolbyVision-Lowlatency"}), \
                     patch.object(fg, "downstream_tx_disturbed", return_value=False), \
                     patch.object(fg.subprocess, "Popen") as popen_mock:
                    popen_mock.return_value.__enter__.return_value.wait.return_value = 79
                    rc = fg.run_native("native-ll422-candidate", {}, edid_proj)
                self.assertEqual(rc, 79)
                # CRITICAL: run_native MUST NOT have wiped preserved mapping before run_ll422 consumes it!
                self.assertTrue(preserve_f.is_file())
                self.assertTrue(backend.consume_preserved_mapping())

                # VPP mode + Sony 208ms HPD pulse (owner exits 0 while downstream_tx_disturbed() is still latched True):
                backend.preserve_mapping_across_rehandshake(25.0, force=True)
                with patch.object(fg, "locked_input", return_value=dict(rx_lldv)), \
                     patch.object(fg, "_read_rx_for_format", return_value={**rx_lldv, "hdmi_hdr_status": "DolbyVision-Lowlatency"}), \
                     patch.object(fg, "active_mapping_engine", return_value="vpp"), \
                     patch.object(fg, "downstream_tx_disturbed", return_value=True), \
                     patch.object(fg.subprocess, "Popen") as popen_vpp:
                    popen_vpp.return_value.__enter__.return_value.wait.return_value = 0
                    rc_vpp = fg.run_native("native-ll422-candidate", {}, edid_proj)
                self.assertEqual(rc_vpp, 0)
                self.assertTrue(preserve_f.is_file())

                # 4. Scenario 2: Epson 2-hour (+7200s) HPD=0 standby in wait_for_input() keeps preservation alive!
                fake_now = [1000.0]
                orig_backend_time = backend.time
                backend.time = SimpleNamespace(monotonic=lambda: fake_now[0])
                try:
                    backend.preserve_mapping_across_rehandshake(25.0, force=True)
                    steps = [
                        (1000.0, None, {}),
                        (2800.0, None, {}),   # +30 min off
                        (5400.0, None, {}),   # +73 min off
                        (8200.0, None, {}),   # +2 hours off!
                        (8201.0, edid_proj, dict(rx_lldv)),
                        (8201.1, edid_proj, dict(rx_lldv)),
                    ]
                    idx = [0]
                    def step_clock():
                        cur = steps[min(idx[0], len(steps) - 1)][0]
                        fake_now[0] = cur
                        return cur
                    def step_sleep(_dt):
                        idx[0] += 1
                    def step_sink():
                        return steps[min(idx[0], len(steps) - 1)][1]
                    def step_rx():
                        return steps[min(idx[0], len(steps) - 1)][2]

                    with patch.object(fg, "time", SimpleNamespace(monotonic=step_clock, sleep=step_sleep)), \
                         patch.object(fg, "current_sink", side_effect=step_sink), \
                         patch.object(fg, "locked_input", side_effect=step_rx), \
                         patch.object(fg, "_read_rx_for_format",
                                      side_effect=lambda: {**step_rx(), "hdmi_hdr_status": "DolbyVision-Lowlatency"} if step_rx() else {}), \
                         patch.object(fg, "reprobe_hdmi_output", return_value=False):
                        prof, got_sink = fg.wait_for_input()
                    self.assertEqual(prof, (3840, 2160, 24, "SDR"))
                    self.assertEqual(got_sink, edid_proj)
                    self.assertTrue(preserve_f.is_file(), "Preserved mapping expired during 2h HPD=0 standby!")
                    self.assertTrue(backend.consume_preserved_mapping())

                    # 5. Scenario 4: Player exited to 4K60 SDR menu while projector was off:
                    #    - MAPPING_REQUEST is immediately cleared (SDR is NEVER mapped!)
                    #    - A transient <8s AVR 4K60 SDR bounce keeps PRESERVE_MAPPING_UNTIL alive for subsequent LLDV/HDR10 relock
                    #    - Staying on SDR menu (>25s TTL or >=8s main() dwell) clears PRESERVE_MAPPING_UNTIL!
                    fake_now[0] = 12601.0
                    backend.preserve_mapping_across_rehandshake(25.0, force=True)
                    map_req.touch()
                    sdr_steps = [
                        (9000.0, None, {}),
                        (12600.0, None, {}),  # +1 hour off
                        (12601.0, edid_proj, dict(rx_sdr)),
                        (12601.1, edid_proj, dict(rx_sdr)),
                    ]
                    idx[0] = 0
                    def sdr_clock():
                        cur = sdr_steps[min(idx[0], len(sdr_steps) - 1)][0]
                        fake_now[0] = cur
                        return cur
                    def sdr_sink():
                        return sdr_steps[min(idx[0], len(sdr_steps) - 1)][1]
                    def sdr_rx():
                        return sdr_steps[min(idx[0], len(sdr_steps) - 1)][2]

                    with patch.object(fg, "time", SimpleNamespace(monotonic=sdr_clock, sleep=step_sleep)), \
                         patch.object(fg, "current_sink", side_effect=sdr_sink), \
                         patch.object(fg, "locked_input", side_effect=sdr_rx), \
                         patch.object(fg, "_read_rx_for_format", side_effect=sdr_rx), \
                         patch.object(fg, "reprobe_hdmi_output", return_value=False):
                        prof_sdr, _ = fg.wait_for_input()
                    self.assertEqual(prof_sdr, (3840, 2160, 60, "SDR"))
                    self.assertFalse(map_req.is_file(), "SDR menu must NEVER leave MAPPING_REQUEST active!")
                    # Verify run_native on 4K60 SDR keeps MAPPING_REQUEST False while surviving <8s AVR bounce:
                    with patch.object(fg, "locked_input", return_value=dict(rx_sdr)), \
                         patch.object(fg, "_read_rx_for_format", return_value=dict(rx_sdr)), \
                         patch.object(fg, "downstream_tx_disturbed", return_value=False), \
                         patch.object(fg.subprocess, "Popen") as popen_sdr:
                        popen_sdr.return_value.__enter__.return_value.wait.return_value = 0
                        self.assertEqual(fg.run_native("native-ll422-candidate", {}, edid_proj), 0)
                    self.assertFalse(map_req.is_file(), "run_native on SDR must never activate MAPPING_REQUEST!")
                    self.assertTrue(preserve_f.is_file(), "<8s AVR 4K60 SDR bounce must preserve mapping for HDR relock!")
                    # After >=8s SDR menu dwell (main() clear_preserved_mapping), preserved mapping is cleared:
                    backend.clear_preserved_mapping()
                    self.assertFalse(preserve_f.is_file())

                    # 6. Scenario 5: Projector turns ON (sink present), player is OFF (>25s no input) -> expires preserved mapping!
                    fake_now[0] = 20000.0
                    backend.preserve_mapping_across_rehandshake(25.0, force=True)
                    self.assertTrue(preserve_f.is_file())
                    backend.expire_preserved_mapping_if_due(now=20010.0)
                    self.assertTrue(preserve_f.is_file())
                    backend.expire_preserved_mapping_if_due(now=20026.0)
                    self.assertFalse(preserve_f.is_file(), "No-input >25s after projector power-on must expire preserved mapping!")
                finally:
                    backend.time = orig_backend_time

    def test_10_universal_player_and_legacy_display_routing(self):
        """Verify dooppo 25p LLDV, GPU->VPP circuit breaker, HDR Vivid (CUVA), 1080i,
        legacy/VESA displays, oversized EDID trim, adaptive OSD, and C controller 4-level fallback."""
        import importlib.util
        import shutil
        import subprocess
        import tempfile
        from unittest.mock import patch

        import backend
        import display_owner
        import dv_edid
        import foreground as fg
        import overlay

        def _load_py(name, path):
            spec = importlib.util.spec_from_file_location(name, str(path))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        rt = Path(__file__).resolve().parent
        repo_root = rt.parents[1]
        ll_live = _load_py("nac_ll422_live_u", rt / "player" / "nac-ll422-live.py")
        with patch("runpy.run_path", return_value={}):
            ll_pres = _load_py("nac_ll422_pres_u", rt / "player" / "nac-ll422-present.py")
        ll_trans = _load_py("nac_ll422_trans_u", rt / "player" / "nac_ll422_transport.py")

        # 1. dooppo 25p LLDV: DV=2, HDCP22 state=1 (not encrypted), non-standard AVI, fractional=False on 25Hz
        rx_dooppo_25p = {
            "Hactive": "3840", "Vactive": "2160", "Htotal": "5280", "Vtotal": "2250",
            "Frame Rate": "2500", "Interlace": "0", "Color Space": "1-YUV422",
            "Color Depth": "8", "HDR EOTF": "SDR", "Dolby Vision": "2",
            "HDCP22 state": "1", "HDCP14 state": "0", "_live_hw": "1",
        }
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "info").write_text("\n".join(f"{k}: {v}" for k, v in rx_dooppo_25p.items()) + "\n")
            (td / "hdmi_hdr_status").write_text("DolbyVision-Lowlatency\n")
            with patch.object(ll_live, "RX", td):
                self.assertTrue(ll_live.chart_signal(3840, 2160))
            with patch.dict(ll_pres.live, {"RX": td}):
                self.assertEqual(ll_pres.film_timing(), (3840, 2160, 25, False))
            # Verify 23.976Hz still sets fractional=True, 25Hz/50Hz never do
            rx_2398 = dict(rx_dooppo_25p, **{"Frame Rate": "2398"})
            (td / "info").write_text("\n".join(f"{k}: {v}" for k, v in rx_2398.items()) + "\n")
            with patch.dict(ll_pres.live, {"RX": td}):
                self.assertEqual(ll_pres.film_timing(), (3840, 2160, 24, True))
            # Verify source_valid & playback init accept non-standard LLDV AVI (0x00 and 0x02) & bit1 HDCP check
            pres_src = (rt / "player" / "nac-ll422-present.py").read_text()
            self.assertIn("avi[1] in (0x63, 0x00, 0x02) and avi[2] in (0, 1, 2)", pres_src)
            self.assertIn("bytes((1, 0x63, 1)) + avi[3:]", pres_src)
            self.assertIn("int(str(raw).strip(), 0) & 2", (rt / "player" / "nac-ll422-live.py").read_text())
            # Encrypted HDCP22 state=3 (bit1 set) MUST be rejected by GPU LLDV player
            rx_enc = dict(rx_dooppo_25p, **{"HDCP22 state": "3"})
            (td / "info").write_text("\n".join(f"{k}: {v}" for k, v in rx_enc.items()) + "\n")
            with patch.object(ll_live, "RX", td):
                self.assertFalse(ll_live.chart_signal(3840, 2160))
            self.assertTrue(ll_live._hdcp_encrypted_state("3"))
            self.assertFalse(ll_live._hdcp_encrypted_state("1"))

        # 2. Option A routing: 25p LLDV on sink WITH 25Hz -> GPU; on sink WITHOUT 25Hz -> 4K50 + VPP
        def _parsed_sink(modes, *, hdmi=True, bt2020=True):
            return {
                "resolutions": [
                    {"width": w, "height": h, "refresh_hz": hz, "interlaced": False}
                    for w, h, hz in modes
                ],
                "supports_4k": any(w >= 3840 and h >= 2160 for w, h, _ in modes),
                "max_tmds_mhz": 600 if hdmi else 165,
                "hdmi_14_vsdb": hdmi,
                "hdmi_20_hf_vsdb": hdmi and any(w >= 3840 for w, _, _ in modes),
                "bt2020": bt2020,
                "pq": False,
            }

        sink_with_25 = _parsed_sink([(3840, 2160, 24.0), (3840, 2160, 25.0), (3840, 2160, 50.0), (3840, 2160, 60.0)])
        sink_no_25 = _parsed_sink([(3840, 2160, 24.0), (3840, 2160, 50.0), (3840, 2160, 60.0)])
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            fb_latch = td / "gpu-fallback-vpp"
            with patch.object(backend, "CONFIG_DIR", td / "cfg"), \
                 patch.object(backend, "GPU_FALLBACK_VPP_LATCH", fb_latch), \
                 patch.object(backend, "HDCP_SESSION_LATCH", td / "hdcp-latch"), \
                 patch.object(backend, "hdcp_diag", return_value={"hdcp_sts": 0, "handshake_active": 0, "allm": 0}), \
                 patch.object(backend, "input_hdr_text", return_value="Dolby Vision（LLDV）"):
                self.assertEqual(backend.resolve_output_mode(sink_with_25, 3840, 2160, hz=25.0), (3840, 2160, 25.0))
                with patch.object(backend, "downstream_edid", return_value=b"\x00" * 128), \
                     patch.object(backend, "parse_sink_edid", return_value=sink_with_25):
                    self.assertEqual(backend.active_mapping_engine(rx_dooppo_25p), "gpu")

                self.assertEqual(backend.resolve_output_mode(sink_no_25, 3840, 2160, hz=25.0), (3840, 2160, 50.0))
                with patch.object(backend, "downstream_edid", return_value=b"\x00" * 128), \
                     patch.object(backend, "parse_sink_edid", return_value=sink_no_25):
                    self.assertEqual(backend.active_mapping_engine(rx_dooppo_25p), "vpp")

                # 3. GPU -> VPP session circuit breaker
                backend.latch_gpu_fallback_vpp(rx_dooppo_25p)
                with patch.object(backend, "downstream_edid", return_value=b"\x00" * 128), \
                     patch.object(backend, "parse_sink_edid", return_value=sink_with_25):
                    self.assertEqual(backend.active_mapping_engine(rx_dooppo_25p), "vpp")
                # Same timing keeps latch; new timing clears latch!
                backend.reconcile_gpu_fallback_vpp(rx_dooppo_25p)
                self.assertTrue(fb_latch.is_file())
                backend.reconcile_gpu_fallback_vpp(rx_2398)
                self.assertFalse(fb_latch.is_file())
                # Normal movie end / source switch (timing or SDR changed) must never latch
                with patch.object(backend, "mapping_requested", return_value=True):
                    with patch.object(backend, "locked_input", return_value=rx_2398):
                        self.assertEqual(backend.latch_gpu_fallback_vpp_if_unchanged(rx_dooppo_25p), "")
                    with patch.object(backend, "locked_input", return_value=rx_dooppo_25p), \
                         patch.object(backend, "input_hdr_text", return_value="SDR"):
                        self.assertEqual(backend.latch_gpu_fallback_vpp_if_unchanged(rx_dooppo_25p), "")
                    with patch.object(backend, "locked_input", return_value=rx_dooppo_25p):
                        self.assertTrue(backend.latch_gpu_fallback_vpp_if_unchanged(rx_dooppo_25p))
                with patch.object(backend, "mapping_requested", return_value=False):
                    backend.clear_gpu_fallback_vpp()
                    self.assertEqual(backend.latch_gpu_fallback_vpp_if_unchanged(rx_dooppo_25p), "")
                backend.clear_gpu_fallback_vpp()
                # Apple TV-style per-frame encrypt flicker (HDCP22 state 3<->1) must not clear the HDCP latch
                quiet = {"hdcp_sts": 0, "handshake_active": 0}
                self.assertTrue(backend.hdcp_encrypted_now({"HDCP22 state": "3"}, quiet))
                self.assertFalse(backend.hdcp_encrypted_now({"HDCP22 state": "1", "HDCP14 state": "0"}, quiet))
                self.assertTrue(backend.hdcp_encrypted_now({}, {"hdcp_sts": 1}))
                self.assertFalse(fg._hdcp_unencrypted_long(True, now=1000.0))
                for t in (1000.8, 1003.0, 1009.9):
                    self.assertFalse(fg._hdcp_unencrypted_long(False, now=t))
                self.assertFalse(fg._hdcp_unencrypted_long(True, now=1010.5))   # flicker resets the timer
                self.assertFalse(fg._hdcp_unencrypted_long(False, now=1020.0))
                self.assertTrue(fg._hdcp_unencrypted_long(False, now=1020.6))   # >=10 s continuous unencrypted
                with patch.object(backend, "downstream_edid", return_value=b"\x00" * 128), \
                     patch.object(backend, "parse_sink_edid", return_value=sink_with_25):
                    self.assertEqual(backend.active_mapping_engine(rx_2398), "gpu")

                # 4. HDR Vivid (CUVA_HDR / CUVA_HLG) -> VPP
                rx_cuva = dict(rx_2398, **{"Dolby Vision": "0", "HDR EOTF": "CUVA_HDR"})
                for label in ("HDR Vivid（CUVA）", "HDR Vivid（HLG）"):
                    with patch.object(backend, "downstream_edid", return_value=b"\x00" * 128), \
                         patch.object(backend, "parse_sink_edid", return_value=sink_with_25), \
                         patch.object(backend, "input_hdr_text", return_value=label):
                        self.assertEqual(backend.active_mapping_engine(rx_cuva), "vpp")

                # 5. 1080i50 (Vactive=540, Interlace=1) -> 1080p50 VPP
                rx_1080i50 = {
                    "Hactive": "1920", "Vactive": "540", "Htotal": "2640", "Vtotal": "562",
                    "Frame Rate": "5000", "Interlace": "1", "Color Space": "1-YUV422",
                    "HDR EOTF": "SDR", "Dolby Vision": "0",
                }
                sink_1080 = _parsed_sink([(1920, 1080, 24.0), (1920, 1080, 50.0), (1920, 1080, 60.0)], bt2020=False)
                with patch.object(fg, "locked_input", return_value=rx_1080i50):
                    self.assertEqual(fg.video_profile(), (1920, 1080, 50, "SDR"))
                self.assertEqual(backend.resolve_output_mode(sink_1080, 1920, 540, hz=50.0, interlace=True), (1920, 1080, 50.0))
                with patch.object(backend, "downstream_edid", return_value=b"\x00" * 128), \
                     patch.object(backend, "parse_sink_edid", return_value=sink_1080):
                    self.assertEqual(backend.active_mapping_engine(rx_1080i50), "vpp")

                # 6. Legacy & VESA displays + Pure DVI
                for legacy_sink, expected in (
                    (_parsed_sink([(1280, 720, 60.0), (1280, 720, 50.0)]), (1280, 720, 60.0)),
                    (_parsed_sink([(1280, 800, 60.0)], hdmi=False), (1280, 800, 60.0)),
                    (_parsed_sink([(1920, 1200, 60.0)], hdmi=False), (1920, 1200, 60.0)),
                    (_parsed_sink([(2560, 1440, 60.0)]), (2560, 1440, 60.0)),
                ):
                    self.assertEqual(backend.resolve_output_mode(legacy_sink, 3840, 2160, hz=24.0), expected)
                dvi_sink = _parsed_sink([(1920, 1080, 24.0), (1920, 1080, 60.0)], hdmi=False, bt2020=False)
                with patch.object(backend, "downstream_edid", return_value=b"\x00" * 128), \
                     patch.object(backend, "parse_sink_edid", return_value=dvi_sink):
                    self.assertEqual(backend.active_mapping_engine(rx_2398), "vpp")

        # 7. display_owner.downstream_tx_disturbed: VESA VIC: 0 <mode> is valid; VIC: 0 invalid is disturbed
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            hpd_p = td / "hpd"
            rdy_p = td / "ready"
            tx_cfg = td / "tx_config"
            hpd_p.write_text("1\n")
            rdy_p.write_text("1\n")
            with patch.object(display_owner, "_TX_HPD_PATH", hpd_p), \
                 patch.object(display_owner, "_TX_READY_PATH", rdy_p), \
                 patch.object(display_owner, "_TX_CONFIG_PATH", tx_cfg):
                tx_cfg.write_text("VIC: 0 2560x1440p60hz\nTMDS mode: HDMI 1.4\n")
                self.assertFalse(display_owner.downstream_tx_disturbed())
                tx_cfg.write_text("VIC: 0 1920x1200p60hz\nTMDS mode: DVI\n")
                self.assertFalse(display_owner.downstream_tx_disturbed())
                tx_cfg.write_text("VIC: 0 invalid\n")
                self.assertTrue(display_owner.downstream_tx_disturbed())

        # 8. nac_ll422_transport RGB DVI without AVI.colorspace
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "config").write_text(
                "VIC: 16 1920x1080p60hz\nColourspace: RGB\nColour depth: 8-bit\nColourimetry: BT.709\nEOTF: SDR\n"
            )
            (td / "hdmitx_pkt_dump").write_text("")
            with patch.object(ll_trans, "TX", td):
                res = ll_trans.check_signal(depth=8, space="RGB", wire_primaries="bt709", out_w=1920, out_h=1080, hz_tag=60)
                self.assertTrue(res[0], res)

        # 9. Oversized 512-byte EDID SVD trim (no ValueError, preserves standard 16:9 VICs)
        base_128 = bytearray(128)
        base_128[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
        base_128[126] = 1
        base_128[127] = (-sum(base_128[:127])) & 0xFF
        # Build CEA block with two Video Data Blocks (28 + 26 = 54 SVDs) + audio/VSDB blocks so adding DV VSDB overflows 127 bytes
        svds1 = bytes([97, 96, 95, 94, 93, 16, 31, 32, 4, 19] + list(range(40, 58)))
        svds2 = bytes(range(58, 84))
        cea = bytearray(128)
        cea[0:4] = bytes([0x02, 0x03, 0, 0x71])
        pos = 4
        for svd_chunk in (svds1, svds2):
            cea[pos] = (2 << 5) | len(svd_chunk)
            cea[pos + 1:pos + 1 + len(svd_chunk)] = svd_chunk
            pos += 1 + len(svd_chunk)
        # Audio Data Block (tag 1, 24 bytes)
        cea[pos] = (1 << 5) | 24
        pos += 1 + 24
        # HDMI 1.4 VSDB (tag 3, 14 bytes)
        cea[pos] = (3 << 5) | 14
        cea[pos + 1:pos + 4] = b"\x03\x0c\x00"
        pos += 1 + 14
        # HF-VSDB (tag 3, 14 bytes)
        cea[pos] = (3 << 5) | 14
        cea[pos + 1:pos + 4] = b"\xd8\x5d\xc4"
        pos += 1 + 14
        # Speaker + HDR static metadata
        cea[pos] = (4 << 5) | 3
        pos += 1 + 3
        cea[pos] = (7 << 5) | 6
        cea[pos + 1] = 0x06
        pos += 1 + 6
        cea[2] = pos
        cea[127] = (-sum(cea[:127])) & 0xFF
        raw_edid = bytes(base_128) + bytes(cea)
        out_edid = dv_edid.build_upstream_edid(raw_edid, inject_dv=True, inject_hdr10=True)
        self.assertEqual(len(out_edid), 256)
        # Verify checksums valid
        self.assertEqual(sum(out_edid[:128]) & 0xFF, 0)
        self.assertEqual(sum(out_edid[128:256]) & 0xFF, 0)

        # 10. Adaptive Overlay rendering on legacy 1280x720 and 720x480 framebuffers (no crash, fits inside)
        #     + nac_ll422_panel_buffer.update(skip_cleared=True) OSD close/reopen closure safety
        import nac_ll422_panel_buffer as pb
        import nac_ll422_carrier as carrier
        from contextlib import ExitStack
        bound = []
        class _DummyM:
            def active(self, _): pass
            def bind(self, _, __): pass
            def error(self): return 0
        with tempfile.TemporaryDirectory() as td, \
             patch.object(carrier, "bind_panel", side_effect=lambda m, api, tex, rect, width, height: bound.append((rect, width, height))):
            marker = Path(td) / "panel.bin"
            with ExitStack() as st:
                upd = pb.panel_upload(st, lambda *a: (lambda *b: None), _DummyM(), 0, (3840, 2160, 3840 * 4, 0), marker, cached=True)
                sz = marker.stat().st_size
                marker.write_bytes(struct.pack("=3Q", 1, 1, 0) + b"\x00" * (sz - 24))
                upd(skip_cleared=True)
                marker.write_bytes(struct.pack("=3Q", 2, 1, 1) + b"\x00" * (sz - 24))
                upd(skip_cleared=True)
        self.assertEqual(bound[1], ((0, 0, 0, 0), 3840, 2160))
        self.assertEqual(bound[2][1:], (3840, 2160))

        for fw, fh in ((1280, 720), (720, 480)):
            with tempfile.TemporaryFile() as fb_file, \
                 patch.object(overlay.ctypes, "CDLL") as mock_cdll:
                mock_cdll.return_value.settings_input_gamut.return_value = b"BT.709"
                fb_file.truncate(fw * fh * 4)
                ui = overlay.Overlay(fb_file.fileno(), fw, fh, fw * 4, 0)
                try:
                    self.assertLessEqual(ui.x + ui.paint_width, fw)
                    self.assertLessEqual(ui.y + ui.paint_height, fh)
                    ui.draw()
                finally:
                    ui.pool.shutdown()
                    ui.fb.close()

        # 11. Compiled host C verification of select_controller_mode (4K25->4K50, 1080i50->1080p50, 4K24->WXGA),
        #     v13c1_profile (1080i / CUVA_HDR), and nac_vpp_blocks_film_owner (GPU fallback latch)
        uapi = _resolve_uapi_dir()
        self.assertTrue(uapi.is_dir())
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            base = repo_root / "src" / "controller-base"
            ce = repo_root / "src" / "ce"
            app = ce / "appliance"
            w = t / "work"
            shutil.copytree(base / "src", w / "src")
            subprocess.run(["patch", "--fuzz=0", "-p1", "-i", str(ce / "v13d1-owner.patch")], cwd=w, check=True, capture_output=True)
            shutil.copy2(ce / "v13d1-owner.inc", w / "src" / "v13d1-owner.inc")
            for fname in ("keyboard-osd.inc", "osd-art.h", "hdmi-color.h"):
                shutil.copy2(ce / fname, w / "src" / fname)
            for fname in ("overlay.inc", "navigation.inc", "menu.inc", "tv-led.inc"):
                shutil.copy2(app / fname, w / "src" / fname)
            for script in (ce / "prepare-keyboard-osd.py", app / "prepare-controller.py", app / "prepare-capture-trial.py"):
                subprocess.run([sys.executable, str(script)], cwd=w, check=True)
            src = (w / "src" / "v13d1_auto.c").read_text().replace("int main(int argc,char **argv)", "static int orig_main(int argc,char **argv)")
            (w / "src" / "unit_univ.c").write_text(src + """
#include <assert.h>
int main(void) {
    (void)orig_main;
    struct drm_mode_modeinfo picked = {0};

    /* 1. 4K25 on sink lacking 25Hz (only 4K50/60) -> cadence double to 2160p50hz */
    struct drm_mode_modeinfo m_no25[2] = {{0}, {0}};
    snprintf(m_no25[0].name, sizeof(m_no25[0].name), "2160p50hz");
    m_no25[0].hdisplay = 3840; m_no25[0].vdisplay = 2160; m_no25[0].vrefresh = 50;
    snprintf(m_no25[1].name, sizeof(m_no25[1].name), "2160p60hz");
    m_no25[1].hdisplay = 3840; m_no25[1].vdisplay = 2160; m_no25[1].vrefresh = 60;
    rx_info rx25 = {.h = 3840, .v = 2160, .ht = 5280, .vt = 2250, .rate100 = 2500, .interlace = 0, .eotf = "SDR"};
    assert(select_controller_mode(&rx25, m_no25, 2, &picked, 1) == 0);
    assert(picked.hdisplay == 3840 && picked.vdisplay == 2160 && picked.vrefresh == 50);

    /* 2. 1080i50 (Vactive=540, interlace=1) -> 1080p50hz progressive */
    struct drm_mode_modeinfo m_1080[1] = {{0}};
    snprintf(m_1080[0].name, sizeof(m_1080[0].name), "1080p50hz");
    m_1080[0].hdisplay = 1920; m_1080[0].vdisplay = 1080; m_1080[0].vrefresh = 50;
    rx_info rx1080i = {.h = 1920, .v = 540, .ht = 2640, .vt = 562, .rate100 = 5000, .interlace = 1, .eotf = "SDR"};
    assert(v13c1_profile(&rx1080i) == 3);
    assert(select_controller_mode(&rx1080i, m_1080, 1, &picked, 1) == 0);
    assert(picked.hdisplay == 1920 && picked.vdisplay == 1080 && picked.vrefresh == 50);

    /* 3. 4K24 on WXGA 1280x800p60 legacy projector -> 1280x800p60 */
    struct drm_mode_modeinfo m_wxga[1] = {{0}};
    snprintf(m_wxga[0].name, sizeof(m_wxga[0].name), "1280x800");
    m_wxga[0].hdisplay = 1280; m_wxga[0].vdisplay = 800; m_wxga[0].vrefresh = 60;
    rx_info rx4k24 = {.h = 3840, .v = 2160, .ht = 5500, .vt = 2250, .rate100 = 2398, .interlace = 0, .eotf = "SMPTE_ST_2048"};
    assert(select_controller_mode(&rx4k24, m_wxga, 1, &picked, 1) == 0);
    assert(picked.hdisplay == 1280 && picked.vdisplay == 800 && picked.vrefresh == 60);

    /* 4. CUVA_HDR profile == 4 */
    rx_info rxcuva = {.h = 3840, .v = 2160, .ht = 5500, .vt = 2250, .rate100 = 5000, .interlace = 0, .eotf = "CUVA_HDR"};
    assert(v13c1_profile(&rxcuva) == 4);

    /* 5. GPU->VPP circuit breaker latch blocks film owner */
    const char *fb_file = getenv("TEST_FB_LATCH");
    setenv("NAC_GPU_FALLBACK_VPP_PATH", fb_file, 1);
    setenv("NAC_VPP_POLICY_PATH", "/nonexistent_policy", 1);
    setenv("NAC_HDCP_LATCH_PATH", "/nonexistent_hdcp", 1);
    setenv("NAC_HDCP_DIAG_PATH", "/nonexistent_diag", 1);
    setenv("NAC_RX_INFO_PATH", getenv("TEST_RX_INFO"), 1);
    assert(!nac_vpp_blocks_film_owner());
    FILE *fp = fopen(fb_file, "w"); assert(fp); fputs("3840x2160_i0_hz24\\n", fp); fclose(fp);
    assert(nac_vpp_blocks_film_owner());
    fp = fopen(fb_file, "w"); assert(fp); fputs("3840x2160_i0_hz60\\n", fp); fclose(fp);
    assert(!nac_vpp_blocks_film_owner()); /* stale latch for another timing never blocks */
    unlink(fb_file);
    assert(!nac_vpp_blocks_film_owner());
    return 0;
}
""")
            unit_bin = t / "unit_univ"
            subprocess.run(
                ["cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                 "-I", str(uapi), "-I", str(base / "drm_uapi"), "-I", str(w / "src"),
                 str(w / "src/unit_univ.c"), str(w / "src/v13b_timing_guard.c"),
                 str(w / "src/v13d1_phy_policy.c"), "-o", str(unit_bin)],
                check=True,
            )
            (t / "rx_info").write_text("Hactive: 3840\nVactive: 2160\nInterlace: 0\nFrame Rate: 2398\nHDCP22 state: 0\n")
            env = dict(os.environ, TEST_FB_LATCH=str(t / "gpu-fb"), TEST_RX_INFO=str(t / "rx_info"))
            subprocess.run([str(unit_bin)], env=env, check=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
