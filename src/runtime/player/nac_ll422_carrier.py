"""T7 display-byte output for the pinned native-statistics, 81³ LLDV reader."""
import os

ALLOWED_GEOMETRIES = ((3840, 2160), (2560, 1440), (1920, 1080))


def _frame_dimensions(width=None, height=None):
    w = int(width if width is not None else (os.environ.get("NAC_FRAME_WIDTH", "3840") or "3840"))
    h = int(height if height is not None else (os.environ.get("NAC_FRAME_HEIGHT", "2160") or "2160"))
    if (w, h) not in ALLOWED_GEOMETRIES:
        raise ValueError(f"Unsupported frame geometry {w}x{h}")
    return w, h


def replace_once(source, original, replacement):
    if source.count(original) != 1:
        raise ValueError(f"Unexpected reader or shader revision at {original[:70]!r}")
    return source.replace(original, replacement)


def carrier_shader(atlas, paired=False, panel=False, reuse_equal=False, primaries="bt2020"):
    # The reader supplies its usual decoder, sourceRows, axis order, output
    # transfer and 3D lookup. Only the output representation changes.
    atlas = replace_once(atlas, "out vec4 result;", "vec4 result;")
    atlas = replace_once(atlas, "void main(){", "void lookupPixel(ivec2 pixel){")
    atlas = replace_once(atlas, "ivec2 xy=ivec2(gl_FragCoord.xy);", "ivec2 xy=pixel;")
    samples = """
    ivec2 left = ivec2(p.x & ~1, p.y);
    lookupPixel(left);
    vec3 a = clamp(result.rgb, 0., 1.);
    lookupPixel(left + ivec2(1,0));
    vec3 b = clamp(result.rgb, 0., 1.);
"""
    if paired:
        samples=samples.replace("p.x & ~1","2*p.x")
    if reuse_equal:
        if not paired:
            raise ValueError("Equal-Y reuse requires the aligned pair target")
        # Reuse even pixel only when both luma and neighbor chroma match.
        samples=replace_once(samples,"    lookupPixel(left + ivec2(1,0));\n    vec3 b = clamp(result.rgb, 0., 1.);",
                             """    highp uvec4 codes=texelFetch(source12,p,0);
    highp int maxPairX=textureSize(source12,0).x-1;
    highp uvec4 nextCodes=texelFetch(source12,ivec2(min(p.x+1,maxPairX),p.y),0);
    highp vec3 b=a;
    if (codes.y!=codes.w || codes.xz!=nextCodes.xz || (u_tvledMode!=0 && (left.x+1==u_l5Rect.x || left.x+1==u_l5Rect.z))) {
        lookupPixel(left + ivec2(1,0));
        b=clamp(result.rgb,0.,1.);
    }""")
    output = "uvec4" if paired else "vec4"
    overlay = ""
    if panel:
        overlay = """
uniform highp sampler2D panelImage;
uniform highp ivec4 panelRect;
uniform highp ivec2 panelBase;
vec3 composite(vec3 rgb, ivec2 pixel) {
    ivec2 local=pixel-panelRect.xy;
    if(any(lessThan(local,ivec2(0))) || any(greaterThanEqual(local,panelRect.zw))) return rgb;
    vec4 ui=texelFetch(panelImage,local+panelBase,0);
    return rgb*(1.-ui.a)+ui.rgb;
}
"""
        samples += "    a=composite(a,left); b=composite(b,left+ivec2(1,0));\n"
    if primaries not in ("bt709", "bt2020"):
        raise KeyError(primaries)
    return atlas + overlay + f"\nlayout(location=0) out highp {output} carrier;\n" + """uniform int carrierBt709;
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    vec3 coefficients = carrierBt709 == 1 ? vec3(.2126, .7152, .0722) : vec3(.2627, .6780, .0593);
    float cb_scale = carrierBt709 == 1 ? 1.8556 : 1.8814;
    float cr_scale = carrierBt709 == 1 ? 1.5748 : 1.4746;
    bool odd = (p.x & 1) != 0;
""" + samples + """
    float ya=dot(a,coefficients),yb=dot(b,coefficients);
    vec3 mid=(a+b)*.5; float y=(ya+yb)*.5;
    uvec4 q=uvec4(roundEven(vec4(2048.+3584.*(mid.b-y)/cb_scale,256.+3504.*ya,
                                2048.+3584.*(mid.r-y)/cr_scale,256.+3504.*yb)));
""" + ("carrier=q;" if paired else """
    uvec2 cy=odd?q.zw:q.xy;
    carrier=vec4(uvec4(cy>>4,((cy.x&15u)<<4)|(cy.y&15u),255u))/255.;
""") + "}\n"


