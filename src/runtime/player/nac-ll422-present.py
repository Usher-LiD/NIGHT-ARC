"""Bounded 4K24 LLDV trial. Feed a privately unpacked real slot to the pinned native 81³ mapper."""
import argparse
import ctypes as C
import errno
import fcntl
import json
import mmap
import os
from pathlib import Path
import runpy
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
import time
from contextlib import ExitStack, contextmanager

from nac_ll422_import import import_native_slot

HERE = Path(__file__).resolve().parent
bench = runpy.run_path(str(HERE / "bench-ll422-chain.py"))
live = runpy.run_path(str(HERE / "nac-ll422-live.py"))
U, I, P = C.c_uint, C.c_int, C.c_void_p
clock = time.monotonic_ns
MOD = 0x0800000000000062


class RetiredInputNotice(OSError):
    """The VDIN epoch ended before a DMA-BUF was claimed."""


class SessionStopRequested(Exception):
    """Graceful SIGTERM/SIGINT exit requested between un-claimed frames."""


STOP_REQUESTED = [False]


def _read_rx_session_marker():
    edges = None
    eq_runs = None
    edid_rev = None
    try:
        for line in (live["RX"] / "nac_phy_diag").read_text().splitlines():
            if line.startswith("unlock_edges="):
                edges = line.strip()
            elif line.startswith("last_eq:"):
                for token in line.split():
                    if token.startswith("runs="):
                        eq_runs = token
                        break
    except OSError:
        pass
    try:
        edid_rev = os.stat("/run/night-arc-dv-edid.json").st_mtime_ns
    except OSError:
        pass
    return (edges, eq_runs, edid_rev)


def film_timing():
    from backend import fields, mapping_timing_422, mapping_timing_tvled
    samples = []
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        rx = fields(live["RX"] / "info")
        if (mapping_timing_422(rx) or mapping_timing_tvled(rx)) and rx.get("Dolby Vision") in ("1", "2"):
            samples.append(int(rx["Frame Rate"]))
            if len(samples) == 3:
                rate = sorted(samples)[1] / 100
                nominal = round(rate)
                fractional = (nominal in (24, 30, 48, 60, 120)) and (abs(rate - nominal * 1000 / 1001) < abs(rate - nominal))
                return int(rx["Hactive"]), int(rx["Vactive"]), nominal, fractional
        else:
            samples.clear()
        time.sleep(.015)
    raise RuntimeError("Dolby Vision film timing did not lock before display setup")


@contextmanager
def display(targets, directory, info):
    from display_owner import fractional_timing, release_display_pool
    from presentation import Presentation, PlaneCommit, register_output_pool, remove_framebuffer
    lib = C.CDLL(str(HERE / "display.so"), use_errno=True)
    lib.nac_open_film_panel.argtypes = [U,U,U,C.POINTER(U),C.POINTER(U),C.POINTER(C.c_uint64)]
    primary = U()
    geometry=(U*3)()
    offset=C.c_uint64()
    width,height,refresh,fractional = film_timing()
    out_w,out_h = OUT_W,OUT_H
    if (out_w,out_h)==(width,height):
        try:
            from backend import downstream_edid,resolve_output_dimensions
            out_w,out_h = resolve_output_dimensions(downstream_edid(),width,height,hz=refresh)
        except (OSError,ValueError,ImportError):
            out_w,out_h = width,height
    if (out_w,out_h)!=(width,height) and args.wire12:
        raise ValueError("12-bit carrier output cannot scale across mismatched CRTC dimensions")
    frac_policy_path = Path("/sys/class/amhdmitx/amhdmitx0/frac_rate_policy")
    saved_frac_policy = None
    want_frac = str(int(fractional))
    prev_frac_env = os.environ.get("NAC_FRAC_RATE_POLICY")
    os.environ["NAC_FRAC_RATE_POLICY"] = want_frac
    try:
        if frac_policy_path.exists():
            cur_frac = frac_policy_path.read_text().strip()
            if cur_frac in ("0", "1") and cur_frac != want_frac:
                saved_frac_policy = cur_frac
                frac_policy_path.write_text(want_frac)
        fd = lib.nac_open_film_panel(out_w,out_h,refresh,C.byref(primary),geometry,C.byref(offset))
        if fd < 0:
            error = C.get_errno()
            if saved_frac_policy is not None:
                try:
                    frac_policy_path.write_text(saved_frac_policy)
                except OSError:
                    pass
            raise OSError(error, f"{out_w}x{out_h}p{refresh} DRM primary: {os.strerror(error)}")
    finally:
        if prev_frac_env is None:
            os.environ.pop("NAC_FRAC_RATE_POLICY", None)
        else:
            os.environ["NAC_FRAC_RATE_POLICY"] = prev_frac_env
    with ExitStack() as stack:
        if saved_frac_policy is not None:
            def _restore_frac_sysfs():
                try:
                    frac_policy_path.write_text(saved_frac_policy)
                except OSError:
                    pass
            stack.callback(_restore_frac_sysfs)
        stack.callback(os.close, fd)
        stack.callback(fractional_timing(fd, directory, fractional=fractional, nominal=refresh))
        fbs = register_output_pool(fd, tuple(t[1] for t in targets), MOD, width=width, height=height)
        queue = None
        try:
            commit = PlaneCommit.for_owner(fd, 92, 0, primary.value, fbs, MOD,
                                           src_width=width, src_height=height,
                                           crtc_width=out_w, crtc_height=out_h)
            if args.wire12:
                from plane_layout import read_planes
                planes=read_planes(fd)
                menu=next(p for p in planes if p["fb"]==primary.value and p["crtc"]==92)
                movie=next(p for p in planes if p["id"]==commit.plane)
                alpha_id,alpha,_=menu["props"]["alpha"]
                if movie["id"]!=44 or alpha!=65535:
                    raise RuntimeError("Expected tested T7 movie plane and visible ARGB primary")
                # The primary remains available as a texture. Hide its separate
                # hardware blend atomically with the film and restore on detach.
                commit.menu=(menu["id"],alpha_id,alpha,0)
                commit.zpos=movie["props"]["zpos"][1]
                info["primary_fb"]=primary.value
            for i in range(len(fbs)):
                commit.check(i)
            queue = Presentation(len(fbs), 92, commit)
            info["plane"] = commit.plane
            info["mode"] = (directory / "fractional-vinfo").read_text().splitlines()[0]
            # Read the CRTC's checksum asynchronously in the kernel. Drain it
            # once per completed flip; correlate only matching vblank numbers.
            if args.playback and not args.audit_dir:
                yield queue, fd, None, (*geometry, offset.value)
                return
            crc = Path("/sys/kernel/debug/dri/0/crtc-0/crc")
            (crc / "control").write_text("vpp1")
            stack.callback((crc / "control").write_text, "NULL")
            crc_fd = os.open(crc / "data", os.O_RDONLY | os.O_NONBLOCK)
            stack.callback(os.close, crc_fd)
            yield queue, fd, crc_fd, (*geometry, offset.value)
        finally:
            release_display_pool(fd, queue, fbs, (), remove_framebuffer)


@contextmanager
def sdr_policy():
    from nac_ll422_transport import target_gamut
    film_policy = 1 if target_gamut()=="BT.709" else 2
    params = Path("/sys/module/aml_media/parameters")
    force, policy = params / "force_output", params / "hdr_policy"
    saved = [p.read_text().strip() for p in (force, policy)]
    if saved != ["0", "1"]:
        raise RuntimeError(f"unexpected initial HDMI policy {saved}")
    with ExitStack() as stack:
        applied = None
        def switch(enable=True, *, gamut=None):
            nonlocal applied
            target = (film_policy if gamut is None else gamut) if enable else None
            if target == applied:
                return
            if enable:
                entering = applied is None
                applied = target
                force.write_text(str(target))
                if entering:
                    policy.write_text("2")
            else:
                try:
                    try:
                        policy.write_text(saved[1])
                    except OSError:
                        pass
                finally:
                    try:
                        force.write_text(saved[0])
                    except OSError:
                        pass
                applied = None
        stack.callback(switch, False)
        yield switch


@contextmanager
def attached_panel(drm, vdin, geometry, queue, endpoint):
    read_fd,ready_fd=os.pipe()
    env=dict(os.environ, NIGHT_ARC_PANEL_STATE="/run/night-arc-panel.json",
             NIGHT_ARC_PRESENT_SOCKET=str(endpoint),
             NIGHT_ARC_ATTACHED_PLANE=" ".join(map(str,(drm,queue.submit.plane,queue.crtc,*queue.submit.fbs))))
    if args.playback:
        env["NIGHT_ARC_LL422_PLAYBACK"]="1"
    if args.wire12:
        env["NAC_LL422_PANEL_DAMAGE"]=str(endpoint.with_suffix(".damage"))
    with ExitStack() as stack:
        stack.callback(os.close,read_fd)
        try:
            child=subprocess.Popen([sys.executable,"-u",str(HERE/"nac-ll422-panel.py"),str(release),
                                   *map(str,(os.getpid(),drm,vdin,ready_fd,*geometry))],
                                   pass_fds=(drm,vdin,ready_fd),env=env)
        finally:
            os.close(ready_fd)
        def stop():
            child.terminate()
            try: child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        stack.callback(stop)
        if not select.select([read_fd],[],[],8)[0] or os.read(read_fd,1)!=b"1":
            raise RuntimeError("OSD did not attach to the 24p primary")
        yield child


