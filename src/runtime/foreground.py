"""Retry the external video route when HDMI becomes ready."""
import hashlib
import os
from contextlib import contextmanager
import ctypes
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from backend import (
    CONFIG_DIR,
    MAPPING_REQUEST,
    PRESERVE_MAPPING_UNTIL,
    _hdcp_session_latched,
    _read_setting,
    active_mapping_engine,
    clear_manual_passthrough_override,
    clear_preserved_mapping,
    consume_preserved_mapping,
    default_mapping_mode,
    downstream_edid,
    effective_vpp_output_range,
    expire_preserved_mapping_if_due,
    fields,
    hdcp_diag,
    input_hdr_text,
    input_timing_fingerprint,
    latch_hdcp_session,
    locked_input,
    manual_passthrough_overridden,
    mapping_requested,
    preserve_mapping_across_rehandshake,
    reconcile_hdcp_session_latch,
    refresh_preserved_mapping,
    reprobe_hdmi_output,
    should_auto_enable_mapping,
    sync_vpp_hardware,
    vpp_engine_active,
)
try:
    from display_owner import downstream_tx_disturbed
except ImportError:
    def downstream_tx_disturbed():
        return False
try:
    from plane_layout import restore_primary_plane_opacity
except ImportError:
    def restore_primary_plane_opacity(*_args, **_kwargs):
        return False

BASE=Path(__file__).resolve().parent

def reconcile_mute_owner(marker, generation, boot, proc_root=Path("/proc"), *,
                         recover_idle=False, mute_control=Path("/sys/class/video/video_mute")):
    """Run before starting any video owner. The hardware mute resets at boot."""
    try:
        same_boot = generation.read_text().strip() == boot
    except FileNotFoundError:
        same_boot = False
    if same_boot and not recover_idle:
        return
    if marker.exists():
        # First upgrade can occur during the same boot. Only adopt an orphan.
        for proc in proc_root.glob("[0-9]*"):
            try:
                handles = list((proc/"fd").iterdir())
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            for fd in handles:
                try:
                    if os.readlink(fd) == "/dev/vdin0":
                        raise RuntimeError("VDIN is still owned during mute marker migration")
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
        if marker.is_symlink() or not marker.is_file():
            raise RuntimeError("Unrecognized native video mute marker")
        contents = marker.read_bytes()
        if contents not in (b"", b"owned-by-v13d1", b"owned-by-v13d1\n"):
            raise RuntimeError("Unrecognized native video mute marker")
        if same_boot and contents:
            mute_control.write_text("0\n")
        marker.unlink()
        print("NAC_HDMI_RECOVERY cleared orphaned video mute marker", flush=True)
    generation.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=generation.parent, delete=False, mode="w") as stamp:
        stamp.write(boot+"\n")
        stamp.flush()
    os.replace(stamp.name, generation)

def prepare_video_owner(*, recover_idle=False):
    reconcile_mute_owner(Path("/storage/v13d1_owned_mute.flag"),
                         Path("/run/nac-mute-owner.boot"),
                         Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                         recover_idle=recover_idle)

def initialize_panel(path):
    # Both files live in /run. Closing the panel deletes only its navigation
    # state, so restarting the service in the same boot respects that choice.
    initialized=path.with_suffix(".initialized")
    if initialized.exists(): return
    if not path.exists():
        tmp=path.with_suffix(".initial")
        tmp.write_text("[0,0,true,null]")
        tmp.replace(path)
    initialized.touch()

def video_profile():
    try:
        rx=locked_input()
        w,h,rate=(int(rx[k]) for k in ("Hactive","Vactive","Frame Rate"))
        if rx.get("Color Space")=="3-YUV420" and h>=2160 and w<=2048:
            w*=2
        inter = rx.get("Interlace")
        if inter == "1":
            if h == 540: h = 1080
            elif h == 288: h = 576
            elif h == 240: h = 480
        eotf = rx.get("HDR EOTF", "")
        if (inter in ("0","1") and 640<=w<=4096 and 480<=h<=2160
                and 2300<=rate<=12035 and eotf):
            return w,h,round(rate/100),eotf
    except (OSError,KeyError,ValueError):
        pass

def _select_waiting_mode(parsed_edid):
    best=None
    best_score=-1
    for res in parsed_edid.get("resolutions") or ():
        if res.get("interlaced"):
            continue
        w=int(res.get("width",0))
        h=int(res.get("height",0))
        hz=float(res.get("refresh_hz",0.0))
        if not w or not h or w>4096 or h>2160:
            continue
        area=3840*2160-1 if (w==4096 and h==2160) else w*h
        clamped_hz=min(60,round(hz))
        score=area*1024+clamped_hz*4+(2 if round(hz)==60 else 0)+(1 if res.get("source")=="dtd" else 0)
        if score>best_score:
            best_score=score
            best=(w,h,hz)
    return best or (1920,1080,60.0)

def _read_rx_for_format():
    rx=locked_input()
    if rx:
        try:
            rx=dict(rx)
            hdr=Path("/sys/class/hdmirx/hdmirx0/hdmi_hdr_status").read_text().strip()
            if hdr:
                rx["hdmi_hdr_status"]=hdr
        except OSError:
            pass
    return rx


