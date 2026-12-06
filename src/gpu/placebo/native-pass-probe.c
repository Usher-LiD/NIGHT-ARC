/* Separate diagnostic adapter, built against the exact same mapper and headers. */
#include "mapper.c"
#include <libplacebo/dispatch.h>
#include <libplacebo/tone_mapping.h>

/* Older offline readers load this probe symbol by name. */
int night_arc_probe_render_volume(struct mapper *m)
{
    return night_arc_render_volume(m);
}

/* Observe the exact input to color mapping after the real GPU detector. */
void night_arc_probe_hdr(struct mapper *m, float values[14])
{
    const struct pl_hdr_metadata *h=&m->src.color.hdr;
    values[0]=h->min_luma; values[1]=h->max_luma;
    values[2]=h->max_cll; values[3]=h->max_fall;
    values[4]=h->scene_avg; values[5]=h->scene_max[1];
    values[6]=h->ootf.target_luma; values[7]=h->ootf.knee_x;
    values[8]=h->ootf.knee_y; values[9]=h->ootf.num_anchors;
    values[10]=h->ootf.anchors[0]; values[11]=h->prim.red.x;
    values[12]=h->prim.white.y; values[13]=m->src.repr.levels;
}

/* Isolate scene metadata from all other mapping settings in an offscreen A/B. */
void night_arc_probe_override_peak(struct mapper *m, const float values[6])
{
    struct pl_hdr_metadata *meta = &m->src.color.hdr;
    meta->max_pq_y = values[0];
    meta->avg_pq_y = values[1];
    meta->scene_avg = values[2];
    memcpy(meta->scene_max, values+3, sizeof(meta->scene_max));
}

void night_arc_probe_source_policy(struct mapper *m, float mastering_peak, int allow_any)
{
    m->src.color.hdr.max_luma = mastering_peak;
    m->color_map.metadata = allow_any ? PL_HDR_METADATA_ANY : PL_HDR_METADATA_CIE_Y;
}

/* Independent full renderer reference, including its scene history. Both
 * textures here wrap the expanded native path, never the packed reader/LUT. */
struct peak_reference {
    pl_gpu gpu;
    pl_renderer rr;
    struct pl_frame src, dst;
};

void night_arc_peak_reference_destroy(struct peak_reference *r)
{
    if (!r) return;
    pl_renderer_destroy(&r->rr);
    pl_tex_destroy(r->gpu, &r->src.planes[0].texture);
    pl_tex_destroy(r->gpu, &r->dst.planes[0].texture);
    free(r);
}

struct peak_reference *night_arc_peak_reference_create(struct mapper *m,
                                                       unsigned input, unsigned output)
{
    if (!m->detector_gl) return NULL;
    struct peak_reference *r = calloc(1, sizeof(*r));
    if (!r) return NULL;
    r->gpu=m->detector_gl->gpu;
    r->rr=pl_renderer_create(m->log,r->gpu);
    r->src=m->src;
    r->dst=m->dst;
    struct pl_opengl_wrap_params wrap={.texture=input, .target=0x0DE1, .iformat=0x881A,
        .width=m->src.planes[0].texture->params.w, .height=m->src.planes[0].texture->params.h};
    r->src.planes[0].texture=pl_opengl_wrap(r->gpu,&wrap);
    wrap.texture=output;
    r->dst.planes[0].texture=pl_opengl_wrap(r->gpu,&wrap);
    if (r->rr && r->src.planes[0].texture && r->dst.planes[0].texture) return r;
    night_arc_peak_reference_destroy(r);
    return NULL;
}

int night_arc_peak_reference_frame(struct peak_reference *r, struct mapper *m, float result[6])
{
    struct pl_render_params params=m->params;
    params.peak_detect_params=&pl_peak_detect_default_params;
    r->dst.color=m->dst.color;
    r->src.color=m->src.color;
    r->src.color.hdr=m->authored;
    r->src.repr=m->src.repr;
    struct pl_hdr_metadata detected={0};
    if (!pl_render_image(r->rr,&r->src,&r->dst,&params) ||
        !pl_renderer_get_hdr_metadata(r->rr,&detected) || pl_renderer_get_errors(r->rr).errors)
        return 0;
    result[0]=detected.max_pq_y;
    result[1]=detected.avg_pq_y;
    result[2]=detected.scene_avg;
    memcpy(result+3,detected.scene_max,sizeof(detected.scene_max));
    return 1;
}

/* Reference for one settled scene. Use a fresh renderer so an earlier scene,
 * including the LUT atlas itself, cannot leave peak history in this result. */
int night_arc_probe_detector(struct mapper *m, float result[2])
{
    struct pl_frame src = m->src;
    src.color.hdr.max_pq_y = src.color.hdr.avg_pq_y = 0;
    struct pl_render_params params = m->params;
    params.peak_detect_params = &pl_peak_detect_default_params;
    pl_renderer rr = pl_renderer_create(m->log, m->gl->gpu);
    if (!rr) return 0;
    struct pl_hdr_metadata meta = {0};
    int ok = pl_render_image(rr, &src, &m->dst, &params)
          && pl_renderer_get_hdr_metadata(rr, &meta)
          && !pl_renderer_get_errors(rr).errors;
    result[0] = meta.max_pq_y;
    result[1] = meta.avg_pq_y;
    pl_renderer_destroy(&rr);
    return ok;
}