def run_trial(m, lib, dpy, fun, target_factory, fences):
    from backend import fields
    from nac_ll422_transport import target_gamut
    from nac_output_format import colourimetry_matches
    def live_wire():
        policy=getattr(m,"frame_policy",None)
        return policy.wire_primaries if policy else os.environ.get("NAC_SDR_PRIMARIES","bt2020")
    film_gamut = target_gamut(live_wire())
    def api(name, ret, *types):
        return scope["gpuproc"](lib, name, ret, list(types))
    def ext(name, ret, *types):
        return fun(m.api, name, ret, list(types))
    if not (m.live_volume and m.direct_pairs and m.native_metadata is not None):
        raise RuntimeError("native statistics or 81³ mapper unavailable")
    with ExitStack() as stack:
        tex = U()
        api("glGenTextures", None, I, P)(1, C.byref(tex))
        stack.callback(api("glDeleteTextures", None, I, P), 1, C.byref(tex))
        m.active(0x84c0)
        m.bind(0x0de1, tex.value)
        api("glTexStorage2D", None, U,I,U,I,I)(0x0de1,1,0x8d76,PAIRS,H)
        for key in (0x2800,0x2801):
            api("glTexParameteri",None,U,U,I)(0x0de1,key,0x2600)
        m.offscreen_input = tex.value
        if not ext("nac_probe_input12", I,P,U,I)(m.ctx,tex.value,1):
            raise RuntimeError("lib rejected private 12-bit pair texture")
        m.submit_peak = ext("nac_probe_pair_peak", I,P)
        glsl = "#version 310 es\nprecision highp float; precision highp int;\n"
        film_tiles=os.environ.get("NAC_LL422_FILM_TILES")=="1"
        if film_tiles and (not args.two_pairs or args.stage_test or not args.wire12):
            raise ValueError("Film tiles require the 12-bit two-pair playback path")
        def unpack_program(name):
            body=(HERE/name).read_text()
            if film_tiles:
                layout="local_size_x=16, local_size_y=8"
                if body.count(layout)!=1:
                    raise ValueError("Unexpected two-pair unpack geometry")
                body=body.replace(layout,"local_size_x=32, local_size_y=4")
            sh=scope["shader"](lib,0x91b9,glsl+body)
            prog=api("glCreateProgram", U)()
            stack.callback(api("glDeleteProgram",None,U),prog)
            stack.callback(api("glDeleteShader",None,U),sh)
            api("glAttachShader",None,U,U)(prog,sh)
            api("glLinkProgram",None,U)(prog)
            linked=I()
            api("glGetProgramiv",None,U,U,P)(prog,0x8b82,C.byref(linked))
            if not linked.value:
                raise RuntimeError("LLDV unpack program did not link")
            return prog
        shader="nac-ll422-tunnel-words.comp" if args.equal_trial else "nac-ll422-tunnel.comp"
        prog=unpack_program("nac-ll422-tunnel-two-pairs.comp" if args.two_pairs else shader)
        stages=None
        if args.stage_test:
            words_prog=unpack_program("nac-ll422-tunnel-words.comp")
        is_tvled = os.environ.get("NAC_TVLED_RPU") == "1"
        sink_has_std_dv = False
        if is_tvled:
            try:
                sink_has_std_dv = "DV_RGB_444_8BIT" in Path("/sys/class/amhdmitx/amhdmitx0/dv_cap").read_text()
            except OSError:
                sink_has_std_dv = False
        if getattr(m, "frame_policy", None) is not None:
            m.frame_policy.route_code = (1 if getattr(m, "volume_rgba32f", False) else 2) if is_tvled else 0
        set_rpu_fn = ext("nac_set_rpu_payload", I, P, P, C.c_size_t, I, I) if is_tvled else None
        extract_rpu_fn = (
            ext("nac_extract_rpu_from_top", I, C.c_char_p, C.c_size_t, U, U,
                C.POINTER(U), P, C.c_size_t, C.POINTER(C.c_uint64), C.POINTER(C.c_uint16))
            if is_tvled else None
        )
        parse_rpu_fn = (
            ext("nac_parse_rpu_summary", I, P, C.c_size_t,
                C.POINTER(C.c_uint64), C.POINTER(C.c_uint16), C.POINTER(C.c_int16))
            if is_tvled else None
        )
        rpu_payload_buf = C.create_string_buffer(1024) if is_tvled else None
        rpu_meta_lines = U(4 if W >= 3840 else (6 if W >= 2560 else 8))
        rpu_shot_hash = C.c_uint64(0)
        rpu_info_arr = (C.c_uint16 * 8)()
        rpu_trim_arr = (C.c_int16 * 6)()
        top_meta_rows_max = 4 if W >= 3840 else (6 if W >= 2560 else 10)
        top_read_bytes = top_meta_rows_max * PITCH
        top_map_bytes = ((top_read_bytes + 4095) // 4096) * 4096
        rpu_ok_cnt = 0
        rpu_bad_streak = 0
        last_applied_rpu_input = None
        last_published_rpu_key = None
        last_rpu_bytes = b""
        last_l5_bars = (0, 0, 0, 0)
        scope_sampler = None
        if args.playback:
            from ui_status import GpuScopeSampler
            nom_fps = (int(rate_s) / 100.0) if (rate_s.isdecimal() and int(rate_s) > 0) else 24.0
            scope_sampler = GpuScopeSampler(adapter, W, H, PITCH, nominal_fps=nom_fps, is_tvled=is_tvled)
            stack.callback(scope_sampler.close)

        # The test's explicitly qualified TX format is limited BT.2020 NC;
        # the already player-processed signal is interpreted as PQ, no DRM/RPU injected.
        if args.playback and not is_tvled:
            from hdmi_source import legacy_avi
            avi = legacy_avi()
            if not (avi[1] in (0x63, 0x00, 0x02) and avi[2] in (0, 1, 2)):
                raise RuntimeError("LLDV requires a confirmed limited BT.2020 NC input")
            m.set_hdmi_source(bytes((1, 0x63, 1)) + avi[3:])
        else:
            m.set_hdmi_source(bytes([1,0x63])+bytes(70))
        m.reset(m.ctx)
        m.scene_key=None
        complete=fences(lib,dpy,None,m.error)
        original=m.fb[1]
        targets=[stack.enter_context(target_factory(lib,dpy,"heap-codecmm",MOD))
                 for _ in range(1 if args.preflight else 3)]
        if args.wire12:
            from nac_ll422_carrier import prepare_pair_target, bind_panel
            m.write_carrier=True
            prepare_pair_target(stack,m,api,scope["shader"],lib,discard_old=film_tiles,width=W,height=H)
        stack.callback(m.fb.__setitem__,1,original)
        def unpack(texture):
            m.input_tex=texture
            m.active(0x84c0)
            m.bind(0x0de1,texture)
            m.program(words_prog if stages and stages.fast else prog)
            m.bind_unpack_image(0,tex.value,0,0,0,0x88b9,0x8d76)
            if film_tiles:
                m.dispatch_unpack(W//128,H//4,1)
            else:
                m.dispatch_unpack(PAIRS//(32 if args.two_pairs else 16),H//8,1)
            m.unpack_barrier(0x428)
            m.source_ready=True
            m.restore()
        update_panel=None
        cached_panel=os.environ.get("NAC_LL422_CACHED_PANEL")=="1"
        def render(slot,row=None):
            profile=row is not None and args.tail_probe
            uploaded=0
            if profile:
                row["ui_start_ns"]=clock()
            if update_panel is not None:
                uploaded=update_panel(cached_panel or bool(stages and stages.fast))
            panel_open=(update_panel is not None) and not getattr(m,"panel_skipped",False)
            full_panel_open=panel_open and int(getattr(m,"panel_mode",1))==1
            if hasattr(m,"set_tetra_gear"):
                want_tetra=0 if (W>=3840 and (full_panel_open or getattr(m,"tetra_budget_backoff",False))) else m.base_use_tetra
                m.set_tetra_gear(want_tetra)
            if profile:
                row["ui_bytes"]=uploaded or 0
                row["ui_drawn"]=panel_open
                row["ui_done_ns"]=clock()
                m.stage_mark=lambda name:row.__setitem__(name+"_ns",clock())
            if stages and stages.probe:
                stages.mark("stats_start")
                m.queue_frame_stats()
            render_gpu_start_ns=clock()
            m.fb[1]=targets[slot][0]
            m.map_pairs(4,0,3)
            if profile:
                row["map_queued_ns"]=clock()
                del m.stage_mark
            with complete() as (_,signal,seen):
                if (row is not None and report.get("presented",0)>=4
                        and "input_done_ns" in row and "gpu_start_ns" in row):
                    frame_gpu_ms=((row["input_done_ns"]-row["gpu_start_ns"])+(seen-render_gpu_start_ns))/1e6
                    if hasattr(m,"note_frame_gpu_ms"):
                        m.note_frame_gpu_ms(frame_gpu_ms,panel_open=full_panel_open)
                    if scope_sampler is not None:
                        scope_sampler.note_gpu_ms(frame_gpu_ms)
                return signal,seen
        # Exercise the real 12-bit program, statistics dispatch, LUT and each
        # AFBC target before the VDIN epoch starts. Release this private carrier
        # before allocating the ten-slot pool. Reset the statistical history.
        with ExitStack() as warm:
            if args.wire12:
                # Exercise both programs on the real pair framebuffer before
                # capture starts, including the boundary across a chroma pair.
                warm_ui=U()
                api("glGenTextures",None,I,P)(1,C.byref(warm_ui))
                warm.callback(api("glDeleteTextures",None,I,P),1,C.byref(warm_ui))
                m.active(0x84c3)
                m.bind(0x0de1,warm_ui.value)
                api("glTexImage2D",None,U,I,I,I,I,I,U,U,P)(
                    0x0de1,0,0x8058,1,1,0,0x1908,0x1401,C.byref(U(0)))
                for key in (0x2800,0x2801):
                    api("glTexParameteri",None,U,U,I)(0x0de1,key,0x2600)
                warm_x=47 if W<3840 else 95
                warm_y=504 if H==1080 else 864 if H==1440 else 1008
                bind_panel(m,api,warm_ui.value,(warm_x,warm_y,1,1),width=W,height=H)
            raw=(args.preflight or HERE/"ordinary-same.raw").read_bytes()
            if len(raw)!=184320:
                raise ValueError("expected 16 native rows")
            size=PITCH*H
            alloc_bytes=((size+4095)//4096)*4096
            alloc=bytearray(struct.pack("=QIIQ",alloc_bytes,0,os.O_CLOEXEC|os.O_RDWR,0))
            with open("/dev/dma_heap/heap-codecmm","rb",buffering=0) as heap:
                fcntl.ioctl(heap,0xc0184800,alloc,True)
            fd=struct.unpack_from("=I",alloc,8)[0]
            warm.callback(os.close,fd)
            first_row,step_row=H//6,H*96//2160
            with mmap.mmap(fd,size,access=mmap.ACCESS_WRITE) as buf:
                fcntl.ioctl(fd,0x40086200,struct.pack("=Q",2))
                try:
                    for i,y in enumerate(range(first_row,first_row+15*step_row+1,step_row)):
                        buf[y*PITCH:(y+1)*PITCH]=raw[i*11520:i*11520+PITCH]
                finally:
                    fcntl.ioctl(fd,0x40086200,struct.pack("=Q",6))
            image=warm.enter_context(import_native_slot(api,dpy,fd,PITCH,H))
            report["prewarm_ms"]=[]
            for j in range(max(2,len(targets))):
                start=clock()
                unpack(image)
                with complete(m.queue_frame_stats): pass
                render(j % len(targets))
                report["prewarm_ms"].append((clock()-start)/1e6)
                if args.preflight:
                    report["frames"].append({"stats":list(m.native_metadata)})
            m.reset(m.ctx)
            m.scene_key=None
        if args.preflight:
            return
        queue,drm,crc_fd,geometry=stack.enter_context(display(targets,args.result.parent,report))
        panel_dir=stack.enter_context(tempfile.TemporaryDirectory(prefix="nac-ll422-panel-",dir="/run"))
        endpoint=Path(panel_dir)/"present.sock"
        if args.startup_overlap:
            from nac_ll422_transport import transport_tools
            transport_tools()
        if args.wire12:
            from nac_ll422_transport import transport,first_carrier_flip
            from nac_ll422_panel_buffer import panel_upload
            update_panel=panel_upload(stack,api,m,drm,geometry,endpoint.with_suffix(".damage"),
                                      cached=cached_panel)
            report["transport12"]=[]
        panel_child=None
        switch=stack.enter_context(sdr_policy())
        def live_switch(enable=True, *, gamut=None):
            if enable and gamut is None:
                gamut=1 if live_wire()=="bt709" else 2
            return switch(enable, gamut=gamut)
        crc_chunks=[]
        crc_closed=False
        def drain_crc():
            if crc_fd is None:
                return
            while True:
                try: data=os.read(crc_fd,16384)
                except BlockingIOError: break
                if not data: break
                if not crc_closed:
                    crc_chunks.append(data)
        def save_crc():
            drain_crc()
            args.result.with_suffix(".crc").write_bytes(b"".join(crc_chunks))
        if not args.playback:
            stack.callback(save_crc)
        epoch=clock()
        report["epoch"]=epoch
        textures={}
        identities={}
        slot_top_maps={}
        slot_full_maps={}
        @contextmanager
        def preimport(ctl, vdin_fd):
            nonlocal panel_child
            with ExitStack() as refs:
                entries=report["preimport"]=[]
                for slot in range(10 if args.preimport else 0):
                    start=clock()
                    ident=bytearray(struct.pack("=4Q",epoch,slot,vdin_fd,0))
                    fd=fcntl.ioctl(ctl,0x40204c78,ident,True)
                    try:
                        stat=os.fstat(fd)
                        key=(stat.st_dev,stat.st_ino)
                        if key in identities.values():
                            raise RuntimeError("duplicate preimported slot")
                        textures[slot]=refs.enter_context(import_native_slot(api,dpy,fd,PITCH,H))
                        if args.playback:
                            slot_full_maps[slot]=refs.enter_context(mmap.mmap(fd,PITCH*H,access=mmap.ACCESS_READ))
                            if is_tvled:
                                slot_top_maps[slot]=slot_full_maps[slot]
                        elif is_tvled:
                            slot_top_maps[slot]=refs.enter_context(mmap.mmap(fd,top_map_bytes,access=mmap.ACCESS_READ))
                        identities[slot]=key
                        entries.append(dict(slot=slot,inode=stat.st_ino,start_ns=start,end_ns=clock()))
                    finally:
                        os.close(fd)
                panel_child=refs.enter_context(attached_panel(drm,vdin_fd,geometry,queue,endpoint))
                if args.two_pairs and update_panel is not None:
                    report["initial_panel_bytes"]=update_panel() or 0
                    m.finish()
                yield
        if args.playback:
            parameter = Path("/sys/module/aml_media/parameters/nac_playback")
            previous = parameter.read_text().strip()
            if previous not in ("Y", "N"):
                raise RuntimeError("Unknown VDIN playback setting")
            stack.callback(parameter.write_text, previous)
            parameter.write_text("Y")
            if parameter.read_text().strip() != "Y":
                raise RuntimeError("Continuous VDIN delivery unavailable")
        ctl=stack.enter_context(live["writer"](epoch,preimport))
        session_rx_marker=_read_rx_session_marker()
        image_refs=stack.enter_context(ExitStack())
        poll=select.poll()
        poll.register(ctl,select.POLLIN)
        rows=report["frames"]
        stop_tx=Event()
        report["tx_samples"]=[]
        def sample_tx():
            while not stop_tx.wait(.75):
                start=clock()
                tx=fields("/sys/class/amhdmitx/amhdmitx0/config")
                report["tx_samples"].append([start,clock(),tx.get("VIC"),tx.get("EOTF"),tx.get("Colourimetry")])
                if args.audit_dir:
                    panel=Path("/run/night-arc-panel.json")
                    report["panel_samples"].append([start,tx.get("Colourspace"),tx.get("Colour depth"),
                            panel.exists() and not panel.with_suffix(".hidden").exists()])
                if "mapped_packets" not in report and tx.get("EOTF")=="SDR" and colourimetry_matches(tx, target_gamut(live_wire())):
                    report["mapped_packets"]=Path("/sys/class/amhdmitx/amhdmitx0/hdmitx_pkt_dump").read_text()
                    report["tx_hdr_status"]=Path("/sys/class/amhdmitx/amhdmitx0/hdmi_hdr_status").read_text().strip()
        last_status=None
        latency_socket = None
        latency_path = "/run/nac-lipsync/frames.sock"
        if args.playback and Path(latency_path).is_socket():
            latency_socket = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            latency_socket.setblocking(False)
        def finish_flip(row, marks=None):
            nonlocal last_status
            queue.wait(drm,1)
            row["vblank"],row["flip_ns"]=queue.last_flip
            if latency_socket is not None and "seq" in row and row["seq"] % 6 == 0:
                # A lost telemetry sample must never hold a display or input slot.
                try:
                    latency_socket.sendto(struct.pack("=5Q", epoch, row["seq"], row["irq_ns"],
                                                      row["vblank"], row["flip_ns"]), latency_path)
                except OSError:
                    pass
            if marks is not None:
                marks["event_received"]=clock()
            if panel_child.poll() is not None:
                raise RuntimeError("OSD exited during presentation")
            policy=getattr(m,"frame_policy",None)
            status=(policy.display_packet() if policy else b"") or struct.pack("=ddB",*m.display_range,policy.default_flags if policy else 3)
            if status!=last_status:
                tmp=endpoint.with_suffix(".new")
                tmp.write_bytes(status)
                tmp.replace(endpoint.with_suffix(".route"))
                last_status=status
            if marks is not None:
                marks["route_published"]=clock()
            drain_crc()
            if marks is not None:
                marks["crc_drained"]=clock()
        def import_frame(idx, with_stats=True):
            deadline_ms = 6500 if not idx else 2000
            waited_ms = 0
            ev = []
            while waited_ms < deadline_ms:
                if STOP_REQUESTED[0]:
                    raise SessionStopRequested()
                step = min(100, deadline_ms - waited_ms)
                ev = poll.poll(step)
                if ev:
                    break
                waited_ms += step
            if ev != [(ctl.fileno(), select.POLLIN)]:
                if STOP_REQUESTED[0]:
                    raise SessionStopRequested()
                raise TimeoutError(f"no VDIN notice at frame {idx}")
            notice=bytearray(32)
            fcntl.ioctl(ctl,live["POP"],notice,True)
            generation,slot,seq,irq=struct.unpack("=4Q",notice)
            if generation!=epoch or slot>=10:
                raise ValueError("stale VDIN notice")
            row=dict(seq=seq,in_slot=slot,irq_ns=irq,pop_ns=clock())
            try:
                fd=fcntl.ioctl(ctl,live["CLAIM"],bytearray(struct.pack("=4Q",epoch,slot,seq,0)),True)
            except OSError as error:
                if error.errno != errno.ESTALE:
                    raise
                raise RetiredInputNotice(error.errno,error.strerror) from error
            released = False
            try:
                if args.preimport:
                    stat=os.fstat(fd)
                    if (stat.st_dev,stat.st_ino)!=identities[slot]:
                        raise RuntimeError("claimed storage differs from preimported slot")
                elif slot not in textures:
                    textures[slot]=image_refs.enter_context(import_native_slot(api,dpy,fd,PITCH,H))
                    if args.playback:
                        slot_full_maps[slot]=image_refs.enter_context(mmap.mmap(fd,PITCH*H,access=mmap.ACCESS_READ))
                        if is_tvled:
                            slot_top_maps[slot]=slot_full_maps[slot]
                    elif is_tvled:
                        slot_top_maps[slot]=image_refs.enter_context(mmap.mmap(fd,top_map_bytes,access=mmap.ACCESS_READ))
                if is_tvled and slot in slot_top_maps:
                    nonlocal rpu_ok_cnt, rpu_bad_streak, last_applied_rpu_input, last_published_rpu_key, last_rpu_bytes, last_l5_bars
                    fcntl.ioctl(fd, 0x40086200, struct.pack("=Q", 1))
                    try:
                        top_slice = slot_top_maps[slot][:top_read_bytes]
                    finally:
                        fcntl.ioctl(fd, 0x40086200, struct.pack("=Q", 5))
                    plen = extract_rpu_fn(
                        top_slice, len(top_slice), PITCH, W,
                        C.byref(rpu_meta_lines), rpu_payload_buf, 1024,
                        C.byref(rpu_shot_hash), rpu_info_arr,
                    )
                    if plen <= 0:
                        try:
                            from backend import RPU_SYSFS_RAW, rpu_sysfs_status
                            rst = rpu_sysfs_status()
                            if rst.get("valid") == 1 and int(rst.get("len") or 0) > 0:
                                sys_raw = RPU_SYSFS_RAW.read_bytes()[: int(rst["len"])]
                                if 71 <= len(sys_raw) <= 1024:
                                    rpu_payload_buf.raw = sys_raw.ljust(1024, b"\x00")
                                    if (parse_rpu_fn is not None and
                                            parse_rpu_fn(rpu_payload_buf, len(sys_raw),
                                                         C.byref(rpu_shot_hash), rpu_info_arr, rpu_trim_arr) == 1):
                                        plen = len(sys_raw)
                                        rpu_meta_lines.value = 4 if W >= 3840 else (6 if W >= 2560 else 8)
                        except Exception:
                            plen = 0
                    if plen > 0:
                        rpu_ok_cnt += 1
                        rpu_bad_streak = 0
                        l5_l, l5_r, l5_t, l5_b = (int(rpu_info_arr[4]), int(rpu_info_arr[5]),
                                                  int(rpu_info_arr[6]), int(rpu_info_arr[7]))
                        if l5_l + l5_r >= W - 64:
                            l5_l = l5_r = 0
                        if l5_t + l5_b >= H - 64:
                            l5_t = l5_b = 0
                        last_rpu_bytes = rpu_payload_buf.raw[:plen]
                        last_l5_bars = (l5_l, l5_r, l5_t, l5_b)
                        if hasattr(m, "set_tvled_frame_state"):
                            m.set_tvled_frame_state(True, int(rpu_meta_lines.value), (l5_l, l5_t, W - l5_r, H - l5_b))
                        if getattr(m, "frame_policy", None) is not None:
                            m.policy_stats()
                            rmode_s = m.frame_policy.dv_rpu_mode
                            trims_s = m.frame_policy.dv_trims
                        else:
                            rmode_s, trims_s = "dv_ref", "on"
                        rmode_i = {"dv_ref": 1, "custom": 2, "hybrid": 3}.get(rmode_s, 1)
                        trims_i = 0 if trims_s == "off" else 1
                        rpu_input_key = (int(rpu_shot_hash.value), int(plen), rmode_i, trims_i)
                        need_apply = (rpu_input_key != last_applied_rpu_input) or not getattr(m, "rpu_frame_active", False)
                        applied_ok = bool(set_rpu_fn(m.ctx, rpu_payload_buf, plen, rmode_i, trims_i)) if need_apply else True
                        if applied_ok:
                            last_applied_rpu_input = rpu_input_key
                            m.rpu_frame_active = True
                            m.rpu_scene_key = (
                                int(rpu_shot_hash.value),
                                int(plen),
                                rmode_i,
                                trims_i,
                                getattr(m, "display_request", None),
                                getattr(m, "style", None),
                                getattr(m, "gamut_request", None),
                                getattr(m, "lut3d_applied", None),
                            )
                            pub_key = (int(rpu_shot_hash.value), rmode_i, trims_i)
                            if pub_key != last_published_rpu_key:
                                last_published_rpu_key = pub_key
                                try:
                                    from backend import publish_live_rpu_telemetry
                                    has_trims_now = False
                                    if parse_rpu_fn is not None and parse_rpu_fn(rpu_payload_buf, plen, None, None, rpu_trim_arr) == 1:
                                        has_trims_now = bool(rpu_trim_arr[5])
                                    publish_live_rpu_telemetry(
                                        engine="gpu",
                                        grid=97 if getattr(m, "volume_rgba32f", False) else 81,
                                        shot_hash=f"0x{int(rpu_shot_hash.value):016x}",
                                        cm_version=int(rpu_info_arr[0]),
                                        color_space=int(rpu_info_arr[1]),
                                        l1_peak_nits=int(rpu_info_arr[2]),
                                        l1_avg_nits=int(rpu_info_arr[3]),
                                        l5_bars=[l5_l, l5_r, l5_t, l5_b],
                                        has_trims=has_trims_now,
                                        trims_enabled=bool(trims_i),
                                        rpu_mode=rmode_s,
                                    )
                                except Exception:
                                    pass
                    else:
                        rpu_bad_streak += 1
                if scope_sampler is not None and (idx % 6) == 0 and slot in slot_full_maps:
                    pol = getattr(m, "frame_policy", None)
                    st_pair = getattr(m, "style", None) or ("spline", "1.00")
                    dr_pair = getattr(m, "display_range", None) or (100.0, 0.005)
                    p_pq = C.c_float(0.0)
                    a_pq = C.c_float(0.0)
                    if not is_tvled and hasattr(m, "peak"):
                        try:
                            m.peak(m.ctx, C.byref(p_pq), C.byref(a_pq))
                        except Exception:
                            pass
                    grid_n = 97 if getattr(m, "volume_rgba32f", False) else 81
                    if not with_stats:
                        r_lbl = "原生直通"
                    elif is_tvled:
                        r_lbl = f"{grid_n}³ RPU 映射"
                    else:
                        r_lbl = "81³ 映射"
                    scope_sampler.maybe_capture(
                        idx, fd, slot_full_maps[slot],
                        meta_rows=int(rpu_meta_lines.value) if is_tvled else 0,
                        l5_bars=last_l5_bars if is_tvled else (0, 0, 0, 0),
                        rpu_bytes=last_rpu_bytes if is_tvled else None,
                        rpu_mode=getattr(pol, "dv_rpu_mode", "dv_ref"),
                        trims_on=(getattr(pol, "dv_trims", "on") != "off"),
                        shot_hash=int(rpu_shot_hash.value) if is_tvled else 0,
                        grid=grid_n,
                        route_label=r_lbl,
                        curve_name=str(st_pair[0]),
                        gamma=float(st_pair[1]),
                        dst_peak=float(dr_pair[0] or 100.0),
                        dst_black=float(dr_pair[1] if dr_pair[1] is not None else 0.005),
                        src_peak_pq=float(p_pq.value),
                        src_avg_pq=float(a_pq.value),
                        l1_avg_nits=float(rpu_info_arr[3]) if is_tvled else 0.0,
                        l1_max_nits=float(rpu_info_arr[2]) if is_tvled else 0.0,
                        dvfix_active=bool(is_tvled and rpu_bad_streak >= 12 and rpu_ok_cnt == 0),
                        container=live_wire(),
                        lut_slot=getattr(pol, "gamut_mode", "bt2020"),
                        lut_active=bool(pol and pol.lut3d_spec[0]),
                    )
                row["gpu_start_ns"]=clock()
                unpack(textures[slot])
                queue_stats=(not is_tvled) and with_stats and not (stages and stages.probe)
                with complete(m.queue_frame_stats if queue_stats else None) as (fence,_,seen):
                    if args.tail_probe:
                        row["release_start_ns"]=clock()
                    fcntl.ioctl(ctl,live["RELEASE"],struct.pack("=4Q",epoch,slot,seq,fence))
                    released = True
                    if args.tail_probe:
                        row["release_end_ns"]=clock()
                    row["input_done_ns"]=seen
            finally:
                if not released:
                    try:
                        with complete() as (emerg_fence, _, _):
                            fcntl.ioctl(ctl, live["RELEASE"], struct.pack("=4Q", epoch, slot, seq, emerg_fence))
                            released = True
                    except Exception as rel_exc:
                        print("NAC_LL422_EMERGENCY_RELEASE_ERR", repr(rel_exc), flush=True)
                os.close(fd)
            return row
        if args.playback:
            from backend import (
                MAPPING_REQUEST,
                PRESERVE_MAPPING_UNTIL,
                hdcp_diag,
                latch_hdcp_session,
                mapping_requested,
                preserve_mapping_across_rehandshake,
                vpp_low_latency_mode,
            )
            from display_owner import downstream_tx_disturbed
            from hdmi_source import legacy_avi
            import errno
            ready = endpoint.with_suffix(".switchable")
            route = endpoint.with_suffix(".route")
            report.update(delivered=0, presented=0, toggles=0)
            mapped = False
            tearing_down = False
            saw_tx_disturbance = False
            def _check_tx_disturbed():
                nonlocal saw_tx_disturbance
                if downstream_tx_disturbed():
                    saw_tx_disturbance = True
                return saw_tx_disturbance
            active_reassert_carrier = None
            carrier_watch_frames = 0
            def on_gamut_wire_change(wire):
                nonlocal carrier_watch_frames
                if mapped:
                    switch(True, gamut=1 if wire=="bt709" else 2)
                    carrier_watch_frames = 36
                    if active_reassert_carrier is not None:
                        active_reassert_carrier(check_tx=True)
            m.on_wire_primaries_change = on_gamut_wire_change
            output_route=ExitStack()
            pending_audit=None
            prefetched=None
            startup_slots=set()
            armed_slot=None
            early_setup=os.environ.get("NAC_LL422_ARM_REAL_FRAME")=="1" and args.startup_overlap
            setup_worker=ThreadPoolExecutor(max_workers=1) if early_setup else None
            def begin_transport(pool):
                if args.wire12:
                    setup=transport(drm,live_switch,report["transport12"],live_wire,out_w=OUT_W,out_h=OUT_H,hz_tag=HZ_TAG)
                else:
                    from nac_ll422_transport import ten_bit_output
                    setup=ten_bit_output(drm,live_switch,report.setdefault("last_transport10",{}),live_wire,out_w=OUT_W,out_h=OUT_H,hz_tag=HZ_TAG)
                return pool.submit(output_route.enter_context,setup)
            start_flush = (api("glFlush",None) if args.startup_overlap and
                           os.environ.get("NAC_LL422_STARTUP_READ_AHEAD")=="1" else None)
            read_before_flip = (start_flush is not None and
                                os.environ.get("NAC_LL422_READ_BEFORE_FLIP")=="1")
            if args.audit_dir:
                audit_file=args.audit_dir/f"{epoch}.json"
                report["target_frames"]=args.frames
                report["panel_samples"]=[]
                def save_audit():
                    audit_file.with_suffix(".crc").write_bytes(b"".join(crc_chunks))
                    audit_file.write_text(json.dumps(report,allow_nan=False))
                stack.callback(save_audit)
                audit_start = Event()
                def sample_mapped_output():
                    audit_start.wait()
                    if stop_tx.is_set():
                        return
                    print("NAC_LL422_AUDIT_START", report["first_mapped_seq"], flush=True)
                    print("NAC_LL422_ROUTE", "mapped", report["first_mapped_seq"], flush=True)
                    sample_tx()
                sampler = Thread(target=sample_mapped_output)
                sampler.start()
                stack.callback(sampler.join)
                stack.callback(audit_start.set)
                stack.callback(stop_tx.set)
            if args.stage_test:
                from nac_ll422_stages import MovieStages
                stages=MovieStages(m,stack,args.frames)
            def audit_flip(row, marks=None):
                finish_flip(row, marks)
                if args.audit_dir and row and len(rows)<args.frames:
                    rows.append(row)
                    if len(rows)==args.frames:
                        report["tx"]=fields("/sys/class/amhdmitx/amhdmitx0/config")
                        report["mali_hz"]=int(bench["CLOCK"].read_text())
                        print("NAC_LL422_AUDIT_FRAMES",len(rows),flush=True)
            def source_valid():
                # Sysfs timing and the AVI packet are sampled independently;
                # one transient reading during a modeset must not end a film.
                for delay in (0, .035, .045, .055):
                    if delay:
                        time.sleep(delay)
                    _check_tx_disturbed()
                    rx = fields('/sys/class/hdmirx/hdmirx0/info')
                    try:
                        h14_enc = (int(rx.get('HDCP14 state', '0').strip(), 0) & 2) != 0
                    except ValueError:
                        h14_enc = False
                    try:
                        h22_enc = (int(rx.get('HDCP22 state', '0').strip(), 0) & 2) != 0
                    except ValueError:
                        h22_enc = False
                    if h14_enc or h22_enc:
                        return False
                    if is_tvled:
                        if live['chart_signal'](W, H):
                            return True
                    else:
                        avi = legacy_avi()
                        if live['chart_signal'](W, H) and avi[1] in (0x63, 0x00, 0x02) and avi[2] in (0, 1, 2):
                            return True
                report['end_input'] = {k:rx.get(k) for k in ('Hactive','Vactive','Frame Rate','Color Space','Dolby Vision')}
                return False
            def confirm_input_retirement():
                # A rejected CLAIM transfers no DMA-BUF. RX may still report the
                # old timing while VDIN is already stopping for the source change.
                start=time.monotonic()
                lost_since=None
                reason=None
                while time.monotonic()-start<.9:
                    _check_tx_disturbed()
                    header=live["VDIN"].read_text().splitlines()[0].split()
                    if "active=0" in header or any(x.startswith("epoch=") and x!=f"epoch={epoch}" for x in header):
                        reason="pool retired"
                        break
                    now=time.monotonic()
                    if live["chart_signal"](W, H):
                        lost_since=None
                    elif lost_since is None:
                        lost_since=now
                    elif now-lost_since>=.06:
                        reason="source changed"
                        break
                    time.sleep(.02)
                report["retired_claim"]={"reason":reason,"elapsed_ms":round(1000*(time.monotonic()-start),3)}
                return reason is not None
            def classify_input_interruption(*, from_retired_claim=False):
                if from_retired_claim and confirm_input_retirement():
                    return "input ended before claim"
                if not live["chart_signal"](W, H):
                    return "input ended"
                if _read_rx_session_marker() != session_rx_marker:
                    return "input rehandshook"
                if not from_retired_claim and confirm_input_retirement():
                    return "input ended before claim"
                return None
            def show_native():
                nonlocal last_status, active_reassert_carrier, carrier_watch_frames
                active_reassert_carrier = None
                carrier_watch_frames = 0
                try:
                    try:
                        queue.wait(drm, 1)
                    except (TimeoutError, OSError):
                        pass
                    try:
                        queue.detach()
                    except OSError as exc:
                        if not (tearing_down or _check_tx_disturbed() or exc.errno in (errno.EINVAL, errno.ENODEV)):
                            raise
                        print("NAC_LL422_DETACH_SKIP", repr(exc), flush=True)
                    else:
                        try:
                            queue.wait(drm, 1)
                        except (TimeoutError, OSError):
                            pass
                finally:
                    try:
                        output_route.close()
                    except (OSError, RuntimeError) as exc:
                        if not (tearing_down or _check_tx_disturbed()):
                            raise
                        print("NAC_LL422_ROUTE_CLOSE_WARN", repr(exc), flush=True)
                    finally:
                        try:
                            switch(False)
                        finally:
                            route.unlink(missing_ok=True)
                            last_status = None
            def prepare_startup(first_slot,first_row,setup=None):
                nonlocal prefetched, active_reassert_carrier
                buffered=[(first_slot,first_row)]
                startup_slots.add(first_slot)
                try:
                    with ExitStack() as setup_scope:
                        task=setup if setup is not None else begin_transport(
                            setup_scope.enter_context(ThreadPoolExecutor(max_workers=1)))
                        # A compatible 10-bit connector can be ready before the
                        # first flip. Keep the next real frame in a second output
                        # buffer so the first flip wait cannot stall its render.
                        minimum_ready=1 if args.wire12 else 2
                        while (not task.done() or len(buffered)<minimum_ready) and queue.free and mapping_requested() and not STOP_REQUESTED[0]:
                            try:
                                item=import_frame(report["delivered"])
                            except SessionStopRequested:
                                report["end"]="terminated"
                                return []
                            except (RetiredInputNotice, OSError, TimeoutError) as exc:
                                reason=classify_input_interruption(from_retired_claim=isinstance(exc, RetiredInputNotice))
                                if not reason:
                                    raise
                                report["end"]=reason
                                return []
                            report["delivered"]+=1
                            slot=queue.acquire()
                            signal,seen=render(slot,item)
                            startup_slots.add(slot)
                            item.update(out_slot=slot,gpu_fence_ns=signal,gpu_observed_ns=seen,rebuilt=bool(m.table_rebuilt))
                            buffered.append((slot,item))
                        # The fourth input can reside in the existing private
                        # texture until a confirmed flip frees an output slot.
                        if not task.done() and mapping_requested() and not STOP_REQUESTED[0]:
                            try:
                                prefetched=import_frame(report["delivered"])
                            except SessionStopRequested:
                                report["end"]="terminated"
                                return []
                            except (RetiredInputNotice, OSError, TimeoutError) as exc:
                                reason=classify_input_interruption(from_retired_claim=isinstance(exc, RetiredInputNotice))
                                if not reason:
                                    raise
                                report["end"]=reason
                                return []
                            report["delivered"]+=1
                            if start_flush is not None:
                                # The next EGL operation may wait on the connector for several refreshes.
                                start_flush()
                                prefetched["startup_stats_flushed_ns"]=clock()
                        verify=task.result()
                    if STOP_REQUESTED[0] or not mapping_requested() or not source_valid():
                        if STOP_REQUESTED[0]:
                            report.setdefault("end","terminated")
                        return []
                    first_row["submit_ns"]=clock()
                    queue.ready(first_slot)
                    startup_slots.discard(first_slot)
                    buffered.pop(0)
                    queue.wait(drm,1)
                    verify()
                    active_reassert_carrier=getattr(verify,"reassert_carrier",None)
                    result=buffered.copy()
                    buffered.clear()
                    return result
                finally:
                    # Only completed GPU writes which were never submitted.
                    for slot,_ in buffered:
                        if slot in queue.rendering:
                            queue.rendering.remove(slot)
                            queue.free.add(slot)
                        startup_slots.discard(slot)
            selected = False
            try:
                try:
                    while True:
                        if STOP_REQUESTED[0]:
                            report["end"] = "terminated"
                            break
                        count = report["delivered"]
                        if args.audit_dir and not mapped:
                            drain_crc()
                            if not rows:
                                crc_chunks.clear()
                        if count % 4 == 0:
                            diag = hdcp_diag()
                            vpp_mode = vpp_low_latency_mode()
                            hdcp_triggered = bool(diag.get("hdcp_sts") or diag.get("handshake_active"))
                            vpp_triggered = (vpp_mode == "force") or (vpp_mode == "auto_allm" and bool(diag.get("allm")))
                            if hdcp_triggered or vpp_triggered:
                                preserve_mapping_across_rehandshake()
                                if hdcp_triggered:
                                    latch_hdcp_session()
                                report["end"] = "hdcp handoff to vpp" if hdcp_triggered else "vpp policy handoff"
                                print(f"NAC_LL422_HANDOFF_VPP reason={report['end']} count={count}", flush=True)
                                break
                        if count % 12 == 0:
                            _check_tx_disturbed()
                            if is_tvled and rpu_bad_streak >= 24 and rpu_ok_cnt == 0:
                                try:
                                    from backend import check_dvfix_watchdog
                                    if check_dvfix_watchdog(bad_streak_override=rpu_bad_streak, ok_cnt_override=rpu_ok_cnt):
                                        report["end"] = "dvfix fallback to lldv"
                                        break
                                except Exception:
                                    pass
                        if count % 12 == 0 and not source_valid():
                            rx_chk = fields('/sys/class/hdmirx/hdmirx0/info')
                            if rx_chk.get('HDCP14 state', '0') != '0' or rx_chk.get('HDCP22 state', '0') != '0':
                                preserve_mapping_across_rehandshake()
                                latch_hdcp_session()
                                report["end"] = "hdcp handoff to vpp"
                            else:
                                report["end"] = "input changed"
                            break
                        if panel_child.poll() is not None:
                            raise RuntimeError("Playback panel exited")
                        selected = mapping_requested()
                        if is_tvled and sink_has_std_dv and not selected:
                            report["end"] = "tvled native passthrough handoff"
                            break
                        request_seen=clock() if selected and not mapped else None
                        arm=early_setup and not selected and not mapped and armed_slot is None
                        if selected and stages:
                            stages.begin(report["presented"])
                        try:
                            if prefetched is None:
                                row=import_frame(count,with_stats=selected or arm)
                                report["delivered"]+=1
                            else:
                                row,prefetched=prefetched,None
                                if not selected and m.peak_pending:
                                    m.finish_frame_stats()
                        except SessionStopRequested:
                            report["end"] = "terminated"
                            break
                        except RetiredInputNotice:
                            _check_tx_disturbed()
                            reason = classify_input_interruption(from_retired_claim=True)
                            if not reason:
                                raise
                            report["end"] = reason
                            break
                        except (OSError, TimeoutError):
                            _check_tx_disturbed()
                            reason = classify_input_interruption(from_retired_claim=False)
                            if not reason:
                                raise
                            report["end"] = reason
                            break
                        if arm:
                            # Prepare one real picture before advertising a switch. It remains
                            # private until the first requested frame has its own output fence.
                            armed_slot=queue.acquire()
                            if armed_slot is None:
                                raise RuntimeError("No output available for native prearm")
                            startup_slots.add(armed_slot)
                            _,armed_at=render(armed_slot)
                            report["prearmed_real_frame"]={"seq":row["seq"],"fence_ns":armed_at}
                            m.reset(m.ctx)
                            m.scene_key=None
                            last_applied_rpu_input=None
                        if not count:
                            ready.touch()
                        if selected:
                            if request_seen is not None and args.audit_dir:
                                row["request_seen_ns"]=request_seen
                                report.setdefault("requested_sequences",[row["seq"]])
                            out = queue.acquire()
                            if out is None:
                                raise RuntimeError("No retired output buffer")
                            setup=None
                            if not mapped and armed_slot is not None:
                                row["setup_requested_ns"]=clock()
                                setup=begin_transport(setup_worker)
                            signal,seen=render(out,row)
                            if armed_slot is not None:
                                queue.rendering.remove(armed_slot)
                                queue.free.add(armed_slot)
                                startup_slots.discard(armed_slot)
                                armed_slot=None
                            if (((read_before_flip and mapped) or "startup_stats_flushed_ns" in row)
                                    and queue.pending is not None and prefetched is None and
                                    poll.poll(0)==[(ctl.fileno(),select.POLLIN)]):
                                # This output fence also completes all reads of the private input.
                                # Unpack one already waiting notice before waiting for the prior flip.
                                try:
                                    prefetched=import_frame(report["delivered"])
                                except SessionStopRequested:
                                    queue.rendering.remove(out)
                                    queue.free.add(out)
                                    report["end"]="terminated"
                                    break
                                except (RetiredInputNotice, OSError, TimeoutError) as exc:
                                    reason=classify_input_interruption(from_retired_claim=isinstance(exc, RetiredInputNotice))
                                    if not reason:
                                        raise
                                    # This completed output has never been handed to KMS.
                                    queue.rendering.remove(out)
                                    queue.free.add(out)
                                    report["end"]=reason
                                    break
                                report["delivered"]+=1
                                row["next_input_released_ns"]=clock()
                                if read_before_flip:
                                    start_flush()
                            if queue.pending is not None:
                                audit_flip(pending_audit if pending_audit is not None else {})
                                pending_audit=None
                            trace=args.audit_dir and len(rows)<args.frames
                            if trace:
                                row.update(out_slot=out,gpu_fence_ns=signal,gpu_observed_ns=seen,
                                           rebuilt=bool(m.table_rebuilt),submit_ns=clock())
                                if stages:
                                    stages.record(row)
                            buffered=[]
                            if not mapped and args.startup_overlap:
                                buffered=prepare_startup(out,row,setup)
                                if queue.current!=out:
                                    output_route.close()
                                    if "end" in report or not source_valid():
                                        report.setdefault("end","input changed during HDMI setup")
                                        break
                                    continue
                            elif not mapped and args.wire12:
                                verify=first_carrier_flip(output_route,transport(drm,live_switch,report["transport12"],live_wire,out_w=OUT_W,out_h=OUT_H,hz_tag=HZ_TAG),
                                                          queue,drm,out)
                                active_reassert_carrier=getattr(verify,"reassert_carrier",None)
                            else:
                                if not mapped:
                                    if os.environ.get("NAC_LL422_OUTPUT_DEPTH") in ("8","10"):
                                        from nac_ll422_transport import ten_bit_output
                                        output_route.enter_context(ten_bit_output(drm,live_switch,current_wire=live_wire,out_w=OUT_W,out_h=OUT_H,hz_tag=HZ_TAG))
                                    else:
                                        live_switch()
                                if mapped and active_reassert_carrier is not None:
                                    active_reassert_carrier(check_tx=(carrier_watch_frames > 0 and carrier_watch_frames % 4 == 1))
                                    if carrier_watch_frames > 0:
                                        carrier_watch_frames -= 1
                                queue.ready(out)
                            if not mapped:
                                marks = {} if args.audit_dir and not report.get("audit_started") else None
                                audit_flip(row if trace or latency_socket is not None else {}, marks)
                                if args.audit_dir and not report.get("audit_started"):
                                    report["audit_started"]=True
                                    report["first_mapped_seq"]=row["seq"]
                                    audit_start.set()
                                    marks["sampler_signalled"]=clock()
                                    report["first_flip_work_ns"]=marks
                                for slot,item in buffered:
                                    if queue.pending is not None:
                                        audit_flip(pending_audit if pending_audit is not None else {})
                                    item["submit_ns"]=clock()
                                    queue.ready(slot)
                                    item["submit_return_ns"]=clock()
                                    startup_slots.discard(slot)
                                    pending_audit=item if trace or latency_socket is not None else None
                                    report["presented"]+=1
                            elif trace or latency_socket is not None:
                                pending_audit=row
                            if args.audit_dir and len(rows)==args.frames and not crc_closed:
                                if queue.last_flip[0]-rows[-1]["vblank"]>=3:
                                    drain_crc()
                                    stop_tx.set()
                                    crc_closed=True
                            report["presented"] += 1
                        elif mapped:
                            show_native()
                        if selected != mapped:
                            report["toggles"] += 1
                            if not (selected and args.audit_dir and report["toggles"]==1):
                                print("NAC_LL422_ROUTE", "mapped" if selected else "native",
                                      row["seq"], flush=True)
                        mapped = selected
                except (OSError, TimeoutError, RuntimeError) as exc:
                    if _check_tx_disturbed():
                        report["end"] = "downstream hpd lost"
                        print(f"NAC_LL422_DOWNSTREAM_HPD_EXIT count={report['delivered']} err={exc!r}", flush=True)
                    else:
                        raise
                _check_tx_disturbed()
                if (mapped or selected or MAPPING_REQUEST.is_file()) and (
                    saw_tx_disturbance or report.get("end") in ("input rehandshook", "downstream hpd lost")
                ):
                    preserve_mapping_across_rehandshake(force=True)
                    print(f"NAC_LL422_PRESERVE_MAPPING reason={report.get('end')} tx_disturbed={saw_tx_disturbance}", flush=True)
            finally:
                tearing_down = True
                if setup_worker is not None:
                    setup_worker.shutdown(wait=True)
                for slot in list(queue.rendering):
                    queue.rendering.remove(slot)
                    queue.free.add(slot)
                startup_slots.clear()
                ready.unlink(missing_ok=True)
                if is_tvled:
                    try:
                        from backend import LIVE_RPU_JSON
                        LIVE_RPU_JSON.unlink(missing_ok=True)
                    except Exception:
                        pass
                if not PRESERVE_MAPPING_UNTIL.is_file():
                    MAPPING_REQUEST.unlink(missing_ok=True)
                try:
                    show_native()
                finally:
                    try:
                        output_route.close()
                    except (OSError, RuntimeError) as exc:
                        print("NAC_LL422_ROUTE_CLOSE_WARN", repr(exc), flush=True)
            return
        for idx in range(args.frames):
            row=import_frame(idx)
            rows.append(row)
            out=queue.acquire()
            if out is None:
                raise RuntimeError("no safe AB30 buffer")
            signal,seen=render(out)
            row.update(out_slot=out,gpu_fence_ns=signal,gpu_observed_ns=seen,
                       rebuilt=bool(m.table_rebuilt))
            if idx:
                finish_flip(rows[idx-1])
            else:
                live_switch()
                sampler=Thread(target=sample_tx)
                sampler.start()
                stack.callback(sampler.join)
                stack.callback(stop_tx.set)
            row["submit_ns"]=clock()
            queue.ready(out)
        finish_flip(rows[-1])
        # Keep the last mapped FB on-screen while the source continues moving.
        # Input probes and these extra refreshes are outside the timed window.
        from plane_layout import query
        probe=U()
        api("glGenFramebuffers",None,I,P)(1,C.byref(probe))
        stack.callback(api("glDeleteFramebuffers",None,I,P),1,C.byref(probe))
        report["hold"]={"start_vblank":query(drm,0x3a,"=IIqq",1,1,0,0)[1],"input":[]}
        for i in range(7):
            f=import_frame(args.frames+i,with_stats=i==6)
            m.bindfb(0x8ca8,probe.value)
            api("glFramebufferTexture2D",None,U,U,U,U,I)(0x8ca8,0x8ce0,0x0de1,tex.value,0)
            if api("glCheckFramebufferStatus",U,U)(0x8ca8)!=0x8cd5:
                raise RuntimeError("private pair readback incomplete")
            point=(C.c_ushort*4)()
            api("glReadPixels",None,I,I,I,I,U,U,P)(W//64,H//2,1,1,0x8d99,0x1403,point)
            if m.error(): raise RuntimeError("input motion probe failed")
            report["hold"]["input"].append([f["seq"],*point])
            if i==6:
                # Color probes share one source frame and sit outside the timing window.
                points=report["color_probes"]=[]
                for x in range(W//32,W,W//16):
                    api("glReadPixels",None,I,I,I,I,U,U,P)(x//2,H//2,1,1,0x8d99,0x1403,point)
                    points.append(dict(x=x,row=H//2,cb_y0_cr_y1=list(point)))
                if m.error(): raise RuntimeError("color input readback failed")
                out=queue.acquire()
                if out is None: raise RuntimeError("no buffer for motion resumption")
                render(out)
                queue.ready(out)
                queue.wait(drm,1)
                report["hold"]["resume_vblank"]=queue.last_flip[0]
                plane,crtc,fb,*_=query(drm,0xb6,"=6IQ",queue.submit.plane,0,0,0,0,0,0)
                if queue.current!=out or crtc!=queue.crtc or fb!=queue.submit.fbs[out]:
                    raise RuntimeError("color sample differs from active scanout buffer")
                report["color_plane"]={"plane":plane,"crtc":crtc,"fb":fb,"seq":f["seq"]}
                m.bindfb(0x8ca8,targets[out][0])
                for sample in points:
                    packed=U()
                    api("glReadPixels",None,I,I,I,I,U,U,P)(sample["x"],H//2,1,1,0x1908,0x8368,C.byref(packed))
                    sample["ab30_rgb"]=[(packed.value>>n)&1023 for n in (0,10,20)]
                    sample["alpha2"]=packed.value>>30
                if m.error(): raise RuntimeError("mapped AFBC color readback failed")
                query(drm,0x3a,"=IIqq",1,3,0,0)
        drain_crc()
        report["tx"]=fields("/sys/class/amhdmitx/amhdmitx0/config")
        report["vpp"]=Path("/sys/class/video/process_fmt").read_text().strip()
        report["output_policy"]={p:(Path("/sys/module/aml_media/parameters")/p).read_text().strip()
                                 for p in ("hdr_policy","force_output","dolby_vision_enable","cur_csc_type")}
        Path("/sys/class/amvecm/hdr_dbg").read_text()
        report["stats"]=list(m.native_metadata)
        report["mali_hz"]=int(bench["CLOCK"].read_text())
        tx=report["tx"]
        from nac_ll422_transport import _vic_matches
        if tx.get("EOTF")!="SDR" or not colourimetry_matches(tx, target_gamut(live_wire())) or not _vic_matches(tx.get("VIC",""), OUT_W, OUT_H, HZ_TAG):
            raise ValueError("unexpected mapped HDMI signal")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release",type=Path)
    parser.add_argument("result",type=Path)
    parser.add_argument("--preflight",type=Path)
    parser.add_argument("--frames",type=int,choices=range(60,2161),metavar="60..2160")
    parser.add_argument("--preimport", action="store_true")
    parser.add_argument("--audit-dir",type=Path,default=os.environ.get("NAC_LL422_AUDIT_DIR"),
                        help="record bounded playback flip times and per-refresh CRCs to a trial directory")
    parser.add_argument("--playback", action="store_true",
                        help="continuous capture with the foreground's confirmed mapping switch")
    parser.add_argument("--wire12", action="store_true",
                        default=os.environ.get("NAC_LL422_WIRE12")=="1",
                        help="use the loopback-qualified 12-bit carrier on the trial foreground")
    args=parser.parse_args()
    args.equal_trial=os.environ.get("NAC_LL422_EQUAL_LOOKUP")=="1"
    args.two_pairs=os.environ.get("NAC_LL422_TWO_PAIRS")=="1"
    args.startup_overlap=os.environ.get("NAC_LL422_STARTUP_OVERLAP")=="1"
    if args.startup_overlap and not (args.playback and
            ((args.wire12 and args.two_pairs) or (not args.wire12 and os.environ.get("NAC_LL422_OUTPUT_DEPTH") in ("8","10")))):
        parser.error("startup overlap requires two-pair 12-bit or 8/10-bit playback")
    if args.two_pairs and not args.equal_trial:
        parser.error("two-pair decode requires the same 12-bit candidate")
    args.stage_test=os.environ.get("NAC_LL422_STAGE_TEST")=="1"
    args.tail_probe=os.environ.get("NAC_LL422_TAIL_PROBE")=="1"
    if args.tail_probe and (args.stage_test or not args.audit_dir or not args.playback):
        parser.error("tail timing requires separate audited playback")
    if args.equal_trial and (args.stage_test or not args.wire12):
        parser.error("equal-pair playback requires the separate 12-bit trial")
    if args.stage_test and not (args.audit_dir and args.playback):
        parser.error("stage measurement requires audited playback")
    if args.frames is None:
        args.frames=2160 if args.audit_dir else 240
    if args.audit_dir and not (args.playback and args.audit_dir.is_dir() and
                               (args.wire12 or os.environ.get("NAC_LL422_OUTPUT_DEPTH") in ("8","10"))):
        parser.error("audit requires playback with a known output format and an existing trial directory")
    if args.wire12 and not (args.preflight or args.playback):
        parser.error("wire12 requires isolated playback or offscreen preflight")
    if args.playback:
        if args.preflight:
            parser.error("playback and preflight are separate sessions")
        args.preimport = True
        def stop_session(_signum, _frame):
            STOP_REQUESTED[0] = True
        signal.signal(signal.SIGTERM, stop_session)
        signal.signal(signal.SIGINT, stop_session)
    release=args.release.resolve()
    reader=release/"foreground-reader.py"
    if bench["hashfile"](reader) not in bench["READER_HASHES"] or bench["hashfile"](release/"libplacebo.so.387")!=bench["LIB_SHA"]:
        raise ValueError("daily renderer or libplacebo fingerprint mismatch")
    sys.path.insert(0,str(release))
    in_w_s,in_h_s=os.environ.get("NAC_FRAME_WIDTH",""),os.environ.get("NAC_FRAME_HEIGHT","")
    rate_s=os.environ.get("NAC_FRAME_RATE100","")
    if not (in_w_s.isdecimal() and in_h_s.isdecimal()):
        from backend import fields,mapping_timing_422,mapping_timing_tvled
        rx=fields(live["RX"]/"info")
        if mapping_timing_422(rx) or mapping_timing_tvled(rx):
            in_w_s,in_h_s=rx["Hactive"],rx["Vactive"]
            if not rate_s.isdecimal():
                rate_s=rx["Frame Rate"]
        else:
            in_w_s,in_h_s="3840","2160"
        os.environ["NAC_FRAME_WIDTH"]=in_w_s
        os.environ["NAC_FRAME_HEIGHT"]=in_h_s
    if rate_s.isdecimal():
        os.environ["NAC_FRAME_RATE100"]=rate_s
    is_tvled_hdr = os.environ.get("NAC_TVLED_RPU") == "1"
    if not is_tvled_hdr and args.playback:
        try:
            is_tvled_hdr = (live["RX"] / "hdmi_hdr_status").read_text().strip() == "DolbyVision-Std"
        except OSError:
            is_tvled_hdr = False
    if is_tvled_hdr:
        rate100_num = int(rate_s) if rate_s.isdecimal() and int(rate_s) > 0 else 2400
        use_97_fp32 = rate100_num <= 2550
        os.environ["NAC_TVLED_RPU"] = "1"
        os.environ["NAC_VOLUME_RGBA32F"] = "1" if use_97_fp32 else "0"
        os.environ["NIGHT_ARC_VOLUME_SIDE"] = "97" if use_97_fp32 else "81"
    W,H=int(in_w_s),int(in_h_s)
    if (W,H) not in ((3840,2160),(2560,1440),(1920,1080)):
        raise ValueError(f"Unsupported LLDV geometry {W}x{H}")
    PAIRS,PITCH=W//2,W*3
    HZ_TAG=round(int(rate_s)/100) if rate_s.isdecimal() and int(rate_s)>0 else None
    out_w_s,out_h_s=os.environ.get("NAC_OUTPUT_WIDTH",""),os.environ.get("NAC_OUTPUT_HEIGHT","")
    if out_w_s.isdecimal() and out_h_s.isdecimal():
        OUT_W,OUT_H=int(out_w_s),int(out_h_s)
    else:
        OUT_W,OUT_H=W,H
        if not args.preflight:
            try:
                from backend import downstream_edid,resolve_output_dimensions
                OUT_W,OUT_H=resolve_output_dimensions(downstream_edid(),W,H,hz=HZ_TAG)
            except (OSError,ValueError,ImportError):
                pass
    if (OUT_W,OUT_H) not in ((3840,2160),(2560,1440),(1920,1080)):
        raise ValueError(f"Unsupported LLDV output geometry {W}x{H} -> {OUT_W}x{OUT_H}")
    os.environ["NAC_OUTPUT_WIDTH"]=str(OUT_W)
    os.environ["NAC_OUTPUT_HEIGHT"]=str(OUT_H)
    if (OUT_W,OUT_H)!=(W,H):
        args.wire12=False
        args.equal_trial=False
        args.two_pairs=False
        if os.environ.get("NAC_LL422_OUTPUT_DEPTH") not in ("8","10"):
            os.environ["NAC_LL422_OUTPUT_DEPTH"]="10"
            os.environ["NAC_OUTPUT_DEPTH"]="10"
    os.environ.update(NIGHT_ARC_MAP=str(HERE/"chain.so"),NIGHT_ARC_MAP_CHECK="1",
                      NIGHT_ARC_MAP_MODE="atlas",NIGHT_ARC_LIVE_VOLUME="1",NIGHT_ARC_NATIVE_PEAK="1",
                      NIGHT_ARC_EARLY_NATIVE_STATS="1",NIGHT_ARC_VOLUME_COPY="direct-queued",
                      NIGHT_ARC_OUTPUT_PROFILE="sdr-bt2020",NIGHT_ARC_SHADER_CACHE=str(HERE/"shader-cache.bin"))
    # Bind the verified build even when launched from a bare CE service.
    placebo = C.CDLL(str(release / "libplacebo.so.387"), mode=C.RTLD_GLOBAL)
    adapter=C.CDLL(os.environ["NIGHT_ARC_MAP"])
    adapter.nac_probe_normalizer.restype=C.c_char_p
    cosited_12=os.environ.get("NAC_CHROMA_COSITED","1" if args.playback else "0")!="0"
    pair_glsl=bench["PAIR_READ_COSITED"] if cosited_12 else bench["PAIR_READ"]
    lookup=adapter.nac_probe_normalizer().decode()+pair_glsl
    sys.argv=[str(reader),str(args.result.parent),"1","queue"]
    scope=dict(__name__="__main__",__file__=str(reader),_exercise=run_trial,_lookup_reader=lookup)
    primaries=os.environ.get("NAC_SDR_PRIMARIES","bt2020")
    report={"frames":[],"output":"AFBC 32x8 AB30","target_primaries":primaries,"input":"player-led limited BT.2020 NC interpreted as PQ"}
    try:
        source=bench["instrument"](reader.read_text(),"pair")
        if args.wire12:
            from nac_ll422_carrier import carrier_shader,instrument_carrier
            scope["_carrier_shader"]=lambda atlas:carrier_shader(atlas,True,True,args.equal_trial,primaries)
            scope["_video_carrier_shader"]=lambda atlas:carrier_shader(atlas,True,False,args.equal_trial,primaries)
            source=instrument_carrier(source,split_panel=True)
        exec(compile(source,str(reader),"exec"),scope)
        if not args.playback and len(report["frames"])!=(2 if args.preflight else args.frames):
            raise RuntimeError("incomplete renderer run")
    except BaseException as exc:
        report["error"]=repr(exc)
        raise
    finally:
        args.result.write_text(json.dumps(report,allow_nan=False))
