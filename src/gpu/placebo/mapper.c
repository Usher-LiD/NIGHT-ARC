#include <libplacebo/opengl.h>
#include <libplacebo/cache.h>
#include <libplacebo/renderer.h>
#include <libplacebo/tone_mapping.h>
#include <libplacebo/shaders/colorspace.h>
#include <libplacebo/dispatch.h>
#include <libplacebo/shaders/custom.h>
#include <libplacebo/shaders/sampling.h>
#include <libplacebo/shaders/lut.h>
#include "scene-stats.h"
#include "nac_dvcurve.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <ctype.h>
#include <math.h>

struct pl_custom_lut *nac_parse_cube_checked(pl_log log, const char *cube_text,
                                             size_t cube_len, int *out_err);
void nac_free_cube_lut(struct pl_custom_lut **lut);

struct mapper {
    pl_log log;
    pl_opengl gl;
    pl_opengl detector_gl;
    pl_dispatch detector;
    pl_shader_obj detector_history;
    pl_tex detector_expanded;
    pl_voidfunc_t (*resolve)(const char *);
    pl_cache cache;
    pl_renderer renderer;
    struct pl_frame src, dst;
    struct pl_hdr_metadata authored;
    struct pl_render_params params;
    struct pl_color_map_params color_map;
    pl_tex atlas_in, atlas_out;
    pl_dispatch hybrid;
    pl_shader_obj hybrid_state;
    struct pl_color_adjustment adjustment;
    int output_bit_depth;
    struct pl_custom_lut *cal_lut;
    uint64_t cal_lut_hash;
    enum pl_color_transfer target_trc;
    const struct pl_tone_map_function *user_tone_fn;
    struct pl_tone_map_function dv_fn_slots[16];
    int dv_fn_idx;
    uint32_t dv_generation;
    struct nac_dv_shot_state dv_state;
    int rpu_active;
    int rpu_mode;
    int rpu_apply_trims;
    uint8_t rpu_raw[NAC_DVM_MAX_PAYLOAD];
    size_t rpu_raw_len;
    int volume_rgba32f;
};

int nac_set_sdr_gamut(struct mapper *m, const char *gamut_mode, const char *wire_primaries);
int nac_set_output_bit_depth(struct mapper *m, int depth);
static int nac_refresh_rpu_mapper_state(struct mapper *m);

void night_arc_destroy(struct mapper *m)
{
    if (!m) return;
    pl_shader_obj_destroy(&m->detector_history);
    if (m->detector) pl_dispatch_destroy(&m->detector);
    if (m->detector_gl) {
        pl_tex_destroy(m->detector_gl->gpu, &m->detector_expanded);
        pl_opengl_destroy(&m->detector_gl);
    }
    pl_shader_obj_destroy(&m->hybrid_state);
    if (m->hybrid) pl_dispatch_destroy(&m->hybrid);
    m->dst.lut = NULL;
    nac_free_cube_lut(&m->cal_lut);
    if (m->renderer) pl_renderer_destroy(&m->renderer);
    if (m->gl) {
        pl_tex_destroy(m->gl->gpu, &m->atlas_in);
        pl_tex_destroy(m->gl->gpu, &m->atlas_out);
        pl_tex_destroy(m->gl->gpu, &m->src.planes[0].texture);
        pl_tex_destroy(m->gl->gpu, &m->dst.planes[0].texture);
        pl_opengl_destroy(&m->gl);
    }
    pl_cache_destroy(&m->cache);
    pl_log_destroy(&m->log);
    free(m);
}

struct mapper *night_arc_create(pl_voidfunc_t (*resolve)(const char *),
                               unsigned input, unsigned output, int w, int h,
                               float target_nits)
{
    struct mapper *m = calloc(1, sizeof(*m));
    if (!m) return NULL;
    m->log = pl_log_create(PL_API_VER, pl_log_params(.log_cb=pl_log_simple,
                         .log_priv=stderr, .log_level=PL_LOG_INFO));
    m->resolve = resolve;
    const char *native_peak = getenv("NIGHT_ARC_NATIVE_PEAK");
    const char *profile = getenv("NIGHT_ARC_OUTPUT_PROFILE");
    const char *gamut = getenv("NAC_SDR_PRIMARIES");
    const char *gamut_mode = getenv("NAC_SDR_GAMUT_MODE");
    const char *depth_env = getenv("NAC_OUTPUT_DEPTH");
    const char *live = getenv("NIGHT_ARC_LIVE_VOLUME");
    bool live_sdr = live && !strcmp(live, "1") && profile && !strcmp(profile, "sdr-bt2020");
    m->output_bit_depth = 10;
    m->target_trc = PL_COLOR_TRC_BT_1886;
    m->gl = pl_opengl_create(m->log, pl_opengl_params(.get_proc_addr=resolve,
        .no_compute=live_sdr || (native_peak && !strcmp(native_peak, "1"))));
    if (!m->gl) goto fail;
    const char *cache_path = getenv("NIGHT_ARC_SHADER_CACHE");
    if (cache_path) {
        m->cache = pl_cache_create(pl_cache_params(.log = m->log));
        if (*cache_path) {
            FILE *f = fopen(cache_path, "rb");
            if (!f) goto fail;
            int loaded = pl_cache_load_file(m->cache, f);
            fclose(f);
            if (loaded <= 0) goto fail;
            fprintf(stderr, "shader_cache_loaded %d\n", loaded);
        }
        pl_gpu_set_cache(m->gl->gpu, m->cache);
    }
    m->renderer = pl_renderer_create(m->log, m->gl->gpu);
    if (!m->renderer) goto fail;
    struct pl_opengl_wrap_params wrap = {.texture=input, .width=w, .height=h,
                                         .target=0x0DE1, .iformat=0x881A};
    m->src.num_planes = 1;
    m->src.planes[0] = (struct pl_plane){.texture=pl_opengl_wrap(m->gl->gpu,&wrap),
                                   .components=3, .component_mapping={0,1,2}};
    m->src.color = pl_color_space_hdr10;
    m->src.repr = (struct pl_color_repr){.sys=PL_COLOR_SYSTEM_BT_2020_NC,
                      .levels=PL_COLOR_LEVELS_LIMITED,
                      .bits={.sample_depth=10,.color_depth=10}};
    m->dst = m->src;
    wrap.texture = output;
    m->dst.planes[0].texture = pl_opengl_wrap(m->gl->gpu,&wrap);
    m->dst.repr = pl_color_repr_rgb;
    if (profile) {
        if (strcmp(profile, "sdr-bt2020") != 0)
            goto fail;
        m->dst.color = (struct pl_color_space){
            .primaries = PL_COLOR_PRIM_BT_2020,
            .transfer = PL_COLOR_TRC_BT_1886,
        };
        if (!nac_set_sdr_gamut(m, gamut_mode, gamut))
            goto fail;
    }
    if (!profile) {
        m->dst.color.hdr.max_luma = target_nits;
        m->dst.color.hdr.min_luma = 0.005f;
    }
    if (!m->src.planes[0].texture || !m->dst.planes[0].texture) goto fail;
    m->params = pl_render_fast_params;
    m->color_map = pl_color_map_default_params;
    m->color_map.lut_size = 1024;
    m->user_tone_fn = m->color_map.tone_mapping_function;
    m->params.color_map_params = &m->color_map;
    m->params.peak_detect_params = NULL;
    if (!nac_set_output_bit_depth(m, 10)) goto fail;
    if (depth_env && *depth_env) {
        char *end = NULL;
        long depth = strtol(depth_env, &end, 10);
        if (!end || *end || !nac_set_output_bit_depth(m, (int)depth))
            goto fail;
    }
    return m;
fail:
    night_arc_destroy(m);
    return NULL;
}

int night_arc_map(struct mapper *m)
{
    if (!pl_render_image(m->renderer,&m->src,&m->dst,&m->params)) return 0;
    return !pl_renderer_get_errors(m->renderer).errors;
}

static bool is_sdr_trc(enum pl_color_transfer trc)
{
    return trc == PL_COLOR_TRC_BT_1886 ||
           trc == PL_COLOR_TRC_GAMMA22 ||
           trc == PL_COLOR_TRC_GAMMA24;
}

int night_arc_is_sdr2020(const struct mapper *m)
{
    return m->dst.color.primaries == PL_COLOR_PRIM_BT_2020 &&
           is_sdr_trc(m->dst.color.transfer);
}

int nac_is_sdr709(const struct mapper *m)
{
    return m->dst.color.primaries == PL_COLOR_PRIM_BT_709 &&
           is_sdr_trc(m->dst.color.transfer);
}

int nac_is_sdr_p3(const struct mapper *m)
{
    return m->dst.color.primaries == PL_COLOR_PRIM_DISPLAY_P3 &&
           is_sdr_trc(m->dst.color.transfer);
}

static bool sdr_target(const struct mapper *m)
{
    return night_arc_is_sdr2020(m) || nac_is_sdr709(m) || nac_is_sdr_p3(m);
}

int nac_set_sdr_gamut(struct mapper *m, const char *gamut_mode, const char *wire_primaries)
{
    if (!m || !sdr_target(m))
        return 0;
    enum pl_color_primaries prim;
    if (gamut_mode && *gamut_mode) {
        if (!strcmp(gamut_mode, "bt709")) {
            if (wire_primaries && *wire_primaries && strcmp(wire_primaries, "bt709") != 0)
                return 0;
            prim = PL_COLOR_PRIM_BT_709;
        } else if (!strcmp(gamut_mode, "dci_p3")) {
            if (wire_primaries && *wire_primaries && strcmp(wire_primaries, "bt709") != 0)
                return 0;
            prim = PL_COLOR_PRIM_DISPLAY_P3;
        } else if (!strcmp(gamut_mode, "bt2020")) {
            if (wire_primaries && *wire_primaries && strcmp(wire_primaries, "bt2020") != 0)
                return 0;
            prim = PL_COLOR_PRIM_BT_2020;
        } else {
            return 0;
        }
    } else if (wire_primaries && *wire_primaries) {
        if (!strcmp(wire_primaries, "bt709"))
            prim = PL_COLOR_PRIM_BT_709;
        else if (!strcmp(wire_primaries, "bt2020"))
            prim = PL_COLOR_PRIM_BT_2020;
        else
            return 0;
    } else {
        prim = PL_COLOR_PRIM_BT_2020;
    }
    m->dst.color.primaries = prim;
    m->dst.color.transfer = is_sdr_trc(m->target_trc) ? m->target_trc : PL_COLOR_TRC_BT_1886;
    return 1;
}

static enum pl_color_transfer nac_trc_from_code(int trc_code)
{
    if (trc_code == 1) return PL_COLOR_TRC_GAMMA22;
    if (trc_code == 2) return PL_COLOR_TRC_GAMMA24;
    return PL_COLOR_TRC_BT_1886;
}

static uint64_t nac_fnv1a64(const void *data, size_t len)
{
    const uint8_t *p = (const uint8_t *)data;
    uint64_t h = 14695981039346656037ULL;
    for (size_t i = 0; i < len; i++)
        h = (h ^ (uint64_t)p[i]) * 1099511628211ULL;
    return h ? h : 1ULL;
}

/* Pass cube_text == NULL or cube_len == 0 to disable active LUT while keeping
 * the parsed table cached in memory for zero-CPU A/B comparison toggles.
 * Pass trc_code < 0 with NULL/0 to purge the cached table explicitly. */
int nac_set_display_lut(struct mapper *m, const char *cube_text, size_t cube_len, int trc_code)
{
    if (!m || !sdr_target(m))
        return 0;
    if (!cube_text || cube_len == 0) {
        m->dst.lut = NULL;
        m->dst.lut_type = PL_LUT_UNKNOWN;
        m->target_trc = PL_COLOR_TRC_BT_1886;
        m->dst.color.transfer = PL_COLOR_TRC_BT_1886;
        if (trc_code < 0) {
            nac_free_cube_lut(&m->cal_lut);
            m->cal_lut_hash = 0;
        }
        return 1;
    }
    if (cube_len > (12u * 1024u * 1024u))
        return 0;
    enum pl_color_transfer trc = nac_trc_from_code(trc_code);
    uint64_t h = nac_fnv1a64(cube_text, cube_len);
    if (m->cal_lut && m->cal_lut_hash == h) {
        m->dst.lut = m->cal_lut;
        m->dst.lut_type = PL_LUT_NATIVE;
        m->target_trc = trc;
        m->dst.color.transfer = trc;
        return 1;
    }
    struct pl_custom_lut *lut = nac_parse_cube_checked(m->log, cube_text, cube_len, NULL);
    if (!lut)
        return 0;
    struct pl_custom_lut *old = m->cal_lut;
    m->cal_lut = lut;
    m->cal_lut_hash = h;
    m->dst.lut = m->cal_lut;
    m->dst.lut_type = PL_LUT_NATIVE;
    m->target_trc = trc;
    m->dst.color.transfer = trc;
    nac_free_cube_lut(&old);
    return 1;
}

int nac_set_output_bit_depth(struct mapper *m, int depth)
{
    if (!m || (depth != 8 && depth != 10 && depth != 12))
        return 0;
    m->output_bit_depth = depth;
    m->dst.repr.bits = (struct pl_bit_encoding){
        .sample_depth = depth,
        .color_depth = depth,
    };
    m->params.dither_params = depth == 8 ? &pl_dither_default_params : NULL;
    return 1;
}

/* Only the approved 4K PQ / YCbCr path uses this adapter. levels describes
 * the pixels downstream of the capture matrix, not the HDMI wire range. */
static int nac_refresh_rpu_mapper_state(struct mapper *m);

int night_arc_set_source(struct mapper *m, int levels, int avi, int anchors,
                         const float v[25], float rows[12])
{
    if (levels < 0 || levels > 2 || anchors < 0 || anchors > 9) return 0;
    const struct pl_tex_params *tex = &m->src.planes[0].texture->params;
    enum pl_color_system sys = pl_color_system_guess_ycbcr(tex->w, tex->h);
    enum pl_color_primaries prim = pl_color_primaries_guess(tex->w, tex->h);
    switch (avi & 15) {
    case 0: break;
    case 1: sys = PL_COLOR_SYSTEM_BT_601; break;
    case 2: sys = PL_COLOR_SYSTEM_BT_709; prim = PL_COLOR_PRIM_BT_709; break;
    case 3:
        if (avi != 0x63) return 0;
        sys = PL_COLOR_SYSTEM_BT_2020_NC;
        prim = PL_COLOR_PRIM_BT_2020;
        break;
    default: return 0;
    }
    if (m->src.repr.sys != sys || m->src.repr.levels != (enum pl_color_levels)levels || m->src.color.primaries != prim)
        pl_reset_detected_peak(m->detector_history);
    m->src.repr.sys = sys;
    m->src.repr.levels = levels;
    m->src.color.primaries = prim;
    struct pl_hdr_metadata hdr = {
        .prim = { {v[0],v[1]}, {v[2],v[3]}, {v[4],v[5]}, {v[6],v[7]} },
        .min_luma = v[8], .max_luma = v[9], .max_cll = v[10], .max_fall = v[11],
        .scene_avg = v[12],
        .ootf = {.target_luma=v[13], .knee_x=v[14], .knee_y=v[15], .num_anchors=anchors},
    };
    memcpy(hdr.ootf.anchors, v+16, anchors * sizeof(float));
    m->src.color.hdr = m->authored = hdr;
    if (m->rpu_active)
        nac_refresh_rpu_mapper_state(m);
    struct pl_color_repr repr = m->src.repr;
    pl_transform3x3 transform = pl_color_repr_decode_ex(&repr, NULL);
    for (int i = 0; i < 3; i++) {
        memcpy(rows+4*i, transform.mat.m[i], 3*sizeof(float));
        rows[4*i+3] = transform.c[i];
    }
    return 1;
}

