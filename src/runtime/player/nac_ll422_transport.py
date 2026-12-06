"""Scoped T7 display configuration for the tested SDR 4:2:2 byte carrier."""
from contextlib import ExitStack, contextmanager
import mmap
import os
from functools import lru_cache
from pathlib import Path
import runpy
import struct
import time

HERE=Path(__file__).resolve().parent
TX=Path("/sys/class/amhdmitx/amhdmitx0")
REG=Path("/sys/class/amvecm/reg")

def target_gamut():
    return {"bt709":"BT.709", "bt2020":"BT.2020"}[os.environ.get("NAC_SDR_PRIMARIES","bt2020")]


def check_signal(depth=12, space="422"):
    config=(TX/"config").read_text().splitlines()
    avi=(TX/"hdmitx_pkt_dump").read_text().splitlines()
    colour="RGB" if space=="RGB" else "YUV"+space
    gamut=target_gamut()
    ok=all(s in config for s in (f"Colour depth: {depth}-bit","Colourspace: "+colour,"EOTF: SDR",
                                  "Colourimetry: "+gamut,"VIC: 93 3840x2160p24hz"))
    if gamut=="BT.709":
        signalled="AVI.colorimetry: BT.709" in avi
    else:
        signalled="AVI.colorimetry: Extended" in avi and "AVI.extended_colorimetry: BT.2020" in avi
    ok=ok and "AVI.colorspace: "+space in avi and signalled
    return ok,config,[s for s in avi if s.startswith(("AVI.colorspace:","AVI.colorimetry:","AVI.extended_colorimetry:"))]


def first_carrier_flip(output_route, route, queue, drm, slot):
    verify=output_route.enter_context(route)
    queue.ready(slot)
    queue.wait(drm,1)
    verify()


@contextmanager
def connector_signal(drm, saved, set_connector, switch, mark=lambda name:None, *, depth=12, space="422"):
    with ExitStack() as stack:
        stack.callback(switch,False)
        stack.callback(set_connector,drm,*saved)
        # Under follow-source policy the CE encoder chooses its own depth in
        # atomic_check. Stage forced SDR/709 for the modeset, then let VPP send
        # the real SDR/2020 transition on the newly configured connector.
        switch(gamut=1)
        mark("policy_staged")
        if depth==12:
            set_connector(drm)
        else:
            set_connector(drm,{"RGB":0,"422":1,"444":2}[space],depth,1)
        mark("connector_committed")
        # The modeset may reset AVI to BT.709. The SDR policy must transition
        # after that reset, even when the previous movie used SDR too.
        switch()
        mark("sdr709_requested" if target_gamut()=="BT.709" else "sdr2020_requested")
        deadline=time.monotonic()+3
        fast_checks=10 if os.environ.get("NAC_LL422_FAST_AVI_CHECK")=="1" else 0
        while True:
            valid,lines,avi=check_signal(depth,space)
            if valid:
                break
            if time.monotonic()>deadline:
                raise RuntimeError(f"{depth}-bit SDR transport did not lock: {lines}, {avi}")
            if fast_checks:
                fast_checks-=1
                time.sleep(.005)
            else:
                time.sleep(.04)
        mark("avi_confirmed")
        yield lines,avi


@lru_cache(maxsize=1)
def transport_tools():
    return (runpy.run_path(str(HERE/"nac-sdr12-vd1.py"))["set_transport"],
            runpy.run_path(str(HERE/"nac-sdr12-tx-path.py")))


