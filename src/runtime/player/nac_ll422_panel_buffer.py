"""Share OSD damage notifications. Copy only UI pixels from the regular CPU mapping."""
import ctypes as C
import fcntl
import mmap
import os
import struct


ALLOWED_PANEL_GEOMETRIES = ((3840, 2160), (2560, 1440), (1920, 1080))


def panel_rect(width, height):
    scale = 2 if width >= 3840 else 1
    w, h = 1632 * scale, 528 * scale
    x = min(48 * scale, max(0, width - 720 * scale))
    w = min(w, width - x)
    y = height - h - 48 * scale
    return x, y, w, h, scale


def track_paint(base, state_fd,shadow=None):
    class Panel(base):
        def changed(self, which, draw, *args, visible=None):
            if getattr(self,"_tracking_panel",False):
                return draw(*args)
            fcntl.flock(state_fd,fcntl.LOCK_EX)
            try:
                self._tracking_panel=True
                if shadow is None:
                    draw(*args)
                else:
                    from nac_ll422_panel_shadow import PanelWrites
                    rect = (self.x, self.y, self.paint_width, self.h) if hasattr(self, "paint_width") else None
                    writes=PanelWrites(self.fb,self.pitch,shadow,rect=rect)
                    self.fb=writes
                    try:
                        draw(*args)
                    finally:
                        self.fb=writes.primary
                    writes.publish()
                offset=8*which
                generation=struct.unpack("=Q",os.pread(state_fd,8,offset))[0]
                os.pwrite(state_fd,struct.pack("=Q",generation+1),offset)
                if visible is not None:
                    os.pwrite(state_fd,struct.pack("=Q",int(visible)),16)
            finally:
                self._tracking_panel=False
                fcntl.flock(state_fd,fcntl.LOCK_UN)

        def paint(self,im):
            v_now = getattr(self, "view", "menu")
            v_code = 0 if v_now == "hidden" else (2 if v_now == "mini_hud" else 1)
            self.changed(0,super().paint,im,visible=v_code)

        def clear_panel(self):
            self.changed(0,super().clear_panel,visible=0)

        def draw_usage(self):
            self.changed(1,super().draw_usage)

        def draw_scope(self):
            v_code = 2 if getattr(self, "view", "menu") == "mini_hud" else 1
            self.changed(0,super().draw_scope,visible=v_code)
    return Panel


def panel_upload(stack,api,m,drm,geometry,marker,cached=False):
    from nac_ll422_carrier import bind_panel
    width,height,pitch,offset=geometry
    if (width,height) not in ALLOWED_PANEL_GEOMETRIES or pitch!=width*4:
        raise ValueError(f"Unexpected ARGB primary geometry {width}x{height} pitch={pitch}")
    # The primary is the front end's own dumb buffer. Use the very same CPU
    # mapping as its painter. No GEM export, imported attachment or extra DMA-BUF.
    state=stack.enter_context(marker.open("x+b",buffering=0))
    state.write(struct.pack("=3Q",0,0,1))
    x,y,w,h,scale=panel_rect(width,height)
    if cached:
        from nac_ll422_panel_shadow import PIXELS,TH,TW,rectangles
        cols=(w+TW-1)//TW
        rows=(h+TH-1)//TH
        versions_struct=struct.Struct(f"={cols*rows}Q")
        shadow_size=PIXELS+4*w*h
        state.truncate(shadow_size)
        mem=stack.enter_context(mmap.mmap(state.fileno(),shadow_size))
    else:
        mem=stack.enter_context(mmap.mmap(drm,pitch*height,offset=offset))
    U,I,P=C.c_uint,C.c_int,C.c_void_p
    tex=U()
    api("glGenTextures",None,I,P)(1,C.byref(tex))
    stack.callback(api("glDeleteTextures",None,I,P),1,C.byref(tex))
    m.active(0x84c3)
    m.bind(0xde1,tex.value)
    api("glTexStorage2D",None,U,I,U,I,I)(0xde1,1,0x8058,w,h)
    for key,val in ((0x2800,0x2600),(0x2801,0x2600),(0x8e42,0x1905),(0x8e44,0x1903)):
        api("glTexParameteri",None,U,U,I)(0xde1,key,val)
    bind_panel(m,api,tex.value,(x,y,w,h),width=width,height=height)
    m.panel_mode=1
    m.panel_skipped=False
    mini_w=min(w,576*scale)
    mini_top_off=min(max(0,h-192*scale),336*scale)
    mini_h=min(h-mini_top_off,192*scale)
    mini_rect=(x,y+mini_top_off,mini_w,mini_h)
    mini_origin=(0,mini_top_off)
    last=versions=None
    store=api("glPixelStorei",None,U,I)
    upload=api("glTexSubImage2D",None,U,I,I,I,I,I,U,U,P)
    usage_row=452*scale
    def update(skip_cleared=False):
        nonlocal last,versions
        try:
            fcntl.flock(state,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            current=struct.unpack("=3Q",os.pread(state.fileno(),24,0))
            vis_code=int(current[2])
            if skip_cleared and vis_code==0:
                want_mode=0
            elif vis_code==2:
                want_mode=2
            else:
                want_mode=1
            skip=(want_mode==0)
            if want_mode!=getattr(m,"panel_mode",1) or skip!=getattr(m,"panel_skipped",False):
                if want_mode==0:
                    bind_panel(m,api,tex.value,(0,0,0,0),width=width,height=height)
                elif want_mode==2:
                    bind_panel(m,api,tex.value,mini_rect,origin=mini_origin,width=width,height=height)
                else:
                    bind_panel(m,api,tex.value,(x,y,w,h),width=width,height=height)
                m.panel_mode=want_mode
                m.panel_skipped=skip
                last=None
                versions=None
            if skip:
                return
            if current==last:
                return
            if cached:
                latest=versions_struct.unpack_from(mem,24)
                regions=rectangles(versions,latest,w=w,h=h)
                origin,stride=PIXELS,w*4
            else:
                row=0 if last is None or current[0]!=last[0] else usage_row
                regions=[(0,row,w,h-row)]
                origin,stride=y*pitch+x*4,pitch
            m.active(0x84c3)
            m.bind(0xde1,tex.value)
            store(0x0cf2,stride//4)
            try:
                for left,top,rw,rh in regions:
                    address=C.addressof(C.c_ubyte.from_buffer(mem,origin+top*stride+left*4))
                    upload(0xde1,0,left,top,rw,rh,0x1908,0x1401,address)
            finally:
                store(0x0cf2,0)
                m.active(0x84c0)
            if m.error():
                raise RuntimeError("OSD texture update failed")
            last=current
            if cached:
                versions=latest
            return sum(rw*rh*4 for _,_,rw,rh in regions)
        finally:
            fcntl.flock(state,fcntl.LOCK_UN)
    return update