/* VSIF carries a histogram instead of the SEI's three MaxSCL values.
 * Match pl_map_hdr_metadata's histogram fallback and app-v1 Nit99Y rule. */
void nac_set_hdr10plus_distribution(struct mapper *m, float peak, float nit99)
{
    for (int i = 0; i < 3; i++)
        m->authored.scene_max[i] = peak;
    m->authored.max_pq_y = nit99 > 0 ? pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, nit99) : 0;
    m->authored.avg_pq_y = peak > 0 && nit99 > 0 && m->authored.scene_avg > 0
        ? pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, nit99 / peak * m->authored.scene_avg) : 0;
    m->src.color.hdr = m->authored;
}

int night_arc_set_style(struct mapper *m, const char *name, float gamma)
{
    const struct pl_tone_map_function *curve = pl_find_tone_map_function(name);
    if (!sdr_target(m) || !curve || !(gamma >= 0.8f && gamma <= 1.2f))
        return 0;
    m->user_tone_fn = curve;
    if (!m->rpu_active)
        m->color_map.tone_mapping_function = curve;
    m->adjustment = pl_color_adjustment_neutral;
    m->adjustment.gamma = gamma;
    m->params.color_adjustment = gamma == 1.0f ? NULL : &m->adjustment;
    if (m->rpu_active)
        nac_refresh_rpu_mapper_state(m);
    return 1;
}

int night_arc_set_display(struct mapper *m, float peak, float black)
{
    if (!sdr_target(m) || !(black>=0 && peak>black && peak<=10000)) return 0;
    m->dst.color.hdr.max_luma=peak;
    /* libplacebo reserves literal zero for missing luminance metadata. */
    m->dst.color.hdr.min_luma=black == 0.0f ? PL_COLOR_HDR_BLACK : black;
    if (m->rpu_active)
        nac_refresh_rpu_mapper_state(m);
    return 1;
}

/* A missing field stays zero for libplacebo to infer. A measured zero is
 * represented by its documented physical-black sentinel. */
int night_arc_target_display(struct mapper *m, float peak, float black, unsigned missing,
                             float effective[2])
{
    if (!sdr_target(m) || missing > 3 ||
        (!(missing & 1) && !(peak > 0 && peak <= 10000)) ||
        (!(missing & 2) && !(black >= 0 && black < 10000)) ||
        (!missing && black >= peak))
        return 0;
    struct pl_color_space src=m->src.color, target=m->dst.color;
    target.hdr.max_luma=(missing & 1) ? 0 : peak;
    target.hdr.min_luma=(missing & 2) ? 0 : (black == 0 ? PL_COLOR_HDR_BLACK : black);
    struct pl_color_space inferred=target;
    pl_color_space_infer_map(&src,&inferred);
    if (!(inferred.hdr.max_luma > inferred.hdr.min_luma)) return 0;
    m->dst.color=target;
    effective[0]=inferred.hdr.max_luma;
    effective[1]=(missing & 2) ? inferred.hdr.min_luma : black;
    if (m->rpu_active)
        nac_refresh_rpu_mapper_state(m);
    return 1;
}

static int nac_refresh_rpu_mapper_state(struct mapper *m)
{
    if (!m || !m->rpu_active || m->rpu_raw_len < 71)
        return 0;
    struct nac_dvm_meta meta;
    if (nac_dvm_parse(m->rpu_raw, (u32)m->rpu_raw_len, &meta) != 0)
        return 0;
    struct pl_color_space src_cs = pl_color_space_hdr10, dst_cs = m->dst.color;
    pl_color_space_infer_map(&src_cs, &dst_cs);
    double peak = dst_cs.hdr.max_luma > 0 ? dst_cs.hdr.max_luma : 100.0;
    double black = dst_cs.hdr.min_luma > 0 ? dst_cs.hdr.min_luma : 0.005;
    if (!nac_dv_shot_init(&m->dv_state, &meta, m->rpu_mode, m->rpu_apply_trims,
                          peak, black, m->user_tone_fn))
        return 0;
    m->dv_generation++;
    m->dv_fn_idx = (m->dv_fn_idx + 1) & 15;
    m->dv_fn_slots[m->dv_fn_idx] = (struct pl_tone_map_function){
        .name = "nac_dv_rpu",
        .description = "NIGHT ARC Dolby Vision RPU",
        .scaling = PL_HDR_PQ,
        .map = nac_dv_pl_tone_map_lut,
        .priv = &m->dv_state,
    };
    m->color_map.tone_mapping_function = &m->dv_fn_slots[m->dv_fn_idx];
    m->src.color = pl_color_space_hdr10;
    m->src.color.hdr.min_luma = (float)fmax(m->dv_state.shot_min_nits, 0.0001);
    m->src.color.hdr.max_luma = 10000.0f;
    m->src.color.hdr.max_pq_y = 1.0f;
    /* Monotonic max_fall (only read by pl_hdr_metadata_equal in libplacebo) +
     * 16 rotating function slots ensure pl_tone_map_params_equal() always refreshes
     * its 1D tone-map LUT whenever RPU shot, mode, trims, or display peak change. */
    m->src.color.hdr.max_fall = (float)((m->dv_generation & 0x7ffffu) + 1u);
    /* Keep avg_pq_y / scene_avg at 0 on pl_color_space so libplacebo does not
     * apply a second dt_exposure linear-light divider on top of our already
     * display-referred Dolby RPU tone-mapped LUT. */
    m->src.color.hdr.avg_pq_y = 0.0f;
    m->src.color.hdr.scene_avg = 0.0f;
    return 1;
}

int nac_set_rpu_payload(struct mapper *m, const uint8_t *raw_rpu, size_t raw_len,
                        int rpu_mode, int apply_trims)
{
    if (!m)
        return 0;
    if (!raw_rpu || raw_len == 0 || rpu_mode <= NAC_RPU_MODE_OFF) {
        if (m->rpu_active) {
            m->rpu_active = 0;
            m->rpu_raw_len = 0;
            m->color_map.tone_mapping_function = m->user_tone_fn ? m->user_tone_fn : &pl_tone_map_spline;
            m->src.color.hdr = m->authored;
        }
        return 1;
    }
    if (raw_len < 71 || raw_len > NAC_DVM_MAX_PAYLOAD)
        return 0;
    struct nac_dvm_meta probe;
    if (nac_dvm_parse(raw_rpu, (u32)raw_len, &probe) != 0)
        return 0;
    memcpy(m->rpu_raw, raw_rpu, raw_len);
    m->rpu_raw_len = raw_len;
    m->rpu_mode = rpu_mode;
    m->rpu_apply_trims = apply_trims ? 1 : 0;
    m->rpu_active = 1;
    return nac_refresh_rpu_mapper_state(m);
}

int night_arc_set_volume_rgba32f(struct mapper *m, int enable)
{
    if (!m)
        return 0;
    m->volume_rgba32f = enable ? 1 : 0;
    return 1;
}

int night_arc_prepare_atlas_format(struct mapper *m, unsigned input, unsigned output, int w, int h,
                                   unsigned input_format)
{
    struct pl_opengl_wrap_params wrap = {.texture=input, .width=w, .height=h,
                                         .target=0x0DE1, .iformat=input_format};
    m->atlas_in = pl_opengl_wrap(m->gl->gpu, &wrap);
    wrap.texture = output;
    wrap.iformat = 0x881A;
    m->atlas_out = pl_opengl_wrap(m->gl->gpu, &wrap);
    return m->atlas_in && m->atlas_out;
}

int night_arc_prepare_atlas(struct mapper *m, unsigned input, unsigned output, int w, int h)
{
    return night_arc_prepare_atlas_format(m,input,output,w,h,0x881A);
}

struct nac_vol_hook_ctx {
    int calls;
    int side;
    int grid_n;
    int tiles;
    int rgba32f;
};

struct nac_rpu_in_hook_ctx {
    int calls;
    int out_w;
    int out_h;
    float rpu_off[3];
    float ycc_to_lms_col[9];
    float lms_to_rgb_col[9];
    float sat_gain;
    float chroma_weight;
    int is_ipt;
    struct pl_color_space out_color;
};

static struct pl_hook_res decode_rpu_input_node(void *priv, const struct pl_hook_params *p)
{
    struct nac_rpu_in_hook_ctx *ctx = priv;
    ctx->calls++;
    int ow = ctx->out_w > 0 ? ctx->out_w : 729;
    int oh = ctx->out_h > 0 ? ctx->out_h : 729;
    struct pl_shader_var vars[6] = {
        { .var = pl_var_vec3("nacRpuOff"),     .data = ctx->rpu_off },
        { .var = pl_var_mat3("nacYccToLms"),   .data = ctx->ycc_to_lms_col },
        { .var = pl_var_mat3("nacLmsTo2020"),  .data = ctx->lms_to_rgb_col },
        { .var = pl_var_float("nacSatGain"),   .data = &ctx->sat_gain },
        { .var = pl_var_float("nacChromaW"),   .data = &ctx->chroma_weight },
        { .var = pl_var_int("nacIsIpt"),       .data = &ctx->is_ipt },
    };
    bool ok = pl_shader_custom(p->sh, &(struct pl_custom_shader){
        .input = PL_SHADER_SIG_COLOR,
        .output = PL_SHADER_SIG_COLOR,
        .output_w = ow,
        .output_h = oh,
        .variables = vars,
        .num_variables = 6,
        .body =
            "vec3 v = color.rgb - nacRpuOff;"
            "if (nacIsIpt != 0) {"
            "    float chr = length(v.yz);"
            "    v.x = clamp(v.x * (1.0 + nacChromaW * chr), 0.0, 1.0);"
            "    v.yz *= nacSatGain;"
            "}"
            "vec3 lms_pq = clamp(nacYccToLms * v, 0.0, 1.0);"
            "vec3 e = pow(lms_pq, vec3(1.0 / 78.84375));"
            "vec3 lms_lin = pow(max(e - vec3(0.8359375), 0.0) / "
            "                   max(vec3(18.8515625) - vec3(18.6875) * e, vec3(1e-6)), "
            "                   vec3(1.0 / 0.1593017578125));"
            "vec3 rgb_lin = max(nacLmsTo2020 * lms_lin, 0.0);"
            "if (nacIsIpt == 0 && nacSatGain != 1.0) {"
            "    float y2020 = dot(rgb_lin, vec3(0.2627, 0.6780, 0.0593));"
            "    rgb_lin = max(vec3(y2020) + (rgb_lin - vec3(y2020)) * nacSatGain, 0.0);"
            "}"
            "vec3 yp = pow(rgb_lin, vec3(0.1593017578125));"
            "color.rgb = pow((vec3(0.8359375) + vec3(18.8515625) * yp) / "
            "                (vec3(1.0) + vec3(18.6875) * yp), vec3(78.84375));",
    });
    return (struct pl_hook_res){
        .failed = !ok,
        .output = PL_HOOK_SIG_COLOR,
        .sh = p->sh,
        .repr = pl_color_repr_rgb,
        .color = ctx->out_color,
        .components = 3,
        .rect = p->rect,
    };
}

static void nac_fill_rpu_in_ctx(const struct mapper *m, struct nac_rpu_in_hook_ctx *ctx)
{
    memset(ctx, 0, sizeof(*ctx));
    if (m->atlas_in) {
        ctx->out_w = m->atlas_in->params.w;
        ctx->out_h = m->atlas_in->params.h;
    }
    memcpy(ctx->rpu_off, m->dv_state.ycc_to_lms_off, sizeof(ctx->rpu_off));
    /* Transpose C row-major 3x3 into GLSL column-major mat3 */
    for (int r = 0; r < 3; r++) {
        for (int c = 0; c < 3; c++) {
            ctx->ycc_to_lms_col[c * 3 + r] = m->dv_state.ycc_to_lms_mat[r * 3 + c];
            ctx->lms_to_rgb_col[c * 3 + r] = m->dv_state.lms_to_bt2020_mat[r * 3 + c];
        }
    }
    ctx->sat_gain = m->dv_state.sat_gain;
    ctx->chroma_weight = m->dv_state.chroma_weight;
    ctx->is_ipt = (m->dv_state.meta.signal_color_space == 2U) ? 1 : 0;
    ctx->out_color = m->src.color;
}

static struct pl_hook_res store_volume_node(void *priv, const struct pl_hook_params *p)
{
    struct nac_vol_hook_ctx *ctx = priv;
    ctx->calls++;
    char hdr[160], body[256];
    snprintf(hdr, sizeof(hdr),
             "layout(binding=0,%s) writeonly uniform highp image3D nightArcVolume;",
             ctx->rgba32f ? "rgba32f" : "rgba16f");
    snprintf(body, sizeof(body),
             "ivec2 xy = ivec2(gl_FragCoord.xy);"
             "ivec3 node = ivec3(xy %% %d, xy.x / %d + %d * (xy.y / %d));"
             "if (node.z < %d) imageStore(nightArcVolume, node, color);"
             "discard;",
             ctx->grid_n, ctx->grid_n, ctx->tiles, ctx->grid_n, ctx->grid_n);
    bool ok = pl_shader_custom(p->sh, &(struct pl_custom_shader){
        .input = PL_SHADER_SIG_COLOR, .output = PL_SHADER_SIG_COLOR,
        .output_w = ctx->side, .output_h = ctx->side,
        .header = hdr,
        .body = body,
    });
    return (struct pl_hook_res){.failed=!ok, .output=PL_HOOK_SIG_COLOR, .sh=p->sh,
                                .repr=p->repr, .color=p->color, .components=p->components,
                                .rect=p->rect};
}

static int render_atlas(struct mapper *m, int domain, const struct pl_render_params *params)
{
    struct pl_frame src = m->src, dst = m->dst;
    struct pl_render_params rparams = *params;
    if (domain != 1) src.repr = pl_color_repr_rgb;
    if (domain == 2) dst.color.transfer = PL_COLOR_TRC_LINEAR;
    /* Atlas knots feed a continuous 3D LUT / 3x1D+3D lookup, never 8-bit quantized output. */
    dst.repr.bits = (struct pl_bit_encoding){0};
    rparams.dither_params = NULL;
    src.planes[0].texture = m->atlas_in;
    dst.planes[0].texture = m->atlas_out;

    struct nac_rpu_in_hook_ctx rpu_ctx;
    struct pl_hook rpu_hook;
    const struct pl_hook *merged_hooks[4];
    if (m->rpu_active && m->dv_state.valid && rparams.num_hooks < 3) {
        nac_fill_rpu_in_ctx(m, &rpu_ctx);
        rpu_hook = (struct pl_hook){
            .stages = PL_HOOK_RGB_INPUT,
            .input = PL_HOOK_SIG_COLOR,
            .hook = decode_rpu_input_node,
            .priv = &rpu_ctx,
            .signature = 0x4e415250u ^ (uint32_t)m->dv_state.meta.shot_hash ^ m->dv_generation,
        };
        int nh = 0;
        merged_hooks[nh++] = &rpu_hook;
        for (int i = 0; i < rparams.num_hooks; i++)
            merged_hooks[nh++] = rparams.hooks[i];
        rparams.hooks = merged_hooks;
        rparams.num_hooks = nh;
    }

    return pl_render_image(m->renderer, &src, &dst, &rparams) &&
           !pl_renderer_get_errors(m->renderer).errors;
}

