"""LAN-only NIGHT ARC control plane. All picture changes use the running OSD backend."""
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib

ROOT = Path(__file__).resolve().parent
if str(ROOT.parent) not in sys.path and (ROOT.parent / "dv_edid.py").is_file():
    sys.path.insert(0, str(ROOT.parent))
import dv_edid

PORT = 80
STATE_LOCK = threading.Lock()
LOCK = STATE_LOCK
EDID_LOCK = threading.Lock()
BT_LOCK = threading.Lock()
USAGE_LOCK = threading.Lock()
DOWNLOAD = threading.Lock()
HDMI_RESET = threading.Lock()
HANDSHAKE_PENDING = Path("/run/nac-hdmi-handshake.pending")
EDID_ACTIONS = frozenset(("dv-edid-test", "hdr10", "hdr10plus", "restore-edid",
                          "cec-lipsync", "bluray-1080p-hdr-compat",
                          "vpp-low-latency", "vpp_low_latency_mode"))
BT_ACTIONS = frozenset(("scan-bt", "bt-info", "pair", "connect-bt",
                        "disconnect-bt", "remove-bt", "bluetooth"))
SESSION_KEYS = ("NIGHT_ARC_PRESENT_SOCKET", "NIGHT_ARC_MANUAL_TRIAL",
                "NIGHT_ARC_FILM_ENTRY", "NIGHT_ARC_OSD_MAP_START", "NIGHT_ARC_SELECT_FILM",
                "NIGHT_ARC_LL422_PLAYBACK", "NIGHT_ARC_ATTACHED_PLANE",
                "NAC_NATIVE_SESSION", "NAC_VPP_ENGINE", "NAC_TVLED_RPU")
ASSETS = {"/": ("console-live.html", "text/html"), "/console.css": ("console.css", "text/css"),
          "/console-curves.js": ("console-curves.js", "text/javascript"),
          "/console-live.js": ("console-live.js", "text/javascript")}
VPP_LOW_LATENCY_OPTIONS = {"auto": "自动（97³ / 81³ 优先）", "auto_allm": "自动（含 ALLM 游戏联动）", "force": "强制开启"}
DEFAULT_MAPPING_OPTIONS = {"passthrough": "原生直通", "mapped": "自动映射"}
DV_RPU_MODES = {"dv_ref": "杜比基准", "custom": "自选曲线", "hybrid": "混合旗舰"}
DV_TRIMS_OPTIONS = {"on": "开启", "off": "关闭"}
VPP_OUTPUT_RANGE_OPTIONS = {"sdr": "SDR（投影标准）", "hdr10_peak": "HDR10 限峰（电视高亮）"}
VPP_HIGHLIGHT_COLOR_OPTIONS = {"vivid": "鲜艳保色", "natural": "电影自然", "film": "胶片通透"}
VPP_ADAPT_SPEED_OPTIONS = {"normal": "标准", "calm": "沉稳防闪烁", "fast": "敏捷响应"}
LUT3D_ENABLED_OPTIONS = {"on": "开启", "off": "关闭"}
LUT3D_TRC_OPTIONS = {"auto": "自动识别", "bt1886": "BT.1886", "gamma22": "Gamma 2.2", "gamma24": "Gamma 2.4"}
OSD_SCOPE_OPTIONS = {"off": "关闭", "status": "状态栏展开", "mini_hud": "观影迷你浮窗"}
VPP_SCREEN_OPTIONS = {
    "dv_rpu_mode": DV_RPU_MODES,
    "dv_trims": DV_TRIMS_OPTIONS,
    "vpp_output_range": VPP_OUTPUT_RANGE_OPTIONS,
    "vpp_highlight_color": VPP_HIGHLIGHT_COLOR_OPTIONS,
    "vpp_adapt_speed": VPP_ADAPT_SPEED_OPTIONS,
    "lut3d_enabled": LUT3D_ENABLED_OPTIONS,
    "lut3d_trc": LUT3D_TRC_OPTIONS,
    "lut3d_bt709_trc": LUT3D_TRC_OPTIONS,
    "lut3d_dci_p3_trc": LUT3D_TRC_OPTIONS,
    "lut3d_bt2020_trc": LUT3D_TRC_OPTIONS,
}


def foreground():
    pid = subprocess.check_output(["systemctl","show","-p","MainPID","--value","night-arc.service"],
                                  timeout=3, text=True).strip()
    return script_path(Path("/proc") / pid, "foreground.py")


def script_path(process, name):
    try:
        args = (process / "cmdline").read_bytes().split(b"\0")
        release=None
        for i,arg in enumerate(args[1:3],1):
            if arg.endswith(b"/"+name.encode()):
                release=Path(os.fsdecode(arg)).resolve().parent
                break
            if name=="overlay.py" and arg.endswith(b"/nac-ll422-panel.py") and i+1<len(args):
                release=Path(os.fsdecode(args[i+1])).resolve()
                if Path(os.fsdecode(arg)).resolve().parent not in (release/"player",release.parent/"player"):
                    return None
                break
        if release is None: return None
        owner=release.parent
        if owner==Path("/storage/nac-file-owner") or (ROOT.name=="lan-console" and owner==ROOT.parent.parent):
            return release
    except (OSError,ValueError):
        pass