def _handoff_rx_snapshot():
    """Read live HDMI RX state across brief /dev/vdin0 close->open handoffs where
    TVIN clears hw_info bit 0x10000 while 5V + TMDS clock (0x11) remain locked."""
    rx = _read_rx_for_format()
    if rx:
        return rx
    try:
        hw = int(Path("/sys/class/hdmirx/hdmirx0/hw_info").read_text().strip(), 16)
        if (hw & 0x11) != 0x11:
            return {}
    except (OSError, ValueError):
        return {}
    rx = fields("/sys/class/hdmirx/hdmirx0/info")
    if not rx:
        return {}
    if rx.get("Color Space") == "3-YUV420":
        try:
            w, h = int(rx["Hactive"]), int(rx["Vactive"])
            if h >= 2160 and w <= 2048:
                rx["Hactive"] = str(w * 2)
                ht = rx.get("Htotal", "")
                if ht.isdecimal() and int(ht) < 4000:
                    rx["Htotal"] = str(int(ht) * 2)
        except (KeyError, ValueError):
            pass
    try:
        hdr = Path("/sys/class/hdmirx/hdmirx0/hdmi_hdr_status").read_text().strip()
        if hdr:
            rx["hdmi_hdr_status"] = hdr
    except OSError:
        pass
    return rx


def _apply_passthrough_env(env, sink, *, for_waiting=False, rx_hint=None):
    if not isinstance(sink,(bytes,bytearray,memoryview)):
        return False
    try:
        from backend import parse_sink_edid
        from nac_output_format import negotiate_passthrough_format, read_dc_cap
        parsed=parse_sink_edid(sink)
        dc_cap=read_dc_cap()
        if not parsed["hdr"]["pq"]:
            env["NAC_SINK_SDR_ONLY"]="1"
        max_tmds=int(min(parsed.get("max_tmds_clock_mhz") or 600,600))
        env["NAC_TX_MAX_TMDS_MHZ"]=str(max_tmds)
        if for_waiting:
            w,h,hz=_select_waiting_mode(parsed)
            fmt=negotiate_passthrough_format({},parsed,dc_cap,w,h,hz)
            env["NAC_TX_COLORSPACE"]=str(fmt.drm_color_space)
            env["NAC_TX_COLORDEPTH"]=str(fmt.bit_depth)
        else:
            rx=_read_rx_for_format() or (dict(rx_hint) if rx_hint else {})
            prof=video_profile()
            if prof:
                w,h,hz,_=prof
            elif rx and rx.get("Hactive","").isdecimal() and rx.get("Vactive","").isdecimal():
                w,h=int(rx["Hactive"]),int(rx["Vactive"])
                if rx.get("Color Space")=="3-YUV420" and h>=2160 and w<=2048:
                    w*=2
                rate=rx.get("Frame Rate","")
                hz=int(rate)/100.0 if rate.isdecimal() and int(rate) else 60.0
            else:
                w,h,hz=_select_waiting_mode(parsed)
            fmt=negotiate_passthrough_format(rx,parsed,dc_cap,w,h,float(hz))
            if fmt.tunnel is None or not parsed["hdr"]["dv"]:
                env["NAC_TX_COLORSPACE"]=str(fmt.drm_color_space)
                env["NAC_TX_COLORDEPTH"]=str(fmt.bit_depth)
            else:
                env.pop("NAC_TX_COLORSPACE",None)
                env.pop("NAC_TX_COLORDEPTH",None)
            engine=active_mapping_engine(rx)
            if engine=="vpp" or vpp_engine_active(rx):
                from backend import input_hdr_text, resolve_output_dimensions
                from nac_output_format import _supported_depths, negotiate_mapped_format, parse_dc_cap
                screen=CONFIG_DIR/"screens"/hashlib.sha256(bytes(sink)).hexdigest()
                out_range=effective_vpp_output_range(screen,sink)
                out_w,out_h=resolve_output_dimensions(parsed,w,h,hz=float(hz))
                gamut_pref="bt2020" if out_range=="hdr10_peak" else (_read_setting(screen,"sdr_gamut") or "auto")
                is_dv_now=input_hdr_text(rx) in ("Dolby Vision（LLDV）","Dolby Vision（TV-LED）")
                lldv_depth_pref="10" if (out_w,out_h)!=(w,h) else (_read_setting(screen,"lldv_depth") or "auto")
                mapped=negotiate_mapped_format(
                    parsed,dc_cap,out_w,out_h,float(hz),
                    is_lldv=is_dv_now,lldv_depth_pref=lldv_depth_pref,sdr_gamut_pref=gamut_pref
                )
                vpp_depth=mapped.bit_depth
                if (mapped.color_space=="y422" and not (is_dv_now and lldv_depth_pref=="10")
                        and 12 in _supported_depths(
                            parsed,parse_dc_cap(dc_cap),"y422",out_w,out_h,float(hz),
                            mapped.pixel_clock_mhz,mapped.max_tmds_clock_mhz)):
                    vpp_depth=12
                wire="bt2020" if out_range=="hdr10_peak" else (mapped.wire_primaries or "bt2020")
                gamut_mode="bt2020" if out_range=="hdr10_peak" else (mapped.gamut_mode or wire)
                env["NAC_VPP_OUTPUT_RANGE"]=out_range
                env["NAC_VPP_TX_COLORSPACE"]=str(mapped.drm_color_space)
                env["NAC_VPP_TX_COLORDEPTH"]=str(vpp_depth)
                env["NAC_VPP_ACTIVE_COLORSPACE"]=mapped.color_space
                env["NAC_VPP_SDR_PRIMARIES"]=wire
                env["NAC_VPP_SDR_GAMUT_MODE"]=gamut_mode
                env["NAC_VPP_OUTPUT_WIDTH"]=str(out_w)
                env["NAC_VPP_OUTPUT_HEIGHT"]=str(out_h)
                env["NAC_VPP_DITHER_8BIT"]="1" if mapped.dither_8bit else "0"
                if mapping_requested() and engine=="vpp":
                    env["NAC_TX_COLORSPACE"]=str(mapped.drm_color_space)
                    env["NAC_TX_COLORDEPTH"]=str(vpp_depth)
                    env["NAC_TX_MAX_TMDS_MHZ"]=str(int(mapped.max_tmds_clock_mhz))
                    env["NAC_ACTIVE_COLORSPACE"]=mapped.color_space
                    env["NAC_SDR_PRIMARIES"]=wire
                    env["NAC_SDR_GAMUT_MODE"]=gamut_mode
                    env["NAC_OUTPUT_WIDTH"]=str(out_w)
                    env["NAC_OUTPUT_HEIGHT"]=str(out_h)
                    env["NAC_OUTPUT_DEPTH"]=str(vpp_depth)
                    if out_range=="hdr10_peak":
                        env["NAC_VPP_HDR10_PEAK"]="1"
                        env.pop("NAC_SINK_SDR_ONLY",None)
                    else:
                        env.pop("NAC_VPP_HDR10_PEAK",None)
        return True
    except (OSError,ValueError,ImportError):
        return False

