"""Scoped T7 display configuration for the tested SDR 4:2:2 byte carrier."""
from contextlib import ExitStack, contextmanager
import mmap
import os
from functools import lru_cache
from pathlib import Path
import re
import runpy
import struct
import time

HERE=Path(__file__).resolve().parent
TX=Path("/sys/class/amhdmitx/amhdmitx0")
REG=Path("/sys/class/amvecm/reg")
VPP_CFG=Path("/sys/class/amvecm/nac_vpp_cfg")


def _set_ll422_carrier(active):
    try:
        if VPP_CFG.exists():
            VPP_CFG.write_text(f"ll422_carrier={1 if active else 0}\n")
    except OSError:
        pass

def target_gamut(wire_primaries=None):
    return {"bt709":"BT.709", "bt2020":"BT.2020"}[wire_primaries or os.environ.get("NAC_SDR_PRIMARIES","bt2020")]


def _resolve_wire(wire_primaries):
    return wire_primaries() if callable(wire_primaries) else wire_primaries


def _transport_mode(out_w=None, out_h=None, hz_tag=None):
    in_w=int(os.environ.get("NAC_FRAME_WIDTH","3840") or "3840")
    in_h=int(os.environ.get("NAC_FRAME_HEIGHT","2160") or "2160")
    w=int(out_w if out_w is not None else (os.environ.get("NAC_OUTPUT_WIDTH") or in_w))
    h=int(out_h if out_h is not None else (os.environ.get("NAC_OUTPUT_HEIGHT") or in_h))
    if hz_tag is None:
        raw=os.environ.get("NAC_FRAME_RATE100","")
        hz=round(int(raw)/100) if raw.isdecimal() and int(raw)>0 else None
    else:
        hz=int(hz_tag)
    return w,h,hz


def _vic_matches(vic, out_w, out_h, hz_tag=None):
    mode=(vic or "").strip().split(" ",1)[-1]
    match=re.fullmatch(r"(\d+)x(\d+)p(\d+(?:\.\d+)?)hzV?",mode,re.I)
    if not match:
        return False
    mw,mh,mhz=int(match.group(1)),int(match.group(2)),round(float(match.group(3)))
    if mw!=out_w or mh!=out_h:
        return False
    return mhz==hz_tag if hz_tag is not None else mhz in (24,25,30)


def check_signal(depth=12, space="422", wire_primaries=None, out_w=None, out_h=None, hz_tag=None):
    from nac_output_format import colourimetry_matches
    w,h,hz=_transport_mode(out_w,out_h,hz_tag)
    config=(TX/"config").read_text().splitlines()
    tx=dict(line.split(": ",1) for line in config if ": " in line)
    avi=(TX/"hdmitx_pkt_dump").read_text().splitlines()
    colour="RGB" if space=="RGB" else "YUV"+space
    gamut=target_gamut(_resolve_wire(wire_primaries))
    ok=(tx.get("Colour depth")==f"{depth}-bit"
        and tx.get("Colourspace")==colour
        and tx.get("EOTF")=="SDR"
        and _vic_matches(tx.get("VIC",""),w,h,hz)
        and colourimetry_matches(tx, gamut))
    if space=="RGB":
        signalled=any(s in avi for s in (
            "AVI.colorimetry: No Data",
            "AVI.colorimetry: BT.709",
            "AVI.colorimetry: Extended",
        )) or not any(s.startswith("AVI.colorimetry:") for s in avi)
        cs_ok=("AVI.colorspace: "+space in avi) or not any(s.startswith("AVI.colorspace:") for s in avi)
    elif gamut=="BT.709":
        signalled="AVI.colorimetry: BT.709" in avi
        cs_ok="AVI.colorspace: "+space in avi
    else:
        signalled="AVI.colorimetry: Extended" in avi and "AVI.extended_colorimetry: BT.2020" in avi
        cs_ok="AVI.colorspace: "+space in avi
    ok=ok and cs_ok and signalled
    return ok,config,[s for s in avi if s.startswith(("AVI.colorspace:","AVI.colorimetry:","AVI.extended_colorimetry:"))]


def first_carrier_flip(output_route, route, queue, drm, slot):
    verify=output_route.enter_context(route)
    queue.ready(slot)
    queue.wait(drm,1)
    verify()
    return verify


def _check_signal_for_mode(depth, space, wire, req_w=None, req_h=None, req_hz=None):
    # Preserve the legacy 3-positional-arg call shape when callers do not
    # override output mode so unit test doubles accepting positional args pass.
    if req_w is None and req_h is None and req_hz is None:
        return check_signal(depth, space, wire)
    w, h, hz = _transport_mode(req_w, req_h, req_hz)
    return check_signal(depth, space, wire, w, h, hz)


