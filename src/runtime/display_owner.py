"""Serve a single output pool using the native foreground's inherited DRM fd."""
import array
import errno
import fcntl
import hashlib
import io
import re
import os
from pathlib import Path
import signal
import socket
import struct
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor

from backend import fields,mapping_requested,mapping_timing_422,preserve_mapping_across_rehandshake,resolve_output_dimensions
from nac_output_format import (
    HDMI_CONNECTOR_ID,
    colourimetry_matches,
    commit_connector_properties,
    get_connector_properties,
    negotiate_mapped_format,
    read_dc_cap,
    set_connector_color_format,
)
from presentation import DisplayFileCleanupError,PlaneCommit,Presentation,receive_pool,register_output_pool,remove_framebuffer
from plane_layout import properties,query,set_plane_property


_TX_HPD_PATH = Path("/sys/class/amhdmitx/amhdmitx0/hpd_state")
_TX_READY_PATH = Path("/sys/class/amhdmitx/amhdmitx0/ready")
_TX_CONFIG_PATH = Path("/sys/class/amhdmitx/amhdmitx0/config")
_DRM_CONN_STATUS_PATH = Path("/sys/class/drm/card0-HDMI-A-1/status")


def downstream_tx_disturbed():
    try:
        if _TX_HPD_PATH.exists() and _TX_HPD_PATH.read_text().strip() != "1":
            return True
    except OSError:
        return True
    try:
        if _TX_READY_PATH.exists() and _TX_READY_PATH.read_text().strip() != "1":
            return True
    except OSError:
        pass
    try:
        if _DRM_CONN_STATUS_PATH.exists() and _DRM_CONN_STATUS_PATH.read_text().strip() != "connected":
            return True
    except OSError:
        pass
    try:
        if _TX_CONFIG_PATH.exists():
            tx = fields(str(_TX_CONFIG_PATH))
            vic = (tx.get("VIC") or "").strip()
            if vic == "0" or vic.lower().startswith("0 invalid"):
                return True
    except OSError:
        pass
    return False


@contextmanager
def flip_trace(path):
    if path is None:
        yield None
        return
    # The bounded trial has at most 2160 lines. Keep storage writes outside
    # the flip loop, including when the producer disconnects early.
    with path.open("x") as sink, io.StringIO() as memory:
        try:
            yield memory
        finally:
            sink.write(memory.getvalue())


def _parse_vinfo_hz(info_text):
    kv = dict(line.split(":", 1) for line in info_text.splitlines() if ":" in line)
    num = kv.get("sync_duration_num", "").strip()
    den = kv.get("sync_duration_den", "").strip()
    if num.isdecimal() and den.isdecimal() and int(den) > 0:
        return int(num) / int(den)
    return None


