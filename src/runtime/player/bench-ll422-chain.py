"""Render-node-only 4K comparison using a pinned daily reader and its two native fences.

Run each mode in a fresh process. The float oracle is expanded on CPU from the
original u16 fixture, without decoding either synthetic carrier. The film OSD
reads system status and paints into private memory. The replay does not
change EDID, open a capture session or present to KMS.
"""
import argparse
import ctypes as C
import fcntl
import hashlib
import json
import os
import mmap
import struct
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import time
import threading

import numpy as np

W = int(os.environ.get('NAC_FRAME_WIDTH', '3840') or '3840')
H = int(os.environ.get('NAC_FRAME_HEIGHT', '2160') or '2160')
if (W, H) not in ((3840, 2160), (2560, 1440), (1920, 1080)):
    raise ValueError(f'Unsupported geometry {W}x{H}')
PAIRS = W // 2
PITCH = W * 3
READER_HASHES = {
    '5572a03156cf2d8761c18ed8585b6018158bf4d00c5c21c2a5539d26b9604107',  # CEC flip timing
    'b33d1866070b0dc3076e4b085c71ed8d66e02dab389ddc8b35ac380d32ca1f39',  # daily-20261206-input-curves
    '969cae86baf335343734e810a3fad6e8a84246c7e02c2be5e3034bd3f1d0711c',  # nac daily
    'ee9fe3df1d5107fdeea0c09890347d1c0ed3518ec296d998dc0ca091d3d62d4b',  # archived reference
    '6819e8d4456574e1393e35bc658cb7207b79d935bc80fc61fc1dd911e7dc1a98',  # step3 gamut + 8-bit dither
    'b9d90ffee293c32aea13f3f2ee6524aeb48aa4d9c998c41fc87f0b5bc6824573',  # step4b multires dynamic W/H
    '084f9da8d1cda0e677df1f4e02ddda5c973ab0c4763de8515683829736bc21ea',  # 1080p AFBC 16-row macro-tile alignment
    '675c1394ecee0b54541b2861678e4291ee2c3755a7134e009e9f928500bba3a1',  # candidate-07 dynamic grant pool bound check
    '20d40021af3a9fa4bdf64de82e08eb0cefdc0f8b7dcd2b3466ae2452d87d5e48',  # candidate-08 mid-stream HDCP/VPP handoff check
    'b53324ec7b6302bec5f365b50e92e2fa9ad5a99871934d58d19ee2a14bd8d959',  # candidate-08.2 dual-gear FP32 tetra + cosited 4:2:2
    '8f276003afd76f3708eaa96d9a7c478d0bc91c7d53a8baa7b12e105588ce0d66',  # candidate-08.2 rebuild-aware hysteresis gear recovery
    '333372915c6aa97d7c2289b22e1e18fd864d9e984b78fb41fb0a2cb7eb4cfaa4',  # candidate-08.3 rebuild-aware hysteresis gear recovery
    'a345172819f70b150cbabe294d3d4475884621571e3c64a7f270620df60e50b3',  # candidate-09.0-beta 3-slot dual-engine 3D-LUT live hot-reload
    'c5475c094ee2bcf782e90c0d2e5fc39e3bb068edf9d01acc359834f0bd13e54a',  # full-chain TV-Led RPU 97³ RGBA32F / 81³ RGBA16F + L5 + parity mask
    'e3965d4237cb86f5a4281b7f43d3c38e2242b137d902399bff0201f53cfbef43',  # TV-LED RPU + passthrough toggle finish_frame_stats guard
    '8a5502e1c1584f40c6e023f70d84fbf805b7bcc96278d1cb521a79b1c2cbb477',  # candidate-09.3 on-demand Cortex-A53 scope sampler
}
LIB_SHA = 'fd1c47e6cf77595d14b02eaf0e2716e78b37b476ec29bd9a5e2d32b434ec8fc7'
CLOCK = Path('/sys/kernel/debug/clk/mali/clk_rate')
U,I,P = C.c_uint,C.c_int,C.c_void_p
NAMES=('ramp','noise')
PAIR_READ = '''uniform highp usampler2D source12;
uniform int u_tvledMetaRows;
vec2 normTvledPT(uvec2 pt){
    return clamp((vec2(pt) - 2048.0) * (1.0 / 4096.0) + 0.5, 0.0, 1.0);
}
vec3 readPair(ivec2 p){
    uvec4 v=texelFetch(source12,ivec2(p.x>>1,p.y),0);
#ifdef SOURCE_MATRIX
    if (u_tvledMode != 0) {
        uvec2 pt = (p.y < u_tvledMetaRows) ? (v.xz & ~1u) : v.xz;
        uint ic = (p.x&1)==0 ? v.y : v.w;
        return vec3(normalize12(uvec3(ic,0u,0u)).x, normTvledPT(pt));
    }
#endif
    return normalize12(uvec3((p.x&1)==0?v.y:v.w,v.x,v.z));
}'''
PAIR_READ_COSITED = '''uniform highp usampler2D source12;
uniform int u_tvledMetaRows;
vec2 normTvledPT(uvec2 pt){
    return clamp((vec2(pt) - 2048.0) * (1.0 / 4096.0) + 0.5, 0.0, 1.0);
}
vec3 readPair(ivec2 p){
    int px=p.x>>1;
    uvec4 v0=texelFetch(source12,ivec2(px,p.y),0);
#ifdef SOURCE_MATRIX
    if (u_tvledMode != 0) {
        uvec2 pt0 = (p.y < u_tvledMetaRows) ? (v0.xz & ~1u) : v0.xz;
        if((p.x&1)==0) return vec3(normalize12(uvec3(v0.y,0u,0u)).x, normTvledPT(pt0));
        int maxTvPx=textureSize(source12,0).x-1;
        uvec4 v1=texelFetch(source12,ivec2(min(px+1,maxTvPx),p.y),0);
        uvec2 pt1 = (p.y < u_tvledMetaRows) ? (v1.xz & ~1u) : v1.xz;
        return vec3(normalize12(uvec3(v0.w,0u,0u)).x, (normTvledPT(pt0)+normTvledPT(pt1))*0.5);
    }
#endif
    if((p.x&1)==0) return normalize12(uvec3(v0.y,v0.x,v0.z));
    int maxPx=textureSize(source12,0).x-1;
    uvec4 v1=texelFetch(source12,ivec2(min(px+1,maxPx),p.y),0);
    vec3 e0=normalize12(uvec3(v0.w,v0.x,v0.z));
    vec3 e1=normalize12(uvec3(v0.w,v1.x,v1.z));
    return vec3(e0.x,(e0.yz+e1.yz)*0.5);
}'''
FLOAT_READ = '''uniform highp sampler2D source12;
vec3 readPair(ivec2 p){return texelFetch(source12,p,0).rgb;}'''