@contextmanager
def monitor_released_receiver(player):
    if not player:
        yield
        return
    # Closing either video owner stops the receiver state machine. With just
    # 5 V and a TMDS clock, /info can keep reporting the old timing forever.
    api = ctypes.CDLL(str(Path(player).with_name("nac-ll422-queue-tvin.so")), use_errno=True)
    with open('/dev/vdin0', 'r+b', buffering=0) as port:
        if api.nac_tvin_open(port.fileno()) < 0:
            raise OSError(ctypes.get_errno(), 'open HDMI receiver for timing detection')
        try:
            yield
        finally:
            if api.nac_tvin_close(port.fileno()) < 0:
                raise OSError(ctypes.get_errno(), 'release HDMI receiver monitor')


def current_sink():
    import backend as _backend
    try:
        return _backend.downstream_edid()
    except (OSError, ValueError):
        return None

def stop_waiting_ui(ui):
    if ui is not None:
        if ui.poll() is None:
            ui.terminate()
        ui.wait()

WAITING_UI_GRACE_SEC = 1.0
HDCP_CLEAR_AFTER_SEC = 10.0
_HDCP_LAST_ENC = [time.monotonic()]


def _hdcp_unencrypted_long(encrypted, now=None):
    """Track the last encrypted sample; True only after HDCP_CLEAR_AFTER_SEC of continuous
    unencrypted samples (per-frame encrypt flags flicker on e.g. Apple TV)."""
    now = time.monotonic() if now is None else now
    if encrypted:
        _HDCP_LAST_ENC[0] = now
        return False
    return now - _HDCP_LAST_ENC[0] >= HDCP_CLEAR_AFTER_SEC


def _is_confirmed_sdr_input(rx):
    if not rx or rx.get("HDR EOTF") != "SDR":
        return False
    if rx.get("Dolby Vision", "0") not in ("0", ""):
        return False
    return input_hdr_text(rx) == "SDR"


