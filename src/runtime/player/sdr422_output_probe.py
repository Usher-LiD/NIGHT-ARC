"""Private render-node experiment. The packing is a candidate byte layout, not a VD1 ABI."""
import ctypes as C
import fcntl
import hashlib
import mmap
import os
import struct

import numpy as np


W = int(os.environ.get("NAC_FRAME_WIDTH", "3840") or "3840")
H = int(os.environ.get("NAC_FRAME_HEIGHT", "2160") or "2160")
PAIRS = W // 2
I, U, P = C.c_int, C.c_uint, C.c_void_p
FRAGMENT = f"""#version 300 es
precision highp float;
precision highp int;
uniform highp sampler2D mapped;
uniform int pattern;
out vec4 result;
uvec4 codes(ivec2 pair){{
    if(pattern!=0){{
        uint k=uint(pair.y*{PAIRS}+pair.x), h=(k>>8u)&1023u;
        return (((h*uvec4(1,3,5,7)+uvec4(0,1,2,3))&1023u)<<2u) |
               ((uvec4(k)>>uvec4(0,2,4,6))&3u);
    }}
    ivec2 p=ivec2(2*pair.x,pair.y);
    vec3 a=clamp(texelFetch(mapped,p,0).rgb,0.,1.);
    vec3 b=clamp(texelFetch(mapped,p+ivec2(1,0),0).rgb,0.,1.);
    float ya=dot(a,vec3(.2627,.6780,.0593)), yb=dot(b,vec3(.2627,.6780,.0593));
    vec3 mid=(a+b)*.5; float y=(ya+yb)*.5;
    return uvec4(roundEven(vec4(2048.+3584.*(mid.b-y)/1.8814,256.+3504.*ya,
                                2048.+3584.*(mid.r-y)/1.4746,256.+3504.*yb)));
}}
uvec3 triplet(uint a,uint b){{return uvec3(a&255u, (a>>8u)|((b&15u)<<4u), b>>4u);}}
void main(){{
    ivec2 p=ivec2(gl_FragCoord.xy);
    int slot=p.x%3;
    ivec2 pair=ivec2(2*(p.x/3),p.y);
    uvec4 a=codes(pair+ivec2(slot==2?1:0,0));
    uvec3 lo=triplet(a.x,a.y), hi=triplet(a.z,a.w);
    uvec4 bytes;
    if(slot==0) bytes=uvec4(lo,hi.x);
    else if(slot==1){{
        uvec4 b=codes(pair+ivec2(1,0));
        bytes=uvec4(hi.yz,triplet(b.x,b.y).xy);
    }} else bytes=uvec4(lo.z,hi);
    result=vec4(bytes)/255.;
}}
"""


def unpack(raw):
    # Four 12-bit little-endian words per six bytes: Cb, Y0, Cr, Y1.
    b=raw.reshape(-1,2,3).astype(np.uint16)
    q=np.empty((len(b),2,2),np.uint16)
    q[:,:,0]=b[:,:,0] | ((b[:,:,1]&15)<<8)
    q[:,:,1]=(b[:,:,1]>>4) | (b[:,:,2]<<4)
    return q.reshape(-1,4)


def reference(rgb, primaries=None):
    import os
    kr,kb={"bt709":(.2126,.0722),"bt2020":(.2627,.0593)}[primaries or os.environ.get("NAC_SDR_PRIMARIES","bt2020")]
    a,b=rgb[:,0::2],rgb[:,1::2]
    luma=lambda v: kr*v[:,:,0]+(1-kr-kb)*v[:,:,1]+kb*v[:,:,2]
    ya,yb=luma(a),luma(b)
    ymid=(ya+yb)*.5
    cb=((a[:,:,2]+b[:,:,2])*.5-ymid)/(2*(1-kb))
    cr=((a[:,:,0]+b[:,:,0])*.5-ymid)/(2*(1-kr))
    return np.stack((2048.+3584.*cb,256.+3504.*ya,2048.+3584.*cr,256.+3504.*yb),axis=-1).reshape(-1,4)