def _overlay_rank(proc):
    try:
        args = [a for a in (proc / "cmdline").read_bytes().split(b"\0") if a]
        is_waiting = b"--waiting" in args
        stat_bytes = (proc / "stat").read_bytes()
        starttime = int(stat_bytes.rsplit(b")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return (0, -1, int(proc.name) if proc.name.isdecimal() else 0)
    return (0 if is_waiting else 1, starttime, int(proc.name) if proc.name.isdecimal() else 0)


def session(proc_root=Path("/proc")):
    # The overlay inherits the current movie socket and readiness flags.
    # Re-read on each snapshot, since entering/leaving a film replaces it.
    # When the user closes the TV OSD during HDR10 81^3 or VPP/passthrough
    # playback, fall back to foreground-reader.py / foreground.py so Web
    # controls and /api/scope remain attached to the active session.
    overlays = []
    readers = []
    supervisors = []
    for proc in proc_root.glob("[0-9]*"):
        if script_path(proc, "overlay.py") == RELEASE:
            try:
                env_map = dict(s.split(b"=",1) for s in (proc/"environ").read_bytes().split(b"\0") if b"=" in s)
                overlays.append((_overlay_rank(proc), env_map))
            except OSError:
                pass
        elif script_path(proc, "foreground-reader.py") == RELEASE:
            try:
                env_map = dict(s.split(b"=",1) for s in (proc/"environ").read_bytes().split(b"\0") if b"=" in s)
                readers.append((_overlay_rank(proc), env_map))
            except OSError:
                pass
        elif script_path(proc, "foreground.py") == RELEASE:
            try:
                env_map = dict(s.split(b"=",1) for s in (proc/"environ").read_bytes().split(b"\0") if b"=" in s)
                supervisors.append((_overlay_rank(proc), env_map))
            except OSError:
                pass
    chosen = overlays or readers or supervisors
    env = max(chosen, key=lambda item: item[0])[1] if chosen else {}
    for k in SESSION_KEYS:
        if k.encode() in env:
            os.environ[k]=os.fsdecode(env[k.encode()])
            if k=="NIGHT_ARC_ATTACHED_PLANE":
                # File descriptors belong to the panel process. Query its plane
                # and buffer IDs through the web process's own DRM descriptor.
                os.environ[k]="-1 "+os.environ[k].partition(" ")[2]
        else:
            os.environ.pop(k,None)
    return bool(chosen)


def active_release():
    current=foreground()
    if current is None:
        raise RuntimeError("设备前台正在启动")
    if current!=RELEASE:
        # systemd reloads the backend from the new release in a fresh process.
        os._exit(75)


_manual_edid_cache=(None,0,"unknown")


def current_busy():
    if HDMI_RESET.locked():
        return "rehandshake"
    if EDID_LOCK.locked():
        return "edid"
    if BT_LOCK.locked():
        return "bt"
    return None


def follow_display():
    """Reconcile on service start and after a stable display hotplug, even without a browser."""
    last = applied = None
    while True:
        try:
            sink = backend.downstream_edid()
            if sink == last and (sink != applied or HANDSHAKE_PENDING.exists()):
                with EDID_LOCK:
                    if backend.downstream_edid() == sink:
                        if HANDSHAKE_PENDING.exists():
                            notify_player(sink)
                            field_log.write("hdmi_rehandshake", {"stage":"late_edid_notified"})
                        else:
                            dv_edid.update_override("follow", None, backend.downstream_edid)
                        backend._upstream_cache = (None, 0, None)
                        applied = sink
            last = sink
        except (OSError, ValueError) as exc:
            if last is not None:
                print(f"EDID follow: {exc}", file=sys.stderr, flush=True)
            last = applied = None
        time.sleep(3)


def edid_test_status():
    global _manual_edid_cache
    test=dv_edid.test_state()
    journal=dv_edid.read_state() or {}
    try:
        caps=backend.sink_capabilities(backend.downstream_edid())
    except (OSError,ValueError):
        caps=None
    for kind,cap in (("hdr10","PQ"),("hdr10plus","HDR10+")):
        test[kind]={"enabled":bool(journal.get(kind)),
                    "capability":"unknown" if caps is None or test["phase"]=="recover"
                    else "native" if cap in caps else "available"}
    if hasattr(backend,"bluray_1080p_hdr_compat_enabled"):
        test["bluray1080pHdrCompat"]=backend.bluray_1080p_hdr_compat_enabled()
    if test["phase"]=="off" or (test["phase"]=="on" and test.get("profile")=="off"):
        if EDID_LOCK.locked():
            test["manual422"]=_manual_edid_cache[2]
        else:
            try:
                sink=backend.downstream_edid()
                key=(sink,dv_edid.selector())
                now=time.monotonic()
                if key!=_manual_edid_cache[0] or now>=_manual_edid_cache[1]:
                    availability=dv_edid.manual_capability(sink,dv_edid.snapshot())
                    _manual_edid_cache=(key,now+30,availability)
                test["manual422"]=_manual_edid_cache[2]
            except (OSError,ValueError):
                _manual_edid_cache=(None,0,"unknown")
                test["manual422"]="unknown"
    if test["phase"]!="on":
        return test
    rx=backend.locked_input()
    hdr=backend.input_hdr_text(rx)
    keys=("Hactive","Vactive","Frame Rate","Interlace","Color Space","Color Depth","Dolby Vision","HDR EOTF")
    check=backend.locked_input()
    if not rx or not check or any(rx.get(k)!=check.get(k) for k in keys) or hdr!=backend.input_hdr_text(check):
        test["rx"]="等待输入锁定"
        return test
    rate=rx.get("Frame Rate","")
    scan={"0":"p","1":"i"}.get(rx.get("Interlace"),"")
    space=rx.get("Color Space","").partition("-")[2]
    if space in ("RGB","RGB444"): space="RGB 4:4:4"
    # The receiver's deep-color field can remain at eight for packed HDMI 4:2:2.
    # Report the observed format without attributing a pixel depth to that field.
    depth="" if space=="YUV422" else rx.get("Color Depth","")
    timing=backend.timing_text(rx.get("Hactive","—"),rx.get("Vactive","—"),scan,int(rate)/100) if rate.isdecimal() else "—"
    test["rx"]=timing+" · "+backend.colour_text(space,hdr,depth+"-bit" if depth.isdecimal() else "")
    return test


def _backend_str(name, default=""):
    fn = getattr(backend, name, None)
    if callable(fn):
        try:
            val = fn()
            if isinstance(val, str):
                return val
        except (OSError, ValueError):
            pass
    return default


def _backend_bool(name, default=None):
    fn = getattr(backend, name, None)
    if callable(fn):
        try:
            val = fn()
            if isinstance(val, bool):
                return val
        except (OSError, ValueError):
            pass
    return default


def _sink_supports_hdr10_pq(signal=None):
    if isinstance(signal, dict) and isinstance(signal.get("sink_hdr10_pq"), bool):
        return signal["sink_hdr10_pq"]
    val = _backend_bool("sink_supports_hdr10_pq", None)
    if val is not None:
        return val
    try:
        caps = backend.sink_capabilities(backend.downstream_edid())
        if isinstance(caps, (set, frozenset, list, tuple)):
            return "PQ" in caps
    except (OSError, ValueError, TypeError):
        pass
    return False


def _effective_vpp_output_range(screen, stored, pq_ok):
    if screen is not None:
        fn = getattr(backend, "effective_vpp_output_range", None)
        if callable(fn):
            try:
                val = fn(screen)
                if isinstance(val, str) and val in VPP_OUTPUT_RANGE_OPTIONS:
                    return val
            except (OSError, ValueError):
                pass
    return "hdr10_peak" if (stored == "hdr10_peak" and pq_ok) else "sdr"


def snapshot():
    attached=session()
    signal=dict(backend.status())
    if "输入色域" not in signal:
        hdmi_in=signal.get("HDMI 输入","")
        if hdmi_in and hdmi_in!="等待信号":
            gamut_fn=getattr(backend,"resolve_input_gamut",None)
            gamut=gamut_fn(in_fmt=signal.get("输入格式","")) if callable(gamut_fn) else "--"
            signal["输入色域"]="" if gamut in ("","--","未声明或未锁定") else gamut
        else:
            signal["输入色域"]=""
    edid={k:v for k,v,_ in backend.edid_status()}
    route=backend.display_route()
    in_fmt_text=signal.get("输入格式","")
    curve_key="hdr10plus_choice" if "HDR10+（PQ）" in in_fmt_text else "ordinary_curve"
    try:
        screen=backend.calibration_path()
        values={key:backend.calibration_value(screen,key) for key in OPTIONS if key not in ("curve_choice","ordinary_curve","hdr10plus_choice","curve","gamma","hdr10plus_curve")}
        for key in VPP_SCREEN_OPTIONS:
            if key not in values:
                val=backend.calibration_value(screen,key)
                if isinstance(val,str):
                    values[key]=val
        if "curve_choice" in OPTIONS:
            curves=backend.curve_settings(screen)
            values["curve_choice"]=curves[0]
            values["ordinary_curve"]=curves[1]
            values["hdr10plus_choice"]=curves[0]
            values["curve"],values["gamma"]=backend.mapping_style(screen,curves)
            values["hdr10plus_curve"]="source" if curves[0]=="source" else "manual"
        elif hasattr(backend,"mapping_style"):
            values["curve"],values["gamma"]=backend.mapping_style(screen)
            if "hdr10plus_curve" in OPTIONS:
                values["hdr10plus_curve"]=backend.hdr10plus_curve_mode(screen)
    except (OSError,ValueError):
        screen,values=None,{}
    vpp_mode=signal.get("vpp_mode") if isinstance(signal.get("vpp_mode"),str) else _backend_str("vpp_low_latency_mode","auto")
    if vpp_mode not in VPP_LOW_LATENCY_OPTIONS:
        vpp_mode="auto"
    vpp_active=signal.get("vpp_active") if isinstance(signal.get("vpp_active"),bool) else _backend_bool("vpp_engine_active",None)
    if vpp_active is None:
        vpp_active=getattr(backend,"is_vpp_mapped_route",lambda r: r=="VPP 映射")(route)
    is_gpu_r=getattr(backend,"is_gpu_mapped_route",lambda r: r=="81³ 映射")(route)
    engine=signal.get("engine") if isinstance(signal.get("engine"),str) else ("vpp" if vpp_active else ("gpu" if is_gpu_r else "passthrough"))
    hdcp=signal.get("hdcp") if isinstance(signal.get("hdcp"),str) else (_backend_str("hdcp_status_text","") or "—")
    allm=signal.get("allm") if isinstance(signal.get("allm"),bool) else False
    vpp_genlock=_backend_bool("vpp_genlock_enabled",True)
    vpp_genlock_status=signal.get("vpp_genlock_status") if isinstance(signal.get("vpp_genlock_status"),str) else _backend_str("vpp_genlock_status_text","")
    sink_hdr10_pq=_sink_supports_hdr10_pq(signal)
    raw_range=values.get("vpp_output_range") if isinstance(values.get("vpp_output_range"),str) else ""
    vpp_output_range=raw_range if raw_range in VPP_OUTPUT_RANGE_OPTIONS else "sdr"
    effective_range=_effective_vpp_output_range(screen,vpp_output_range,sink_hdr10_pq)
    raw_hl=values.get("vpp_highlight_color") if isinstance(values.get("vpp_highlight_color"),str) else ""
    vpp_highlight_color=raw_hl if raw_hl in VPP_HIGHLIGHT_COLOR_OPTIONS else "natural"
    raw_adapt=values.get("vpp_adapt_speed") if isinstance(values.get("vpp_adapt_speed"),str) else ""
    vpp_adapt_speed=raw_adapt if raw_adapt in VPP_ADAPT_SPEED_OPTIONS else "normal"
    raw_def_map=values.get("default_mapping") if isinstance(values.get("default_mapping"),str) else ""
    values["default_mapping"]=raw_def_map if raw_def_map in DEFAULT_MAPPING_OPTIONS else "passthrough"
    raw_rpu_mode=values.get("dv_rpu_mode") if isinstance(values.get("dv_rpu_mode"),str) else ""
    values["dv_rpu_mode"]=raw_rpu_mode if raw_rpu_mode in DV_RPU_MODES else "dv_ref"
    raw_dv_trims=values.get("dv_trims") if isinstance(values.get("dv_trims"),str) else ""
    values["dv_trims"]=raw_dv_trims if raw_dv_trims in DV_TRIMS_OPTIONS else "on"
    rpu_fn=getattr(backend,"live_rpu_telemetry",None)
    rpu_live=rpu_fn(route=route) if callable(rpu_fn) else {"active":False}
    lut3d_fn=getattr(backend,"lut3d_status",None)
    if callable(lut3d_fn):
        try: lut3d=lut3d_fn(screen,route=route)
        except TypeError: lut3d=lut3d_fn(screen)
    else:
        lut3d={"present":False,"enabled":False,"name":"","grid":0,"trc":"auto","effective_trc":"bt1886","detected_trc":"bt1886","detected_auto":False,"active_engine_mode":"off","catalog":[]}
    values["lut3d_enabled"]="on" if (values.get("lut3d_enabled") or "on")!="off" else "off"
    values["lut3d_trc"]=values.get("lut3d_trc") if values.get("lut3d_trc") in LUT3D_TRC_OPTIONS else "auto"
    for sk in ("bt709","dci_p3","bt2020"):
        tk=f"lut3d_{sk}_trc"
        s_trc=((lut3d.get("slots") or {}).get(sk) or {}).get("trc") or values.get(tk) or "auto"
        values[tk]=s_trc if s_trc in LUT3D_TRC_OPTIONS else "auto"
    options_payload=dict(OPTIONS)
    options_payload.setdefault("default_mapping",DEFAULT_MAPPING_OPTIONS)
    options_payload.setdefault("vpp_low_latency_mode",VPP_LOW_LATENCY_OPTIONS)
    options_payload.setdefault("osd_scope_mode",getattr(backend,"OSD_SCOPE_OPTIONS",OSD_SCOPE_OPTIONS))
    for key,mapping in VPP_SCREEN_OPTIONS.items():
        options_payload.setdefault(key,mapping)
    osd_scope_mode=_backend_str("osd_scope_mode","off")
    if osd_scope_mode not in OSD_SCOPE_OPTIONS:
        osd_scope_mode="off"
    test=edid_test_status()
    with USAGE_LOCK:
        usage_sample=resources.sample()
    return dict(language=ui_language.language(), diagnosticsRecording=field_log.recording(), usage=usage_sample, lan=ui_status.network_status(), signal=signal, edid=edid, route=route, ready=attached and backend.mapping_available(),
                panelVisible=ui_status.panel_visible(), osd_scope_mode=osd_scope_mode, cecLipSync=backend.cec_lipsync_enabled(),
                cecLipSyncStatus=backend.cec_lipsync_status(),
                lipsyncDelay=backend.lipsync_delay_summary(),
                bluray1080pHdrCompat=backend.bluray_1080p_hdr_compat_enabled(),
                dvEdidTest=test["phase"], dvEdid=test, busy=current_busy(),
                requested=backend.mapping_requested(), screen=screen.name if screen else None,
                values=values, options=options_payload, curveKey=curve_key, release=RELEASE.name,
                vpp_mode=vpp_mode, vpp_active=vpp_active, engine=engine, hdcp=hdcp, allm=allm,
                vpp_genlock=vpp_genlock, vpp_genlock_status=vpp_genlock_status,
                sink_hdr10_pq=sink_hdr10_pq, vpp_output_range=vpp_output_range,
                effective_vpp_output_range=effective_range, vpp_highlight_color=vpp_highlight_color,
                vpp_adapt_speed=vpp_adapt_speed, lut3d=lut3d, rpu=rpu_live)


def system_info():
    return dict(technologies=backend.technologies(), networks=backend.connections(),
                devices=backend.devices(), bluetooth="Powered: yes" in backend.run("bluetoothctl","show"),
                ssh=subprocess.run(["systemctl","is-active","--quiet","sshd"]).returncode==0,
                addresses=backend.run("ip","-o","-4","addr","show","scope","global"))


def notify_player(sink):
    dv_edid.update_override("follow", None, backend.downstream_edid)
    if backend.downstream_edid() != sink:
        raise ValueError("显示设备已更换，请刷新")
    dv_edid.select(dv_edid.selector())
    HANDSHAKE_PENDING.unlink(missing_ok=True)


def rehandshake():
    global _manual_edid_cache
    state = dv_edid.read_state()
    if state and state.get("phase") != "on":
        raise ValueError("请先恢复测试前 EDID")
    if hasattr(backend, "preserve_mapping_across_rehandshake"):
        backend.preserve_mapping_across_rehandshake()
    message = "等待显示设备 EDID，前台将自动重试"
    try:
        # The bound film service drains its buffers as part of the same stop.
        subprocess.run(["systemctl","stop","night-arc.service"], check=True, timeout=45)
        from foreground import prepare_video_owner
        prepare_video_owner(recover_idle=True)
        HANDSHAKE_PENDING.touch()
        if backend.reprobe_hdmi_output():
            previous = None
            for _ in range(20):
                try:
                    sink = backend.downstream_edid()
                except (OSError, ValueError):
                    sink = None
                if sink and sink == previous:
                    notify_player(sink)
                    message = "已重读 EDID 并通知播放器重新握手"
                    break
                previous = sink
                time.sleep(.25)
    finally:
        backend._upstream_cache = (None,0,None)
        _manual_edid_cache = (None,0,"unknown")
        subprocess.run(["systemctl","start","night-arc.service"], check=True, timeout=45)
    return {"ok":True, "message":message}


def _refresh_upstream_edid():
    global _manual_edid_cache
    try:
        sink = backend.downstream_edid()
    except (OSError, ValueError):
        return
    if isinstance(sink, (bytes, bytearray)):
        try:
            dv_edid.update_override("follow", None, backend.downstream_edid)
        finally:
            backend._upstream_cache = (None, 0, None)
            _manual_edid_cache = (None, 0, "unknown")


def apply(data):
    global _manual_edid_cache
    name=data.get("action")
    value=data.get("value")
    if name=="language":
        ui_language.set_language(value)
    elif name=="cec-lipsync":
        if hasattr(backend,"preserve_mapping_across_rehandshake"):
            backend.preserve_mapping_across_rehandshake()
        previous=backend.cec_lipsync_enabled()
        backend.set_cec_lipsync(value)
        try:
            _refresh_upstream_edid()
        except Exception:
            if hasattr(backend,"clear_preserved_mapping"):
                backend.clear_preserved_mapping()
            backend.set_cec_lipsync(previous)
            raise
    elif name=="bluray-1080p-hdr-compat":
        if hasattr(backend,"preserve_mapping_across_rehandshake"):
            backend.preserve_mapping_across_rehandshake()
        previous=backend.bluray_1080p_hdr_compat_enabled()
        backend.set_bluray_1080p_hdr_compat(value)
        try:
            _refresh_upstream_edid()
        except Exception:
            if hasattr(backend,"clear_preserved_mapping"):
                backend.clear_preserved_mapping()
            backend.set_bluray_1080p_hdr_compat(previous)
            raise
    elif name=="panel-visible":
        if not isinstance(value,bool): raise ValueError("无效开关")
        ui_status.set_panel_visible(value)
    elif name in ("dv-edid-test","hdr10","hdr10plus","restore-edid"):
        # Older cached consoles post a boolean for the original 4:2:2 switch.
        if hasattr(backend,"preserve_mapping_across_rehandshake"):
            backend.preserve_mapping_across_rehandshake()
        try:
            if name=="restore-edid":
                if value is not True: raise ValueError("无效开关")
                dv_edid.update_override("reset",None,backend.downstream_edid)
            elif name=="dv-edid-test":
                if isinstance(value,bool): value="ll422" if value else "off"
                if value=="422": value="ll422"
                dv_edid.set_profile(value,backend.downstream_edid)
            else:
                dv_edid.set_hdr(name,value,backend.downstream_edid)
        finally:
            backend._upstream_cache=(None,0,None)
            _manual_edid_cache=(None,0,"unknown")
    elif name in ("vpp-low-latency","vpp_low_latency_mode"):
        if value not in VPP_LOW_LATENCY_OPTIONS:
            raise ValueError("无效的 VPP 低延迟模式")
        fn=getattr(backend,"set_vpp_low_latency_mode",None)
        if not callable(fn):
            raise ValueError("当前固件不支持 VPP 低延迟模式")
        try:
            fn(value)
        finally:
            _manual_edid_cache=(None,0,"unknown")
    elif name in ("osd-scope-mode","osd_scope_mode"):
        valid_scope=getattr(backend,"OSD_SCOPE_OPTIONS",OSD_SCOPE_OPTIONS)
        if value not in valid_scope:
            raise ValueError("无效的实时示波器显示模式")
        fn=getattr(backend,"set_osd_scope_mode",None)
        if not callable(fn):
            raise ValueError("当前固件不支持实时示波器设置")
        fn(value)
    elif name in ("vpp-genlock","vpp_genlock"):
        if value in ("on","off"):
            value=(value=="on")
        if type(value) is not bool:
            raise ValueError("无效开关")
        fn=getattr(backend,"set_vpp_genlock",None)
        if not callable(fn):
            raise ValueError("当前固件不支持 Genlock 设置")
        fn(value)
    elif name in OPTIONS or name in VPP_SCREEN_OPTIONS:
        path=backend.calibration_path()
        valid_choices=OPTIONS.get(name,VPP_SCREEN_OPTIONS.get(name,()))
        reset = name in ("peak","black") and value==""
        if data.get("screen")!=path.name or (not reset and value not in valid_choices):
            raise ValueError("显示设备或标定选项已变化，请刷新")
        if name=="vpp_output_range" and value=="hdr10_peak" and not _sink_supports_hdr10_pq():
            raise ValueError("当前显示设备不支持 HDR10 PQ，已锁定 SDR")
        backend.save_calibration(path,name,value)
    elif name=="lut3d-import-usb":
        path=backend.calibration_path()
        if data.get("screen")!=path.name or not isinstance(value,str) or not value:
            raise ValueError("显示设备或校色文件选项已变化，请刷新")
        slot=data.get("slot")
        fn=getattr(backend,"import_screen_lut3d_from_path",None)
        if not callable(fn):
            raise ValueError("当前固件不支持 3D-LUT 导入")
        try:
            return fn(path,value,slot=slot)
        except TypeError:
            return fn(path,value)
    elif name=="lut3d-clear":
        path=backend.calibration_path()
        if data.get("screen")!=path.name:
            raise ValueError("显示设备已更换，请刷新")
        slot=data.get("slot")
        fn=getattr(backend,"clear_screen_lut3d",None)
        if not callable(fn):
            raise ValueError("当前固件不支持清除 3D-LUT")
        try:
            return fn(path,slot=slot)
        except TypeError:
            return fn(path)
    elif name=="mapping":
        if not isinstance(value,bool) or not session() or not backend.set_mapping_requested(value):
            raise ValueError("当前信号或映射服务尚未就绪")
    elif name in ("wifi","ethernet","bluetooth","ssh"):
        if not isinstance(value,bool): raise ValueError("无效开关")
        if name=="ssh": backend.ssh(value)
        elif name=="bluetooth": backend.run("bluetoothctl","power","on" if value else "off")
        else: backend.run("connmanctl","enable" if value else "disable",name)
    elif name=="scan-wifi": backend.run("connmanctl","scan","wifi")
    elif name=="scan-bt":
        proc=backend.bluetooth_discovery(8)
        try: proc.wait(timeout=11)
        finally: backend.stop_discovery(proc)
    elif name in ("bt-info","pair","connect-bt","disconnect-bt","remove-bt"):
        if not isinstance(value,str) or value not in dict(backend.devices()):
            raise ValueError("设备不在当前蓝牙列表中")
        if name=="bt-info":
            info=backend.run("bluetoothctl","info",value)
            return {"connected":"Connected: yes" in info,"paired":"Paired: yes" in info}
        if name=="pair": backend.pair_bluetooth(value)
        else: backend.run("bluetoothctl",{"connect-bt":"connect","disconnect-bt":"disconnect","remove-bt":"remove"}[name],value)
    elif name in ("connect-wifi","disconnect-wifi"):
        service=next((s for s in backend.connections() if s[1]==value),None)
        if not service: raise ValueError("网络已消失，请刷新")
        pwd=data.get("password","")
        if not isinstance(pwd,str) or len(pwd)>128 or any(ord(c)<32 or ord(c)==127 for c in pwd):
            raise ValueError("无效密码")
        if name=="connect-wifi" and pwd: backend.connect_wifi(value,pwd)
        else: backend.run("connmanctl","connect" if name=="connect-wifi" else "disconnect",value)
    elif name=="reboot": backend.run("systemctl","--no-block","reboot")
    else: raise ValueError("不支持的操作")
    return {"ok":True}


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass

    def reply(self,status,body,mime="application/json",filename=None):
        if not isinstance(body,bytes): body=json.dumps(body,ensure_ascii=False).encode()
        self.send_response(status)
        if filename:
            self.send_header("Content-Disposition",'attachment; filename="'+filename+'"')
        for k,v in {"Content-Type":mime if filename else mime+"; charset=utf-8","Content-Length":str(len(body)),
                    "Cache-Control":"no-store","X-Content-Type-Options":"nosniff",
                    "Referrer-Policy":"no-referrer","X-Frame-Options":"DENY",
                    "Content-Security-Policy":"default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'"}.items():
            self.send_header(k,v)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        addr=ipaddress.IPv4Address(self.client_address[0])
        local=self.connection.getsockname()[0]
        return (addr.is_loopback or any(addr in net for net in NETWORKS)) and self.headers.get("Host") in (local,f"{local}:{PORT}")

    def handle_api(self,method):
        try:
            if not self.allowed(): return self.reply(403,{"error":"请使用设备的局域网 IPv4 地址"})
            if method=="GET" and self.path=="/ui-english.json":
                return self.reply(200,ui_language.CATALOG)
            if method=="GET" and self.path in ASSETS:
                name,mime=ASSETS[self.path]
                return self.reply(200,(ROOT/name).read_bytes(),mime)
            if method=="GET" and self.path=="/api/diagnostics/download":
                if not DOWNLOAD.acquire(blocking=False):
                    return self.reply(429,{"error":"诊断日志正在下载"})
                try:
                    self.connection.settimeout(20)
                    return self.reply(200,field_log.archive(),"application/zip",
                                      time.strftime("NAC-diagnostics-%Y%m%d-%H%M%SZ.zip",time.gmtime()))
                finally:
                    DOWNLOAD.release()
            if method in ("POST","DELETE") and self.path=="/api/lut3d":
                origin=self.headers.get("Origin")
                local=self.connection.getsockname()[0]
                if origin and origin not in (f"http://{local}",f"http://{local}:{PORT}"):
                    return self.reply(403,{"error":"来源不匹配"})
                req_screen=self.headers.get("X-NAC-Screen","")
                req_slot=self.headers.get("X-NAC-Slot","").strip() or None
                if method=="DELETE":
                    with STATE_LOCK:
                        active_release()
                        path=backend.calibration_path()
                        if req_screen!=path.name:
                            raise ValueError("显示设备已更换，请刷新")
                        try:
                            result=backend.clear_screen_lut3d(path,slot=req_slot)
                        except TypeError:
                            result=backend.clear_screen_lut3d(path)
                    return self.reply(200,result)
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=12*1024*1024:
                    raise ValueError("无效的 .cube 校色文件（大小须在 12 MiB 以内）")
                raw_filename=urllib.parse.unquote(self.headers.get("X-NAC-Filename","display.cube"))
                payload=self.rfile.read(size)
                if len(payload)!=size:
                    raise ValueError(".cube 文件传输不完整，请重试")
                with STATE_LOCK:
                    active_release()
                    path=backend.calibration_path()
                    if req_screen!=path.name:
                        raise ValueError("显示设备已更换，请刷新")
                    try:
                        result=backend.save_screen_lut3d(path,raw_filename,payload,slot=req_slot)
                    except TypeError:
                        result=backend.save_screen_lut3d(path,raw_filename,payload)
                return self.reply(200,result)
            if method=="POST":
                origin=self.headers.get("Origin")
                local=self.connection.getsockname()[0]
                if origin and origin not in (f"http://{local}",f"http://{local}:{PORT}"): return self.reply(403,{"error":"来源不匹配"})
                if self.path!="/api/action" or self.headers.get_content_type()!="application/json":
                    return self.reply(400,{"error":"请求格式无效"})
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=2048: raise ValueError("请求长度无效")
                data=json.loads(self.rfile.read(size))
                if not isinstance(data,dict): raise ValueError("无效请求")
                if data.get("action")=="diagnostic-mark":
                    return self.reply(200,field_log.mark(data.get("value",""),data.get("clientTime")))
                if data.get("action")=="hdmi-rehandshake":
                    if data.get("value") is not True: raise ValueError("无效请求")
                    if not HDMI_RESET.acquire(blocking=False):
                        return self.reply(409,{"error":"HDMI 正在重新握手"})
                    try:
                        with EDID_LOCK:
                            field_log.write("hdmi_rehandshake", {"stage":"requested"})
                            try:
                                result=rehandshake()
                            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as exc:
                                field_log.write("hdmi_rehandshake", {"stage":"failed","error":str(exc)[:180]})
                                raise
                            field_log.write("hdmi_rehandshake", {"stage":"foreground_started","result":result["message"]})
                        return self.reply(200,result)
                    finally:
                        HDMI_RESET.release()
            elif self.path not in ("/api/state","/api/system","/api/dv-edid","/api/usage","/api/scope"):
                return self.reply(404,{"error":"无此页面"})
            if method=="GET" and self.path=="/api/usage":
                with USAGE_LOCK:
                    result=resources.sample()
            elif method=="GET" and self.path=="/api/scope":
                if STATE_LOCK.acquire(blocking=False):
                    try:
                        session()
                    finally:
                        STATE_LOCK.release()
                fn=getattr(backend,"read_live_scope_snapshot",None)
                result=fn(touch_lease=True) if callable(fn) else {"valid":False}
            elif method=="GET" and self.path=="/api/dv-edid":
                with STATE_LOCK:
                    result=edid_test_status()
            elif method=="GET" and self.path=="/api/state":
                with STATE_LOCK:
                    active_release()
                    result=snapshot()
            elif method=="GET" and self.path=="/api/system":
                active_release()
                result=system_info()
            elif method=="POST" and data.get("action") in EDID_ACTIONS:
                with EDID_LOCK:
                    if data.get("action") in ("cec-lipsync","bluray-1080p-hdr-compat","vpp-low-latency","vpp_low_latency_mode"):
                        active_release()
                    result=apply(data)
            elif method=="POST" and data.get("action") in BT_ACTIONS:
                with BT_LOCK:
                    active_release()
                    result=apply(data)
            else:
                with STATE_LOCK:
                    active_release()
                    result=apply(data)
            self.reply(200,result)
        except (BrokenPipeError,ConnectionResetError): pass
        except (ValueError,TypeError) as exc: self.reply(400,{"error":str(exc)})
        except (OSError,RuntimeError,subprocess.SubprocessError) as exc:
            self.reply(503,{"error":str(exc)[:180]})

    def do_GET(self): self.handle_api("GET")
    def do_POST(self): self.handle_api("POST")
    def do_DELETE(self): self.handle_api("DELETE")


if __name__=="__main__":
    RELEASE=foreground()
    if not RELEASE: sys.exit("Waiting for NIGHT ARC foreground")
    sys.path.insert(0,str(RELEASE))
    if Path(getattr(dv_edid,"__file__","")).resolve().parent != RELEASE.resolve():
        sys.modules.pop("dv_edid",None)
        dv_edid = importlib.import_module("dv_edid")
    import backend, settings, ui_language, ui_status, field_log
    resources=ui_status.ResourceUsage(interval=1)
    resources.sample()
    OPTIONS=dict(settings.CALIBRATION_STEPS)
    OPTIONS["default_mapping"]=getattr(backend,"DEFAULT_MAPPING_OPTIONS",DEFAULT_MAPPING_OPTIONS)
    if hasattr(backend,"LLDV_DEPTH_OPTIONS"):
        OPTIONS["lldv_depth"]=backend.LLDV_DEPTH_OPTIONS
    if hasattr(backend,"SDR_GAMUT_OPTIONS"):
        OPTIONS["sdr_gamut"]=backend.SDR_GAMUT_OPTIONS
    if hasattr(backend,"TONE_CURVES"):
        OPTIONS.update(curve=backend.TONE_CURVES,gamma=backend.GAMMA_STEPS)
    if hasattr(backend,"HDR10PLUS_CURVE_OPTIONS"):
        OPTIONS["hdr10plus_curve"]=backend.HDR10PLUS_CURVE_OPTIONS
    if hasattr(backend,"CURVE_CHOICES"):
        OPTIONS["curve_choice"]=backend.CURVE_CHOICES
        OPTIONS.update(hdr10plus_choice=backend.CURVE_CHOICES,ordinary_curve=backend.TONE_CURVES)
    OPTIONS.update(VPP_SCREEN_OPTIONS)
    NETWORKS=[ipaddress.ip_network(n) for n in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16")]
    server=ThreadingHTTPServer(("0.0.0.0",PORT),Handler)
    threading.Thread(target=follow_display,daemon=True,name="follow-hdr-edid").start()
    server.serve_forever()
