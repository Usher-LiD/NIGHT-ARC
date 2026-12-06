/* Standalone EGL/GLES probe. No VDIN, KMS or production settings are opened. */
#include <EGL/egl.h>
#include <GLES3/gl31.h>
#include <libplacebo/dispatch.h>
#include <libplacebo/opengl.h>
#include <libplacebo/shaders/colorspace.h>
#include <libplacebo/shaders/sampling.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define W 256
#define H 128
#define TEX_NORM16 0x805B /* GL_RGBA16_EXT */
#define CHECK(c) do { if (!(c)) { fprintf(stderr, "Failed line %d: %s (GL %#x)\n", \
                          __LINE__, #c, glGetError()); exit(1); } } while (0)

static uint16_t codes[W*H][3];
static float reference[W*H][4], pixels[W*H][4], decoded_ref[W*H][4];
static uint8_t carrier[W*H*3];

static GLuint texture(GLenum format, int w)
{
    GLuint id;
    glGenTextures(1, &id);
    glBindTexture(GL_TEXTURE_2D, id);
    glTexStorage2D(GL_TEXTURE_2D, 1, format, w, H);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
    CHECK(glGetError() == GL_NO_ERROR);
    return id;
}

static void fill(int scene)
{
    for (unsigned p = 0; p < W*H/2; p++) {
        unsigned v[4]; /* Cb, Y0, Cr, Y1. Reference and CPU bitstream are independent of GLSL. */
        const unsigned mult[] = {137, 3253, 179, 1117};
        for (unsigned c = 0; c < 4; c++) {
            v[c] = (p*mult[c] + 139*c) & 4095;
            if (scene == 1) /* all 256 joint low-bit combinations */
                v[c] = ((2044 + 4*c) & ~3u) | ((p >> (2*c)) & 3u);
            if (scene == 2) /* near legal black, alternating with highlights */
                v[c] = (c % 2 ? (p & 8 ? 3752 : 252) : 2044) + (v[c] & 15);
        }
        uint64_t word = 0;
        for (unsigned c = 0; c < 4; c++) word |= (uint64_t)v[c] << (12*c);
        for (unsigned b = 0; b < 6; b++) carrier[6*p+b] = word >> (8*b);
        for (unsigned k = 0; k < 2; k++) {
            unsigned i = 2*p+k;
            codes[i][0] = v[1+2*k]; codes[i][1] = v[0]; codes[i][2] = v[2];
            for (int c = 0; c < 3; c++) reference[i][c] = codes[i][c] / 4095.f;
            reference[i][3] = 1.f;
        }
    }
}

static GLuint program(const char *path)
{
    FILE *f = fopen(path, "rb"); CHECK(f);
    char source[8192];
    size_t n = fread(source, 1, sizeof(source)-1, f);
    CHECK(feof(f) && !ferror(f)); fclose(f); source[n] = 0;
    const char *parts[] = {"#version 310 es\nprecision highp float;\nprecision highp int;\n", source};
    GLuint cs = glCreateShader(GL_COMPUTE_SHADER), pr = glCreateProgram();
    glShaderSource(cs, 2, parts, NULL); glCompileShader(cs);
    GLint ok;
    glGetShaderiv(cs, GL_COMPILE_STATUS, &ok);
    if (!ok) { glGetShaderInfoLog(cs, sizeof(source), NULL, source); fprintf(stderr,"%s\n", source); }
    CHECK(ok); glAttachShader(pr, cs); glLinkProgram(pr); glDeleteShader(cs);
    glGetProgramiv(pr, GL_LINK_STATUS, &ok); CHECK(ok);
    return pr;
}

static pl_tex wrap(pl_gpu gpu, GLuint id, GLenum fmt)
{
    pl_tex t = pl_opengl_wrap(gpu, &(struct pl_opengl_wrap_params){
        .texture=id, .target=GL_TEXTURE_2D, .iformat=fmt, .width=W, .height=H});
    CHECK(t && t->params.sampleable);
    return t;
}

