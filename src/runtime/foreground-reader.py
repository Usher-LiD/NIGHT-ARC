#!/usr/bin/env python3
"""E10BN: synthetic full-pack 40-bit data with a 128-bit/64-bit-half byte permutation; isolated GPU integer unpack.
No VDIN/native backing; offscreen only. One isolated authorized driver invocation.
"""
import ctypes as C
import fcntl
import mmap
import os
import struct

P='E10BN_'
def say(k,v):print(P+k+'='+str(v).replace('\n',' ')[:1600],flush=True)
class Stop(Exception):pass

def halt(reason):raise Stop(reason)

W=H=32
PITCH=W*4
ALLOC=4096
HEAP='/dev/dma_heap/heap-codecmm'
RENDER='/dev/dri/renderD128'
DRM_FORMAT_ABGR8888=0x34324241
DMA_HEAP_IOCTL_ALLOC=0xC0184800
DMA_BUF_IOCTL_SYNC=0x40086200
DMA_BUF_SYNC_WRITE=2
DMA_BUF_SYNC_END=4
EGL_PLATFORM_GBM_KHR=0x31D7
EGL_EXTENSIONS=0x3055
EGL_VENDOR=0x3053
EGL_LINUX_DMA_BUF_EXT=0x3270
EGL_WIDTH=0x3057
EGL_HEIGHT=0x3056
EGL_LINUX_DRM_FOURCC_EXT=0x3271
EGL_DMA_BUF_PLANE0_FD_EXT=0x3272
EGL_DMA_BUF_PLANE0_OFFSET_EXT=0x3273
EGL_DMA_BUF_PLANE0_PITCH_EXT=0x3274
EGL_DMA_BUF_PLANE1_FD_EXT=0x3275
EGL_DMA_BUF_PLANE1_OFFSET_EXT=0x3276
EGL_DMA_BUF_PLANE1_PITCH_EXT=0x3277
EGL_YUV_COLOR_SPACE_HINT_EXT=0x327B
EGL_ITU_REC709_EXT=0x3280
EGL_SAMPLE_RANGE_HINT_EXT=0x327C
EGL_YUV_FULL_RANGE_EXT=0x3282
EGL_NONE=0x3038
EGL_OPENGL_ES_API=0x30A0
EGL_RENDERABLE_TYPE=0x3040
EGL_OPENGL_ES2_BIT=0x0004
EGL_RED_SIZE=0x3024
EGL_GREEN_SIZE=0x3023
EGL_BLUE_SIZE=0x3022
EGL_CONTEXT_CLIENT_VERSION=0x3098
GL_EXTENSIONS=0x1F03
GL_VERSION=0x1F02
GL_TEXTURE_EXTERNAL_OES=0x8D65
GL_TEXTURE_2D=0x0DE1
GL_TEXTURE0=0x84C0
GL_TEXTURE_MIN_FILTER=0x2801
GL_TEXTURE_MAG_FILTER=0x2800
GL_NEAREST=0x2600
GL_TEXTURE_WRAP_S=0x2802
GL_TEXTURE_WRAP_T=0x2803
GL_CLAMP_TO_EDGE=0x812F
GL_VERTEX_SHADER=0x8B31
GL_FRAGMENT_SHADER=0x8B30
GL_COMPILE_STATUS=0x8B81
GL_LINK_STATUS=0x8B82
GL_FRAMEBUFFER=0x8D40
GL_COLOR_ATTACHMENT0=0x8CE0
GL_FRAMEBUFFER_COMPLETE=0x8CD5
GL_RGBA=0x1908
GL_UNSIGNED_BYTE=0x1401
GL_TRIANGLE_STRIP=0x0005
GL_FLOAT=0x1406
GL_NO_ERROR=0

# Synthetic 4:2:2 40-bit packed groups (two pixels, Y0/Cb/Y1/Cr,
# 4 x 10-bit samples, little-endian contiguous). THIS IS NOT PROVEN TO BE
# THE NATIVE VDIN full_pack=1 ORDER. Here the byte stream is viewed as
# AB24/RGBA8888 32x32, i.e. 4 byte-addressable channels per texel.
GROUPS=512
ACTIVE_PACKED_BYTES=GROUPS*5

def expected(which,index):
    g=index//2
    if which=='Y':return index
    if which=='CB':return (g*3+17)&1023
    if which=='CR':return (g*5+93)&1023
    raise ValueError('BAD_CHANNEL')

def seed_pattern():
    b=bytearray(ALLOC)
    for group in range(GROUPS):
        y0,y1=2*group,2*group+1
        cb,cr=(3*group+17)&1023,(5*group+93)&1023
        raw=y0 | (cb<<10) | (y1<<20) | (cr<<30)
        b[group*5:group*5+5]=raw.to_bytes(5,'little')
    for i in range(ACTIVE_PACKED_BYTES,ALLOC): b[i]=(i*37+19)&255
    # Synthetic only: emulate measured WORDS_SWAP=1 by swapping the two
    # 64-bit halves of every 128-bit group (16 bytes). This is a byte-level
    # candidate based on the documented register semantic, NOT native DDR proof.
    return swap128_halves(b)

def byte_offset(logical_pos):
    if not 0 <= logical_pos < ALLOC:
        raise ValueError('OFFSET_OUT_OF_BOUNDS')
    return (logical_pos & ~15) | ((logical_pos & 15) ^ 8)

def swap128_halves(source):
    if len(source) != ALLOC:
        raise ValueError('SWAP_REQUIRES_WHOLE_BUFFER')
    return bytearray(source[byte_offset(i)] for i in range(ALLOC))

def host_decode(buf,which,index):
    g=index//2
    raw=int.from_bytes(bytes(buf[byte_offset(g*5+j)] for j in range(5)),'little')
    return {'Y':(raw & 1023) if index%2==0 else ((raw>>20)&1023),
            'CB':(raw>>10)&1023,'CR':(raw>>30)&1023}[which]

def decoded_codes_from_rgba(rgba):
    return [int(rgba[i])*256+int(rgba[i+1]) for i in range(0,len(rgba),4)]

def code_metrics(which,codes):
    if len(codes)!=1024:raise ValueError('EXPECTED_1024_PIXELS')
    errs=[actual-expected(which,i) for i,actual in enumerate(codes)]
    return {'exact':sum(x==0 for x in errs),'unique':len(set(codes)),
            'max_abs_error':max(map(abs,errs)),
            'error_hist':{str(k):errs.count(k) for k in sorted(set(errs)) if -8<=k<=8},
            'tail8':codes[-8:], 'tail8_expected':[expected(which,i) for i in range(1016,1024)]}

def allocate():
    h=os.open(HEAP,os.O_RDONLY|os.O_CLOEXEC)
    try:
        data=bytearray(struct.pack('=QIIQ',ALLOC,0,os.O_RDWR|os.O_CLOEXEC,0))
        fcntl.ioctl(h,DMA_HEAP_IOCTL_ALLOC,data,True)
        n,fd,flags,_=struct.unpack('=QIIQ',data)
        if fd<=2 or n!=ALLOC:halt('ALLOC_RETURN_INVALID')
        return fd
    finally:os.close(h)

def cpu_seed(fd):
    m=mmap.mmap(fd,ALLOC,flags=mmap.MAP_SHARED,prot=mmap.PROT_WRITE|mmap.PROT_READ)
    started=False
    try:
        fcntl.ioctl(fd,DMA_BUF_IOCTL_SYNC,struct.pack('=Q',DMA_BUF_SYNC_WRITE))
        started=True
        m[:]=seed_pattern()
    finally:
        if started:fcntl.ioctl(fd,DMA_BUF_IOCTL_SYNC,struct.pack('=Q',DMA_BUF_SYNC_WRITE|DMA_BUF_SYNC_END))
        m.close()

def fun(lib,name,restype,args):
    f=getattr(lib,name)
    f.restype=restype
    f.argtypes=args
    return f

def gpuproc(egl,name,restype,args):
    get=fun(egl,'eglGetProcAddress',C.c_void_p,[C.c_char_p])
    address=get(name.encode())
    if not address:halt('MISSING_PROC_'+name)
    return C.CFUNCTYPE(restype,*args)(address)

def shader(gl,stype,source):
    create=fun(gl,'glCreateShader',C.c_uint,[C.c_uint]); obj=create(stype)
    if not obj:halt('GL_CREATE_SHADER_FAILED')
    source_fn=fun(gl,'glShaderSource',None,[C.c_uint,C.c_int,C.POINTER(C.c_char_p),C.POINTER(C.c_int)])
    c_src=C.c_char_p(source.encode('ascii'))
    source_fn(obj,1,C.byref(c_src),None)
    fun(gl,'glCompileShader',None,[C.c_uint])(obj)
    good=C.c_int()
    fun(gl,'glGetShaderiv',None,[C.c_uint,C.c_uint,C.POINTER(C.c_int)])(obj,GL_COMPILE_STATUS,C.byref(good))
    if good.value!=1:
        buf=C.create_string_buffer(2048)
        fun(gl,'glGetShaderInfoLog',None,[C.c_uint,C.c_int,C.POINTER(C.c_int),C.c_void_p])(obj,2048,None,buf)
        say('GL_SHADER_LOG',buf.value.decode('utf-8','replace'))
        fun(gl,'glDeleteShader',None,[C.c_uint])(obj)
        halt('GL_SHADER_COMPILE_FAILED')
    return obj

def sample_raw40(egl,dpy,img):
    """One AB24 EGLImage, one GLES3 context, three integer unpack passes."""
    res={'context':None,'current':False,'textures':[],'buffers':[],'fbo':0,'programs':[],'shaders':[]}
    gl=egl
    try:
        choose=fun(egl,'eglChooseConfig',C.c_uint,[C.c_void_p,C.POINTER(C.c_int),C.POINTER(C.c_void_p),C.c_int,C.POINTER(C.c_int)])
        attrs=(C.c_int*9)(EGL_RENDERABLE_TYPE,0x40,EGL_RED_SIZE,8,EGL_GREEN_SIZE,8,EGL_BLUE_SIZE,8,EGL_NONE)
        cfg=C.c_void_p();n=C.c_int()
        if not choose(dpy,attrs,C.byref(cfg),1,C.byref(n)) or n.value<1:halt('NO_GLES3_EGL_CONFIG')
        if not fun(egl,'eglBindAPI',C.c_uint,[C.c_uint])(EGL_OPENGL_ES_API):halt('EGL_BIND_API_FAILED')
        ctx_attrs=(C.c_int*3)(EGL_CONTEXT_CLIENT_VERSION,3,EGL_NONE)
        context=fun(egl,'eglCreateContext',C.c_void_p,[C.c_void_p,C.c_void_p,C.c_void_p,C.POINTER(C.c_int)])(dpy,cfg,None,ctx_attrs)
        if not context:halt('EGL_CREATE_GLES3_CONTEXT_FAILED')
        res['context']=context
        if not fun(egl,'eglMakeCurrent',C.c_uint,[C.c_void_p,C.c_void_p,C.c_void_p,C.c_void_p])(dpy,None,None,context):halt('EGL_MAKE_CURRENT_SURFACELESS_FAILED')
        res['current']=True;say('GLES_CONTEXT_CREATED','YES')
        glget=fun(gl,'glGetString',C.c_char_p,[C.c_uint])
        v=glget(GL_VERSION) or b'';say('GLES_VERSION',v.decode('ascii','replace'))
        if not v.startswith(b'OpenGL ES 3.'):halt('NOT_GLES3_CONTEXT')
        get_error=fun(gl,'glGetError',C.c_uint,[])
        target=gpuproc(egl,'glEGLImageTargetTexture2DOES',None,[C.c_uint,C.c_void_p])
        gentex=fun(gl,'glGenTextures',None,[C.c_int,C.POINTER(C.c_uint)])
        bind=fun(gl,'glBindTexture',None,[C.c_uint,C.c_uint]);param=fun(gl,'glTexParameteri',None,[C.c_uint,C.c_uint,C.c_int])
        src=C.c_uint();gentex(1,C.byref(src));res['textures'].append(src.value)
        fun(gl,'glActiveTexture',None,[C.c_uint])(GL_TEXTURE0)
        bind(GL_TEXTURE_2D,src.value)
        for pname,value in ((GL_TEXTURE_MIN_FILTER,GL_NEAREST),(GL_TEXTURE_MAG_FILTER,GL_NEAREST),
                            (GL_TEXTURE_WRAP_S,GL_CLAMP_TO_EDGE),(GL_TEXTURE_WRAP_T,GL_CLAMP_TO_EDGE)):
            param(GL_TEXTURE_2D,pname,value)
        target(GL_TEXTURE_2D,img)
        error=get_error()
        if error!=GL_NO_ERROR:
            say('GL_AB24_TEXTURE_BIND_ERROR','0x%04x'%error)
            halt('GL_AB24_TEXTURE_2D_BIND_FAILED')
        say('AB24_TEXTURE_2D_BOUND','YES')
        dst=C.c_uint();gentex(1,C.byref(dst));res['textures'].append(dst.value)
        bind(GL_TEXTURE_2D,dst.value)
        for pname,value in ((GL_TEXTURE_MIN_FILTER,GL_NEAREST),(GL_TEXTURE_MAG_FILTER,GL_NEAREST)):
            param(GL_TEXTURE_2D,pname,value)
        fun(gl,'glTexImage2D',None,[C.c_uint,C.c_int,C.c_int,C.c_int,C.c_int,C.c_int,C.c_uint,C.c_uint,C.c_void_p])(
            GL_TEXTURE_2D,0,GL_RGBA,W,H,0,GL_RGBA,GL_UNSIGNED_BYTE,None)
        fbo=C.c_uint();fun(gl,'glGenFramebuffers',None,[C.c_int,C.POINTER(C.c_uint)])(1,C.byref(fbo));res['fbo']=fbo.value
        fun(gl,'glBindFramebuffer',None,[C.c_uint,C.c_uint])(GL_FRAMEBUFFER,fbo.value)
        fun(gl,'glFramebufferTexture2D',None,[C.c_uint,C.c_uint,C.c_uint,C.c_uint,C.c_int])(
            GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,dst.value,0)
        if fun(gl,'glCheckFramebufferStatus',C.c_uint,[C.c_uint])(GL_FRAMEBUFFER)!=GL_FRAMEBUFFER_COMPLETE:halt('FBO_NOT_COMPLETE')
        vs=shader(gl,GL_VERTEX_SHADER,'#version 300 es\nlayout(location=0) in vec2 p; void main(){gl_Position=vec4(p,0.0,1.0);}')
        res['shaders'].append(vs)
        fs=shader(gl,GL_FRAGMENT_SHADER,RAW40_GLSL)
        res['shaders'].append(fs)
        prog=fun(gl,'glCreateProgram',C.c_uint,[])()
        if not prog:halt('GL_PROGRAM_CREATE_FAILED')
        res['programs'].append(prog)
        fun(gl,'glAttachShader',None,[C.c_uint,C.c_uint])(prog,vs)
        fun(gl,'glAttachShader',None,[C.c_uint,C.c_uint])(prog,fs)
        fun(gl,'glLinkProgram',None,[C.c_uint])(prog)
        ok=C.c_int()
        fun(gl,'glGetProgramiv',None,[C.c_uint,C.c_uint,C.POINTER(C.c_int)])(prog,GL_LINK_STATUS,C.byref(ok))
        if ok.value!=1:
            log=C.create_string_buffer(2048)
            fun(gl,'glGetProgramInfoLog',None,[C.c_uint,C.c_int,C.POINTER(C.c_int),C.c_void_p])(prog,2048,None,log)
            say('GL_PROGRAM_LOG',log.value.decode('utf-8','replace'));halt('GL_PROGRAM_LINK_FAILED')
        fun(gl,'glUseProgram',None,[C.c_uint])(prog)
        loc_src=fun(gl,'glGetUniformLocation',C.c_int,[C.c_uint,C.c_char_p])(prog,b'src')
        loc_ch=fun(gl,'glGetUniformLocation',C.c_int,[C.c_uint,C.c_char_p])(prog,b'which')
        if min(loc_src,loc_ch)<0:halt('GL_UNIFORM_MISSING')
        fun(gl,'glUniform1i',None,[C.c_int,C.c_int])(loc_src,0)
        a=fun(gl,'glGetAttribLocation',C.c_int,[C.c_uint,C.c_char_p])(prog,b'p')
        if a<0:halt('GL_VERTEX_ATTRIB_MISSING')
        GL_ARRAY_BUFFER=0x8892;GL_STATIC_DRAW=0x88E4
        vertices=(C.c_float*8)(-1,-1,1,-1,-1,1,1,1)
        vb=C.c_uint();fun(gl,'glGenBuffers',None,[C.c_int,C.POINTER(C.c_uint)])(1,C.byref(vb))
        if not vb.value:halt('GL_GEN_VBO_FAILED')
        res['buffers'].append(vb.value)
        fun(gl,'glBindBuffer',None,[C.c_uint,C.c_uint])(GL_ARRAY_BUFFER,vb.value)
        fun(gl,'glBufferData',None,[C.c_uint,C.c_ssize_t,C.c_void_p,C.c_uint])(
            GL_ARRAY_BUFFER,C.sizeof(vertices),C.cast(vertices,C.c_void_p),GL_STATIC_DRAW)
        if get_error()!=GL_NO_ERROR:halt('GL_VERTEX_BUFFER_UPLOAD_FAILED')
        fun(gl,'glVertexAttribPointer',None,[C.c_uint,C.c_int,C.c_uint,C.c_uint,C.c_int,C.c_void_p])(
            a,2,GL_FLOAT,0,0,None)
        fun(gl,'glEnableVertexAttribArray',None,[C.c_uint])(a)
        # Image texture must be bound to GL_TEXTURE0 after destination texture setup.
        fun(gl,'glActiveTexture',None,[C.c_uint])(GL_TEXTURE0)
        bind(GL_TEXTURE_2D,src.value)
        fun(gl,'glDisable',None,[C.c_uint])(0x0BD0)  # GL_DITHER
        fun(gl,'glDisable',None,[C.c_uint])(0x0BE2)  # GL_BLEND
        for which,name in enumerate(('Y','CB','CR')):
            fun(gl,'glUniform1i',None,[C.c_int,C.c_int])(loc_ch,which)
            fun(gl,'glViewport',None,[C.c_int,C.c_int,C.c_int,C.c_int])(0,0,W,H)
            fun(gl,'glDrawArrays',None,[C.c_uint,C.c_int,C.c_int])(GL_TRIANGLE_STRIP,0,4)
            fun(gl,'glFinish',None,[])()
            err=get_error()
            if err!=GL_NO_ERROR:halt('GL_DRAW_ERROR_'+name+'_0x%04x'%err)
            rgba=(C.c_ubyte*(W*H*4))()
            fun(gl,'glReadPixels',None,[C.c_int,C.c_int,C.c_int,C.c_int,C.c_uint,C.c_uint,C.c_void_p])(
                0,0,W,H,GL_RGBA,GL_UNSIGNED_BYTE,C.cast(rgba,C.c_void_p))
            err=get_error()
            if err!=GL_NO_ERROR:halt('GL_READ_ERROR_'+name+'_0x%04x'%err)
            codes=decoded_codes_from_rgba(rgba)
            for y in range(H):say(name+'_CODE_ROW_%02d'%y,','.join(map(str,codes[y*W:(y+1)*W])))
            m=code_metrics(name,codes)
            for k,v in m.items():say(name+'_'+k.upper(),v)
            say('PASS_'+name,'COMPLETED')
        fun(gl,'glDisableVertexAttribArray',None,[C.c_uint])(a)
        say('GPU_PIXEL_READBACK','COMPLETE_Y_CB_CR_ONE_AB24_DMA_BUF')
    finally:
        if res['current']:
            try:fun(gl,'glFinish',None,[])()
            except Exception:pass
            try:
                for p in res['programs']:fun(gl,'glDeleteProgram',None,[C.c_uint])(p)
                for sh in res['shaders']:fun(gl,'glDeleteShader',None,[C.c_uint])(sh)
                if res['buffers']:
                    vals=(C.c_uint*len(res['buffers']))(*res['buffers'])
                    fun(gl,'glDeleteBuffers',None,[C.c_int,C.POINTER(C.c_uint)])(len(vals),vals)
                if res['fbo']:
                    x=C.c_uint(res['fbo']);fun(gl,'glDeleteFramebuffers',None,[C.c_int,C.POINTER(C.c_uint)])(1,C.byref(x))
                if res['textures']:
                    vals=(C.c_uint*len(res['textures']))(*res['textures'])
                    fun(gl,'glDeleteTextures',None,[C.c_int,C.POINTER(C.c_uint)])(len(vals),vals)
                say('CLEANUP_GL_OBJECTS','DESTROYED')
            except Exception as exc:say('CLEANUP_GL_OBJECTS','FAILED_'+type(exc).__name__)
            try:
                fun(egl,'eglMakeCurrent',C.c_uint,[C.c_void_p,C.c_void_p,C.c_void_p,C.c_void_p])(dpy,None,None,None)
                say('CLEANUP_GL_UNBIND','DONE')
            except Exception:say('CLEANUP_GL_UNBIND','FAILED')
        if res['context']:
            try:
                ok=fun(egl,'eglDestroyContext',C.c_uint,[C.c_void_p,C.c_void_p])(dpy,res['context'])
                say('CLEANUP_GL_CONTEXT','DESTROYED' if ok else 'FAILED')
            except Exception:say('CLEANUP_GL_CONTEXT','FAILED')