@contextmanager
def connector_signal(drm, saved, set_connector, switch, mark=lambda name:None, *, depth=12, space="422", current_wire=None, out_w=None, out_h=None, hz_tag=None):
    def _restore_connector():
        try:
            set_connector(drm,*saved)
        except (OSError,RuntimeError) as exc:
            print(f"NAC_LL422_CONNECTOR_RESTORE_WARN {exc}",flush=True)
    with ExitStack() as stack:
        stack.callback(switch,False)
        stack.callback(_restore_connector)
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
        wire=_resolve_wire(current_wire)
        mark("sdr709_requested" if target_gamut(wire)=="BT.709" else "sdr2020_requested")
        deadline=time.monotonic()+3
        fast_checks=10 if os.environ.get("NAC_LL422_FAST_AVI_CHECK")=="1" else 0
        while True:
            valid,lines,avi=_check_signal_for_mode(depth,space,wire,out_w,out_h,hz_tag)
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
def ten_bit_output(drm,switch,report=None,current_wire=None,out_w=None,out_h=None,hz_tag=None):
    from plane_layout import properties
    _set_ll422_carrier(False)
    req_w,req_h,req_hz=out_w,out_h,hz_tag
    w,h,hz=_transport_mode(out_w,out_h,hz_tag)
    caps=(TX/"dc_cap").read_text().splitlines()
    # T7 lists its YUV422 transport once at 12 bits, including shallower samples.
    options=[("444,10bit","444",10),("422,10bit","422",10),("422,12bit","422",10),("rgb,10bit","RGB",10),
             ("444,8bit","444",8),("rgb,8bit","RGB",8)]
    try:
        from backend import downstream_edid
        from nac_output_format import negotiate_mapped_format
        fmt=negotiate_mapped_format(
            downstream_edid(), "\n".join(caps), w, h, float(hz or 24),
            is_lldv=True, lldv_depth_pref="10",
        )
        tx_space={"y444":"444","y422":"422","rgb":"RGB"}.get(fmt.color_space)
        if tx_space in ("444","422","RGB") and fmt.bit_depth in (8,10):
            pref_cap=f"{tx_space.lower()},{fmt.bit_depth}bit"
            if tx_space=="422" and fmt.bit_depth==10 and "422,10bit" not in caps and "422,12bit" in caps:
                pref_cap="422,12bit"
            if pref_cap in caps:
                preferred=(pref_cap,tx_space,fmt.bit_depth)
                options=[preferred,*[o for o in options if o!=preferred]]
    except (OSError,ValueError,ImportError):
        pass
    for cap,space,depth in options:
        if cap in caps: break
    else:
        raise RuntimeError("No compatible SDR HDMI output")
    def verify_flip():
        ok,config,avi=_check_signal_for_mode(depth,space,_resolve_wire(current_wire),req_w,req_h,req_hz)
        if not ok:
            raise RuntimeError(f"{depth}-bit transport changed at first flip: {config}, {avi}")
    # In native LLDV the Philips is already driven at 444/10. Keep that
    # connector when the actual AVI and transmitter both confirm SDR/2020.
    current=(TX/"config").read_text().splitlines()
    current_fields=dict(line.split(": ",1) for line in current if ": " in line)
    colour="RGB" if space=="RGB" else "YUV"+space
    started=time.monotonic()
    if report is not None:
        report["before"]=current
    if (_vic_matches(current_fields.get("VIC",""),w,h,hz)
            and current_fields.get("Colour depth")==f"{depth}-bit"
            and current_fields.get("Colourspace")==colour):
        with ExitStack() as scope:
            scope.callback(switch,False)
            switch()
            # The VPP applies the policy on a video frame boundary. A 20 ms
            # poll could expire before the first 23.976 Hz refresh.
            deadline=time.monotonic()+3*1001/((hz or 24)*1000)
            while True:
                if _check_signal_for_mode(depth,space,_resolve_wire(current_wire),req_w,req_h,req_hz)[0]:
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
    with connector_signal(drm,saved,set_connector,switch,depth=depth,space=space,current_wire=current_wire,out_w=req_w,out_h=req_h,hz_tag=req_hz):
        if report is not None:
            report.update(path="modeset",ready_ms=round((time.monotonic()-started)*1000,3))
        yield verify_flip


@contextmanager
def transport(drm, switch, report, current_wire=None, out_w=None, out_h=None, hz_tag=None):
    from plane_layout import properties
    req_w,req_h,req_hz=out_w,out_h,hz_tag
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
        lines,avi=stack.enter_context(connector_signal(drm,saved,set_connector,switch,mark,current_wire=current_wire,out_w=req_w,out_h=req_h,hz_tag=req_hz))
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
            _set_ll422_carrier(True)
            regs.callback(_set_ll422_carrier,False)
            for get,put,r,v in ((read,write,0x38db,0),(read,write,0x2743,0x800008),
                                (selector,write_selector,0xb44,0x88)):
                regs.enter_context(tools["override"](get,put,r,v))
            route=dict(config=lines,avi=avi,selector=selector(0xb44),matrix=read(0x38db),fmt=read(0x2743))
            mark("registers_confirmed")
            route["setup_ns"]=times
            report.append(route)
            def reassert_carrier(check_tx=True):
                drifted=[]
                for label,get,put,r,v in (("matrix",read,write,0x38db,0),
                                          ("fmt",read,write,0x2743,0x800008)):
                    cur=get(r)
                    if cur!=v:
                        put(r,v)
                        drifted.append((label,hex(cur),hex(v)))
                if drifted or check_tx:
                    cur=selector(0xb44)
                    if cur!=0x88:
                        write_selector(0xb44,0x88)
                        drifted.append(("selector",hex(cur),hex(0x88)))
                if drifted:
                    route.setdefault("reasserts",[]).append(drifted)
                    print("NAC_LL422_CARRIER_REASSERT",drifted,flush=True)
                return drifted
            def verify_flip():
                ok,config,packet=_check_signal_for_mode(12,"422",_resolve_wire(current_wire),req_w,req_h,req_hz)
                if not ok or selector(0xb44)!=0x88 or read(0x38db)!=0 or read(0x2743)!=0x800008:
                    raise RuntimeError(f"Carrier route changed at first flip: {config}, {packet}")
                route["first_flip_verified"]=True
                mark("first_flip_verified")
            verify_flip.reassert_carrier=reassert_carrier
            yield verify_flip