int night_arc_render_atlas_domain(struct mapper *m, int domain)
{
    return render_atlas(m, domain, &m->params);
}

/* Use the very same RGB atlas render. Only redirect the final node store.
 * Supports 81³ (9x9 -> 729x729) and 97³ (10x10 -> 970x970) in RGBA16F or RGBA32F. */
int night_arc_render_volume(struct mapper *m)
{
    if (!m->atlas_in || !m->atlas_out || m->params.num_hooks != 0)
        return 0;
    int w = m->atlas_in->params.w, h = m->atlas_in->params.h;
    if (w != h || m->atlas_out->params.w != w || m->atlas_out->params.h != h)
        return 0;
    struct nac_vol_hook_ctx vctx = {
        .calls = 0,
        .side = w,
        .rgba32f = m->volume_rgba32f,
    };
    if (w == 729) {
        vctx.grid_n = 81;
        vctx.tiles = 9;
    } else if (w == 970) {
        vctx.grid_n = 97;
        vctx.tiles = 10;
    } else {
        return 0;
    }
    uint32_t sig = 0x4e413344u ^ ((uint32_t)vctx.grid_n << 8) ^ (uint32_t)vctx.rgba32f;
    const struct pl_hook hook = {.stages=PL_HOOK_OUTPUT, .input=PL_HOOK_SIG_COLOR,
                                 .hook=store_volume_node, .priv=&vctx, .signature=sig};
    const struct pl_hook *hooks[] = {&hook};
    struct pl_render_params params = m->params;
    params.hooks = hooks;
    params.num_hooks = 1;
    return render_atlas(m, 0, &params) && vctx.calls == 1;
}

int night_arc_render_atlas(struct mapper *m) { return night_arc_render_atlas_domain(m, 0); }

int nac_parse_rpu_summary(const uint8_t *payload, size_t payload_len,
                          uint64_t *out_shot_hash, uint16_t out_info[8],
                          int16_t out_trims[6])
{
    if (!payload || payload_len == 0)
        return 0;
    struct nac_dvm_meta meta;
    if (nac_dvm_parse(payload, payload_len, &meta) != 0)
        return 0;
    if (out_shot_hash)
        *out_shot_hash = meta.shot_hash;
    if (out_info) {
        double p_nits = nac_dv_pq_to_nits((double)meta.l1_max / 4095.0);
        double a_nits = nac_dv_pq_to_nits((double)meta.l1_avg / 4095.0);
        out_info[0] = meta.cm_version;
        out_info[1] = meta.signal_color_space;
        out_info[2] = (uint16_t)fmin(10000.0, fmax(0.0, round(p_nits)));
        out_info[3] = (uint16_t)fmin(4000.0,  fmax(0.0, round(a_nits)));
        if (meta.has_l5) {
            out_info[4] = meta.l5_left;
            out_info[5] = meta.l5_right;
            out_info[6] = meta.l5_top;
            out_info[7] = meta.l5_bottom;
        } else {
            out_info[4] = out_info[5] = out_info[6] = out_info[7] = 0;
        }
    }
    if (out_trims) {
        struct nac_dv_shot_state st;
        if (nac_dv_shot_init(&st, &meta, NAC_RPU_MODE_DV_REF, 1, 100.0, 0.0, NULL)) {
            out_trims[0] = (int16_t)lround(st.trim[0] * 1000.0);
            out_trims[1] = (int16_t)lround(st.trim[1] * 1000.0);
            out_trims[2] = (int16_t)lround(st.trim[2] * 1000.0);
            out_trims[3] = (int16_t)lround((double)st.sat_gain * 1000.0);
            out_trims[4] = (int16_t)lround((double)st.chroma_weight * 1000.0);
            out_trims[5] = (int16_t)((meta.num_l2 > 0 || meta.num_l8 > 0) ? 1 : 0);
        } else {
            memset(out_trims, 0, 6 * sizeof(int16_t));
        }
    }
    return 1;
}

int nac_extract_rpu_from_top(const uint8_t *top, size_t top_len,
                             uint32_t stride, uint32_t width,
                             uint32_t *out_lines,
                             uint8_t *out_payload, size_t payload_cap,
                             uint64_t *out_shot_hash, uint16_t out_info[8])
{
    if (!top || !out_payload || payload_cap < NAC_DVM_MAX_PAYLOAD || stride == 0 || width < 320)
        return 0;
    uint32_t want_lines = nac_dvm_meta_rows(width);
    uint32_t avail_lines = (uint32_t)(top_len / (size_t)stride);
    if (avail_lines == 0)
        return 0;
    if (avail_lines < want_lines)
        want_lines = avail_lines;
    if (out_lines)
        *out_lines = want_lines;
    struct nac_dvm_meta meta;
    uint32_t mpos = 0;
    int plen = nac_dvm_extract_and_parse(top, stride, width, want_lines,
                                         &mpos, out_payload, (uint32_t)payload_cap, &meta);
    if (plen <= 0)
        return 0;
    if (out_shot_hash)
        *out_shot_hash = meta.shot_hash;
    if (out_info) {
        double p_nits = nac_dv_pq_to_nits((double)meta.l1_max / 4095.0);
        double a_nits = nac_dv_pq_to_nits((double)meta.l1_avg / 4095.0);
        out_info[0] = meta.cm_version;
        out_info[1] = meta.signal_color_space;
        out_info[2] = (uint16_t)fmin(10000.0, fmax(0.0, round(p_nits)));
        out_info[3] = (uint16_t)fmin(4000.0,  fmax(0.0, round(a_nits)));
        if (meta.has_l5) {
            out_info[4] = meta.l5_left;
            out_info[5] = meta.l5_right;
            out_info[6] = meta.l5_top;
            out_info[7] = meta.l5_bottom;
        } else {
            out_info[4] = out_info[5] = out_info[6] = out_info[7] = 0;
        }
    }
    return plen;
}

int night_arc_bake_patch(struct mapper *m, unsigned input, unsigned output, int w, int h)
{
    pl_tex base_in=m->atlas_in, base_out=m->atlas_out;
    int ok=night_arc_prepare_atlas_format(m,input,output,w,h,0x8814);
    if (ok) ok=night_arc_render_atlas(m);
    pl_tex_destroy(m->gl->gpu,&m->atlas_in);
    pl_tex_destroy(m->gl->gpu,&m->atlas_out);
    m->atlas_in=base_in;
    m->atlas_out=base_out;
    return ok;
}

/* Use the upstream color shader on weak channels that are sensitive to clipping.
 * Keep decoding identical on both branches. Valid only for this pointwise PQ profile. */
int night_arc_hybrid(struct mapper *m, int tiles, int threshold)
{
    if (!m->hybrid) m->hybrid = pl_dispatch_create(m->log,m->gl->gpu);
    if (!m->hybrid || !m->atlas_out || tiles < 2 || tiles > 13 ||
        threshold < 0 || threshold > 100) return 0;
    pl_shader sh = pl_dispatch_begin(m->hybrid);
    struct pl_color_repr repr = m->src.repr;
    if (!pl_shader_sample_direct(sh,pl_sample_src(.tex=m->src.planes[0].texture))) goto fail;
    pl_shader_decode_color_ex(sh,pl_color_decode_args(.repr=&repr));
    struct pl_shader_desc lut = {
        .desc={.name="trialAtlas",.type=PL_DESC_SAMPLED_TEX},
        .binding={.object=m->atlas_out,.sample_mode=PL_TEX_SAMPLE_LINEAR},
    };
    char body[1024];
    snprintf(body,sizeof(body),
        "const int T=%d,N=T*T; vec3 p=clamp(color.rgb,0.,1.)*float(N-1);"
        "int k=int(floor(p.z)),j=min(k+1,N-1); vec2 uv=(p.xy+.5)/float(T*N);"
        "vec3 a=textureLod(trialAtlas,uv+vec2(k%%T,k/T)/float(T),0.).rgb;"
        "vec3 b=textureLod(trialAtlas,uv+vec2(j%%T,j/T)/float(T),0.).rgb;"
        "vec3 c=mix(a,b,fract(p.z)); float hi=max(c.r,max(c.g,c.b)),lo=min(c.r,min(c.g,c.b));"
        "if(lo>=hi*%d./100.) return vec4(c,1.);",tiles,threshold);
    if (!pl_shader_custom(sh,&(struct pl_custom_shader){
            .body=body,.input=PL_SHADER_SIG_COLOR,.output=PL_SHADER_SIG_COLOR,
            .descriptors=&lut,.num_descriptors=1})) goto fail;
    struct pl_color_space src=m->src.color,dst=m->dst.color;
    pl_color_space_infer_map(&src,&dst);
    pl_shader_color_map_ex(sh,&m->color_map,pl_color_map_args(.src=src,.dst=dst,.state=&m->hybrid_state));
    return pl_dispatch_finish(m->hybrid,pl_dispatch_params(.shader=&sh,.target=m->dst.planes[0].texture));
fail:
    pl_dispatch_abort(m->hybrid,&sh);
    return 0;
}

/* The fragment pass supplies quantized absolute CIE Y in ST 2084 code space.
 * Statistics affect the curve only. The renderer always receives the full frame. */
void night_arc_measure(struct mapper *m, const uint8_t *rgba, int w, int h,
                       const struct scene_rect *active, const uint8_t *exclude)
{
    struct scene_stats stats = night_arc_scene_stats(rgba, w, h, active, exclude);
    m->src.color.hdr.max_pq_y = stats.peak_pq;
    m->src.color.hdr.avg_pq_y = stats.mean_pq;
}

int night_arc_peak(struct mapper *m, float *peak, float *mean)
{
    *peak = m->src.color.hdr.max_pq_y;
    *mean = m->src.color.hdr.avg_pq_y;
    return *peak > 0 && *mean > 0;
}

/* Measure the same expanded source texture as a full libplacebo render.
 * Keep the movie's detector history independent of the synthetic LUT. */
int night_arc_prepare_native_peak(struct mapper *m, unsigned expanded)
{
    if (m->detector_gl || !expanded) return 0;
    m->detector_gl = pl_opengl_create(m->log, pl_opengl_params(.get_proc_addr=m->resolve));
    if (!m->detector_gl) return 0;
    pl_gpu gpu = m->detector_gl->gpu;
    if (!gpu->glsl.compute || !gpu->limits.max_ssbo_size) return 0;
    const struct pl_tex_params *src = &m->src.planes[0].texture->params;
    m->detector = pl_dispatch_create(m->log, gpu);
    m->detector_expanded = pl_opengl_wrap(gpu, &(struct pl_opengl_wrap_params){
        .texture=expanded, .target=0x0DE1, .iformat=0x881A, .width=src->w, .height=src->h,
    });
    return m->detector && m->detector_expanded;
}

int night_arc_submit_native_peak(struct mapper *m)
{
    if (!m->detector || !m->detector_expanded) return 0;
    pl_shader sh = pl_dispatch_begin(m->detector);
    if (!pl_shader_sample_direct(sh,pl_sample_src(.tex=m->detector_expanded))) goto fail;
    struct pl_color_repr repr = m->src.repr;
    pl_shader_decode_color_ex(sh, pl_color_decode_args(.repr=&repr,
        .primaries=m->src.color.primaries, .color_adjustment=m->params.color_adjustment));
    if (!pl_shader_detect_peak(sh, m->src.color, &m->detector_history,
                               &pl_peak_detect_default_params)) goto fail;
    return pl_dispatch_compute(m->detector, pl_dispatch_compute_params(
            .shader=&sh, .width=m->detector_expanded->params.w,
            .height=m->detector_expanded->params.h));
fail:
    pl_dispatch_abort(m->detector, &sh);
    return 0;
}

int night_arc_read_native_peak(struct mapper *m, float result[6])
{
    struct pl_hdr_metadata detected = {0};
    if (!pl_get_detected_hdr_metadata(m->detector_history, &detected)) return 0;
    m->src.color.hdr = m->authored;
    pl_hdr_metadata_merge(&m->src.color.hdr, &detected);
    result[0] = detected.max_pq_y;
    result[1] = detected.avg_pq_y;
    result[2] = detected.scene_avg;
    memcpy(result + 3, detected.scene_max, sizeof(detected.scene_max));
    return 1;
}

int night_arc_native_peak(struct mapper *m, float result[6])
{
    return night_arc_submit_native_peak(m) && night_arc_read_native_peak(m, result);
}

void night_arc_reset(struct mapper *m) {
    pl_reset_detected_peak(m->detector_history);
    if (m->rpu_active)
        nac_refresh_rpu_mapper_state(m);
    else if (m->detector)
        m->src.color.hdr = m->authored;
    pl_renderer_reset(m->renderer);
}

int night_arc_save_shader_cache(struct mapper *m, const char *path)
{
    if (!m->cache) return 0;
    FILE *f = fopen(path, "wb");
    if (!f) return 0;
    int objects = pl_cache_save_file(m->cache, f);
    int ok = !ferror(f);
    return fclose(f) == 0 && ok ? objects : 0;
}

#ifdef PL_TONE_MAP_CONSTANTS
#include <ctype.h>
#include <stdio.h>
#include <libplacebo/shaders/lut.h>

#define NAC_VPP_BLOB_MAGIC    0x38505056U
#define NAC_VPP_BLOB_VERSION  1U
#define NAC_VPP_PEAK_BINS     16
#define NAC_VPP_AVG_BINS      8
#define NAC_VPP_HLG_PEAK_BINS 8
#define NAC_VPP_HLG_AVG_BINS  4
#define NAC_VPP_OE_POINTS     149
#define NAC_VPP_CGAIN_POINTS  65

#define NAC_VPP_LUT3D_MAGIC   0x334c414eU
#define NAC_VPP_LUT3D_VERSION 1U
#define NAC_VPP_LUT3D_SIDE    17
#define NAC_VPP_LUT3D_NODES   (17 * 17 * 17)

struct nac_vpp_lut3d_blob {
    uint32_t magic;
    uint32_t version;
    uint32_t flags;
    uint32_t lut_hash;
    uint16_t rgb12[NAC_VPP_LUT3D_NODES][3];
};

struct nac_vpp_blob {
    uint32_t magic;
    uint32_t version;
    uint32_t peak_nits;
    uint32_t black_microluma;
    uint32_t output_range;
    uint32_t highlight_color;
    uint32_t gamut_mode;
    uint32_t flags;
    int32_t  gmut_coef[9];
    uint16_t peak_anchors_nits[NAC_VPP_PEAK_BINS];
    uint16_t avg_anchors_nits[NAC_VPP_AVG_BINS];
    uint16_t ogain_pq[NAC_VPP_PEAK_BINS][NAC_VPP_AVG_BINS][NAC_VPP_OE_POINTS];
    uint16_t ogain_hlg[NAC_VPP_HLG_PEAK_BINS][NAC_VPP_HLG_AVG_BINS][NAC_VPP_OE_POINTS];
    uint16_t oetf_lut[NAC_VPP_OE_POINTS];
    uint16_t cgain_lut[NAC_VPP_CGAIN_POINTS];
};

