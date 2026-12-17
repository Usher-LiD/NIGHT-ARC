"""LAN-only NIGHT ARC control plane. All picture changes use the running OSD backend."""
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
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
                          "cec-lipsync", "bluray-1080p-hdr-compat"))
BT_ACTIONS = frozenset(("scan-bt", "bt-info", "pair", "connect-bt",
                        "disconnect-bt", "remove-bt", "bluetooth"))
SESSION_KEYS = ("NIGHT_ARC_PRESENT_SOCKET", "NIGHT_ARC_MANUAL_TRIAL",
                "NIGHT_ARC_FILM_ENTRY", "NIGHT_ARC_OSD_MAP_START", "NIGHT_ARC_SELECT_FILM",
                "NIGHT_ARC_LL422_PLAYBACK","NIGHT_ARC_ATTACHED_PLANE")
ASSETS = {"/": ("console-live.html", "text/html"), "/console.css": ("console.css", "text/css"),
          "/console-curves.js": ("console-curves.js", "text/javascript"),
          "/console-live.js": ("console-live.js", "text/javascript")}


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
    overlays = []
    for proc in proc_root.glob("[0-9]*"):
        if script_path(proc, "overlay.py") == RELEASE:
            try:
                env_map = dict(s.split(b"=",1) for s in (proc/"environ").read_bytes().split(b"\0") if b"=" in s)
                overlays.append((_overlay_rank(proc), env_map))
            except OSError:
                pass
    env = max(overlays, key=lambda item: item[0])[1] if overlays else {}
    for k in SESSION_KEYS:
        if k.encode() in env:
            os.environ[k]=os.fsdecode(env[k.encode()])
            if k=="NIGHT_ARC_ATTACHED_PLANE":
                # File descriptors belong to the panel process. Query its plane
                # and buffer IDs through the web process's own DRM descriptor.
                os.environ[k]="-1 "+os.environ[k].partition(" ")[2]
        else:
            os.environ.pop(k,None)
    return bool(overlays)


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
    if test["phase"]=="off":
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


def snapshot():
    attached=session()
    signal=dict(backend.status())
    edid={k:v for k,v,_ in backend.edid_status()}
    route=backend.display_route()
    curve_key="hdr10plus_choice" if "HDR10+（PQ）" in signal.get("输入格式","") else "ordinary_curve"
    try:
        screen=backend.calibration_path()
        values={key:backend.calibration_value(screen,key) for key in OPTIONS if key not in ("curve_choice","ordinary_curve","hdr10plus_choice","curve","gamma","hdr10plus_curve")}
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
    test=edid_test_status()
    with USAGE_LOCK:
        usage_sample=resources.sample()
    return dict(language=ui_language.language(), diagnosticsRecording=field_log.recording(), usage=usage_sample, lan=ui_status.network_status(), signal=signal, edid=edid, route=route, ready=attached and backend.mapping_available(),
                panelVisible=ui_status.panel_visible(), cecLipSync=backend.cec_lipsync_enabled(),
                cecLipSyncStatus=backend.cec_lipsync_status(),
                lipsyncDelay=backend.lipsync_delay_summary(),
                bluray1080pHdrCompat=backend.bluray_1080p_hdr_compat_enabled(),
                dvEdidTest=test["phase"], dvEdid=test, busy=current_busy(),
                requested=backend.mapping_requested(), screen=screen.name if screen else None,
                values=values, options=OPTIONS, curveKey=curve_key, release=RELEASE.name)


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
    elif name in OPTIONS:
        path=backend.calibration_path()
        reset = name in ("peak","black") and value==""
        if data.get("screen")!=path.name or (not reset and value not in OPTIONS[name]):
            raise ValueError("显示设备或标定选项已变化，请刷新")
        backend.save_calibration(path,name,value)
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
            elif self.path not in ("/api/state","/api/system","/api/dv-edid","/api/usage"):
                return self.reply(404,{"error":"无此页面"})
            if method=="GET" and self.path=="/api/usage":
                with USAGE_LOCK:
                    result=resources.sample()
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
                    if data.get("action")=="cec-lipsync":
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
    NETWORKS=[ipaddress.ip_network(n) for n in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16")]
    server=ThreadingHTTPServer(("0.0.0.0",PORT),Handler)
    threading.Thread(target=follow_display,daemon=True,name="follow-hdr-edid").start()
    server.serve_forever()