def instrument_carrier(source, split_panel=False):
    start = "                source_program=compile_pass(volume_header+ATLAS_SHADER"
    end = "                self.program(source_program)"
    first = source.index(start)
    after = source.index(end, first)
    original = source[first:after]
    if not original.rstrip().endswith("))"):
        raise ValueError("Unexpected source program constructor")
    expression = original.split("compile_pass(", 1)[1].rstrip()[:-1]
    setup = """
                self.video_carrier_program=compile_pass(_video_carrier_shader(source_body))
                self.program(self.video_carrier_program)
                unit=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(self.video_carrier_program,b'volumeLut')
                fun(lib,'glUniform1i',None,[i,i])(unit,1)
                loc709=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(self.video_carrier_program,b'carrierBt709')
                if loc709>=0:
                    fun(lib,'glUniform1i',None,[i,i])(loc709,init_bt709)
                    self.carrier_bt709_uniforms.append((self.video_carrier_program,loc709))
                loc_depth=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(self.video_carrier_program,b'outputBitDepth')
                if loc_depth>=0: fun(lib,'glUniform1i',None,[i,i])(loc_depth,0)
""" if split_panel else ""
    source = replace_once(source, original, f"""                source_body={expression}
                source_program=compile_pass(source_body)
                self.carrier_bt709_uniforms=[]
                init_bt709=1 if os.environ.get('NAC_SDR_PRIMARIES','bt2020')=='bt709' else 0
{setup}
                self.carrier_program=compile_pass(_carrier_shader(source_body))
                self.program(self.carrier_program)
                unit=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(self.carrier_program,b'volumeLut')
                fun(lib,'glUniform1i',None,[i,i])(unit,1)
                loc709=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(self.carrier_program,b'carrierBt709')
                if loc709>=0:
                    fun(lib,'glUniform1i',None,[i,i])(loc709,init_bt709)
                    self.carrier_bt709_uniforms.append((self.carrier_program,loc709))
                loc_depth=fun(lib,'glGetUniformLocation',i,[u,C.c_char_p])(self.carrier_program,b'outputBitDepth')
                if loc_depth>=0: fun(lib,'glUniform1i',None,[i,i])(loc_depth,0)
""")
    source=replace_once(source, "self.program(source_program if self.source_ready",
                        "self.program((self.carrier_program if getattr(self,'write_carrier',False) "
                        "else source_program) if self.source_ready")
    return replace_once(source, "                self.draw(4,0,3)\n            self.fixed_lookup",
                        """                if self.source_ready and getattr(self,'write_carrier',False) and getattr(self,'carrier_draw',None):
                    self.carrier_draw()
                else:
                    self.draw(4,0,3)
            self.fixed_lookup""")