static void sample(pl_dispatch dp, pl_gpu gpu, pl_tex src, pl_tex dst,
                   const struct pl_color_repr *decode)
{
    pl_shader sh = pl_dispatch_begin(dp);
    CHECK(pl_shader_sample_direct(sh, pl_sample_src(.tex=src)));
    if (decode) {
        struct pl_color_repr repr = *decode;
        pl_shader_decode_color_ex(sh, pl_color_decode_args(.repr=&repr,
                                             .primaries=PL_COLOR_PRIM_BT_2020));
    }
    CHECK(pl_dispatch_finish(dp, pl_dispatch_params(.shader=&sh, .target=dst)));
    CHECK(pl_tex_download(gpu, pl_tex_transfer_params(.tex=dst, .ptr=pixels)));
}

static void stats(pl_dispatch dp, pl_tex src, struct pl_color_repr repr,
                  pl_shader_obj *history, float result[6])
{
    pl_shader sh = pl_dispatch_begin(dp);
    CHECK(pl_shader_sample_direct(sh, pl_sample_src(.tex=src)));
    pl_shader_decode_color_ex(sh, pl_color_decode_args(.repr=&repr, .primaries=PL_COLOR_PRIM_BT_2020));
    CHECK(pl_shader_detect_peak(sh, pl_color_space_hdr10, history, &pl_peak_detect_default_params));
    CHECK(pl_dispatch_compute(dp, pl_dispatch_compute_params(.shader=&sh,.width=W,.height=H)));
    struct pl_hdr_metadata md = {0};
    CHECK(pl_get_detected_hdr_metadata(*history, &md));
    result[0]=md.max_pq_y; result[1]=md.avg_pq_y; result[2]=md.scene_avg;
    memcpy(result+3, md.scene_max, 3*sizeof(float));
}