static void nac_vpp_gen_oe_x(uint64_t oe_x[NAC_VPP_OE_POINTS])
{
    int bin_num = 0;
    oe_x[0] = 0;
    for (int i = 1; i < 8; i++) {
        bin_num++;
        oe_x[i] = 1ULL << ((i - 1) + 4);
    }
    for (int j = 11; j < 20; j++) {
        for (int i = 0; i < 4; i++) {
            bin_num++;
            oe_x[bin_num] = (1ULL << (j - 2)) * (uint64_t)i + (1ULL << j);
        }
    }
    for (int j = 20; j < 31; j++) {
        for (int i = 0; i < 8; i++) {
            bin_num++;
            oe_x[bin_num] = (1ULL << (j - 3)) * (uint64_t)i + (1ULL << j);
        }
    }
    for (int i = 0; i < 16; i++) {
        bin_num++;
        oe_x[bin_num] = (1ULL << 27) * (uint64_t)i + (1ULL << 31);
    }
    oe_x[NAC_VPP_OE_POINTS - 1] = 0xffffffffULL;
}

#ifdef __aarch64__
static inline void nac_pl_tone_map_infer(struct pl_tone_map_params *tm)
{
    pl_tone_map_params_infer(tm);
}

static inline float nac_pl_tone_map_eval(float in_pq, const struct pl_tone_map_params *tm)
{
    return pl_tone_map_sample(in_pq, tm);
}

static inline struct pl_custom_lut *nac_raw_parse_cube(pl_log log, const char *s, size_t n)
{
    return pl_lut_parse_cube(log, s, n);
}

void nac_free_cube_lut(struct pl_custom_lut **lut)
{
    pl_lut_free(lut);
}
#else
__attribute__((weak)) void pl_tone_map_params_infer(struct pl_tone_map_params *params);
__attribute__((weak)) float pl_tone_map_sample(float x, const struct pl_tone_map_params *params);
__attribute__((weak)) struct pl_custom_lut *pl_lut_parse_cube(pl_log log, const char *str, size_t str_len);
__attribute__((weak)) void pl_lut_free(struct pl_custom_lut **lut);

static inline void nac_pl_tone_map_infer(struct pl_tone_map_params *tm)
{
    if (pl_tone_map_params_infer)
        pl_tone_map_params_infer(tm);
}

static inline float nac_pl_tone_map_eval(float in_pq, const struct pl_tone_map_params *tm)
{
    return pl_tone_map_sample ? pl_tone_map_sample(in_pq, tm) : in_pq;
}

/* Host unit-test fallback matching libplacebo's pl_lut_parse_cube() float[3] layout */
struct nac_host_lut_alloc {
    struct pl_custom_lut pub;
    uint32_t magic;
    float *owned_data;
};

static struct pl_custom_lut *nac_host_fallback_parse_cube(const char *cstr, size_t cstr_len)
{
    const char *p = cstr, *end = cstr + cstr_len;
    int size3d = 0;
    float dmin[3] = { 0.f, 0.f, 0.f }, dmax[3] = { 1.f, 1.f, 1.f };

    while (p < end && !((*p >= '0' && *p <= '9') || *p == '-')) {
        const char *nl = (const char *)memchr(p, '\n', (size_t)(end - p));
        size_t len = nl ? (size_t)(nl - p) : (size_t)(end - p);
        while (len > 0 && isspace((unsigned char)p[0])) { p++; len--; }
        while (len > 0 && isspace((unsigned char)p[len - 1])) len--;
        if (len >= 11 && !strncmp(p, "LUT_3D_SIZE", 11) && isspace((unsigned char)p[11])) {
            char tmp[64] = {0};
            size_t clen = len - 11 < sizeof(tmp) - 1 ? len - 11 : sizeof(tmp) - 1;
            memcpy(tmp, p + 11, clen);
            char *ep = NULL;
            long v = strtol(tmp, &ep, 10);
            if (!ep || v <= 0 || v > 1024) return NULL;
            size3d = (int)v;
        } else if (len >= 10 && !strncmp(p, "DOMAIN_MIN", 10) && isspace((unsigned char)p[10])) {
            char tmp[128] = {0};
            size_t clen = len - 10 < sizeof(tmp) - 1 ? len - 10 : sizeof(tmp) - 1;
            memcpy(tmp, p + 10, clen);
            if (sscanf(tmp, "%f %f %f", &dmin[0], &dmin[1], &dmin[2]) != 3) return NULL;
        } else if (len >= 10 && !strncmp(p, "DOMAIN_MAX", 10) && isspace((unsigned char)p[10])) {
            char tmp[128] = {0};
            size_t clen = len - 10 < sizeof(tmp) - 1 ? len - 10 : sizeof(tmp) - 1;
            memcpy(tmp, p + 10, clen);
            if (sscanf(tmp, "%f %f %f", &dmax[0], &dmax[1], &dmax[2]) != 3) return NULL;
        }
        p = nl ? (nl + 1) : end;
    }
    if (size3d <= 0) return NULL;
    for (int c = 0; c < 3; c++) {
        if ((dmax[c] - dmin[c]) < 1e-6f) return NULL;
    }
    size_t entries = (size_t)size3d * (size_t)size3d * (size_t)size3d;
    struct nac_host_lut_alloc *box = calloc(1, sizeof(*box));
    if (!box) return NULL;
    box->magic = 0x4e4c5554u;
    box->owned_data = malloc(entries * 3u * sizeof(float));
    if (!box->owned_data) { free(box); return NULL; }
    box->pub.size[0] = box->pub.size[1] = box->pub.size[2] = size3d;
    box->pub.data = box->owned_data;

    char numbuf[64];
    for (size_t n = 0; n < entries; n++) {
        for (int c = 0; c < 3; c++) {
            while (p < end && isspace((unsigned char)*p)) p++;
            const char *s0 = p;
            while (p < end && ((*p >= '0' && *p <= '9') || *p == '.' || *p == '-' || *p == '+' || *p == 'e' || *p == 'E'))
                p++;
            size_t flen = (size_t)(p - s0);
            if (flen == 0 || flen >= sizeof(numbuf)) {
                free(box->owned_data); free(box); return NULL;
            }
            memcpy(numbuf, s0, flen);
            numbuf[flen] = '\0';
            char *ep = NULL;
            float val = strtof(numbuf, &ep);
            if (!ep || *ep != '\0') {
                free(box->owned_data); free(box); return NULL;
            }
            box->owned_data[n * 3u + (size_t)c] = (val - dmin[c]) / (dmax[c] - dmin[c]);
        }
    }
    return &box->pub;
}

static inline struct pl_custom_lut *nac_raw_parse_cube(pl_log log, const char *s, size_t n)
{
    if (pl_lut_parse_cube)
        return pl_lut_parse_cube(log, s, n);
    return nac_host_fallback_parse_cube(s, n);
}

void nac_free_cube_lut(struct pl_custom_lut **lut)
{
    if (!lut || !*lut) return;
    if (pl_lut_free) {
        pl_lut_free(lut);
        return;
    }
    struct nac_host_lut_alloc *box = (struct nac_host_lut_alloc *)(*lut);
    if (box->magic == 0x4e4c5554u) {
        free(box->owned_data);
        box->owned_data = NULL;
        free(box);
    }
    *lut = NULL;
}
#endif

/* Pre-screen .cube headers before pl_lut_parse_cube():
 * 1) Strip leading UTF-8 BOM (\xEF\xBB\xBF)
 * 2) Reject 1D LUTs and 1D+3D combo .cube files (which pl_lut_parse_cube misreads silently!)
 * 3) Reject non-[0,1] LUT_*_INPUT_RANGE keywords
 * Error codes: 0 = OK, -1 = invalid/oversize, -2 = 1D or 1D+3D combo LUT, -3 = custom INPUT_RANGE
 */
static int nac_preprocess_cube_header(const char **p_str, size_t *p_len)
{
    if (!p_str || !*p_str || !p_len)
        return -1;
    const char *s = *p_str;
    size_t n = *p_len;
    if (n == 0 || n > (12u * 1024u * 1024u))
        return -1;
    if (n >= 3 && (uint8_t)s[0] == 0xEFu && (uint8_t)s[1] == 0xBBu && (uint8_t)s[2] == 0xBFu) {
        s += 3;
        n -= 3;
    }
    if (n == 0)
        return -1;

    const char *p = s, *end = s + n;
    bool has_1d = false, has_3d = false;
    while (p < end) {
        const char *nl = (const char *)memchr(p, '\n', (size_t)(end - p));
        const char *ls = p;
        size_t len = nl ? (size_t)(nl - p) : (size_t)(end - p);
        while (len > 0 && (ls[0] == ' ' || ls[0] == '\t' || ls[0] == '\r')) { ls++; len--; }
        while (len > 0 && (ls[len - 1] == ' ' || ls[len - 1] == '\t' || ls[len - 1] == '\r')) len--;
        if (len > 0) {
            char c0 = ls[0];
            if ((c0 >= '0' && c0 <= '9') || c0 == '-' || c0 == '+' || c0 == '.') {
                /* pl_lut_parse_cube checks raw column-0 str.buf[0] for [0-9-]; ensure compatibility */
                if (!((p[0] >= '0' && p[0] <= '9') || p[0] == '-'))
                    return -1;
                break;
            }
            if (c0 != '#') {
                if (len >= 11 && !strncmp(ls, "LUT_1D_SIZE", 11) && (len == 11 || isspace((unsigned char)ls[11])))
                    has_1d = true;
                else if (len >= 11 && !strncmp(ls, "LUT_3D_SIZE", 11) && (len == 11 || isspace((unsigned char)ls[11])))
                    has_3d = true;
                else if ((len >= 18 && !strncmp(ls, "LUT_1D_INPUT_RANGE", 18)) ||
                         (len >= 18 && !strncmp(ls, "LUT_3D_INPUT_RANGE", 18))) {
                    char rbuf[96] = {0};
                    size_t rlen = len - 18 < sizeof(rbuf) - 1 ? len - 18 : sizeof(rbuf) - 1;
                    memcpy(rbuf, ls + 18, rlen);
                    float r0 = -1.f, r1 = -1.f;
                    if (sscanf(rbuf, "%f %f", &r0, &r1) != 2 || fabs((double)r0) > 1e-4 || fabs((double)r1 - 1.0) > 1e-4)
                        return -3;
                }
            }
        }
        p = nl ? (nl + 1) : end;
    }
    if (has_1d)
        return -2;
    if (!has_3d)
        return -1;
    *p_str = s;
    *p_len = n;
    return 0;
}

struct pl_custom_lut *nac_parse_cube_checked(pl_log log, const char *cube_text,
                                             size_t cube_len, int *out_err)
{
    if (out_err) *out_err = -1;
    const char *s = cube_text;
    size_t n = cube_len;
    int pre = nac_preprocess_cube_header(&s, &n);
    if (pre != 0) {
        if (out_err) *out_err = pre;
        return NULL;
    }
    struct pl_custom_lut *lut = nac_raw_parse_cube(log, s, n);
    if (!lut) {
        if (out_err) *out_err = -1;
        return NULL;
    }
    int nx = lut->size[0], ny = lut->size[1], nz = lut->size[2];
    if (nx != ny || ny != nz || nx < 17 || nx > 65 || !lut->data) {
        nac_free_cube_lut(&lut);
        if (out_err) *out_err = -4;
        return NULL;
    }
    if (out_err) *out_err = 0;
    return lut;
}

int nac_validate_cube_lut_ex(const char *cube_text, size_t cube_len, int *out_err)
{
    int err = -1;
    struct pl_custom_lut *lut = nac_parse_cube_checked(NULL, cube_text, cube_len, &err);
    if (out_err) *out_err = err;
    if (!lut)
        return 0;
    int nx = lut->size[0];
    nac_free_cube_lut(&lut);
    return nx;
}

/* Returns cubic LUT side N (17..65) if valid, or 0 if invalid / unsupported size. */
int nac_validate_cube_lut(const char *cube_text, size_t cube_len)
{
    return nac_validate_cube_lut_ex(cube_text, cube_len, NULL);
}

/* Sample pl_custom_lut (float[3] RGB per vertex; R-innermost, G-middle, B-outermost)
 * with exact FP64 tetrahedral interpolation. */
static void nac_sample_pl_lut_tetra(const struct pl_custom_lut *lut,
                                    double rx, double gx, double bx,
                                    double out_rgb[3])
{
    int n = lut->size[0];
    double pr = fmin(fmax(rx, 0.0), 1.0) * (double)(n - 1);
    double pg = fmin(fmax(gx, 0.0), 1.0) * (double)(n - 1);
    double pb = fmin(fmax(bx, 0.0), 1.0) * (double)(n - 1);

    int ir = (int)floor(pr); if (ir > n - 2) ir = n - 2; if (ir < 0) ir = 0;
    int ig = (int)floor(pg); if (ig > n - 2) ig = n - 2; if (ig < 0) ig = 0;
    int ib = (int)floor(pb); if (ib > n - 2) ib = n - 2; if (ib < 0) ib = 0;

    double fr = fmin(fmax(pr - (double)ir, 0.0), 1.0);
    double fg = fmin(fmax(pg - (double)ig, 0.0), 1.0);
    double fb = fmin(fmax(pb - (double)ib, 0.0), 1.0);

    int s1r, s1g, s1b, s2r, s2g, s2b;
    double f1, f2, f3;
    if (fr >= fg) {
        if (fg >= fb)      { s1r=1;s1g=0;s1b=0; s2r=1;s2g=1;s2b=0; f1=fr;f2=fg;f3=fb; }
        else if (fr >= fb) { s1r=1;s1g=0;s1b=0; s2r=1;s2g=0;s2b=1; f1=fr;f2=fb;f3=fg; }
        else               { s1r=0;s1g=0;s1b=1; s2r=1;s2g=0;s2b=1; f1=fb;f2=fr;f3=fg; }
    } else {
        if (fr >= fb)      { s1r=0;s1g=1;s1b=0; s2r=1;s2g=1;s2b=0; f1=fg;f2=fr;f3=fb; }
        else if (fg >= fb) { s1r=0;s1g=1;s1b=0; s2r=0;s2g=1;s2b=1; f1=fg;f2=fb;f3=fr; }
        else               { s1r=0;s1g=0;s1b=1; s2r=0;s2g=1;s2b=1; f1=fb;f2=fg;f3=fr; }
    }

    #define NAC_LUT_RGB_PTR(dr, dg, db) \
        (&lut->data[(((size_t)(ib + (db)) * (size_t)n + (size_t)(ig + (dg))) * (size_t)n + (size_t)(ir + (dr))) * 3u])
    const float *c0 = NAC_LUT_RGB_PTR(0, 0, 0);
    const float *c1 = NAC_LUT_RGB_PTR(s1r, s1g, s1b);
    const float *c2 = NAC_LUT_RGB_PTR(s2r, s2g, s2b);
    const float *c3 = NAC_LUT_RGB_PTR(1, 1, 1);
    #undef NAC_LUT_RGB_PTR

    for (int ch = 0; ch < 3; ch++) {
        double v = (double)c0[ch]
                 + ((double)c1[ch] - (double)c0[ch]) * f1
                 + ((double)c2[ch] - (double)c1[ch]) * f2
                 + ((double)c3[ch] - (double)c2[ch]) * f3;
        out_rgb[ch] = fmin(fmax(v, 0.0), 1.0);
    }
}

static double nac_eval_1d_linear(const double f[257], double x)
{
    double p = fmin(fmax(x, 0.0), 1.0) * 256.0;
    int idx = (int)floor(p);
    if (idx >= 256) return f[256];
    if (idx < 0) return f[0];
    double t = p - (double)idx;
    return f[idx] * (1.0 - t) + f[idx + 1] * t;
}

