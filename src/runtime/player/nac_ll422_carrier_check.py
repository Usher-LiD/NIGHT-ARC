"""Read a private AFBC target and compare against the same LUT drawn to RGBA32F."""
import ctypes as C
import hashlib
import mmap
from pathlib import Path
import tempfile
import numpy as np

from sdr422_output_probe import H, W, reference


def test_panel(stack,m,api,upload=False,skip_cleared=False,cached=False):
    from nac_ll422_carrier import bind_panel
    # An odd left edge exercises pairs straddling video and panel. The
    # rectangle matches the foreground panel at the active output resolution.
    scale=2 if W>=3840 else 1
    w,h=1440*scale,324*scale
    x=min(48*scale,max(0,W-720*scale))-1
    y=H-h-48*scale
    usage_row=586 if h==648 else 256*scale
    palette=np.array([[0,0,0,0],[13,25,38,160],[69,103,119,215],[231,240,251,255]],np.uint8)
    yy,xx=np.ogrid[:h,:w]
    rgba=np.ascontiguousarray(palette[(xx//17 + yy//29 + ((yy%29)==0))%4])
    if upload:
        from nac_ll422_panel_buffer import panel_upload,track_paint
        x+=1
        root=Path(stack.enter_context(tempfile.TemporaryDirectory()))
        primary=stack.enter_context(tempfile.TemporaryFile())
        primary.truncate(W*H*4)
        memory=stack.enter_context(mmap.mmap(primary.fileno(),W*H*4))
        update=panel_upload(stack,api,m,primary.fileno(),(W,H,W*4,0),root/"damage",cached)
        state=stack.enter_context((root/"damage").open("r+b",buffering=0))
        shadow=stack.enter_context(mmap.mmap(state.fileno(),0)) if cached else None
        staged=rgba.copy()
        class Painter:
            fb=memory
            pitch=W*4
            def paint(self,im):
                for row in range(h):
                    start=((y+row)*W+x)*4
                    self.fb[start:start+w*4]=im[row][:,[2,1,0,3]].tobytes()
            def clear_panel(self):
                self.paint(np.zeros_like(rgba))
            def draw_usage(self):
                for row in range(usage_row,h):
                    start=((y+row)*W+x)*4
                    self.fb[start:start+w*4]=staged[row][:,[2,1,0,3]].tobytes()
        painter=track_paint(Painter,state.fileno(),shadow)()
        def change(frame):
            if frame==1:
                painter.clear_panel()
                staged.fill(0)
            elif frame==2:
                staged[usage_row:]=rgba[usage_row:]
                if skip_cleared:
                    painter.paint(staged)
                painter.draw_usage()
            elif frame==0 or frame==3:
                staged[:]=rgba
                painter.paint(rgba)
            update(skip_cleared)
            if skip_cleared and bool(getattr(m,"panel_skipped",False))!=(frame==1):
                raise RuntimeError("Panel visibility differs from the completed CPU paint")
        return (x,y,staged),change
    U,I,P=C.c_uint,C.c_int,C.c_void_p
    tex=U()
    api("glGenTextures",None,I,P)(1,C.byref(tex))
    stack.callback(api("glDeleteTextures",None,I,P),1,C.byref(tex))
    m.active(0x84c3)
    m.bind(0xde1,tex.value)
    api("glTexStorage2D",None,U,I,U,I,I)(0xde1,1,0x8058,w,h)
    api("glTexSubImage2D",None,U,I,I,I,I,I,U,U,P)(0xde1,0,0,0,w,h,0x1908,0x1401,rgba.ctypes.data)
    for key in (0x2800,0x2801):
        api("glTexParameteri",None,U,U,I)(0xde1,key,0x2600)
    bind_panel(m,api,tex.value,(x,y,w,h))
    return (x,y,rgba),None


class CarrierCheck:
    def __init__(self, stack, m, api, texture):
        self.m, self.api = m, api
        tex, fb = C.c_uint(texture(0x8814, W)), C.c_uint()
        self.read = api("glReadPixels", None, *([C.c_int]*4), C.c_uint, C.c_uint, C.c_void_p)
        api("glGenFramebuffers", None, C.c_int, C.c_void_p)(1, C.byref(fb))
        stack.callback(api("glDeleteTextures", None, C.c_int, C.c_void_p), 1, C.byref(tex))
        stack.callback(api("glDeleteFramebuffers", None, C.c_int, C.c_void_p), 1, C.byref(fb))
        self.fb = fb.value
        m.bindfb(0x8d40, self.fb)
        api("glFramebufferTexture2D", None, *([C.c_uint]*4), C.c_int)(0x8d40,0x8ce0,0xde1,tex.value,0)
        if api("glCheckFramebufferStatus", C.c_uint, C.c_uint)(0x8d40) != 0x8cd5:
            raise RuntimeError("Missing floating-point reference target")

    def verify(self, target, panel=None):
        m = self.m
        m.fb[1] = self.fb
        m.source_ready = True
        m.write_carrier = False
        try:
            m.fixed_lookup(1)
            m.finish()
        finally:
            m.fb[1] = target
            m.source_ready = False
            m.write_carrier = True
            m.restore()
        hist = np.zeros((4, 4), dtype=np.int64)
        mismatches = np.zeros(4, dtype=np.int64)
        maximum = farthest = 0.
        digest = hashlib.sha256()
        linear = hashlib.sha256()
        for y in range(0, H, 24):
            floats = np.empty((24,W,4), np.float32)
            packed = np.empty((24,W), np.uint32)
            m.bindfb(0x8ca8, self.fb)
            self.read(0,y,W,24,0x1908,0x1406,floats.ctypes.data)
            m.bindfb(0x8ca8, target)
            self.read(0,y,W,24,0x1908,0x8368,packed.ctypes.data)
            if m.error() or not np.isfinite(floats).all() or (packed >> 30 != 3).any():
                raise RuntimeError("Reference or AFBC readback failed")
            hi_c, hi_y, lo = ((packed >> shift) & 255 for shift in (2,12,22))
            cc, yy = hi_c*16 + lo//16, hi_y*16 + lo%16
            got = np.stack((cc[:,::2],yy[:,::2],cc[:,1::2],yy[:,1::2]),-1).reshape(-1,4)
            rgb=np.clip(floats[:,:,:3].astype(np.float64),0,1)
            if panel:
                x0,y0,bitmap=panel
                a,b=max(y,y0),min(y+24,y0+len(bitmap))
                if a<b:
                    ui=bitmap[a-y0:b-y0].astype(np.float64)/255.
                    view=rgb[a-y:b-y,x0:x0+bitmap.shape[1]]
                    view[:]=view*(1.-ui[:,:,3:])+ui[:,:,:3]
            exact = reference(rgb)
            diff = abs(got.astype(np.int32) - np.rint(exact).astype(np.int32))
            bad = diff != 0
            maximum = max(maximum, int(diff.max()))
            if bad.any():
                farthest = max(farthest,float(abs(exact[bad] % 1 - .5).max()))
            digest.update(got.astype("<u2").tobytes())
            words = got.reshape(-1,2)
            lo, hi = words[:,0], words[:,1]
            linear.update(np.stack((lo, (lo>>8) | (hi<<4), hi>>4),-1).astype("u1").tobytes())
            mismatches += bad.sum(0)
            for i in range(4):
                hist[i] += np.bincount(got[:,i] & 3, minlength=4)
        m.restore()
        if maximum > 1 or farthest > .002:
            raise RuntimeError(f"Unexpected component mismatch {mismatches}, max {maximum}, distance {farthest}")
        return dict(components=["Cb","Y0","Cr","Y1"], pairs=W*H//2,
                    mismatches=mismatches.tolist(), max_error=int(maximum),
                    max_distance_from_half=farthest, residue_hist=hist.tolist(), sha256=digest.hexdigest(),
                    linear_reference_sha256=linear.hexdigest())
