"""Single display-owner submission queue for a fixed, separately retained output pool."""
import array
import ctypes as C
import fcntl
import os
import socket
import struct
import secrets
import select
import time
from contextlib import ExitStack


AFBC_32X8_SPLIT_SPARSE=0x0800000000000062

def send_pool(channel, descriptors, modifier=0):
    """Transfer the AB30 storage layout together with its DMA-BUFs."""
    rights=array.array("i",descriptors)
    if not 2<=len(rights)<=3: raise ValueError("Expected two or three output buffers")
    if modifier not in (0,AFBC_32X8_SPLIT_SPARSE): raise ValueError("Unknown AB30 layout")
    header=bytes([len(rights)])+(struct.pack("<Q",modifier) if modifier else b"")
    channel.sendmsg([header],[(socket.SOL_SOCKET,socket.SCM_RIGHTS,rights)])


def receive_pool(channel):
    data,control,flags,_=channel.recvmsg(9,socket.CMSG_SPACE(3*array.array("i").itemsize),
                                         socket.MSG_CMSG_CLOEXEC)
    fds=[]
    try:
        for level,kind,payload in control:
            if (level,kind)==(socket.SOL_SOCKET,socket.SCM_RIGHTS):
                values=array.array("i")
                values.frombytes(payload)
                fds.extend(values)
        if flags&(socket.MSG_CTRUNC|socket.MSG_TRUNC) or len(fds) not in (2,3) or data[:1]!=bytes([len(fds)]):
            raise ValueError("Incomplete output pool")
        if data[1:] not in (b"",struct.pack("<Q",AFBC_32X8_SPLIT_SPARSE)):
            raise ValueError("Unknown output modifier")
        return tuple(fds),AFBC_32X8_SPLIT_SPARSE if data[1:] else 0
    except BaseException:
        for fd in fds: os.close(fd)
        raise


class Presentation:
    """One outstanding commit. The producer may render only into acquired slots."""
    def __init__(self,count,crtc,submit):
        if count not in (2,3): raise ValueError("Invalid pool size")
        self.free=set(range(count))
        self.rendering=set()
        self.current=None
        self.pending=None
        self.last_flip=None
        self.stopping=False
        self.crtc=crtc
        self.submit=submit
        self.serial=secrets.randbits(31)<<32

    def acquire(self):
        if self.stopping or not self.free: return None
        slot=min(self.free)
        self.free.remove(slot)
        self.rendering.add(slot)
        return slot

    def ready(self,slot):
        """Caller has finished the GPU write. A rejected commit can be retried."""
        if slot not in self.rendering: raise ValueError("Output buffer not acquired")
        if self.stopping:
            self.rendering.remove(slot)
            self.free.add(slot)
            return
        self._queue(slot)
        self.rendering.remove(slot)

    def disable(self):
        """Detach our plane. The final buffer stays owned until the matching event."""
        self.stopping=True
        if self.pending is None and self.current is not None:
            self._queue(None)

    def detach(self):
        """Return to native video without closing the producer session."""
        if self.current is not None:
            self._queue(None)

    @property
    def drained(self):
        return self.stopping and self.pending is None and self.current is None and not self.rendering

    def _queue(self,slot):
        if self.pending is not None: raise BlockingIOError("Flip outstanding")
        self.serial+=1
        self.submit(slot,self.serial)
        self.pending=(self.serial,slot)

    def events(self,data):
        offset=0
        while offset<len(data):
            if len(data)-offset<8: raise ValueError("Short DRM event")
            kind,length=struct.unpack_from("=II",data,offset)
            if length<8 or length>len(data)-offset: raise ValueError("Bad DRM event length")
            if kind==2 and length>=32:  # DRM_EVENT_FLIP_COMPLETE
                token,sec,usec,sequence,crtc=struct.unpack_from("=QIIII",data,offset+8)
                if self.pending and crtc==self.crtc and token==self.pending[0]:
                    self.last_flip=(sequence,sec*1_000_000_000+usec*1000)
                    if self.current is not None: self.free.add(self.current)
                    self.current=self.pending[1]
                    self.pending=None
                    if self.stopping and self.current is not None:
                        self._queue(None)
            offset+=length

    def wait(self,fd,timeout):
        """For the single event reader on a dedicated owner fd. Timeout retains both slots."""
        deadline=time.monotonic()+timeout
        while self.pending is not None:
            remaining=deadline-time.monotonic()
            if remaining<=0 or not select.select([fd],[],[],remaining)[0]:
                raise TimeoutError("Display flip unconfirmed")
            data=os.read(fd,4096)
            if not data: raise ConnectionError("Display event stream closed")
            self.events(data)