def wait_for_input(failed_profile=None, released_player=None):
    with monitor_released_receiver(released_player):
        previous = ui = None
        last_sink = None
        start = time.monotonic()
        no_signal_since = None
        next_ui, next_probe, backoff = start + WAITING_UI_GRACE_SEC, start + 2, 2
        try:
            while True:
                now = time.monotonic()
                sink = current_sink()
                if not sink:
                    if PRESERVE_MAPPING_UNTIL.is_file():
                        refresh_preserved_mapping(now=now)
                elif PRESERVE_MAPPING_UNTIL.is_file():
                    expire_preserved_mapping_if_due(now=now)
                profile = video_profile() if sink else None
                if not profile:
                    if no_signal_since is None:
                        no_signal_since = now
                    elif now - no_signal_since >= 8.0:
                        clear_manual_passthrough_override()
                        if now - no_signal_since >= 20.0:
                            from backend import clear_dvfix_override_if_idle
                            clear_dvfix_override_if_idle()
                else:
                    no_signal_since = None
                if not profile or profile != previous:
                    live_rx = locked_input() if profile else None
                    reconcile_hdcp_session_latch(live_rx)
                    from backend import reconcile_gpu_fallback_vpp
                    reconcile_gpu_fallback_vpp(live_rx)
                if profile:
                    diag = hdcp_diag()
                    from backend import hdcp_encrypted_now
                    if hdcp_encrypted_now(locked_input(), diag):
                        _hdcp_unencrypted_long(True)
                        latch_hdcp_session()
                    elif _hdcp_session_latched() and _hdcp_unencrypted_long(False):
                        from backend import clear_hdcp_session_latch
                        clear_hdcp_session_latch()
                if sink != last_sink:
                    stop_waiting_ui(ui)
                    ui = previous = None
                    next_ui, next_probe, backoff = now + WAITING_UI_GRACE_SEC, now + 2, 2
                elif sink:
                    if profile and profile == previous and (profile != failed_profile or now >= start+5):
                        if profile[3] == "SDR" and _is_confirmed_sdr_input(_read_rx_for_format()):
                            clear_manual_passthrough_override()
                            try:
                                MAPPING_REQUEST.unlink(missing_ok=True)
                            except OSError:
                                pass
                        return profile, sink
                    if (ui is None or ui.poll() is not None) and now >= next_ui:
                        ui_env = os.environ.copy()
                        if not _apply_passthrough_env(ui_env, sink, for_waiting=True):
                            ui_env = None
                        ui = subprocess.Popen([sys.executable, str(BASE/"overlay.py"), "--waiting"], env=ui_env)
                        next_ui = now+2
                elif now >= next_probe:
                    try:
                        if reprobe_hdmi_output():
                            print("NAC_HDMI_RECOVERY requested physical EDID and DRM modes", flush=True)
                    except OSError as exc:
                        print(f"NAC_HDMI_RECOVERY output reprobe failed: {exc}", flush=True)
                    next_probe, backoff = now+backoff, min(backoff*2, 16)
                fast_confirm = bool(sink and profile and (sink != last_sink or profile != previous))
                previous, last_sink = profile, sink
                time.sleep(.10 if fast_confirm else .25)
        finally:
            stop_waiting_ui(ui)