class OutputProbe:
    def __init__(self,stack,m,lib,dpy,api,scope,target_factory,texture):
        self.m,self.api=m,api
        self.buff_fb,self.fd,self.pitch,_=stack.enter_context(
            target_factory(lib,dpy,'heap-codecmm',0,width=3*W//4,fourcc=b'AB24'))
        self.raw=stack.enter_context(mmap.mmap(self.fd,self.pitch*H,access=mmap.ACCESS_READ))

        def framebuffer(fmt):
            tex=texture(fmt,W)
            fb=U()
            api('glGenFramebuffers',None,I,P)(1,C.byref(fb))
            stack.callback(api('glDeleteFramebuffers',None,I,P),1,C.byref(fb))
            stack.callback(api('glDeleteTextures',None,I,P),1,C.byref(U(tex)))
            m.bindfb(0x8d40,fb.value)
            api('glFramebufferTexture2D',None,U,U,U,U,I)(0x8d40,0x8ce0,0xde1,tex,0)
            if api('glCheckFramebufferStatus',U,U)(0x8d40)!=0x8cd5:
                raise RuntimeError(f'Incomplete render target {fmt:#x}')
            return tex,fb.value

        self.float_tex,self.float_fb=framebuffer(0x8814)
        _,self.ten_fb=framebuffer(0x8059)
        vs='#version 300 es\nvoid main(){vec2 p=vec2((gl_VertexID<<1)&2,gl_VertexID&2);gl_Position=vec4(p*2.-1.,0.,1.);}'
        self.prog=api('glCreateProgram',U)()
        stack.callback(api('glDeleteProgram',None,U),self.prog)
        for typ,body in ((0x8b31,vs),(0x8b30,FRAGMENT)):
            sh=scope['shader'](lib,typ,body)
            api('glAttachShader',None,U,U)(self.prog,sh)
            api('glDeleteShader',None,U)(sh)
        api('glLinkProgram',None,U)(self.prog)
        linked=I()
        api('glGetProgramiv',None,U,U,P)(self.prog,0x8b82,C.byref(linked))
        if not linked.value: raise RuntimeError('12-bit pack link')
        self.pattern=api('glGetUniformLocation',I,U,C.c_char_p)(self.prog,b'pattern')
        self.check_pattern()
        m.restore()

    def draw(self,pattern):
        m=self.m
        m.active(0x84c0)
        m.bind(0xde1,self.float_tex)
        m.bindfb(0x8d40,self.buff_fb)
        m.viewport(0,0,self.pitch//4,H)
        m.disable(0x0bd0)
        m.disable(0x0be2)
        m.disable(0x0c11)
        m.program(self.prog)
        self.api('glUniform1i',None,I,I)(self.pattern,int(pattern))
        m.draw(4,0,3)
        m.finish()
        if m.error(): raise RuntimeError('12-bit pack failed')

    def sync(self,end=False):
        fcntl.ioctl(self.fd,0x40086200,struct.pack('=Q',5 if end else 1))

    def rows(self,y,n):
        return np.frombuffer(self.raw[y*self.pitch:(y+n)*self.pitch],np.uint8)

    def check_pattern(self):
        self.draw(True)
        digest=hashlib.sha256()
        self.sync()
        try:
            for y in range(0,H,24):
                data=self.rows(y,24)
                digest.update(data)
                got=unpack(data)
                k=np.arange(y*W//2,(y+24)*W//2,dtype=np.uint32)
                for c in range(4):
                    ref=((((k>>8)*(2*c+1)+c)&1023)<<2) | ((k>>(2*c))&3)
                    if not np.array_equal(ref,got[:,c]):
                        raise RuntimeError(f'DMA byte packing mismatch row {y}, component {c}')
        finally:
            self.sync(True)
        self.pattern_hash=digest.hexdigest()

    def verify(self):
        m=self.m
        self.draw(False)
        m.bindfb(0x8ca8,self.float_fb)
        m.bindfb(0x8ca9,self.ten_fb)
        self.api('glBlitFramebuffer',None,I,I,I,I,I,I,I,I,U,U)(0,0,W,H,0,0,W,H,0x4000,0x2600)
        m.finish()
        if m.error(): raise RuntimeError('RGB10 control blit')
        read=self.api('glReadPixels',None,I,I,I,I,U,U,P)
        hist=np.zeros((4,4),np.int64)
        mismatch=np.zeros(4,np.int64)
        difference10=np.zeros(4,np.int64)
        maximum=0
        max_distance=0.
        raw_hash=hashlib.sha256()
        ab30_hash=hashlib.sha256()
        self.sync()
        try:
            for y in range(0,H,24):
                data=self.rows(y,24)
                raw_hash.update(data)
                got=unpack(data)
                floats=np.empty((24,W,4),np.float32)
                words=np.empty((24,W),np.uint32)
                m.bindfb(0x8ca8,self.float_fb)
                read(0,y,W,24,0x1908,0x1406,floats.ctypes.data)
                m.bindfb(0x8ca8,self.ten_fb)
                read(0,y,W,24,0x1908,0x8368,words.ctypes.data)
                if m.error() or not np.isfinite(floats).all(): raise RuntimeError('Reference readback')
                ab30_hash.update(words)
                rgb=np.clip(floats[:,:,:3].astype(np.float64),0,1)
                exact=reference(rgb,"bt2020")
                delta=np.abs(got.astype(np.int32)-np.rint(exact).astype(np.int32))
                bad=delta!=0
                mismatch+=bad.sum(0)
                maximum=max(maximum,int(delta.max()))
                if bad.any():
                    distances=np.abs(exact[bad]-np.floor(exact[bad])-.5)
                    max_distance=max(max_distance,float(distances.max()))
                rgb10=np.stack([(words>>shift)&1023 for shift in (0,10,20)],axis=-1)/1023.
                difference10+=(np.rint(exact)!=np.rint(reference(rgb10,"bt2020"))).sum(0)
                for c in range(4): hist[c]+=np.bincount(got[:,c]&3,minlength=4)
        finally:
            self.sync(True)
        if maximum>1 or max_distance>.002 or not difference10.sum():
            raise RuntimeError(f'Unexpected mapped result {maximum}, {max_distance}, {difference10}')
        return dict(bytes=self.pitch*H,pitch=self.pitch,components=['Cb','Y0','Cr','Y1'],
                    known_codes_sha256=self.pattern_hash,mapped_sha256=raw_hash.hexdigest(),
                    control_ab30_sha256=ab30_hash.hexdigest(),low_two_hist=hist.tolist(),
                    rounded_fp64_mismatches=mismatch.tolist(),maximum_error=maximum,
                    farthest_mismatch_from_half_code=max_distance,
                    codes_changed_by_intermediate_ab30=difference10.tolist())