int main(int argc, char **argv)
{
    CHECK(argc == 2);
    EGLDisplay d=eglGetDisplay(EGL_DEFAULT_DISPLAY);
    CHECK(eglInitialize(d,NULL,NULL) && eglBindAPI(EGL_OPENGL_ES_API));
    EGLint cfgattr[]={EGL_SURFACE_TYPE,EGL_PBUFFER_BIT,EGL_RENDERABLE_TYPE,EGL_OPENGL_ES3_BIT,EGL_NONE};
    EGLint ctxattr[]={EGL_CONTEXT_MAJOR_VERSION,3,EGL_CONTEXT_MINOR_VERSION,1,EGL_NONE};
    EGLint pbattr[]={EGL_WIDTH,4,EGL_HEIGHT,4,EGL_NONE}, count;
    EGLConfig cfg; CHECK(eglChooseConfig(d,cfgattr,&cfg,1,&count) && count == 1);
    EGLContext context=eglCreateContext(d,cfg,EGL_NO_CONTEXT,ctxattr);
    EGLSurface surface=eglCreatePbufferSurface(d,cfg,pbattr);
    CHECK(context && surface && eglMakeCurrent(d,surface,surface,context));
    printf("Renderer: %s; %s\n",glGetString(GL_RENDERER),glGetString(GL_VERSION));
    CHECK(strstr((const char*)glGetString(GL_EXTENSIONS),"GL_EXT_texture_norm16"));
    GLuint raw=texture(GL_RGBA8,W*3/4), out=texture(TEX_NORM16,W), ref=texture(GL_RGBA32F,W);
    GLuint pr=program(argv[1]);
    pl_log log=pl_log_create(PL_API_VER,pl_log_params(.log_cb=pl_log_simple,.log_priv=stderr,.log_level=PL_LOG_WARN));
    pl_opengl gl=pl_opengl_create(log,pl_opengl_params(.get_proc_addr=eglGetProcAddress,.allow_software=true));
    CHECK(gl); pl_gpu gpu=gl->gpu;
    pl_dispatch dp=pl_dispatch_create(log,gpu); CHECK(dp);
    pl_tex input=wrap(gpu,out,TEX_NORM16), oracle=wrap(gpu,ref,GL_RGBA32F);
    pl_fmt fmt=pl_find_named_fmt(gpu,"rgba32f"); CHECK(fmt && fmt->type==PL_FMT_FLOAT);
    pl_tex dst=pl_tex_create(gpu,pl_tex_params(.w=W,.h=H,.format=fmt,.renderable=true,.host_readable=true));
    CHECK(dst);
    for (int range=0; range<2; range++) {
        struct pl_color_repr repr={.sys=PL_COLOR_SYSTEM_BT_2020_NC,
            .levels=range ? PL_COLOR_LEVELS_FULL : PL_COLOR_LEVELS_LIMITED,
            .bits={.sample_depth=16,.color_depth=12,.bit_shift=4}};
        struct pl_color_repr refrepr=repr;
        refrepr.bits=(struct pl_bit_encoding){.sample_depth=12,.color_depth=12};
        pl_shader_obj hist=NULL, refhist=NULL;
        for (int scene=0; scene<3; scene++) {
            fill(scene);
            glActiveTexture(GL_TEXTURE0);
            glBindTexture(GL_TEXTURE_2D,ref);
            glTexSubImage2D(GL_TEXTURE_2D,0,0,0,W,H,GL_RGBA,GL_FLOAT,reference);
            glBindTexture(GL_TEXTURE_2D,raw);
            glTexSubImage2D(GL_TEXTURE_2D,0,0,0,W*3/4,H,GL_RGBA,GL_UNSIGNED_BYTE,carrier);
            glUseProgram(pr); glUniform1i(glGetUniformLocation(pr,"carrier"),0);
            glBindImageTexture(0,out,0,GL_FALSE,0,GL_WRITE_ONLY,GL_RGBA16UI);
            glDispatchCompute(W/64,H/8,1);
            glMemoryBarrier(GL_TEXTURE_FETCH_BARRIER_BIT | GL_SHADER_IMAGE_ACCESS_BARRIER_BIT);
            CHECK(glGetError() == GL_NO_ERROR);
            sample(dp,gpu,input,dst,NULL);
            for (int i=0;i<W*H;i++) for (int c=0;c<3;c++)
                CHECK(lroundf(pixels[i][c]*65535.f)==(codes[i][c]<<4));
            sample(dp,gpu,oracle,dst,&refrepr); memcpy(decoded_ref,pixels,sizeof(pixels));
            sample(dp,gpu,input,dst,&repr);
            float err=0;
            for(int i=0;i<W*H;i++) for(int c=0;c<3;c++)
                err=fmaxf(err,fabsf(pixels[i][c]-decoded_ref[i][c]));
            float got[6], expected[6];
            stats(dp,input,repr,&hist,got); stats(dp,oracle,refrepr,&refhist,expected);
            printf("%s scene %d: %d exact codes, max decoded error %.9g, six stats %s; peak %.6f mean %.6f\n",
                   range?"full":"limited",scene,W*H*3,err,memcmp(got,expected,sizeof(got))?"differ":"equal",
                   got[0],got[1]);
            CHECK(isfinite(got[0]) && isfinite(got[1]) && got[0] >= got[1] && got[1] > 0);
            CHECK(err < 0.00001f && memcmp(got,expected,sizeof(got))==0);
        }
        pl_shader_obj_destroy(&hist); pl_shader_obj_destroy(&refhist);
    }
    pl_tex_destroy(gpu,&dst); pl_tex_destroy(gpu,&oracle); pl_tex_destroy(gpu,&input);
    pl_dispatch_destroy(&dp); pl_opengl_destroy(&gl); pl_log_destroy(&log);
    GLuint tex[]={raw,out,ref}; glDeleteTextures(3,tex); glDeleteProgram(pr);
    eglMakeCurrent(d,EGL_NO_SURFACE,EGL_NO_SURFACE,EGL_NO_CONTEXT);
    eglDestroySurface(d,surface); eglDestroyContext(d,context); eglTerminate(d);
    return 0;
}
