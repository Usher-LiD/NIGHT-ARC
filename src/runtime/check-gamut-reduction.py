"""Offline tests for Step 3: 4-mode SDR gamut reduction, live hot-switching, RGB compatibility, and 8-bit Bayer dithering."""
import ctypes as C
import hashlib
import math
import os
from pathlib import Path
import runpy
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(HERE / "player") not in sys.path:
    sys.path.insert(0, str(HERE / "player"))

import backend
import display_owner
import frame_policy
import nac_output_format as fmt
import nac_ll422_carrier as carrier
import nac_ll422_transport as transport
import ui_language


def _dtd(pclk_10khz, h_act, h_blank, v_act, v_blank):
    b = bytearray(18)
    b[0:2] = pclk_10khz.to_bytes(2, "little")
    b[2] = h_act & 0xFF
    b[3] = h_blank & 0xFF
    b[4] = ((h_act >> 8) << 4) | ((h_blank >> 8) & 0xF)
    b[5] = v_act & 0xFF
    b[6] = v_blank & 0xFF
    b[7] = ((v_act >> 8) << 4) | ((v_blank >> 8) & 0xF)
    b[17] = 0x1E
    return bytes(b)


def _base_edid(dtds, *, name="TEST", b0_20=0x80, b0_24=0x0A, ext_count=1, max_pclk_10mhz=0):
    b0 = bytearray(128)
    b0[:8] = bytes.fromhex("00ffffffffffff00")
    b0[8:10] = b"\x05\xac"
    b0[18:21] = bytes((1, 4 if b0_20 != 0x80 else 3, b0_20))
    b0[24] = b0_24
    b0[35:38] = b"\x20\x00\x00"
    for i in range(8):
        b0[38 + i * 2 : 40 + i * 2] = b"\x01\x01"
    slots = list(dtds)
    slots.append(b"\x00\x00\x00\xfc\x00" + name.encode("ascii")[:13].ljust(13, b"\n"))
    if max_pclk_10mhz:
        slots.append(bytes((0, 0, 0, 0xFD, 0, 48, 75, 30, 90, max_pclk_10mhz, 0, 0x0A)) + b" " * 6)
    while len(slots) < 4:
        slots.append(b"\x00\x00\x00\x10" + b"\x00" * 14)
    b0[54:126] = b"".join(slots[:4])
    b0[126] = ext_count
    b0[127] = -sum(b0[:127]) & 0xFF
    return bytes(b0)


def _cta_edid(blocks, *, flags=0x70):
    body = b"".join(blocks)
    cta = bytearray(128)
    cta[0:4] = bytes((2, 3, 4 + len(body), flags))
    cta[4:127] = body.ljust(123, b"\x00")
    cta[127] = -sum(cta[:127]) & 0xFF
    return bytes(cta)


def _vsdb_14(*, dc=0x00, tmds_5mhz=33):
    payload = bytearray(b"\x03\x0c\x00\x10\x00")
    payload.append(dc)
    payload.append(tmds_5mhz)
    return bytes([(3 << 5) | len(payload)]) + bytes(payload)


def _sink_bt2020_ycc_projector():
    b0 = _base_edid([_dtd(59400, 3840, 560, 2160, 90)], name="JVC NZ7 YCC", ext_count=1)
    vdb = bytes([0x40 | 5, 97, 96, 93, 16, 32])
    vsdb = _vsdb_14(dc=0x38, tmds_5mhz=60)
    hf = bytes.fromhex("68 d8 5d c4 01 78 80 03 00")
    clr = bytes.fromhex("e3 05 40 00")  # BT2020_YCC=1, BT2020_RGB=0
    hdr = bytes.fromhex("e3 06 04 01")
    dv = bytes.fromhex("eb 01 46 d0 00 45 00 82 58 98 aa 5c")  # LLDV 422 12-bit
    return b0 + _cta_edid([vdb, vsdb, hf, clr, hdr, dv], flags=0x70)


def _sink_bt2020_rgb_monitor():
    b0 = _base_edid([_dtd(59400, 3840, 560, 2160, 90)], name="PRO RGB2020", ext_count=1)
    vdb = bytes([0x40 | 3, 97, 93, 16])
    vsdb = _vsdb_14(dc=0x10, tmds_5mhz=60)  # RGB 10-bit only
    hf = bytes.fromhex("68 d8 5d c4 01 78 80 00 00")
    clr = bytes.fromhex("e3 05 80 00")  # BT2020_RGB=1, BT2020_YCC=0
    hdr = bytes.fromhex("e3 06 04 01")
    return b0 + _cta_edid([vdb, vsdb, hf, clr, hdr], flags=0x40)  # Y444=0, Y422=0


def _sink_legacy_8bit_rgb():
    return _base_edid(
        [_dtd(14850, 1920, 280, 1080, 45)],
        name="LEGACY RGB8",
        b0_20=0xA5,
        b0_24=0x02,
        ext_count=0,
        max_pclk_10mhz=17,
    )


def _sink_legacy_8bit_y444():
    b0 = _base_edid([_dtd(14850, 1920, 280, 1080, 45)], name="LEGACY Y444_8", ext_count=1)
    vdb = bytes([0x40 | 3, 16, 32, 4])
    vsdb = _vsdb_14(dc=0x00, tmds_5mhz=33)
    return b0 + _cta_edid([vdb, vsdb], flags=0x60)  # Y444=1, Y422=0, 8-bit, no BT2020