def run_native(native, env, sink):
    proc_env = dict(env) if env is not None else os.environ.copy()
    rx_now = locked_input() or _handoff_rx_snapshot()
    reconcile_hdcp_session_latch(rx_now)
    from backend import reconcile_gpu_fallback_vpp
    reconcile_gpu_fallback_vpp(rx_now)
    diag = hdcp_diag()
    if rx_now and (diag.get("hdcp_sts") or diag.get("handshake_active")):
        latch_hdcp_session(rx_now)
    rx_fmt = (_read_rx_for_format() or dict(rx_now)) if rx_now else {}
    if rx_fmt and _is_confirmed_sdr_input(rx_fmt):
        # Never activate mapping on SDR, while keeping PRESERVE_MAPPING_UNTIL
        # intact across <8s AVR/player SDR re-handshake bounces (cleared by
        # main()'s >=8s native SDR dwell or 25s TTL expiry).
        clear_manual_passthrough_override()
        try:
            MAPPING_REQUEST.unlink(missing_ok=True)
        except OSError:
            pass
    elif consume_preserved_mapping() or should_auto_enable_mapping(rx_fmt or rx_now, edid=sink):
        try:
            MAPPING_REQUEST.touch()
        except OSError:
            pass
    else:
        try:
            MAPPING_REQUEST.unlink(missing_ok=True)
        except OSError:
            pass
    if active_mapping_engine(rx_fmt or rx_now) == "vpp":
        proc_env["NAC_VPP_ENGINE"] = "1"
    sync_vpp_hardware(rx=rx_fmt or rx_now)
    _apply_passthrough_env(proc_env, sink, for_waiting=False, rx_hint=rx_fmt or rx_now)
    exit_code = None
    saw_sink_change = False
    last_vpp_sig = (
        input_timing_fingerprint(rx_now) if rx_now else "",
        input_hdr_text(rx_now) if rx_now else "",
        MAPPING_REQUEST.is_file(),
        manual_passthrough_overridden(),
    )
    sdr_live_ticks = 0
    try:
        # The input timing can stay locked while the projector is unplugged.
        with subprocess.Popen([str(native), "--appliance", "auto"], env=proc_env) as owner:
            changed = None
            unenc_ticks = 0
            while True:
                vpp_dyn_live = bool(
                    MAPPING_REQUEST.is_file()
                    and last_vpp_sig[1] == "Dolby Vision（TV-LED）"
                )
                try:
                    exit_code = owner.wait(timeout=(0.08 if vpp_dyn_live else 0.75))
                    break
                except subprocess.TimeoutExpired:
                    if downstream_tx_disturbed():
                        saw_sink_change = True
                    rx_live = locked_input()
                    reconcile_hdcp_session_latch(rx_live)
                    diag_live = hdcp_diag()
                    from backend import hdcp_encrypted_now
                    need_vpp_sync = False
                    if hdcp_encrypted_now(rx_live, diag_live):
                        _hdcp_unencrypted_long(True)
                        if not _hdcp_session_latched(rx_live):
                            if latch_hdcp_session(rx_live):
                                need_vpp_sync = True
                    elif rx_live and _hdcp_session_latched(rx_live):
                        if _hdcp_unencrypted_long(False):
                            from backend import clear_hdcp_session_latch
                            clear_hdcp_session_latch()
                            need_vpp_sync = True
                    sampled = current_sink()
                    rx_live_fmt = _read_rx_for_format() if rx_live else {}
                    if rx_live_fmt and _is_confirmed_sdr_input(rx_live_fmt):
                        sdr_live_ticks += 1
                        if sdr_live_ticks >= 2:
                            clear_manual_passthrough_override()
                            if MAPPING_REQUEST.is_file() and not PRESERVE_MAPPING_UNTIL.is_file():
                                try:
                                    MAPPING_REQUEST.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                need_vpp_sync = True
                    elif rx_live:
                        sdr_live_ticks = 0
                        if (active_mapping_engine(rx_live_fmt or rx_live) == "vpp"
                                and not MAPPING_REQUEST.is_file()
                                and should_auto_enable_mapping(rx_live_fmt or rx_live, edid=sampled or sink)):
                            try:
                                MAPPING_REQUEST.touch()
                            except OSError:
                                pass
                            need_vpp_sync = True
                    cur_vpp_sig = (
                        input_timing_fingerprint(rx_live) if rx_live else "",
                        input_hdr_text(rx_live) if rx_live else "",
                        MAPPING_REQUEST.is_file(),
                        manual_passthrough_overridden(),
                    )
                    if need_vpp_sync or (rx_live and cur_vpp_sig != last_vpp_sig):
                        sync_vpp_hardware()
                        last_vpp_sig = cur_vpp_sig
                    elif rx_live and cur_vpp_sig[1] == "Dolby Vision（TV-LED）":
                        from backend import check_dvfix_watchdog, sync_vpp_rpu_live
                        if cur_vpp_sig[2]:
                            sync_vpp_rpu_live(rx=rx_live)
                        check_dvfix_watchdog(rx_live)
                    if sampled == sink:
                        changed = None
                    elif changed is None:
                        changed = time.monotonic()
                        saw_sink_change = True
                    elif time.monotonic()-changed >= 1.5:
                        print("NAC_HDMI_RECOVERY downstream EDID lost or changed; releasing native route", flush=True)
                        if MAPPING_REQUEST.is_file():
                            preserve_mapping_across_rehandshake(force=True)
                        owner.terminate()
                        owner.wait()
                        exit_code = 0
                        break
        if exit_code in (78, 79) and MAPPING_REQUEST.is_file():
            preserve_mapping_across_rehandshake(force=True)
        elif MAPPING_REQUEST.is_file() and (saw_sink_change or downstream_tx_disturbed()):
            preserve_mapping_across_rehandshake(force=True)
        return exit_code
    finally:
        if not PRESERVE_MAPPING_UNTIL.is_file():
            try:
                MAPPING_REQUEST.unlink(missing_ok=True)
            except OSError:
                pass
            sync_vpp_hardware()

def _resolve_mapping_input():
    from backend import MAPPING_DIMENSIONS, fields
    rx_info_path = Path("/sys/class/hdmirx/hdmirx0/info")
    attempts = 30 if rx_info_path.exists() and not os.environ.get("NAC_FRAME_WIDTH") else 1
    for attempt in range(attempts):
        rx = locked_input() or (fields(str(rx_info_path)) if attempt >= 5 and rx_info_path.exists() else {})
        if rx:
            h_s, v_s, r_s = rx.get("Hactive", ""), rx.get("Vactive", ""), rx.get("Frame Rate", "")
            if h_s.isdecimal() and v_s.isdecimal() and r_s.isdecimal():
                w, h, rate100 = int(h_s), int(v_s), int(r_s)
                if ((w, h) in MAPPING_DIMENSIONS and rx.get("Interlace", "0") == "0"
                        and 2390 <= rate100 <= 3005
                        and (not rx.get("Color Space") or rx.get("Color Space") in ("1-YUV422", "0-RGB", "2-YUV444", "RGB", "YUV444"))):
                    return w, h, rate100
                if attempt >= attempts - 1:
                    return None
        if attempt + 1 < attempts:
            time.sleep(0.04)
    ew, eh, er = (os.environ.get("NAC_FRAME_WIDTH", ""),
                  os.environ.get("NAC_FRAME_HEIGHT", ""),
                  os.environ.get("NAC_FRAME_RATE100", ""))
    if ew.isdecimal() and eh.isdecimal() and er.isdecimal():
        w, h, rate100 = int(ew), int(eh), int(er)
        if (w, h) in MAPPING_DIMENSIONS and 2390 <= rate100 <= 3005:
            return w, h, rate100
    return 3840, 2160, 2400

