/* Offline only. Use the production mapper for the LUT and detector. The
 * adapter changes only how the first Y/Cb/Cr triplet is sourced. */
#include "mapper.c"

/* q*4097 fits in 24 bits, so its product with 2^-24 is exact in FP32.
 * For nonzero 12-bit q, q/4095 lies more than half and at most one ULP
 * above this base. Increment its float encoding once, leaving zero exact. */
const char *nac_probe_normalizer(void)
{
    return "vec3 normalize12(uvec3 q){"
           "uvec3 base=floatBitsToUint(vec3(q)*(4097.0/16777216.0));"
           "return uintBitsToFloat(base+min(q,uvec3(1u)));}\n";
}

int nac_probe_input12(struct mapper *m, unsigned tex, int paired)
{
    if (!m || !m->detector_gl || !m->src.planes[0].texture) return 0;
    pl_gpu gpu = m->detector_gl->gpu;
    const struct pl_tex_params *src_params = &m->src.planes[0].texture->params;
    int w = src_params->w, h = src_params->h;
    if (w <= 0 || h <= 0 || (paired && (w & 1))) return 0;
    pl_tex input = pl_opengl_wrap(gpu, &(struct pl_opengl_wrap_params){
        .texture=tex, .target=0x0de1, .iformat=paired ? 0x8d76 : 0x8814,
        .width=paired ? w / 2 : w, .height=h,
    });
    if (!input || !input->params.sampleable) return 0;
    pl_tex_destroy(gpu, &m->detector_expanded);
    m->detector_expanded=input;
    m->src.repr.bits=(struct pl_bit_encoding){.sample_depth=12,.color_depth=12};
    return 1;
}

int nac_probe_pair_peak(struct mapper *m)
{
    if (!m || !m->detector || !m->detector_expanded || !m->src.planes[0].texture) return 0;
    const struct pl_tex_params *src_params = &m->src.planes[0].texture->params;
    int w = src_params->w, h = src_params->h;
    if (w <= 0 || h <= 0) return 0;
    pl_shader sh=pl_dispatch_begin(m->detector);
    struct pl_shader_desc desc={
        .desc={.name="packedPair",.type=PL_DESC_SAMPLED_TEX},
        .binding={.object=m->detector_expanded,.sample_mode=PL_TEX_SAMPLE_NEAREST},
    };
    if (!pl_shader_custom(sh,&(struct pl_custom_shader){
        .output=PL_SHADER_SIG_COLOR,.descriptors=&desc,.num_descriptors=1,.header=nac_probe_normalizer(),
        .body="ivec2 p=ivec2(gl_GlobalInvocationID.xy);"
              "uvec4 v=texelFetch(packedPair,ivec2(p.x>>1,p.y),0);"
              "color=vec4(normalize12(uvec3((p.x&1)==0?v.y:v.w,v.x,v.z)),1.0);",
    })) goto fail;
    struct pl_color_repr repr=m->src.repr;
    pl_shader_decode_color_ex(sh,pl_color_decode_args(.repr=&repr,
        .primaries=m->src.color.primaries,.color_adjustment=m->params.color_adjustment));
    if (!pl_shader_detect_peak(sh,m->src.color,&m->detector_history,&pl_peak_detect_default_params)) {
        pl_dispatch_abort(m->detector,&sh);
        return 0;
    }
    return pl_dispatch_compute(m->detector,pl_dispatch_compute_params(.shader=&sh,.width=w,.height=h));
fail:
    pl_dispatch_abort(m->detector,&sh);
    return 0;
}

/* Independent full renderer, with a private detector history. Its input is a
 * CPU-expanded RGBA32F oracle. The caller blits the floating-point result to
 * the same 10-bit AFBC target before comparing pixels. */
pl_renderer nac_probe_ref_create(struct mapper *m)
{
    return pl_renderer_create(m->log,m->detector_gl->gpu);
}

void nac_probe_ref_destroy(pl_renderer ref) { pl_renderer_destroy(&ref); }

int nac_probe_full(pl_renderer reference, struct mapper *m, unsigned tex, float result[6])
{
    if (!reference || !m || !m->detector_gl || !m->detector_expanded || !m->src.planes[0].texture) return 0;
    pl_gpu gpu=m->detector_gl->gpu;
    const struct pl_tex_params *src_params = &m->src.planes[0].texture->params;
    int w = src_params->w, h = src_params->h;
    if (w <= 0 || h <= 0) return 0;
    struct pl_frame src=m->src, dst=m->dst;
    src.color.hdr=m->authored;
    src.planes[0].texture=m->detector_expanded;
    dst.planes[0].texture=pl_opengl_wrap(gpu,&(struct pl_opengl_wrap_params){
        .texture=tex,.target=0x0de1,.iformat=0x8814,.width=w,.height=h,
    });
    if (!dst.planes[0].texture) return 0;
    struct pl_render_params params=m->params;
    params.peak_detect_params=&pl_peak_detect_default_params;
    struct pl_hdr_metadata hdr={0};
    int ok=reference && pl_render_image(reference,&src,&dst,&params) &&
        pl_renderer_get_hdr_metadata(reference,&hdr) && !pl_renderer_get_errors(reference).errors;
    if (ok) {
        result[0]=hdr.max_pq_y; result[1]=hdr.avg_pq_y; result[2]=hdr.scene_avg;
        memcpy(result+3,hdr.scene_max,sizeof(hdr.scene_max));
    }
    pl_tex_destroy(gpu,&dst.planes[0].texture);
    return ok;
}