def prepare_pair_target(stack, m, api, shader, lib, discard_old=False, width=None, height=None):
    import ctypes as C
    frame_w, frame_h = _frame_dimensions(width, height)
    pairs = frame_w // 2
    m.carrier_width, m.carrier_height = frame_w, frame_h
    U,I,P = C.c_uint,C.c_int,C.c_void_p
    tex,fb = U(),U()
    api("glGenTextures",None,I,P)(1,C.byref(tex))
    stack.callback(api("glDeleteTextures",None,I,P),1,C.byref(tex))
    api("glGenFramebuffers",None,I,P)(1,C.byref(fb))
    stack.callback(api("glDeleteFramebuffers",None,I,P),1,C.byref(fb))
    m.active(0x84c0)
    m.bind(0xde1,tex.value)
    api("glTexStorage2D",None,U,I,U,I,I)(0xde1,1,0x8d76,pairs,frame_h)
    for key in (0x2800,0x2801):
        api("glTexParameteri",None,U,U,I)(0xde1,key,0x2600)
    m.bindfb(0x8d40,fb.value)
    api("glFramebufferTexture2D",None,U,U,U,U,I)(0x8d40,0x8ce0,0xde1,tex.value,0)
    if api("glCheckFramebufferStatus",U,U)(0x8d40)!=0x8cd5:
        raise RuntimeError("Missing private RGBA16UI pair framebuffer")
    fragment = shader(lib,0x8b30,"""#version 300 es
precision highp float; precision highp int;
uniform highp usampler2D pairs;
out highp vec4 carrier;
void main(){
    ivec2 p=ivec2(gl_FragCoord.xy);
    uvec4 q=texelFetch(pairs,ivec2(p.x>>1,p.y),0);
    uvec2 cy=(p.x&1)==0?q.xy:q.zw;
    carrier=vec4(uvec4(cy>>4,((cy.x&15u)<<4)|(cy.y&15u),255u))/255.;
}""")
    stack.callback(api("glDeleteShader",None,U),fragment)
    prog=api("glCreateProgram",U)()
    stack.callback(api("glDeleteProgram",None,U),prog)
    for part in (m.vert,fragment):
        api("glAttachShader",None,U,U)(prog,part)
    api("glLinkProgram",None,U)(prog)
    ok=I()
    api("glGetProgramiv",None,U,U,P)(prog,0x8b82,C.byref(ok))
    if not ok.value:
        raise RuntimeError("Carrier pack shader link failed")
    split=getattr(m,"video_carrier_program",None)
    if split:
        enable=api("glEnable",None,U)
        scissor=api("glScissor",None,I,I,I,I)
        stack.callback(api("glDeleteProgram",None,U),split)
    color=(U*1)(0x8ce0)
    invalidate=api("glInvalidateFramebuffer",None,U,I,P) if discard_old else None
    def draw_pair():
        m.bindfb(0x8d40,fb.value)
        if invalidate:
            invalidate(0x8d40,1,color)
        m.viewport(0,0,pairs,frame_h)
        if split and getattr(m,"panel_tiles",None):
            enable(0x0c11)
            try:
                for program,rect in m.panel_tiles:
                    m.program(program)
                    scissor(*rect)
                    m.draw(4,0,3)
            finally:
                m.disable(0x0c11)
        else:
            m.draw(4,0,3)
        if getattr(m,"profile_pair",False):
            m.stage_mark("pair_ready")
        m.bindfb(0x8d40,m.fb[1])
        if invalidate:
            invalidate(0x8d40,1,color)
        m.viewport(0,0,frame_w,frame_h)
        m.active(0x84c0)
        m.bind(0xde1,tex.value)
        m.program(prog)
        m.draw(4,0,3)
    m.carrier_draw=draw_pair
    stack.callback(setattr,m,"carrier_draw",None)
    m.restore()


def bind_panel(m, api, texture, rect, origin=(0,0), width=None, height=None):
    import ctypes as C
    frame_w, frame_h = _frame_dimensions(
        width if width is not None else getattr(m, "carrier_width", None),
        height if height is not None else getattr(m, "carrier_height", None),
    )
    pairs = frame_w // 2
    U,I = C.c_uint,C.c_int
    video=getattr(m,"video_carrier_program",None)
    if video:
        x,y,w,h=rect
        if min(x,y,w,h)<0 or x+w>frame_w or y+h>frame_h:
            raise ValueError(f"Panel bounds exceed {frame_w}x{frame_h} output")
        lo,hi=x//2,(x+w+1)//2
        # Pair coordinates. The panel shader handles an odd first or last
        # pixel; no sample pair can be submitted twice or left unpainted.
        regions=((video,(0,0,pairs,y)),(video,(0,y+h,pairs,frame_h-y-h)),
                 (video,(0,y,lo,h)),(video,(hi,y,pairs-hi,h)),
                 (m.carrier_program,(lo,y,hi-lo,h)))
        m.panel_tiles=[(program,r) for program,r in regions if r[2] and r[3]]
    m.program(m.carrier_program)
    loc=api("glGetUniformLocation",I,U,C.c_char_p)
    sampler, bounds=(loc(m.carrier_program,key) for key in (b"panelImage",b"panelRect"))
    if min(sampler,bounds)<0:
        raise RuntimeError("Missing SDR panel uniforms")
    api("glUniform1i",None,I,I)(sampler,3)
    api("glUniform4i",None,I,I,I,I,I)(bounds,*rect)
    api("glUniform2i",None,I,I,I)(loc(m.carrier_program,b"panelBase"),*origin)
    m.active(0x84c3)
    m.bind(0xde1,texture)
    m.active(0x84c0)
    if m.error():
        raise RuntimeError("Cannot attach panel texture")