def fractional_timing(fd, directory, *, fractional=True, nominal=24):
    """Change the attached HDMI connector and its active CRTC in one commit."""
    fcntl.ioctl(fd,0x4010640d,struct.pack('=QQ',3,1))
    state=Path("/sys/kernel/debug/dri/0/state").read_text()
    connector=int(re.search(r'^connector\[(\d+)\]: HDMI-A-1$',state,re.M)[1])
    props=properties(fd,connector,0xc0c0c0c0)
    crtc=props['CRTC_ID'][1]
    mode,blob,_=properties(fd,crtc,0xcccccccc)['MODE_ID']
    frac,original,_=props['FRAC_RATE_POLICY']
    policy=Path('/sys/class/amhdmitx/amhdmitx0/frac_rate_policy')
    old=policy.read_text().strip()
    if old not in ('0','1') or original not in (0,1) or not blob:
        raise RuntimeError('Unexpected initial HDMI timing state')
    want=int(fractional)
    target=nominal*1000/1001 if fractional else float(nominal)
    vinfo_path=Path('/sys/class/display/vinfo')
    out_file=Path(directory)/'fractional-vinfo'
    stop_event=threading.Event()
    audit_thread=None
    applied_change=False
    def apply(value):
        objects=array.array('I',[connector,crtc])
        counts=array.array('I',[1,1])
        ids=array.array('I',[frac,mode])
        values=array.array('Q',[value,blob])
        for flags in (0x500,0x400):
            arg=struct.pack('=II6Q',flags,2,objects.buffer_info()[0],counts.buffer_info()[0],
                            ids.buffer_info()[0],values.buffer_info()[0],0,0)
            fcntl.ioctl(fd,0xc03864bc,arg)
    def write_vinfo_snapshot(header, info_text):
        tmp=out_file.with_suffix('.tmp')
        tmp.write_text(f'{header}\n{info_text}')
        tmp.replace(out_file)
    def edge(after):
        _,seq,sec,usec=query(fd,0x3a,'=IIqq',1,after,0,0)
        return seq,sec*1000000+usec
    def measure_vblanks(*, strict=False):
        a,t=edge(2)
        b,u=a,t
        for _ in range(11):
            if stop_event.is_set():
                return
            b,u=edge(2)
        if u<=t:
            if strict:
                raise RuntimeError('Invalid vblank timestamp interval')
            return
        hz=((b-a)&0xffffffff)*1000000/(u-t)
        info=vinfo_path.read_text()
        write_vinfo_snapshot(f'DRM measured Hz: {hz:.6f}',info)
        if abs(hz-target)>.008:
            if strict:
                raise RuntimeError(f'Expected {target:.6f} Hz output, measured {hz:.6f} Hz')
            print(f'NIGHT_ARC_FRAC_WARN expected={target:.6f} measured={hz:.6f}',flush=True)
            return
        print('NIGHT_ARC_FRAC',hz,flush=True)
    def revert():
        stop_event.set()
        if audit_thread is not None:
            audit_thread.join(timeout=1.0)
        if not applied_change:
            return
        try:
            policy.write_text(str(original))
            try:
                apply(original)
            except OSError as exc:
                print(f'NIGHT_ARC_FRAC_REVERT_WARN {exc}',flush=True)
        finally:
            try:
                policy.write_text(old)
            except OSError:
                pass
    try:
        info=vinfo_path.read_text()
        vinfo_hz=_parse_vinfo_hz(info)
        if original==want and old==str(want) and vinfo_hz is not None and abs(vinfo_hz-target)<=.008:
            applied_change=False
        else:
            applied_change=True
            policy.write_text(str(want))
            apply(want)
            for _ in range(5):
                info=vinfo_path.read_text()
                vinfo_hz=_parse_vinfo_hz(info)
                if vinfo_hz is not None and abs(vinfo_hz-target)<=.008:
                    break
                time.sleep(.01)
        initial_hz=vinfo_hz if (vinfo_hz is not None and abs(vinfo_hz-target)<=.008) else target
        write_vinfo_snapshot(f'DRM target Hz: {initial_hz:.6f}',info)
        sync_audit=(os.environ.get('NIGHT_ARC_FRAC_TRIAL')=='1'
                    or os.environ.get('NIGHT_ARC_SYNC_FRAC_AUDIT')=='1')
        if sync_audit:
            measure_vblanks(strict=True)
        else:
            def _bg():
                try:
                    measure_vblanks(strict=False)
                except OSError as exc:
                    if not stop_event.is_set():
                        print(f'NIGHT_ARC_FRAC_WARN audit_io={exc}',flush=True)
            audit_thread=threading.Thread(target=_bg,name='nac-frac-audit',daemon=True)
            audit_thread.start()
    except BaseException:
        revert()
        raise
    return revert


_WIRE_CODE_MAP={1:"bt709",2:"bt2020"}

def mapped_gamut(wire_primaries=None):
    return "BT.709" if (wire_primaries or os.environ.get("NAC_SDR_PRIMARIES"))=="bt709" else "BT.2020"

def native_policy():
    if os.environ.get("NAC_SINK_SDR_ONLY")=="1":
        target=os.environ.get("NAC_NATIVE_SDR_PRIMARIES",os.environ.get("NAC_SDR_PRIMARIES"))
        return "2","1" if target=="bt709" else "2"
    return "1","0"

def _output_dimensions():
    in_w=int(os.environ.get("NAC_FRAME_WIDTH","3840") or "3840")
    in_h=int(os.environ.get("NAC_FRAME_HEIGHT","2160") or "2160")
    out_w=int(os.environ.get("NAC_OUTPUT_WIDTH") or in_w)
    out_h=int(os.environ.get("NAC_OUTPUT_HEIGHT") or in_h)
    return out_w,out_h

def _env_hz_tag():
    raw=os.environ.get("NAC_FRAME_RATE100","")
    if raw.isdecimal() and int(raw)>0:
        return round(int(raw)/100)
    return None