def run_film():
    import hashlib
    from backend import CONFIG_DIR,LIVE_RPU_JSON,_read_setting,_safe_unlink,consume_preserved_mapping,downstream_edid,parse_sink_edid,resolve_output_dimensions,sink_capabilities
    from nac_output_format import negotiate_mapped_format,read_dc_cap
    _safe_unlink(LIVE_RPU_JSON)
    timing=_resolve_mapping_input()
    if timing is None:
        return 1
    in_w,in_h,rate100=timing
    try:
        sink=downstream_edid()
        parsed=parse_sink_edid(sink)
        dc_cap=read_dc_cap()
        screen=CONFIG_DIR/"screens"/hashlib.sha256(sink).hexdigest()
        gamut_pref=_read_setting(screen,"sdr_gamut") or "auto"
        hz=rate100/100.0
        out_w,out_h=resolve_output_dimensions(parsed,in_w,in_h,hz=hz)
        mapped=negotiate_mapped_format(parsed,dc_cap,out_w,out_h,hz,is_lldv=False,sdr_gamut_pref=gamut_pref)
        primaries=mapped.wire_primaries
        sdr_only="PQ" not in sink_capabilities(sink)
        native_primaries=negotiate_mapped_format(parsed,dc_cap,out_w,out_h,hz,is_lldv=False,sdr_gamut_pref="auto").wire_primaries
    except (OSError,ValueError):
        return 1
    runner=str(BASE/"run-night-arc-burst.sh")
    directory="/run/night-arc-present/session"
    # A previous movie's button press must not turn the new native picture
    # into SDR unless mapping is preserved or configured as default for this display.
    request=Path("/run/night-arc-mapping-request")
    auto_map = (not manual_passthrough_overridden()) and (default_mapping_mode(edid=sink) == "mapped")
    if consume_preserved_mapping() or auto_map:
        request.touch()
    else:
        request.unlink(missing_ok=True)
    try:
        cmd = [
            "systemd-run","--wait","--collect","--unit=night-arc-model-capture",
            "--property=BindsTo=night-arc.service","--property=After=night-arc.service",
            "--property=RuntimeDirectory=night-arc-present",
            f"--property=ExecStopPost=/bin/sh {runner} {directory} restore mapping-display",
            "--setenv=NIGHT_ARC_FILM_ENTRY=1","--setenv=NIGHT_ARC_PLAYBACK=1",
            "--setenv=NAC_FRAME_WIDTH="+str(in_w),
            "--setenv=NAC_FRAME_HEIGHT="+str(in_h),
            "--setenv=NAC_FRAME_RATE100="+str(rate100),
            "--setenv=NAC_OUTPUT_WIDTH="+str(out_w),
            "--setenv=NAC_OUTPUT_HEIGHT="+str(out_h),
            "--setenv=NAC_SDR_PRIMARIES="+primaries,
            "--setenv=NAC_SDR_GAMUT_MODE="+(mapped.gamut_mode or primaries),
            "--setenv=NAC_ACTIVE_COLORSPACE="+mapped.color_space,
            "--setenv=NAC_TX_COLORSPACE="+str(mapped.drm_color_space),
            "--setenv=NAC_TX_COLORDEPTH="+str(mapped.bit_depth),
            "--setenv=NAC_TX_MAX_TMDS_MHZ="+str(int(mapped.max_tmds_clock_mhz)),
            "--setenv=NAC_OUTPUT_DEPTH="+str(mapped.bit_depth),
            *(["--setenv=NAC_SINK_SDR_ONLY=1","--setenv=NAC_NATIVE_SDR_PRIMARIES="+native_primaries] if sdr_only else []),
            *(["--setenv=NAC_HDR10PLUS_QUEUE=1"] if os.environ.get("NAC_HDR10PLUS_QUEUE")=="1" else []),
            "--setenv=NIGHT_ARC_MANUAL_TRIAL=1","--setenv=NIGHT_ARC_OSD_STARTED=1",
            "/bin/sh",runner,directory,"run","mapping-display",
        ]
        with subprocess.Popen(cmd) as proc:
            sink_changed_at = None
            saw_downstream_disturbance = False
            while True:
                try:
                    code = proc.wait(timeout=.5)
                    break
                except subprocess.TimeoutExpired:
                    if downstream_tx_disturbed():
                        saw_downstream_disturbance = True
                    if active_mapping_engine() == "vpp":
                        if request.is_file():
                            preserve_mapping_across_rehandshake(force=True)
                        try:
                            proc.wait(timeout=1.2)
                        except subprocess.TimeoutExpired:
                            subprocess.run(["systemctl", "stop", "night-arc-model-capture.service"], check=False)
                            proc.wait()
                        return 0
                    sampled_sink = current_sink()
                    if sampled_sink == sink:
                        sink_changed_at = None
                    elif sink_changed_at is None:
                        sink_changed_at = time.monotonic()
                        saw_downstream_disturbance = True
                    elif time.monotonic() - sink_changed_at >= 1.5:
                        print("NAC_HDMI_RECOVERY downstream EDID lost or changed during film; releasing film route", flush=True)
                        if request.is_file():
                            preserve_mapping_across_rehandshake(force=True)
                        subprocess.run(["systemctl", "stop", "night-arc-model-capture.service"], check=False)
                        proc.wait()
                        return 0
            if code != 0 and (saw_downstream_disturbance or downstream_tx_disturbed() or current_sink() != sink):
                if request.is_file():
                    preserve_mapping_across_rehandshake(force=True)
                code = 0
            return code
    finally:
        restore_primary_plane_opacity()
        if not PRESERVE_MAPPING_UNTIL.is_file():
            request.unlink(missing_ok=True)