static double nac_invert_1d_monotonic(const double f[257], double u)
{
    if (u <= f[0]) return 0.0;
    if (u >= f[256]) return 1.0;
    int lo = 0, hi = 256;
    while (hi - lo > 1) {
        int mid = (lo + hi) >> 1;
        if (f[mid] <= u) lo = mid;
        else hi = mid;
    }
    double span = f[hi] - f[lo];
    double t = (span > 1e-12) ? ((u - f[lo]) / span) : 0.0;
    return ((double)lo + fmin(fmax(t, 0.0), 1.0)) / 256.0;
}

static uint16_t nac_vpp_eval_ogain_point(const struct pl_tone_map_params *tm,
                                         double x_norm, double full_nits,
                                         double black_nits, double peak_nits,
                                         double exposure_k, int output_range,
                                         double unity_gain)
{
    double in_nits = x_norm * full_nits;
    if (in_nits < 1e-6)
        in_nits = 1e-6;
    float in_pq = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, (float)in_nits);
    float out_pq = nac_pl_tone_map_eval(in_pq, tm);
    double out_nits = pl_hdr_rescale(PL_HDR_PQ, PL_HDR_NITS, out_pq);
    if (out_nits < black_nits)
        out_nits = black_nits;
    if (out_nits > peak_nits)
        out_nits = peak_nits;
    double y_norm;
    if (output_range == 1) {
        y_norm = peak_nits > 0.0 ? (out_nits / peak_nits) : 0.0;
    } else {
        double span = peak_nits - black_nits;
        y_norm = span > 1e-6 ? ((out_nits - black_nits) / span) : 0.0;
    }
    if (y_norm < 0.0) y_norm = 0.0;
    if (y_norm > 1.0) y_norm = 1.0;
    double u = y_norm / exposure_k;
    double gain = (x_norm > 1e-9) ? (unity_gain * (u / x_norm)) : (unity_gain * (1.0 / exposure_k));
    if (gain < 1.0) gain = 1.0;
    if (gain > 4095.0) gain = 4095.0;
    return (uint16_t)llround(gain);
}

static int nac_vpp_build_blob_internal(const char *curve_name,
                                       double peak_nits, double black_nits,
                                       double gamma_value, int output_range,
                                       int highlight_color, int gamut_mode,
                                       const struct pl_custom_lut *cal_lut,
                                       int trc_code,
                                       void *out_buf, size_t out_cap,
                                       void *out_lut3d_blob, size_t lut3d_cap,
                                       int *out_has_lut3d)
{
    if (out_has_lut3d)
        *out_has_lut3d = 0;
    if (!out_buf || out_cap < sizeof(struct nac_vpp_blob))
        return 0;
    const char *cname = (curve_name && *curve_name) ? curve_name : "spline";
    const struct pl_tone_map_function *fn = pl_find_tone_map_function(cname);
    if (!fn)
        fn = pl_find_tone_map_function("spline");
    if (!fn)
        return 0;

    if (!(peak_nits >= 20.0 && peak_nits <= 10000.0))
        peak_nits = 100.0;
    if (!(black_nits >= 0.0 && black_nits < peak_nits))
        black_nits = 0.005;
    double adj_gamma = gamma_value;
    if (adj_gamma > 1.6 && adj_gamma <= 3.2)
        adj_gamma = adj_gamma / 2.2;
    if (!(adj_gamma >= 0.8 && adj_gamma <= 1.2))
        adj_gamma = 1.0;
    if (output_range != 0 && output_range != 1)
        output_range = 0;
    if (highlight_color < 0 || highlight_color > 2)
        highlight_color = 1;
    if (gamut_mode < 0 || gamut_mode > 2)
        gamut_mode = 0;
    if (output_range == 1)
        gamut_mode = 0; /* HDR10 container always uses native BT.2020 */

    struct nac_vpp_blob *b = (struct nac_vpp_blob *)out_buf;
    memset(b, 0, sizeof(*b));
    b->magic = NAC_VPP_BLOB_MAGIC;
    b->version = NAC_VPP_BLOB_VERSION;
    b->peak_nits = (uint32_t)llround(peak_nits);
    b->black_microluma = (uint32_t)llround(black_nits * 1000000.0);
    b->output_range = (uint32_t)output_range;
    b->highlight_color = (uint32_t)highlight_color;
    b->gamut_mode = (uint32_t)gamut_mode;

    /* 1. Pre-Blend 3x3 Gamut Matrix via native libplacebo (2048 = 1.0) */
    enum pl_color_primaries dst_prim = PL_COLOR_PRIM_BT_2020;
    if (gamut_mode == 1)
        dst_prim = PL_COLOR_PRIM_BT_709;
    else if (gamut_mode == 2)
        dst_prim = PL_COLOR_PRIM_DISPLAY_P3;

    if (dst_prim == PL_COLOR_PRIM_BT_2020) {
        b->gmut_coef[0] = 2048;
        b->gmut_coef[4] = 2048;
        b->gmut_coef[8] = 2048;
    } else {
        pl_matrix3x3 mat = pl_get_color_mapping_matrix(
            pl_raw_primaries_get(PL_COLOR_PRIM_BT_2020),
            pl_raw_primaries_get(dst_prim),
            PL_INTENT_RELATIVE_COLORIMETRIC);
        for (int r = 0; r < 3; r++) {
            for (int c = 0; c < 3; c++) {
                long v = lround((double)mat.m[r][c] * 2048.0);
                if (v < -8192) v = -8192;
                if (v > 8191)  v = 8191;
                b->gmut_coef[r * 3 + c] = (int32_t)v;
            }
        }
    }

    /* 2. Exposure factor K avoids 12-bit OGAIN ceiling (4095/64 = 63.98x) on
     * low-nit projectors (< 160 nits) while preserving full log-knot density.
     * Shared identically between OGAIN and OETF so calibrated 3D-LUT never blows out. */
    double exposure_k = (peak_nits < 200.0) ? (200.0 / peak_nits) : 1.0;
    if (exposure_k > 8.0)
        exposure_k = 8.0;

    uint64_t oe_x[NAC_VPP_OE_POINTS];
    nac_vpp_gen_oe_x(oe_x);

    static const uint16_t pq_peaks[NAC_VPP_PEAK_BINS] = {
        100, 150, 200, 300, 400, 600, 800, 1000,
        1250, 1600, 2000, 2600, 3400, 4500, 6500, 10000
    };
    static const uint16_t pq_avgs[NAC_VPP_AVG_BINS] = {
        5, 12, 25, 50, 90, 150, 250, 400
    };
    static const uint16_t hlg_peaks[NAC_VPP_HLG_PEAK_BINS] = {
        100, 180, 280, 400, 550, 700, 850, 1000
    };
    static const uint16_t hlg_avgs[NAC_VPP_HLG_AVG_BINS] = {
        10, 40, 110, 250
    };
    memcpy(b->peak_anchors_nits, pq_peaks, sizeof(pq_peaks));
    memcpy(b->avg_anchors_nits, pq_avgs, sizeof(pq_avgs));

    float eff_black = (float)(black_nits <= 0.0 ? PL_COLOR_HDR_BLACK : black_nits);
    float out_min_pq = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, eff_black);
    float out_max_pq = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, (float)peak_nits);
    float in_min_pq  = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, 0.005f);

    /* 3. PQ 2D Tone-Mapping OGAIN Family (64 = 1.0x) */
    for (int pi = 0; pi < NAC_VPP_PEAK_BINS; pi++) {
        float src_max_nits = (float)pq_peaks[pi];
        if (src_max_nits < (float)peak_nits)
            src_max_nits = (float)peak_nits;
        float in_max_pq = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, src_max_nits);

        for (int ai = 0; ai < NAC_VPP_AVG_BINS; ai++) {
            float src_avg_nits = (float)pq_avgs[ai];
            if (src_avg_nits > src_max_nits * 0.85f)
                src_avg_nits = src_max_nits * 0.85f;
            float in_avg_pq = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, src_avg_nits);

            struct pl_tone_map_params tm = {
                .function = fn,
                .constants = { PL_TONE_MAP_CONSTANTS },
                .input_scaling = PL_HDR_PQ,
                .output_scaling = PL_HDR_PQ,
                .input_min = in_min_pq,
                .input_max = in_max_pq,
                .input_avg = in_avg_pq,
                .output_min = out_min_pq,
                .output_max = out_max_pq,
            };
            nac_pl_tone_map_infer(&tm);

            for (int k = 0; k < NAC_VPP_OE_POINTS; k++) {
                double x_norm = (double)oe_x[k] / 4294967295.0;
                if (k == 0)
                    x_norm = (double)oe_x[1] / 4294967295.0;
                b->ogain_pq[pi][ai][k] = nac_vpp_eval_ogain_point(
                    &tm, x_norm, 10000.0, black_nits, peak_nits,
                    exposure_k, output_range, 64.0);
            }
        }
    }

    /* 4. HLG 2D Tone-Mapping OGAIN Family (512 = 1.0x, 1.0 = 1000 nits) */
    for (int pi = 0; pi < NAC_VPP_HLG_PEAK_BINS; pi++) {
        float src_max_nits = (float)hlg_peaks[pi];
        if (src_max_nits < (float)peak_nits)
            src_max_nits = (float)peak_nits;
        float in_max_pq = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, src_max_nits);

        for (int ai = 0; ai < NAC_VPP_HLG_AVG_BINS; ai++) {
            float src_avg_nits = (float)hlg_avgs[ai];
            if (src_avg_nits > src_max_nits * 0.85f)
                src_avg_nits = src_max_nits * 0.85f;
            float in_avg_pq = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, src_avg_nits);

            struct pl_tone_map_params tm = {
                .function = fn,
                .constants = { PL_TONE_MAP_CONSTANTS },
                .input_scaling = PL_HDR_PQ,
                .output_scaling = PL_HDR_PQ,
                .input_min = in_min_pq,
                .input_max = in_max_pq,
                .input_avg = in_avg_pq,
                .output_min = out_min_pq,
                .output_max = out_max_pq,
            };
            nac_pl_tone_map_infer(&tm);

            for (int k = 0; k < NAC_VPP_OE_POINTS; k++) {
                double x_norm = (double)oe_x[k] / 4294967295.0;
                if (k == 0)
                    x_norm = (double)oe_x[1] / 4294967295.0;
                b->ogain_hlg[pi][ai][k] = nac_vpp_eval_ogain_point(
                    &tm, x_norm, 1000.0, black_nits, peak_nits,
                    exposure_k, output_range, 512.0);
            }
        }
    }

    /* Optional 1D (149pt OETF) + 3D (17^3 x 12-bit) hybrid decomposition when
     * an SDR display calibration .cube is active. */
    bool use_lut3d = (cal_lut != NULL &&
                      output_range == 0 &&
                      out_lut3d_blob != NULL &&
                      lut3d_cap >= sizeof(struct nac_vpp_lut3d_blob));
    double f_gray[257];
    if (use_lut3d) {
        static const double luma_w[3][3] = {
            { 0.2627, 0.6780, 0.0593 }, /* 0 = bt2020 */
            { 0.2126, 0.7152, 0.0722 }, /* 1 = bt709  */
            { 0.2290, 0.6917, 0.0793 }, /* 2 = dci_p3 */
        };
        const double *w = luma_w[(gamut_mode >= 0 && gamut_mode <= 2) ? gamut_mode : 0];
        double g_raw[257];
        for (int i = 0; i <= 256; i++) {
            double x = (double)i / 256.0;
            double rgb[3];
            nac_sample_pl_lut_tetra(cal_lut, x, x, x, rgb);
            g_raw[i] = w[0] * rgb[0] + w[1] * rgb[1] + w[2] * rgb[2];
        }
        if ((g_raw[256] - g_raw[0]) < 0.50) {
            for (int i = 0; i <= 256; i++)
                f_gray[i] = (double)i / 256.0;
        } else {
            /* Two-sided bounded-slope regularization [0.25, 4.0]: extracts smooth
             * gamma curvature into 149pt OETF while preventing near-black dead-zone
             * tables from stretching 17^3 dark cells. */
            double base0 = g_raw[0];
            double span0 = g_raw[256] - g_raw[0];
            double prev_norm = 0.0;
            f_gray[0] = 0.0;
            for (int i = 1; i <= 256; i++) {
                double norm = (g_raw[i] - base0) / span0;
                if (norm < 0.0) norm = 0.0;
                if (norm > 1.0) norm = 1.0;
                double step = norm - prev_norm;
                prev_norm = norm;
                if (step < (0.25 / 256.0)) step = 0.25 / 256.0;
                if (step > (4.0 / 256.0))  step = 4.0 / 256.0;
                f_gray[i] = f_gray[i - 1] + step;
            }
            double top = f_gray[256];
            for (int i = 1; i < 256; i++)
                f_gray[i] /= top;
            f_gray[256] = 1.0;
        }
    }

    /* 5. 149-point 12-bit OETF LUT (ITU-R BT.1886 / Gamma 2.2 / Gamma 2.4 + 1D shaper, or HDR10 Peak PQ) */
    int eff_trc = use_lut3d ? trc_code : 0;
    double lw_g = pow(peak_nits, 1.0 / 2.4);
    double lb_g = black_nits > 0.0 ? pow(black_nits, 1.0 / 2.4) : 0.0;
    double denom = (lw_g - lb_g) > 1e-9 ? (lw_g - lb_g) : 1.0;
    double bt1886_a = pow(denom, 2.4);
    double bt1886_b = lb_g / denom;

    for (int k = 0; k < NAC_VPP_OE_POINTS; k++) {
        double u = (double)oe_x[k] / 4294967295.0;
        double y = u * exposure_k;
        if (y < 0.0) y = 0.0;
        if (y > 1.0) y = 1.0;

        double code_01;
        if (output_range == 1) {
            double y_adj = (adj_gamma != 1.0 && y > 0.0) ? pow(y, 1.0 / adj_gamma) : y;
            double luma = y_adj * peak_nits;
            code_01 = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, (float)luma);
        } else {
            double v;
            if (eff_trc == 1) {
                v = (y > 0.0) ? pow(y, 1.0 / 2.2) : 0.0;
            } else if (eff_trc == 2) {
                v = (y > 0.0) ? pow(y, 1.0 / 2.4) : 0.0;
            } else {
                double luma = black_nits + y * (peak_nits - black_nits);
                v = pow(fmax(luma, black_nits) / bt1886_a, 1.0 / 2.4) - bt1886_b;
            }
            if (v < 0.0) v = 0.0;
            if (v > 1.0) v = 1.0;
            code_01 = (adj_gamma != 1.0 && v > 0.0) ? pow(v, 1.0 / adj_gamma) : v;
            if (use_lut3d)
                code_01 = nac_eval_1d_linear(f_gray, fmin(fmax(code_01, 0.0), 1.0));
        }
        if (code_01 < 0.0) code_01 = 0.0;
        if (code_01 > 1.0) code_01 = 1.0;
        long cv = lround(code_01 * 4095.0);
        if (cv < 0) cv = 0;
        if (cv > 4095) cv = 4095;
        b->oetf_lut[k] = (uint16_t)cv;
    }

    /* 6. 65-point CGAIN LUT driven by libplacebo film_strength (0.0 / 0.3 / 0.7).
     * Below knee (~0.5 encoded luma): exact 1.0x (1024) chromaticity preservation;
     * above knee: smooth physiological highlight convergence toward white. */
    static const double film_strengths[3] = { 0.0, 0.3, 0.7 };
    double fstr = film_strengths[highlight_color];
    for (int i = 0; i < NAC_VPP_CGAIN_POINTS; i++) {
        double t = (double)i / (double)(NAC_VPP_CGAIN_POINTS - 1);
        double cg = 1.0;
        if (fstr > 0.0 && t > 0.50) {
            double h = (t - 0.50) / 0.50;
            /* Smooth Hermite roll-off matching film highlight convergence */
            double roll = h * h * (3.0 - 2.0 * h);
            cg = 1.0 - 0.52 * fstr * roll;
        }
        long cv = lround(cg * 1024.0);
        if (cv < 256) cv = 256;
        if (cv > 2048) cv = 2048;
        b->cgain_lut[i] = (uint16_t)cv;
    }

    /* 7. Bake T7 SRAM-ordered 17^3 x 12-bit residual 3D-LUT (R outer, G mid, B inner) */
    if (use_lut3d) {
        struct nac_vpp_lut3d_blob *lb = (struct nac_vpp_lut3d_blob *)out_lut3d_blob;
        memset(lb, 0, sizeof(*lb));
        double inv_axis[17];
        for (int m = 0; m < 17; m++)
            inv_axis[m] = nac_invert_1d_monotonic(f_gray, (double)m / 16.0);

        uint32_t fnv = 2166136261u;
        for (int r = 0; r < 17; r++) {
            for (int g = 0; g < 17; g++) {
                for (int bl = 0; bl < 17; bl++) {
                    int addr = (r * 17 + g) * 17 + bl;
                    double rgb[3];
                    nac_sample_pl_lut_tetra(cal_lut, inv_axis[r], inv_axis[g], inv_axis[bl], rgb);
                    for (int ch = 0; ch < 3; ch++) {
                        long q = lround(rgb[ch] * 4095.0);
                        if (q < 0) q = 0;
                        if (q > 4095) q = 4095;
                        lb->rgb12[addr][ch] = (uint16_t)q;
                        fnv = (fnv ^ (uint32_t)q) * 16777619u;
                    }
                }
            }
        }
        if (fnv == 0) fnv = 1u;
        lb->magic = NAC_VPP_LUT3D_MAGIC;
        lb->version = NAC_VPP_LUT3D_VERSION;
        lb->flags = 1u;
        lb->lut_hash = fnv;
        if (out_has_lut3d)
            *out_has_lut3d = 1;
    }

    return (int)sizeof(*b);
}