RAW40_GLSL = r"""#version 300 es
precision highp float;
precision highp int;
uniform sampler2D src;
uniform int which;
layout(location=0) out vec4 outColor;
uint byteAt(int pos) {
    int physical = (pos & ~15) | ((pos & 15) ^ 8);
    int texelIndex = physical / 4;
    ivec2 cell = ivec2(texelIndex % 32, texelIndex / 32);
    vec4 normalized = texelFetch(src,cell,0);
    ivec4 raw = ivec4(floor(normalized * 255.0 + 0.5));
    return uint(raw[physical % 4]);
}
void main(){
    ivec2 xy = ivec2(gl_FragCoord.xy);
    int idx = xy.y * 32 + xy.x;
    int base = (idx / 2) * 5;
    uint a = byteAt(base); uint b = byteAt(base+1);
    uint c = byteAt(base+2); uint d = byteAt(base+3);
    uint e = byteAt(base+4);
    uint y0 = a | ((b & 3u) << 8u);
    uint cb = (b >> 2u) | ((c & 15u) << 6u);
    uint y1 = (c >> 4u) | ((d & 63u) << 4u);
    uint cr = (d >> 6u) | (e << 2u);
    uint code = which == 0 ? ((idx % 2 == 0) ? y0 : y1) :
                ((which == 1) ? cb : cr);
    uint hi = code >> 8u; uint lo = code & 255u;
    outColor = vec4(float(hi)/255.0,float(lo)/255.0,0.0,1.0);
}
"""


AMLY = '// GLES 3.0. Import a linear packed row as RGBA8 bytes (four bytes per texel).\n// WORDS_SWAP=1, WR_ENDIAN=0. Rows start on 8-byte boundaries. The caller\n// supplies the actual row pitch to EGL and limits pair.x to active_width/2.\nhighp uint amlyByte(highp sampler2D bytes, highp int logicalByte, highp int row)\n{\n    highp int address = logicalByte ^ 7;\n    highp vec4 rgba = texelFetch(bytes, ivec2(address >> 2, row), 0);\n    return uint(round(rgba[address & 3] * 255.0));\n}\n\n// One sample pair at full vertical resolution, in Y0, Cb, Y1, Cr order.\nhighp uvec4 amly422Pair(highp sampler2D bytes, highp ivec2 pair)\n{\n    highp int start = pair.x * 5;\n    highp uint a = amlyByte(bytes, start, pair.y);\n    highp uint b = amlyByte(bytes, start + 1, pair.y);\n    highp uint c = amlyByte(bytes, start + 2, pair.y);\n    highp uint d = amlyByte(bytes, start + 3, pair.y);\n    highp uint e = amlyByte(bytes, start + 4, pair.y);\n    return uvec4((a << 2) | (b >> 6), ((b & 63u) << 4) | (c >> 4),\n                 ((c & 15u) << 6) | (d >> 2), ((d & 3u) << 8) | e);\n}\n'
"""Executed after the pinned E10BN EGL/DMA-BUF setup definitions."""
import json
import math
import statistics
import time
from array import array

FRAME_W = int(os.environ.get('NAC_FRAME_WIDTH', '3840') or '3840')
H = int(os.environ.get('NAC_FRAME_HEIGHT', '2160') or '2160')
if (FRAME_W, H) not in ((3840, 2160), (2560, 1440), (1920, 1080)):
    raise ValueError(f'Unsupported frame geometry {FRAME_W}x{H}')
PAIRS = FRAME_W // 2
PITCH = PAIRS * 5
W = PITCH // 4  # RGBA8 byte carrier texels per row
ALLOC = PITCH * H
ACTIVE_PACKED_BYTES = ALLOC
NFRAMES = 240
result = {}


def components(pair, row):
    return ((pair * 2 + row) & 1023, (3 * pair + 13 * row) & 1023,
            (2 * pair + row + 1) & 1023, (5 * pair + 11 * row + 29) & 1023)