def run_ll422(player):
    import hashlib
    from backend import CONFIG_DIR,LIVE_RPU_JSON,_read_setting,_safe_unlink,consume_preserved_mapping,downstream_edid,parse_sink_edid,resolve_output_dimensions
    from nac_output_format import negotiate_mapped_format,read_dc_cap
    _safe_unlink(LIVE_RPU_JSON)
    timing = _resolve_mapping_input()
    if timing is None:
        return 1
    in_w, in_h, rate100 = timing
    try:
        sink = downstream_edid()
        parsed = parse_sink_edid(sink)
    except (OSError, ValueError):
        return 1
    request = Path("/run/night-arc-mapping-request")
    auto_map = (not manual_passthrough_overridden()) and (default_mapping_mode(edid=sink) == "mapped")
    if consume_preserved_mapping() or auto_map:
        request.touch()
    else:
        request.unlink(missing_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="nac-ll422-film-", dir="/run") as folder:
            result = Path(folder) / "session.json"
            env = os.environ.copy()
            env.pop("NAC_NATIVE_SESSION", None)
            env.pop("NAC_VPP_ENGINE", None)
            screen = CONFIG_DIR / "screens" / hashlib.sha256(sink).hexdigest()
            depth_pref = _read_setting(screen, "lldv_depth") or "auto"
            gamut_pref = _read_setting(screen, "sdr_gamut") or "auto"
            out_w, out_h = resolve_output_dimensions(parsed, in_w, in_h, hz=rate100 / 100.0)
            scaling = (out_w, out_h) != (in_w, in_h)
            eff_depth_pref = "10" if scaling else depth_pref
            mapped = negotiate_mapped_format(
                parsed, read_dc_cap(), out_w, out_h, rate100 / 100.0,
                is_lldv=True, lldv_depth_pref=eff_depth_pref, sdr_gamut_pref=gamut_pref,
            )
            env["NAC_FRAME_WIDTH"] = str(in_w)
            env["NAC_FRAME_HEIGHT"] = str(in_h)
            env["NAC_FRAME_RATE100"] = str(rate100)
            env["NAC_OUTPUT_WIDTH"] = str(out_w)
            env["NAC_OUTPUT_HEIGHT"] = str(out_h)
            env["NAC_SDR_PRIMARIES"] = mapped.wire_primaries
            env["NAC_SDR_GAMUT_MODE"] = mapped.gamut_mode or mapped.wire_primaries
            env["NAC_ACTIVE_COLORSPACE"] = mapped.color_space
            env["NAC_TX_COLORSPACE"] = str(mapped.drm_color_space)
            env["NAC_TX_COLORDEPTH"] = str(mapped.bit_depth)
            env["NAC_TX_MAX_TMDS_MHZ"] = str(int(mapped.max_tmds_clock_mhz))
            env["NAC_OUTPUT_DEPTH"] = str(mapped.bit_depth)
            if not parsed["hdr"]["pq"]:
                env["NAC_SINK_SDR_ONLY"] = "1"
            if scaling or not env.get("NAC_LL422_AUDIT_DIR") or "NAC_LL422_WIRE12" not in env:
                depth = mapped.bit_depth
                wire12 = False if scaling else mapped.wire12
                env["NAC_LL422_OUTPUT_DEPTH"]=str(depth)
                env["NAC_LL422_WIRE12"]="1" if wire12 else "0"
                for flag in ("EQUAL_LOOKUP","TWO_PAIRS","CACHED_PANEL","FILM_TILES"):
                    env["NAC_LL422_"+flag]=env["NAC_LL422_WIRE12"]
                for flag in ("STARTUP_OVERLAP","ARM_REAL_FRAME","STARTUP_READ_AHEAD",
                             "READ_BEFORE_FLIP","FAST_AVI_CHECK"):
                    env["NAC_LL422_"+flag]="1"
            elif env.get("NAC_LL422_WIRE12") != "1" and "NAC_LL422_OUTPUT_DEPTH" in env:
                env["NAC_OUTPUT_DEPTH"] = env["NAC_LL422_OUTPUT_DEPTH"]
            loader_path = env.get("LD_LIBRARY_PATH")
            env["LD_LIBRARY_PATH"] = str(BASE) + (os.pathsep + loader_path if loader_path else "")
            try:
                if downstream_edid() != sink:
                    return 1
            except (OSError, ValueError):
                return 1
            with subprocess.Popen([sys.executable, "-B", str(player), str(BASE),
                                   str(result), "--playback"], env=env) as proc:
                handed_to_vpp = False
                sink_changed_at = None
                saw_downstream_disturbance = False
                while True:
                    try:
                        code = proc.wait(timeout=.5)
                        break
                    except subprocess.TimeoutExpired:
                        if downstream_tx_disturbed():
                            saw_downstream_disturbance = True
                        if active_mapping_engine() == "vpp":
                            if request.is_file():
                                preserve_mapping_across_rehandshake(force=True)
                            handed_to_vpp = True
                            try:
                                proc.wait(timeout=0.9)
                            except subprocess.TimeoutExpired:
                                proc.terminate()
                                proc.wait()
                            code = 0
                            break
                        sampled_sink = current_sink()
                        if sampled_sink == sink:
                            sink_changed_at = None
                        elif sink_changed_at is None:
                            sink_changed_at = time.monotonic()
                            saw_downstream_disturbance = True
                        elif time.monotonic() - sink_changed_at >= 1.5:
                            print("NAC_HDMI_RECOVERY downstream EDID lost or changed during lldv film; releasing film route", flush=True)
                            if request.is_file():
                                preserve_mapping_across_rehandshake(force=True)
                            handed_to_vpp = True
                            proc.terminate()
                            proc.wait()
                            code = 0
                            break
                if handed_to_vpp:
                    code = 0
                elif code != 0 and (saw_downstream_disturbance or downstream_tx_disturbed() or current_sink() != sink):
                    if request.is_file():
                        preserve_mapping_across_rehandshake(force=True)
                    code = 0
            if result.exists():
                result.replace("/run/nac-ll422-last-session.json")
            return code
    finally:
        _safe_unlink(LIVE_RPU_JSON)
        restore_primary_plane_opacity()
        if not PRESERVE_MAPPING_UNTIL.is_file():
            request.unlink(missing_ok=True)