/* Pure-CPU VPP hardware LUT generator powered 100% by native libplacebo math.
 * Returns sizeof(struct nac_vpp_blob) on success, 0 on invalid arguments. */
int nac_vpp_build_blob(const char *curve_name, double peak_nits, double black_nits,
                       double gamma_value, int output_range, int highlight_color,
                       int gamut_mode, void *out_buf, size_t out_cap)
{
    return nac_vpp_build_blob_internal(curve_name, peak_nits, black_nits,
                                       gamma_value, output_range,
                                       highlight_color, gamut_mode,
                                       NULL, 0, out_buf, out_cap,
                                       NULL, 0, NULL);
}

int nac_vpp_build_calibrated_blobs(const char *curve_name,
                                   double peak_nits, double black_nits,
                                   double gamma_value, int output_range,
                                   int highlight_color, int gamut_mode,
                                   const char *cube_text, size_t cube_len,
                                   int trc_code,
                                   void *out_vpp_blob, size_t vpp_cap,
                                   void *out_lut3d_blob, size_t lut3d_cap,
                                   int *out_has_lut3d)
{
    if (out_has_lut3d)
        *out_has_lut3d = 0;
    struct pl_custom_lut *lut = NULL;
    if (cube_text && cube_len > 0 && output_range == 0 &&
        out_lut3d_blob && lut3d_cap >= sizeof(struct nac_vpp_lut3d_blob)) {
        lut = nac_parse_cube_checked(NULL, cube_text, cube_len, NULL);
    }
    int bytes = nac_vpp_build_blob_internal(curve_name, peak_nits, black_nits,
                                            gamma_value, output_range,
                                            highlight_color, gamut_mode,
                                            lut, trc_code,
                                            out_vpp_blob, vpp_cap,
                                            out_lut3d_blob, lut3d_cap,
                                            out_has_lut3d);
    nac_free_cube_lut(&lut);
    return bytes;
}

/* Build an un-decoupled Direct 17^3 x 12-bit NAL3 hardware 3D-LUT blob for
 * SDR Native Passthrough (where VD1_HDR2 OETF is bypassed and pixels entering
 * VPP_LUT3D are already Gamma-encoded [0, 1] in the target SDR gamut).
 * slot_index: 1 = SDR BT.709, 2 = SDR BT.2020 (encoded in flags bits [3:2]).
 * Returns sizeof(struct nac_vpp_lut3d_blob) (29496) on success, 0 on error. */
int nac_vpp_build_direct_lut3d_blob(const char *cube_text, size_t cube_len,
                                    int slot_index,
                                    void *out_lut3d_blob, size_t lut3d_cap)
{
    if (!cube_text || cube_len == 0 || slot_index < 0 || slot_index > 2 ||
        !out_lut3d_blob || lut3d_cap < sizeof(struct nac_vpp_lut3d_blob))
        return 0;
    struct pl_custom_lut *lut = nac_parse_cube_checked(NULL, cube_text, cube_len, NULL);
    if (!lut)
        return 0;

    struct nac_vpp_lut3d_blob *lb = (struct nac_vpp_lut3d_blob *)out_lut3d_blob;
    memset(lb, 0, sizeof(*lb));
    uint32_t fnv = 2166136261u ^ ((uint32_t)(slot_index + 1) * 2654435761u);
    for (int r = 0; r < 17; r++) {
        double rx = (double)r / 16.0;
        for (int g = 0; g < 17; g++) {
            double gx = (double)g / 16.0;
            for (int bl = 0; bl < 17; bl++) {
                double bx = (double)bl / 16.0;
                int addr = (r * 17 + g) * 17 + bl;
                double rgb[3];
                nac_sample_pl_lut_tetra(lut, rx, gx, bx, rgb);
                for (int ch = 0; ch < 3; ch++) {
                    long q = lround(rgb[ch] * 4095.0);
                    if (q < 0) q = 0;
                    if (q > 4095) q = 4095;
                    lb->rgb12[addr][ch] = (uint16_t)q;
                    fnv = (fnv ^ (uint32_t)q) * 16777619u;
                }
            }
        }
    }
    nac_free_cube_lut(&lut);
    if (fnv == 0)
        fnv = 1u;
    lb->magic = NAC_VPP_LUT3D_MAGIC;
    lb->version = NAC_VPP_LUT3D_VERSION;
    lb->flags = 1u | (((uint32_t)slot_index & 0x3u) << 2);
    lb->lut_hash = fnv;
    return (int)sizeof(*lb);
}

#define NAC_VPP_RPU_LIVE_MAGIC   0x5250554cU
#define NAC_VPP_RPU_LIVE_VERSION 1U

struct nac_vpp_rpu_live {
    uint32_t magic;
    uint32_t version;
    uint32_t flags;
    uint32_t peak_nits;
    uint64_t shot_hash;
    int32_t  ipt_in_q10[9];
    int32_t  ipt_pre_q10[3];
    int32_t  tvled_gmut_q8[9];
    uint16_t l1_peak_nits;
    uint16_t l1_avg_nits;
    uint16_t l5_bars[4];
    uint16_t ogain_lut[NAC_VPP_OE_POINTS];
    uint16_t oetf_lut[NAC_VPP_OE_POINTS];
    uint16_t cgain_lut[NAC_VPP_CGAIN_POINTS];
};

/* Build a per-shot 846-byte `struct nac_vpp_rpu_live` blob for Engine 2 (T7 VPP)
 * combining RPU IPT/YCbCr->LMS->2020 matrices, gamut reduction, L1/L3/L2/L8
 * Dolby Reference / Hybrid / Custom tone-mapping OGAIN, and calibrated OETF. */
int nac_vpp_build_rpu_live_blob(const uint8_t *raw_rpu, size_t raw_len,
                                int rpu_mode, int apply_trims,
                                const char *curve_name,
                                double peak_nits, double black_nits,
                                double gamma_value, int output_range,
                                int highlight_color, int gamut_mode,
                                const char *cube_text, size_t cube_len,
                                int trc_code,
                                void *out_rpu_live, size_t out_cap)
{
    if (!raw_rpu || raw_len < 71 || raw_len > NAC_DVM_MAX_PAYLOAD ||
        !out_rpu_live || out_cap < sizeof(struct nac_vpp_rpu_live))
        return 0;

    struct nac_dvm_meta meta;
    if (nac_dvm_parse(raw_rpu, (u32)raw_len, &meta) != 0)
        return 0;

    const char *cname = (curve_name && *curve_name) ? curve_name : "spline";
    const struct pl_tone_map_function *fn = pl_find_tone_map_function(cname);
    if (!fn)
        fn = pl_find_tone_map_function("spline");

    if (!(peak_nits >= 20.0 && peak_nits <= 10000.0))
        peak_nits = 100.0;
    if (!(black_nits >= 0.0 && black_nits < peak_nits))
        black_nits = 0.005;
    double adj_gamma = gamma_value;
    if (adj_gamma > 1.6 && adj_gamma <= 3.2)
        adj_gamma = adj_gamma / 2.2;
    if (!(adj_gamma >= 0.8 && adj_gamma <= 1.2))
        adj_gamma = 1.0;
    if (output_range != 0 && output_range != 1)
        output_range = 0;
    if (highlight_color < 0 || highlight_color > 2)
        highlight_color = 1;
    if (gamut_mode < 0 || gamut_mode > 2)
        gamut_mode = 0;
    if (output_range == 1)
        gamut_mode = 0;

    struct nac_dv_shot_state st;
    int eff_mode = (rpu_mode >= 1 && rpu_mode <= 3) ? rpu_mode : NAC_RPU_MODE_DV_REF;
    if (!nac_dv_shot_init(&st, &meta, eff_mode, apply_trims, peak_nits, black_nits, fn))
        return 0;

    int32_t gmut_q11[9] = { 2048, 0, 0, 0, 2048, 0, 0, 0, 2048 };
    enum pl_color_primaries dst_prim = PL_COLOR_PRIM_BT_2020;
    if (gamut_mode == 1)
        dst_prim = PL_COLOR_PRIM_BT_709;
    else if (gamut_mode == 2)
        dst_prim = PL_COLOR_PRIM_DISPLAY_P3;

    if (dst_prim != PL_COLOR_PRIM_BT_2020) {
        pl_matrix3x3 mat = pl_get_color_mapping_matrix(
            pl_raw_primaries_get(PL_COLOR_PRIM_BT_2020),
            pl_raw_primaries_get(dst_prim),
            PL_INTENT_RELATIVE_COLORIMETRIC);
        for (int r = 0; r < 3; r++) {
            for (int c = 0; c < 3; c++) {
                long v = lround((double)mat.m[r][c] * 2048.0);
                if (v < -8192) v = -8192;
                if (v > 8191)  v = 8191;
                gmut_q11[r * 3 + c] = (int32_t)v;
            }
        }
    }

    struct nac_vpp_rpu_live *rl = (struct nac_vpp_rpu_live *)out_rpu_live;
    memset(rl, 0, sizeof(*rl));
    rl->magic = NAC_VPP_RPU_LIVE_MAGIC;
    rl->version = NAC_VPP_RPU_LIVE_VERSION;
    rl->flags = 1u
              | (meta.cm_version >= 40 ? 2u : 0u)
              | ((meta.has_l5 && (meta.l5_left | meta.l5_right | meta.l5_top | meta.l5_bottom)) ? 4u : 0u);
    rl->peak_nits = (uint32_t)llround(peak_nits);
    rl->shot_hash = meta.shot_hash;
    rl->l1_peak_nits = (uint16_t)fmin(10000.0, fmax(1.0, round(st.shot_max_nits)));
    rl->l1_avg_nits  = (uint16_t)fmin(4000.0,  fmax(1.0, round(st.shot_avg_nits)));
    rl->l5_bars[0] = meta.l5_left;
    rl->l5_bars[1] = meta.l5_right;
    rl->l5_bars[2] = meta.l5_top;
    rl->l5_bars[3] = meta.l5_bottom;

    nac_dv_build_vpp_hw_matrices(&st, gmut_q11,
                                 (output_range == 1 || dst_prim == PL_COLOR_PRIM_BT_2020),
                                 rl->ipt_in_q10, rl->ipt_pre_q10, rl->tvled_gmut_q8);

    double exposure_k = (peak_nits < 200.0) ? (200.0 / peak_nits) : 1.0;
    if (exposure_k > 8.0)
        exposure_k = 8.0;

    uint64_t oe_x[NAC_VPP_OE_POINTS];
    nac_vpp_gen_oe_x(oe_x);

    /* 149-point per-shot RPU OGAIN LUT */
    for (int k = 0; k < NAC_VPP_OE_POINTS; k++) {
        double x_norm = (double)oe_x[k] / 4294967295.0;
        if (k == 0)
            x_norm = (double)oe_x[1] / 4294967295.0;
        double in_nits = fmax(x_norm * 10000.0, 1e-6);
        double out_nits = nac_dv_eval_nits(&st, in_nits);
        double y_norm;
        if (output_range == 1) {
            y_norm = (peak_nits > 0.0) ? (out_nits / peak_nits) : 0.0;
        } else {
            double span = peak_nits - black_nits;
            y_norm = (span > 1e-6) ? ((out_nits - black_nits) / span) : 0.0;
        }
        y_norm = fmin(1.0, fmax(0.0, y_norm));
        double u = y_norm / exposure_k;
        double gain = (x_norm > 1e-9) ? (64.0 * (u / x_norm)) : (64.0 / exposure_k);
        if (gain < 1.0) gain = 1.0;
        if (gain > 4095.0) gain = 4095.0;
        rl->ogain_lut[k] = (uint16_t)llround(gain);
    }

    /* Optional 1D .cube shaper alignment for OETF when SDR calibration LUT is active */
    struct pl_custom_lut *cal_lut = NULL;
    if (cube_text && cube_len > 0 && output_range == 0)
        cal_lut = nac_parse_cube_checked(NULL, cube_text, cube_len, NULL);
    bool use_lut3d = (cal_lut != NULL && output_range == 0);
    double f_gray[257];
    if (use_lut3d) {
        static const double luma_w[3][3] = {
            { 0.2627, 0.6780, 0.0593 },
            { 0.2126, 0.7152, 0.0722 },
            { 0.2290, 0.6917, 0.0793 },
        };
        const double *w = luma_w[(gamut_mode >= 0 && gamut_mode <= 2) ? gamut_mode : 0];
        double g_raw[257];
        for (int i = 0; i <= 256; i++) {
            double x = (double)i / 256.0;
            double rgb[3];
            nac_sample_pl_lut_tetra(cal_lut, x, x, x, rgb);
            g_raw[i] = w[0] * rgb[0] + w[1] * rgb[1] + w[2] * rgb[2];
        }
        if ((g_raw[256] - g_raw[0]) < 0.50) {
            for (int i = 0; i <= 256; i++)
                f_gray[i] = (double)i / 256.0;
        } else {
            double base0 = g_raw[0];
            double span0 = g_raw[256] - g_raw[0];
            double prev_norm = 0.0;
            f_gray[0] = 0.0;
            for (int i = 1; i <= 256; i++) {
                double norm = fmin(1.0, fmax(0.0, (g_raw[i] - base0) / span0));
                double step = norm - prev_norm;
                prev_norm = norm;
                if (step < (0.25 / 256.0)) step = 0.25 / 256.0;
                if (step > (4.0 / 256.0))  step = 4.0 / 256.0;
                f_gray[i] = f_gray[i - 1] + step;
            }
            double top = f_gray[256];
            for (int i = 1; i < 256; i++)
                f_gray[i] /= top;
            f_gray[256] = 1.0;
        }
    }
    nac_free_cube_lut(&cal_lut);

    int eff_trc = use_lut3d ? trc_code : 0;
    double lw_g = pow(peak_nits, 1.0 / 2.4);
    double lb_g = black_nits > 0.0 ? pow(black_nits, 1.0 / 2.4) : 0.0;
    double denom = (lw_g - lb_g) > 1e-9 ? (lw_g - lb_g) : 1.0;
    double bt1886_a = pow(denom, 2.4);
    double bt1886_b = lb_g / denom;

    for (int k = 0; k < NAC_VPP_OE_POINTS; k++) {
        double u = (double)oe_x[k] / 4294967295.0;
        double y = fmin(1.0, fmax(0.0, u * exposure_k));
        double code_01;
        if (output_range == 1) {
            double y_adj = (adj_gamma != 1.0 && y > 0.0) ? pow(y, 1.0 / adj_gamma) : y;
            code_01 = pl_hdr_rescale(PL_HDR_NITS, PL_HDR_PQ, (float)(y_adj * peak_nits));
        } else {
            double v;
            if (eff_trc == 1) {
                v = (y > 0.0) ? pow(y, 1.0 / 2.2) : 0.0;
            } else if (eff_trc == 2) {
                v = (y > 0.0) ? pow(y, 1.0 / 2.4) : 0.0;
            } else {
                double luma = black_nits + y * (peak_nits - black_nits);
                v = pow(fmax(luma, black_nits) / bt1886_a, 1.0 / 2.4) - bt1886_b;
            }
            v = fmin(1.0, fmax(0.0, v));
            code_01 = (adj_gamma != 1.0 && v > 0.0) ? pow(v, 1.0 / adj_gamma) : v;
            if (use_lut3d)
                code_01 = nac_eval_1d_linear(f_gray, fmin(1.0, fmax(0.0, code_01)));
        }
        long cv = lround(fmin(1.0, fmax(0.0, code_01)) * 4095.0);
        if (cv < 0) cv = 0;
        if (cv > 4095) cv = 4095;
        rl->oetf_lut[k] = (uint16_t)cv;
    }

    static const double film_strengths[3] = { 0.0, 0.3, 0.7 };
    double fstr = film_strengths[highlight_color];
    for (int i = 0; i < NAC_VPP_CGAIN_POINTS; i++) {
        double t = (double)i / (double)(NAC_VPP_CGAIN_POINTS - 1);
        double cg = 1.0;
        if (fstr > 0.0 && t > 0.50) {
            double h = (t - 0.50) / 0.50;
            cg = 1.0 - 0.52 * fstr * (h * h * (3.0 - 2.0 * h));
        }
        long cv = lround(cg * 1024.0);
        if (cv < 256) cv = 256;
        if (cv > 2048) cv = 2048;
        rl->cgain_lut[i] = (uint16_t)cv;
    }

    return (int)sizeof(*rl);
}