def vic_matches_output(vic, out_w, out_h, hz_tag=None):
    mode=(vic or "").strip().split(" ",1)[-1]
    match=re.fullmatch(r"(\d+)x(\d+)p(\d+(?:\.\d+)?)hzV?",mode,re.I)
    if not match:
        return False
    mw,mh,mhz=int(match.group(1)),int(match.group(2)),round(float(match.group(3)))
    if mw!=out_w or mh!=out_h:
        return False
    return mhz==hz_tag if hz_tag is not None else mhz in (24,25,30)

def wait_output(eotf, enabled, wire_primaries=None, out_w=None, out_h=None, hz_tag=None):
    if out_w is None or out_h is None:
        ew,eh=_output_dimensions()
        out_w=ew if out_w is None else out_w
        out_h=eh if out_h is None else out_h
    if hz_tag is None:
        hz_tag=_env_hz_tag()
    deadline=time.monotonic()+3
    streak=0
    while enabled() and time.monotonic()<deadline:
        tx=fields("/sys/class/amhdmitx/amhdmitx0/config")
        if eotf=="native":
            # A follow-sink policy may already be outputting SDR here.
            native_gamut="BT.709" if native_policy()[1]=="1" else "BT.2020"
            valid=(tx.get("EOTF")=="SDR" and colourimetry_matches(tx,native_gamut)
                   if os.environ.get("NAC_SINK_SDR_ONLY")=="1" else
                   tx.get("EOTF") in ("SDR","HDR10","HDR10+","HDR10Plus"))
        else:
            valid=tx.get("EOTF")==eotf and colourimetry_matches(tx,mapped_gamut(wire_primaries))
        matches=vic_matches_output(tx.get("VIC",""),out_w,out_h,hz_tag) and valid
        streak=streak+1 if matches else 0
        if streak>=3: return
        time.sleep(.02)
    raise RuntimeError(f"{out_w}x{out_h}p{hz_tag or 24} {eotf} output did not stabilize")

def prepare_sdr(enabled, get_wire=None, out_w=None, out_h=None, hz_tag=None):
    # Validate the HDR route during capture warm-up. Keep HDR on the wire
    # until the producer sends its first fence-complete mapped buffer.
    reader=Path(os.environ["NIGHT_ARC_READER_READY"])
    started=reader.with_name("writer-started")
    deadline=time.monotonic()+15
    while not started.exists():
        if not enabled() or time.monotonic()>=deadline:
            raise RuntimeError("VDIN start not confirmed")
        time.sleep(.01)
    if started.read_text().strip()!=reader.read_text().strip():
        raise RuntimeError("Unexpected VDIN epoch")
    wait_output("native",enabled,out_w=out_w,out_h=out_h,hz_tag=hz_tag)
    offset=int(os.environ.get("NIGHT_ARC_PHASE_MS","0"))
    if offset not in (0,14,28): raise ValueError("Unexpected trial phase offset")
    if offset: time.sleep(offset/1000)
    params=Path("/sys/module/aml_media/parameters")
    if ((params/"hdr_policy").read_text().strip(),(params/"force_output").read_text().strip())!=native_policy():
        raise RuntimeError("Unexpected initial output policy")
    def switch():
        begin=time.monotonic_ns()
        policy,_=native_policy()
        wire=get_wire() if get_wire else os.environ.get("NAC_SDR_PRIMARIES","bt2020")
        force="1" if mapped_gamut(wire)=="BT.709" else "2"
        if (params/"force_output").read_text().strip()!=force:
            (params/"force_output").write_text(force)
        if policy!="2" or (params/"hdr_policy").read_text().strip()!="2":
            (params/"hdr_policy").write_text("2")
        print("NIGHT_ARC_SDR_REQUEST",begin,time.monotonic_ns(),flush=True)
        return begin
    return switch