def hashfile(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_pixels(name,manifest):
    path=Path(f'{name}-reference.u16')
    if hashfile(path)!=manifest[name]['12']['codes_sha256']:
        raise ValueError('CPU golden input hash')
    return np.memmap(path,'<u2','r',shape=(H,W//2,4))


def upload_reference(api,tex,name,manifest):
    words=source_pixels(name,manifest)
    api('glBindTexture',None,U,U)(0xde1,tex)
    upload=api('glTexSubImage2D',None,U,I,I,I,I,I,U,U,P)
    for row in range(0,H,48):
        chunk=min(48,H-row)
        pair=words[row:row+chunk]
        rgba=np.ones((chunk,W,4),'f4')
        for parity,y in enumerate((1,3)):
            for channel,k in enumerate((y,0,2)):
                rgba[:,parity::2,channel]=pair[:,:,k]/np.float32(4095)
        upload(0xde1,0,0,row,W,chunk,0x1908,0x1406,rgba.ctypes.data)


def compare(a,b):
    hist=np.zeros(1024,'i8')
    for row in range(0,H,48):
        chunk=min(48,H-row)
        av,bv=a[row:row+chunk],b[row:row+chunk]
        worst=np.zeros(av.shape,'i2')
        for shift in (0,10,20):
            ca=((av>>shift)&1023).astype('i2')
            cb=((bv>>shift)&1023).astype('i2')
            np.maximum(worst,np.abs(ca-cb),out=worst)
        hist+=np.bincount(worst.ravel(),minlength=1024)
    return dict(pixels=int(hist.sum()),exact=int(hist[0]),within1=int(hist[:2].sum()),
                over5=int(hist[6:].sum()),maximum=int(np.nonzero(hist)[0][-1]))


def instrument(source,mode,output12=False):
    def change(old,new):
        nonlocal source
        if source.count(old)!=1:
            raise ValueError(f'unexpected release reader around {old[:48]}')
        source=source.replace(old,new)
    if mode!='daily':
        change('                source_program=compile_pass(volume_header+',
               '                normalized_reader=_lookup_reader\n                source_program=compile_pass(volume_header+')
        change('self.tex[0] if self.source_ready else self.input_tex',
               'self.offscreen_input if self.source_ready else self.input_tex')
    if output12:
        start=source.index('def scanout_target(')
        stop=source.index('def check_scanout_target(',start)
        target=source[start:stop]
        dim_pair=('width,height=FRAME_W,H','height=H','FRAME_W') if 'width,height=FRAME_W,H' in target else ('width,height=3840,2160','height=2160','3840')
        for before,after in [('modifier=0):',f'modifier=0, width={dim_pair[2]}, fourcc=b"AB30"):'),
                             (dim_pair[0],dim_pair[1]),
                             ('int.from_bytes(b"AB30","little")','int.from_bytes(fourcc,"little")')]:
            if target.count(before)!=1: raise ValueError('Unexpected DMA-BUF allocator')
            target=target.replace(before,after)
        source=source[:start]+target+source[stop:]
    start=source.index('def resident_loop(')
    stop=source.index('    row = (C.c_ushort',start)
    fence=source[start:stop].replace('def resident_loop(', 'def _replay_fence(',1)
    source=source[:start]+fence+'    return completed_draw\n\n'+source[start:]
    change('                mapping.warm()\n                mapping.prime_unpack()',
           '                _exercise(mapping,lib,dpy,fun,scanout_target,_replay_fence)')
    return source


def exercise(m,lib,dpy,fun,target_factory,fence_factory):
    with ExitStack() as input_resources:
        replay(m,lib,dpy,fun,target_factory,fence_factory,input_resources)


def film_panel(stack, m, api):
    """Run the candidate OSD painter against private memory, with its normal usage updates."""
    from overlay import WaitingOverlay, TABS
    from nac_ll422_panel_buffer import panel_upload, track_paint
    primary=stack.enter_context(tempfile.TemporaryFile())
    primary.truncate(W*H*4)
    root=Path(stack.enter_context(tempfile.TemporaryDirectory()))
    marker=root/'damage'
    os.environ['NIGHT_ARC_PANEL_STATE']=str(root/'menu.json')
    update=panel_upload(stack,api,m,primary.fileno(),(W,H,W*4,0),marker,True)
    state=stack.enter_context(marker.open('r+b',buffering=0))
    shadow=stack.enter_context(mmap.mmap(state.fileno(),0))
    ui=track_paint(WaitingOverlay,state.fileno(),shadow)(primary.fileno(),W,H,W*4,0)
    stack.callback(ui.fb.close)
    ui.view='menu'
    ui.tab=TABS.index('画面处理')
    ui.reload()
    ui.draw()
    if not update(True) or getattr(m,'panel_skipped',False):
        raise RuntimeError('Private OSD failed to upload')
    stop=threading.Event()
    errors=[]
    def refresh():
        try:
            while not stop.wait(1):
                if ui.refresh_usage():
                    ui.draw_usage()
        except Exception as exc:
            errors.append(exc)
    thread=threading.Thread(target=refresh)
    thread.start()
    stack.callback(thread.join)
    stack.callback(stop.set)
    def update_frame(frame):
        if errors:
            raise RuntimeError('OSD painter failed') from errors[0]
        size=update(True)
        if getattr(m,'panel_skipped',False):
            raise RuntimeError('Private OSD hidden during film replay')
        return size or 0
    return update_frame


def replay(m,lib,dpy,fun,target_factory,fence_factory,input_resources):
    def api(name,ret,*args): return fun(lib,name,ret,list(args))
    def ext(name,ret,*args): return fun(m.api,name,ret,list(args))
    maps={Path(s.split(maxsplit=5)[5].strip()).resolve() for s in Path('/proc/self/maps').read_text().splitlines()
          if 'libplacebo.so.' in s}
    if maps!={(args.release/'libplacebo.so.387').resolve()}:
        raise RuntimeError(f'Unexpected loaded lib {maps}')
    if not (m.direct_pairs and m.live_volume and m.native_metadata is not None):
        raise RuntimeError('Expected native statistics and live 81-cubed mapping')
    if args.film:
        film=json.loads(Path(f'film-{args.film}.json').read_text())
        if film['scene']!=args.film: raise ValueError('Wrong scene manifest')
        if (film.get('layout')=='t7-native-ll422')!=args.native_slot:
            raise ValueError('Movie layout differs from the selected unpacker')
        manifest=film['frames']
        names=tuple(str(i) for i in range(51,61))
    else:
        manifest=json.loads(Path('manifest.json').read_text())
        names=('ordinary','vp') if args.native_slot else NAMES
    depth=10 if args.mode=='daily' else 12
    bind=api('glBindTexture',None,U,U)
    storage=api('glTexStorage2D',None,U,I,U,I,I)
    def texture(fmt,width):
        tex=U()
        api('glGenTextures',None,I,P)(1,C.byref(tex))
        bind(0xde1,tex.value)
        storage(0xde1,1,fmt,width,H)
        for key in (0x2800,0x2801):
            api('glTexParameteri',None,U,U,I)(0xde1,key,0x2600)
        return tex.value
    complete=fence_factory(lib,dpy,None,m.error)
    m.active(0x84c0)
    inputs={}
    carriers={}
    carrier_fd=None
    seeded=None
    def seed_carrier(name):
        nonlocal seeded
        data=carriers[name]
        with mmap.mmap(carrier_fd,len(data),access=mmap.ACCESS_WRITE) as buf:
            fcntl.ioctl(carrier_fd,0x40086200,struct.pack("=Q",2))
            try:
                buf[:]=data
            finally:
                fcntl.ioctl(carrier_fd,0x40086200,struct.pack("=Q",6))
        seeded=name
    if args.mode=='ref':
        m.offscreen_input=texture(0x8814,W)
    else:
        for name in names:
            size=W*H*depth//4
            data=(sys.stdin.buffer.read(size) if args.film else Path(f'{name}-{depth}.carrier').read_bytes())
            if len(data)!=size: raise ValueError(f'Incomplete input {name}')
            if hashlib.sha256(data).hexdigest()!=manifest[name][str(depth)]['carrier_sha256']:
                raise ValueError('carrier hash')
            if args.native_slot:
                from nac_ll422_import import import_native_slot
                carriers[name]=data
                resident_film=args.film and not args.stream_film_slot
                if carrier_fd is None or resident_film:
                    alloc=bytearray(struct.pack("=QIIQ",size,0,os.O_RDWR|os.O_CLOEXEC,0))
                    heap_name=args.film_heap if args.film else 'heap-codecmm'
                    with open('/dev/dma_heap/'+heap_name,"rb",buffering=0) as heap:
                        fcntl.ioctl(heap,0xC0184800,alloc,True)
                    carrier_fd=struct.unpack_from("=I",alloc,8)[0]
                    input_resources.callback(os.close,carrier_fd)
                    def proc(name,result,*params):
                        return scope["gpuproc"](lib,name,result,list(params))
                    native_tex=input_resources.enter_context(import_native_slot(proc,dpy,carrier_fd,PITCH,H))
                    if resident_film:
                        seed_carrier(name)
                        del carriers[name]
                inputs[name]=native_tex
            else:
                inputs[name]=texture(0x8058,W*depth//16)
                api('glTexSubImage2D',None,U,I,I,I,I,I,U,U,P)(0xde1,0,0,0,W*depth//16,H,0x1908,0x1401,data)
            del data
        if args.film and sys.stdin.buffer.read(1):
            raise ValueError('Unexpected trailing movie input')
        if args.mode=='pair':
            m.offscreen_input=texture(0x8d76,W//2)
            if args.native_slot:
                body=Path('nac-ll422-tunnel-two-pairs.comp' if args.two_pairs else 'nac-ll422-tunnel.comp').read_text()
                if args.unpack_group:
                    gx,gy=map(int,args.unpack_group.split('x'))
                    layout='local_size_x=16, local_size_y=8'
                    if body.count(layout)!=1 or W//4%gx or H%gy:
                        raise ValueError('Unpack layout does not cover the full native frame')
                    body=body.replace(layout,f'local_size_x={gx}, local_size_y={gy}')
            else:
                body=Path('12.comp').read_text()
                store=body.index('void storePair(')
                body=body[:store]+'''void storePair(ivec2 p,uvec2 a,uvec2 b){
                imageStore(decoded,ivec2(p.x>>1,p.y),uvec4(a,b));
            }
'''+body[body.index('void main()',store):]
            sh=scope['shader'](lib,0x91b9,'#version 310 es\nprecision highp float; precision highp int;\n'+body)
            pr=api('glCreateProgram',U)()
            api('glAttachShader',None,U,U)(pr,sh)
            api('glLinkProgram',None,U)(pr)
            linked=I()
            api('glGetProgramiv',None,U,U,P)(pr,0x8b82,C.byref(linked))
            if not linked.value: raise RuntimeError('Pair unpack link')
    if depth==12:
        if not ext('nac_probe_input12',I,P,U,I)(m.ctx,m.offscreen_input,args.mode=='pair'):
            raise RuntimeError('lib wrap failed')
        if args.mode=='pair':
            m.submit_peak=ext('nac_probe_pair_peak',I,P)
    # Assumed PQ BT.2020 NC, limited slot range, no authored HDR metadata.
    # LLDV wire interpretation must be determined from the real-input experiment.
    record=bytearray(72)
    record[:2]=bytes((1,0x63))
    if args.film and not args.native_slot:
        # Same fixture's authored mastering peak as replay-afbc-film.py.
        drm=bytearray.fromhex('87011a000200')+bytearray(24)
        struct.pack_into('<H',drm,22,1000)
        drm[3]=-sum(drm)%256
        record[2]=1
        record[4:34]=drm
    m.set_hdmi_source(bytes(record))
    m.reset(m.ctx)
    m.scene_key=None
    m.finish()
    if m.error(): raise RuntimeError('GL initialization')
    original=m.fb[1]
    pixels=np.empty((H,W),dtype='<u4') if args.verify or args.film else None
    read=api('glReadPixels',None,I,I,I,I,U,U,P)
    def read_target(fb):
        m.bindfb(0x8ca8,fb)
        read(0,0,W,H,0x1908,0x8368,pixels.ctypes.data)
        if m.error(): raise RuntimeError('AB30 read')
        return hashlib.sha256(pixels).hexdigest()
    with ExitStack() as stack:
        if args.wire_carrier:
            m.write_carrier=True
            if args.pair_share:
                from nac_ll422_carrier import prepare_pair_target
                options={'discard_old':True} if args.discard_old else {}
                prepare_pair_target(stack,m,api,scope['shader'],lib,**options)
            panel=update_panel=None
            if args.film_oracle:
                from nac_ll422_carrier_check import test_panel
                panel,paint=test_panel(stack,m,api,True,True,True)
                paint(0)
            elif args.film and args.panel_check and args.native_slot:
                update_panel=film_panel(stack,m,api)
            elif args.panel_check:
                from nac_ll422_carrier_check import test_panel
                panel,update_panel=test_panel(stack,m,api,args.panel_upload,args.skip_cleared,args.cached_panel)
            if args.verify:
                from nac_ll422_carrier_check import CarrierCheck
                carrier_check=CarrierCheck(stack,m,api,texture)
        if args.output12:
            from sdr422_output_probe import OutputProbe
            probe=OutputProbe(stack,m,lib,dpy,api,scope,target_factory,texture)
            targets=[probe.float_fb]*2
        else:
            # This offscreen check waits for the output fence before each read.
            # Reuse one AFBC target while the live menu owns its normal buffers.
            target_count=1 if args.native_slot and (args.verify or args.wire_carrier) else 2
            targets=[stack.enter_context(target_factory(lib,dpy,'heap-codecmm',0x0800000000000062))[0] for _ in range(target_count)]
        if args.mode=='ref':
            ref=ext('nac_probe_ref_create',P,P)(m.ctx)
            if not ref: raise RuntimeError('full lib renderer creation')
            stack.callback(ext('nac_probe_ref_destroy',None,P),ref)
            full_tex=texture(0x8814,W)
            full_fb=U()
            api('glGenFramebuffers',None,I,P)(1,C.byref(full_fb))
            m.bindfb(0x8d40,full_fb.value)
            api('glFramebufferTexture2D',None,U,U,U,U,I)(0x8d40,0x8ce0,0xde1,full_tex,0)
            if api('glCheckFramebufferStatus',U,U)(0x8d40)!=0x8cd5:
                raise RuntimeError('full precision reference framebuffer')
        rows=[]
        if args.film:
            blocks=[('warm',names),(str(args.film),[names[i%10] for i in range(args.frames)])]
        elif args.verify:
            sequence=[names[0],names[0],names[1],names[1],names[0]]
            blocks=[('verify',sequence)]
        else:
            blocks=[(n,[n]*(args.frames+10)) for n in names]
            if not args.native_slot:
                blocks.append(('alternating',[names[i%2] for i in range(args.frames+10)]))
            if args.reverse: blocks.reverse()
        previous=None
        native_probe=None
        if args.native_slot and args.verify and args.mode=='pair' and not (args.output12 or args.wire_carrier):
            native_probe=U()
            api('glGenFramebuffers',None,I,P)(1,C.byref(native_probe))
            stack.callback(api('glDeleteFramebuffers',None,I,P),1,C.byref(native_probe))
            decoded=np.empty((H,W//2,4),dtype='<u2')
        for label,seq in blocks:
            m.reset(m.ctx)
            m.scene_key=None
            origin=time.monotonic_ns()
            for j,name in enumerate(seq):
                if args.mode=='ref' and name!=previous:
                    m.active(0x84c0)
                    upload_reference(api,m.offscreen_input,name,manifest)
                    m.finish()
                if carriers and seeded!=name:
                    seed_carrier(name)
                previous=name
                target=targets[j%len(targets)]
                m.fb[1]=target
                if inputs: m.input_tex=inputs[name]
                m.restore()
                if not args.verify:
                    wait=(origin+j*1001000000000//24000-time.monotonic_ns())/1e9
                    if wait>0: time.sleep(wait)
                freq=int(CLOCK.read_text())
                if abs(freq-args.expected_gpu_mhz*1_000_000)>100_000:
                    raise RuntimeError(f'Expected {args.expected_gpu_mhz} MHz, Mali clock is {freq} Hz')
                if args.stages:
                    m.stage_stamps={}
                    m.trace_first_map=False
                if args.film_profile:
                    m.profile_pair=True
                    def mark_stage(label):
                        if label in ('volume_ready','pair_ready'):
                            m.finish()
                        m.stage_stamps[label]=time.monotonic_ns()
                    m.stage_mark=mark_stage
                start=time.monotonic_ns()
                panel_bytes=0
                if args.wire_carrier and update_panel:
                    panel_bytes=update_panel(j) or 0
                if args.mode=='daily':
                    m.unpack_source()
                elif args.mode=='pair':
                    m.active(0x84c0)
                    bind(0xde1,m.input_tex)
                    m.program(pr)
                    m.bind_unpack_image(0,m.offscreen_input,0,0,0,0x88b9,0x8d76)
                    if args.unpack_group:
                        m.dispatch_unpack(W//4//gx,H//gy,1)
                    else:
                        m.dispatch_unpack(W//(32 if args.native_slot and not args.two_pairs else 64),H//8,1)
                    m.unpack_barrier(0x428)
                    m.source_ready=True
                    m.restore()
                else:
                    m.source_ready=True
                with complete(None if args.film_profile else m.queue_frame_stats) as (_, _, observed):
                    input_done=observed
                if args.film_profile:
                    m.queue_frame_stats()
                if native_probe is not None:
                    # Simulate immediate producer reuse of this same fd. All later
                    # statistics, LUT drawing and readback must see the private copy.
                    seed_carrier(names[1] if name==names[0] else names[0])
                m.map_pairs(4,0,3)
                with complete(): pass
                end=time.monotonic_ns()
                if m.error(): raise RuntimeError('frame GL error')
                row=dict(block=label,j=j,name=name,clock_hz=freq,total_ms=(end-start)/1e6,
                         rebuilt=bool(m.table_rebuilt))
                if args.film and args.native_slot:
                    row['osd_bytes']=panel_bytes
                    row['input_heap']=args.film_heap
                    row['input_slots']=1 if args.stream_film_slot else len(names)
                if args.stages:
                    ready=m.stage_stamps['statistics_ready']
                    row['phases_ms']=[(input_done-start)/1e6,(ready-input_done)/1e6,(end-ready)/1e6]
                if args.film_profile:
                    bounds=[start,input_done,ready,m.stage_stamps['bake_start'],
                            m.stage_stamps['volume_ready'],m.stage_stamps['pair_ready'],end]
                    if bounds!=sorted(bounds):
                        raise RuntimeError('Out of order film stage fences')
                    row['completed_ms']=[(b-a)/1e6 for a,b in zip(bounds,bounds[1:])]
                if args.film_oracle:
                    row['stats']=list(m.native_metadata)
                    row['output_sha256']=read_target(target)
                if args.film and j==len(seq)-1:
                    row['last_stats']=list(m.native_metadata)
                    row['last_output_sha256']=read_target(target)
                if args.wire_carrier and args.verify:
                    row['stats']=list(m.native_metadata)
                    row['afbc12']=carrier_check.verify(target,panel)
                elif args.output12:
                    row['stats']=list(m.native_metadata)
                    row['output12']=probe.verify()
                elif args.verify:
                    row['stats']=list(m.native_metadata)
                    row['hash']=read_target(target)
                    if native_probe is not None:
                        m.bindfb(0x8ca8,native_probe.value)
                        api('glFramebufferTexture2D',None,U,U,U,U,I)(0x8ca8,0x8ce0,0x0de1,m.offscreen_input,0)
                        if api('glCheckFramebufferStatus',U,U)(0x8ca8)!=0x8cd5:
                            raise RuntimeError('private 12-bit framebuffer incomplete')
                        read(0,0,W//2,H,0x8d99,0x1403,decoded.ctypes.data)
                        row['decoded_sha256']=hashlib.sha256(decoded).hexdigest()
                        if m.error() or row['decoded_sha256']!=manifest[name]['12']['codes_sha256']:
                            raise RuntimeError('GPU copy differs from HDMI wire codes after carrier reuse')
                        row['overwritten_with']=seeded
                    path=Path(f'pair-{j}.ab30')
                    if args.mode=='pair':
                        pixels.tofile(path)
                    elif args.mode=='ref':
                        other=np.memmap(path,'<u4','r',shape=(H,W))
                        row['pair_vs_ref81']=compare(other,pixels)
                        six=(C.c_float*6)()
                        if not ext('nac_probe_full',I,P,P,U,P)(ref,m.ctx,full_tex,six):
                            raise RuntimeError('full lib render failed')
                        m.bindfb(0x8ca8,full_fb.value)
                        m.bindfb(0x8ca9,target)
                        m.disable(0x0c11)
                        m.disable(0x0bd0)
                        api('glBlitFramebuffer',None,I,I,I,I,I,I,I,I,U,U)(0,0,W,H,0,0,W,H,0x4000,0x2600)
                        if m.error(): raise RuntimeError('full precision to AB30')
                        row['full_stats']=list(six)
                        row['full_hash']=read_target(target)
                        row['pair_vs_full']=compare(other,pixels)
                rows.append(row)
            print('completed',args.mode,label,len(seq),flush=True)
        m.fb[1]=original
        m.restore()
    Path(args.result).write_text(json.dumps(rows,allow_nan=False))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('release',type=Path)
    parser.add_argument('mode',choices=['daily','pair','ref'])
    parser.add_argument('result')
    parser.add_argument('--verify',action='store_true')
    parser.add_argument('--native-slot',action='store_true',
                        help='use the wire-derived chart and T7 native byte layout via a private DMA-BUF')
    parser.add_argument('--two-pairs',action='store_true',help='decode two adjacent pairs from three aligned carrier words')
    parser.add_argument('--unpack-group',choices=['64x2','32x4','8x16','8x8','32x8','16x16','4x16'])
    parser.add_argument('--output12',action='store_true',help='verify packed SDR 12-bit output in a private linear DMA-BUF')
    parser.add_argument('--wire-carrier',action='store_true',help='write HDMI 4:2:2 transport bytes directly in the final AFBC draw')
    parser.add_argument('--pair-share',action='store_true',help='share mapped colors within an aligned 4:2:2 pixel pair')
    parser.add_argument('--panel-check',action='store_true',help='blend a known premultiplied menu before 4:2:2 subsampling')
    parser.add_argument('--panel-tiles',action='store_true',help='clip the panel shader to its rectangle in the pair framebuffer')
    parser.add_argument('--panel-upload',action='store_true',help='exercise the playback CPU mapping and menu damage notifications')
    parser.add_argument('--skip-cleared',action='store_true',help='skip blending an explicitly cleared test panel')
    parser.add_argument('--cached-panel',action='store_true',help='upload changed tiles from cached foreground pixels')
    parser.add_argument('--reuse-equal',action='store_true',help='reuse the lookup only for identical 12-bit Y within a pair')
    parser.add_argument('--reverse',action='store_true')
    parser.add_argument('--stages',action='store_true',help='observe existing input fence and statistics-ready boundary')
    parser.add_argument('--frames',type=int,default=120)
    parser.add_argument('--expected-gpu-mhz',type=int,choices=(800,900),default=800,
                        help='reject frames at any other Mali rate; does not change the clock')
    parser.add_argument('--film-heap',choices=['system','heap-codecmm'],default='system')
    parser.add_argument('--film-profile',action='store_true',help='separate GPU stages with diagnostic completion barriers')
    parser.add_argument('--discard-old',action='store_true',help='invalidate the pair and output targets before their complete overwrite')
    parser.add_argument('--film-oracle',action='store_true',help='hash each output with a deterministic open overlay outside the timed interval')
    parser.add_argument('--stream-film-slot',action='store_true',
                        help='reuse one native DMA-BUF, replacing its bytes before each measured interval')
    parser.add_argument('--film',type=int,choices=[35,90,155],
                        help='read ten verified 4K carriers in frame order from stdin before timing')
    args=parser.parse_args()
    if args.unpack_group and not args.two_pairs:
        parser.error('unpack geometry requires the native two-pair kernel')
    if args.discard_old and not args.pair_share:
        parser.error('discard-old requires the complete pair and output draws')
    if (args.film_profile or args.film_oracle) and not (args.film and args.stages and args.native_slot and args.cached_panel and args.pair_share):
        parser.error('film probes need the native film pipeline, stage marks and cached panel')
    if args.native_slot and args.mode=='daily':
        parser.error('native slot replay requires pair or ref')
    if args.stream_film_slot and not (args.native_slot and args.film):
        parser.error('stream-film-slot requires a native film workload')
    if args.two_pairs and not (args.native_slot and args.mode=='pair'):
        parser.error('two-pairs requires native-slot pair input')
    if args.output12 and (not args.verify or args.mode!='pair' or args.film):
        parser.error('output12 requires pair --verify on the known chart frames')
    if args.wire_carrier and (args.mode!='pair' or args.output12):
        parser.error('wire-carrier requires the 12-bit pair mapper')
    if (args.pair_share or args.panel_check) and not args.wire_carrier:
        parser.error('pair-share and panel-check require wire-carrier')
    if args.panel_upload and not args.panel_check:
        parser.error('panel-upload requires panel-check')
    if args.cached_panel and not args.panel_upload:
        parser.error('cached-panel requires panel-upload')
    if args.reuse_equal and not args.pair_share:
        parser.error('reuse-equal requires pair-share')
    if args.skip_cleared and not (args.panel_upload and args.panel_tiles):
        parser.error('skip-cleared requires panel-upload and panel-tiles')
    if args.panel_tiles and not (args.panel_check and args.pair_share):
        parser.error('panel-tiles requires panel-check and pair-share')
    if args.film and (args.verify or args.mode=='ref' or args.reverse or args.frames<10):
        parser.error('film mode requires a timed daily/pair run of at least ten frames')
    if args.mode=='ref' and not args.verify: parser.error('reference is verification only')
    release=args.release
    reader=release/'foreground-reader.py'
    if hashfile(reader) not in READER_HASHES or hashfile(release/'libplacebo.so.387')!=LIB_SHA:
        raise ValueError('release fingerprint')
    sys.path.insert(0,str(release))
    import backend
    with tempfile.TemporaryDirectory() as private:
        screen=Path(private)/'screen'
        backend.CONFIG_DIR=Path(private)
        backend.calibration_path=lambda:screen
        for k,v in [('peak','100'),('black','0.005'),('curve','spline'),('gamma','1.00')]:
            backend.save_calibration(screen,k,v)
        os.environ.update(NIGHT_ARC_MAP=str(release/'night-arc-map.so' if args.mode=='daily' else Path.cwd()/'chain.so'),
                          NIGHT_ARC_MAP_CHECK='1', NIGHT_ARC_MAP_MODE='atlas', NIGHT_ARC_LIVE_VOLUME='1',
                          NIGHT_ARC_NATIVE_PEAK='1',NIGHT_ARC_EARLY_NATIVE_STATS='1',
                          NIGHT_ARC_VOLUME_COPY='direct-queued',NIGHT_ARC_OUTPUT_PROFILE='sdr-bt2020',
                          NIGHT_ARC_SHADER_CACHE=str(release/'shader-cache.bin'))
        sys.argv=[str(reader),private,'1','queue']
        lookup=FLOAT_READ
        if args.mode=='pair':
            adapter=C.CDLL(os.environ['NIGHT_ARC_MAP'])
            adapter.nac_probe_normalizer.restype=C.c_char_p
            lookup=adapter.nac_probe_normalizer().decode()+PAIR_READ
        scope=dict(__name__='__main__',__file__=str(reader),_exercise=exercise,_lookup_reader=lookup)
        source=instrument(reader.read_text(),args.mode,args.output12)
        if args.wire_carrier:
            from nac_ll422_carrier import instrument_carrier,carrier_shader
            primaries=os.environ.get("NAC_SDR_PRIMARIES","bt2020")
            scope['_carrier_shader']=lambda atlas:carrier_shader(atlas,args.pair_share,args.panel_check,args.reuse_equal,primaries)
            scope['_video_carrier_shader']=lambda atlas:carrier_shader(atlas,True,False,args.reuse_equal,primaries)
            source=instrument_carrier(source,args.panel_tiles)
        exec(compile(source,str(reader),'exec'),scope)