def seed_pattern():
    # Independent big-endian encoder. Repeat 32 distinct lines to keep fixture
    # creation cheap on Cube. All four components change between adjacent rows.
    tile = bytearray()
    for row in range(32):
        logical = bytearray()
        for pair in range(PAIRS):
            y0, cb, y1, cr = components(pair, row)
            logical.extend(((y0 << 30) | (cb << 20) | (y1 << 10) | cr).to_bytes(5, 'big'))
        for i in range(0, PITCH, 8):
            tile.extend(logical[i:i+8][::-1])
    return (tile * (H // 32 + 1))[:ALLOC]


def sample_raw40(lib, dpy, image):
    u, i, ptr = C.c_uint, C.c_int, C.c_void_p
    def api(name, ret, *args):
        return fun(lib, name, ret, list(args))
    cfg = ptr()
    n = i()
    cfgattrs = (i*5)(EGL_RENDERABLE_TYPE, 0x40, EGL_RED_SIZE, 8, EGL_NONE)
    if not api('eglChooseConfig', u, ptr, C.POINTER(i), C.POINTER(ptr), i, C.POINTER(i))(
            dpy, cfgattrs, C.byref(cfg), 1, C.byref(n)) or not n.value:
        halt('NO_GLES3_CONFIG')
    if not api('eglBindAPI', u, u)(EGL_OPENGL_ES_API):
        halt('BIND_API_FAILED')
    ctx = api('eglCreateContext', ptr, ptr, ptr, ptr, C.POINTER(i))(
        dpy, cfg, None, (i*3)(EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE))
    if not ctx:
        halt('NO_CONTEXT')
    current = api('eglMakeCurrent', u, ptr, ptr, ptr, ptr)
    try:
        if not current(dpy, None, None, ctx):
            halt('MAKE_CURRENT_FAILED')
        tex = (u*2)()
        api('glGenTextures', None, i, C.POINTER(u))(2, tex)
        bind = api('glBindTexture', None, u, u)
        param = api('glTexParameteri', None, u, u, i)
        bind(GL_TEXTURE_2D, tex[0])
        param(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST)
        param(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST)
        bind(GL_TEXTURE_2D, tex[1])
        api('glTexStorage2D', None, u, i, u, i, i)(GL_TEXTURE_2D, 1, 0x8D76, PAIRS, H)  # RGBA16UI
        fb = u()
        api('glGenFramebuffers', None, i, C.POINTER(u))(1, C.byref(fb))
        api('glBindFramebuffer', None, u, u)(GL_FRAMEBUFFER, fb.value)
        api('glFramebufferTexture2D', None, u, u, u, u, i)(
            GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex[1], 0)
        if api('glCheckFramebufferStatus', u, u)(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE:
            halt('RGBA16UI_FBO_INCOMPLETE')
        vs = shader(lib, GL_VERTEX_SHADER, '''#version 300 es
void main() { vec2 p=vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
gl_Position=vec4(p*2.0-1.0,0.0,1.0); }''')
        fs = shader(lib, GL_FRAGMENT_SHADER, '''#version 300 es
precision highp int;
precision highp float;
uniform highp sampler2D src;
uniform int shiftRow;
layout(location=0) out highp uvec4 codes;
''' + AMLY + '''
void main() { ivec2 xy=ivec2(gl_FragCoord.xy);
xy.y=(xy.y+shiftRow)%''' + str(H) + '''; codes=amly422Pair(src,xy); }''')
        prog = api('glCreateProgram', u)()
        attach = api('glAttachShader', None, u, u)
        attach(prog, vs)
        attach(prog, fs)
        api('glLinkProgram', None, u)(prog)
        ok = i()
        api('glGetProgramiv', None, u, u, C.POINTER(i))(prog, GL_LINK_STATUS, C.byref(ok))
        if not ok.value:
            halt('LINK_FAILED')
        api('glUseProgram', None, u)(prog)
        getloc = api('glGetUniformLocation', i, u, C.c_char_p)
        shift = getloc(prog, b'shiftRow')
        src = getloc(prog, b'src')
        if min(src, shift) < 0:
            halt('MISSING_UNIFORM')
        uniform = api('glUniform1i', None, i, i)
        uniform(src, 0)
        bind(GL_TEXTURE_2D, tex[0])
        api('glViewport', None, i, i, i, i)(0, 0, PAIRS, H)
        draw = api('glDrawArrays', None, u, i, i)
        finish = api('glFinish', None)
        error = api('glGetError', u)
        if error():
            halt('SETUP_GL_ERROR')
        uniform(shift, 0)
        if os.environ.get("NIGHT_ARC_MAP"):
            mapping = Mapping(lib, tex[1], tex[0], fb.value, prog)
            try:
                mapping.warm()
                mapping.prime_unpack()
                if os.environ.get("NIGHT_ARC_MAP_CHECK") != "1":
                    with foreground_output(lib,dpy,mapping,os.environ["NIGHT_ARC_PRESENT_SOCKET"]) as output:
                        resident_loop(lib,dpy,draw,error,mapping,output)
            finally:
                mapping.destroy(mapping.ctx)
        else:
            resident_loop(lib, dpy, draw, error)
    finally:
        current(dpy, None, None, None)
        if not api('eglDestroyContext', u, ptr, ptr)(dpy, ctx):
            halt('CONTEXT_CLEANUP_FAILED')



"""GL interop for the offscreen mapping probe. Runs on the existing EGL thread."""
AMLY_TWO_FETCH = '// Reverse the byte order inside a carrier texel to form the logical word.\nhighp uint logicalWord(highp vec4 texel)\n{\n    uvec4 v=uvec4(round(texel*255.0));\n    return v.x|(v.y<<8)|(v.z<<16)|(v.w<<24);\n}\nhighp uvec4 amly422Pair(highp sampler2D bytes, highp ivec2 pair)\n{\n    int word=pair.x+(pair.x>>2);\n    uint a=logicalWord(texelFetch(bytes,ivec2(word^1,pair.y),0));\n    uint b=logicalWord(texelFetch(bytes,ivec2((word+1)^1,pair.y),0));\n    uint shift=uint((pair.x&3)*8);\n    uint head=shift==0u?a:((a<<shift)|(b>>(32u-shift)));\n    uint tail=(b>>(24u-shift))&255u;\n    return uvec4(head>>22,(head>>12)&1023u,(head>>2)&1023u,((head&3u)<<8)|tail);\n}\n'
class Mapping:
    def __init__(self, lib, raw_tex, input_tex, raw_fb, raw_program):
        i,u,p = C.c_int,C.c_uint,C.c_void_p
        self.raw_tex,self.input_tex,self.raw_fb,self.raw_program = raw_tex,input_tex,raw_fb,raw_program
        self.bind = fun(lib,'glBindTexture',None,[u,u])
        self.bind(GL_TEXTURE_2D,self.raw_tex)
        texparam = fun(lib,'glTexParameteri',None,[u,u,i])
        texparam(GL_TEXTURE_2D,GL_TEXTURE_MIN_FILTER,GL_NEAREST)
        texparam(GL_TEXTURE_2D,GL_TEXTURE_MAG_FILTER,GL_NEAREST)
        self.active = fun(lib,'glActiveTexture',None,[u])
        self.bindfb = fun(lib,'glBindFramebuffer',None,[u,u])
        self.viewport = fun(lib,'glViewport',None,[i,i,i,i])
        self.program = fun(lib,'glUseProgram',None,[u])
        self.draw = fun(lib,'glDrawArrays',None,[u,i,i])
        self.disable = fun(lib,'glDisable',None,[u])
        self.error = fun(lib,'glGetError',u,[])
        self.read = fun(lib,'glReadPixels',None,[i,i,i,i,u,u,p])
        self.clear = fun(lib,'glClearBufferfv',None,[u,i,C.POINTER(C.c_float)])
        self.finish = fun(lib,'glFinish',None,[])
        self.clear_pair = fun(lib,'glClearBufferuiv',None,[u,i,C.POINTER(u)])
        self.tex=(u*2)()
        self.fb=(u*2)()
        fun(lib,'glGenTextures',None,[i,C.POINTER(u)])(2,self.tex)
        fun(lib,'glGenFramebuffers',None,[i,C.POINTER(u)])(2,self.fb)
        for texture,fbo in zip(self.tex,self.fb):
            self.bind(GL_TEXTURE_2D,texture)
            fun(lib,'glTexStorage2D',None,[u,i,u,i,i])(GL_TEXTURE_2D,1,0x881A,FRAME_W,H)
            self.bindfb(GL_FRAMEBUFFER,fbo)
            fun(lib,'glFramebufferTexture2D',None,[u,u,u,u,i])(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,texture,0)
            if fun(lib,'glCheckFramebufferStatus',u,[u])(GL_FRAMEBUFFER)!=GL_FRAMEBUFFER_COMPLETE:
                raise RuntimeError('RGBA16F FBO unavailable')
        vert=shader(lib,GL_VERTEX_SHADER,'#version 300 es\nvoid main(){vec2 p=vec2((gl_VertexID<<1)&2,gl_VertexID&2);gl_Position=vec4(p*2.0-1.0,0.,1.);}')
        frag=shader(lib,GL_FRAGMENT_SHADER,'''#version 300 es
precision highp float;
precision highp int;
uniform highp usampler2D pairs;
layout(location=0) out vec4 sampleOut;
void main(){
    ivec2 xy=ivec2(gl_FragCoord.xy);
    uvec4 pair=texelFetch(pairs,ivec2(xy.x/2,xy.y),0);
    sampleOut=vec4(vec3((xy.x&1)==0?pair.x:pair.z,pair.y,pair.w)/1023.0,1.0);
}''')
        self.expand=fun(lib,'glCreateProgram',u,[])()
        for s in (vert,frag): fun(lib,'glAttachShader',None,[u,u])(self.expand,s)
        fun(lib,'glLinkProgram',None,[u])(self.expand)
        ok=i()
        fun(lib,'glGetProgramiv',None,[u,u,C.POINTER(i)])(self.expand,GL_LINK_STATUS,C.byref(ok))
        if not ok.value: raise RuntimeError('422 expansion program failed')
        self.api=C.CDLL(os.environ['NIGHT_ARC_MAP'])
        self.ctx=fun(self.api,'night_arc_create',p,[p,u,u,i,i,C.c_float])(C.cast(lib.eglGetProcAddress,p),*self.tex,FRAME_W,H,100.)
        if not self.ctx: raise RuntimeError('Cannot create libplacebo GL renderer')
        self.native_metadata=None
        self.source_ready=False
        live_sdr = (os.environ.get('NIGHT_ARC_LIVE_VOLUME') == '1' and
                    os.environ.get('NIGHT_ARC_OUTPUT_PROFILE') == 'sdr-bt2020')
        if live_sdr or os.environ.get('NIGHT_ARC_NATIVE_PEAK') == '1':
            prepare=fun(self.api,'night_arc_prepare_native_peak',i,[p,u])
            self.detect_native=fun(self.api,'night_arc_native_peak',i,[p,C.POINTER(C.c_float)])
            if not prepare(self.ctx,self.tex[0]):
                self.destroy=fun(self.api,'night_arc_destroy',None,[p])
                self.destroy(self.ctx)
                raise RuntimeError('Native HDR detector unavailable on this backend')
            self.native_metadata=(C.c_float*6)()
            if os.environ.get('NIGHT_ARC_EARLY_NATIVE_STATS')=='1':
                self.submit_peak=fun(self.api,'night_arc_submit_native_peak',i,[p])
                self.read_peak=fun(self.api,'night_arc_read_native_peak',i,[p,C.POINTER(C.c_float)])
            self.peak_pending=False
        if os.environ.get("NIGHT_ARC_OUTPUT_PROFILE") == "sdr-bt2020":
            gamut_mode=os.environ.get('NAC_SDR_GAMUT_MODE')
            if gamut_mode=='dci_p3':
                check='nac_is_sdr_p3'
            elif gamut_mode=='bt709' or (not gamut_mode and os.environ.get('NAC_SDR_PRIMARIES')=='bt709'):
                check='nac_is_sdr709'
            else:
                check='night_arc_is_sdr2020'
            if not fun(self.api,check,i,[p])(self.ctx):
                raise RuntimeError("Unexpected libplacebo SDR output primaries or transfer")
        raw_depth=os.environ.get('NAC_OUTPUT_DEPTH') or os.environ.get('NAC_LL422_OUTPUT_DEPTH') or '10'
        self.output_bit_depth=int(raw_depth) if raw_depth in ('8','10','12') else 10
        if hasattr(self.api,'nac_set_output_bit_depth'):
            if not fun(self.api,'nac_set_output_bit_depth',i,[p,i])(self.ctx,self.output_bit_depth):
                raise RuntimeError('Unsupported output bit depth')
        self.on_wire_primaries_change=None
        self.render=fun(self.api,'night_arc_map',i,[p])
        self.peak=fun(self.api,'night_arc_peak',i,[p,C.POINTER(C.c_float),C.POINTER(C.c_float)])
        self.reset=fun(self.api,'night_arc_reset',None,[p])
        self.destroy=fun(self.api,'night_arc_destroy',None,[p])
        if self.native_metadata is None:
            self.measure=fun(self.api,'night_arc_measure',None,[p,p,i,i,p,p])
            self.grid=(C.c_ubyte*(96*54*4))()
            self.stat_tex=u()
            self.stat_fb=u()
            fun(lib,'glGenTextures',None,[i,C.POINTER(u)])(1,C.byref(self.stat_tex))
            self.bind(GL_TEXTURE_2D,self.stat_tex.value)
            fun(lib,'glTexStorage2D',None,[u,i,u,i,i])(GL_TEXTURE_2D,1,0x8058,96,54)
            fun(lib,'glGenFramebuffers',None,[i,C.POINTER(u)])(1,C.byref(self.stat_fb))
            self.bindfb(GL_FRAMEBUFFER,self.stat_fb.value)
            fun(lib,'glFramebufferTexture2D',None,[u,u,u,u,i])(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,self.stat_tex.value,0)
            statfs=shader(lib,GL_FRAGMENT_SHADER,ANALYSIS_SHADER.replace('vec2(40.0)',f'vec2({FRAME_W/96.0:.6f},{H/54.0:.6f})'))
            self.stats_prog=fun(lib,'glCreateProgram',u,[])()
            for sh in (vert,statfs): fun(lib,'glAttachShader',None,[u,u])(self.stats_prog,sh)
            fun(lib,'glLinkProgram',None,[u])(self.stats_prog)
            fun(lib,'glGetProgramiv',None,[u,u,C.POINTER(i)])(self.stats_prog,GL_LINK_STATUS,C.byref(ok))
            if not ok.value: raise RuntimeError('Luminance statistics shader failed')
        self.lib, self.vert = lib, vert
        self.atlas_apply = None
        self.frame_policy=None
        if os.environ.get('NIGHT_ARC_MAP_MODE') == 'atlas':
            self.make_atlas()
            if live_sdr:
                # Warm-up uses a generated, known limited-range BT.2020 fixture.
                # The first capture always supplies its own source record.
                self.source_record=None
                self.source_fields=None
                self.source_is_hdr10plus=False
                self.set_hdmi_source(bytes((1,0x63))+bytes(70))
        self.restore()

    def make_atlas(self):
        i,u,p=C.c_int,C.c_uint,C.c_void_p
        lib=self.lib
        self.live_volume=os.environ.get('NIGHT_ARC_LIVE_VOLUME')=='1'
        self.tvled_rpu_session=os.environ.get('NAC_TVLED_RPU')=='1'
        self.volume_rgba32f=bool(self.live_volume and os.environ.get('NAC_VOLUME_RGBA32F')=='1')
        self.rpu_frame_active=False
        self.rpu_scene_key=None
        if self.live_volume and self.volume_rgba32f:
            tiles=10
            n=97
        elif self.live_volume:
            tiles=9
            n=81
        else:
            tiles=int(os.environ.get('NIGHT_ARC_ATLAS_TILES','7'))
            if tiles not in (7,8,9,10,11,12,13):
                raise ValueError('Unsupported atlas grid')
            n=tiles*tiles
        self.atlas_size=n
        side=n*tiles
        variant='rgb-direct' if self.live_volume else os.environ.get('NIGHT_ARC_ATLAS_TRIAL','rgb-linear')
        local=variant=='local-face'
        float_nodes=self.live_volume or os.environ.get('NIGHT_ARC_FLOAT_NODES')=='1'
        height=side*(3 if local else 1)
        ids=(u*2)()
        fun(lib,'glGenTextures',None,[i,C.POINTER(u)])(2,ids)
        atlas_fb=u()
        fun(lib,'glGenFramebuffers',None,[i,C.POINTER(u)])(1,C.byref(atlas_fb))
        self.active(0x84c0)
        for tex in ids:
            self.bind(GL_TEXTURE_2D,tex)
            fmt=0x8814 if float_nodes and tex==ids[0] else 0x881A
            fun(lib,'glTexStorage2D',None,[u,i,u,i,i])(GL_TEXTURE_2D,1,fmt,side,height)
            param=fun(lib,'glTexParameteri',None,[u,u,i])
            for key in (GL_TEXTURE_MIN_FILTER,GL_TEXTURE_MAG_FILTER):
                param(GL_TEXTURE_2D,key,GL_NEAREST if float_nodes and tex==ids[0] else 0x2601)
        self.bindfb(GL_FRAMEBUFFER,atlas_fb.value)
        fun(lib,'glFramebufferTexture2D',None,[u,u,u,u,i])(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,ids[0],0)
        if fun(lib,'glCheckFramebufferStatus',u,[u])(GL_FRAMEBUFFER)!=GL_FRAMEBUFFER_COMPLETE:
            raise RuntimeError('Atlas node framebuffer unavailable')
        self.matrix_uniforms=[]
        self.depth_uniforms=[]
        self.tetra_uniforms=[]
        self.tvled_uniforms=[]
        self.tvled_state=(0,0,(0,0,FRAME_W,H))
        rate_env=os.environ.get('NAC_FRAME_RATE100','2400') or '2400'
        rate100=int(rate_env) if rate_env.isdecimal() else 2400
        tetra_pref=os.environ.get('NAC_GPU_TETRA','auto').strip().lower()
        self.tetra_auto=(not self.volume_rgba32f) and (tetra_pref not in ('0','1','false','true','off','on'))
        if self.volume_rgba32f or tetra_pref in ('1','true','on'):
            self.base_use_tetra=1
        elif tetra_pref in ('0','false','off'):
            self.base_use_tetra=0
        else:
            # 1080p/2K <=30p, 4K23.976/24/25, and TV-Led 4K30 (no detect_peak) use FP32 Tetrahedral.
            self.base_use_tetra=1 if (FRAME_W<3840 or rate100<=2550 or self.tvled_rpu_session) else 0
        self.active_use_tetra=self.base_use_tetra
        period_ms=100000.0/max(rate100,2390)
        self.tetra_budget_ms=period_ms-1.5
        self.tetra_recover_ms=self.tetra_budget_ms-9.7
        self.tetra_rebuild_credit_ms=5.0
        self.tetra_slow_streak=0
        self.tetra_fast_streak=0
        self.tetra_budget_backoff=False
        set_u1i=fun(lib,'glUniform1i',None,[i,i])
        set_u4i=fun(lib,'glUniform4i',None,[i,i,i,i,i])
        def set_tetra_gear(flag):
            gear=1 if (self.volume_rgba32f or flag) else 0
            if gear==self.active_use_tetra:
                return
            self.active_use_tetra=gear
            for prog_id,loc_id in self.tetra_uniforms:
                self.program(prog_id)
                set_u1i(loc_id,gear)
            self.restore()
        def set_tvled_frame_state(mode_on, meta_rows=0, l5_rect=None):
            m_val=1 if mode_on else 0
            r_val=max(0, int(meta_rows)) if m_val else 0
            rect=tuple(l5_rect) if l5_rect is not None else (0,0,FRAME_W,H)
            st=(m_val,r_val,rect)
            if st==self.tvled_state:
                return
            self.tvled_state=st
            for prog_id,lm,lr,ll in self.tvled_uniforms:
                self.program(prog_id)
                if lm>=0: set_u1i(lm,m_val)
                if lr>=0: set_u1i(lr,r_val)
                if ll>=0: set_u4i(ll,*rect)
            self.restore()
        self.set_tvled_frame_state=set_tvled_frame_state
        def note_frame_gpu_ms(gpu_ms,panel_open=False,rebuilt=None):
            if not self.tetra_auto or self.base_use_tetra==0 or FRAME_W<3840:
                return
            if panel_open:
                self.tetra_fast_streak=0
                return
            is_rebuilt=bool(getattr(self,'table_rebuilt',False)) if rebuilt is None else bool(rebuilt)
            steady_ms=max(0.0,gpu_ms-(self.tetra_rebuild_credit_ms if is_rebuilt else 0.0))
            if not self.tetra_budget_backoff:
                if steady_ms>self.tetra_budget_ms:
                    self.tetra_slow_streak+=1
                    if self.tetra_slow_streak>=6:
                        self.tetra_budget_backoff=True
                        self.tetra_slow_streak=0
                        self.tetra_fast_streak=0
                        set_tetra_gear(0)
                else:
                    self.tetra_slow_streak=0
            else:
                if steady_ms<=self.tetra_recover_ms:
                    self.tetra_fast_streak+=1
                    if self.tetra_fast_streak>=48:
                        self.tetra_budget_backoff=False
                        self.tetra_fast_streak=0
                        self.tetra_slow_streak=0
                        set_tetra_gear(self.base_use_tetra)
                else:
                    self.tetra_fast_streak=0
        self.set_tetra_gear=set_tetra_gear
        self.note_frame_gpu_ms=note_frame_gpu_ms
        def compile_pass(body,vertex=None):
            src=f'#version 300 es\nprecision highp float; precision highp int; const int N={n}, T={tiles};\n'+body
            fs=shader(lib,GL_FRAGMENT_SHADER,src)
            prog=fun(lib,'glCreateProgram',u,[])()
            for part in (self.vert if vertex is None else vertex,fs): fun(lib,'glAttachShader',None,[u,u])(prog,part)
            fun(lib,'glLinkProgram',None,[u])(prog)
            status=i()
            fun(lib,'glGetProgramiv',None,[u,u,C.POINTER(i)])(prog,GL_LINK_STATUS,C.byref(status))
            if not status.value: raise RuntimeError('Atlas shader link failed')
            if '#define SOURCE_MATRIX\n' in body:
                location=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(prog,b'sourceRows[0]')
                if location<0: raise RuntimeError('Missing libplacebo decode matrix')
                self.matrix_uniforms.append((prog,location))
            if 'uniform int carrierBt709;' not in body:
                depth_loc=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(prog,b'outputBitDepth')
                if depth_loc>=0:
                    self.program(prog)
                    set_u1i(depth_loc,self.output_bit_depth)
                    self.depth_uniforms.append((prog,depth_loc))
            tetra_loc=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(prog,b'useTetra')
            if tetra_loc>=0:
                self.program(prog)
                set_u1i(tetra_loc,self.active_use_tetra)
                self.tetra_uniforms.append((prog,tetra_loc))
            tv_m=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(prog,b'u_tvledMode')
            tv_r=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(prog,b'u_tvledMetaRows')
            tv_l=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(prog,b'u_l5Rect')
            if tv_m>=0 or tv_r>=0 or tv_l>=0:
                self.program(prog)
                if tv_m>=0: set_u1i(tv_m,self.tvled_state[0])
                if tv_r>=0: set_u1i(tv_r,self.tvled_state[1])
                if tv_l>=0: set_u4i(tv_l,*self.tvled_state[2])
                self.tvled_uniforms.append((prog,tv_m,tv_r,tv_l))
            return prog
        identity=compile_pass(('#define LOCAL_FACE\n' if local else '') + ATLAS_NODES)
        self.program(identity)
        self.viewport(0,0,side,height)
        self.draw(4,0,3)
        self.direct_pairs=local or variant in ('rgb-direct','rgb-light')
        hybrids={f'hybrid{v}':v for v in (0,5,10,15,20,40,60)}
        if not local and variant not in ('rgb-linear','rgb-tetra','yuv-linear','yuv-tetra','rgb-direct','rgb-light') and variant not in hybrids:
            raise ValueError('Unknown atlas trial')
        ycbcr=variant.startswith('yuv')
        apply=compile_pass(('#define DIRECT_PAIRS\n' if self.direct_pairs else '')+
                           ('#define LOCAL_FACE\n' if local else '')+
                           ('#define LINEAR_LIGHT\n' if variant=='rgb-light' else '')+
                           ('#define YUV_GRID\n' if ycbcr else '')+
                           ('#define TETRA\n' if variant.endswith('tetra') else '')+ATLAS_SHADER)
        if self.direct_pairs:
            source=ANALYSIS_SHADER.split('\n',1)[1].replace('vec2(40.0)',f'vec2({FRAME_W/96.0:.6f},{H/54.0:.6f})')
            source=source.replace('uniform sampler2D normalized422;',PAIR_READER)
            source=source.replace('texelFetch(normalized422,xy,0).rgb','readPair(xy)')
            if self.native_metadata is None:
                self.direct_stats=compile_pass(source)
        self.program(apply)
        loc=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(apply,b'atlas')
        fun(lib,'glUniform1i',None,[i,i])(loc,1)
        prepare=fun(self.api,'night_arc_prepare_atlas',i,[p,u,u,i,i])
        if ycbcr or variant=='rgb-light':
            render_domain=fun(self.api,'night_arc_render_atlas_domain',i,[p,i])
            def bake(ctx): return render_domain(ctx,1 if ycbcr else 2)
        else:
            bake=fun(self.api,'night_arc_render_atlas',i,[p])
        if float_nodes:
            prepare=fun(self.api,'night_arc_prepare_atlas_format',i,[p,u,u,i,i,u])
            prepared=prepare(self.ctx,*ids,side,height,0x8814)
        else:
            prepared=prepare(self.ctx,*ids,side,height)
        if not prepared: raise RuntimeError('Atlas wrap failed')
        self.atlas_textures=tuple(ids)
        if self.live_volume or (variant=='rgb-direct' and os.environ.get('NIGHT_ARC_FIXED_ATLAS')=='1'):
            target=0x806f  # GL_TEXTURE_3D
            volume=u()
            fun(lib,'glGenTextures',None,[i,C.POINTER(u)])(1,C.byref(volume))
            self.bind(target,volume.value)
            volume_side=int(os.environ.get('NIGHT_ARC_VOLUME_SIDE',n))
            if volume_side<n: raise ValueError('Volume smaller than LUT')
            vol_fmt=0x8814 if self.volume_rgba32f else 0x881A
            vol_filter=GL_NEAREST if self.volume_rgba32f else 0x2601
            if self.volume_rgba32f and hasattr(self.api,'night_arc_set_volume_rgba32f'):
                if not fun(self.api,'night_arc_set_volume_rgba32f',i,[p,i])(self.ctx,1):
                    raise RuntimeError('Cannot enable RGBA32F volume baking')
            fun(lib,'glTexStorage3D',None,[u,i,u,i,i,i])(target,1,vol_fmt,volume_side,volume_side,volume_side)
            for key in (GL_TEXTURE_MIN_FILTER,GL_TEXTURE_MAG_FILTER):
                param(target,key,vol_filter)
            volume_header=f'#define DIRECT_PAIRS\n#define VOLUME\n#define VOLUME_SIDE {volume_side}\n'
            if self.live_volume and os.environ.get("NIGHT_ARC_OUTPUT_PROFILE") == "sdr-bt2020":
                volume_header+='#define SOURCE_MATRIX\n'
                from frame_policy import FramePolicy
                self.frame_policy=FramePolicy()
                set_display=fun(self.api,'night_arc_target_display',i,[p,C.c_float,C.c_float,u,C.POINTER(C.c_float)])
                effective=(C.c_float*2)()
                set_style=fun(self.api,'night_arc_set_style',i,[p,C.c_char_p,C.c_float])
                set_gamut=fun(self.api,'nac_set_sdr_gamut',i,[p,C.c_char_p,C.c_char_p])
                set_lut=fun(self.api,'nac_set_display_lut',i,[p,C.c_char_p,C.c_size_t,i]) if hasattr(self.api,'nac_set_display_lut') else None
                set_uniform1i=fun(lib,'glUniform1i',None,[i,i])
                self.display_range=self.display_request=self.style=None
                self.gamut_request=(self.frame_policy.gamut_mode,self.frame_policy.wire_primaries)
                self.lut3d_applied=("",0,0,0)
                self._cached_cube_blob=(None,b"")
                def policy_stats():
                    policy=self.frame_policy
                    policy.refresh()
                    if set_lut is not None and policy.lut3d_spec != self.lut3d_applied:
                        cpath,cmtime,csize,trc_code=policy.lut3d_spec
                        raw_cube=b""
                        if cpath:
                            ckey=(cpath,cmtime,csize)
                            if self._cached_cube_blob[0]==ckey:
                                raw_cube=self._cached_cube_blob[1]
                            else:
                                try:
                                    raw_cube=open(cpath,"rb").read()
                                    self._cached_cube_blob=(ckey,raw_cube)
                                except OSError:
                                    raw_cube=b""
                        if raw_cube:
                            if not set_lut(self.ctx,raw_cube,len(raw_cube),trc_code):
                                set_lut(self.ctx,None,0,0)
                        else:
                            set_lut(self.ctx,None,0,0)
                        self.lut3d_applied=policy.lut3d_spec
                        self.scene_key=None
                    if self.source_record is not None and self.authored_enabled != policy.prefer_authored:
                        self.set_hdmi_source(self.source_record)
                    style=policy.source_style(self.source_fields,self.source_is_hdr10plus)
                    if self.style!=style:
                        curve,gamma=style
                        if not set_style(self.ctx,curve.encode('ascii'),float(gamma)):
                            raise ValueError('Invalid libplacebo tone mapping settings')
                        self.style=style
                        self.scene_key=None
                    gamut=(policy.gamut_mode,policy.wire_primaries)
                    if self.gamut_request!=gamut:
                        old_wire=self.gamut_request[1]
                        if not set_gamut(self.ctx,gamut[0].encode('ascii'),gamut[1].encode('ascii')):
                            raise ValueError('Invalid libplacebo SDR gamut settings')
                        self.gamut_request=gamut
                        self.scene_key=None
                        uniforms=getattr(self,'carrier_bt709_uniforms',None)
                        if uniforms:
                            bt709=1 if gamut[1]=='bt709' else 0
                            for program,location in uniforms:
                                self.program(program)
                                set_uniform1i(location,bt709)
                            self.restore()
                        if gamut[1]!=old_wire:
                            cb=getattr(self,'on_wire_primaries_change',None)
                            if cb is not None:
                                cb(gamut[1])
                    request=(*policy.display,policy.default_flags)
                    if self.display_request!=request:
                        if not set_display(self.ctx,*request,effective):
                            raise ValueError('Invalid screen calibration')
                        self.display_request=request
                        self.display_range=tuple(effective[j] if policy.default_flags & (1<<j)
                                                 else policy.display[j] for j in range(2))
                        policy.effective_display=self.display_range
                        self.scene_key=None
                self.policy_stats=policy_stats
            axes=os.environ.get('NIGHT_ARC_VOLUME_AXES','xyz')
            if axes not in ('xyz','zyx','yxz'): raise ValueError('Unknown LUT axis order')
            volume_program=compile_pass(volume_header+ATLAS_SHADER.replace(
                'sampleVolume(pos)',f'sampleVolume(pos.{axes})'))
            if self.native_metadata is not None:
                self.decode_source=self.make_unpack_compute(lib,fun,i,u)
                self.bind_unpack_image=fun(lib,'glBindImageTexture',None,[u,u,i,C.c_ubyte,i,u,u])
                self.dispatch_unpack=fun(lib,'glDispatchCompute',None,[u,u,u])
                self.unpack_barrier=fun(lib,'glMemoryBarrier',None,[u])
                cosited_default='1' if os.environ.get('NIGHT_ARC_PLAYBACK')=='1' else '0'
                cosited=os.environ.get('NAC_CHROMA_COSITED',cosited_default)=='1'
                # RGBA16F retains all ten source bits (plus 11-bit half-step odd chroma when cosited).
                normalized_reader=PAIR_READER.replace('uniform highp usampler2D pairs;',
                    'uniform highp sampler2D normalizedSource;')
                if cosited:
                    normalized_reader=normalized_reader[:normalized_reader.index('    uvec4 pair=')]+(
                        '    return texelFetch(normalizedSource,xy,0).rgb;\n}\n')
                else:
                    normalized_reader=normalized_reader[:normalized_reader.index('    uvec4 pair=')]+(
                        '    vec3 v=round(texelFetch(normalizedSource,xy,0).rgb*1023.)/1023.;\n'
                        +normalized_reader[normalized_reader.index('    return vec3'):])
                source_program=compile_pass(volume_header+ATLAS_SHADER.replace(PAIR_READER,normalized_reader).replace(
                    'sampleVolume(pos)',f'sampleVolume(pos.{axes})'))
                self.program(source_program)
                unit=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(source_program,b'volumeLut')
                fun(lib,'glUniform1i',None,[i,i])(unit,1)
            pair_cache=os.environ.get('NIGHT_ARC_PAIR_CACHE')=='1'
            cache_mode=os.environ.get('NIGHT_ARC_COLOR_CACHE','0')
            color_cache=cache_mode in ('1','wide','regional')
            if color_cache:
                cache_width,cache_height,point_count,cache_config={
                    '1':(64,64,8192,''),
                    'wide':(256,256,32768,'#define WIDE_CACHE\n'),
                    'regional':(512,544,135*1024,'#define REGIONAL_CACHE\n'),
                }[cache_mode]
                cache_tex,cache_fb=u(),u()
                fun(lib,'glGenTextures',None,[i,C.POINTER(u)])(1,C.byref(cache_tex))
                self.bind(GL_TEXTURE_2D,cache_tex.value)
                fun(lib,'glTexStorage2D',None,[u,i,u,i,i])(GL_TEXTURE_2D,1,0x8d70,cache_width,cache_height)
                for key in (GL_TEXTURE_MIN_FILTER,GL_TEXTURE_MAG_FILTER):
                    param(GL_TEXTURE_2D,key,GL_NEAREST)
                fun(lib,'glGenFramebuffers',None,[i,C.POINTER(u)])(1,C.byref(cache_fb))
                self.bindfb(GL_FRAMEBUFFER,cache_fb.value)
                fun(lib,'glFramebufferTexture2D',None,[u,u,u,u,i])(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,cache_tex.value,0)
                if fun(lib,'glCheckFramebufferStatus',u,[u])(GL_FRAMEBUFFER)!=GL_FRAMEBUFFER_COMPLETE:
                    raise RuntimeError('Color cache framebuffer unavailable')
                cache_vertex=shader(lib,GL_VERTEX_SHADER,CACHE_VERTEX.replace('precision highp float;',cache_config+'precision highp float;'))
                populate=compile_pass(volume_header+cache_config+'#define STORE_COLOR\n'+ATLAS_SHADER,cache_vertex)
                cached=compile_pass(volume_header+cache_config+'#define FIND_COLOR\n'+ATLAS_SHADER)
                for prog in (populate,cached):
                    self.program(prog)
                    for name,unit in ((b'volumeLut',1),(b'colors',2)):
                        loc=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(prog,name)
                        fun(lib,'glUniform1i',None,[i,i])(loc,unit)
                empty=(u*4)()
            if pair_cache:
                # Direct-pair mapping leaves the existing expansion surface idle.
                even_program=compile_pass(volume_header+'#define EVEN_ONLY\n'+ATLAS_SHADER)
                merge_program=compile_pass(volume_header+'#define MERGE_PAIRS\n'+ATLAS_SHADER)
                for prog in (even_program,merge_program):
                    self.program(prog)
                    for name,unit in ((b'volumeLut',1),(b'evenPixels',2)):
                        loc=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(prog,name)
                        fun(lib,'glUniform1i',None,[i,i])(loc,unit)
            self.fused_input=False
            if os.environ.get('NIGHT_ARC_FUSED_TRIAL')=='1':
                packed_reader=PAIR_READER.replace("uniform highp usampler2D pairs;",
                    AMLY+"\nuniform highp sampler2D packedFrame;").replace(
                    "texelFetch(pairs,ivec2(xy.x/2,xy.y),0)",
                    "amly422Pair(packedFrame,ivec2(xy.x/2,xy.y))")
                self.fused_stats=compile_pass(source.replace(PAIR_READER,packed_reader))
                fused_program=compile_pass(volume_header+
                    ATLAS_SHADER.replace(PAIR_READER,packed_reader))
                self.program(fused_program)
                loc=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(fused_program,b'volumeLut')
                fun(lib,'glUniform1i',None,[i,i])(loc,1)
            self.program(volume_program)
            loc=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(volume_program,b'volumeLut')
            fun(lib,'glUniform1i',None,[i,i])(loc,1)
            selected=os.environ.get('NIGHT_ARC_PATCH_CELLS','')
            patch=None
            if selected and selected!='train':
                patch=self.make_patch(compile_pass,tuple(map(int,selected.split(','))))
            copy_mode=os.environ.get('NIGHT_ARC_VOLUME_COPY','slices')
            direct_store=(copy_mode=='direct-queued' or os.environ.get('NIGHT_ARC_PROBE_DIRECT_VOLUME')=='1')
            if direct_store:
                if (copy_mode not in ('compute','compute-queued','direct-queued') or axes!='xyz' or n not in (81,97) or patch or
                        not self.live_volume or volume_side!=n):
                    raise ValueError('Direct volume probe requires the standard 81³/97³ layout')
                entry='night_arc_render_volume' if hasattr(self.api,'night_arc_render_volume') else 'night_arc_probe_render_volume'
                bake=fun(self.api,entry,i,[p])
            flat_lookup=copy_mode=='flat-lookup'
            compute_copy=copy_mode in ('compute','compute-queued','direct-queued')
            profile_copy=os.environ.get('NIGHT_ARC_PROFILE_VOLUME')=='1'
            if compute_copy and patch: raise ValueError('Compute-copy trial requires the standard volume')
            if compute_copy:
                bind_image=fun(lib,'glBindImageTexture',None,[u,u,i,C.c_ubyte,i,u,u])
                barrier=fun(lib,'glMemoryBarrier',None,[u])
            if compute_copy and not direct_store:
                group=(8,8,1) if os.environ.get('NIGHT_ARC_COPY_GROUP')=='plane' else (4,4,4)
                dispatch_size=tuple((n+size-1)//size for size in group)
                layout=f"layout(local_size_x={group[0]},local_size_y={group[1]},local_size_z={group[2]}) in;"
                cs=shader(lib,0x91b9,"#version 310 es\n"+layout+"""
uniform highp sampler2D nodes;
layout(rgba16f,binding=0) writeonly uniform highp image3D dst;
void main(){
    ivec3 p=ivec3(gl_GlobalInvocationID);
    int n=LUT_GRID;
    if(any(greaterThanEqual(p,ivec3(n)))) return;
    int tiles=textureSize(nodes,0).x/n;
    ivec2 xy=p.xy+n*ivec2(p.z%tiles,p.z/tiles);
    imageStore(dst,p,texelFetch(nodes,xy,0));
}""".replace("LUT_GRID",str(n)).replace('imageStore(dst,p,',f'imageStore(dst,p.{axes},'))
                cp=fun(lib,'glCreateProgram',u,[])()
                fun(lib,'glAttachShader',None,[u,u])(cp,cs)
                fun(lib,'glLinkProgram',None,[u])(cp)
                linked=i()
                fun(lib,'glGetProgramiv',None,[u,u,C.POINTER(i)])(cp,GL_LINK_STATUS,C.byref(linked))
                if not linked.value: raise RuntimeError('Volume copy program link failed')
                dispatch=fun(lib,'glDispatchCompute',None,[u,u,u])
            copy=fun(lib,'glCopyTexSubImage3D',None,[u,i,i,i,i,i,i,i,i])
            discard=os.environ.get('NIGHT_ARC_DISCARD_TARGET')=='1'
            if discard:
                invalidate=fun(lib,'glInvalidateFramebuffer',None,[u,i,C.POINTER(u)])
                color=(u*1)(GL_COLOR_ATTACHMENT0)
            def freeze():
                if profile_copy: started=time.monotonic_ns()
                self.stage_mark('bake_start')
                if direct_store:
                    bind_image(0,volume.value,0,1,0,0x88b9,vol_fmt)
                if not bake(self.ctx): raise RuntimeError('Fixed atlas bake failed')
                self.stage_mark('bake_return')
                if profile_copy:
                    self.finish()
                    baked=time.monotonic_ns()
                if direct_store:
                    barrier(0x8|0x20)
                elif compute_copy:
                    self.program(cp)
                    self.active(0x84c0)
                    self.bind(GL_TEXTURE_2D,ids[1])
                    bind_image(0,volume.value,0,1,0,0x88b9,0x881A)
                    dispatch(*dispatch_size)
                    barrier(0x8|0x20)
                else:
                    self.bindfb(GL_FRAMEBUFFER,atlas_fb.value)
                    fun(lib,'glFramebufferTexture2D',None,[u,u,u,u,i])(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,ids[1],0)
                    self.active(0x84c1)
                    self.bind(target,volume.value)
                    for z in range(n):
                        copy(target,0,0,0,z,(z%tiles)*n,(z//tiles)*n,n,n)
                self.active(0x84c0)
                if copy_mode not in ('compute-queued','direct-queued') or profile_copy: self.finish()
                self.stage_mark('volume_ready')
                if profile_copy:
                    self.rebuild_stage_ms=((baked-started)/1e6,(time.monotonic_ns()-baked)/1e6)
                if self.error(): raise RuntimeError('Fixed atlas copy failed')
                if patch:
                    if os.environ.get('NIGHT_ARC_PACK_PATCH')=='1':
                        self.bind(target,patch[3])
                        for z in range(n):
                            copy(target,0,0,0,z,(z%tiles)*n,(z//tiles)*n,n,n)
                    patch[1]()
            def lookup(volume_mode):
                if getattr(self,'pair_writer',None):
                    self.pair_writer(volume.value)
                    return
                self.bindfb(GL_FRAMEBUFFER,self.fb[1])
                if discard: invalidate(GL_FRAMEBUFFER,1,color)
                self.viewport(0,0,FRAME_W,H)
                program=patch[0] if volume_mode==2 else volume_program if volume_mode else apply
                self.program(source_program if self.source_ready else fused_program if self.fused_input else program)
                if volume_mode==2:
                    self.active(0x84c2)
                    self.bind(target,patch[2])
                    self.active(0x84c3)
                    self.bind(target,patch[3])
                self.active(0x84c1)
                self.bind(target if volume_mode else GL_TEXTURE_2D,volume.value if volume_mode else ids[1])
                self.active(0x84c0)
                self.bind(GL_TEXTURE_2D,self.tex[0] if self.source_ready else self.input_tex if self.fused_input else self.raw_tex)
                self.disable(0x0c11)
                if color_cache:
                    self.bindfb(GL_FRAMEBUFFER,cache_fb.value)
                    self.viewport(0,0,cache_width,cache_height)
                    self.clear_pair(0x1800,0,empty)
                    self.program(populate)
                    self.draw(0,0,point_count)
                    self.bindfb(GL_FRAMEBUFFER,self.fb[1])
                    self.viewport(0,0,FRAME_W,H)
                    self.program(cached)
                    self.active(0x84c2)
                    self.bind(GL_TEXTURE_2D,cache_tex.value)
                    self.active(0x84c0)
                if pair_cache:
                    self.bindfb(GL_FRAMEBUFFER,self.fb[0])
                    self.viewport(0,0,PAIRS,H)
                    self.program(even_program)
                    self.draw(4,0,3)
                    self.bindfb(GL_FRAMEBUFFER,self.fb[1])
                    self.viewport(0,0,FRAME_W,H)
                    self.program(merge_program)
                    self.active(0x84c2)
                    self.bind(GL_TEXTURE_2D,self.tex[0])
                    self.active(0x84c0)
                self.draw(4,0,3)
            self.fixed_lookup,self.freeze=lookup,freeze
            if compute_copy and os.environ.get('NIGHT_ARC_VERIFY_COPY')=='1':
                def verify_volume():
                    self.bindfb(GL_FRAMEBUFFER,atlas_fb.value)
                    attach=fun(lib,'glFramebufferTexture2D',None,[u,u,u,u,i])
                    layer=fun(lib,'glFramebufferTextureLayer',None,[u,u,u,i,i])
                    attach(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,ids[1],0)
                    image=(C.c_float*(side*side*4))()
                    self.read(0,0,side,side,0x1908,0x1406,image)
                    tile=(C.c_float*(n*n*4))()
                    row_bytes=n*4*C.sizeof(C.c_float)
                    for z in range(n):
                        layer(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,volume.value,0,z)
                        self.read(0,0,n,n,0x1908,0x1406,tile)
                        for y in range(n):
                            src=((z//tiles*n+y)*side+z%tiles*n)*16
                            if C.string_at(C.addressof(image)+src,row_bytes)!=C.string_at(C.addressof(tile)+y*row_bytes,row_bytes):
                                raise RuntimeError(f'Volume copy mismatch: layer {z}, row {y}')
                    attach(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,ids[1],0)
                    if self.error(): raise RuntimeError('Cannot verify volume readback')
                    self.restore()
                    print('verified_volume_nodes',n**3,flush=True)
                self.verify_volume=verify_volume
            self.scene_key=None
        if variant in hybrids:
            hybrid=fun(self.api,'night_arc_hybrid',i,[p,i,i])
        def accelerated():
            if self.live_volume:
                if getattr(self,'rpu_frame_active',False):
                    key=self.rpu_scene_key
                else:
                    peak,mean=C.c_float(),C.c_float()
                    self.peak(self.ctx,C.byref(peak),C.byref(mean))
                    key=tuple(self.native_metadata) if self.native_metadata is not None else (peak.value,mean.value)
                self.table_rebuilt=key!=self.scene_key
                if self.table_rebuilt:
                    if flat_lookup:
                        if not bake(self.ctx): raise RuntimeError('Atlas bake failed')
                    else:
                        freeze()
                    self.scene_key=key
                lookup(0 if flat_lookup else 1)
                return
            if not bake(self.ctx): raise RuntimeError('Atlas bake failed')
            if variant in hybrids:
                if not hybrid(self.ctx,tiles,hybrids[variant]): raise RuntimeError('Hybrid shader failed')
                return
            self.bindfb(GL_FRAMEBUFFER,self.fb[1])
            self.viewport(0,0,FRAME_W,H)
            self.program(apply)
            self.active(0x84c1)
            self.bind(GL_TEXTURE_2D,ids[1])
            self.active(0x84c0)
            self.bind(GL_TEXTURE_2D,self.raw_tex if self.direct_pairs else self.tex[0])
            self.disable(0x0c11)
            self.draw(4,0,3)
        self.atlas_apply=accelerated
        self.restore()

    def make_patch(self,compile_pass,cells):
        i,u,p=C.c_int,C.c_uint,C.c_void_p
        lib=self.lib
        if len(set(cells))!=16 or not all(0<=v<512 for v in cells):
            raise ValueError('Invalid patch selection')
        # 16 disjoint RGB blocks, each refined from 10 to 26 intervals per axis.
        side,count=27,len(cells)
        w,h=side*side,side*count
        ids=(u*4)()
        fun(lib,'glGenTextures',None,[i,C.POINTER(u)])(4,ids)
        nodes,baked,index_tex,volume=ids
        param=fun(lib,'glTexParameteri',None,[u,u,i])
        def filters(target,mode):
            for key in (GL_TEXTURE_MIN_FILTER,GL_TEXTURE_MAG_FILTER): param(target,key,mode)
        self.active(0x84c0)
        for tex,fmt in ((nodes,0x8814),(baked,0x881A)):
            self.bind(GL_TEXTURE_2D,tex)
            fun(lib,'glTexStorage2D',None,[u,i,u,i,i])(GL_TEXTURE_2D,1,fmt,w,h)
            filters(GL_TEXTURE_2D,GL_NEAREST)
        target=0x806f
        storage=fun(lib,'glTexStorage3D',None,[u,i,u,i,i,i])
        self.bind(target,index_tex)
        storage(target,1,0x8232,8,8,8)
        filters(target,GL_NEAREST)
        indices=(C.c_ubyte*512)()
        for j,cell in enumerate(cells): indices[cell]=j+1
        fun(lib,'glTexSubImage3D',None,[u,i,i,i,i,i,i,i,u,u,p])(target,0,0,0,0,8,8,8,0x8d94,0x1401,indices)
        self.bind(target,volume)
        combined=os.environ.get('NIGHT_ARC_PACK_PATCH')=='1'
        depth_offset=81 if combined else 0
        storage(target,1,0x881A,81,81,54+depth_offset)
        filters(target,0x2601)
        fb=u()
        fun(lib,'glGenFramebuffers',None,[i,C.POINTER(u)])(1,C.byref(fb))
        attach=fun(lib,'glFramebufferTexture2D',None,[u,u,u,u,i])
        self.bindfb(GL_FRAMEBUFFER,fb.value)
        attach(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,nodes,0)
        identity=compile_pass('const int ids[16]=int[16]('+','.join(map(str,cells))+''');
out vec4 c; void main(){
    ivec2 xy=ivec2(gl_FragCoord.xy); int cell=ids[xy.y/27];
    vec3 base=vec3(cell%8,(cell/8)%8,cell/64);
    c=vec4((base+vec3(xy.x%27,xy.y%27,xy.x/27)/26.)/8.,1.);
}''')
        self.program(identity)
        self.viewport(0,0,w,h)
        self.draw(4,0,3)
        program=compile_pass(('#define PACK_PATCH\n' if combined else '')+
                             '#define DIRECT_PAIRS\n#define VOLUME\n#define PATCH\n'+ATLAS_SHADER)
        self.program(program)
        for unit,name in enumerate((b'volumeLut',b'cellIndex',b'fineLut'),1):
            loc=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(program,name)
            fun(lib,'glUniform1i',None,[i,i])(loc,unit)
        render=fun(self.api,'night_arc_bake_patch',i,[p,u,u,i,i])
        def refresh():
            if not render(self.ctx,nodes,baked,w,h): raise RuntimeError('Patch bake failed')
            self.bindfb(GL_FRAMEBUFFER,fb.value)
            attach(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,baked,0)
            self.active(0x84c3)
            self.bind(target,volume)
            copy=fun(lib,'glCopyTexSubImage3D',None,[u,i,i,i,i,i,i,i,i])
            for j in range(count):
                for z in range(side):
                    copy(target,0,(j%3)*side,(j//3%3)*side,depth_offset+(j//9)*side+z,z*side,j*side,side,side)
            self.active(0x84c0)
            self.finish()
            if self.error(): raise RuntimeError('Patch refresh failed')
        return program,refresh,index_tex,volume

    def atlas_probe(self):
        i,u=C.c_int,C.c_uint
        lib=self.lib
        if self.atlas_apply is None:
            self.make_atlas()
        # Fill neutral, dark, saturated and mixed RGB stripes in legal-range 422.
        import random
        seed=int(os.environ.get('NIGHT_ARC_ATLAS_SEED','117'))
        rng=random.Random(seed)
        colors=[(k,k,k) for k in (0,.005,.01,.025,.05,.1,.25,.5,.75,.9,1)]
        colors += [(r,g,b) for r in (0,.25,.75,1) for g in (0,.25,.75,1) for b in (0,.25,.75,1)]
        colors += [tuple(rng.random()*.8 for _ in range(3)) for _ in range(120)]
        if seed!=117:
            # Additional holdout close to primary edges and near black.
            for j in range(240):
                rgb=[rng.random() for _ in range(3)]
                rgb[j%3]*=.02
                if j%4==0: rgb=[v*.08 for v in rgb]
                colors.append(tuple(rgb))
        width=PAIRS//len(colors)
        if seed==281117:
            # Independent set, including fresh neutral and near-primary anchors.
            for j in range(75):
                peak=rng.random()
                colors[j]=(peak,)*3 if j<11 else tuple(peak*rng.choice((.003,.02,.9,1.)) for _ in range(3))
        checker=os.environ.get('NIGHT_ARC_ATLAS_LAYOUT')=='interleaved'
        def stripes(gain):
            self.restore()
            if checker:
                import struct
                palette=[]
                for r,g,b in colors:
                    y=.2627*r+.678*g+.0593*b
                    yc=round(64+876*y*gain)
                    palette.append(struct.pack('<4H',yc,round(512+896*(b-y)*gain/1.8814),yc,round(512+896*(r-y)*gain/1.4746)))
                rows=[]
                for row in range(8):
                    rows.append(b''.join(palette[((x+row*31)*137)%len(colors)] for x in range(PAIRS)))
                pixels=b''.join(rows)*(H//8)
                self.bind(GL_TEXTURE_2D,self.raw_tex)
                fun(lib,'glTexSubImage2D',None,[u,i,i,i,i,i,u,u,C.c_void_p])(GL_TEXTURE_2D,0,0,0,PAIRS,H,0x8d99,0x1403,C.c_char_p(pixels))
                self.finish()
                if self.error(): raise RuntimeError('Interleaved pair upload failed')
                return
            fun(lib,'glEnable',None,[u])(0x0c11)
            for j,(r,g,b) in enumerate(colors):
                y=.2627*r+.678*g+.0593*b
                codes=[round(64+876*y*gain),round(512+896*(b-y)*gain/1.8814),round(512+896*(r-y)*gain/1.4746)]
                fun(lib,'glScissor',None,[i,i,i,i])(j*width,0,PAIRS-j*width if j==len(colors)-1 else width,H)
                self.clear_pair(0x1800,0,(u*4)(codes[0],codes[1],codes[0],codes[2]))
            self.disable(0x0c11)
            self.finish()
        def samples():
            self.bindfb(GL_FRAMEBUFFER,self.fb[1])
            row=(C.c_float*(FRAME_W*4))()
            self.read(0,H//2,FRAME_W,1,0x1908,0x1406,row)
            if checker:
                inverse=pow(137,-1,len(colors))
                return [tuple(row[8*((j*inverse)%len(colors))+c] for c in range(3)) for j in range(len(colors))]
            return [tuple(row[(2*j+1)*width*4+c] for c in range(3)) for j in range(len(colors))]
        errors=[]
        quantized=[]
        worst={}
        knot_test=os.environ.get('NIGHT_ARC_EXACT_KNOTS')=='1'
        if knot_test and checker:
            raise ValueError('Exact-knot readback expects stripe layout')
        knot_errors=[[],[]]
        fixed=hasattr(self,'fixed_lookup')
        hits=[0,0]
        tails=[0,0]
        selection=os.environ.get('NIGHT_ARC_PATCH_CELLS','')
        lookup_modes=(1,2) if selection else (0,1)
        recovered=lost=0
        scores=[0]*512
        comparisons=0
        for gain in (.45,.75,1.):
            stripes(gain)
            self.expand_pairs(4,0,3)
            self.analyze()
            self.map()
            ref=samples()
            if fixed:
                self.freeze()
                comparisons+=len(ref)
                baseline_errors=[]
                for mode in ((0,) if selection=='train' else (0,1)):
                    self.fixed_lookup(lookup_modes[mode])
                    for j,(actual,expected) in enumerate(zip(samples(),ref)):
                        err=max(abs(round(1023*max(0,min(1,x)))-round(1023*max(0,min(1,y)))) for x,y in zip(actual,expected))
                        hits[mode]+=err<=1
                        tails[mode]+=err>5
                        if mode==0:
                            baseline_errors.append(err)
                        else:
                            recovered+=baseline_errors[j]>1 and err<=1
                            lost+=baseline_errors[j]<=1 and err>1
                        if selection=='train' and mode==0 and err>1:
                            axes=[min(7,int(v*gain*8)) for v in colors[j]]
                            scores[axes[0]+8*axes[1]+64*axes[2]]+=1+min(err,12)/12
                continue
            if knot_test:
                self.bindfb(GL_FRAMEBUFFER,self.fb[0])
                source=(C.c_float*(FRAME_W*4))()
                self.read(0,H//2,FRAME_W,1,0x1908,0x1406,source)
                pixels=[tuple(source[(2*j+1)*width*4+c] for c in range(3)) for j in range(len(colors))]
                self.exact_knots(pixels,ref,knot_errors)
                continue
            if self.direct_pairs:
                previous=bytes(self.grid)
                self.analyze(True)
                if bytes(self.grid)!=previous:
                    raise RuntimeError('Direct PQ statistics differ from expansion')
            self.atlas_apply()
            approx=samples()
            for j,(x,y) in enumerate(zip(ref,approx)):
                error=max(abs(a-b) for a,b in zip(x,y))*1023
                errors.append(error)
                quantized.append(max(abs(round(max(0,min(1,a))*1023)-round(max(0,min(1,b))*1023)) for a,b in zip(x,y)))
                if error>worst.get('error',-1):
                    worst=dict(error=error,source_rgb=[gain*v for v in colors[j]],reference=x,atlas=y)
        if fixed:
            if selection=='train':
                assert seed==4327 and not checker
                print('patch_cells',','.join(map(str,sorted(range(512),key=lambda j:-scores[j])[:16])),flush=True)
                self.restore()
                return
            timings=[[],[]]
            for k in range(361):
                self.restore()
                fun(lib,'glEnable',None,[u])(0x0c11)
                fun(lib,'glScissor',None,[i,i,i,i])(0,0,PAIRS//32 if checker else PAIRS//3,H)
                code=400+(k*37)%420
                self.clear_pair(0x1800,0,(u*4)(code,512,code,512))
                self.disable(0x0c11)
                self.finish()
                for mode in (k%2,1-k%2):
                    start=time.monotonic_ns()
                    self.fixed_lookup(lookup_modes[mode])
                    self.finish()
                    if k: timings[mode].append((time.monotonic_ns()-start)/1e6)
            if self.error(): raise RuntimeError('Fixed lookup failed')
            if selection:
                print('patch_changes',json.dumps(dict(recovered=recovered,lost=lost)),flush=True)
            for mode,t in enumerate(timings):
                print('fixed_lookup',json.dumps(dict(volume=bool(selection or mode),patched=bool(selection and mode),seed=seed,checker=checker,hits=hits[mode],above_five=tails[mode],samples=comparisons,frames=len(t),median=statistics.median(t),p95=sorted(t)[341],maximum=max(t),over60=sum(v>1000/60 for v in t))),flush=True)
            self.restore()
            return
        if knot_test:
            rgb_domain='decoded_rgb32f' if os.environ.get('NIGHT_ARC_FLOAT_NODES')=='1' else 'decoded_rgb16f'
            for domain,values in zip(('ycbcr',rgb_domain),knot_errors):
                print('exact_knots',domain,json.dumps(dict(samples=len(values),within_one=sum(v<=1 for v in values),worst=max(values))),flush=True)
            self.restore()
            return
        print('atlas_peak_channel_error_10bit',json.dumps(dict(grid=self.atlas_size,seed=seed,samples=len(errors),median=statistics.median(errors),p95=sorted(errors)[int(.95*len(errors))],worst=worst,exact=quantized.count(0),within_one=sum(e<=1 for e in quantized),two=quantized.count(2),three_to_five=sum(3<=e<=5 for e in quantized),above_five=sum(e>5 for e in quantized))),flush=True)
        for name,mapper in [('full',self.map),('atlas',self.atlas_apply)]:
            if os.environ.get('NIGHT_ARC_ATLAS_TRIAL') and name=='full': continue
            elapsed=[]
            for k in range(361):
                # Vary one broad stripe to change the scene statistics each frame.
                self.restore()
                fun(lib,'glEnable',None,[u])(0x0c11)
                fun(lib,'glScissor',None,[i,i,i,i])(0,0,PAIRS//32 if checker else PAIRS//3,H)
                code=400+(k*37)%420
                self.clear_pair(0x1800,0,(u*4)(code,512,code,512))
                self.disable(0x0c11)
                self.finish()
                start=time.monotonic_ns()
                direct=(name=='atlas' and self.direct_pairs)
                if not direct: self.expand_pairs(4,0,3)
                self.analyze(direct)
                mapper()
                self.finish()
                if k: elapsed.append((time.monotonic_ns()-start)/1e6)
            if self.error(): raise RuntimeError('GL error in atlas comparison')
            print('color_stripes_ms',name,json.dumps(dict(frames=len(elapsed),median=statistics.median(elapsed),p95=sorted(elapsed)[341],maximum=max(elapsed),over_24hz=sum(t>1000/24 for t in elapsed))),flush=True)
        self.restore()

    def exact_knots(self,pixels,reference,errors):
        # Sample the native mapping at each input itself, removing LUT interpolation.
        i,u,p=C.c_int,C.c_uint,C.c_void_p
        lib=self.lib
        render=fun(self.api,'night_arc_render_atlas_domain',i,[p,i])
        fbo=u()
        fun(lib,'glGenFramebuffers',None,[i,C.POINTER(u)])(1,C.byref(fbo))
        try:
            for index,domain in enumerate((1,0)):
                data=[]
                for pixel in pixels:
                    rgb=pixel
                    if domain==0:
                        y,cb,cr=((v*1023-offset)/span for v,offset,span in zip(pixel,(64,512,512),(876,896,896)))
                        r,b=y+1.4746*cr,y+1.8814*cb
                        rgb=tuple(max(0,min(1,v)) for v in (r,(y-.2627*r-.0593*b)/.678,b))
                    data.extend((*rgb,1.))
                self.active(0x84c0)
                self.bind(GL_TEXTURE_2D,self.atlas_textures[0])
                row=(C.c_float*len(data))(*data)
                fun(lib,'glTexSubImage2D',None,[u,i,i,i,i,i,u,u,p])(GL_TEXTURE_2D,0,0,0,len(pixels),1,0x1908,0x1406,row)
                if not render(self.ctx,domain): raise RuntimeError('Exact-knot render failed')
                self.bindfb(GL_FRAMEBUFFER,fbo)
                fun(lib,'glFramebufferTexture2D',None,[u,u,u,u,i])(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,self.atlas_textures[1],0)
                self.read(0,0,len(pixels),1,0x1908,0x1406,row)
                for j,ref in enumerate(reference):
                    errors[index].append(max(abs(round(1023*row[4*j+c])-round(1023*ref[c])) for c in range(3)))
                if self.error(): raise RuntimeError('Exact-knot readback failed')
        finally:
            fun(lib,'glDeleteFramebuffers',None,[i,C.POINTER(u)])(1,C.byref(fbo))

    def restore(self):
        self.active(0x84c0)
        self.disable(0x0c11)  # GL_SCISSOR_TEST
        self.disable(0x0be2)  # GL_BLEND
        self.bind(GL_TEXTURE_2D,self.input_tex)
        self.program(self.raw_program)
        self.bindfb(GL_FRAMEBUFFER,self.raw_fb)
        self.viewport(0,0,PAIRS,H)

    def set_hdmi_source(self,record):
        policy=self.frame_policy
        authored_enabled=policy is None or policy.prefer_authored
        if record==self.source_record and self.authored_enabled==authored_enabled: return
        from hdmi_source import decode,distribution,valid_vsif
        self.source_is_hdr10plus=valid_vsif(record[36:68])
        fields=decode(record)
        if policy is not None:
            fields=policy.source_metadata(fields)
        self.authored_enabled=authored_enabled
        hist=distribution(record)
        if fields==self.source_fields and hist==self.source_histogram:
            self.source_record=record
            return
        levels,avi,anchors,values=fields
        floats=C.POINTER(C.c_float)
        rows=(C.c_float*12)()
        configure=fun(self.api,'night_arc_set_source',C.c_int,
                      [C.c_void_p,C.c_int,C.c_int,C.c_int,floats,floats])
        if not configure(self.ctx,levels,avi,anchors,(C.c_float*25)(*values),rows):
            raise ValueError('Unsupported captured YCbCr colorimetry')
        if any(hist):
            fun(self.api,'nac_set_hdr10plus_distribution',None,[C.c_void_p,C.c_float,C.c_float])(self.ctx,*hist)
        if self.source_record is None or self.source_record[:2]!=record[:2]:
            uniform=fun(self.lib,'glUniform4fv',None,[C.c_int,C.c_int,floats])
            for program,location in self.matrix_uniforms:
                self.program(program)
                uniform(location,3,rows)
            self.restore()
        self.source_record=record
        self.source_fields=fields
        self.source_histogram=hist
        self.scene_key=None

    def queue_frame_stats(self):
        if self.peak_pending or not self.source_ready:
            raise RuntimeError('Expected a new private input frame for native statistics')
        self.policy_stats()
        if not self.submit_peak(self.ctx):
            raise RuntimeError('Could not queue libplacebo frame statistics')
        self.peak_pending=True

    def finish_frame_stats(self):
        if not self.peak_pending:
            return
        if not self.read_peak(self.ctx,self.native_metadata):
            raise RuntimeError('Could not read queued libplacebo frame statistics')
        self.peak_pending=False

    def analyze(self,direct=False):
        if getattr(self,'rpu_frame_active',False):
            if self.peak_pending:
                self.finish_frame_stats()
            if self.frame_policy is not None:
                self.policy_stats()
            return
        if self.native_metadata is not None:
            if not direct or getattr(self,'fused_input',False):
                raise RuntimeError('Native HDR detection requires the decoded 4:2:2 pair texture')
            if self.peak_pending:
                self.finish_frame_stats()
                return
            if self.frame_policy is not None:
                self.policy_stats()
            if not self.source_ready:
                self.active(0x84c0)
                self.expand_pairs(4,0,3)
            if not self.detect_native(self.ctx,self.native_metadata):
                raise RuntimeError('libplacebo produced no scene metadata for the capture frame')
            return
        if self.frame_policy is not None and direct:
            self.policy_stats()
        self.active(0x84c0)
        fused=direct and getattr(self,'fused_input',False)
        self.bind(GL_TEXTURE_2D,self.input_tex if fused else self.raw_tex if direct else self.tex[0])
        self.bindfb(GL_FRAMEBUFFER,self.stat_fb.value)
        self.viewport(0,0,96,54)
        self.program(self.fused_stats if fused else self.direct_stats if direct else self.stats_prog)
        self.disable(0x0bd0)  # Dithering would corrupt the packed PQ codes.
        self.draw(4,0,3)
        self.read(0,0,96,54,0x1908,0x1401,self.grid)
        self.measure(self.ctx,self.grid,96,54,None,None)

    def map(self):
        if not self.render(self.ctx) or self.error(): raise RuntimeError('Render or peak detection failed')

    def expand_pairs(self,*args):
        self.bindfb(GL_FRAMEBUFFER,self.fb[0])
        self.viewport(0,0,FRAME_W,H)
        self.program(self.expand)
        self.bind(GL_TEXTURE_2D,self.raw_tex)
        self.draw(*args)

    def make_unpack_compute(self,lib,fun,i,u):
        variant=os.environ.get('NIGHT_ARC_PROBE_UNPACK','compute')
        reader=AMLY_TWO_FETCH
        if variant=='packed':
            reader=('highp uint logicalWord(highp vec4 texel){return packUnorm4x8(texel);}\n'
                    +reader[reader.index('highp uvec4 amly422Pair'):])
        layout='layout(local_size_x=16,local_size_y=8) in;\n'
        cosited_default='1' if os.environ.get('NIGHT_ARC_PLAYBACK')=='1' else '0'
        cosited=os.environ.get('NAC_CHROMA_COSITED',cosited_default)=='1'
        if cosited:
            body="""
uniform highp sampler2D carrier;
layout(rgba16f,binding=0) writeonly uniform highp image2D decoded;
void main(){
    ivec2 k=ivec2(gl_GlobalInvocationID.xy);
    int maxPair=max(0,(textureSize(carrier,0).x*4)/5-1);
    uvec4 c0=amly422Pair(carrier,k);
    uvec4 c1=amly422Pair(carrier,ivec2(min(k.x+1,maxPair),k.y));
    vec4 v0=vec4(c0)/1023.;
    vec2 midChroma=vec2(c0.yw+c1.yw)*(0.5/1023.);
    imageStore(decoded,ivec2(2*k.x,k.y),vec4(v0.x,v0.yw,1.));
    imageStore(decoded,ivec2(2*k.x+1,k.y),vec4(v0.z,midChroma,1.));
}"""
        else:
            body="""
uniform highp sampler2D carrier;
layout(rgba16f,binding=0) writeonly uniform highp image2D decoded;
void storePair(ivec2 k,uvec4 code){
    vec4 v=vec4(code)/1023.;
    imageStore(decoded,ivec2(2*k.x,k.y),vec4(v.xyw,1.));
    imageStore(decoded,ivec2(2*k.x+1,k.y),vec4(v.zyw,1.));
}"""
            body+="void main(){ivec2 k=ivec2(gl_GlobalInvocationID.xy); storePair(k,amly422Pair(carrier,k));}"
        unpack_shader=shader(lib,0x91b9,"#version 310 es\nprecision highp float; precision highp int;\n"+reader+layout+body)
        program=fun(lib,'glCreateProgram',u,[])()
        fun(lib,'glAttachShader',None,[u,u])(program,unpack_shader)
        fun(lib,'glLinkProgram',None,[u])(program)
        fun(lib,'glDeleteShader',None,[u])(unpack_shader)
        status=i()
        fun(lib,'glGetProgramiv',None,[u,u,C.POINTER(i)])(program,GL_LINK_STATUS,C.byref(status))
        if not status.value:
            fun(lib,'glDeleteProgram',None,[u])(program)
            raise RuntimeError('4:2:2 compute unpack link failed')
        return program

    def prime_unpack(self):
        # Exercise the packed RGBA8 sampler and RGBA16F image specialization
        # before the first capture slot arrives. One group reads 20x8 words.
        i,u=C.c_int,C.c_uint
        texture=u()
        fun(self.lib,'glGenTextures',None,[i,C.POINTER(u)])(1,C.byref(texture))
        try:
            self.active(0x84c0)
            self.bind(GL_TEXTURE_2D,texture.value)
            pixels=(C.c_ubyte*(20*8*4))()
            fun(self.lib,'glTexImage2D',None,[u,i,i,i,i,i,u,u,C.c_void_p])(
                GL_TEXTURE_2D,0,0x8058,20,8,0,0x1908,0x1401,pixels)
            param=fun(self.lib,'glTexParameteri',None,[u,u,i])
            for key in (GL_TEXTURE_MIN_FILTER,GL_TEXTURE_MAG_FILTER):
                param(GL_TEXTURE_2D,key,GL_NEAREST)
            self.program(self.decode_source)
            self.bind_unpack_image(0,self.tex[0],0,0,0,0x88b9,0x881a)
            self.dispatch_unpack(1,1,1)
            self.unpack_barrier(0x8|0x20|0x400)
            self.finish()
            if self.error(): raise RuntimeError('Packed input preflight failed')
        finally:
            fun(self.lib,'glDeleteTextures',None,[i,C.POINTER(u)])(1,C.byref(texture))
            self.restore()

    def unpack_source(self):
        # Materialize the full-resolution normalized source once. Both the
        # original lib detector and the LUT consume this private GPU texture.
        self.active(0x84c0)
        self.bind(GL_TEXTURE_2D,self.input_tex)
        self.program(self.decode_source)
        self.disable(0x0bd0)
        self.bind_unpack_image(0,self.tex[0],0,0,0,0x88b9,0x881a)
        self.dispatch_unpack(PAIRS//16,H//8,1)
        self.unpack_barrier(0x8|0x20|0x400)  # texture fetch, image access, framebuffer
        self.source_ready=True
        self.restore()

    def stage_mark(self,name):
        stamps=getattr(self,'stage_stamps',None)
        if stamps is not None:
            stamps[name]=time.monotonic_ns()
            if self.trace_first_map:
                print("first_live_map",name,stamps[name],file=sys.stderr,flush=True)

    def map_pairs(self,*args,input_done=None):
        direct=os.environ.get('NIGHT_ARC_MAP_MODE')=='atlas' and self.direct_pairs
        if not direct: self.expand_pairs(*args)
        self.analyze(direct)
        self.stage_mark('statistics_ready')
        if input_done is not None: input_done()
        self.map_selected()
        self.source_ready=False
        self.restore()

    def map_selected(self):
        if os.environ.get('NIGHT_ARC_MAP_MODE') == 'atlas':
            self.atlas_apply()
        else:
            self.map()

    def observe(self):
        peak,mean=C.c_float(),C.c_float()
        detected=self.peak(self.ctx,C.byref(peak),C.byref(mean))
        self.bindfb(GL_FRAMEBUFFER,self.fb[1])
        # Read floating-point PQ output outside the timed fence.
        color=(C.c_float*4)()
        self.read(FRAME_W//32,H//2,1,1,0x1908,0x1406,color)
        self.restore()
        if self.error(): raise RuntimeError('Mapped pixel read failed')
        return dict(detected=bool(detected),peak_pq=peak.value,mean_pq=mean.value,rgb_pq=list(color)[:3])

    def warm(self):
        direct=os.environ.get('NIGHT_ARC_MAP_MODE')=='atlas' and self.direct_pairs
        def set_gray(code):
            if direct:
                self.restore()
                self.clear_pair(0x1800,0,(C.c_uint*4)(code,512,code,512))
            else:
                self.bindfb(GL_FRAMEBUFFER,self.fb[0])
                self.clear(0x1800,0,(C.c_float*4)(code/1023,512/1023,512/1023,1))
        results=[]
        for code in (400,800):
            self.reset(self.ctx)
            set_gray(code)
            self.analyze(direct)
            self.map_selected()
            self.finish()
            results.append(self.observe())
        print('mapping_preflight',json.dumps(results),flush=True)
        if not all(v['detected'] for v in results) or not results[1]['peak_pq']>results[0]['peak_pq'] or results[0]['rgb_pq']==results[1]['rgb_pq']:
            raise RuntimeError('No evidence of dynamic peak detection and mapped output')
        # Keep source pixels fixed, render with the previous bright-frame stats,
        # then recompute this frame's statistics and compare the same pixel.
        set_gray(560)
        self.map_selected()
        fixed_old=self.observe()
        if self.native_metadata is not None:
            # A repeated frame can still change the upstream temporal filter.
            # Start the identical-scene control from settled initial metadata.
            self.reset(self.ctx)
        self.analyze(direct)
        self.map_selected()
        fixed_new=self.observe()
        print('metadata_control',json.dumps([fixed_old,fixed_new]),flush=True)
        if max(abs(a-b) for a,b in zip(fixed_old['rgb_pq'],fixed_new['rgb_pq']))<1/1023:
            raise RuntimeError('Changing only scene metadata did not affect the curve')
        self.restore()
        self.clear_pair(0x1800,0,(C.c_uint*4)(560,512,560,512))
        self.map_pairs(4,0,3)
        expanded=self.observe()
        if getattr(self,'live_volume',False):
            if self.table_rebuilt: raise RuntimeError('Identical scene should reuse volume')
            print('volume_preflight grid=81 texture=3D identical_scene=reused',flush=True)
            self.scene_key=None
        if abs(expanded['mean_pq']-fixed_new['mean_pq']) > .002 or max(abs(a-b) for a,b in zip(expanded['rgb_pq'],fixed_new['rgb_pq'])) > .004:
            raise RuntimeError(f'422 expansion readback mismatch: {expanded}')
        print('paired_texture_control',json.dumps(expanded),flush=True)
        if os.environ.get('NIGHT_ARC_MAP_BENCH') == '1':
            timings=[]
            for k in range(32):
                self.restore()
                code=400+k*10
                self.clear_pair(0x1800,0,(C.c_uint*4)(code,512,code,512))
                self.finish()
                start=time.monotonic_ns()
                self.map_pairs(4,0,3)
                self.finish()
                timings.append((time.monotonic_ns()-start)/1e6)
            print('map_pairs_control_ms',json.dumps(dict(frames=len(timings),median=statistics.median(timings),p95=sorted(timings)[30],maximum=max(timings))),flush=True)
            stages={'expand':[],'statistics':[],'placebo':[]}
            for k in range(12):
                self.restore()
                code=480+k*10
                self.clear_pair(0x1800,0,(C.c_uint*4)(code,512,code,512))
                self.finish()
                for name,op in [('expand',lambda:self.expand_pairs(4,0,3)),('statistics',self.analyze),('placebo',self.map)]:
                    start=time.monotonic_ns()
                    op()
                    self.finish()
                    stages[name].append((time.monotonic_ns()-start)/1e6)
            print('separate_pass_medians_ms',json.dumps({k:statistics.median(v) for k,v in stages.items()}),flush=True)
            self.atlas_probe()
        self.reset(self.ctx)
        self.restore()
PAIR_READER = """
uniform highp usampler2D pairs;
vec3 readPair(ivec2 xy) {
    uvec4 pair=texelFetch(pairs,ivec2(xy.x/2,xy.y),0);
    vec3 v=vec3((xy.x&1)==0?pair.x:pair.z,pair.y,pair.w)/1023.;
    return vec3(unpackHalf2x16(packHalf2x16(v.xy)),unpackHalf2x16(packHalf2x16(v.zz)).x);
}
"""
# Three charts share a maximum-channel axis. The other axes are squared
# ratios, placing more knots close to saturated edges at any brightness.
ATLAS_NODES = """
out vec4 c;
void main(){
    ivec2 xy=ivec2(gl_FragCoord.xy);
    int face=xy.y/(T*N);
    xy.y%=T*N;
    vec3 p=vec3(xy.x%N,xy.y%N,xy.x/N+T*(xy.y/N))/float(N-1);
#ifdef LOCAL_FACE
    vec3 rgb=vec3(p.z,p.z*p.x*p.x,p.z*p.y*p.y);
    c=vec4(face==0?rgb:(face==1?rgb.brg:rgb.gbr),1.);
#else
    c=vec4(p,1.);
#endif
}"""
CACHE_KEY = """
uint colorKey(uvec4 q,int x){
    return 1u+(((x&1)==0?q.x:q.z)|(q.y<<10)|(q.w<<20));
}
ivec2 bucket(uint k,int y){
    uint h=(k^(k>>16))*0x9e3779b1u;
#ifdef REGIONAL_CACHE
    int band=y>>4;
    return ivec2((band&7)*64,(band>>3)*32)+ivec2((h>>21)&63u,h>>27);
#elif defined(WIDE_CACHE)
    return ivec2((h>>16)&255u,h>>24);
#else
    return ivec2((h>>20)&63u,h>>26);
#endif
}
"""
CACHE_VERTEX = """#version 300 es
precision highp float; precision highp int;
uniform highp usampler2D pairs;
flat out highp ivec2 sourcePixel;
""" + CACHE_KEY + """
void main(){
    uint i=uint(gl_VertexID);
    uint h=(i*1664525u+1013904223u);
    h=(h^(h>>16))*2246822519u;
#ifdef REGIONAL_CACHE
    sourcePixel=ivec2(h%3840u,(i>>10)*16u+(h>>28));
    vec2 halfSide=vec2(256.,272.);
#elif defined(WIDE_CACHE)
    sourcePixel=ivec2(h%3840u,((i>>7)*2160u+(h>>21))/256u);
    float halfSide=128.;
#else
    sourcePixel=ivec2(h%3840u,((i>>7)*2160u+(h>>24))/64u);
    float halfSide=32.;
#endif
    uint k=colorKey(texelFetch(pairs,ivec2(sourcePixel.x/2,sourcePixel.y),0),sourcePixel.x);
    gl_Position=vec4((vec2(bucket(k,sourcePixel.y))+.5)/halfSide-1.,0.,1.);
    gl_PointSize=1.;
}
""".replace('3840u',f'{FRAME_W}u').replace('2160u',f'{H}u')
ATLAS_SHADER = """
#ifdef SOURCE_MATRIX
uniform highp vec4 sourceRows[3];
uniform int u_tvledMode;
uniform ivec4 u_l5Rect;
#endif
#ifdef DIRECT_PAIRS
""" + PAIR_READER + """
#else
uniform highp sampler2D frame;
#endif
uniform highp sampler2D atlas;
#ifdef VOLUME
#ifndef VOLUME_SIDE
#define VOLUME_SIDE N
#endif
uniform highp sampler3D volumeLut;
uniform int useTetra;
#ifdef PATCH
uniform highp usampler3D cellIndex;
uniform highp sampler3D fineLut;
#endif
vec3 sampleVolume(vec3 p) {
    if (useTetra != 0) {
        ivec3 base = clamp(ivec3(floor(p)), ivec3(0), ivec3(VOLUME_SIDE - 2));
        vec3 f = clamp(p - vec3(base), 0.0, 1.0);
        ivec3 s1, s2;
        float f1, f2, f3;
        if (f.x >= f.y) {
            if (f.y >= f.z)      { s1=ivec3(1,0,0); s2=ivec3(1,1,0); f1=f.x; f2=f.y; f3=f.z; }
            else if (f.x >= f.z) { s1=ivec3(1,0,0); s2=ivec3(1,0,1); f1=f.x; f2=f.z; f3=f.y; }
            else                 { s1=ivec3(0,0,1); s2=ivec3(1,0,1); f1=f.z; f2=f.x; f3=f.y; }
        } else {
            if (f.x >= f.z)      { s1=ivec3(0,1,0); s2=ivec3(1,1,0); f1=f.y; f2=f.x; f3=f.z; }
            else if (f.y >= f.z) { s1=ivec3(0,1,0); s2=ivec3(0,1,1); f1=f.y; f2=f.z; f3=f.x; }
            else                 { s1=ivec3(0,0,1); s2=ivec3(0,1,1); f1=f.z; f2=f.y; f3=f.x; }
        }
        vec3 c0 = texelFetch(volumeLut, base, 0).rgb;
        vec3 c1 = texelFetch(volumeLut, base + s1, 0).rgb;
        vec3 c2 = texelFetch(volumeLut, base + s2, 0).rgb;
        vec3 c3 = texelFetch(volumeLut, base + ivec3(1, 1, 1), 0).rgb;
        return c0 + (c1 - c0) * f1 + (c2 - c1) * f2 + (c3 - c2) * f3;
    }
    return textureLod(volumeLut, (p + .5) / float(VOLUME_SIDE), 0.).rgb;
}
#endif
#if defined(STORE_COLOR) || defined(FIND_COLOR)
""" + CACHE_KEY + """
#endif
#ifdef STORE_COLOR
flat in highp ivec2 sourcePixel;
out highp uvec4 entry;
vec4 result;
#else
out vec4 result;
#endif
#ifdef FIND_COLOR
uniform highp usampler2D colors;
#endif
#ifdef MERGE_PAIRS
uniform highp sampler2D evenPixels;
#endif
uniform int outputBitDepth;
#if !defined(STORE_COLOR) && !defined(EVEN_ONLY)
float bayer8x8(ivec2 pos) {
    uint x=uint(pos.x)&7u;
    uint y=uint(pos.y)&7u;
    uint z=x^y;
    uint bayer=((z&1u)<<5u)|((y&1u)<<4u)|((z&2u)<<2u)|((y&2u)<<1u)|((z&4u)>>1u)|((y&4u)>>2u);
    return (float(bayer)+0.5)/64.0;
}
vec4 finishOutput(vec4 col, ivec2 pos) {
    if (outputBitDepth==8) {
        vec3 clamped=clamp(col.rgb,0.0,1.0);
        float threshold=bayer8x8(pos);
        return vec4(clamp(floor(clamped*255.0+threshold),0.0,255.0)/255.0,col.a);
    }
    return col;
}
#else
vec4 finishOutput(vec4 col, ivec2 pos) {
    return col;
}
#endif
vec2 atlasUV(vec2 rg,int z) {
    return (rg+vec2(z%T,z/T)*float(N)+0.5)/float(N*T);
}
vec3 node(ivec3 k) {
    return texelFetch(atlas,k.xy+ivec2(k.z%T,k.z/T)*N,0).rgb;
}
void main(){
#ifdef DIRECT_PAIRS
    ivec2 xy=ivec2(gl_FragCoord.xy);
#ifdef STORE_COLOR
    xy=sourcePixel;
#endif
#if defined(STORE_COLOR) || defined(FIND_COLOR)
    uint key=colorKey(texelFetch(pairs,ivec2(xy.x/2,xy.y),0),xy.x);
#endif
#ifdef FIND_COLOR
    uvec4 saved=texelFetch(colors,bucket(key,xy.y),0);
    if(saved.x==key){
        result=finishOutput(vec4(uintBitsToFloat(saved.yzw),1.),xy);
        return;
    }
#endif
#ifdef EVEN_ONLY
    xy.x*=2;
#elif defined(MERGE_PAIRS)
    ivec2 pairXY=ivec2(xy.x/2,xy.y);
    uvec4 codes=texelFetch(pairs,pairXY,0);
    if ((xy.x&1)==0 || codes.x==codes.z) {
        result=finishOutput(vec4(texelFetch(evenPixels,pairXY,0).rgb*(1024./1023.),1.),xy);
        return;
    }
#endif
    vec3 rawNorm=readPair(xy);
#ifdef SOURCE_MATRIX
#ifdef VOLUME
    if (u_tvledMode != 0 && (xy.x < u_l5Rect.x || xy.x >= u_l5Rect.z || xy.y < u_l5Rect.y || xy.y >= u_l5Rect.w)) {
        vec3 l5Blk = texelFetch(volumeLut, ivec3(0, (VOLUME_SIDE - 1) / 2, (VOLUME_SIDE - 1) / 2), 0).rgb;
        result = finishOutput(vec4(l5Blk, 1.0), xy);
        return;
    }
#endif
#endif
    vec3 v=rawNorm*1023.;
#else
    vec3 rawNorm=texelFetch(frame,ivec2(gl_FragCoord.xy),0).rgb;
    vec3 v=rawNorm*1023.0;
#endif
#ifdef YUV_GRID
    vec3 pos=clamp(rawNorm,0.,1.)*float(N-1);
#elif defined(SOURCE_MATRIX)
    vec3 pos;
    if (u_tvledMode != 0) {
        pos = clamp(rawNorm, 0., 1.) * float(N - 1);
    } else {
        vec4 sampleYUV=vec4(rawNorm,1.);
        pos=clamp(vec3(dot(sourceRows[0],sampleYUV),dot(sourceRows[1],sampleYUV),
                       dot(sourceRows[2],sampleYUV)),0.,1.)*float(N-1);
    }
#else
    float y=(v.x-64.0)/876.0, cb=(v.y-512.0)/896.0, cr=(v.z-512.0)/896.0;
    float r=y+1.4746*cr, b=y+1.8814*cb;
    vec3 pos=clamp(vec3(r,(y-.2627*r-.0593*b)/.678,b),0.0,1.0)*float(N-1);
#endif
#ifdef LOCAL_FACE
    vec3 rgb=pos/float(N-1);
    float peak=max(rgb.r,max(rgb.g,rgb.b));
    int face=peak==rgb.r?0:(peak==rgb.g?1:2);
    vec2 ratios=face==0?rgb.gb:(face==1?rgb.br:rgb.rg);
    pos=vec3(sqrt(clamp(ratios/max(peak,1e-8),0.,1.)),peak)*float(N-1);
    int slice=int(floor(pos.z));
    vec2 uv0=atlasUV(pos.xy,slice),uv1=atlasUV(pos.xy,min(slice+1,N-1));
    vec3 first=textureLod(atlas,vec2(uv0.x,(uv0.y+float(face))/3.),0.).rgb;
    vec3 last=textureLod(atlas,vec2(uv1.x,(uv1.y+float(face))/3.),0.).rgb;
    result=vec4(mix(first,last,fract(pos.z)),1.);
#elif defined(VOLUME)
#ifdef PATCH
    vec3 grid=pos*(8./float(N-1)); ivec3 cell=min(ivec3(grid),ivec3(7));
    int slot=int(texelFetch(cellIndex,cell,0).r)-1;
#ifdef PACK_PATCH
    int j=max(slot,0);
    vec3 origin=vec3(j%3,(j/3)%3,3+j/9)*27.;
    vec3 coord=slot>=0?origin+(grid-vec3(cell))*26.:pos;
    result=finishOutput(vec4(textureLod(fineLut,(coord+.5)/vec3(81.,81.,135.),0.).rgb,1.),xy);
    return;
#else
    if(slot>=0){
        vec3 origin=vec3(slot%3,(slot/3)%3,slot/9)*27.;
        result=finishOutput(vec4(textureLod(fineLut,(origin+(grid-vec3(cell))*26.+.5)/vec3(81.,81.,54.),0.).rgb,1.),xy);
        return;
    }
#endif
#endif
    result=vec4(sampleVolume(pos),1.);
#ifdef STORE_COLOR
    entry=uvec4(key,floatBitsToUint(result.rgb));
#endif
#ifdef EVEN_ONLY
    result.rgb=roundEven(clamp(result.rgb,0.,1.)*1023.)/1024.;
#endif
#elif defined(TETRA)
    ivec3 base=min(ivec3(floor(pos)),ivec3(N-2));
    vec3 f=pos-vec3(base);
    ivec3 a=ivec3(1,0,0), baxis=ivec3(0,1,0), c=ivec3(0,0,1), tmp;
    if(dot(f,vec3(a))<dot(f,vec3(baxis))){tmp=a;a=baxis;baxis=tmp;}
    if(dot(f,vec3(baxis))<dot(f,vec3(c))){tmp=baxis;baxis=c;c=tmp;}
    if(dot(f,vec3(a))<dot(f,vec3(baxis))){tmp=a;a=baxis;baxis=tmp;}
    vec3 v0=node(base),v1=node(base+a),v2=node(base+a+baxis),v3=node(base+ivec3(1));
    result=vec4(v0+dot(f,vec3(a))*(v1-v0)+dot(f,vec3(baxis))*(v2-v1)+dot(f,vec3(c))*(v3-v2),1.);
#else
    int z=int(floor(pos.z));
    vec3 a=texture(atlas,atlasUV(pos.xy,z)).rgb;
    vec3 other=texture(atlas,atlasUV(pos.xy,min(z+1,N-1))).rgb;
    result=vec4(mix(a,other,fract(pos.z)),1.0);
#endif
#ifdef LINEAR_LIGHT
    vec3 p=pow(max(vec3(0.),result.rgb)*(203./10000.),vec3(.1593017578125));
    result.rgb=pow((.8359375+18.8515625*p)/(1.+18.6875*p),vec3(78.84375));
#endif
#ifdef DIRECT_PAIRS
    result=finishOutput(result,xy);
#else
    result=finishOutput(result,ivec2(gl_FragCoord.xy));
#endif
}"""
ANALYSIS_SHADER = """#version 300 es
precision highp float;
precision highp int;
uniform sampler2D normalized422;
layout(location=0) out vec4 coded;
const float m1=0.1593017578125, m2=78.84375, c1=0.8359375, c2=18.8515625, c3=18.6875;
void main(){
    ivec2 xy=ivec2(gl_FragCoord.xy*vec2(40.0));
    vec3 t=texelFetch(normalized422,xy,0).rgb*1023.0;
    float y=(t.r-64.0)/876.0, cb=(t.g-512.0)/896.0, cr=(t.b-512.0)/896.0;
    float r=y+1.4746*cr, b=y+1.8814*cb;
    vec3 rgb=clamp(vec3(r,(y-.2627*r-.0593*b)/.6780,b),0.0,1.0);
    vec3 p=pow(rgb,vec3(1.0/m2));
    vec3 lin=pow(max(p-c1,0.0)/(c2-c3*p),vec3(1.0/m1));
    float l=pow(dot(lin,vec3(.2627,.6780,.0593)),m1);
    uint q=uint(round(clamp(pow((c1+c2*l)/(1.0+c3*l),m2),0.0,1.0)*65535.0));
    coded=vec4(float(q>>8u)/255.0,float(q&255u)/255.0,0.0,1.0);
}"""


from pathlib import Path
import re
import select
import sys

DIR = Path(sys.argv[1])
EPOCH = int(sys.argv[2])
PLAYBACK = os.environ.get("NIGHT_ARC_PLAYBACK") == "1"
COUNT = int(os.environ.get('NIGHT_ARC_FRAME_COUNT','360'))
if COUNT not in (360,2160): raise ValueError("Unsupported capture duration")
if PLAYBACK and sys.argv[3:] != ["queue"]: raise ValueError("Playback requires the driver queue")
clock = time.monotonic_ns

def log_notices():
    ready = re.compile(r'nac_burst_hold epoch=\d+ slot=(\d+) seq=(\d+) irq_ns=(\d+)')
    kfd = os.open('/dev/kmsg', os.O_RDONLY|os.O_NONBLOCK)
    os.lseek(kfd,0,os.SEEK_END)
    kp = select.poll()
    kp.register(kfd,select.POLLIN)
    try:
        with (DIR/'history').open('w', buffering=1) as log:
            rewrites = 0
            deadline = time.monotonic()+38
            (DIR/'reader-ready').touch()
            while time.monotonic()<deadline:
                if not kp.poll(100): continue
                try: line = os.read(kfd,16384).decode(errors='replace')
                except BlockingIOError: continue
                if f' epoch={EPOCH} ' not in line: continue
                if 'nac_burst_' not in line and 'nac_stream_' not in line: continue
                log.write(line)
                if 'nac_burst_write_while_held' in line:
                    raise RuntimeError('Write IRQ on a held slot')
                if 'nac_stream_rewrite' in line:
                    rewrites += 1
                    if rewrites == COUNT: break
                m = ready.search(line)
                if not m: continue
                yield tuple(map(int,m.groups()))
            if rewrites != COUNT: raise RuntimeError('Incomplete rewrite evidence')
    finally:
        os.close(kfd)


def queue_notices(ctl,timing,display_socket=None,source_callback=None):
    import errno
    extended = source_callback is not None
    if extended:
        from hdmi_source import FramePackets, legacy_avi
        packets=FramePackets()
    p = select.poll()
    p.register(ctl, select.POLLIN)
    if display_socket is not None:
        # Grants are consumed by acquire(). Only watch peer shutdown here.
        p.register(display_socket, select.POLLRDHUP)
    ready=DIR/'reader-ready.tmp'
    ready.write_text(str(EPOCH))
    ready.replace(DIR/'reader-ready')
    deadline = time.monotonic() + (COUNT-360)/24 + (56 if os.environ.get("NIGHT_ARC_MAP") else 38)
    delivered = 0
    wait_started = clock()
    while (PLAYBACK or delivered<COUNT) and time.monotonic()<deadline:
        events = dict(p.poll(250))
        mask = events.get(ctl.fileno(), 0)
        if mask & (select.POLLERR | select.POLLNVAL):
            raise OSError("Capture queue closed while waiting for a frame")
        if not mask & (select.POLLIN | select.POLLHUP):
            if display_socket is not None and events.get(display_socket.fileno(), 0):
                raise ConnectionError("Display owner disconnected while waiting for a capture frame")
            continue
        woke = clock()
        token = bytearray(104 if extended else 32)
        try:
            if extended:
                try:
                    fcntl.ioctl(ctl,0x80684c78,token,True)
                except OSError as exc:
                    if exc.errno != errno.ENOTTY: raise
                    extended=False
                    token=bytearray(32)
            if not extended:
                fcntl.ioctl(ctl,0x80204c77,token,True)
        except BlockingIOError:
            if mask & select.POLLHUP:
                raise RuntimeError("Unconfirmed capture queue hangup")
            continue
        except OSError as exc:
            if exc.errno != errno.ESHUTDOWN:
                raise
            # Only this ioctl reports a retired reader generation. Unwind EGL
            # and fd cleanup normally; the supervisor checks the native exit.
            print(f"capture_queue_ended epoch={EPOCH} delivered={delivered}", flush=True)
            raise SystemExit(75)
        epoch,slot,seq,irq_ns = struct.unpack_from('=4Q',token)
        if epoch != EPOCH or slot>=10: raise RuntimeError('Unexpected queue token')
        if source_callback is not None:
            if extended:
                source_callback(packets.align(seq,bytes(token[32:])))
            else:
                source_callback(legacy_avi())
        delivered += 1
        if PLAYBACK:
            deadline = time.monotonic()+56
        timing.update(poll_start_ns=wait_started,poll_ready_ns=woke)
        yield slot,seq,irq_ns
        wait_started = clock()


def resident_loop(lib, dpy, draw, error, mapping=None, output=None):
    i,u,p = C.c_int,C.c_uint,C.c_void_p
    image_create = gpuproc(lib,'eglCreateImageKHR',p,[p,p,u,p,C.POINTER(i)])
    image_destroy = gpuproc(lib,'eglDestroyImageKHR',u,[p,p])
    attach = gpuproc(lib,'glEGLImageTargetTexture2DOES',None,[u,p])
    sync_create = gpuproc(lib,'eglCreateSyncKHR',p,[p,u,C.POINTER(i)])
    sync_destroy = gpuproc(lib,'eglDestroySyncKHR',u,[p,p])
    sync_dup = gpuproc(lib,'eglDupNativeFenceFDANDROID',i,[p,p])
    flush = fun(lib,'glFlush',None,[])
    read = fun(lib,'glReadPixels',None,[i,i,i,i,u,u,p])
    from contextlib import contextmanager

    @contextmanager
    def completed_draw(after_export=None):
        sync = sync_create(dpy,0x3144,(i*1)(EGL_NONE))
        if not sync: raise RuntimeError('Cannot create native fence')
        try:
            flush()
            fence = sync_dup(dpy,sync)
            if fence < 0: raise RuntimeError('Cannot export native fence')
            try:
                if after_export is not None:
                    after_export()
                poll = select.poll()
                poll.register(fence,select.POLLIN)
                if poll.poll(1500) != [(fence,select.POLLIN)]: raise RuntimeError('Fence timeout')
                observed = clock()
                info = bytearray(56)
                fcntl.ioctl(fence,0xc0383e04,info,True)
                status,flags,num = struct.unpack_from('=iII',info,32)
                if status != 1: raise RuntimeError('Invalid fence status')
                signaled = 0
                if 0 < num <= 64:
                    points = C.create_string_buffer(num*80)
                    struct.pack_into('=Q',info,48,C.addressof(points))
                    try:
                        fcntl.ioctl(fence,0xc0383e04,info,True)
                    except OSError:
                        pass  # The successful poll is still an upper bound.
                    else:
                        signaled = max(struct.unpack_from('=Q',points.raw,j*80+72)[0] for j in range(num))
                if error(): raise RuntimeError('Draw error')
                yield fence,signaled,observed
            finally: os.close(fence)
        finally: sync_destroy(dpy,sync)

    row = (C.c_ushort * (4*PAIRS))()
    def signature(samples):
        return tuple(v for pixel in samples for v in pixel)
    if not PLAYBACK:
        ref = json.loads(Path('nac-pq-frame-id.json').read_text())
        indexes = [(x//2)*4 for x in ref['x']]
        reference = {signature(samples):n for n,samples in enumerate(ref['frames'])}
    images = {}
    slot_ro_maps = {}
    count = 0
    handoff_to_vpp = False
    _backend = None
    scope_sampler = None
    if PLAYBACK:
        try:
            import backend as _backend
        except ImportError:
            _backend = None
        if output and mapping is not None:
            try:
                import mmap as _mmap_mod
                from ui_status import GpuScopeSampler
                rate_env_s = os.environ.get('NAC_FRAME_RATE100', '2400') or '2400'
                nom_fps = (int(rate_env_s) / 100.0) if (rate_env_s.isdecimal() and int(rate_env_s) > 0) else 24.0
                scope_sampler = GpuScopeSampler(mapping.api, FRAME_W, H, PITCH, nominal_fps=nom_fps, is_tvled=False)
            except Exception:
                scope_sampler = None
    try:
        # A bounded trial fits in this buffer. Flush on close, including on error,
        # so normal telemetry writes do not wait on USB between HDMI frames.
        from contextlib import nullcontext
        with open('/sys/kernel/debug/nac_core/capture_bind','wb',buffering=0) as ctl, (nullcontext() if PLAYBACK else (DIR/'frames.jsonl').open('w',buffering=1024*1024)) as frames:
            queue_timing = {}
            pending_source=[]
            early_stats = bool(PLAYBACK and output and mapping and
                               os.environ.get('NIGHT_ARC_EARLY_NATIVE_STATS')=='1')
            def apply_source():
                if pending_source:
                    mapping.set_hdmi_source(pending_source.pop())
            def start_stats():
                apply_source()
                mapping.queue_frame_stats()
            manual = PLAYBACK and os.environ.get('NIGHT_ARC_FILM_ENTRY')=='1'
            request_path = Path('/run/night-arc-mapping-request')
            update_source=pending_source.append if mapping and hasattr(mapping,'source_record') else None
            notices = queue_notices(ctl,queue_timing,output[2] if output else None,update_source) if sys.argv[3:] == ['queue'] else log_notices()
            for slot,seq,irq_ns in notices:
                if PLAYBACK and _backend is not None and count % 8 == 0:
                    diag = _backend.hdcp_diag()
                    vpp_mode = _backend.vpp_low_latency_mode()
                    hdcp_triggered = bool(diag.get('hdcp_sts') or diag.get('handshake_active'))
                    vpp_triggered = (vpp_mode == 'force') or (vpp_mode == 'auto_allm' and bool(diag.get('allm')))
                    if hdcp_triggered or vpp_triggered:
                        _backend.preserve_mapping_across_rehandshake()
                        if hdcp_triggered:
                            _backend.latch_hdcp_session()
                        reason = 'hdcp' if hdcp_triggered else 'vpp_policy'
                        print(f"NAC_GPU_HANDOFF_VPP reason={reason} epoch={EPOCH} count={count}", flush=True)
                        handoff_to_vpp = True
                        break
                acquired_start = clock()
                id3 = (EPOCH,slot,seq)
                fd = fcntl.ioctl(ctl,0x40204c75,bytearray(struct.pack('=4Q',*id3,0)),True)
                try:
                    if slot not in images:
                        attrs = (i*13)(EGL_WIDTH,W,EGL_HEIGHT,H,EGL_LINUX_DRM_FOURCC_EXT,DRM_FORMAT_ABGR8888,EGL_DMA_BUF_PLANE0_FD_EXT,fd,EGL_DMA_BUF_PLANE0_OFFSET_EXT,0,EGL_DMA_BUF_PLANE0_PITCH_EXT,PITCH,EGL_NONE)
                        img = image_create(dpy,None,EGL_LINUX_DMA_BUF_EXT,None,attrs)
                        if not img: raise RuntimeError('EGLImage import failed')
                        images[slot] = img
                        if scope_sampler is not None:
                            try:
                                slot_ro_maps[slot] = _mmap_mod.mmap(fd, PITCH * H, access=_mmap_mod.ACCESS_READ)
                            except OSError:
                                pass
                    if scope_sampler is not None and (count % 6) == 0 and slot in slot_ro_maps:
                        pol = getattr(mapping, 'frame_policy', None)
                        st_pair = getattr(mapping, 'style', None) or ('spline', '1.00')
                        dr_pair = getattr(mapping, 'display_range', None) or (100.0, 0.005)
                        p_pq = C.c_float(0.0)
                        a_pq = C.c_float(0.0)
                        if hasattr(mapping, 'peak'):
                            try:
                                mapping.peak(mapping.ctx, C.byref(p_pq), C.byref(a_pq))
                            except Exception:
                                pass
                        is_mapped_now = (not manual or request_path.is_file())
                        scope_sampler.maybe_capture(
                            count, fd, slot_ro_maps[slot],
                            grid=int(getattr(mapping, 'atlas_size', 81)),
                            route_label='81³ 映射' if is_mapped_now else '原生直通',
                            curve_name=str(st_pair[0]),
                            gamma=float(st_pair[1]),
                            dst_peak=float(dr_pair[0] or 100.0),
                            dst_black=float(dr_pair[1] if dr_pair[1] is not None else 0.005),
                            src_peak_pq=float(p_pq.value),
                            src_avg_pq=float(a_pq.value),
                            hdr10plus_active=bool(getattr(mapping, 'source_is_hdr10plus', False)),
                            container=getattr(pol, 'wire_primaries', 'bt2020'),
                            lut_slot=getattr(pol, 'gamut_mode', 'bt2020'),
                            lut_active=bool(pol and pol.lut3d_spec[0]),
                        )
                    attach(GL_TEXTURE_2D,images[slot])
                    submit = clock()
                    if PLAYBACK and mapping and getattr(mapping,"decode_source",None):
                        mapping.unpack_source()
                    else:
                        draw(4,0,3)
                    prepare = early_stats and (not manual or request_path.is_file())
                    with completed_draw(start_stats if prepare else None) as (fence,signaled,observed):
                        fcntl.ioctl(ctl,0x40204c76,struct.pack('=4Q',*id3,fence))
                        returned = clock()
                finally: os.close(fd)
                apply_source()
                map_timing = {}
                if mapping:
                    if output:
                        grant_start = clock()
                        grant=output[0]()
                        if manual and not request_path.is_file():
                            if prepare and mapping.peak_pending:
                                mapping.finish_frame_stats()
                            # The input fence has already returned this slot.
                            # Nothing was rendered to the granted scanout FB.
                            output[1](grant+struct.pack("=Q",seq)+b"N")
                            count+=1
                            continue
                    map_start = clock()
                    mapping.stage_stamps = {} if output else None
                    mapping.trace_first_map = count == 0
                    mapping.stage_mark('begin')
                    mapping.map_pairs(4,0,3)
                    mapping.stage_mark('draw_return')
                    with completed_draw() as (_,map_signal,map_observed):
                        if PLAYBACK and output and count>=4:
                            frame_gpu_ms = ((observed-submit)+(map_observed-map_start))/1e6
                            if hasattr(mapping,'note_frame_gpu_ms'):
                                mapping.note_frame_gpu_ms(frame_gpu_ms)
                            if scope_sampler is not None:
                                scope_sampler.note_gpu_ms(frame_gpu_ms)
                        map_timing = dict(map_start_ns=map_start,map_fence_ns=map_signal,
                                          map_observed_ns=map_observed)
                        if output:
                            map_timing['map_stages_ns'] = mapping.stage_stamps
                            mapping.stage_stamps = None
                        if getattr(mapping,'live_volume',False):
                            map_timing.update(lut_grid=mapping.atlas_size,lut_texture='3D',
                                              lut_rebuilt=mapping.table_rebuilt)
                    if output:
                        map_timing['ready_send_start_ns']=clock()
                        status = mapping.frame_policy.display_packet() if mapping.frame_policy else b""
                        timing = struct.pack("=QQ", EPOCH, irq_ns) if PLAYBACK and seq % 6 == 0 else b""
                        output[1](grant+struct.pack("=Q",seq)+status+timing)
                        map_timing['ready_send_return_ns']=clock()
                        map_timing['submitted_output_slot']=grant[0]
                        map_timing['grant_start_ns']=grant_start
                count+=1
                if PLAYBACK:
                    continue
                read(0,H//2,PAIRS,1,0x8d99,0x1403,row)
                if error(): raise RuntimeError('Readback error')
                codes = signature(row[k:k+4] for k in indexes)
                fid = reference.get(codes)
                readback_end = clock()
                mapped = mapping.observe() if mapping and not output else {}
                if mapping:
                    map_timing['sample_end_ns'] = clock()
                frames.write(json.dumps(dict(**mapped,**map_timing,**queue_timing,slot=slot,seq=seq,ref=fid,irq_ns=irq_ns,acquire_ns=acquired_start,submit_ns=submit,fence_ns=signaled,observed_ns=observed,return_ns=returned,readback_ns=readback_end,unmatched=None if fid is not None else codes))+'\n')
            print('frames',count,flush=True)
            if handoff_to_vpp:
                return
            if PLAYBACK or count != COUNT: raise RuntimeError('Capture stalled or incomplete')
    except ConnectionError as exc:
        if not PLAYBACK or output is None:
            raise
        # Only the supervisor can distinguish an input change from a failed
        # display owner. It checks native exit, kernel retirement and empty pool.
        print(f"capture_peer_ended epoch={EPOCH} completed={count} error={type(exc).__name__}", flush=True)
        raise SystemExit(76) from exc
    finally:
        if scope_sampler is not None:
            scope_sampler.close()
        for ro_m in slot_ro_maps.values():
            try:
                ro_m.close()
            except Exception:
                pass
        for img in images.values(): image_destroy(dpy,img)

def run():
    lib = C.CDLL('/usr/lib/libMali.gondul.so')
    p,i,u = C.c_void_p,C.c_int,C.c_uint
    fd = os.open(RENDER,os.O_RDWR|os.O_CLOEXEC)
    dev = fun(lib,'gbm_create_device',p,[i])(fd)
    if not dev: raise RuntimeError('GBM device unavailable')
    try:
        dpy=fun(lib,'eglGetPlatformDisplay',p,[u,p,C.POINTER(C.c_ssize_t)])(EGL_PLATFORM_GBM_KHR,dev,None)
        if not dpy or not fun(lib,'eglInitialize',u,[p,C.POINTER(i),C.POINTER(i)])(dpy,None,None): raise RuntimeError('EGL display unavailable')
        try:
            sample_raw40(lib,dpy,None)
        finally: fun(lib,'eglTerminate',u,[p])(dpy)
    finally:
        fun(lib,'gbm_device_destroy',None,[p])(dev)
        os.close(fd)
"""Check a heap-owned linear AB30 GPU target, without registering a display FB."""
from contextlib import ExitStack,contextmanager

@contextmanager
def foreground_output(lib,dpy,mapping,path):
    import socket
    from presentation import send_pool, AFBC_32X8_SPLIT_SPARSE
    if not getattr(mapping,"live_volume",False): raise ValueError("Expected 81鲁 output")
    with ExitStack() as stack:
        count=int(os.environ.get("NIGHT_ARC_OUTPUT_BUFFERS","2"))
        if count not in (2,3): raise ValueError("Unexpected foreground pool size")
        modifier=AFBC_32X8_SPLIT_SPARSE
        targets=[stack.enter_context(scanout_target(lib,dpy,"heap-codecmm",modifier)) for _ in range(count)]
        if os.environ.get("NIGHT_ARC_PRIME_SCANOUT")=="1":
            # These buffers still belong exclusively to the producer. Exercise
            # the actual AB30 render targets before giving KMS any descriptors.
            original=mapping.fb[1]
            durations=[]
            try:
                for target in targets:
                    mapping.fb[1]=target[0]
                    mapping.scene_key=None
                    started=time.monotonic_ns()
                    mapping.map_pairs(4,0,3)
                    mapping.finish()
                    if mapping.error(): raise RuntimeError("AB30 preflight draw failed")
                    durations.append((time.monotonic_ns()-started)/1e6)
            finally:
                mapping.fb[1]=original
                mapping.reset(mapping.ctx)
                mapping.scene_key=None
                mapping.restore()
            print("scanout_preflight_ms",durations,flush=True)
        ch=stack.enter_context(socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET))
        ch.settimeout(4)
        # The reader may allocate the outputs before the foreground owns KMS.
        deadline=time.monotonic()+15
        while True:
            try:
                ch.connect(path)
                break
            except (FileNotFoundError,ConnectionRefusedError):
                if time.monotonic()>=deadline: raise
                time.sleep(.05)
        send_pool(ch,[t[1] for t in targets],modifier)
        # Registration and TEST_ONLY checks precede the first grant. The
        # queue-ready marker may only be published after these have succeeded.
        first=ch.recv(8)
        if len(first)!=1 or first[0]>=count: raise RuntimeError("Output pool rejected")
        original=mapping.fb[1]
        mapping.restore()
        def acquire():
            nonlocal first
            grant=first if first is not None else ch.recv(8)
            first=None
            if not grant: raise ConnectionResetError("Display owner closed the grant socket")
            if len(grant)!=1 or grant[0]>=count: raise RuntimeError("Foreground grant ended")
            mapping.fb[1]=targets[grant[0]][0]
            return grant
        try: yield acquire,ch.sendall,ch
        finally: mapping.fb[1]=original

@contextmanager
def scanout_target(lib,dpy,heap_name="heap-gfx",modifier=0):
    i,u,p,f=C.c_int,C.c_uint,C.c_void_p,C.c_float
    width,height=FRAME_W,H
    pitch=width*4
    allocation=pitch*height
    if modifier:
        if modifier!=0x0800000000000062: raise ValueError("Expected 32x8 split sparse AFBC")
        # Mali Bifrost AFBC 32x8 split sparse aligns vertical macro-tiles to 16 rows
        # (e.g. 1080 -> 1088 -> 136 superblock rows -> body_offset 0x20000).
        afbc_w=(width+31)//32*32
        afbc_h=(height+15)//16*16
        blocks=(afbc_w//32)*(afbc_h//8)
        body_offset=(blocks*16+1023)//1024*1024
        allocation=afbc_w*4*afbc_h+body_offset
    with ExitStack() as stack:
        heap=os.open("/dev/dma_heap/"+heap_name,os.O_RDONLY|os.O_CLOEXEC)
        try:
            alloc=bytearray(struct.pack("=QIIQ",allocation,0,os.O_RDWR|os.O_CLOEXEC,0))
            fcntl.ioctl(heap,0xC0184800,alloc,True)
            fd=struct.unpack_from("=I",alloc,8)[0]
        finally:
            os.close(heap)
        stack.callback(os.close,fd)
        if modifier:
            # Arm gralloc's non-tiled RGB header initialization, before sharing.
            import mmap
            with mmap.mmap(fd,allocation,access=mmap.ACCESS_WRITE) as header:
                fcntl.ioctl(fd,0x40086200,struct.pack("=Q",2))
                try: header[:blocks*16]=struct.pack("<4I",body_offset,1,0x10000,0)*blocks
                finally: fcntl.ioctl(fd,0x40086200,struct.pack("=Q",6))
        desc=[EGL_WIDTH,width,EGL_HEIGHT,height,EGL_LINUX_DRM_FOURCC_EXT,
                     int.from_bytes(b"AB30","little"),EGL_DMA_BUF_PLANE0_FD_EXT,fd,
                     EGL_DMA_BUF_PLANE0_OFFSET_EXT,0,EGL_DMA_BUF_PLANE0_PITCH_EXT,pitch]
        if modifier: desc.extend((0x3443,modifier&0xffffffff,0x3444,modifier>>32))
        attrs=(i*(len(desc)+1))(*desc,EGL_NONE)
        image=gpuproc(lib,"eglCreateImageKHR",p,[p,p,u,p,C.POINTER(i)])(dpy,None,EGL_LINUX_DMA_BUF_EXT,None,attrs)
        if not image: raise RuntimeError("Cannot import heap-owned AB30")
        stack.callback(gpuproc(lib,"eglDestroyImageKHR",u,[p,p]),dpy,image)
        tex,fb=u(),u()
        fun(lib,"glGenTextures",None,[i,C.POINTER(u)])(1,C.byref(tex))
        stack.callback(fun(lib,"glDeleteTextures",None,[i,C.POINTER(u)]),1,C.byref(tex))
        fun(lib,"glBindTexture",None,[u,u])(GL_TEXTURE_2D,tex)
        gpuproc(lib,"glEGLImageTargetTexture2DOES",None,[u,p])(GL_TEXTURE_2D,image)
        fun(lib,"glGenFramebuffers",None,[i,C.POINTER(u)])(1,C.byref(fb))
        stack.callback(fun(lib,"glDeleteFramebuffers",None,[i,C.POINTER(u)]),1,C.byref(fb))
        fun(lib,"glBindFramebuffer",None,[u,u])(GL_FRAMEBUFFER,fb)
        fun(lib,"glFramebufferTexture2D",None,[u,u,u,u,i])(GL_FRAMEBUFFER,GL_COLOR_ATTACHMENT0,GL_TEXTURE_2D,tex,0)
        if fun(lib,"glCheckFramebufferStatus",u,[u])(GL_FRAMEBUFFER)!=GL_FRAMEBUFFER_COMPLETE:
            raise RuntimeError("Imported target incomplete")
        fun(lib,"glDisable",None,[u])(0x0BD0)
        yield fb.value,fd,pitch,height

def check_scanout_target(lib,dpy,mapping=None):
    import mmap
    u,f=C.c_uint,C.c_float
    with ExitStack() as stack:
        target,fd,pitch,height=stack.enter_context(scanout_target(lib,dpy))
        width=pitch//4
        memory=stack.enter_context(mmap.mmap(fd,pitch*height,access=mmap.ACCESS_READ))
        if mapping is not None:
            compare_mapped_target(mapping,target,fd,memory,pitch,height)
            return
        for r,g,b in ((1,512,1022),(2,513,1021)):
            fun(lib,"glClearBufferfv",None,[u,C.c_int,C.POINTER(f)])(0x1800,0,(f*4)(r/1023,g/1023,b/1023,1))
            fun(lib,"glFinish",None,[])()
            if fun(lib,"glGetError",u,[])(): raise RuntimeError("AB30 clear failed")
            fcntl.ioctl(fd,0x40086200,struct.pack("=Q",1))
            try:
                expected=(3<<30)|(b<<20)|(g<<10)|r
                for x,y in ((0,0),(width//2,height//2),(width-1,height-1)):
                    word=struct.unpack_from("<I",memory,pitch*y+4*x)[0]
                    if word!=expected: raise RuntimeError(f"AB30 {word:#x} expected {expected:#x}")
            finally:
                fcntl.ioctl(fd,0x40086200,struct.pack("=Q",5))
    print(f"heap-gfx {FRAME_W}x{H} AB30 GPU render target passed: two patterns, six sample words, released",flush=True)

def compare_mapped_target(mapping,target,fd,memory,pitch,height):
    # The original lookup binds fb[1] on each draw. Only its destination changes.
    original=mapping.fb[1]
    samples=[]
    try:
        for y,cb,cr in ((460,440,610),(650,600,430)):
            mapping.fb[1]=original
            mapping.restore()
            mapping.clear_pair(0x1800,0,(C.c_uint*4)(y,cb,y,cr))
            mapping.map_pairs(4,0,3)
            expected=[round(v*1023) for v in mapping.observe()["rgb_pq"]]
            mapping.fb[1]=target
            mapping.map_selected()
            mapping.finish()
            if mapping.error(): raise RuntimeError("Mapped target draw failed")
            fcntl.ioctl(fd,0x40086200,struct.pack("=Q",1))
            try:
                word=struct.unpack_from("<I",memory,(height//2)*pitch+(pitch//128)*4)[0]
            finally:
                fcntl.ioctl(fd,0x40086200,struct.pack("=Q",5))
            got=[(word>>shift)&1023 for shift in (0,10,20)]
            if word>>30!=3 or max(abs(a-b) for a,b in zip(expected,got))>1:
                raise RuntimeError(f"Mapped color {got} vs {expected}")
            samples.append(got)
        if samples[0]==samples[1]: raise RuntimeError("Mapped probes indistinguishable")
        print("81^3 direct_to_heap_AB30 PQ10",samples,flush=True)
    finally:
        mapping.fb[1]=original
        mapping.restore()

run()