def exchange(channel,queue,wait,enabled,trace=None,before_first=None,preview_frames=0,
             native_trace=None,restore_hdr=None,first_ready=None,presented=None,playback=False,latency=None,
             before_commit=None):
    # The renderer sends READY only after GPU completion. Each reply grants
    # exclusive write ownership of a slot, or ends this pool's session.
    channel.settimeout(.2)
    next_slot=None
    switch=None
    displayed=0
    while enabled():
        slot=next_slot if next_slot is not None else queue.acquire()
        if slot is None: raise RuntimeError("No retired output buffer")
        if next_slot is None: channel.sendall(bytes([slot]))
        next_slot=None
        if before_first:
            switch=before_first()
            before_first=None
        while enabled():
            receive_start=time.monotonic_ns()
            try: packet=channel.recv(48)
            except socket.timeout: continue
            received=time.monotonic_ns()
            if not packet: return
            timing=None
            if playback and len(packet) in (25,42,46):
                timing=struct.unpack_from("=QQ",packet,len(packet)-16)
                packet=packet[:-16]
            native_only=playback and len(packet)==10 and packet[9:]==b"N"
            if (not native_only and len(packet) not in (1,9,26,30)) or packet[0]!=slot: raise ValueError("Unexpected ready slot")
            if (trace or playback) and len(packet)<9: raise ValueError("Missing capture sequence")
            if not enabled(): return
            if first_ready:
                first_ready()
                first_ready=None
            if native_only or preview_frames or ((playback or native_trace is not None) and not mapping_requested()):
                # This buffer has never been submitted to DRM. READY proves
                # its GPU fence completed, so the same producer can reuse it.
                if preview_frames:
                    preview_frames-=1
                else:
                    if queue.current is not None:
                        queue.detach()
                        wait()
                        restore_hdr()
                    if native_trace is not None: native_trace.write(f"{struct.unpack_from('=Q',packet,1)[0]}\n")
                channel.sendall(bytes([slot]))
                next_slot=slot
                break
            if before_commit:
                before_commit(packet[9:])
            if switch:
                switch()
                if native_trace is None and not playback: switch=None
            submitted=time.monotonic_ns()
            queue.ready(slot)
            committed=time.monotonic_ns()
            disconnected=False
            if (trace or playback) and os.environ.get("NIGHT_ARC_OUTPUT_BUFFERS")=="3":
                next_slot=queue.acquire()
                if next_slot is not None:
                    try: channel.sendall(bytes([next_slot]))
                    except (BrokenPipeError,ConnectionResetError): disconnected=True
            wait_start=time.monotonic_ns()
            stages=wait()
            wait_end=time.monotonic_ns()
            if timing and latency is not None:
                epoch,irq=timing
                try:
                    latency.sendto(struct.pack("=5Qc",epoch,struct.unpack_from("=Q",packet,1)[0],
                                               irq,*queue.last_flip,b"H"),"/run/nac-lipsync/frames.sock")
                except OSError:
                    pass
            if presented: presented(packet[9:])
            if playback:
                displayed+=1
                if displayed==1 or displayed%120==0:
                    progress=Path(os.environ["NIGHT_ARC_READER_READY"]).with_name("displayed")
                    tmp=progress.with_suffix(".tmp")
                    tmp.write_text(f"{displayed} {struct.unpack_from('=Q',packet,1)[0]} {queue.last_flip[0]}\n")
                    tmp.replace(progress)
            if trace:
                seq=struct.unpack_from("=Q",packet,1)[0]
                vblank,event_ns=queue.last_flip
                done=time.monotonic_ns()
                event_read,tx_start,tx_end=stages or (wait_end,0,0)
                trace.write(f"{seq},{slot},{submitted},{vblank},{event_ns},{done},{receive_start},{received},{committed},{wait_start},{event_read},{tx_start},{tx_end},{wait_end}\n")
            if disconnected: return
            break


def release_display_pool(drm_fd, queue, fbs, descriptors, remove_fb):
    with ExitStack() as resources:
        for fd in descriptors:
            resources.callback(os.close,fd)
        detached = True
        if queue is not None:
            try:
                queue.disable()
                queue.wait(drm_fd,1)
            except (OSError,ValueError,RuntimeError,TimeoutError) as exc:
                # A lost event cannot grant reuse. A successful blocking atomic
                # disable serializes behind the old commit, without an event.
                print("NIGHT_ARC_DETACH_RECOVERY",repr(exc),flush=True)
                try:
                    queue.submit.commit(None,0,0)
                except OSError as retry_exc:
                    if getattr(queue.submit,"menu",None):
                        menu_plane,menu_prop,old,active=queue.submit.menu
                        if active!=old:
                            set_plane_property(drm_fd,menu_plane,menu_prop,old)
                    if downstream_tx_disturbed() or retry_exc.errno in (errno.EINVAL,errno.ENODEV):
                        print("NIGHT_ARC_DETACH_OFFLINE_SKIP",repr(retry_exc),flush=True)
                        detached = False
                    else:
                        raise
        if detached:
            # Until detach succeeds, leave FB ownership on the native DRM file.
            for fb in fbs:
                resources.callback(remove_fb,drm_fd,fb)
        else:
            for fb in fbs:
                def _best_effort_rmfb(target_fb=fb):
                    try:
                        remove_fb(drm_fd,target_fb)
                    except OSError as rm_exc:
                        print("NIGHT_ARC_RMFB_OFFLINE_WARN",target_fb,repr(rm_exc),flush=True)
                resources.callback(_best_effort_rmfb)