int night_arc_probe_named_curve(struct mapper *m, const char *name)
{
    struct pl_color_map_params map = *m->params.color_map_params;
    map.tone_mapping_function = pl_find_tone_map_function(name);
    if (!map.tone_mapping_function) return 0;
    struct pl_render_params params = m->params;
    params.color_map_params = &map;
    pl_renderer rr = pl_renderer_create(m->log, m->gl->gpu);
    if (!rr) return 0;
    int ok = pl_render_image(rr, &m->src, &m->dst, &params) &&
             !pl_renderer_get_errors(rr).errors;
    pl_renderer_destroy(&rr);
    return ok;
}

/* Offscreen atlas A/B. The caller invalidates its baked LUT after this call. */
int night_arc_probe_set_atlas_curve(struct mapper *m, const char *name)
{
    const struct pl_tone_map_function *curve = pl_find_tone_map_function(name);
    if (!curve) return 0;
    m->color_map.tone_mapping_function = curve;
    return 1;
}

static void describe(void *priv, const struct pl_render_info *info)
{
    (void)priv;
    fprintf(stderr, "native_pass stage=%d index=%d operations=%s\n",
            info->stage, info->index, info->pass->shader->description);
}

int night_arc_probe_curve(struct mapper *m, int curve)
{
    const struct pl_tone_map_function *curves[] = {
        &pl_tone_map_spline, &pl_tone_map_bt2390, &pl_tone_map_st2094_10,
        &pl_tone_map_mobius, &pl_tone_map_linear,
    };
    if (curve < 0 || curve >= (int)(sizeof(curves)/sizeof(curves[0])))
        return 0;
    m->color_map.tone_mapping_function = curves[curve];
    return night_arc_map(m);
}

/* Render the same expanded input with a controlled choice of metadata and curve. */
int night_arc_probe_scene(struct mapper *m, const float metadata[6], int curve)
{
    struct pl_frame src = m->src;
    struct pl_color_map_params map = *m->params.color_map_params;
    struct pl_render_params params = m->params;
    const struct pl_tone_map_function *curves[] = {
        &pl_tone_map_spline, &pl_tone_map_bt2390, &pl_tone_map_mobius,
    };
    if (curve < 0 || curve >= (int)(sizeof(curves)/sizeof(curves[0]))) return 0;
    map.tone_mapping_function = curves[curve];
    params.color_map_params = &map;
    src.color.hdr.max_pq_y = metadata[0];
    src.color.hdr.avg_pq_y = metadata[1];
    src.color.hdr.scene_avg = metadata[2];
    memcpy(src.color.hdr.scene_max, metadata + 3, sizeof(src.color.hdr.scene_max));
    pl_renderer rr = pl_renderer_create(m->log, m->gl->gpu);
    if (!rr) return 0;
    int ok = pl_render_image(rr, &src, &m->dst, &params) &&
             !pl_renderer_get_errors(rr).errors;
    pl_renderer_destroy(&rr);
    return ok;
}

/* Work on frame copies. Sample the production context without changing its
 * configured source, target, renderer history or shader cache on disk. */
int night_arc_probe_transfer(struct mapper *m, int mode)
{
    struct pl_frame dst = m->dst;
    struct pl_color_map_params const *map = m->params.color_map_params;
    if (mode == 0) {
        return m->src.color.transfer == PL_COLOR_TRC_PQ &&
               m->src.color.primaries == PL_COLOR_PRIM_BT_2020 &&
               m->src.repr.sys == PL_COLOR_SYSTEM_BT_2020_NC &&
               m->src.repr.levels == PL_COLOR_LEVELS_LIMITED &&
               m->src.repr.bits.color_depth == 10 &&
               night_arc_is_sdr2020(m) && map &&
               map->metadata == pl_color_map_default_params.metadata &&
               map->tone_mapping_function == &pl_tone_map_spline &&
               !m->params.peak_detect_params;
    }
    if (mode == 1)
        dst.color = m->src.color;  /* Decode YCbCr, retain nonlinear PQ RGB. */
    else if (mode == 2)
        dst.color.transfer = PL_COLOR_TRC_LINEAR;  /* After tone mapping. */
    else
        return 0;
    pl_renderer rr = pl_renderer_create(m->log, m->gl->gpu);
    if (!rr) return 0;
    int ok = pl_render_image(rr, &m->src, &dst, &m->params) &&
             !pl_renderer_get_errors(rr).errors;
    pl_renderer_destroy(&rr);
    return ok;
}

int night_arc_profile_pass(struct mapper *m, int same_display, int trace)
{
    struct pl_frame dst = m->dst;
    struct pl_render_params params = m->params;
    if (getenv("PROFILE_GLSL"))
        pl_log_level_update(m->log, PL_LOG_TRACE);
    if (same_display)
        dst.color = m->src.color;
    if (trace)
        params.info_callback = describe;
    return pl_render_image(m->renderer, &m->src, &dst, &params) &&
           !pl_renderer_get_errors(m->renderer).errors;
}
