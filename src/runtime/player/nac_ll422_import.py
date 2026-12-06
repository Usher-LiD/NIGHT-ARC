"""Import a ready linear T7 4K LLDV 4:2:2 slot. Its producer owns the release fence."""
import ctypes as C
import os
from contextlib import ExitStack, contextmanager

W, H, PITCH = 3840,2160,11520


@contextmanager
def import_native_slot(api, dpy, fd, pitch, height):
    if pitch!=PITCH or height!=H or os.fstat(fd).st_size<pitch*height:
        raise ValueError("incompatible linear T7 4K native slot")
    u,i,p=C.c_uint,C.c_int,C.c_void_p
    attrs=(i*13)(0x3057,pitch//4,0x3056,height,0x3271,int.from_bytes(b"AB24","little"),
                 0x3272,fd,0x3273,0,0x3274,pitch,0x3038)
    with ExitStack() as stack:
        image=api("eglCreateImageKHR",p,p,p,u,p,C.POINTER(i))(dpy,None,0x3270,None,attrs)
        if not image:
            raise RuntimeError("cannot import native carrier EGLImage")
        stack.callback(api("eglDestroyImageKHR",u,p,p),dpy,image)
        tex=u()
        api("glGenTextures",None,i,C.POINTER(u))(1,C.byref(tex))
        stack.callback(api("glDeleteTextures",None,i,C.POINTER(u)),1,C.byref(tex))
        api("glBindTexture",None,u,u)(0x0de1,tex.value)
        api("glEGLImageTargetTexture2DOES",None,u,p)(0x0de1,image)
        for key in (0x2800,0x2801):
            api("glTexParameteri",None,u,u,i)(0x0de1,key,0x2600)
        if api("glGetError",u)():
            raise RuntimeError("invalid imported carrier texture")
        yield tex.value