static inline uint32_t nac_t7_read_byte(const uint8_t *row_ptr, size_t row_bytes, int offset)
{
    if (offset < 0)
        return 0u;
    size_t phys = (size_t)offset ^ 7u;
    return (phys < row_bytes) ? (uint32_t)row_ptr[phys] : 0u;
}

static inline void nac_t7_unpack_pair(const uint8_t *row_ptr, size_t row_bytes,
                                      int pair_idx, uint32_t out4[4])
{
    int base = pair_idx * 6;
    uint32_t n0 = nac_t7_read_byte(row_ptr, row_bytes, base + 2);
    uint32_t n1 = nac_t7_read_byte(row_ptr, row_bytes, base + 5);
    out4[0] = (nac_t7_read_byte(row_ptr, row_bytes, base + 0) << 4) | (n0 >> 4);
    out4[1] = (nac_t7_read_byte(row_ptr, row_bytes, base + 1) << 4) | (n0 & 0xfu);
    out4[2] = (nac_t7_read_byte(row_ptr, row_bytes, base + 3) << 4) | (n1 >> 4);
    out4[3] = (nac_t7_read_byte(row_ptr, row_bytes, base + 4) << 4) | (n1 & 0xfu);
}

/* Unpack 10-bit 4:2:2 AMLY 40-bit pair (5 bytes/pair, WORDS_SWAP=1 -> offset^7)
 * into ITU-R BT.2100 12-bit code scale (val10 << 2: 64->256, 512->2048, 940->3760)
 * in the same [Cb, Y0, Cr, Y1] order as nac_t7_unpack_pair(). */
static inline void nac_amly10_unpack_pair(const uint8_t *row_ptr, size_t row_bytes,
                                          int pair_idx, uint32_t out4[4])
{
    int start = pair_idx * 5;
    uint32_t a = nac_t7_read_byte(row_ptr, row_bytes, start + 0);
    uint32_t b = nac_t7_read_byte(row_ptr, row_bytes, start + 1);
    uint32_t c = nac_t7_read_byte(row_ptr, row_bytes, start + 2);
    uint32_t d = nac_t7_read_byte(row_ptr, row_bytes, start + 3);
    uint32_t e = nac_t7_read_byte(row_ptr, row_bytes, start + 4);
    uint32_t y0_10 = (a << 2) | (b >> 6);
    uint32_t cb_10 = ((b & 63u) << 4) | (c >> 4);
    uint32_t y1_10 = ((c & 15u) << 6) | (d >> 2);
    uint32_t cr_10 = ((d & 3u) << 8) | e;
    out4[0] = cb_10 << 2;
    out4[1] = y0_10 << 2;
    out4[2] = cr_10 << 2;
    out4[3] = y1_10 << 2;
}

static void nac_sort_u16_small(uint16_t *arr, int n)
{
    for (int i = 1; i < n; i++) {
        uint16_t v = arr[i];
        int j = i - 1;
        while (j >= 0 && arr[j] > v) {
            arr[j + 1] = arr[j];
            j--;
        }
        arr[j + 1] = v;
    }
}

static void nac_rgb_lin_to_cie1976_uv(const double rgb_lin[3], int gamut_code,
                                      double *out_u, double *out_v, double *out_y)
{
    /* Standard D65 RGB -> CIE 1931 XYZ matrices: 0=BT.2020, 1=BT.709, 2=DCI-P3(D65) */
    static const double m_xyz[3][9] = {
        { 0.6369580, 0.1446169, 0.1688810,
          0.2627002, 0.6779981, 0.0593017,
          0.0000000, 0.0280727, 1.0609851 },
        { 0.4123908, 0.3575843, 0.1804808,
          0.2126390, 0.7151687, 0.0721923,
          0.0193308, 0.1191948, 0.9505322 },
        { 0.4865709, 0.2656677, 0.1982173,
          0.2289746, 0.6917385, 0.0792869,
          0.0000000, 0.0451134, 1.0439444 },
    };
    const double *m = m_xyz[(gamut_code >= 0 && gamut_code <= 2) ? gamut_code : 0];
    double r = fmax(0.0, rgb_lin[0]);
    double g = fmax(0.0, rgb_lin[1]);
    double b = fmax(0.0, rgb_lin[2]);
    double X = m[0] * r + m[1] * g + m[2] * b;
    double Y = m[3] * r + m[4] * g + m[5] * b;
    double Z = m[6] * r + m[7] * g + m[8] * b;
    double denom = X + 15.0 * Y + 3.0 * Z;
    *out_y = Y;
    if (denom > 1e-9) {
        *out_u = fmin(0.65, fmax(0.0, (4.0 * X) / denom));
        *out_v = fmin(0.65, fmax(0.0, (9.0 * Y) / denom));
    } else {
        *out_u = 0.19783;
        *out_v = 0.46833;
    }
}

/* Analyze 16 pre-copied active T7 native rows (`rows_buf`, size = `num_rows * pitch`)
 * on an A53 worker thread with zero OpenGL/DMA-BUF dependency.
 * Outputs:
 *   - out_hist128[128]     : 128-bin ST.2084 PQ MaxRGB histogram
 *   - out_parade[3*64*3]   : [ch=0..2][col=0..63][p=0..2 (P10,P50,P95)] in 0..1000 PQ permille
 *   - out_uv_samples[256*5]: up to 256 deduplicated CIE 1976 [u*10000, v*10000, r8, g8, b8]
 *   - out_stats_nits[2]    : [p99_peak_nits, mean_nits]
 * Returns number of valid CIE u'v' scatter samples written (0..256), or -1 on invalid args.
 */
int nac_scope_analyze_t7_rows(const uint8_t *rows_buf, size_t buf_len,
                              int width, int num_rows, int pitch,
                              int active_x0, int active_x1,
                              int is_tvled,
                              const uint8_t *raw_rpu, size_t raw_rpu_len,
                              int rpu_mode, int apply_trims,
                              uint32_t out_hist128[128],
                              uint16_t out_parade[576],
                              uint16_t out_uv_samples[1280],
                              uint32_t out_stats_nits[2])
{
    int min_pitch = is_tvled ? (width * 3) : ((width >> 1) * 5);
    if (!rows_buf || width < 128 || (width & 1) != 0 || num_rows <= 0 || num_rows > 32 ||
        pitch < min_pitch || buf_len < (size_t)num_rows * (size_t)pitch ||
        !out_hist128 || !out_parade || !out_uv_samples || !out_stats_nits)
        return -1;
    bool is_amly10 = (!is_tvled && pitch < width * 3);

    memset(out_hist128, 0, 128 * sizeof(uint32_t));
    memset(out_parade, 0, 576 * sizeof(uint16_t));
    out_stats_nits[0] = 0;
    out_stats_nits[1] = 0;

    int x0 = (active_x0 >= 0 && active_x0 < width) ? active_x0 : 0;
    int x1 = (active_x1 > x0 && active_x1 <= width) ? active_x1 : width;
    if (x1 - x0 < 64) {
        x0 = 0;
        x1 = width;
    }
    int pair_lo = x0 >> 1;
    int pair_hi = (x1 >> 1) - 1;
    if (pair_hi <= pair_lo) {
        pair_lo = 0;
        pair_hi = (width >> 1) - 1;
    }
    int pair_span = pair_hi - pair_lo + 1;

    struct nac_dv_shot_state dv_st;
    bool have_dv_st = false;
    if (is_tvled && raw_rpu && raw_rpu_len >= 71 && raw_rpu_len <= NAC_DVM_MAX_PAYLOAD) {
        struct nac_dvm_meta meta;
        if (nac_dvm_parse(raw_rpu, (u32)raw_rpu_len, &meta) == 0) {
            int eff_m = (rpu_mode >= 1 && rpu_mode <= 3) ? rpu_mode : NAC_RPU_MODE_DV_REF;
            have_dv_st = nac_dv_shot_init(&dv_st, &meta, eff_m, apply_trims ? 1 : 0,
                                          100.0, 0.005, NULL) != 0;
        }
    }

    /* Default Profile-5 IPT-PQ-C2 fallback matrices if RPU packet wasn't passed */
    static const float def_ipt_mat[9] = {
        1.0f,  0.0976f,  0.2052f,
        1.0f, -0.1139f,  0.1332f,
        1.0f,  0.0326f, -0.6769f
    };
    static const float def_lms2rgb_mat[9] = {
         3.2383f, -2.3252f,  0.0869f,
        -0.7192f,  1.8779f, -0.1587f,
        -0.0029f, -0.0713f,  1.0742f
    };

    uint8_t uv_seen[1024];
    memset(uv_seen, 0, sizeof(uv_seen));
    int uv_cnt = 0;
    double nits_sum = 0.0;
    uint32_t total_px = 0;

    for (int col = 0; col < 64; col++) {
        int px = pair_lo + ((col * pair_span + 32) / 64);
        if (px < pair_lo) px = pair_lo;
        if (px > pair_hi) px = pair_hi;

        uint16_t col_vals[3][64];
        int col_n = 0;

        for (int r = 0; r < num_rows; r++) {
            const uint8_t *row_ptr = rows_buf + (size_t)r * (size_t)pitch;
            uint32_t p4[4];
            if (is_amly10)
                nac_amly10_unpack_pair(row_ptr, (size_t)pitch, px, p4);
            else
                nac_t7_unpack_pair(row_ptr, (size_t)pitch, px, p4);

            for (int sub = 0; sub < 2; sub++) {
                uint32_t y_12  = (sub == 0) ? p4[1] : p4[3];
                uint32_t c0_12 = p4[0];
                uint32_t c1_12 = p4[2];
                double rgb_lin[3], rgb_pq[3];

                if (is_tvled) {
                    const float *m_y2l = have_dv_st ? dv_st.ycc_to_lms_mat : def_ipt_mat;
                    const float *m_l2r = have_dv_st ? dv_st.lms_to_bt2020_mat : def_lms2rgb_mat;
                    double off0 = have_dv_st ? (double)dv_st.ycc_to_lms_off[0] : 0.0;
                    double off1 = have_dv_st ? (double)dv_st.ycc_to_lms_off[1] : 0.5;
                    double off2 = have_dv_st ? (double)dv_st.ycc_to_lms_off[2] : 0.5;
                    bool is_ipt = !have_dv_st || (dv_st.meta.signal_color_space == 2U);
                    double sat_g = have_dv_st ? (double)dv_st.sat_gain : 1.0;
                    double chr_w = have_dv_st ? (double)dv_st.chroma_weight : 0.0;

                    double vx = (double)y_12 / 4095.0 - off0;
                    double vy = fmin(1.0, fmax(0.0, ((double)c0_12 - 2048.0) / 4096.0 + 0.5)) - off1;
                    double vz = fmin(1.0, fmax(0.0, ((double)c1_12 - 2048.0) / 4096.0 + 0.5)) - off2;
                    if (is_ipt) {
                        double chr = sqrt(vy * vy + vz * vz);
                        vx = fmin(1.0, fmax(0.0, vx * (1.0 + chr_w * chr)));
                        vy *= sat_g;
                        vz *= sat_g;
                    }
                    double lms_lin[3];
                    for (int c = 0; c < 3; c++) {
                        double lpq = m_y2l[c * 3 + 0] * vx + m_y2l[c * 3 + 1] * vy + m_y2l[c * 3 + 2] * vz;
                        lpq = fmin(1.0, fmax(0.0, lpq));
                        lms_lin[c] = nac_dv_pq_to_nits(lpq) * 0.0001;
                    }
                    for (int c = 0; c < 3; c++) {
                        rgb_lin[c] = fmax(0.0, m_l2r[c * 3 + 0] * lms_lin[0] +
                                               m_l2r[c * 3 + 1] * lms_lin[1] +
                                               m_l2r[c * 3 + 2] * lms_lin[2]);
                    }
                    if (!is_ipt && sat_g != 1.0) {
                        double y2020 = 0.2627 * rgb_lin[0] + 0.6780 * rgb_lin[1] + 0.0593 * rgb_lin[2];
                        for (int c = 0; c < 3; c++)
                            rgb_lin[c] = fmax(0.0, y2020 + (rgb_lin[c] - y2020) * sat_g);
                    }
                    for (int c = 0; c < 3; c++)
                        rgb_pq[c] = nac_dv_nits_to_pq(fmin(10000.0, rgb_lin[c] * 10000.0));
                } else {
                    double yn = fmin(1.0, fmax(0.0, ((double)y_12 - 256.0) / 3504.0));
                    double cb = ((double)c0_12 - 2048.0) / 3584.0;
                    double cr = ((double)c1_12 - 2048.0) / 3584.0;
                    rgb_pq[0] = fmin(1.0, fmax(0.0, yn + 1.4746 * cr));
                    rgb_pq[1] = fmin(1.0, fmax(0.0, yn - 0.16455312684366 * cb - 0.57135312684366 * cr));
                    rgb_pq[2] = fmin(1.0, fmax(0.0, yn + 1.8814 * cb));
                    for (int c = 0; c < 3; c++)
                        rgb_lin[c] = nac_dv_pq_to_nits(rgb_pq[c]) * 0.0001;
                }

                double max_pq = fmax(rgb_pq[0], fmax(rgb_pq[1], rgb_pq[2]));
                int hbin = (int)floor(max_pq * 127.999);
                if (hbin < 0) hbin = 0;
                if (hbin > 127) hbin = 127;
                out_hist128[hbin]++;

                double max_lin = fmax(rgb_lin[0], fmax(rgb_lin[1], rgb_lin[2]));
                nits_sum += fmin(10000.0, max_lin * 10000.0);
                total_px++;

                if (col_n < 64) {
                    for (int c = 0; c < 3; c++) {
                        int pm = (int)lround(fmin(1.0, fmax(0.0, rgb_pq[c])) * 1000.0);
                        col_vals[c][col_n] = (uint16_t)pm;
                    }
                    col_n++;
                }

                if (uv_cnt < 256 && max_lin > 2e-5) {
                    double u_val, v_val, y_val;
                    nac_rgb_lin_to_cie1976_uv(rgb_lin, 0, &u_val, &v_val, &y_val);
                    if (y_val > 1e-5) {
                        int gx = (int)floor((u_val / 0.64) * 31.999);
                        int gy = (int)floor((v_val / 0.64) * 31.999);
                        if (gx < 0) gx = 0;
                        if (gx > 31) gx = 31;
                        if (gy < 0) gy = 0;
                        if (gy > 31) gy = 31;
                        int gidx = (gy << 5) | gx;
                        if (!uv_seen[gidx]) {
                            uv_seen[gidx] = 1;
                            /* Normalize RGB for vivid displayable dot color on scope */
                            double norm_c = 1.0 / fmax(max_lin, 1e-6);
                            uint16_t *dst = &out_uv_samples[uv_cnt * 5];
                            dst[0] = (uint16_t)lround(u_val * 10000.0);
                            dst[1] = (uint16_t)lround(v_val * 10000.0);
                            dst[2] = (uint16_t)lround(fmin(1.0, pow(fmin(1.0, rgb_lin[0] * norm_c), 0.45)) * 220.0 + 35.0);
                            dst[3] = (uint16_t)lround(fmin(1.0, pow(fmin(1.0, rgb_lin[1] * norm_c), 0.45)) * 220.0 + 35.0);
                            dst[4] = (uint16_t)lround(fmin(1.0, pow(fmin(1.0, rgb_lin[2] * norm_c), 0.45)) * 220.0 + 35.0);
                            uv_cnt++;
                        }
                    }
                }
            }
        }

        if (col_n > 0) {
            int i_p10 = (col_n * 10) / 100;
            int i_p50 = (col_n * 50) / 100;
            int i_p95 = (col_n * 95) / 100;
            if (i_p95 >= col_n) i_p95 = col_n - 1;
            for (int c = 0; c < 3; c++) {
                nac_sort_u16_small(col_vals[c], col_n);
                uint16_t *pdst = &out_parade[(c * 64 + col) * 3];
                pdst[0] = col_vals[c][i_p10];
                pdst[1] = col_vals[c][i_p50];
                pdst[2] = col_vals[c][i_p95];
            }
        }
    }

    if (total_px > 0) {
        uint32_t thresh = (total_px * 995u) / 1000u;
        uint32_t acc = 0;
        int pbin = 127;
        for (int b = 0; b < 128; b++) {
            acc += out_hist128[b];
            if (acc >= thresh) {
                pbin = b;
                break;
            }
        }
        double p_pq = ((double)pbin + 0.5) / 128.0;
        out_stats_nits[0] = (uint32_t)lround(fmin(10000.0, fmax(1.0, nac_dv_pq_to_nits(p_pq))));
        out_stats_nits[1] = (uint32_t)lround(fmin(4000.0, fmax(1.0, nits_sum / (double)total_px)));
    }
    return uv_cnt;
}

