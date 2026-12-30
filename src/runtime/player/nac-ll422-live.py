"""Bounded 4K24 dv_vdin queue test with the non-protected NAC chart."""
import argparse
import ctypes as C
import fcntl
import hashlib
import importlib.util
import json
import mmap
import os
from pathlib import Path
import re
import select
import struct
import time
from contextlib import ExitStack, contextmanager

from nac_ll422_import import ALLOWED_GEOMETRIES, import_native_slot

HERE = Path(__file__).resolve().parent
RX = Path("/sys/class/hdmirx/hdmirx0")
VDIN = Path("/sys/class/vdin/vdin0/nac_pool_slots")
QUEUE = "/sys/kernel/debug/nac_core/capture_ll422"
POP, CLAIM, RELEASE = 0x80204c77, 0x40204c75, 0x40204c76
W = int(os.environ.get("NAC_FRAME_WIDTH", "3840") or "3840")
H = int(os.environ.get("NAC_FRAME_HEIGHT", "2160") or "2160")
if (W, H) not in ALLOWED_GEOMETRIES:
    raise ValueError(f"unsupported LLDV geometry {W}x{H}")
PAIRS = W // 2
PITCH, HEIGHT = W * 3, H
FRAME_BYTES = ((PITCH * HEIGHT + 4095) // 4096) * 4096


def _hdcp_encrypted_state(raw):
    try:
        return (int(str(raw).strip(), 0) & 2) != 0
    except ValueError:
        return False


def chart_signal(width=None, height=None):
    w = W if width is None else int(width)
    h = H if height is None else int(height)
    info = dict(line.split(": ", 1) for line in (RX / "info").read_text().splitlines() if ": " in line)
    required = {"Interlace": "0", "Hactive": str(w), "Vactive": str(h)}
    rate = info.get("Frame Rate", "")
    dv = info.get("Dolby Vision", "")
    cs = info.get("Color Space", "")
    hdr = (RX / "hdmi_hdr_status").read_text().strip()
    valid_dv_mode = (
        (cs == "1-YUV422" and hdr == "DolbyVision-Lowlatency")
        or (cs in ("0-RGB", "2-YUV444", "RGB", "YUV444") and hdr == "DolbyVision-Std")
    )
    return (all(info.get(key) == value for key, value in required.items())
            and dv in ("1", "2")
            and valid_dv_mode
            and not _hdcp_encrypted_state(info.get("HDCP14 state", "0"))
            and not _hdcp_encrypted_state(info.get("HDCP22 state", "0"))
            and rate.isdecimal() and 2390 <= int(rate) <= 3005)


def tvin_api():
    lib = C.CDLL(str(HERE / "nac-ll422-queue-tvin.so"), use_errno=True)
    def call(name, *args):
        fn = getattr(lib, "nac_tvin_" + name)
        fn.argtypes, fn.restype = [C.c_int] * len(args), C.c_int
        value = fn(*args)
        if value < 0:
            raise OSError(C.get_errno(), name)
        return value
    return call


def stable_format(call, fd, width=None, height=None):
    previous, first = 0, 0
    until = time.monotonic() + 12
    while time.monotonic() < until:
        fmt = call("format", fd) if chart_signal(width, height) else 0
        if fmt and fmt == previous and time.monotonic() - first >= .18:
            return fmt
        if fmt != previous:
            previous, first = fmt, time.monotonic()
        time.sleep(.04)
    raise RuntimeError("no stable unprotected 4K24 LLDV 422 chart")


@contextmanager
def writer(epoch, prestart=None, width=None, height=None):
    call = tvin_api()
    w = W if width is None else int(width)
    h = HEIGHT if height is None else int(height)
    stride = w * 3
    frame_bytes = ((stride * h + 4095) // 4096) * 4096
    with ExitStack() as stack:
        fd = os.open("/dev/vdin0", os.O_RDWR | os.O_CLOEXEC)
        stack.callback(os.close, fd)
        ctl = stack.enter_context(open(QUEUE, "wb", buffering=0))
        ctl.write(f"{fd} {epoch} {w} {h}\n".encode())
        state = VDIN.read_text()
        if not re.search(rf"active=1 epoch={epoch} slots=10 stride={stride} height={h} frame_bytes={frame_bytes}\b", state):
            raise RuntimeError("unexpected bound pool: " + state[:180])
        call("open", fd)
        stack.callback(call, "close", fd)
        fmt = stable_format(call, fd, w, h)
        if prestart is not None:
            stack.enter_context(prestart(ctl, fd))
            if not chart_signal(w, h) or call("format", fd) != fmt:
                raise RuntimeError("input changed during pre-start imports")
        call("start", fd, fmt)
        stack.callback(call, "stop", fd)
        yield ctl


@contextmanager
def gpu_done(m, dpy):
    u, i, p, api = m.U, m.I, m.P, m.api
    sync = api("eglCreateSyncKHR", p, p, u, p)(dpy, 0x3144, (i*1)(0x3038))
    if not sync:
        raise RuntimeError("input fence creation failed")
    try:
        api("glFlush", None)()
        fd = api("eglDupNativeFenceFDANDROID", i, p, p)(dpy, sync)
        if fd < 0:
            raise RuntimeError("input fence export failed")
        try:
            events = select.poll()
            events.register(fd, select.POLLIN)
            if events.poll(1500) != [(fd, select.POLLIN)]:
                raise TimeoutError("Mali input fence")
            yield fd
        finally:
            os.close(fd)
    finally:
        api("eglDestroySyncKHR", u, p, p)(dpy, sync)


def read_chart(m, framebuffer, save_rows=None):
    gl = m.api
    gl("glBindFramebuffer", None, m.U, m.U)(0x8ca8, framebuffer)
    row = (C.c_ushort * (PAIRS * 4))()
    rows = bytearray()
    first, step = HEIGHT // 6, HEIGHT * 96 // 2160
    for y in range(first, first + 15 * step + 1, step):
        gl("glReadPixels", None, m.I,m.I,m.I,m.I,m.U,m.U,m.P)(0,y,PAIRS,1,0x8d99,0x1403,row)
        rows.extend(bytes(row))
    m.check("chart row readback")
    if save_rows is not None:
        save_rows.write_bytes(rows)
    return hashlib.sha256(rows).hexdigest()


def sample_owned_slot(fd, out):
    # The caller holds the slot and its GPU fence has signaled.
    rows = bytearray()
    first, step = HEIGHT // 6, HEIGHT * 96 // 2160
    with mmap.mmap(fd, PITCH*HEIGHT, access=mmap.ACCESS_READ) as backing:
        fcntl.ioctl(fd, 0x40086200, struct.pack("=Q", 1))  # START | READ
        try:
            for y in range(first, first + 15 * step + 1, step):
                rows.extend(backing[y*PITCH:(y+1)*PITCH])
        finally:
            fcntl.ioctl(fd, 0x40086200, struct.pack("=Q", 5))  # END | READ
    out.write_bytes(rows)


@contextmanager
def decoder():
    spec = importlib.util.spec_from_file_location("nac_mali", HERE / "bench-ll422-mali.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    with m.context():
        gl, u, i, p = m.api, m.U, m.I, m.P
        dpy = gl("eglGetCurrentDisplay", p)()
        tex = m.texture(0x8d76, PAIRS)
        program = m.compute((HERE / "nac-ll422-tunnel.comp").read_text())
        fb = u()
        gl("glGenFramebuffers", None, i, p)(1, C.byref(fb))
        gl("glBindFramebuffer", None, u, u)(0x8ca8, fb.value)
        gl("glFramebufferTexture2D", None,u,u,u,u,i)(0x8ca8,0x8ce0,0x0de1,tex,0)
        if gl("glCheckFramebufferStatus", u,u)(0x8ca8) != 0x8cd5:
            raise RuntimeError("incomplete private RGBA16UI framebuffer")
        gl("glUseProgram", None,u)(program)
        gl("glBindImageTexture", None,u,u,i,C.c_ubyte,i,u,u)(0,tex,0,0,0,0x88b9,0x8d76)
        m.check("reader initialization")
        yield m, dpy, fb.value


def decode(m, texture):
    m.api("glBindTexture", None,m.U,m.U)(m.TEX,texture)
    m.api("glDispatchCompute", None,m.U,m.U,m.U)(PAIRS // 16, HEIGHT // 8, 1)
    m.api("glMemoryBarrier", None,m.U)(0x428)
    m.check("decode native slot")


def self_test(path, expected, report):
    blob = path.read_bytes()
    magic, _, _, _, pitch, count, first, step = struct.unpack_from("<8I",blob)
    if (magic,pitch,count,first,step,len(blob)) != (0x3143414e,PITCH,16,360,96,32+16*PITCH):
        raise ValueError("invalid source snapshot")
    with decoder() as (m,dpy,fb), ExitStack() as stack:
        alloc = bytearray(struct.pack("=QIIQ",PITCH*HEIGHT,0,os.O_CLOEXEC|os.O_RDWR,0))
        with open("/dev/dma_heap/heap-codecmm","rb",buffering=0) as heap:
            fcntl.ioctl(heap,0xc0184800,alloc,True)
        fd = struct.unpack_from("=I",alloc,8)[0]
        stack.callback(os.close,fd)
        with mmap.mmap(fd,PITCH*HEIGHT,access=mmap.ACCESS_WRITE) as memory:
            fcntl.ioctl(fd,0x40086200,struct.pack("=Q",2))
            try:
                for j in range(count):
                    base=(first+j*step)*PITCH
                    memory[base:base+PITCH]=blob[32+j*PITCH:32+(j+1)*PITCH]
            finally:
                fcntl.ioctl(fd,0x40086200,struct.pack("=Q",6))
        with import_native_slot(m.api,dpy,fd,PITCH,HEIGHT) as image:
            decode(m,image)
            with gpu_done(m,dpy) as fence:
                info=bytearray(56)
                fcntl.ioctl(fence,0xc0383e04,info,True)
                if struct.unpack_from("=i",info,32)[0] != 1:
                    raise RuntimeError("input fence not signaled")
            report["rows_sha256"]=read_chart(m,fb)
            if report["rows_sha256"] != expected:
                raise ValueError("private replay differs from the HDMI sample")


def measure(expected, count, report, sample_path=None, native_path=None):
    epoch = time.monotonic_ns()
    report.update(epoch=epoch, frames=[], expected=expected)
    with decoder() as (m,dpy,fb):
        images = {}
        # Drop all cached EGL references before stopping VDIN and checking reclamation.
        with writer(epoch) as ctl, ExitStack() as images_held:
            events = select.poll()
            events.register(ctl, select.POLLIN)
            for j in range(count):
                if events.poll(6000 if j == 0 else 2000) != [(ctl.fileno(), select.POLLIN)]:
                    raise TimeoutError(f"queue after {j} frames")
                notice = bytearray(32)
                fcntl.ioctl(ctl, POP, notice, True)
                generation, slot, seq, irq_ns = struct.unpack("=4Q", notice)
                if generation != epoch or slot >= 10:
                    raise RuntimeError("invalid queue notification")
                claim = bytearray(struct.pack("=4Q",epoch,slot,seq,0))
                fd = fcntl.ioctl(ctl, CLAIM, claim, True)
                try:
                    try:
                        if slot not in images:
                            images[slot] = images_held.enter_context(import_native_slot(m.api,dpy,fd,PITCH,HEIGHT))
                        decode(m,images[slot])
                    finally:
                        with gpu_done(m, dpy) as fence:
                            try:
                                if j == 0 and native_path:
                                    sample_owned_slot(fd, native_path)
                            finally:
                                fcntl.ioctl(ctl, RELEASE, struct.pack("=4Q",epoch,slot,seq,fence))
                finally:
                    os.close(fd)
                frame = dict(slot=slot, seq=seq, irq_ns=irq_ns)
                report["frames"].append(frame)
                if j in (0, count//2, count-1):
                    frame["rows_sha256"] = read_chart(m, fb, sample_path if j == 0 else None)
            route = Path("/sys/class/vfm/map").read_text()
            report["dv_provider_active"] = bool(re.search(r"dvhdmiin\s*\{\s*dv_vdin\(1\)", route))
        rows = report["frames"]
        report["all_samples_match"] = all(f.get("rows_sha256",expected)==expected for f in rows)
        report["continuous"] = all((a["seq"]+1)&0xffffffff == b["seq"] for a,b in zip(rows,rows[1:]))
        report["slot_reuse"] = len({f["slot"] for f in rows}) < count
        if not all(report[k] for k in ("all_samples_match","continuous","slot_reuse","dv_provider_active")):
            raise RuntimeError("live queue acceptance incomplete; see recorded frames")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("expected", help="previously recorded HDMI SHA-256 of the 16 chart rows")
    parser.add_argument("result", type=Path)
    parser.add_argument("--self-test", type=Path, help="replay a saved native snapshot in private memory")
    parser.add_argument("--sample-rows", type=Path, help="save the first decoded chart sample on a live run")
    parser.add_argument("--native-rows", type=Path, help="save the same rows from the first owned input slot")
    parser.add_argument("--frames", type=int, default=60, choices=range(20,361), metavar="20..360")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{64}", args.expected):
        parser.error("expected 64 hexadecimal digits")
    report = {}
    try:
        if args.self_test:
            self_test(args.self_test,args.expected,report)
        else:
            measure(args.expected,args.frames,report,args.sample_rows,args.native_rows)
    except Exception as exc:
        report["error"] = repr(exc)
        raise
    finally:
        args.result.write_text(json.dumps(report,indent=2))
