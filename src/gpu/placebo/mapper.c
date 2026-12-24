#include <libplacebo/opengl.h>
#include <libplacebo/cache.h>
#include <libplacebo/renderer.h>
#include <libplacebo/tone_mapping.h>
#include <libplacebo/shaders/colorspace.h>
#include <libplacebo/dispatch.h>
#include <libplacebo/shaders/custom.h>
#include <libplacebo/shaders/sampling.h>
#include "scene-stats.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <math.h>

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
};

int nac_set_sdr_gamut(struct mapper *m, const char *gamut_mode, const char *wire_primaries);
int nac_set_output_bit_depth(struct mapper *m, int depth);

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

int night_arc_is_sdr2020(const struct mapper *m)
{
    return m->dst.color.primaries == PL_COLOR_PRIM_BT_2020 &&
           m->dst.color.transfer == PL_COLOR_TRC_BT_1886;
}

int nac_is_sdr709(const struct mapper *m)
{
    return m->dst.color.primaries == PL_COLOR_PRIM_BT_709 &&
           m->dst.color.transfer == PL_COLOR_TRC_BT_1886;
}

int nac_is_sdr_p3(const struct mapper *m)
{
    return m->dst.color.primaries == PL_COLOR_PRIM_DISPLAY_P3 &&
           m->dst.color.transfer == PL_COLOR_TRC_BT_1886;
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
    m->dst.color.transfer = PL_COLOR_TRC_BT_1886;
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
    m->color_map.tone_mapping_function = curve;
    m->adjustment = pl_color_adjustment_neutral;
    m->adjustment.gamma = gamma;
    m->params.color_adjustment = gamma == 1.0f ? NULL : &m->adjustment;
    return 1;
}

int night_arc_set_display(struct mapper *m, float peak, float black)
{
    if (!sdr_target(m) || !(black>=0 && peak>black && peak<=10000)) return 0;
    m->dst.color.hdr.max_luma=peak;
    /* libplacebo reserves literal zero for missing luminance metadata. */
    m->dst.color.hdr.min_luma=black == 0.0f ? PL_COLOR_HDR_BLACK : black;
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

static struct pl_hook_res store_volume_node(void *priv, const struct pl_hook_params *p)
{
    int *calls = priv;
    (*calls)++;
    bool ok = pl_shader_custom(p->sh, &(struct pl_custom_shader){
        .input = PL_SHADER_SIG_COLOR, .output = PL_SHADER_SIG_COLOR,
        .output_w = 729, .output_h = 729,
        .header = "layout(binding=0,rgba16f) writeonly uniform highp image3D nightArcVolume;",
        .body = "ivec2 xy = ivec2(gl_FragCoord.xy);"
                "ivec3 node = ivec3(xy % 81, xy.x / 81 + 9 * (xy.y / 81));"
                "imageStore(nightArcVolume, node, color); discard;",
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
    return pl_render_image(m->renderer, &src, &dst, &rparams) &&
           !pl_renderer_get_errors(m->renderer).errors;
}

int night_arc_render_atlas_domain(struct mapper *m, int domain)
{
    return render_atlas(m, domain, &m->params);
}

/* Use the very same RGB atlas render. Only redirect the final node store. */
int night_arc_render_volume(struct mapper *m)
{
    if (!m->atlas_in || !m->atlas_out ||
        m->atlas_in->params.w != 729 || m->atlas_in->params.h != 729 ||
        m->atlas_out->params.w != 729 || m->atlas_out->params.h != 729 ||
        m->params.num_hooks != 0)
        return 0;
    int calls = 0;
    const struct pl_hook hook = {.stages=PL_HOOK_OUTPUT, .input=PL_HOOK_SIG_COLOR,
                                 .hook=store_volume_node, .priv=&calls, .signature=0x4e413344};
    const struct pl_hook *hooks[] = {&hook};
    struct pl_render_params params = m->params;
    params.hooks = hooks;
    params.num_hooks = 1;
    return render_atlas(m, 0, &params) && calls == 1;
}

int night_arc_render_atlas(struct mapper *m) { return night_arc_render_atlas_domain(m, 0); }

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
    if (m->detector) m->src.color.hdr = m->authored;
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
#define NAC_VPP_BLOB_MAGIC    0x38505056U
#define NAC_VPP_BLOB_VERSION  1U
#define NAC_VPP_PEAK_BINS     16
#define NAC_VPP_AVG_BINS      8
#define NAC_VPP_HLG_PEAK_BINS 8
#define NAC_VPP_HLG_AVG_BINS  4
#define NAC_VPP_OE_POINTS     149
#define NAC_VPP_CGAIN_POINTS  65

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
#else
__attribute__((weak)) void pl_tone_map_params_infer(struct pl_tone_map_params *params);
__attribute__((weak)) float pl_tone_map_sample(float x, const struct pl_tone_map_params *params);

static inline void nac_pl_tone_map_infer(struct pl_tone_map_params *tm)
{
    if (pl_tone_map_params_infer)
        pl_tone_map_params_infer(tm);
}

static inline float nac_pl_tone_map_eval(float in_pq, const struct pl_tone_map_params *tm)
{
    return pl_tone_map_sample ? pl_tone_map_sample(in_pq, tm) : in_pq;
}
#endif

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

/* Pure-CPU VPP hardware LUT generator powered 100% by native libplacebo math.
 * Returns sizeof(struct nac_vpp_blob) on success, 0 on invalid arguments. */
int nac_vpp_build_blob(const char *curve_name, double peak_nits, double black_nits,
                       double gamma_value, int output_range, int highlight_color,
                       int gamut_mode, void *out_buf, size_t out_cap)
{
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
     * low-nit projectors (< 160 nits) while preserving full log-knot density. */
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

    /* 5. 149-point 12-bit OETF LUT (ITU-R BT.1886 SDR + libplacebo gamma, or HDR10 Peak PQ) */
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
            double luma = black_nits + y * (peak_nits - black_nits);
            double v = pow(fmax(luma, black_nits) / bt1886_a, 1.0 / 2.4) - bt1886_b;
            if (v < 0.0) v = 0.0;
            if (v > 1.0) v = 1.0;
            code_01 = (adj_gamma != 1.0 && v > 0.0) ? pow(v, 1.0 / adj_gamma) : v;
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

    return (int)sizeof(*b);
}
#endif /* PL_TONE_MAP_CONSTANTS */
