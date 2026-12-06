"""Static T7 VD1 transport fixture. On-device modes run on a temporary test boot."""
import argparse
import ctypes as C
import errno
from contextlib import ExitStack
import gzip
import hashlib
import itertools
import json
import mmap
import os
from pathlib import Path
import re
import runpy
import struct
import time

W, H = 3840, 2160
SIZE = W * H * 3
G = Path("/sys/class/amvecm")
TX = Path("/sys/class/amhdmitx/amhdmitx0")
LAYOUTS = list(itertools.product(("le", "be", "nibble", "reversed-nibble"), (False, True), (1, 8)))


def codes(column):
    base = [2048, 1536, 2048, 1536]
    if column < 4:
        return [2048, 512 + 768*column, 2048, 512 + 768*column]
    channel, step = divmod(column - 4, 5)
    base[channel] += (0, 1, 2, 3, 256)[step]
    return base


def cell(layout, values):
    form, swap, reverse = layout
    data = bytearray()
    for a, b in zip(values[::2], values[1::2]):
        if swap:
            a, b = b, a
        if form == "le":
            data.extend((a | b << 12).to_bytes(3, "little"))
        elif form == "be":
            data.extend((a << 12 | b).to_bytes(3, "big"))
        else:
            n = (a & 15) << 4 | (b & 15)
            data.extend((a >> 4, b >> 4, n) if form == "nibble" else (n, b >> 4, a >> 4))
    group = data * 4
    return b"".join(group[i:i+reverse][::-1] for i in range(0, 24, reverse))


BASES = [(1024,512,1536,768),(2048,1536,2048,1536),
         (2304,2560,1792,2816),(2560,3200,2816,3456)]
DELTAS = (0,1,2,3,4,8)


def threshold_codes(row, column):
    channel, offset = divmod(column, len(DELTAS))
    vals = list(BASES[row % len(BASES)])
    vals[channel] += DELTAS[offset]
    return vals