@contextmanager
def ten_bit_output(drm,switch,report=None):
    from plane_layout import properties
    caps=(TX/"dc_cap").read_text().splitlines()
    # T7 lists its YUV422 transport once at 12 bits, including shallower samples.
    options=[("444,10bit","444",10),("422,10bit","422",10),("422,12bit","422",10),("rgb,10bit","RGB",10)]
    if target_gamut()=="BT.709":
        options.extend((("444,8bit","444",8),("rgb,8bit","RGB",8)))
    for cap,space,depth in options:
        if cap in caps: break
    else:
        raise RuntimeError("No compatible SDR HDMI output")
    def verify_flip():
        ok,config,avi=check_signal(depth,space)
        if not ok:
            raise RuntimeError(f"{depth}-bit transport changed at first flip: {config}, {avi}")
    # In native LLDV the Philips is already driven at 444/10. Keep that
    # connector when the actual AVI and transmitter both confirm SDR/2020.
    current=(TX/"config").read_text().splitlines()
    colour="RGB" if space=="RGB" else "YUV"+space
    started=time.monotonic()
    if report is not None:
        report["before"]=current
    if all(v in current for v in ("VIC: 93 3840x2160p24hz",f"Colour depth: {depth}-bit","Colourspace: "+colour)):
        with ExitStack() as scope:
            scope.callback(switch,False)
            switch()
            # The VPP applies the policy on a video frame boundary. A 20 ms
            # poll could expire before the first 23.976 Hz refresh.
            deadline=time.monotonic()+3*1001/24000
            while True:
                if check_signal(depth,space)[0]:
                    if report is not None:
                        report.update(path="reuse",ready_ms=round((time.monotonic()-started)*1000,3))
                    yield verify_flip
                    return
                if time.monotonic()>=deadline:
                    break
                time.sleep(.005)
    props=properties(drm,146,0xc0c0c0c0)
    saved=tuple(props[n][1] for n in ("color_space","color_depth","color_force"))
    set_connector,_=transport_tools()
    with connector_signal(drm,saved,set_connector,switch,depth=depth,space=space):
        if report is not None:
            report.update(path="modeset",ready_ms=round((time.monotonic()-started)*1000,3))
        yield verify_flip


@contextmanager
def transport(drm, switch, report):
    from plane_layout import properties
    times={}
    def mark(name):
        times[name]=time.monotonic_ns()
    mark("start")
    set_connector,tools=transport_tools()
    props=properties(drm,146,0xc0c0c0c0)
    saved=tuple(props[n][1] for n in ("color_space","color_depth","color_force"))
    node=Path("/proc/device-tree/codec_io")
    if (node.joinpath("compatible").read_bytes().rstrip(b"\0")!=b"amlogic, meson-t7, codec-io"
        or (0xff000000,0x40000) not in struct.iter_unpack(">QQ",node.joinpath("reg").read_bytes())):
        raise RuntimeError("Unexpected T7 display register layout")
    with ExitStack() as stack:
        mark("discovered")
        lines,avi=stack.enter_context(connector_signal(drm,saved,set_connector,switch,mark))
        dev=stack.enter_context(open("/dev/mem","rb",buffering=0))
        bus=stack.enter_context(mmap.mmap(dev.fileno(),0x40000,flags=mmap.MAP_SHARED,
                                         prot=mmap.PROT_READ,offset=0xff000000))
        log=os.open("/dev/kmsg",os.O_RDONLY|os.O_NONBLOCK|os.O_CLOEXEC)
        stack.callback(os.close,log)
        def read(r): return struct.unpack_from("<I",bus,r*4)[0]
        def tx(r): return tools["tx_read"](log,r)
        def selector(r): return tx(r)|(tx(r+1)<<8)
        def write_selector(r,v):
            for a,n in ((r,v&255),(r+1,v>>8)):
                (TX/"debug").write_text(f"wh{a:x} {n:x}\n")
        def write(r,v): REG.write_text(f"wv {r:x} {v:x}")
        before=[read(0x2743),read(0x38db),(read(0x271b)>>5)&7,
                *(tx(r) for r in (0xb16,0xb17,0xb18,0xb46)),selector(0xb44)]
        if before!=[0x800009,1,0,0x40,4,0,0x2a,0x500]:
            raise RuntimeError(f"HDMI or VPP differs from loopback: {list(map(hex,before))}")
        with ExitStack() as regs:
            for get,put,r,v in ((read,write,0x38db,0),(read,write,0x2743,0x800008),
                                (selector,write_selector,0xb44,0x88)):
                regs.enter_context(tools["override"](get,put,r,v))
            route=dict(config=lines,avi=avi,selector=selector(0xb44),matrix=read(0x38db),fmt=read(0x2743))
            mark("registers_confirmed")
            route["setup_ns"]=times
            report.append(route)
            def verify_flip():
                ok,config,packet=check_signal()
                if not ok or selector(0xb44)!=0x88 or read(0x38db)!=0 or read(0x2743)!=0x800008:
                    raise RuntimeError(f"Carrier route changed at first flip: {config}, {packet}")
                route["first_flip_verified"]=True
                mark("first_flip_verified")
            yield verify_flip