def main():
    prepare_video_owner()
    Path("/run/night-arc-mapping-request").unlink(missing_ok=True)
    clear_manual_passthrough_override()
    os.environ["NIGHT_ARC_OVERLAY"] = str(BASE / "overlay.py")
    with tempfile.TemporaryDirectory(prefix="night-arc-ui-") as folder:
        os.environ["NIGHT_ARC_DISPLAY_OWNER"]=str(BASE/"display_owner.py")
        os.environ["NIGHT_ARC_PRESENT_SOCKET"]=str(Path(folder)/"present.sock")
        os.environ["NIGHT_ARC_PANEL_STATE"]="/run/night-arc-panel.json"
        initialize_panel(Path(os.environ["NIGHT_ARC_PANEL_STATE"]))
        movie_owner=os.environ.get("NIGHT_ARC_SELECT_FILM")=="1"
        player = os.environ.get("NIGHT_ARC_LL422_PLAYER")
        skip_initial=False
        failed=None
        while True:
            profile,sink=wait_for_input(failed, player)
            failed=None
            env=os.environ.copy()
            env["NAC_NATIVE_SESSION"]="1"
            if skip_initial: env["NIGHT_ARC_SKIP_INITIAL_FILM"]="1"
            native = (Path(player).with_name("native-ll422-candidate") if player and movie_owner
                      else BASE / ("native-capture-trial" if movie_owner else "native"))
            native_started=time.monotonic()
            code=run_native(native,env,sink)
            post_rx = _handoff_rx_snapshot()
            engine_now = active_mapping_engine(post_rx)
            if player and movie_owner and code == 79 and engine_now != "vpp":
                pre_rx = post_rx
                ll_rc = run_ll422(Path(player))
                skip_initial = ll_rc != 0
                if ll_rc != 0:
                    from backend import latch_gpu_fallback_vpp_if_unchanged
                    if latch_gpu_fallback_vpp_if_unchanged(pre_rx):
                        sync_vpp_hardware()
            elif movie_owner and code==78 and engine_now != "vpp":
                pre_rx = post_rx
                film_rc = run_film()
                skip_initial = film_rc != 0
                if film_rc != 0:
                    from backend import latch_gpu_fallback_vpp_if_unchanged
                    if latch_gpu_fallback_vpp_if_unchanged(pre_rx):
                        sync_vpp_hardware()
            elif code in (78, 79) and engine_now == "vpp":
                pre_rx = post_rx
                if MAPPING_REQUEST.is_file() or PRESERVE_MAPPING_UNTIL.is_file() or should_auto_enable_mapping(pre_rx, edid=sink):
                    preserve_mapping_across_rehandshake(force=True)
                else:
                    preserve_mapping_across_rehandshake()
                from backend import latch_gpu_fallback_vpp
                if pre_rx:
                    latch_gpu_fallback_vpp(pre_rx)
                    sync_vpp_hardware(rx=pre_rx)
                skip_initial = True
            else:
                if time.monotonic()-native_started>=8.0:
                    from backend import clear_preserved_mapping
                    clear_preserved_mapping()
                skip_initial=False
                if code == 3:
                    prepare_video_owner(recover_idle=True)
                if code: failed=profile


if __name__ == "__main__":
    main()
