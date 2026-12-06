"""Share OSD damage notifications. Copy only UI pixels from the regular CPU mapping."""
import ctypes as C
import fcntl
import mmap
import os
import struct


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
                    writes=PanelWrites(self.fb,self.pitch,shadow)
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
            self.changed(0,super().paint,im,visible=True)

        def clear_panel(self):
            self.changed(0,super().clear_panel,visible=False)

        def draw_usage(self):
            self.changed(1,super().draw_usage)
    return Panel


def panel_upload(stack,api,m,drm,geometry,marker,cached=False):
    from nac_ll422_carrier import bind_panel
    width,height,pitch,offset=geometry
    if (width,height,pitch)!=(3840,2160,15360):
        raise ValueError("Expected the candidate's 4K ARGB primary")
    # The primary is the front end's own dumb buffer. Use the very same CPU
    # mapping as its painter. No GEM export, imported attachment or extra DMA-BUF.
    state=stack.enter_context(marker.open("x+b",buffering=0))
    state.write(struct.pack("=3Q",0,0,1))
    if cached:
        from nac_ll422_panel_shadow import PIXELS,SIZE,VERSIONS,rectangles
        state.truncate(SIZE)
        mem=stack.enter_context(mmap.mmap(state.fileno(),SIZE))
    else:
        mem=stack.enter_context(mmap.mmap(drm,pitch*height,offset=offset))
    x,y,w,h=96,1416,2880,648
    U,I,P=C.c_uint,C.c_int,C.c_void_p
    tex=U()
    api("glGenTextures",None,I,P)(1,C.byref(tex))
    stack.callback(api("glDeleteTextures",None,I,P),1,C.byref(tex))
    m.active(0x84c3)
    m.bind(0xde1,tex.value)
    api("glTexStorage2D",None,U,I,U,I,I)(0xde1,1,0x8058,w,h)
    for key,val in ((0x2800,0x2600),(0x2801,0x2600),(0x8e42,0x1905),(0x8e44,0x1903)):
        api("glTexParameteri",None,U,U,I)(0xde1,key,val)
    bind_panel(m,api,tex.value,(x,y,w,h))
    last=versions=None
    store=api("glPixelStorei",None,U,I)
    upload=api("glTexSubImage2D",None,U,I,I,I,I,I,U,U,P)
    def update(skip_cleared=False):
        nonlocal last,versions
        try:
            fcntl.flock(state,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            current=struct.unpack("=3Q",os.pread(state.fileno(),24,0))
            skip=bool(skip_cleared and not current[2])
            if skip!=getattr(m,"panel_skipped",False):
                bind_panel(m,api,tex.value,(0,0,0,0) if skip else (x,y,w,h))
                m.panel_skipped=skip
                last=None
                versions=None
            if skip:
                return
            if current==last:
                return
            if cached:
                latest=VERSIONS.unpack_from(mem,24)
                regions=rectangles(versions,latest)
                origin,stride=PIXELS,w*4
            else:
                row=0 if last is None or current[0]!=last[0] else 586
                regions=[(0,row,w,h-row)]
                origin,stride=y*pitch+x*4,pitch
            m.active(0x84c3)
            m.bind(0xde1,tex.value)
            store(0x0cf2,stride//4)
            try:
                for left,top,width,height in regions:
                    address=C.addressof(C.c_ubyte.from_buffer(mem,origin+top*stride+left*4))
                    upload(0xde1,0,left,top,width,height,0x1908,0x1401,address)
            finally:
                store(0x0cf2,0)
                m.active(0x84c0)
            if m.error():
                raise RuntimeError("OSD texture update failed")
            last=current
            if cached:
                versions=latest
            return sum(width*height*4 for _,_,width,height in regions)
        finally:
            fcntl.flock(state,fcntl.LOCK_UN)
    return update