def read_tx():
    start=time.monotonic_ns()
    tx=fields("/sys/class/amhdmitx/amhdmitx0/config")
    return start,time.monotonic_ns(),tx


def serve(drm_fd,menu_fb,path):
    owner_pid=os.getppid()
    stopping=False
    manual=os.environ.get("NIGHT_ARC_MANUAL_TRIAL")=="1"
    def stop(*_):
        nonlocal stopping
        stopping=True
    signal.signal(signal.SIGTERM,stop)
    def enabled():
        return not stopping and (manual or mapping_requested())
    # Parent creates a private directory for this foreground generation.
    path=Path(path)
    route=path.with_suffix(".route")
    with ThreadPoolExecutor(1) as monitor, socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET) as server:
        tx_query=None
        server.bind(str(path))
        try:
            server.listen(1)
            server.settimeout(.2)
            while not stopping:
                try: channel,_=server.accept()
                except socket.timeout: continue
                with channel:
                    if not enabled(): continue
                    rx=fields("/sys/class/hdmirx/hdmirx0/info")
                    if not (mapping_timing_422(rx)
                            and rx.get("HDR EOTF")=="SMPTE_ST_2048" and rx.get("Dolby Vision")=="0"): continue
                    in_w,in_h=int(rx["Hactive"]),int(rx["Vactive"])
                    rate100=int(rx["Frame Rate"])
                    hz_tag=round(rate100/100)
                    out_w,out_h=in_w,in_h
                    env_ow,env_oh=os.environ.get("NAC_OUTPUT_WIDTH",""),os.environ.get("NAC_OUTPUT_HEIGHT","")
                    if env_ow.isdecimal() and env_oh.isdecimal():
                        cw,ch=int(env_ow),int(env_oh)
                        if (cw,ch) in ((3840,2160),(2560,1440),(1920,1080)):
                            out_w,out_h=cw,ch
                    else:
                        try:
                            from backend import downstream_edid
                            out_w,out_h=resolve_output_dimensions(downstream_edid(),in_w,in_h,hz=rate100/100.0)
                        except (OSError,ValueError,ImportError):
                            pass
                    channel.settimeout(1)
                    try: descriptors,modifier=receive_pool(channel)
                    except (OSError,ValueError): continue
                    fbs=()
                    queue=None
                    revert=None
                    restore_output=None
                    file_error=None
                    try:
                        if os.environ.get('NIGHT_ARC_FRAC_TRIAL')=='1':
                            rates=[]
                            for _ in range(5):
                                sample=fields("/sys/class/hdmirx/hdmirx0/info").get("Frame Rate","")
                                if sample.isdecimal(): rates.append(int(sample))
                                time.sleep(.02)
                            median_rate=sorted(rates)[len(rates)//2] if rates else 0
                            frac_target=round(hz_tag*1000/1001*100)
                            if len(rates)<3 or not (frac_target-5<=median_rate<=frac_target+3):
                                print("NIGHT_ARC_FRAC_RX",rates,flush=True)
                                raise ValueError('Expected fractional input')
                            revert=fractional_timing(drm_fd,Path(os.environ["NIGHT_ARC_READER_READY"]).parent,nominal=hz_tag)
                        fbs=register_output_pool(drm_fd,descriptors,modifier,width=in_w,height=in_h)
                        commit=PlaneCommit.for_owner(drm_fd,92,0,menu_fb,fbs,modifier,
                                                     src_width=in_w,src_height=in_h,
                                                     crtc_width=out_w,crtc_height=out_h)
                        for slot in range(len(fbs)): commit.check(slot)
                        queue=Presentation(len(fbs),92,commit)
                        requested_ns=None
                        stable=0
                        saved_connector=None
                        active_wire_primaries="bt709" if os.environ.get("NAC_SDR_PRIMARIES")=="bt709" else "bt2020"
                        def apply_mapped_connector():
                            nonlocal saved_connector,active_wire_primaries
                            if saved_connector is not None:
                                return
                            try:
                                from backend import CONFIG_DIR,_read_setting,downstream_edid
                                sink=downstream_edid()
                                screen=CONFIG_DIR/"screens"/hashlib.sha256(sink).hexdigest()
                                gamut_pref=_read_setting(screen,"sdr_gamut") or "auto"
                                fmt=negotiate_mapped_format(sink,read_dc_cap(),out_w,out_h,rate100/100.0,is_lldv=False,sdr_gamut_pref=gamut_pref)
                                active_wire_primaries=fmt.wire_primaries
                                props=get_connector_properties(drm_fd,HDMI_CONNECTOR_ID)
                                cur_cs=props.get("color_space",(0,None))[1]
                                cur_depth=props.get("color_depth",(0,None))[1]
                                if cur_cs!=fmt.drm_color_space or cur_depth!=fmt.bit_depth:
                                    saved_connector=set_connector_color_format(drm_fd,fmt.color_space,fmt.bit_depth)
                            except (OSError,ValueError,KeyError,ImportError):
                                pass
                        def sync_wire(status):
                            nonlocal active_wire_primaries,requested_ns,stable
                            if len(status)!=21:
                                return
                            _,w_code,_,_=struct.unpack_from("=4B",status,17)
                            next_wire=_WIRE_CODE_MAP.get(w_code)
                            if not next_wire or next_wire==active_wire_primaries:
                                return
                            active_wire_primaries=next_wire
                            if requested_ns is not None:
                                params=Path("/sys/module/aml_media/parameters")
                                (params/"force_output").write_text("1" if next_wire=="bt709" else "2")
                                requested_ns=time.monotonic_ns()
                                stable=0
                        def arm_sdr():
                            nonlocal stable
                            apply=prepare_sdr(enabled,lambda:active_wire_primaries,out_w=out_w,out_h=out_h,hz_tag=hz_tag)
                            def switch():
                                nonlocal requested_ns,restore_output
                                if requested_ns is None:
                                    apply_mapped_connector()
                                    restore_output=restore_hdr
                                    requested_ns=apply()
                            if os.environ.get("NIGHT_ARC_EARLY_SDR_TRIAL")=="1":
                                switch()
                                wait_output("SDR",enabled,active_wire_primaries,out_w=out_w,out_h=out_h,hz_tag=hz_tag)
                                stable=3
                                print("NIGHT_ARC_SDR_READY",requested_ns,time.monotonic_ns(),flush=True)
                                return None
                            return switch
                        def restore_hdr():
                            nonlocal requested_ns,stable,restore_output,saved_connector
                            params=Path("/sys/module/aml_media/parameters")
                            try:
                                if native_policy()[0]!="2":
                                    try:
                                        (params/"hdr_policy").write_text("1")
                                    finally:
                                        (params/"force_output").write_text("0")
                                else:
                                    native_force=native_policy()[1]
                                    if (params/"force_output").read_text().strip()!=native_force:
                                        (params/"force_output").write_text(native_force)
                            finally:
                                if saved_connector is not None:
                                    old=dict(saved_connector)
                                    if "UPDATE" in old:
                                        old["UPDATE"]=1
                                    saved_connector=None
                                    try:
                                        commit_connector_properties(drm_fd,old,connector_id=HDMI_CONNECTOR_ID,allow_modeset=True,test_only=True)
                                    except OSError as exc:
                                        print(f"NIGHT_ARC_RESTORE_CONNECTOR_WARN {exc}",flush=True)
                            route.unlink(missing_ok=True)
                            requested_ns=None
                            stable=0
                            restore_output=None
                            print("NIGHT_ARC_NATIVE_REQUEST",time.monotonic_ns(),flush=True)
                        def wait_flip():
                            nonlocal stable,tx_query
                            queue.wait(drm_fd,1)
                            event_read=time.monotonic_ns()
                            if os.environ.get("NIGHT_ARC_OUTPUT_PROFILE")=="sdr-bt2020" and queue.current is not None:
                                if tx_query is None:
                                    tx_query=monitor.submit(read_tx)
                                if not tx_query.done(): return event_read,0,0
                                start,end,tx=tx_query.result()
                                tx_query=monitor.submit(read_tx)
                                if requested_ns is None or start<requested_ns: return event_read,start,end
                                matches=(tx.get("EOTF")=="SDR" and colourimetry_matches(tx,mapped_gamut(active_wire_primaries)) and
                                         vic_matches_output(tx.get("VIC",""),out_w,out_h,hz_tag))
                                if matches and stable<3:
                                    stable+=1
                                    if stable==3:
                                        print("NIGHT_ARC_SDR_READY",requested_ns,time.monotonic_ns(),flush=True)
                                elif not matches and (stable==3 or time.monotonic_ns()-requested_ns>3_000_000_000):
                                    raise RuntimeError(f"Unexpected mapped HDMI format: {tx}")
                                elif not matches:
                                    stable=0
                                return event_read,start,end
                            return event_read,0,0
                        last_status=None
                        def presented(status):
                            nonlocal last_status
                            if status!=last_status or not route.exists():
                                if playback and not route.exists():
                                    print("NIGHT_ARC_FIRST_FLIP",requested_ns,queue.last_flip[1],flush=True)
                                tmp=route.with_suffix(".route.tmp")
                                tmp.write_bytes(status or b"mapped")
                                tmp.replace(route)
                                last_status=status
                        marker=os.environ.get("NIGHT_ARC_READER_READY")
                        playback=os.environ.get("NIGHT_ARC_PLAYBACK")=="1"
                        log=Path(marker).with_name("flips.csv") if marker and not playback else None
                        with flip_trace(log) as trace, flip_trace(log.with_name("native-sequences") if manual and log else None) as native_trace:
                            if trace:
                                trace.write("capture_seq,output_slot,submit_ns,vblank,drm_event_ns,observed_ns,receive_start_ns,received_ns,commit_return_ns,wait_start_ns,event_read_ns,tx_start_ns,tx_end_ns,before_status_ns\n")
                            with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as latency:
                                latency.setblocking(False)
                                exchange(channel,queue,wait_flip,enabled,trace,
                                         arm_sdr if os.environ.get("NIGHT_ARC_OUTPUT_PROFILE")=="sdr-bt2020" else None,
                                         360 if os.environ.get("NIGHT_ARC_HANDOFF_TRIAL")=="1" and not manual else 0,
                                         native_trace,restore_hdr,path.with_suffix(".switchable").touch if manual else None,presented,playback,latency,
                                         before_commit=sync_wire if os.environ.get("NIGHT_ARC_OUTPUT_PROFILE")=="sdr-bt2020" else None)
                    except DisplayFileCleanupError as exc:
                        file_error=exc
                        print("NIGHT_ARC_PRESENT_ERROR",repr(exc),flush=True)
                    except (OSError,ValueError,RuntimeError,TimeoutError,StopIteration) as exc:
                        if downstream_tx_disturbed():
                            if requested_ns is not None or mapping_requested():
                                preserve_mapping_across_rehandshake(force=True)
                            print("NIGHT_ARC_DOWNSTREAM_HPD_EXIT",repr(exc),flush=True)
                        else:
                            print("NIGHT_ARC_PRESENT_ERROR",repr(exc),flush=True)
                    finally:
                        try:
                            with ExitStack() as cleanup:
                                cleanup.callback(route.unlink,missing_ok=True)
                                if revert: cleanup.callback(revert)
                                if restore_output: cleanup.callback(restore_output)
                                cleanup.callback(release_display_pool,drm_fd,queue,fbs,descriptors,remove_framebuffer)
                                path.with_suffix(".switchable").unlink(missing_ok=True)
                            if file_error is not None:
                                raise file_error
                        except Exception:
                            # fd 201 is a dup of the native parent's DRM file.
                            # Its SIGTERM handler tears down that generation;
                            # exiting only the Python child would retain FBs.
                            owner_exe=Path(f"/proc/{owner_pid}/exe")
                            if (owner_pid>1 and os.getppid()==owner_pid and
                                owner_exe.resolve().name in ("native","native-capture-trial") and
                                os.getppid()==owner_pid):
                                os.kill(owner_pid,signal.SIGTERM)
                            raise
        finally:
            path.unlink(missing_ok=True)

if __name__=="__main__":
    serve(int(sys.argv[1]),int(sys.argv[2]),sys.argv[3])