def fixture(threshold=False):
    rows = []
    for row,layout in enumerate(LAYOUTS):
        line = b"".join((cell(LAYOUTS[0],threshold_codes(row,c)) if threshold
                         else cell(layout,codes(c))) * 20 for c in range(24))
        assert len(line) == 3 * W
        rows.append(line * (H // len(LAYOUTS)))
    return b"".join(rows)


def gpu_fill(stack, raw, active_context=False):
    import fcntl
    gpu = runpy.run_path(str(Path(__file__).with_name("bench-ll422-mali.py")))
    api, U, I, P = (gpu[k] for k in ("api", "U", "I", "P"))
    if not active_context:
        stack.enter_context(gpu["context"]())
    heap = os.open("/dev/dma_heap/heap-codecmm", os.O_RDONLY | os.O_CLOEXEC)
    try:
        alloc = bytearray(struct.pack("=QIIQ", SIZE, 0, os.O_RDWR | os.O_CLOEXEC, 0))
        fcntl.ioctl(heap, 0xc0184800, alloc)
        fd = struct.unpack_from("=I", alloc, 8)[0]
    finally:
        os.close(heap)
    stack.callback(os.close, fd)
    dpy = api("eglGetCurrentDisplay", P)()
    width = 3 * W // 4
    attrs = (I * 13)(0x3057, width, 0x3056, H, 0x3271, int.from_bytes(b"AB24","little"),
                      0x3272, fd, 0x3273, 0, 0x3274, W*3, 0x3038)
    image = api("eglCreateImageKHR", P,P,P,U,P,P)(dpy,None,0x3270,None,attrs)
    if not image:
        raise RuntimeError("EGL DMA-BUF import failed")
    stack.callback(api("eglDestroyImageKHR", U,P,P), dpy, image)
    texture, fb = (U*2)(), (U*2)()
    api("glGenTextures",None,I,P)(2,texture)
    stack.callback(api("glDeleteTextures",None,I,P),2,texture)
    api("glGenFramebuffers",None,I,P)(2,fb)
    stack.callback(api("glDeleteFramebuffers",None,I,P),2,fb)
    for idx in range(2):
        api("glBindTexture",None,U,U)(0x0de1,texture[idx])
        if idx == 0:
            api("glTexImage2D",None,U,I,I,I,I,I,U,U,P)(
                0x0de1,0,0x8058,width,H,0,0x1908,0x1401,C.c_char_p(raw))
        else:
            api("glEGLImageTargetTexture2DOES",None,U,P)(0x0de1,image)
        api("glBindFramebuffer",None,U,U)(0x8d40,fb[idx])
        api("glFramebufferTexture2D",None,U,U,U,U,I)(0x8d40,0x8ce0,0x0de1,texture[idx],0)
        if api("glCheckFramebufferStatus",U,U)(0x8d40) != 0x8cd5:
            raise RuntimeError("Incomplete fixture framebuffer")
    api("glBindFramebuffer",None,U,U)(0x8ca8,fb[0])
    api("glDisable",None,U)(0x0bd0)
    api("glBlitFramebuffer",None,I,I,I,I,I,I,I,I,U,U)(0,0,width,H,0,0,width,H,0x4000,0x2600)
    api("glFinish",None)()
    gpu["check"]("12-bit static film buffer")
    with mmap.mmap(fd, SIZE, access=mmap.ACCESS_READ) as memory:
        fcntl.ioctl(fd,0x40086200,struct.pack("=Q",1))
        try:
            if hashlib.sha256(memory).digest() != hashlib.sha256(raw).digest():
                raise ValueError("GPU scanout buffer disagrees with the complete CPU fixture")
        finally:
            fcntl.ioctl(fd,0x40086200,struct.pack("=Q",5))
    return fd


def submit(stack, fd):
    import fcntl
    vc = os.open("/dev/video_composer.0", os.O_RDWR | os.O_CLOEXEC)
    stack.callback(os.close, vc)
    fcntl.ioctl(vc,0x40045601,struct.pack("=I",1))
    stack.callback(fcntl.ioctl,vc,0x40045601,struct.pack("=I",0))
    frame = [fd,0xffffffff,0xffffffff,W,H,0,0,W,H,0,0,W,H,0,0,1,0,0,0,0,0x4e414312,0,0,0,0,0]
    words = [1] + frame + [0]*(8*26) + [0,1,0,0,0,0]
    request = bytearray(struct.pack(f"={len(words)}I", *words))
    assert len(request) == 964
    def post():
        submission = request.copy()
        fcntl.ioctl(vc,0x40005600 | len(submission)<<16,submission)
        fence = struct.unpack_from("=i",submission,8)[0]
        if fence < 0:
            raise RuntimeError("Composer did not accept the frame")
        stack.callback(os.close,fence)
    for _ in range(4):
        post()
        time.sleep(.08)
    return post


def read_pixel(x,y):
    (G/"matrix_pos").write_text(f"{x} {y}")
    time.sleep(.095)
    data = (G/"matrix_data").read_text().strip()
    match = re.fullmatch(r"VPP_MATRIX_PROBE_COLOR (\d+), (\d+), (\d+)",data)
    if not match:
        raise RuntimeError(data)
    return tuple(map(int,match.groups()))


def set_transport(fd, color_space=1, color_depth=12, color_force=1):
    """Set the T7 connector properties together on the active DRM master's file."""
    lib = C.CDLL("libdrm.so.2",use_errno=True)
    P,U,Q = C.c_void_p,C.c_uint32,C.c_uint64
    class Properties(C.Structure):
        _fields_ = [("count",U),("ids",C.POINTER(U)),("values",C.POINTER(Q))]
    class Property(C.Structure):
        _fields_ = [("id",U),("flags",U),("name",C.c_char*32)]
    def bind(name,ret,*args):
        fn = getattr(lib,name)
        fn.restype,fn.argtypes = ret,args
        return fn
    def ok(rc):
        if rc < 0:
            raise OSError(C.get_errno(),f"DRM returned {rc}")
    with ExitStack() as scope:
        ok(bind("drmSetClientCap",C.c_int,C.c_int,Q,Q)(fd,3,1))
        props = bind("drmModeObjectGetProperties",C.POINTER(Properties),C.c_int,U,U)(
            fd,146,0xc0c0c0c0)
        if not props:
            raise RuntimeError("HDMI connector properties unavailable")
        scope.callback(bind("drmModeFreeObjectProperties",None,P),props)
        lookup = {}
        for i in range(props.contents.count):
            p = bind("drmModeGetProperty",C.POINTER(Property),C.c_int,U)(fd,props.contents.ids[i])
            if not p:
                raise RuntimeError("Missing DRM property")
            lookup[p.contents.name.decode()] = p.contents.id
            bind("drmModeFreeProperty",None,P)(p)
        req = bind("drmModeAtomicAlloc",P)()
        if not req:
            raise MemoryError()
        scope.callback(bind("drmModeAtomicFree",None,P),req)
        for key,val in (("color_space",color_space),("color_depth",color_depth),("color_force",color_force),("UPDATE",1)):
            ok(bind("drmModeAtomicAddProperty",C.c_int,P,U,U,Q)(req,146,lookup[key],val))
        commit = bind("drmModeAtomicCommit",C.c_int,C.c_int,P,U,P)
        ok(commit(fd,req,0x0500,None))
        ok(commit(fd,req,0x0400,None))


def sample(out, only_layout=None):
    for port in (1,8,40):
        (G/"matrix_set").write_text(str(port))
        coarse = {}
        rows = range(len(LAYOUTS)) if only_layout is None else [only_layout]
        for row in rows:
            y = row*135 + 64
            coarse[row] = [read_pixel(80+160*c,y) for c in range(4)]
        out["probes"][port] = {"coarse":coarse,"steps":{}}
        # Equal coarse measurements can conceal different low bits. Only skip
        # rows whose entire stimulus (including the fine controls) is identical.
        seen = set()
        for row, controls in coarse.items():
            signature = tuple(cell(LAYOUTS[row],codes(c)) for c in range(24))
            if len(set(controls)) < 3 or signature in seen:
                continue
            seen.add(signature)
            y = row*135 + 64
            out["probes"][port]["steps"][row] = [
                [read_pixel(80+160*c+p,y) for p in (0,1)] for c in range(4,24)]
            out["probes"][port].setdefault("repeat",{})[row] = [
                read_pixel(80+160*4+p,y) for p in (0,1)]
        print("PROBE",port,len(seen),flush=True)


def sample_threshold(out):
    for port in (1,8,40):
        (G/"matrix_set").write_text(str(port))
        groups = []
        for row,base in enumerate(BASES):
            for c in range(4):
                y = row*135 + 64
                p = int(c == 3)
                x = 80 + 160*6*c + p
                k = (1,0,2,0)[c]
                obs = [read_pixel(x+160*i,y)[k] for i in range(len(DELTAS))]
                repeat = read_pixel(x,y)[k]
                groups.append({"base":base[c],"component":("Cb","Y0","Cr","Y1")[c],
                               "observed":obs,"repeat_base":repeat})
        out["probes"][port] = groups
        print("threshold",port,flush=True)


def vd1_precision():
    """Read the active T7 VCBUS controls while the same immutable FB is displayed."""
    node = Path("/proc/device-tree/codec_io")
    if (node.joinpath("compatible").read_bytes().rstrip(b"\0") != b"amlogic, meson-t7, codec-io"
            or list(struct.iter_unpack(">QQ", node.joinpath("reg").read_bytes())).count(
                (0xff000000, 0x40000)) != 1):
        raise RuntimeError("Unexpected T7 VCBUS")
    with open("/dev/mem", "rb", buffering=0) as fd, mmap.mmap(
            fd.fileno(), 0x40000, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ,
            offset=0xff000000) as bus:
        registers = {name: struct.unpack_from("<I", bus, addr * 4)[0] for name, addr in
                     (("vd1_gen3", 0x481c), ("vpp_dolby_ctrl", 0x1d93),
                      ("hdmi_fmt_ctrl", 0x2743), ("conv_422_444", 0x274a),
                      ("afbcd_enable", 0x4840), ("afbcd_mode", 0x4841),
                      ("replace_ctrl", 0x4862), ("replace_y", 0x4863), ("replace_uv", 0x4864))}
    if 0xffffffff in registers.values():
        raise RuntimeError("Unusable VCBUS register read")
    ctrl = registers["vpp_dolby_ctrl"]
    return dict(registers=registers, read_mode=(registers["vd1_gen3"] >> 8) & 3,
                vd1_clip_10=(ctrl >> 8) & 1, output_clip_10=(ctrl >> 10) & 1,
                tx_round_10=(registers["hdmi_fmt_ctrl"] >> 10) & 1)


def capture_wire(post, out, result):
    rx = Path("/sys/class/hdmirx/hdmirx0")
    probe = Path("/sys/kernel/debug/vdin0/nac_sdr12_tmds")
    if out["fixture_sha256"] != "0f615333bbb31c6ce6e9f0d0a34e961f7e2209e5c05cc30fb2198f7b28ab092e":
        raise RuntimeError("Wrong SDR threshold frame")
    def link():
        return {k:p.read_text().strip() for k,p in {
            "tx":TX/"config","disp_mode":TX/"disp_mode","packets":TX/"hdmitx_pkt_dump",
            "rx":rx/"info","rx_hdr":rx/"hdmi_hdr_status"}.items()}
    def qualifies(s):
        return (all(line in s["tx"].splitlines() for line in (
            "VIC: 93 3840x2160p24hz","EOTF: SDR","Colourspace: YUV422",
            "Colour depth: 12-bit","Colourimetry: BT.2020")) and
            "AVI.extended_colorimetry: BT.2020" in s["packets"] and
            s["rx_hdr"] == "SDR" and all(line in s["rx"].splitlines() for line in (
            "Color Space: 1-YUV422","Hactive: 3840","Vactive: 2160","Htotal: 5500",
            "Vtotal: 2250","Interlace: 0","Dolby Vision: 0","HDR EOTF: SDR")))
    out["captures"] = []
    for i in range(2):
        target = result.with_name(f"{result.stem}-{i+1}.tmds.gz")
        if target.exists():
            raise FileExistsError(target)
        deadline = time.monotonic()+25
        while time.monotonic() < deadline:
            post()
            time.sleep(.1)
            before = link()
            out["last_link"] = before
            if not qualifies(before):
                continue
            try:
                raw = probe.read_bytes()
            except OSError as e:
                if e.errno == errno.EAGAIN:
                    continue
                raise
            after = link()
            if len(raw) != 12408000*4 or not qualifies(after):
                raise RuntimeError("Incomplete or unstable TMDS acquisition")
            with gzip.open(target,"xb",compresslevel=1) as output:
                output.write(raw)
            out["captures"].append(dict(before=before,after=after,
                sha256=hashlib.sha256(raw).hexdigest(),file=target.name))
            print("wire capture",i+1,len(raw),flush=True)
            break
        else:
            raise TimeoutError("SDR fixture did not qualify for a wire capture")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("fixture","gpu","display"))
    parser.add_argument("--result", type=Path)
    parser.add_argument("--layout",type=int,choices=range(len(LAYOUTS)))
    parser.add_argument("--threshold",action="store_true")
    parser.add_argument("--wire",action="store_true")
    parser.add_argument("--precision",action="store_true",
                        help="bracket threshold sampling with active T7 VD1 and VPP readbacks")
    args = parser.parse_args()
    if args.wire and (not args.threshold or args.mode != "display"):
        parser.error("--wire needs the displayed threshold fixture")
    if args.precision and (not args.threshold or args.mode != "display"):
        parser.error("--precision needs the displayed threshold fixture")
    raw = fixture(args.threshold)
    digest = hashlib.sha256(raw).hexdigest()
    assert len(raw) == SIZE
    print("fixture",SIZE,digest,flush=True)
    if args.mode == "fixture":
        return
    with ExitStack() as stack:
        fd = gpu_fill(stack,raw)
        print("GPU exact",digest,flush=True)
        if args.mode == "gpu":
            return
        if not args.result:
            parser.error("display requires --result")
        lib = C.CDLL(str(Path(__file__).resolve().with_name("display.so")),use_errno=True)
        film_fd = lib.nac_trial_open_24_panel(C.byref(C.c_uint()),(C.c_uint*3)(),C.byref(C.c_ulonglong()))
        if film_fd < 0:
            raise OSError(C.get_errno(),"4K24 modeset")
        stack.callback(os.close,film_fd)
        set_transport(film_fd)
        post = submit(stack,fd)
        time.sleep(1)
        target = Path("/sys/module/aml_media/parameters/force_output")
        target.write_text("2")
        for _ in range(32):
            post()
            time.sleep(.05)
        out = {"fixture_sha256":digest,"layouts":LAYOUTS,"probes":{},
               "tx":(TX/"config").read_text(),"packets":(TX/"hdmitx_pkt_dump").read_text(),
               "process_fmt":Path("/sys/class/video/process_fmt").read_text(),
               "route":Path("/sys/class/vfm/map").read_text()}
        print(out["tx"].strip(),out["route"].strip(),flush=True)
        try:
            if args.precision:
                out["precision_before"] = vd1_precision()
            if args.wire:
                capture_wire(post,out,args.result)
                return
            # The input receiver is stopped. Only this process's synthetic frame
            # is submitted to VD1. Use the vendor's ordinary VPP probe switch.
            enable = Path("/sys/class/video/probe_en")
            enable.write_text("1")
            stack.callback(enable.write_text,"0")
            if args.threshold:
                out["deltas"] = DELTAS
                sample_threshold(out)
            else:
                sample(out,args.layout)
        finally:
            if args.precision and "precision_before" in out:
                out["precision_after"] = vd1_precision()
            args.result.write_text(json.dumps(out,indent=1))
            if args.precision and out.get("precision_before") != out.get("precision_after"):
                raise RuntimeError("VD1/VPP controls changed during fixture sampling")


if __name__ == "__main__":
    main()