/* Sample 65-point active & reference tone-mapping curves (in 0..4095 normalized
 * output PQ or display range) + export 12-int RPU/curve telemetry summary for
 * instant zero-roundtrip Web & OSD curve overlays. */
int nac_scope_sample_curve_65(const uint8_t *raw_rpu, size_t raw_len,
                              int rpu_mode, int apply_trims,
                              const char *curve_name,
                              double src_peak_nits, double src_avg_nits,
                              double dst_peak_nits, double dst_black_nits,
                              double gamma_value, int output_range,
                              uint16_t out_active_65[65],
                              uint16_t out_ref_65[65],
                              int32_t out_rpu_math[12])
{
    if (!out_active_65 || !out_ref_65 || !out_rpu_math)
        return 0;
    memset(out_rpu_math, 0, 12 * sizeof(int32_t));

    if (!(dst_peak_nits >= 20.0 && dst_peak_nits <= 10000.0))
        dst_peak_nits = 100.0;
    if (!(dst_black_nits >= 0.0 && dst_black_nits < dst_peak_nits))
        dst_black_nits = 0.005;
    double adj_gamma = gamma_value;
    if (adj_gamma > 1.6 && adj_gamma <= 3.2)
        adj_gamma = adj_gamma / 2.2;
    if (!(adj_gamma >= 0.8 && adj_gamma <= 1.2))
        adj_gamma = 1.0;

    const char *cname = (curve_name && *curve_name) ? curve_name : "spline";
    const struct pl_tone_map_function *fn = pl_find_tone_map_function(cname);
    if (!fn)
        fn = pl_find_tone_map_function("spline");

    double dst_min_pq = nac_dv_nits_to_pq(fmax(dst_black_nits, 0.0001));
    double dst_max_pq = nac_dv_nits_to_pq(dst_peak_nits);
    double pq_span = fmax(1e-6, dst_max_pq - dst_min_pq);

    struct nac_dvm_meta meta;
    if (raw_rpu && raw_len >= 71 && raw_len <= NAC_DVM_MAX_PAYLOAD &&
        rpu_mode >= 1 && nac_dvm_parse(raw_rpu, (u32)raw_len, &meta) == 0) {
        struct nac_dv_shot_state st_act, st_ref;
        int eff_m = (rpu_mode >= 1 && rpu_mode <= 3) ? rpu_mode : NAC_RPU_MODE_DV_REF;
        if (nac_dv_shot_init(&st_act, &meta, eff_m, apply_trims ? 1 : 0,
                             dst_peak_nits, dst_black_nits, fn) &&
            nac_dv_shot_init(&st_ref, &meta, NAC_RPU_MODE_DV_REF, 1,
                             dst_peak_nits, dst_black_nits, fn)) {
            int knee_k = 64;
            for (int k = 0; k < 65; k++) {
                double in_pq = (double)k / 64.0;
                double opq_act = nac_dv_eval_pq(&st_act, in_pq);
                double opq_ref = nac_dv_eval_pq(&st_ref, in_pq);
                if (knee_k == 64 && k > 4 && (in_pq - opq_act) > 0.015)
                    knee_k = k;
                double y_act, y_ref;
                if (output_range == 1) {
                    y_act = opq_act;
                    y_ref = opq_ref;
                } else {
                    y_act = fmin(1.0, fmax(0.0, (opq_act - dst_min_pq) / pq_span));
                    y_ref = fmin(1.0, fmax(0.0, (opq_ref - dst_min_pq) / pq_span));
                    if (adj_gamma != 1.0) {
                        y_act = (y_act > 0.0) ? pow(y_act, 1.0 / adj_gamma) : 0.0;
                        y_ref = (y_ref > 0.0) ? pow(y_ref, 1.0 / adj_gamma) : 0.0;
                    }
                }
                out_active_65[k] = (uint16_t)lround(fmin(1.0, fmax(0.0, y_act)) * 4095.0);
                out_ref_65[k]    = (uint16_t)lround(fmin(1.0, fmax(0.0, y_ref)) * 4095.0);
            }
            double knee_nits = nac_dv_pq_to_nits((double)knee_k / 64.0);
            out_rpu_math[0]  = 1;
            out_rpu_math[1]  = (int32_t)meta.cm_version;
            out_rpu_math[2]  = (int32_t)meta.eff_min;
            out_rpu_math[3]  = (int32_t)meta.eff_avg;
            out_rpu_math[4]  = (int32_t)meta.eff_max;
            out_rpu_math[5]  = (int32_t)((meta.num_l2 > 0 || meta.num_l8 > 0) ? 1 : 0);
            out_rpu_math[6]  = (int32_t)lround(st_ref.trim[0] * 10000.0);
            out_rpu_math[7]  = (int32_t)lround(st_ref.trim[1] * 10000.0);
            out_rpu_math[8]  = (int32_t)lround(st_ref.trim[2] * 10000.0);
            out_rpu_math[9]  = (int32_t)lround(st_ref.dvc_x[1] * 4095.0);
            out_rpu_math[10] = (int32_t)lround(st_ref.dvc_y[1] * 4095.0);
            out_rpu_math[11] = (int32_t)lround(fmin(10000.0, knee_nits) * 10.0);
            return 1;
        }
    }

    if (!fn)
        return 0;
    double spk = (src_peak_nits >= dst_peak_nits && src_peak_nits <= 10000.0) ? src_peak_nits : fmax(1000.0, dst_peak_nits);
    double sav = (src_avg_nits >= 1.0 && src_avg_nits <= spk * 0.85) ? src_avg_nits : fmin(80.0, spk * 0.5);
    struct pl_tone_map_params tm = {
        .function = fn,
        .constants = { PL_TONE_MAP_CONSTANTS },
        .input_scaling = PL_HDR_PQ,
        .output_scaling = PL_HDR_PQ,
        .input_min = (float)nac_dv_nits_to_pq(0.005),
        .input_max = (float)nac_dv_nits_to_pq(spk),
        .input_avg = (float)nac_dv_nits_to_pq(sav),
        .output_min = (float)dst_min_pq,
        .output_max = (float)dst_max_pq,
    };
    nac_pl_tone_map_infer(&tm);

    int knee_k = 64;
    for (int k = 0; k < 65; k++) {
        double in_pq = (double)k / 64.0;
        double opq = (in_pq >= (double)tm.input_max)
                     ? (double)dst_max_pq
                     : (double)nac_pl_tone_map_eval((float)in_pq, &tm);
        opq = fmin(dst_max_pq, fmax(dst_min_pq, opq));
        if (knee_k == 64 && k > 4 && (in_pq - opq) > 0.015)
            knee_k = k;
        double y_act, y_ref;
        if (output_range == 1) {
            y_act = opq;
            y_ref = fmin(in_pq, dst_max_pq);
        } else {
            y_act = fmin(1.0, fmax(0.0, (opq - dst_min_pq) / pq_span));
            if (adj_gamma != 1.0 && y_act > 0.0)
                y_act = pow(y_act, 1.0 / adj_gamma);
            y_ref = fmin(1.0, fmax(0.0, (fmin(in_pq, dst_max_pq) - dst_min_pq) / pq_span));
        }
        out_active_65[k] = (uint16_t)lround(fmin(1.0, fmax(0.0, y_act)) * 4095.0);
        out_ref_65[k]    = (uint16_t)lround(fmin(1.0, fmax(0.0, y_ref)) * 4095.0);
    }
    out_rpu_math[2]  = (int32_t)lround(nac_dv_nits_to_pq(0.005) * 4095.0);
    out_rpu_math[3]  = (int32_t)lround(nac_dv_nits_to_pq(sav) * 4095.0);
    out_rpu_math[4]  = (int32_t)lround(nac_dv_nits_to_pq(spk) * 4095.0);
    out_rpu_math[11] = (int32_t)lround(fmin(10000.0, nac_dv_pq_to_nits((double)knee_k / 64.0)) * 10.0);
    return 1;
}

/* Compute linearized CIE 1976 (u', v') 6-vertex gamut polygon (R, Y, G, C, B, M)
 * and 65-point neutral grayscale response for a .cube 3D-LUT file. */
int nac_scope_cube_gamut_uv6(const char *cube_text, size_t cube_len,
                             int container_gamut, int trc_code,
                             uint16_t out_uv6[12],
                             uint16_t out_gray65[65])
{
    if (!cube_text || cube_len == 0 || !out_uv6)
        return 0;
    struct pl_custom_lut *lut = nac_parse_cube_checked(NULL, cube_text, cube_len, NULL);
    if (!lut)
        return 0;

    double eotf_gamma = (trc_code == 1) ? 2.2 : 2.4;
    static const double verts[6][3] = {
        { 1.0, 0.0, 0.0 }, /* Red */
        { 1.0, 1.0, 0.0 }, /* Yellow */
        { 0.0, 1.0, 0.0 }, /* Green */
        { 0.0, 1.0, 1.0 }, /* Cyan */
        { 0.0, 0.0, 1.0 }, /* Blue */
        { 1.0, 0.0, 1.0 }, /* Magenta */
    };
    for (int i = 0; i < 6; i++) {
        double code_rgb[3], lin_rgb[3], u_val, v_val, y_val;
        nac_sample_pl_lut_tetra(lut, verts[i][0], verts[i][1], verts[i][2], code_rgb);
        for (int c = 0; c < 3; c++)
            lin_rgb[c] = (code_rgb[c] > 0.0) ? pow(code_rgb[c], eotf_gamma) : 0.0;
        nac_rgb_lin_to_cie1976_uv(lin_rgb, container_gamut, &u_val, &v_val, &y_val);
        out_uv6[i * 2 + 0] = (uint16_t)lround(u_val * 10000.0);
        out_uv6[i * 2 + 1] = (uint16_t)lround(v_val * 10000.0);
    }

    if (out_gray65) {
        static const double lw[3][3] = {
            { 0.2627, 0.6780, 0.0593 },
            { 0.2126, 0.7152, 0.0722 },
            { 0.2290, 0.6917, 0.0793 },
        };
        const double *w = lw[(container_gamut >= 0 && container_gamut <= 2) ? container_gamut : 0];
        for (int k = 0; k < 65; k++) {
            double x = (double)k / 64.0;
            double rgb[3];
            nac_sample_pl_lut_tetra(lut, x, x, x, rgb);
            double y_code = w[0] * rgb[0] + w[1] * rgb[1] + w[2] * rgb[2];
            out_gray65[k] = (uint16_t)lround(fmin(1.0, fmax(0.0, y_code)) * 4095.0);
        }
    }

    nac_free_cube_lut(&lut);
    return 1;
}
#else
struct pl_custom_lut *nac_parse_cube_checked(pl_log log, const char *cube_text,
                                             size_t cube_len, int *out_err)
{
    (void)log; (void)cube_text; (void)cube_len;
    if (out_err) *out_err = -1;
    return NULL;
}
void nac_free_cube_lut(struct pl_custom_lut **lut)
{
    if (lut) *lut = NULL;
}
#endif /* PL_TONE_MAP_CONSTANTS */