class PlaneCommit:
    """Borrow the display owner's DRM fd. Properties are discovered by that owner."""
    def __init__(self,fd,plane,crtc,properties,framebuffers,zpos,menu=None,original_zpos=None,
                 src_width=3840,src_height=2160,crtc_width=None,crtc_height=None):
        self.fd,self.plane,self.crtc=fd,plane,crtc
        self.props,self.fbs,self.zpos=properties,framebuffers,zpos
        self.menu=menu
        self.original_zpos=original_zpos
        self.src_width=int(src_width)
        self.src_height=int(src_height)
        self.crtc_width=int(src_width if crtc_width is None else crtc_width)
        self.crtc_height=int(src_height if crtc_height is None else crtc_height)

    @classmethod
    def for_owner(cls,fd,crtc,crtc_index,menu_fb,framebuffers,modifier=0,
                  src_width=3840,src_height=2160,crtc_width=None,crtc_height=None):
        from plane_layout import read_planes,choose
        planes=read_planes(fd)
        plane,props,zpos,menu=choose(planes,crtc,crtc_index,menu_fb,modifier)
        original=next(p["props"]["zpos"][1] for p in planes if p["id"]==plane)
        return cls(fd,plane,crtc,props,framebuffers,zpos,menu,original,
                   src_width=src_width,src_height=src_height,
                   crtc_width=crtc_width,crtc_height=crtc_height)

    def __call__(self,slot,token):
        self.commit(slot,token,0x201)  # NONBLOCK | PAGE_FLIP_EVENT

    def check(self,slot):
        self.commit(slot,0,0x100)  # TEST_ONLY

    def commit(self,slot,token,flags):
        values={"CRTC_ID":0,"FB_ID":0}
        if slot is None and self.original_zpos is not None:
            values["zpos"]=self.original_zpos
        if slot is not None:
            values.update(CRTC_ID=self.crtc,FB_ID=self.fbs[slot],SRC_X=0,SRC_Y=0,
                          SRC_W=self.src_width<<16,SRC_H=self.src_height<<16,CRTC_X=0,CRTC_Y=0,
                          CRTC_W=self.crtc_width,CRTC_H=self.crtc_height,zpos=self.zpos)
        objects=array.array("I",[self.plane])
        counts=array.array("I",[len(values)])
        ids=array.array("I",[self.props[k] for k in values])
        props=array.array("Q",values.values())
        if self.menu:
            menu_plane,menu_prop,old,active=self.menu
            if active!=old:
                objects.append(menu_plane)
                counts.append(1)
                ids.append(menu_prop)
                props.append(old if slot is None else active)
        arg=struct.pack("=II6Q",flags,len(objects),objects.buffer_info()[0],counts.buffer_info()[0],
                        ids.buffer_info()[0],props.buffer_info()[0],0,token)
        fcntl.ioctl(self.fd,0xc03864bc,arg)


class DisplayFileCleanupError(OSError):
    """A handle or framebuffer may still belong to the shared native DRM file."""


def remove_framebuffer(fd, fb):
    try:
        fcntl.ioctl(fd, 0xc00464af, struct.pack("=I", fb))
    except OSError as exc:
        raise DisplayFileCleanupError(exc.errno, f"Cannot remove framebuffer {fb}") from exc


def register_output_pool(drm_fd,descriptors,modifier=0,width=3840,height=2160):
    """Register newly received dedicated pool on owner's fd. No plane changes here.

    Caller retains dma-bufs and removes returned FB ids only after confirmed detach.
    """
    width,height=int(width),int(height)
    pitch=width*4
    drm=C.CDLL("libdrm.so.2",use_errno=True)
    i,u=C.c_int,C.c_uint32
    prime=drm.drmPrimeFDToHandle
    prime.argtypes=[i,i,C.POINTER(u)]
    add=drm.drmModeAddFB2
    add.argtypes=[i,u,u,u,C.POINTER(u),C.POINTER(u),C.POINTER(u),C.POINTER(u),u]
    fbs=[]
    if modifier not in (0,AFBC_32X8_SPLIT_SPARSE): raise ValueError("Unknown AB30 layout")
    size=pitch*height
    if modifier:
        size+=((width//32)*(height//8)*16+1023)//1024*1024
        add=drm.drmModeAddFB2WithModifiers
        add.argtypes=[i,u,u,u,C.POINTER(u),C.POINTER(u),C.POINTER(u),C.POINTER(C.c_uint64),C.POINTER(u),u]
    with ExitStack() as rollback:
        for fd in descriptors:
            if os.fstat(fd).st_size<size: raise ValueError("Short AB30 buffer")
            handle=u()
            if prime(drm_fd,fd,C.byref(handle)):
                raise OSError(C.get_errno(),"PRIME import failed")
            try:
                fb=u()
                layout=((C.c_uint64*4)(modifier),) if modifier else ()
                if add(drm_fd,width,height,int.from_bytes(b"AB30","little"),(u*4)(handle.value),
                       (u*4)(pitch),(u*4)(),*layout,C.byref(fb),2 if modifier else 0):
                    raise OSError(C.get_errno(),"AB30 framebuffer registration failed")
                rollback.callback(remove_framebuffer, drm_fd, fb.value)
                fbs.append(fb.value)
            finally:
                try:
                    fcntl.ioctl(drm_fd,0x40086409,struct.pack("=II",handle.value,0))
                except OSError as exc:
                    raise DisplayFileCleanupError(exc.errno, f"Cannot close GEM handle {handle.value}") from exc
        result = tuple(fbs)
        rollback.pop_all()
        return result