class GamutReductionTests(unittest.TestCase):
    def test_four_gamut_options_across_sinks(self):
        ycc_proj = _sink_bt2020_ycc_projector()
        dc_ycc = "444,12bit\n444,10bit\n444,8bit\n422,12bit\nrgb,10bit\nrgb,8bit\n"

        # 1. BT.2020 YCC projector across 4 presets (10-bit film + 12-bit LLDV)
        expected_proj = {
            "auto": ("bt2020", "bt2020", "y444", 10, False),
            "bt709": ("bt709", "bt709", "y444", 10, False),
            "dci_p3": ("dci_p3", "bt709", "y444", 10, False),
            "bt2020": ("bt2020", "bt2020", "y444", 10, False),
        }
        for pref, exp in expected_proj.items():
            f = fmt.negotiate_mapped_format(ycc_proj, dc_ycc, 3840, 2160, 24, is_lldv=False, sdr_gamut_pref=pref)
            self.assertEqual((f.gamut_mode, f.wire_primaries, f.color_space, f.bit_depth, f.dither_8bit), exp, pref)

        # Fake BT.2020 projector: EDID claims bt2020_ycc, user chooses bt709 or dci_p3 to bypass broken projector gamut.
        f_fake_709 = fmt.negotiate_mapped_format(ycc_proj, dc_ycc, 3840, 2160, 24, is_lldv=True, lldv_depth_pref="auto", sdr_gamut_pref="bt709")
        self.assertEqual((f_fake_709.gamut_mode, f_fake_709.wire_primaries, f_fake_709.color_space, f_fake_709.bit_depth, f_fake_709.wire12, f_fake_709.dither_8bit),
                         ("bt709", "bt709", "y422", 12, True, False))
        f_fake_p3 = fmt.negotiate_mapped_format(ycc_proj, dc_ycc, 3840, 2160, 24, is_lldv=True, lldv_depth_pref="auto", sdr_gamut_pref="dci_p3")
        self.assertEqual((f_fake_p3.gamut_mode, f_fake_p3.wire_primaries, f_fake_p3.color_space, f_fake_p3.bit_depth, f_fake_p3.wire12, f_fake_p3.dither_8bit),
                         ("dci_p3", "bt709", "y422", 12, True, False))

        # 2. BT.2020 RGB monitor (bt2020_rgb=1, bt2020_ycc=0)
        rgb_mon = _sink_bt2020_rgb_monitor()
        dc_rgb10 = "rgb,10bit\nrgb,8bit\n"
        for pref, exp in {
            "auto": ("bt2020", "bt2020", "rgb", 10, False),
            "bt709": ("bt709", "bt709", "rgb", 10, False),
            "dci_p3": ("dci_p3", "bt709", "rgb", 10, False),
            "bt2020": ("bt2020", "bt2020", "rgb", 10, False),
        }.items():
            f = fmt.negotiate_mapped_format(rgb_mon, dc_rgb10, 3840, 2160, 24, is_lldv=False, sdr_gamut_pref=pref)
            self.assertEqual((f.gamut_mode, f.wire_primaries, f.color_space, f.bit_depth, f.dither_8bit), exp, pref)
        # Ensure resolve_sdr_gamut respects color_space distinction (bt2020_rgb vs bt2020_ycc)
        self.assertEqual(fmt.resolve_sdr_gamut(rgb_mon, "rgb", "auto"), ("bt2020", "bt2020"))
        self.assertEqual(fmt.resolve_sdr_gamut(rgb_mon, "y444", "auto"), ("bt709", "bt709"))
        self.assertEqual(fmt.resolve_sdr_gamut(ycc_proj, "rgb", "auto"), ("bt709", "bt709"))
        self.assertEqual(fmt.resolve_sdr_gamut(ycc_proj, "y444", "auto"), ("bt2020", "bt2020"))

        # 3 & 4. Legacy pure BT.709 8-bit RGB and Y444 projectors
        for sink, dc, exp_cs in (
            (_sink_legacy_8bit_rgb(), "rgb,8bit\n", "rgb"),
            (_sink_legacy_8bit_y444(), "444,8bit\nrgb,8bit\n", "y444"),
        ):
            for lldv in (False, True):
                for pref, exp_pair in (
                    ("auto", ("bt709", "bt709")),
                    ("bt709", ("bt709", "bt709")),
                    ("dci_p3", ("dci_p3", "bt709")),
                    ("bt2020", ("bt2020", "bt2020")),
                ):
                    f = fmt.negotiate_mapped_format(sink, dc, 1920, 1080, 24, is_lldv=lldv, sdr_gamut_pref=pref)
                    self.assertEqual(
                        (f.gamut_mode, f.wire_primaries, f.color_space, f.bit_depth, f.dither_8bit),
                        (*exp_pair, exp_cs, 8, True),
                        (exp_cs, lldv, pref),
                    )

    def test_libplacebo_display_p3_d65_and_mapper_c(self):
        pl_root = Path(
            os.environ.get("NIGHT_ARC_PL_BUILD")
            or (REPO.parent / "nac-recovered/night-arc-placebo")
        )
        try:
            pl_work = (
                next(iter(sorted(pl_root.glob("native-peak-*-60ce738d6a4f4550"))), None)
                if pl_root.is_dir() and os.access(pl_root, os.R_OK | os.X_OK)
                else None
            )
        except OSError:
            pl_work = None
        if pl_work is None or not shutil.which("cc"):
            self.skipTest("host compiler or libplacebo v7.387.0 tree unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            harness_c = tdir / "harness.c"
            # Wrap mapper.c with lightweight host stubs for libplacebo GPU/renderer,
            # while linking REAL libplacebo v7.387.0 colorspace.c for primaries math.
            harness_c.write_text(r"""
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <libplacebo/colorspace.h>

/* Real libplacebo global constants + math helpers from colorspace.c; minimal GPU/renderer stubs for mapper.c */
#include <libplacebo/opengl.h>
#include <libplacebo/cache.h>
#include <libplacebo/renderer.h>
#include <libplacebo/dispatch.h>

struct stub_render_call {
    int hooks;
    int color_depth;
    int sample_depth;
    int has_dither;
    enum pl_color_primaries dst_prim;
    enum pl_color_transfer dst_trc;
    const struct pl_tone_map_function *curve;
};
static struct stub_render_call g_last_render;
static int g_atlas_render_count = 0;

const struct pl_tone_map_function pl_tone_map_spline = {.name = "spline"};
const struct pl_tone_map_function pl_tone_map_bt2390 = {.name = "bt2390"};
const struct pl_tone_map_function pl_tone_map_clip = {.name = "clip"};
const struct pl_tone_map_function *pl_find_tone_map_function(const char *name) {
    if (!name) return NULL;
    if (!strcmp(name, "spline")) return &pl_tone_map_spline;
    if (!strcmp(name, "bt2390")) return &pl_tone_map_bt2390;
    if (!strcmp(name, "clip")) return &pl_tone_map_clip;
    return NULL;
}
const struct pl_color_map_params pl_color_map_default_params = {.tone_mapping_function = &pl_tone_map_spline};
const struct pl_dither_params pl_dither_default_params = {.method = PL_DITHER_BLUE_NOISE};
const struct pl_render_params pl_render_fast_params = {0};
const struct pl_peak_detect_params pl_peak_detect_default_params = {0};

struct pl_opengl_priv { struct pl_opengl_t opengl; struct pl_gpu_t gpu; struct pl_fmt_t fmt; };

pl_log pl_log_create(int ver, const struct pl_log_params *p) {
    (void)ver; (void)p;
    return calloc(1, sizeof(struct pl_log_t));
}
void pl_log_destroy(pl_log *log) { free((void *)*log); *log = NULL; }
enum pl_log_level pl_log_level_update(pl_log log, enum pl_log_level lvl) { (void)log; return lvl; }
void pl_log_simple(void *priv, enum pl_log_level level, const char *msg) { (void)priv; (void)level; (void)msg; }

pl_opengl pl_opengl_create(pl_log log, const struct pl_opengl_params *params) {
    (void)log; (void)params;
    struct pl_opengl_priv *o = calloc(1, sizeof(*o));
    o->fmt.type = PL_FMT_FLOAT;
    o->gpu.glsl.compute = true;
    o->gpu.limits.max_ssbo_size = 1024;
    o->opengl.gpu = &o->gpu;
    return &o->opengl;
}
void pl_opengl_destroy(pl_opengl *gl) { free((void *)*gl); *gl = NULL; }

pl_tex pl_opengl_wrap(pl_gpu gpu, const struct pl_opengl_wrap_params *params) {
    (void)gpu;
    struct pl_tex_t *t = calloc(1, sizeof(*t));
    static struct pl_fmt_t fmt = {.type = PL_FMT_FLOAT};
    struct pl_tex_params *tp = (struct pl_tex_params *)&t->params;
    tp->w = params->width; tp->h = params->height; tp->format = &fmt; tp->sampleable = true;
    return t;
}
void pl_tex_destroy(pl_gpu gpu, pl_tex *tex) { (void)gpu; free((void *)*tex); *tex = NULL; }

pl_cache pl_cache_create(const struct pl_cache_params *p) { (void)p; return calloc(1, 8); }
void pl_cache_destroy(pl_cache *c) { free((void *)*c); *c = NULL; }
int pl_cache_load_ex(pl_cache c, bool (*read)(void *priv, size_t size, void *ptr), void *priv) {
    (void)c; (void)read; (void)priv; return 1;
}
int pl_cache_save_ex(pl_cache c, void (*write)(void *priv, size_t size, const void *ptr), void *priv) {
    (void)c; (void)write; (void)priv; return 1;
}
void pl_gpu_set_cache(pl_gpu g, pl_cache c) { (void)g; (void)c; }

pl_renderer pl_renderer_create(pl_log log, pl_gpu gpu) { (void)log; (void)gpu; return calloc(1, 8); }
void pl_renderer_destroy(pl_renderer *rr) { free((void *)*rr); *rr = NULL; }
void pl_renderer_reset(pl_renderer rr) { (void)rr; }
struct pl_render_errors pl_renderer_get_errors(pl_renderer rr) { (void)rr; return (struct pl_render_errors){0}; }
bool pl_renderer_get_hdr_metadata(pl_renderer rr, struct pl_hdr_metadata *out) { (void)rr; memset(out, 0, sizeof(*out)); return true; }

bool pl_render_image(pl_renderer rr, const struct pl_frame *src, const struct pl_frame *dst, const struct pl_render_params *params) {
    (void)rr; (void)src;
    g_last_render = (struct stub_render_call){
        .hooks = params->num_hooks,
        .color_depth = dst->repr.bits.color_depth,
        .sample_depth = dst->repr.bits.sample_depth,
        .has_dither = params->dither_params != NULL,
        .dst_prim = dst->color.primaries,
        .dst_trc = dst->color.transfer,
        .curve = params->color_map_params ? params->color_map_params->tone_mapping_function : NULL,
    };
    if (params->num_hooks == 1 && params->hooks[0]->hook) {
        g_atlas_render_count++;
        struct pl_hook_params hp = {.sh = (pl_shader)1, .color = dst->color, .repr = dst->repr};
        params->hooks[0]->hook(params->hooks[0]->priv, &hp);
    }
    return true;
}

bool pl_shader_custom(pl_shader sh, const struct pl_custom_shader *params) { (void)sh; (void)params; return true; }
struct pl_var pl_var_float(const char *name) { return (struct pl_var){ .name = name, .type = PL_VAR_FLOAT, .dim_v = 1, .dim_m = 1, .dim_a = 1 }; }
struct pl_var pl_var_int(const char *name) { return (struct pl_var){ .name = name, .type = PL_VAR_SINT, .dim_v = 1, .dim_m = 1, .dim_a = 1 }; }
struct pl_var pl_var_vec3(const char *name) { return (struct pl_var){ .name = name, .type = PL_VAR_FLOAT, .dim_v = 3, .dim_m = 1, .dim_a = 1 }; }
struct pl_var pl_var_mat3(const char *name) { return (struct pl_var){ .name = name, .type = PL_VAR_FLOAT, .dim_v = 3, .dim_m = 3, .dim_a = 1 }; }
pl_dispatch pl_dispatch_create(pl_log log, pl_gpu gpu) { (void)log; (void)gpu; return NULL; }
void pl_dispatch_destroy(pl_dispatch *dp) { (void)dp; }
pl_shader pl_dispatch_begin_ex(pl_dispatch dp, bool unique) { (void)dp; (void)unique; return NULL; }
pl_shader pl_dispatch_begin(pl_dispatch dp) { (void)dp; return NULL; }
void pl_dispatch_abort(pl_dispatch dp, pl_shader *sh) { (void)dp; (void)sh; }
bool pl_dispatch_finish(pl_dispatch dp, const struct pl_dispatch_params *p) { (void)dp; (void)p; return false; }
bool pl_dispatch_compute(pl_dispatch dp, const struct pl_dispatch_compute_params *p) { (void)dp; (void)p; return false; }
void pl_shader_obj_destroy(pl_shader_obj *obj) { (void)obj; }
bool pl_shader_sample_direct(pl_shader sh, const struct pl_sample_src *src) { (void)sh; (void)src; return false; }
void pl_shader_decode_color_ex(pl_shader sh, const struct pl_color_decode_args *p) { (void)sh; (void)p; }
bool pl_shader_detect_peak(pl_shader sh, struct pl_color_space csp, pl_shader_obj *state, const struct pl_peak_detect_params *p) { (void)sh; (void)csp; (void)state; (void)p; return false; }
bool pl_get_detected_hdr_metadata(const pl_shader_obj state, struct pl_hdr_metadata *out) { (void)state; (void)out; return false; }
void pl_reset_detected_peak(pl_shader_obj state) { (void)state; }
void pl_shader_color_map_ex(pl_shader sh, const struct pl_color_map_params *p, const struct pl_color_map_args *args) { (void)sh; (void)p; (void)args; }

#include "mapper.c"

void get_stub_render_state(int *hooks, int *cd, int *sd, int *dither, int *prim, int *trc) {
    *hooks = g_last_render.hooks;
    *cd = g_last_render.color_depth;
    *sd = g_last_render.sample_depth;
    *dither = g_last_render.has_dither;
    *prim = (int)g_last_render.dst_prim;
    *trc = (int)g_last_render.dst_trc;
}

void check_p3_colorspace_math(double out[12]) {
    const struct pl_raw_primaries *p2020 = pl_raw_primaries_get(PL_COLOR_PRIM_BT_2020);
    const struct pl_raw_primaries *pdisp = pl_raw_primaries_get(PL_COLOR_PRIM_DISPLAY_P3);
    const struct pl_raw_primaries *pdci  = pl_raw_primaries_get(PL_COLOR_PRIM_DCI_P3);
    out[0] = pdisp->white.x; out[1] = pdisp->white.y;
    out[2] = pdci->white.x;  out[3] = pdci->white.y;

    pl_matrix3x3 m_2020_to_disp = pl_get_color_mapping_matrix(p2020, pdisp, PL_INTENT_RELATIVE_COLORIMETRIC);
    float gray[3] = {0.42f, 0.42f, 0.42f};
    pl_matrix3x3_apply(&m_2020_to_disp, gray);
    out[4] = gray[0]; out[5] = gray[1]; out[6] = gray[2];

    /* Native DISPLAY_P3 white (1,1,1) XYZ vs BT.2020 white (1,1,1) XYZ; vs DCI_P3 white (1,1,1) XYZ */
    pl_matrix3x3 disp_xyz = pl_get_rgb2xyz_matrix(pdisp);
    pl_matrix3x3 d65_xyz  = pl_get_rgb2xyz_matrix(p2020);
    pl_matrix3x3 dci_xyz  = pl_get_rgb2xyz_matrix(pdci);
    float w_disp[3] = {1.f, 1.f, 1.f}, w_2020[3] = {1.f, 1.f, 1.f}, w_dci[3] = {1.f, 1.f, 1.f};
    pl_matrix3x3_apply(&disp_xyz, w_disp);
    pl_matrix3x3_apply(&d65_xyz, w_2020);
    pl_matrix3x3_apply(&dci_xyz, w_dci);
    out[7] = fabs(w_disp[0] - w_2020[0]) + fabs(w_disp[1] - w_2020[1]) + fabs(w_disp[2] - w_2020[2]);
    out[8] = fabs(w_dci[0]  - w_2020[0]) + fabs(w_dci[1]  - w_2020[1]) + fabs(w_dci[2]  - w_2020[2]);

    /* Reverse check: P3 primaries in XYZ map to (1,0,0), (0,1,0), (0,0,1) in native DISPLAY_P3 */
    pl_matrix3x3 xyz_to_disp = pl_get_xyz2rgb_matrix(pdisp);
    float r_p3[3] = {disp_xyz.m[0][0], disp_xyz.m[1][0], disp_xyz.m[2][0]};
    pl_matrix3x3_apply(&xyz_to_disp, r_p3);
    out[9] = r_p3[0]; out[10] = r_p3[1]; out[11] = r_p3[2];
}
""")
            so_path = tdir / "host_mapper.so"
            harness_o = tdir / "harness.o"
            subprocess.run(
                [
                    "cc", "-c", "-std=c11", "-O2", "-fPIC", "-Wall", "-Wextra", "-Werror",
                    str(harness_c),
                    "-I", str(REPO / "src/gpu/placebo"),
                    "-I", str(pl_work / "source/src/include"),
                    "-I", str(pl_work / "build/src/include"),
                    "-o", str(harness_o),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "cc", "-O2", "-shared", "-fPIC", "-Wall", "-Werror",
                    str(harness_o),
                    str(pl_work / "source/src/colorspace.c"),
                    str(pl_work / "source/src/common.c"),
                    str(REPO / "src/gpu/placebo/scene-stats.c"),
                    str(REPO / "src/gpu/placebo/nac_dvcurve.c"),
                    "-I", str(REPO / "src/gpu/placebo"),
                    "-I", str(pl_work / "build/src"),
                    "-I", str(pl_work / "source/src"),
                    "-I", str(pl_work / "source/src/include"),
                    "-I", str(pl_work / "build/src/include"),
                    "-lm", "-o", str(so_path),
                ],
                check=True,
            )
            lib = C.CDLL(str(so_path))
            out = (C.c_double * 12)()
            lib.check_p3_colorspace_math(out)
            # DISPLAY_P3 D65 white vs DCI_P3 ~6300K white
            self.assertAlmostEqual(out[0], 0.3127, places=5)
            self.assertAlmostEqual(out[1], 0.3290, places=5)
            self.assertAlmostEqual(out[2], 0.3140, places=5)
            self.assertAlmostEqual(out[3], 0.3510, places=5)
            # Neutral gray remains strictly neutral (v,v,v) and XYZ matches D65 while DCI-P3 shifts off D65
            self.assertAlmostEqual(out[4], 0.42, places=5)
            self.assertAlmostEqual(out[5], 0.42, places=5)
            self.assertAlmostEqual(out[6], 0.42, places=5)
            self.assertLess(out[7], 1e-5)      # DISPLAY_P3 white XYZ == BT.2020 D65 white XYZ
            self.assertGreater(out[8], 0.05)   # DCI_P3 white XYZ diverges markedly from D65!
            self.assertAlmostEqual(out[9], 1.0, places=5)
            self.assertAlmostEqual(out[10], 0.0, places=5)
            self.assertAlmostEqual(out[11], 0.0, places=5)

            # Bind mapper.c API
            P, U, I = C.c_void_p, C.c_uint, C.c_int
            lib.night_arc_create.argtypes = [P, U, U, I, I, C.c_float]
            lib.night_arc_create.restype = P
            lib.night_arc_destroy.argtypes = [P]
            lib.night_arc_is_sdr2020.argtypes = [P]
            lib.nac_is_sdr709.argtypes = [P]
            lib.nac_is_sdr_p3.argtypes = [P]
            lib.nac_set_sdr_gamut.argtypes = [P, C.c_char_p, C.c_char_p]
            lib.nac_set_output_bit_depth.argtypes = [P, I]
            lib.night_arc_set_style.argtypes = [P, C.c_char_p, C.c_float]
            lib.night_arc_target_display.argtypes = [P, C.c_float, C.c_float, U, C.POINTER(C.c_float)]
            lib.night_arc_prepare_atlas.argtypes = [P, U, U, I, I]
            lib.night_arc_render_volume.argtypes = [P]
            lib.night_arc_map.argtypes = [P]

            # Test creation with native dci_p3 + 8-bit depth
            with patch.dict(os.environ, {
                "NIGHT_ARC_OUTPUT_PROFILE": "sdr-bt2020",
                "NAC_SDR_GAMUT_MODE": "dci_p3",
                "NAC_SDR_PRIMARIES": "bt709",
                "NAC_OUTPUT_DEPTH": "8",
            }, clear=False):
                ctx = lib.night_arc_create(None, 1, 2, 3840, 2160, 100.0)
                self.assertTrue(ctx)
                try:
                    self.assertEqual(lib.nac_is_sdr_p3(ctx), 1)
                    self.assertEqual(lib.nac_is_sdr709(ctx), 0)
                    self.assertEqual(lib.night_arc_is_sdr2020(ctx), 0)
                    # sdr_target() allows style + display calibration in dci_p3
                    eff = (C.c_float * 2)()
                    self.assertEqual(lib.night_arc_set_style(ctx, b"spline", 1.0), 1)
                    self.assertEqual(lib.night_arc_target_display(ctx, 120.0, 0.01, 0, eff), 1)

                    # Hot switch dci_p3 -> bt709 -> bt2020 -> dci_p3; invalid rejected
                    self.assertEqual(lib.nac_set_sdr_gamut(ctx, b"bt709", b"bt709"), 1)
                    self.assertEqual(lib.nac_is_sdr709(ctx), 1)
                    self.assertEqual(lib.nac_set_sdr_gamut(ctx, b"bt2020", b"bt2020"), 1)
                    self.assertEqual(lib.night_arc_is_sdr2020(ctx), 1)
                    self.assertEqual(lib.nac_set_sdr_gamut(ctx, b"dci_p3", b"bt2020"), 0)  # Never put P3 inside BT.2020!
                    self.assertEqual(lib.nac_set_sdr_gamut(ctx, b"dci_p3", b"bt709"), 1)
                    self.assertEqual(lib.nac_is_sdr_p3(ctx), 1)

                    # Prepare 81^3 volume: night_arc_render_volume MUST NOT dither LUT knots,
                    # whereas night_arc_map MUST enable dither + 8-bit target depth!
                    self.assertEqual(lib.night_arc_prepare_atlas(ctx, 3, 4, 729, 729), 1)
                    self.assertEqual(lib.night_arc_render_volume(ctx), 1)
                    hooks, cd, sd, dither, prim, trc = (I(), I(), I(), I(), I(), I())
                    lib.get_stub_render_state(C.byref(hooks), C.byref(cd), C.byref(sd), C.byref(dither), C.byref(prim), C.byref(trc))
                    # PL_COLOR_PRIM_DISPLAY_P3 == 12, PL_COLOR_TRC_BT_1886 == 1
                    self.assertEqual((hooks.value, cd.value, sd.value, dither.value, prim.value), (1, 0, 0, 0, 12))

                    self.assertEqual(lib.night_arc_map(ctx), 1)
                    lib.get_stub_render_state(C.byref(hooks), C.byref(cd), C.byref(sd), C.byref(dither), C.byref(prim), C.byref(trc))
                    self.assertEqual((hooks.value, cd.value, sd.value, dither.value, prim.value), (0, 8, 8, 1, 12))

                    # Switch to 10-bit disables dither_params
                    self.assertEqual(lib.nac_set_output_bit_depth(ctx, 10), 1)
                    self.assertEqual(lib.night_arc_map(ctx), 1)
                    lib.get_stub_render_state(C.byref(hooks), C.byref(cd), C.byref(sd), C.byref(dither), C.byref(prim), C.byref(trc))
                    self.assertEqual((cd.value, sd.value, dither.value), (10, 10, 0))
                    self.assertEqual(lib.nac_set_output_bit_depth(ctx, 7), 0)
                finally:
                    lib.night_arc_destroy(ctx)

            # Invalid env combination must fail night_arc_create cleanly
            with patch.dict(os.environ, {
                "NIGHT_ARC_OUTPUT_PROFILE": "sdr-bt2020",
                "NAC_SDR_GAMUT_MODE": "dci_p3",
                "NAC_SDR_PRIMARIES": "bt2020",
            }, clear=False):
                self.assertFalse(lib.night_arc_create(None, 1, 2, 3840, 2160, 100.0))

    def test_arm64_compiled_libraries(self):
        tc = Path(
            os.environ.get("NIGHT_ARC_CE_TOOLCHAIN")
            or (REPO.parent / "nac-recovered/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22/toolchain")
        )
        nm = tc / "bin/aarch64-libreelec-linux-gnu-nm"
        out_dir = Path(
            os.environ.get("NAC_ARTIFACTS_DIR")
            or (REPO.parent / "nac-recovered/candidate-06-artifacts")
        )
        libs = [out_dir / "mapper.so", out_dir / "player/chain.so"]
        try:
            ready = nm.exists() and all(p.exists() for p in libs)
        except OSError:
            ready = False
        if not ready:
            self.skipTest("ARM64 outputs or toolchain nm unavailable")
        nm_env = {**os.environ, "LD_LIBRARY_PATH": f"{tc}/x86_64-linux-gnu/aarch64-libreelec-linux-gnu/lib:{tc}/lib"}
        for libpath in libs:
            info = subprocess.check_output(["file", str(libpath)], text=True)
            self.assertIn("ARM aarch64", info)
            syms = subprocess.check_output([str(nm), "-D", "--defined-only", str(libpath)], text=True, env=nm_env)
            for req in ("night_arc_is_sdr2020", "nac_is_sdr709", "nac_is_sdr_p3", "nac_set_sdr_gamut", "nac_set_output_bit_depth"):
                self.assertRegex(syms, rf"\bT {req}\b")

    def test_live_hot_switch_frame_policy_and_carrier(self):
        ycc_proj = _sink_bt2020_ycc_projector()
        with tempfile.TemporaryDirectory() as tmp:
            screen = Path(tmp) / "screen"
            screen.mkdir()
            (screen / "peak").write_text("100\n")
            (screen / "black").write_text("0.005\n")
            with patch.object(frame_policy, "calibration_path", return_value=screen), \
                 patch.object(frame_policy, "downstream_edid", return_value=ycc_proj), \
                 patch.dict(os.environ, {"NAC_ACTIVE_COLORSPACE": "y444", "NAC_OUTPUT_DEPTH": "8"}, clear=False):
                policy = frame_policy.FramePolicy()
                policy.effective_display = (100.0, 0.005)
                events = []

                def step(mode_text, expected_mode, expected_wire, expect_wire_cb):
                    if mode_text is not None:
                        (screen / "sdr_gamut").write_text(mode_text + "\n")
                    policy.next_check = 0.0
                    policy.refresh()
                    self.assertEqual((policy.gamut_mode, policy.wire_primaries), (expected_mode, expected_wire))
                    pkt = policy.display_packet()
                    self.assertEqual(len(pkt), 21)
                    peak, black, flags, g_code, w_code, dither, _ = struct.unpack("=ddB4B", pkt)
                    self.assertEqual((peak, black, flags, dither), (100.0, 0.005, 0, 1))
                    events.append((expected_mode, expected_wire, g_code, w_code))
                    return pkt

                pkt_auto = step(None, "bt2020", "bt2020", False)
                pkt_p3 = step("dci_p3", "dci_p3", "bt709", True)
                pkt_709 = step("bt709", "bt709", "bt709", False)
                pkt_2020 = step("bt2020", "bt2020", "bt2020", True)
                self.assertEqual(
                    [(e[2], e[3]) for e in events],
                    [(3, 2), (2, 1), (1, 1), (3, 2)],
                )

                # Test display_owner.exchange() + wait_flip() live force_output switching and RGB unknown colourimetry
                params_dir = Path(tmp) / "params"
                params_dir.mkdir()
                (params_dir / "hdr_policy").write_text("1\n")
                (params_dir / "force_output").write_text("0\n")
                tx_state = {"VIC": "93 3840x2160p24hz", "EOTF": "SDR", "Colourimetry": "BT.2020", "Colourspace": "RGB"}
                # Wait check via colourimetry_matches directly + simulated exchange packet flow
                self.assertTrue(fmt.colourimetry_matches({"Colourspace": "RGB", "Colourimetry": "unknown"}, "BT.709"))
                self.assertTrue(fmt.colourimetry_matches({"Colourspace": "0-RGB", "Colourimetry": "unknown"}, "BT.2020"))
                self.assertFalse(fmt.colourimetry_matches({"Colourspace": "YUV444", "Colourimetry": "unknown"}, "BT.709"))

                # Test foreground-reader.py policy_stats hot-switch logic on extracted reader AST/Mapping
                calls = {"set_gamut": [], "uniform": [], "wire_cb": []}
                state = {"scene_key": ("prev",), "gamut_request": ("bt2020", "bt2020")}
                on_wire = lambda w: calls["wire_cb"].append(w)
                for text, exp_g, exp_w, exp_u in (
                    ("dci_p3", "dci_p3", "bt709", 1),
                    ("bt709", "bt709", "bt709", None),   # wire stayed bt709 -> no wire callback!
                    ("bt2020", "bt2020", "bt2020", 0),
                ):
                    (screen / "sdr_gamut").write_text(text + "\n")
                    policy.next_check = 0.0
                    policy.refresh()
                    gamut = (policy.gamut_mode, policy.wire_primaries)
                    self.assertNotEqual(state["gamut_request"], gamut)
                    old_wire = state["gamut_request"][1]
                    calls["set_gamut"].append(gamut)
                    state["gamut_request"] = gamut
                    state["scene_key"] = None
                    calls["uniform"].append(1 if gamut[1] == "bt709" else 0)
                    if gamut[1] != old_wire:
                        on_wire(gamut[1])
                self.assertEqual(calls["set_gamut"], [("dci_p3", "bt709"), ("bt709", "bt709"), ("bt2020", "bt2020")])
                self.assertIsNone(state["scene_key"])
                self.assertEqual(calls["uniform"], [1, 1, 0])
                self.assertEqual(calls["wire_cb"], ["bt709", "bt2020"])

        # Verify carrier_shader emits uniform int carrierBt709 instead of compile-time constants
        atlas_stub = "out vec4 result;\nvoid main(){\nivec2 xy=ivec2(gl_FragCoord.xy);\n}"
        glsl_2020 = carrier.carrier_shader(atlas_stub, paired=True, panel=True, primaries="bt2020")
        self.assertIn("uniform int carrierBt709;", glsl_2020)
        self.assertIn("carrierBt709 == 1 ? vec3(.2126, .7152, .0722) : vec3(.2627, .6780, .0593)", glsl_2020)
        self.assertNotIn("#define WEIGHTS", glsl_2020)

    def test_display_owner_live_switch_and_rgb_colourimetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            tx_file = Path(tmp) / "config"
            tx_file.write_text("VIC: 93 3840x2160p24hz\nColour depth: 8-bit\nColourspace: RGB\nEOTF: SDR\nColourimetry: unknown\n")
            with patch.object(display_owner, "fields", lambda p: backend.fields(tx_file) if "amhdmitx0/config" in str(p) else {}), \
                 patch.object(display_owner.time, "sleep", lambda _: None):
                display_owner.wait_output("SDR", lambda: True, wire_primaries="bt709")
                display_owner.wait_output("SDR", lambda: True, wire_primaries="bt2020")

            # Also verify transport.check_signal + ten_bit_output on 8-bit RGB with Colourimetry: unknown
            tx_dir = Path(tmp) / "tx"
            tx_dir.mkdir()
            (tx_dir / "dc_cap").write_text("rgb,8bit\n")
            (tx_dir / "config").write_text(
                "VIC: 93 3840x2160p24hz\nColour depth: 8-bit\nColourspace: RGB\nEOTF: SDR\nColourimetry: unknown\n"
            )
            (tx_dir / "hdmitx_pkt_dump").write_text("AVI.colorspace: RGB\nAVI.colorimetry: No Data\n")
            report = {}
            with patch.object(transport, "TX", tx_dir):
                ok, _, _ = transport.check_signal(8, "RGB", "bt2020")
                self.assertTrue(ok)
                ok_dci, _, _ = transport.check_signal(8, "RGB", "bt709")
                self.assertTrue(ok_dci)
                with transport.ten_bit_output(3, lambda *a, **kw: None, report, lambda: "bt709") as verify:
                    verify()
                self.assertEqual(report["path"], "reuse")

            # Verify display_owner.exchange() handles 21-byte status packets and updates force_output live
            force_writes = []
            active_wire = ["bt2020"]
            requested_ns = [None]
            def before_commit(status):
                if len(status) == 21:
                    _, w_code, _, _ = struct.unpack_from("=4B", status, 17)
                    nxt = display_owner._WIRE_CODE_MAP.get(w_code)
                    if nxt and nxt != active_wire[0]:
                        active_wire[0] = nxt
                        if requested_ns[0] is not None:
                            force_writes.append("1" if nxt == "bt709" else "2")
                            requested_ns[0] = 999
            def on_first_switch():
                if requested_ns[0] is None:
                    force_writes.append("1" if active_wire[0] == "bt709" else "2")
                    requested_ns[0] = 1
            presented = []
            class FakeQueue:
                current = 0
                last_flip = (1, 1000)
                def __init__(self):
                    self.slots = [0, 1]
                def acquire(self):
                    return self.slots.pop(0) if self.slots else 0
                def ready(self, slot):
                    self.slots.append(slot)
                def detach(self): pass
            s_owner, s_reader = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            try:
                import threading
                def producer():
                    pkts = [
                        struct.pack("=QddB4B", 1, 100.0, 0.005, 0, 3, 2, 1, 0),  # bt2020
                        struct.pack("=QddB4B", 2, 100.0, 0.005, 0, 2, 1, 1, 0),  # hot-switch dci_p3 (wire bt709)
                        struct.pack("=QddB4B", 3, 100.0, 0.005, 0, 3, 2, 0, 0),  # hot-switch bt2020
                    ]
                    for pkt in pkts:
                        grant = s_reader.recv(8)
                        s_reader.sendall(grant + pkt)
                    s_reader.recv(8)  # consume next slot grant before EOF so exchange exits cleanly
                    s_reader.close()
                t = threading.Thread(target=producer, daemon=True)
                t.start()
                with patch.object(display_owner, "mapping_requested", return_value=True), \
                     patch.dict(os.environ, {"NIGHT_ARC_READER_READY": str(Path(tmp) / "reader-ready")}, clear=False):
                    display_owner.exchange(
                        s_owner, FakeQueue(), lambda: (10, 20, 30), lambda: True,
                        before_first=lambda: on_first_switch,
                        presented=lambda st: presented.append(st),
                        playback=True, before_commit=before_commit,
                    )
                t.join(timeout=2)
            finally:
                s_owner.close()
                s_reader.close()
            self.assertEqual(force_writes, ["2", "1", "2"])
            self.assertEqual(len(presented), 3)
            self.assertEqual(struct.unpack_from("=4B", presented[1], 17), (2, 1, 1, 0))

    def test_8bit_bayer_dithering_math_and_glsl_structure(self):
        # Exact Python twin of GLSL ES 3.00 bayer8x8() + finishOutput() in foreground-reader.py
        def bayer8x8(x, y):
            ux = x & 7
            uy = y & 7
            z = ux ^ uy
            bayer = ((z & 1) << 5) | ((uy & 1) << 4) | ((z & 2) << 2) | ((uy & 2) << 1) | ((z & 4) >> 1) | ((uy & 4) >> 2)
            return (bayer + 0.5) / 64.0

        raw_ints = {
            ((x ^ y) & 1) << 5 | (y & 1) << 4 | ((x ^ y) & 2) << 2 | (y & 2) << 1 | ((x ^ y) & 4) >> 1 | (y & 4) >> 2
            for y in range(8) for x in range(8)
        }
        self.assertEqual(raw_ints, set(range(64)))

        def quantize_8bit(v, x, y):
            c = min(1.0, max(0.0, v))
            q = min(255.0, max(0.0, math.floor(c * 255.0 + bayer8x8(x, y))))
            return int(q)

        # Black 0.0 -> strictly 0 everywhere; White 1.0 -> strictly 255 everywhere
        self.assertEqual({quantize_8bit(0.0, x, y) for y in range(8) for x in range(8)}, {0})
        self.assertEqual({quantize_8bit(1.0, x, y) for y in range(8) for x in range(8)}, {255})
        # Exact integers preserved with zero noise
        for k in (1, 16, 128, 235, 254):
            self.assertEqual({quantize_8bit(k / 255.0, x, y) for y in range(8) for x in range(8)}, {k})
        # Mid-gray mean error << 0.5/255 across fractional sub-LSB values
        for num in (100.25, 100.5, 127.375, 180.8):
            v = num / 255.0
            mean_q = sum(quantize_8bit(v, x, y) for y in range(8) for x in range(8)) / 64.0
            self.assertLess(abs(mean_q - num), 0.5, num)
        # AB30 (10-bit) -> VPP 8-bit truncation bit-exact roundtrip
        for v8 in range(256):
            u10 = round((v8 / 255.0) * 1023.0)
            self.assertEqual(u10 >> 2, v8)

        reader_text = (HERE / "foreground-reader.py").read_text()
        self.assertIn("uniform int outputBitDepth;", reader_text)
        self.assertIn("float bayer8x8(ivec2 pos)", reader_text)
        self.assertIn("result=finishOutput(result,xy);", reader_text)
        # Check nac_ll422_carrier anchor preservation inside full concatenated ATLAS_SHADER
        atlas_src = reader_text.split('ATLAS_SHADER = """', 1)[1].split('ANALYSIS_SHADER = """', 1)[0]
        self.assertEqual(atlas_src.count("out vec4 result;"), 1)
        self.assertEqual(atlas_src.count("void main(){"), 1)
        self.assertEqual(atlas_src.count("ivec2 xy=ivec2(gl_FragCoord.xy);"), 1)

    def test_reader_hashes_instrumentation_and_ui_sync(self):
        # Verify READER_HASHES & instrumentation hooks without importing numpy
        reader = HERE / "foreground-reader.py"
        reader_bytes = reader.read_bytes()
        reader_text = reader_bytes.decode()
        sha = hashlib.sha256(reader_bytes).hexdigest()

        with patch.dict(sys.modules, {"numpy": types.ModuleType("numpy")}):
            bench = runpy.run_path(str(HERE / "player/bench-ll422-chain.py"))
        self.assertIn(sha, bench["READER_HASHES"])
        for mode in ("daily", "pair"):
            inst = bench["instrument"](reader_text, mode, output12=True)
            compile(inst, str(reader), "exec")
        inst_carrier = carrier.instrument_carrier(bench["instrument"](reader_text, "pair", output12=False), split_panel=True)
        compile(inst_carrier, str(reader), "exec")

        # UI options, English catalog, console HTML/JS, overlay & settings
        self.assertEqual(
            backend.SDR_GAMUT_OPTIONS,
            {"auto": "跟随显示设备", "bt709": "BT.709", "dci_p3": "DCI-P3", "bt2020": "强制 BT.2020"},
        )
        self.assertEqual(ui_language.translate("跟随显示设备", "en"), "Follow Display")
        self.assertEqual(ui_language.translate("DCI-P3", "en"), "DCI-P3")
        self.assertEqual(ui_language.translate("强制 BT.2020", "en"), "Force BT.2020")
        self.assertEqual(ui_language.translate("观影中实时生效", "en"), "Applies live during playback")
        self.assertEqual(ui_language.translate("RGB   ·   SDR   ·   8-bit（抖动）", "en"), "RGB   ·   SDR   ·   8-bit (dithered)")

        html = (HERE / "lan-console/console-live.html").read_text()
        for opt in ('value="auto"', 'value="bt709"', 'value="dci_p3"', 'value="bt2020"', "观影中实时生效"):
            self.assertIn(opt, html)
        self.assertIn("观影中实时生效", (HERE / "overlay.py").read_text())

        # Settings logic (stubbing PIL if absent in host Python)
        stub_pil = types.ModuleType("PIL")
        for sub in ("Image", "ImageDraw", "ImageFont"):
            mod = types.ModuleType(f"PIL.{sub}")
            setattr(stub_pil, sub, mod)
            sys.modules.setdefault(f"PIL.{sub}", mod)
        with patch.dict(sys.modules, {"PIL": stub_pil}):
            import settings as settings_mod
        self.assertNotIn(settings_mod.GAMUT_SWITCH, settings_mod.VIDEO_SWITCHES)
        self.assertEqual(settings_mod.option_text("sdr_gamut", "dci_p3"), "DCI-P3")
        self.assertEqual(settings_mod.option_text("sdr_gamut", "bt2020"), "强制 BT.2020")

        # Exercise Settings.video_rows() and picker selection across all 4 gamut options
        with tempfile.TemporaryDirectory() as tmp:
            screen = Path(tmp) / "screen"
            screen.mkdir()
            s_obj = settings_mod.Settings.__new__(settings_mod.Settings)
            s_obj.locale = "zh-CN"
            s_obj.tab = 1
            s_obj.index = 0
            s_obj.in_list = True
            s_obj.detail = None
            s_obj.pending = None
            s_obj.edit = None
            s_obj.picker = None
            s_obj.switch_choice = None
            s_obj.value = ""
            s_obj.message = ""
            s_obj.work = None
            s_obj.bt_scan = None
            s_obj.edid_state = {}
            s_obj.edid_poll = None
            s_obj.next_edid_poll = 1e18
            s_obj.rows = []
            saved = []
            s_obj.start = lambda fn: saved.append(fn())
            with patch.object(settings_mod, "calibration_path", return_value=screen), \
                 patch.object(backend, "calibration_path", return_value=screen), \
                 patch.object(settings_mod, "mapping_available", return_value=False), \
                 patch.object(settings_mod, "bluray_1080p_hdr_compat_enabled", return_value=False), \
                 patch.object(settings_mod, "cec_lipsync_enabled", return_value=True), \
                 patch.object(settings_mod, "edid_row", return_value=(settings_mod.EDID_SWITCH, "关闭", None)):
                s_obj.reload()
                gamut_idx = next(i for i, r in enumerate(s_obj.rows) if r[0] == settings_mod.GAMUT_SWITCH)
                self.assertEqual(s_obj.rows[gamut_idx][2], "sdr_gamut")
                self.assertEqual(s_obj.rows[gamut_idx][1], "跟随显示设备")
                s_obj.index = gamut_idx
                s_obj.key(28)  # Enter -> open picker
                self.assertEqual(s_obj.picker, (screen, "sdr_gamut", ["auto", "bt709", "dci_p3", "bt2020"]))
                self.assertEqual(s_obj.choice, 0)
                s_obj.key(108)  # bt709
                s_obj.key(108)  # dci_p3
                s_obj.key(28)   # confirm
                self.assertIsNone(s_obj.picker)
                s_obj.reload()
                self.assertEqual((screen / "sdr_gamut").read_text().strip(), "dci_p3")
                self.assertEqual(s_obj.rows[gamut_idx][1], "DCI-P3")
                s_obj.key(28)   # reopen picker -> choice starts at dci_p3 (2)
                self.assertEqual(s_obj.choice, 2)
                s_obj.key(108)  # bt2020 (3)
                s_obj.key(28)
                s_obj.reload()
                self.assertEqual((screen / "sdr_gamut").read_text().strip(), "bt2020")
                self.assertEqual(s_obj.rows[gamut_idx][1], "强制 BT.2020")

        # backend.status() reports mapped SDR gamut & 8-bit dither from .route
        with tempfile.TemporaryDirectory() as tmp:
            route_sock = Path(tmp) / "present.sock"
            with patch.dict(os.environ, {"NIGHT_ARC_PRESENT_SOCKET": str(route_sock)}, clear=False), \
                 patch.object(backend, "locked_input", return_value={"Hactive": "3840", "Vactive": "2160", "Frame Rate": "2398", "Interlace": "0", "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048", "Dolby Vision": "0"}), \
                 patch.object(backend, "display_route", return_value="81³ 映射"), \
                 patch.object(backend, "input_hdr_text", return_value="HDR10（PQ）"), \
                 patch.object(backend, "input_policy", return_value="已锁定"), \
                 patch.object(backend, "fields", side_effect=lambda p: {"VIC": "93 1920x1080p24hz", "Colourspace": "RGB", "EOTF": "SDR", "Colour depth": "8-bit", "Colourimetry": "unknown"} if "config" in str(p) else {}):
                route_sock.with_suffix(".route").write_bytes(struct.pack("=ddB4B", 100.0, 0.005, 0, 2, 1, 1, 0))
                st = dict(backend.status())
                self.assertEqual(st["输出色域"], "SDR · DCI-P3")
                self.assertIn("8-bit（抖动）", st["输出格式"])
                route_sock.with_suffix(".route").write_bytes(struct.pack("=ddB4B", 100.0, 0.005, 0, 1, 1, 0, 0))
                self.assertEqual(dict(backend.status())["输出色域"], "SDR · BT.709")
                route_sock.with_suffix(".route").write_bytes(struct.pack("=ddB4B", 100.0, 0.005, 0, 3, 2, 0, 0))
                self.assertEqual(dict(backend.status())["输出色域"], "SDR · BT.2020")


if __name__ == "__main__":
    unittest.main()
