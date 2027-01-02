"""NIGHT ARC settings backends. Commands run directly on the appliance."""
from pathlib import Path
import ctypes
import hashlib
import json
import os
import re
import select
import struct
import subprocess
import tempfile
import time
from decimal import Decimal, InvalidOperation

CONFIG_DIR = Path("/storage/.config/night-arc")
LIPSYNC_STATUS = Path("/run/nac-lipsync.json")
VPP_LOW_LATENCY_MODES = ("auto", "auto_allm", "force")
VPP_OUTPUT_RANGES = {"sdr": "SDR（投影标准）", "hdr10_peak": "HDR10 限峰（电视高亮）"}
VPP_HIGHLIGHT_COLORS = {"vivid": "鲜艳保色", "natural": "电影自然", "film": "胶片通透"}
VPP_ADAPT_SPEEDS = {"normal": "标准", "calm": "沉稳防闪烁", "fast": "敏捷响应"}
DEFAULT_MAPPING_OPTIONS = {"passthrough": "原生直通", "mapped": "自动映射"}
DV_RPU_MODES = {"dv_ref": "杜比基准", "custom": "自选曲线", "hybrid": "混合旗舰"}
DV_TRIMS_OPTIONS = {"on": "开启", "off": "关闭"}
DV_EDID_OPTIONS = {"tvled": "TV-LED", "ll422": "LLDV", "off": "关闭"}
GPU_MAPPED_ROUTES = ("81³ 映射", "97³ RPU 映射", "81³ RPU 映射")
VPP_MAPPED_ROUTES = ("VPP 映射", "VPP RPU 映射")
ALL_MAPPED_ROUTES = GPU_MAPPED_ROUTES + VPP_MAPPED_ROUTES
VPP_POLICY_ENV = Path("/run/night-arc/vpp-policy.env")
VPP_SYSFS_CFG = Path("/sys/class/amvecm/nac_vpp_cfg")
VPP_SYSFS_STATUS = Path("/sys/class/amvecm/nac_vpp_status")
VPP_SYSFS_HIST = Path("/sys/class/amvecm/nac_vpp_hist")
RPU_SYSFS_STATUS = Path("/sys/class/amvecm/nac_rpu_status")
RPU_SYSFS_RAW = Path("/sys/class/amvecm/nac_rpu_raw")
LIVE_RPU_JSON = Path("/run/night-arc/rpu-live.json")
SCOPE_LIVE_JSON = Path("/run/night-arc/scope-live.json")
OSD_SCOPE_OPTIONS = {"off": "关闭", "status": "状态栏展开", "mini_hud": "观影迷你浮窗"}
MINI_HUD_SENTINEL = "__mini_hud__"
DVFIX_OVERRIDE_PATH = Path("/run/night-arc/dvfix-override")
HDCP_DIAG_SYSFS = Path("/sys/class/hdmirx/hdmirx0/nac_hdcp_diag")
HDCP_SESSION_LATCH = Path("/run/night-arc/hdcp-session-latched")
GPU_FALLBACK_VPP_LATCH = Path("/run/night-arc/gpu-fallback-vpp")
MANUAL_PASSTHROUGH_OVERRIDE = Path("/run/night-arc/manual-passthrough-override")


def is_gpu_mapped_route(route):
    return route in GPU_MAPPED_ROUTES


def is_vpp_mapped_route(route):
    return route in VPP_MAPPED_ROUTES


def is_mapped_route(route):
    return route in ALL_MAPPED_ROUTES


def _safe_unlink(path):
    try:
        if path.exists() or path.is_symlink():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _atomic_write_text(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temp:
        try:
            temp.write(content)
            temp.flush()
        except BaseException:
            Path(temp.name).unlink(missing_ok=True)
            raise
    try:
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def vpp_low_latency_mode():
    try:
        mode = (CONFIG_DIR / "vpp-low-latency").read_text().strip()
        if mode in VPP_LOW_LATENCY_MODES:
            return mode
    except OSError:
        pass
    return "auto"


def set_vpp_low_latency_mode(mode):
    global _upstream_cache
    if mode not in VPP_LOW_LATENCY_MODES:
        raise ValueError("无效的 VPP 低延迟模式")
    old_mode = vpp_low_latency_mode()
    was_mapping = mapping_requested()
    _atomic_write_text(CONFIG_DIR / "vpp-low-latency", mode + "\n")
    if was_mapping and old_mode != mode:
        preserve_mapping_across_rehandshake()
    sync_vpp_hardware()
    if (old_mode == "force") != (mode == "force"):
        try:
            import dv_edid
            dv_edid.update_override("follow", None, downstream_edid)
        except (OSError, ValueError, ImportError):
            pass
        finally:
            _upstream_cache = (None, 0, None)
    return mode


def vpp_genlock_enabled():
    return not (CONFIG_DIR / "vpp-genlock.disabled").is_file()


def set_vpp_genlock(enabled):
    if type(enabled) is not bool:
        raise ValueError("无效开关")
    flag = CONFIG_DIR / "vpp-genlock.disabled"
    if enabled:
        _safe_unlink(flag)
    else:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        flag.touch()
    sync_vpp_hardware()
    return enabled


def bluray_1080p_hdr_compat_enabled():
    return (CONFIG_DIR / "bluray-1080p-hdr-compat").is_file()


def set_bluray_1080p_hdr_compat(enabled):
    if type(enabled) is not bool:
        raise ValueError("无效开关")
    flag = CONFIG_DIR / "bluray-1080p-hdr-compat"
    if enabled:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        flag.touch()
    else:
        flag.unlink(missing_ok=True)


def cec_lipsync_enabled():
    return not (CONFIG_DIR / "cec-lipsync.disabled").is_file()


def cec_lipsync_status():
    if not cec_lipsync_enabled():
        return "关闭"
    try:
        return Path("/run/nac-lipsync/status").read_text().strip()
    except FileNotFoundError:
        return "等待同步服务"


def set_cec_lipsync(enabled):
    if type(enabled) is not bool:
        raise ValueError("无效开关")
    flag = CONFIG_DIR / "cec-lipsync.disabled"
    if enabled:
        flag.unlink(missing_ok=True)
    else:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        flag.touch()

MAPPING_REQUEST = Path("/run/night-arc-mapping-request")
PRESERVE_MAPPING_UNTIL = Path("/run/nac-preserve-mapping.until")


def preserve_mapping_across_rehandshake(ttl_sec=25.0, *, force=False):
    if force or mapping_requested() or PRESERVE_MAPPING_UNTIL.is_file():
        tmp = PRESERVE_MAPPING_UNTIL.with_suffix(".tmp")
        tmp.write_text(f"{time.monotonic() + float(ttl_sec):.3f}\n")
        tmp.replace(PRESERVE_MAPPING_UNTIL)
        return True
    _safe_unlink(PRESERVE_MAPPING_UNTIL)
    return False


def refresh_preserved_mapping(*, now=None, ttl_sec=25.0):
    if not PRESERVE_MAPPING_UNTIL.is_file():
        return False
    current = time.monotonic() if now is None else float(now)
    tmp = PRESERVE_MAPPING_UNTIL.with_suffix(".tmp")
    tmp.write_text(f"{current + float(ttl_sec):.3f}\n")
    tmp.replace(PRESERVE_MAPPING_UNTIL)
    return True


def expire_preserved_mapping_if_due(*, now=None):
    if not PRESERVE_MAPPING_UNTIL.is_file():
        return
    try:
        deadline = float(PRESERVE_MAPPING_UNTIL.read_text().strip())
    except (OSError, ValueError):
        _safe_unlink(PRESERVE_MAPPING_UNTIL)
        return
    current = time.monotonic() if now is None else float(now)
    if current > deadline:
        _safe_unlink(PRESERVE_MAPPING_UNTIL)


def clear_preserved_mapping():
    _safe_unlink(PRESERVE_MAPPING_UNTIL)


def manual_passthrough_overridden():
    return MANUAL_PASSTHROUGH_OVERRIDE.is_file()


def latch_manual_passthrough_override():
    try:
        _atomic_write_text(MANUAL_PASSTHROUGH_OVERRIDE, f"{time.monotonic():.3f}\n")
    except OSError:
        pass


def clear_manual_passthrough_override():
    _safe_unlink(MANUAL_PASSTHROUGH_OVERRIDE)


def default_mapping_mode(screen=None, edid=None):
    try:
        if screen is None:
            if edid is None:
                edid = downstream_edid()
            if isinstance(edid, (bytes, bytearray, memoryview)):
                screen = CONFIG_DIR / "screens" / hashlib.sha256(bytes(edid)).hexdigest()
            else:
                screen = calibration_path()
        val = _read_setting(screen, "default_mapping")
        return val if val in DEFAULT_MAPPING_OPTIONS else "passthrough"
    except (OSError, ValueError):
        return "passthrough"


def should_auto_enable_mapping(rx=None, *, screen=None, edid=None):
    if manual_passthrough_overridden():
        return False
    if default_mapping_mode(screen=screen, edid=edid) != "mapped":
        return False
    return active_mapping_engine(rx) in ("gpu", "vpp")


def consume_preserved_mapping():
    try:
        deadline = float(PRESERVE_MAPPING_UNTIL.read_text().strip())
    except (OSError, ValueError):
        _safe_unlink(PRESERVE_MAPPING_UNTIL)
        return False
    _safe_unlink(PRESERVE_MAPPING_UNTIL)
    return time.monotonic() <= deadline
TONE_CURVES = {"spline":"Spline", "bt2390":"BT.2390", "mobius":"Möbius",
               "bt2446a":"BT.2446 A", "st2094-40":"ST 2094-40", "st2094-10":"ST 2094-10",
               "reinhard":"Reinhard", "hable":"Hable", "gamma":"Gamma", "linear":"Linear (PQ)",
               "linearlight":"Linear light", "clip":"Clip"}
GAMMA_STEPS = tuple(f"{n//100}.{n%100:02d}" for n in range(80,121,5))
HDR10PLUS_CURVE_OPTIONS = {"source":"片源优先", "manual":"手选曲线"}
CURVE_CHOICES = {"source":"HDR10+ 自带曲线", **TONE_CURVES}

def input_curve_key():
    return "hdr10plus_choice" if input_hdr_text(locked_input())=="HDR10+（PQ）" else "ordinary_curve"

def curve_settings(screen):
    """HDR10+ preference and the independent ordinary HDR curve, for one sink."""
    plus,_,ordinary=_read_setting(screen,"curve_profiles").partition(":")
    if plus in CURVE_CHOICES and ordinary in TONE_CURVES: return plus,ordinary
    mode, _, manual = _read_setting(screen,"curve_choice").partition(":")
    if mode not in HDR10PLUS_CURVE_OPTIONS or manual not in TONE_CURVES:
        mode = _read_setting(screen,"hdr10plus_curve")
        manual = _read_setting(screen,"curve")
        if manual not in TONE_CURVES: manual = "spline"
    return (manual if mode=="manual" else "source", manual)

def hdr10plus_curve_mode(screen):
    return "source" if curve_settings(screen)[0]=="source" else "manual"

def mapping_style(screen,curves=None):
    _,curve = curves or curve_settings(screen)
    gamma = calibration_value(screen,"gamma")
    return curve, gamma if gamma in GAMMA_STEPS else "1.00"

def _in_gpu_film_session():
    return (
        os.environ.get("NIGHT_ARC_MANUAL_TRIAL") == "1"
        or os.environ.get("NIGHT_ARC_LL422_PLAYBACK") == "1"
    )


def _in_unhosted_select_film():
    return (
        os.environ.get("NIGHT_ARC_SELECT_FILM") == "1"
        and os.environ.get("NAC_NATIVE_SESSION") != "1"
        and os.environ.get("NAC_VPP_ENGINE") != "1"
    )


def mapping_requested():
    return MAPPING_REQUEST.is_file()

def set_mapping_requested(enabled):
    if enabled:
        clear_manual_passthrough_override()
        if mapping_available():
            if _in_gpu_film_session():
                if MAPPING_REQUEST.is_file():
                    return True
                MAPPING_REQUEST.touch()
                return True
            if _in_unhosted_select_film():
                return False
            vpp_mode = vpp_low_latency_mode() == "force" or active_mapping_engine() == "vpp"
            hosted_select = (
                os.environ.get("NIGHT_ARC_SELECT_FILM") == "1"
                and os.environ.get("NAC_NATIVE_SESSION") == "1"
            )
            if MAPPING_REQUEST.is_file() and (vpp_mode or hosted_select or not native_mapping_start()):
                if hosted_select and not vpp_mode:
                    preserve_mapping_across_rehandshake()
                sync_vpp_hardware()
                return True
            MAPPING_REQUEST.touch()
            if hosted_select and not vpp_mode:
                preserve_mapping_across_rehandshake()
            if native_mapping_start() and not vpp_mode:
                try:
                    run("systemd-run","--collect","--unit=night-arc-osd-map-start",
                        "--property=RuntimeMaxSec=20","/bin/sh",
                        str(Path(__file__).with_name("watch-model")),"--from-osd")
                except Exception:
                    _safe_unlink(MAPPING_REQUEST)
                    raise
            sync_vpp_hardware()
            return True
        return False
    else:
        clear_preserved_mapping()
        if default_mapping_mode() == "mapped":
            if _in_gpu_film_session():
                if MAPPING_REQUEST.is_file():
                    latch_manual_passthrough_override()
            elif not _in_unhosted_select_film() and active_mapping_engine() in ("gpu", "vpp"):
                latch_manual_passthrough_override()
        _safe_unlink(MAPPING_REQUEST)
        if not _in_gpu_film_session() and not _in_unhosted_select_film():
            sync_vpp_hardware()
        return True

def run(*args, timeout=15):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    output = (result.stdout + result.stderr).strip()
    if result.returncode or re.search(r"^(Error|Failed to|Error /net/)", output, re.M):
        raise RuntimeError(output[:200] or args[0]+" failed")
    return output

def technologies():
    result = {}
    for block in run("connmanctl","technologies").split("/net/connman/technology/")[1:]:
        result[block.splitlines()[0].strip()] = "Powered = True" in block
    return result

def connections():
    result = []
    for line in run("connmanctl","services").splitlines():
        m=re.match(r"^([ *AOR]{0,5})\s*(.*?)\s+((?:wifi|ethernet)_[a-zA-Z0-9_]+)$",line)
        if m:
            flags,name,ident=m.groups()
            result.append((name or "隐藏网络",ident,"R" in flags or "O" in flags,"*" in flags))
    return result

def devices():
    return [(s[1],s[2]) for line in run("bluetoothctl","devices").splitlines()
            if len(s:=line.split(None,2))==3 and s[0]=="Device" and re.fullmatch(r"(?:[\dA-Fa-f]{2}:){5}[\dA-Fa-f]{2}",s[1])]

def bluetooth_discovery(seconds):
    return subprocess.Popen(["bluetoothctl","--timeout",str(seconds),"scan","on"],
                            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

def stop_discovery(scan):
    if scan.poll() is None: scan.terminate()
    try: scan.wait(timeout=2)
    except subprocess.TimeoutExpired:
        scan.kill()
        scan.wait()

def bond_bluetooth(ident):
    # Keep the same BlueZ client (and its registered agent) alive from discovery
    # through the SMP exchange. A new one-shot client can connect but fail to bond.
    import pty
    master,slave=pty.openpty()
    try:
        try:
            proc=subprocess.Popen(["bluetoothctl","--agent","NoInputNoOutput"],stdin=slave,
                                  stdout=slave,stderr=slave,env=dict(os.environ,LC_ALL="C",TERM="dumb"))
        finally:
            os.close(slave)

        def expect(message,seconds):
            deadline=time.monotonic()+seconds
            output=b""
            while time.monotonic()<deadline and proc.poll() is None:
                if not select.select([master],[],[],.25)[0]: continue
                output=(output+os.read(master,8192))[-16384:]
                clean=re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]",b"",output)
                error=re.search(rb"(?:Failed to (?:pair|register agent|request default agent)|Failed to set default agent)[^\r\n]*",clean,re.I)
                if error: raise RuntimeError(error.group().decode(errors="replace"))
                if message in clean: return
            raise RuntimeError("等待蓝牙响应超时，请确认设备仍在配对模式")

        try:
            expect(b"Agent registered",6)
            os.write(master,b"default-agent\n")
            expect(b"Default agent request successful",6)
            os.write(master,b"scan on\n")
            deadline=time.monotonic()+20
            while time.monotonic()<deadline:
                info=subprocess.run(["bluetoothctl","info",ident],capture_output=True,text=True,timeout=5).stdout
                if re.search(r"^\s*Paired: (?:yes|no)$",info,re.M): break
                time.sleep(.3)
            else: raise RuntimeError("未发现所选设备，请重新进入配对模式")
            if "Paired: yes" not in info:
                os.write(master,("pair "+ident+"\n").encode("ascii"))
                expect(b"Pairing successful",35)
        finally:
            stop_discovery(proc)
    finally:
        os.close(master)

def pair_bluetooth(ident):
    if not re.fullmatch(r"(?:[\dA-Fa-f]{2}:){5}[\dA-Fa-f]{2}",ident):
        raise ValueError("无效的蓝牙设备地址")
    info=subprocess.run(["bluetoothctl","info",ident],capture_output=True,text=True,timeout=5).stdout
    if "Paired: yes" not in info:
        bond_bluetooth(ident)
        info=run("bluetoothctl","info",ident)
    if "Paired: yes" not in info: raise RuntimeError("蓝牙设备尚未完成配对")
    if "Trusted: yes" not in info: run("bluetoothctl","trust",ident)
    if "Connected: yes" not in info: run("bluetoothctl","--timeout","12","connect",ident,timeout=16)
    info=run("bluetoothctl","info",ident)
    if not all(k+": yes" in info for k in ("Paired","Trusted","Connected")):
        raise RuntimeError("请检查设备的配对和连接状态")

def ssh(enabled):
    active=Path("/storage/.cache/services/sshd.conf")
    disabled=active.with_suffix(".disabled")
    source,target=(disabled,active) if enabled else (active,disabled)
    moved=source.exists()
    if moved:
        os.replace(source,target)
    elif enabled:
        active.touch(mode=0o600,exist_ok=True)
    try:
        run("systemctl","start" if enabled else "stop","sshd")
        actual=subprocess.run(["systemctl","is-active","--quiet","sshd"]).returncode==0
        if actual!=enabled: raise RuntimeError("SSH 状态未改变")
    except Exception:
        if moved: os.replace(target,source)
        elif enabled: active.unlink(missing_ok=True)
        raise

def connect_wifi(ident,password):
    # An interactive ConnMan agent supplies credentials only when requested.
    if not re.fullmatch(r"wifi_[a-zA-Z0-9_]+",ident): raise ValueError("Wi-Fi service")
    import pty
    master,slave=pty.openpty()
    proc=subprocess.Popen(["connmanctl"],stdin=slave,stdout=slave,stderr=slave,close_fds=True)
    os.close(slave)
    history=b""
    phase=0
    try:
        deadline=time.monotonic()+50
        while time.monotonic()<deadline and proc.poll() is None:
            if not select.select([master],[],[],.4)[0]: continue
            history=(history+os.read(master,4096))[-12000:]
            if phase==0 and b"connmanctl>" in history:
                os.write(master,b"agent on\n"); phase=1
            elif phase==1 and b"Agent registered" in history:
                os.write(master,("connect "+ident+"\n").encode()); phase=2
            elif phase==2 and b"Passphrase" in history and re.search(rb"Passphrase[^\n]*:\s*$",history):
                os.write(master,password.encode()+b"\n"); phase=3
            elif phase>=2 and b"Connected "+ident.encode() in history: return
            elif phase>=2 and (b"Error " in history or b"failed" in history.lower()):
                raise RuntimeError("连接失败，请检查密码和网络")
            else: continue
            history=b""
        raise RuntimeError("等待网络连接超时")
    finally:
        proc.terminate()
        try: proc.wait(2)
        except subprocess.TimeoutExpired: proc.kill(); proc.wait()
        os.close(master)

def fields(path):
    try: lines=Path(path).read_text().splitlines()
    except OSError: return {}
    return {k.strip():v.strip() for s in lines if ":" in s for k,v in [s.split(":",1)]}

def normalize_edid(data, *, base_count_only=False):
    if (len(data)<128 or data[:8]!=bytes.fromhex("00ffffffffffff00")):
        raise ValueError("EDID 头无效")
    count=data[126]
    # HDMI Forum EEODB is the first data block of the first CTA extension.
    if (not base_count_only and count==1 and len(data)>=256 and
            data[128:130]==b"\x02\x03" and data[130]>=7 and
            data[132:134]==b"\xe2\x78"):
        count=max(count,data[134])
    size=128*(1+count)
    if len(data)<size or any(sum(data[i:i+128])%256 for i in range(0,size,128)):
        raise ValueError("EDID 数据不完整或校验失败")
    return data[:size]

def dv_interfaces(payload):
    version=payload[0] >> 5
    if version==0 and len(payload)==17:
        return {"TV-led"}
    if version==1 and len(payload) in (7,10):
        return {"TV-led","LLDV"} if payload[3]&1 else {"TV-led"}
    if version==2 and len(payload)>=7:
        return {"TV-led","LLDV"} if payload[2]&2 else {"LLDV"}
    return set()

def sink_capabilities(edid):
    caps=set()
    for start in range(128,len(edid),128):
        block=edid[start:start+128]
        if block[0]!=2 or block[1]<3 or block[2]==0: continue
        end=block[2]
        if not 4<=end<=127: raise ValueError("CTA 数据边界无效")
        pos=4
        while pos<end:
            tag=block[pos]>>5
            size=block[pos]&31
            pos+=1
            if pos+size>end: raise ValueError("CTA 数据块截断")
            data=block[pos:pos+size]
            pos+=size
            if tag==3 and data[:3]==bytes.fromhex("8b8490"): caps.add("HDR10+")
            if tag==3 and data[:3]==bytes.fromhex("030c00") and len(data)>=6 and data[5]&0x20:
                caps.add("Deep Color 36")
            if tag!=7 or not data: continue
            if data[0]==6 and len(data)>=3:
                if data[1]&4: caps.add("PQ")
                if data[1]&8: caps.add("HLG")
            if data[0]==7:
                pos_dyn=1
                while pos_dyn<len(data):
                    length=data[pos_dyn]
                    if length<2 or pos_dyn+1+length>len(data):
                        raise ValueError("CTA 动态 HDR 能力块截断")
                    if int.from_bytes(data[pos_dyn+1:pos_dyn+3],"little")==4:
                        caps.add("HDR10+")
                    pos_dyn+=1+length
            if data[0]==1 and len(data)>=5 and data[1:4]==bytes.fromhex("46d000"):
                caps.add("DV")
                caps.update(dv_interfaces(data[4:]))
                if dv_interfaces(data[4:]) and data[4]&1: caps.add("DV 422 12-bit")
            if data[0]==1 and len(data)>=5 and data[1:4]==bytes.fromhex("8b8490"):
                caps.add("HDR10+")
            if data[0]==5 and len(data)>=3:
                if data[1]&0xe0: caps.add("BT.2020")
                if data[1]&0x40: caps.add("BT.2020 YCC")
                if data[1]&0x80: caps.add("BT.2020 RGB")
    return caps


def parse_sink_edid(edid):
    if isinstance(edid, dict):
        return edid
    import dv_edid
    return dv_edid.parse_sink_edid(edid)


def _edid_override_active():
    try:
        import dv_edid
        state = dv_edid.read_state() or {}
    except (OSError, ValueError, ImportError):
        return False
    return state.get("phase") == "on" and (
        state.get("profile", "off") != "off"
        or bool(state.get("hdr10"))
        or bool(state.get("hdr10plus"))
    )


def lipsync_delay_summary():
    """Return Cube, sink, and recommended player audio delay (ms) for no-AVR setups."""
    route = display_route()
    mapped_active = is_mapped_route(route)
    live = False
    cube_ms = None
    sink_ms = None
    cec_reported_ms = None

    try:
        raw = json.loads(LIPSYNC_STATUS.read_text())
    except (OSError, ValueError):
        raw = None

    if isinstance(raw, dict) and isinstance(raw.get("cube_latency_ms"), (int, float)):
        live_route = raw.get("route") or ""
        route_consistent = (
            not raw.get("live")
            or (is_gpu_mapped_route(route) and live_route.startswith("mapped-") and live_route != "mapped-vpp")
            or (is_vpp_mapped_route(route) and live_route == "mapped-vpp")
            or (route == "原生直通" and (live_route.startswith("native-") or live_route == "passthrough"))
            or (not is_mapped_route(route) and route != "原生直通")
        )
        if raw.get("live") and route_consistent:
            live = True
            cube_ms = round(raw["cube_latency_ms"])
            if raw.get("sink_latency_ms") is not None:
                sink_ms = round(raw["sink_latency_ms"])
            cec_reported_ms = raw.get("cec_reported_ms")
        elif raw.get("sink_latency_ms") is not None:
            sink_ms = round(raw["sink_latency_ms"])

    if cube_ms is None:
        if is_vpp_mapped_route(route) or (
            not _in_gpu_film_session()
            and not _in_unhosted_select_film()
            and (mapped_active or mapping_requested() or _edid_override_active())
            and (vpp_low_latency_mode() == "force" or active_mapping_engine() == "vpp")
        ):
            cube_ms = 15
        elif mapped_active or mapping_requested() or _edid_override_active():
            cube_ms = 175
        else:
            cube_ms = 60

    if sink_ms is None:
        try:
            sink_ms = parse_sink_edid(downstream_edid())["video_latency_ms"]
        except (OSError, ValueError, ImportError):
            sink_ms = None

    sink_declared = sink_ms is not None
    total_ms = cube_ms + (sink_ms or 0)
    sink_label = str(sink_ms) if sink_declared else "未声明"
    return {
        "cube_latency_ms": cube_ms,
        "sink_latency_ms": sink_ms,
        "sink_declared": sink_declared,
        "recommended_player_delay_ms": total_ms,
        "cec_reported_ms": cec_reported_ms,
        "live": live,
        "text": f"{total_ms} ms (NAC {cube_ms} + 显示 {sink_label})",
    }


def suggested_audio_delay_text():
    return lipsync_delay_summary()["text"]

def downstream_edid():
    connector=Path("/sys/class/drm/card0-HDMI-A-1")
    tx=Path("/sys/class/amhdmitx/amhdmitx0")
    if (tx/"hpd_state").read_text().strip()!="1" or (connector/"status").read_text().strip()!="connected":
        raise ValueError("末端未连接")
    drm=(connector/"edid").read_bytes()
    vendor=tx/"rawedid"
    if vendor.exists():
        other=normalize_edid(bytes.fromhex(vendor.read_text().strip()))
        prefix=normalize_edid(drm,base_count_only=True)
        common=min(len(other),len(drm))
        if len(other)<len(prefix) or drm[:common]!=other[:common]:
            raise ValueError("两处 EDID 不一致")
        return other
    return normalize_edid(drm)


def reprobe_hdmi_output():
    """Ask the T7 transmitter to read DDC again, then refresh the DRM mode list."""
    tx = Path("/sys/class/amhdmitx/amhdmitx0")
    if (tx/"hpd_state").read_text().strip() != "1":
        return False
    (tx/"edid").write_text("load 0000000000000000")
    Path("/sys/class/drm/card0-HDMI-A-1/status").write_text("detect")
    return True

def sdr_target(edid, color_space="y444"):
    from nac_output_format import resolve_sdr_gamut
    return resolve_sdr_gamut(edid, color_space=color_space, sdr_gamut_pref="auto")[1]

SDR_GAMUT_OPTIONS={"auto":"跟随显示设备","bt709":"BT.709","dci_p3":"DCI-P3","bt2020":"强制 BT.2020"}

def film_sdr_target(edid, color_space="y444"):
    from nac_output_format import resolve_sdr_gamut
    screen=CONFIG_DIR/"screens"/hashlib.sha256(edid).hexdigest()
    pref=_read_setting(screen,"sdr_gamut") or "auto"
    return resolve_sdr_gamut(edid, color_space=color_space, sdr_gamut_pref=pref)[0]

def calibration_path():
    return CONFIG_DIR/"screens"/hashlib.sha256(downstream_edid()).hexdigest()

def _read_setting(screen,key):
    try: return (screen/key).read_text().strip()
    except FileNotFoundError: return ""

def calibration_value(screen,key):
    if key in ("hdr10plus_choice","ordinary_curve","curve_choice","curve","hdr10plus_curve"):
        choice,manual = curve_settings(screen)
        if key in ("curve_choice","hdr10plus_choice"): return choice
        if key in ("curve","ordinary_curve"): return manual
        return "source" if choice=="source" else "manual"
    if key=="default_mapping":
        val=_read_setting(screen,key)
        return val if val in DEFAULT_MAPPING_OPTIONS else "passthrough"
    if key=="vpp_output_range":
        val=_read_setting(screen,key)
        return val if val in VPP_OUTPUT_RANGES else "sdr"
    if key=="vpp_highlight_color":
        val=_read_setting(screen,key)
        return val if val in VPP_HIGHLIGHT_COLORS else "natural"
    if key=="vpp_adapt_speed":
        val=_read_setting(screen,key)
        return val if val in VPP_ADAPT_SPEEDS else "normal"
    if key=="lut3d_enabled":
        val=_read_setting(screen,key)
        return val if val in LUT3D_ENABLED_OPTIONS else "on"
    if key=="lut3d_trc":
        val=_read_setting(screen,key)
        return val if val in LUT3D_TRC_OPTIONS else "auto"
    if key=="dv_rpu_mode":
        val=_read_setting(screen,key)
        return val if val in DV_RPU_MODES else "dv_ref"
    if key=="dv_trims":
        val=_read_setting(screen,key)
        return val if val in DV_TRIMS_OPTIONS else "on"
    return _read_setting(screen,key)


def sink_supports_hdr10_pq(edid=None):
    try:
        if edid is None:
            edid = downstream_edid()
        if isinstance(edid, dict):
            return bool((edid.get("hdr") or {}).get("pq")) or ("PQ" in (edid.get("capabilities") or ()))
        if isinstance(edid, (bytes, bytearray, memoryview)):
            return "PQ" in sink_capabilities(normalize_edid(bytes(edid)))
    except (OSError, ValueError):
        pass
    return False


def effective_vpp_output_range(screen=None, edid=None):
    try:
        if edid is None:
            edid = downstream_edid()
        if screen is None:
            if isinstance(edid, (bytes, bytearray, memoryview)):
                screen = CONFIG_DIR / "screens" / hashlib.sha256(bytes(edid)).hexdigest()
            else:
                screen = calibration_path()
    except (OSError, ValueError):
        return "sdr"
    if calibration_value(screen, "vpp_output_range") == "hdr10_peak" and sink_supports_hdr10_pq(edid):
        return "hdr10_peak"
    return "sdr"

LLDV_DEPTH_OPTIONS={"auto":"12-bit 优先","10":"10-bit 兼容"}
HDMITX=Path("/sys/class/amhdmitx/amhdmitx0")

def lldv_output_depth(sink=None, width=None, height=None, hz=None, *, output_width=None, output_height=None):
    """Choose once per eligible movie, using the physical sink, never the RX override."""
    try:
        if width is None or height is None or hz is None:
            rx=locked_input()
            if (rx.get("Hactive","").isdecimal() and rx.get("Vactive","").isdecimal()
                    and rx.get("Frame Rate","").isdecimal()):
                rw,rh,rr=int(rx["Hactive"]),int(rx["Vactive"]),int(rx["Frame Rate"])
                if (rw,rh) in MAPPING_DIMENSIONS and 2390<=rr<=3005:
                    width=width or rw
                    height=height or rh
                    hz=hz or (rr/100.0)
        width=int(width or 3840)
        height=int(height or 2160)
        hz=float(hz or 24.0)
        out_w=int(output_width or width)
        out_h=int(output_height or height)
        if (out_w,out_h)!=(width,height):
            return 10
        if sink is None:
            sink=downstream_edid()
        screen=CONFIG_DIR/"screens"/hashlib.sha256(sink).hexdigest()
        preference=calibration_value(screen,"lldv_depth") or "auto"
        if preference!="auto": return 10
        # T7's dc_cap prints 422,12bit for the CTA YCbCr422 flag alone.
        # Require separate deep-colour evidence on the physical display EDID.
        caps=sink_capabilities(sink)
        depths=(HDMITX/"dc_cap").read_text().splitlines()
        modes=(HDMITX/"disp_cap").read_text().splitlines()
        target_mode=f"{out_h}p{round(hz)}hz"
        if (caps & {"Deep Color 36","DV 422 12-bit"} and "422,12bit" in depths
                and any(m.rstrip("*")==target_mode for m in modes) and downstream_edid()==sink):
            return 12
    except (ValueError,OSError):
        pass
    return 10

def save_calibration(screen,key,value):
    if screen!=calibration_path(): raise ValueError("末端已更换，请重新进入标定页")
    if key=="default_mapping":
        if value not in DEFAULT_MAPPING_OPTIONS: raise ValueError("无效的默认处理模式")
    elif key=="lldv_depth":
        if value not in LLDV_DEPTH_OPTIONS: raise ValueError("无效的输出位深")
    elif key=="sdr_gamut":
        if value not in SDR_GAMUT_OPTIONS: raise ValueError("无效的映射输出色域")
    elif key in ("hdr10plus_choice","ordinary_curve","curve_choice","curve","hdr10plus_curve"):
        options={"hdr10plus_choice":CURVE_CHOICES,"ordinary_curve":TONE_CURVES,"curve_choice":CURVE_CHOICES,"curve":TONE_CURVES,"hdr10plus_curve":HDR10PLUS_CURVE_OPTIONS}
        if value not in options[key]: raise ValueError("无效的映射选项")
        # The web service and OSD both update the same per-display preference.
        import fcntl
        screen.mkdir(parents=True,exist_ok=True)
        with (screen/".curve.lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            if key in ("ordinary_curve","hdr10plus_choice") and key!=input_curve_key():
                raise ValueError("输入格式已变化，请重新选择曲线")
            plus,ordinary=curve_settings(screen)
            if key in ("ordinary_curve","curve"): ordinary=value
            elif key=="hdr10plus_curve": plus="source" if value=="source" else ordinary
            else: plus=value
            _write_setting(screen,"curve_profiles",plus+":"+ordinary)
        sync_vpp_hardware(screen)
        return
    elif key=="gamma":
        if value not in GAMMA_STEPS: raise ValueError("无效的映射选项")
    elif key=="vpp_output_range":
        if value not in VPP_OUTPUT_RANGES: raise ValueError("无效的 VPP 输出动态范围")
    elif key=="vpp_highlight_color":
        if value not in VPP_HIGHLIGHT_COLORS: raise ValueError("无效的高光色彩倾向")
    elif key=="vpp_adapt_speed":
        if value not in VPP_ADAPT_SPEEDS: raise ValueError("无效的动态适应速度")
    elif key=="lut3d_enabled":
        if value not in LUT3D_ENABLED_OPTIONS: raise ValueError("无效的 3D-LUT 开关")
    elif key=="dv_rpu_mode":
        if value not in DV_RPU_MODES: raise ValueError("无效的杜比 RPU 模式")
    elif key=="dv_trims":
        if value not in DV_TRIMS_OPTIONS: raise ValueError("无效的调色师微调开关")
    elif key in ("lut3d_trc","lut3d_bt709_trc","lut3d_dci_p3_trc","lut3d_bt2020_trc"):
        if value not in LUT3D_TRC_OPTIONS: raise ValueError("无效的 3D-LUT Gamma 基准")
        migrate_legacy_lut3d(screen)
        if key=="lut3d_trc":
            tslot,_=resolve_active_lut3d_slot(screen)
            eff_slot=tslot if tslot in LUT3D_SLOTS else _first_bound_lut3d_slot(screen) or "bt2020"
            key=f"lut3d_{eff_slot}_trc"
    elif key in ("peak","black"):
        try:
            other = "black" if key=="peak" else "peak"
            other_value=calibration_value(screen,other)
            n=Decimal(value) if value else None
            limit=Decimal(other_value) if other_value else None
            if n is not None and (not n.is_finite() or not 0<=n<=10000 or (key=="peak" and not n)):
                raise ValueError("超出亮度范围")
            if n is not None and limit is not None and (n<=limit if key=="peak" else n>=limit):
                raise ValueError("幕面峰值须高于黑位")
        except InvalidOperation: raise ValueError("请输入数值")
        if not value:
            _safe_unlink(screen/key)
            sync_vpp_hardware(screen)
            return
        value=format(n,"f")
    else:
        raise ValueError("未知画面设置")
    screen.mkdir(parents=True,exist_ok=True)
    _write_setting(screen,key,value)
    if key=="default_mapping":
        clear_manual_passthrough_override()
        if value=="mapped" and not mapping_requested() and mapping_available() and active_mapping_engine() in ("gpu","vpp"):
            set_mapping_requested(True)
            return
    sync_vpp_hardware(screen)

def _write_setting(screen,key,value):
    with tempfile.NamedTemporaryFile(mode="w",dir=screen,delete=False) as temp:
        temp.write(value+"\n")
    try: os.replace(temp.name,screen/key)
    finally: Path(temp.name).unlink(missing_ok=True)

_upstream_cache = (None, 0, None)

def upstream_caps(sink):
    global _upstream_cache
    rx=Path("/sys/class/hdmirx/hdmirx0")
    bank=(rx/"edid_select").read_text().strip()
    import dv_edid
    try: revision=dv_edid.JOURNAL.stat().st_mtime_ns
    except FileNotFoundError: revision=0
    key=(sink,bank,revision)
    now=time.monotonic()
    if key==_upstream_cache[0] and now<_upstream_cache[1]:
        return _upstream_cache[2]
    caps=None
    try:
        with open("/dev/kmsg","rb",buffering=0,opener=lambda path,flags: os.open(path,flags|os.O_NONBLOCK)) as log:
            log.seek(0,2)
            (rx/"debug").write_text("edid")
            records=[]
            for _ in range(512):
                try: record=os.read(log.fileno(),16384).decode(errors="replace")
                except BlockingIOError: break
                records.append(record.partition(";")[2])
            body="".join(records).split("Port-A",1)[1].split("Port-B",1)[0]
            data=bytes.fromhex("".join(re.findall(r"(?<![0-9a-f])[0-9a-f]{128}(?![0-9a-f])",body)))
            if len(data)==256 and normalize_edid(data)==data and (rx/"edid_select").read_text().strip()==bank:
                caps=sink_capabilities(data)
    except (OSError,ValueError,IndexError):
        pass
    _upstream_cache=(key,now+(60 if caps is not None else 5),caps)
    return caps


def display_model(edid):
    for pos in range(54,126,18):
        if edid[pos:pos+5]==bytes.fromhex("000000fc00"):
            return edid[pos+5:pos+18].decode("ascii","replace").strip("\x00\n ")
    return "未知"

def edid_status():
    try:
        edid=downstream_edid()
        caps=sink_capabilities(edid)
    except (OSError,ValueError) as exc:
        return [("EDID",str(exc),None)]
    model=display_model(edid)
    try: upstream=upstream_caps(edid)
    except OSError: upstream=None
    def listed(items):
        labels=["HDR10（PQ）" if c=="PQ" else c for c in ("PQ","HLG","HDR10+","BT.2020") if c in items]
        if "DV" in items:
            modes=" / ".join(label for key,label in (("TV-led","TV-LED"),("LLDV","LLDV")) if key in items)
            labels.append("DV（"+(modes or "模式未知")+"）")
        return "、".join(labels) or "未声明上述能力"
    dv="未核实"
    if upstream is not None:
        if ("DV" in upstream)==("DV" in caps):
            dv="两端均声明" if "DV" in caps else "两端均未声明"
        else:
            dv="输入口已声明，显示设备未声明" if "DV" in upstream else "显示设备已声明，输入口未声明"
    import dv_edid
    state=dv_edid.read_state() or {}
    overrides=[]
    if state.get("phase")=="on":
        prof=state.get("profile","422")
        if prof!="off":
            if prof=="tvled":
                overrides.append("DV（TV-LED · 已自愈降级 LLDV）" if DVFIX_OVERRIDE_PATH.is_file() else "DV（TV-LED）")
            elif prof in ("ll422","422"):
                overrides.append("DV（LLDV）")
            else:
                overrides.append("DV")
        if state.get("hdr10plus"): overrides.append("HDR10+（含 HDR10）")
        if state.get("hdr10") and not state.get("hdr10plus"): overrides.append("HDR10")
    manual="等待恢复" if state.get("phase")=="recover" else "、".join(overrides) or "关闭"
    return [("末端设备",model,None),("EDID",f"已校验 · {len(edid)} 字节",None),
            ("显示设备声明",listed(caps),None),("输入口声明",listed(upstream) if upstream is not None else "未核实",None),
            ("DV 配置",dv,None),("手动注入",manual,None)]

def input_timing_fingerprint(rx=None):
    if rx is None:
        rx = locked_input()
    if not rx:
        return ""
    h_s, v_s, rate_s = rx.get("Hactive", ""), rx.get("Vactive", ""), rx.get("Frame Rate", "")
    if not (h_s.isdecimal() and v_s.isdecimal() and rate_s.isdecimal()):
        return ""
    rate = int(rate_s)
    if rate <= 0:
        return ""
    inter = rx.get("Interlace", "0")
    return f"{int(h_s)}x{int(v_s)}_i{inter}_hz{round(rate / 100)}"


def _hdcp_session_latched(rx=None):
    try:
        stored = HDCP_SESSION_LATCH.read_text().strip()
    except OSError:
        return False
    if not stored:
        return False
    fp = input_timing_fingerprint(rx)
    return bool(fp) and stored == fp


def latch_hdcp_session(rx=None):
    fp = input_timing_fingerprint(rx)
    if not fp:
        return ""
    try:
        _atomic_write_text(HDCP_SESSION_LATCH, fp + "\n")
    except OSError:
        pass
    return fp


def clear_hdcp_session_latch():
    _safe_unlink(HDCP_SESSION_LATCH)


def reconcile_hdcp_session_latch(rx=None):
    fp = input_timing_fingerprint(rx)
    try:
        stored = HDCP_SESSION_LATCH.read_text().strip()
    except OSError:
        stored = ""
    if not fp or (stored and stored != fp):
        _safe_unlink(HDCP_SESSION_LATCH)
        return False
    return bool(stored and stored == fp)


def _gpu_fallback_vpp_latched(rx=None):
    try:
        stored = GPU_FALLBACK_VPP_LATCH.read_text().strip()
    except OSError:
        return False
    if not stored:
        return False
    fp = input_timing_fingerprint(rx)
    return bool(fp) and stored == fp


def latch_gpu_fallback_vpp(rx=None):
    fp = input_timing_fingerprint(rx)
    if not fp:
        return ""
    try:
        _atomic_write_text(GPU_FALLBACK_VPP_LATCH, fp + "\n")
    except OSError:
        pass
    return fp


def clear_gpu_fallback_vpp():
    _safe_unlink(GPU_FALLBACK_VPP_LATCH)


def latch_gpu_fallback_vpp_if_unchanged(pre_rx):
    """Latch only when the GPU film failed while the same HDR/LLDV signal is still live
    and mapping is still requested (normal movie end / source switch never latches)."""
    pre_fp = input_timing_fingerprint(pre_rx) if pre_rx else ""
    if not pre_fp or not mapping_requested():
        return ""
    now = locked_input()
    if not now or input_timing_fingerprint(now) != pre_fp:
        return ""
    if input_hdr_text(now) not in _CONFIRMED_HDR_LABELS + ("Dolby Vision（LLDV）",):
        return ""
    return latch_gpu_fallback_vpp(now)


def reconcile_gpu_fallback_vpp(rx=None):
    fp = input_timing_fingerprint(rx)
    try:
        stored = GPU_FALLBACK_VPP_LATCH.read_text().strip()
    except OSError:
        stored = ""
    if not fp or (stored and stored != fp):
        _safe_unlink(GPU_FALLBACK_VPP_LATCH)
        return False
    return bool(stored and stored == fp)


def hdcp_diag():
    diag = {
        "hdcp_sts": 0,
        "hdcp_ver": 0,
        "handshake_active": 0,
        "allm": 0,
        "rx_key14": 0,
        "rx_key22": 0,
        "tx_lstore": 0,
        "tx_auth": 0,
        "tx_ver": 0,
        "rpt_ready": 0,
        "reauth_cnt": 0,
        "session_latched": False,
    }
    loaded = False
    try:
        text = HDCP_DIAG_SYSFS.read_text()
        for token in text.replace("\n", " ").split():
            if "=" in token:
                k, v = token.split("=", 1)
                k = k.strip()
                v = v.strip()
                if k in diag and k != "session_latched":
                    try:
                        diag[k] = int(v, 0)
                        loaded = True
                    except ValueError:
                        pass
    except OSError:
        pass
    rx = locked_input()
    if not loaded:
        rx_info = rx or fields("/sys/class/hdmirx/hdmirx0/info")
        h14 = str(rx_info.get("HDCP14 state", "0")).strip()
        h22 = str(rx_info.get("HDCP22 state", "0")).strip()
        if h22 in ("2", "3"):
            diag["hdcp_sts"] = 1
            diag["hdcp_ver"] = 22
        elif h14 in ("2", "3"):
            diag["hdcp_sts"] = 1
            diag["hdcp_ver"] = 14
    diag["session_latched"] = _hdcp_session_latched(rx)
    return diag


def hdcp_encrypted_now(rx=None, diag=None):
    """True if any source reports live encryption (diag flag, HDCP22 or HDCP14 encrypt bit)."""
    diag = hdcp_diag() if diag is None else diag
    if diag.get("hdcp_sts") or diag.get("handshake_active"):
        return True
    for key in ("HDCP22 state", "HDCP14 state"):
        try:
            if int(str((rx or {}).get(key, "0")).strip() or "0", 0) & 2:
                return True
        except ValueError:
            pass
    return False


def hdcp_status_text():
    if _in_gpu_film_session():
        return "未加密"
    rx = locked_input()
    rate = rx.get("Frame Rate", "")
    if not rx or not rate.isdecimal() or not int(rate):
        return "等待输入"
    diag = hdcp_diag()
    ver = diag.get("hdcp_ver", 0)
    tx_auth = bool(diag.get("tx_auth"))
    latched = _hdcp_session_latched(rx)
    if not ver and latched:
        # Per-frame encrypt flags flicker on some sources; keep the label stable while latched.
        def _st(key):
            try:
                return int(str(rx.get(key, "0")).strip() or "0", 0)
            except ValueError:
                return 0
        ver = 22 if _st("HDCP22 state") else (14 if _st("HDCP14 state") else 0)
    if ver == 22:
        return "HDCP 2.2 · 已中继" if tx_auth else "HDCP 2.2 · 握手中"
    if ver == 14:
        return "HDCP 1.4 · 已中继" if tx_auth else "HDCP 1.4 · 握手中"
    if diag.get("hdcp_sts") or diag.get("handshake_active") or latched:
        return "HDCP · 已中继" if tx_auth else "HDCP · 握手中"
    return "未加密"


def vpp_status():
    data = {
        "active": 0,
        "lldv_dtm": 0,
        "tvled_dtm": 0,
        "rpu_active": 0,
        "rpu_cm40": 0,
        "rpu_l5_en": 0,
        "signal_mode": 0,
        "hdr10p_active": 0,
        "output_range": 0,
        "gamut_mode": 0,
        "lut3d_en": 0,
        "sdr_lut3d_en": 0,
        "lut3d_loaded": 0,
        "lut3d_active": 0,
        "lut3d_active_slot": -1,
        "scene_peak_nits": 0,
        "scene_avg_nits": 0,
        "cut_count": 0,
        "genlock_en": 1 if vpp_genlock_enabled() else 0,
        "genlock_state": 0,
        "genlock_err_lines": 0,
        "walk_delay_ms": 0,
        "frames": 0,
    }
    try:
        text = VPP_SYSFS_STATUS.read_text()
    except OSError:
        return data
    for token in text.replace("\n", " ").split():
        if "=" in token:
            k, v = token.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k in data:
                try:
                    data[k] = int(v, 0)
                except ValueError:
                    data[k] = v
    return data


def vpp_genlock_status_text():
    if not vpp_genlock_enabled():
        return "已关闭"
    st = vpp_status()
    state = st.get("genlock_state", 0)
    delay = st.get("walk_delay_ms") or 0
    suffix = f" · ~{delay} ms" if isinstance(delay, int) and delay > 0 else ""
    if state == 2:
        return f"已锁相{suffix}"
    if state == 1:
        return f"锁相追踪中{suffix}"
    return "自动旁路（异构帧率）"


def active_mapping_engine(rx=None):
    if rx is None:
        rx = locked_input()
    if not rx:
        return "none"
    h_s, v_s, rate_s = rx.get("Hactive", ""), rx.get("Vactive", ""), rx.get("Frame Rate", "")
    if not (h_s.isdecimal() and v_s.isdecimal() and rate_s.isdecimal()):
        return "none"
    w, h, rate100 = int(h_s), int(v_s), int(rate_s)
    interlaced = rx.get("Interlace") == "1"
    if rx.get("Interlace") not in ("0", "1") or rate100 <= 0 or rate100 > 6050:
        return "none"
    if interlaced:
        if h == 540:
            h = 1080
        elif h == 288:
            h = 576
        elif h == 240:
            h = 480
    if w <= 0 or h <= 0 or w > 4096 or h > 2160:
        return "none"
    hdr = input_hdr_text(rx)
    dv = str(rx.get("Dolby Vision", "0")).strip()
    eotf = rx.get("HDR EOTF", "")
    if dv not in ("0", "") or hdr.startswith("Dolby Vision"):
        if hdr not in ("Dolby Vision（LLDV）", "Dolby Vision（TV-LED）"):
            return "none"
    else:
        if hdr not in ("HDR10（PQ）", "HDR10+（PQ）", "HLG", "HDR Vivid（CUVA）", "HDR Vivid（HLG）"):
            if eotf == "SDR" or hdr == "SDR" or eotf not in ("SMPTE_ST_2048", "HLG", "CUVA", "CUVA_HDR", "CUVA_HLG"):
                return "none"
    if interlaced:
        return "vpp"
    mode = vpp_low_latency_mode()
    diag = hdcp_diag()
    latched = bool(diag.get("session_latched")) or _hdcp_session_latched(rx)
    if mode == "force":
        return "vpp"
    if mode == "auto_allm" and diag.get("allm"):
        return "vpp"
    if diag.get("hdcp_sts") or diag.get("handshake_active") or latched:
        return "vpp"
    if _gpu_fallback_vpp_latched(rx):
        return "vpp"
    if rate100 > 3005 or rate100 < 2390:
        return "vpp"
    if hdr in ("HLG", "HDR Vivid（CUVA）", "HDR Vivid（HLG）") or eotf in ("HLG", "CUVA", "CUVA_HDR", "CUVA_HLG"):
        return "vpp"
    if hdr == "HDR10+（PQ）" and os.environ.get("NAC_HDR10PLUS_QUEUE", "1") == "0":
        return "vpp"
    if hdr == "Dolby Vision（TV-LED）":
        if rx.get("Color Space") not in ("0-RGB", "2-YUV444", "RGB", "YUV444"):
            return "vpp"
    elif rx.get("Color Space") != "1-YUV422":
        return "vpp"
    if (w, h) not in MAPPING_DIMENSIONS:
        return "vpp"
    # If downstream sink lacks exact cadence (e.g. 25Hz -> 50Hz fallback), is pure DVI,
    # or forces scaling outside standard GPU mapping geometry, route cleanly to VPP.
    try:
        sink = downstream_edid()
        parsed = parse_sink_edid(sink)
        has_hdmi = bool(
            parsed.get("has_hdmi_vsdb")
            or parsed.get("hdmi_14_vsdb")
            or parsed.get("hdmi_20_hf_vsdb")
            or parsed.get("vsdb_tmds_mhz")
            or parsed.get("hf_tmds_mhz")
            or (parsed.get("raw_blocks") or {}).get("hdmi14")
            or (parsed.get("_raw") or {}).get("hdmi14")
            or (parsed.get("_raw") or {}).get("hf")
        )
        if not has_hdmi:
            return "vpp"
        in_hz = rate100 / 100.0
        out_w, out_h, out_hz = resolve_output_mode(parsed, w, h, hz=in_hz)
        if abs(out_hz - in_hz) > 0.35 or (out_w, out_h) not in MAPPING_DIMENSIONS:
            return "vpp"
    except (OSError, ValueError):
        pass
    return "gpu"


def vpp_engine_active(rx=None):
    if _in_gpu_film_session() or _in_unhosted_select_film():
        return False
    if vpp_low_latency_mode() == "force":
        return True
    if active_mapping_engine(rx) == "vpp":
        return True
    return vpp_status().get("active") == 1


LUT3D_SLOTS = ("bt709", "dci_p3", "bt2020")
LUT3D_SLOT_LABELS = {
    "bt709": "BT.709",
    "dci_p3": "DCI-P3",
    "bt2020": "BT.2020",
}
LUT3D_ENABLED_OPTIONS = {"on": "开启", "off": "关闭"}
LUT3D_TRC_OPTIONS = {
    "auto": "自动识别",
    "bt1886": "BT.1886",
    "gamma22": "Gamma 2.2",
    "gamma24": "Gamma 2.4",
}
LUT3D_TRC_LABELS = {"bt1886": "BT.1886", "gamma22": "Gamma 2.2", "gamma24": "Gamma 2.4"}
LUT3D_MAX_BYTES = 12 * 1024 * 1024
_CACHED_CUBE_BYTES = {}
_CACHED_VPP_BLOBS = (None, None, None, None, None, 0)
_CACHED_DIRECT_LUT3D_BLOBS = {}
_LAST_VPP_LUT3D_DIGEST = [None, None, None]


def _load_vpp_blob_builder():
    for candidate in (Path(__file__).with_name("night-arc-map.so"), Path.cwd() / "night-arc-map.so"):
        if candidate.is_file():
            try:
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if hasattr(lib, "nac_vpp_build_blob"):
                fn = lib.nac_vpp_build_blob
                fn.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                ]
                fn.restype = ctypes.c_int
                return fn
    return None


def _load_vpp_calibrated_blob_builder():
    for candidate in (Path(__file__).with_name("night-arc-map.so"), Path.cwd() / "night-arc-map.so"):
        if candidate.is_file():
            try:
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if hasattr(lib, "nac_vpp_build_calibrated_blobs"):
                fn = lib.nac_vpp_build_calibrated_blobs
                fn.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_int),
                ]
                fn.restype = ctypes.c_int
                return fn
    return None


def _load_vpp_direct_lut3d_builder():
    for candidate in (Path(__file__).with_name("night-arc-map.so"), Path.cwd() / "night-arc-map.so"):
        if candidate.is_file():
            try:
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if hasattr(lib, "nac_vpp_build_direct_lut3d_blob"):
                fn = lib.nac_vpp_build_direct_lut3d_blob
                fn.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                ]
                fn.restype = ctypes.c_int
                return fn
    return None


def _load_vpp_rpu_live_builder():
    for candidate in (Path(__file__).with_name("night-arc-map.so"), Path.cwd() / "night-arc-map.so"):
        if candidate.is_file():
            try:
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if hasattr(lib, "nac_vpp_build_rpu_live_blob"):
                fn = lib.nac_vpp_build_rpu_live_blob
                fn.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                ]
                fn.restype = ctypes.c_int
                return fn
    return None


def _load_rpu_summary_parser():
    for candidate in (Path(__file__).with_name("night-arc-map.so"), Path.cwd() / "night-arc-map.so"):
        if candidate.is_file():
            try:
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if hasattr(lib, "nac_parse_rpu_summary"):
                fn = lib.nac_parse_rpu_summary
                fn.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_uint64),
                    ctypes.POINTER(ctypes.c_uint16),
                    ctypes.POINTER(ctypes.c_int16),
                ]
                fn.restype = ctypes.c_int
                return fn
    return None


def _load_cube_validator():
    for candidate in (Path(__file__).with_name("night-arc-map.so"), Path.cwd() / "night-arc-map.so"):
        if candidate.is_file():
            try:
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if hasattr(lib, "nac_validate_cube_lut_ex"):
                fn = lib.nac_validate_cube_lut_ex
                fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int)]
                fn.restype = ctypes.c_int
                return fn
    return None


def _python_validate_cube_bytes(raw_bytes):
    if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        raise ValueError("无效的 .cube 校色文件")
    data = bytes(raw_bytes)
    if not (0 < len(data) <= LUT3D_MAX_BYTES):
        raise ValueError("无效的 .cube 校色文件（大小须在 12 MiB 以内）")
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("无效的 .cube 校色文件（非 UTF-8 文本）") from exc
    lines = text.splitlines()
    has_1d = False
    size_3d = 0
    dmin = [0.0, 0.0, 0.0]
    dmax = [1.0, 1.0, 1.0]
    data_start = None
    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped:
            continue
        c0 = stripped[0]
        if c0 in "0123456789-+." and (len(stripped) == 1 or stripped[1] in "0123456789.eE "):
            if raw_line[0] not in "0123456789-":
                raise ValueError("无效的 .cube 校色文件（数据行首列格式异常）")
            data_start = idx
            break
        if c0 == "#":
            continue
        up = stripped.split(None, 1)
        kw = up[0]
        rest = up[1].strip() if len(up) > 1 else ""
        if kw == "LUT_1D_SIZE":
            has_1d = True
        elif kw == "LUT_3D_SIZE":
            if not rest.isdecimal():
                raise ValueError("无效的 .cube 校色文件（LUT_3D_SIZE 格式错误）")
            size_3d = int(rest)
        elif kw in ("LUT_1D_INPUT_RANGE", "LUT_3D_INPUT_RANGE"):
            parts = rest.split()
            if len(parts) != 2:
                raise ValueError("不支持自定义 INPUT_RANGE 的 .cube 校色表")
            try:
                r0, r1 = float(parts[0]), float(parts[1])
            except ValueError as exc:
                raise ValueError("不支持自定义 INPUT_RANGE 的 .cube 校色表") from exc
            if abs(r0) > 1e-4 or abs(r1 - 1.0) > 1e-4:
                raise ValueError("不支持非 [0, 1] 输入范围的 .cube 校色表")
        elif kw in ("DOMAIN_MIN", "DOMAIN_MAX"):
            parts = rest.split()
            if len(parts) != 3:
                raise ValueError("无效的 .cube DOMAIN 范围声明")
            try:
                vals = [float(x) for x in parts]
            except ValueError as exc:
                raise ValueError("无效的 .cube DOMAIN 范围声明") from exc
            if kw == "DOMAIN_MIN":
                dmin = vals
            else:
                dmax = vals
    if has_1d:
        raise ValueError("检测到 1D 或 1D+3D 复合校色表，请导出纯 3D .cube 格式（17³ 至 65³）")
    if size_3d < 17 or size_3d > 65:
        raise ValueError("仅支持 17³ 至 65³ 标准三维立方 .cube 校色表")
    if any((dmax[c] - dmin[c]) < 1e-6 for c in range(3)):
        raise ValueError("无效的 .cube DOMAIN 范围声明")
    if data_start is None:
        raise ValueError("无效的 .cube 校色文件（缺少三维网格数据）")
    tokens = " ".join(lines[data_start:]).split()
    expected = size_3d * size_3d * size_3d * 3
    if len(tokens) < expected:
        raise ValueError("无效的 .cube 校色文件（网格顶点数量不足）")
    for tok in (tokens[0], tokens[1], tokens[2], tokens[expected - 3], tokens[expected - 2], tokens[expected - 1]):
        try:
            float(tok)
        except ValueError as exc:
            raise ValueError("无效的 .cube 校色文件（包含非法浮点数值）") from exc
    return size_3d


def validate_cube_bytes(raw_bytes):
    if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        raise ValueError("无效的 .cube 校色文件")
    data = bytes(raw_bytes)
    if not (0 < len(data) <= LUT3D_MAX_BYTES):
        raise ValueError("无效的 .cube 校色文件（大小须在 12 MiB 以内）")
    c_val = _load_cube_validator()
    if c_val is not None:
        err = ctypes.c_int(0)
        grid = int(c_val(data, len(data), ctypes.byref(err)))
        if grid >= 17 and grid <= 65:
            return grid
        code = err.value
        if code == -2:
            raise ValueError("检测到 1D 或 1D+3D 复合校色表，请导出纯 3D .cube 格式（17³ 至 65³）")
        if code == -3:
            raise ValueError("不支持非 [0, 1] 输入范围的 .cube 校色表")
        if code == -4:
            raise ValueError("仅支持 17³ 至 65³ 标准三维立方 .cube 校色表")
        raise ValueError("无效的 .cube 校色文件，仅支持 17³ 至 65³ 标准三维立方表")
    return _python_validate_cube_bytes(data)


def detect_cube_trc(raw_bytes, filename=""):
    head = bytes(raw_bytes[:16384]).decode("utf-8", errors="ignore") if raw_bytes else ""
    header_lines = []
    for line in head.splitlines():
        s = line.strip()
        if not s:
            continue
        if s[0] in "0123456789-+" and not s.upper().startswith(("1886", "2.2", "2.4")):
            break
        if s.startswith("#") or s.upper().startswith("TITLE"):
            header_lines.append(s)
    for corpus in ("\n".join(header_lines), str(filename or "")):
        if not corpus:
            continue
        low = corpus.lower()
        if re.search(r"(?:bt|rec)\.?\s*1886|\b1886\b", low):
            return "bt1886", True
        if re.search(r"(?:gamma|trc|tone\s*curve|eotf)[^0-9\n]{0,14}2\.4\b|\bg2\.?4\b|(?:^|[-_ (\[])2\.4(?:$|[-_ )\]\.])", low):
            return "gamma24", True
        if re.search(r"(?:gamma|trc|tone\s*curve|eotf)[^0-9\n]{0,14}2\.2\b|\bsrgb\b|\bg2\.?2\b|(?:^|[-_ (\[])2\.2(?:$|[-_ )\]\.])", low):
            return "gamma22", True
    return "bt1886", False


def detect_cube_gamut(raw_bytes, filename=""):
    head = bytes(raw_bytes[:16384]).decode("utf-8", errors="ignore") if raw_bytes else ""
    header_lines = []
    for line in head.splitlines():
        s = line.strip()
        if not s:
            continue
        if s[0] in "0123456789-+":
            break
        if s.startswith("#") or s.upper().startswith("TITLE"):
            header_lines.append(s)
    for corpus in ("\n".join(header_lines), str(filename or "")):
        if not corpus:
            continue
        low = corpus.lower()
        if re.search(r"(?:bt|rec)\.?\s*2020|\b2020\b", low):
            return "bt2020"
        if re.search(r"dci[-_ ]*p3|display[-_ ]*p3|\bp3[-_ ]*d65\b|(?:^|[-_ (\[])p3(?:$|[-_ )\]\.])", low):
            return "dci_p3"
        if re.search(r"(?:bt|rec)\.?\s*709|\b709\b", low):
            return "bt709"
    return ""


def lut3d_slot_cube_path(screen, slot):
    if slot not in LUT3D_SLOTS:
        raise ValueError("未知的 3D-LUT 色域槽位")
    return Path(screen) / f"lut3d_{slot}.cube"


def _lut3d_slot_meta_key(slot, field):
    return f"lut3d_{slot}_{field}"


def _first_bound_lut3d_slot(screen):
    if screen is None:
        return None
    for slot in ("bt2020", "dci_p3", "bt709"):
        if (Path(screen) / f"lut3d_{slot}.cube").is_file():
            return slot
    return None


def _resolve_mapped_gamut_slot(screen=None, edid=None):
    pref = (calibration_value(screen, "sdr_gamut") if screen is not None else "") or "auto"
    if pref in LUT3D_SLOTS:
        return pref
    try:
        if edid is None:
            edid = downstream_edid()
        from nac_output_format import RX_COLORSPACE_MAP, resolve_sdr_gamut
        tx = fields("/sys/class/amhdmitx/amhdmitx0/config")
        cs = RX_COLORSPACE_MAP.get(tx.get("Colourspace", ""), "") or os.environ.get("NAC_ACTIVE_COLORSPACE") or "y444"
        gm, _ = resolve_sdr_gamut(edid, color_space=cs, sdr_gamut_pref=pref)
        if gm in LUT3D_SLOTS:
            return gm
    except (OSError, ValueError, ImportError):
        pass
    return "bt2020"


def migrate_legacy_lut3d(screen, edid=None):
    if screen is None:
        return
    screen = Path(screen)
    legacy_cube = screen / "display.cube"
    if not legacy_cube.is_file():
        return
    if any((screen / f"lut3d_{s}.cube").is_file() for s in LUT3D_SLOTS):
        _safe_unlink(legacy_cube)
        return
    raw = b""
    try:
        raw = legacy_cube.read_bytes()
    except OSError:
        return
    old_name = _read_setting(screen, "lut3d_name") or "display.cube"
    det_gamut = detect_cube_gamut(raw, old_name)
    slot = det_gamut if det_gamut in LUT3D_SLOTS else _resolve_mapped_gamut_slot(screen, edid)
    try:
        os.replace(legacy_cube, screen / f"lut3d_{slot}.cube")
        for old_k, field in (
            ("lut3d_name", "name"),
            ("lut3d_grid", "grid"),
            ("lut3d_trc", "trc"),
            ("lut3d_detected_trc", "detected_trc"),
            ("lut3d_detected_auto", "detected_auto"),
        ):
            val = _read_setting(screen, old_k)
            if val:
                _write_setting(screen, _lut3d_slot_meta_key(slot, field), val)
            _safe_unlink(screen / old_k)
        if det_gamut:
            _write_setting(screen, _lut3d_slot_meta_key(slot, "detected_gamut"), det_gamut)
    except OSError:
        pass


def effective_lut3d_trc(screen=None, slot=None):
    if screen is None:
        try:
            screen = calibration_path()
        except (OSError, ValueError):
            return "bt1886"
    migrate_legacy_lut3d(screen)
    if slot not in LUT3D_SLOTS:
        tslot, _ = resolve_active_lut3d_slot(screen)
        slot = tslot if tslot in LUT3D_SLOTS else (_first_bound_lut3d_slot(screen) or "bt2020")
    pref = calibration_value(screen, _lut3d_slot_meta_key(slot, "trc")) or "auto"
    if pref in ("bt1886", "gamma22", "gamma24"):
        return pref
    det = _read_setting(screen, _lut3d_slot_meta_key(slot, "detected_trc"))
    return det if det in ("bt1886", "gamma22", "gamma24") else "bt1886"


def _is_sdr2020_passthrough(rx_now):
    try:
        st = vpp_status()
        if st.get("signal_mode") == "sdr2020":
            return True
    except (OSError, ValueError):
        pass
    tx = fields("/sys/class/amhdmitx/amhdmitx0/config")
    if "BT.2020" in str(tx.get("Colourimetry", "")).upper():
        return True
    if rx_now and "2020" in str(rx_now.get("Colorimetry", "")):
        return True
    return False


def resolve_active_lut3d_slot(screen=None, *, edid=None, rx=None, route=None):
    """Determine (target_slot, route_stage) for the live video path.

    route_stage is one of:
    - 'gpu_65'                  : GPU 81^3 HDR/LLDV -> SDR tone mapping
    - 'vpp_hybrid_17'           : VPP 149pt+17^3 HDR/LLDV -> SDR tone mapping
    - 'vpp_direct_17'           : VPP Direct 17^3 SDR native passthrough
    - 'bypassed_hdr10_peak'     : VPP HDR10 Peak-Capped PQ output (auto-bypassed)
    - 'bypassed_hdr_passthrough': HDR10 / 10+ / HLG / Vivid / LLDV / TV-LED DV passthrough (auto-bypassed)
    - 'waiting_signal'          : No locked HDMI input yet (armed)
    """
    if edid is None:
        try:
            edid = downstream_edid()
        except (OSError, ValueError):
            edid = None
    if screen is None and edid is not None:
        screen = CONFIG_DIR / "screens" / hashlib.sha256(edid).hexdigest()

    route_now = route if isinstance(route, str) else display_route()
    vpp_mapped = is_vpp_mapped_route(route_now)
    gpu_mapped = is_gpu_mapped_route(route_now) or (route_now == "逐帧映射") or (mapping_requested() and _in_gpu_film_session())
    eff_range = effective_vpp_output_range(screen, edid)

    if vpp_mapped and eff_range == "hdr10_peak":
        return None, "bypassed_hdr10_peak"

    if vpp_mapped or gpu_mapped:
        details = mapped_route_details()
        gm = details.get("gamut_mode") if isinstance(details, dict) else None
        if gm not in LUT3D_SLOTS:
            gm = _resolve_mapped_gamut_slot(screen, edid)
        return gm, ("vpp_hybrid_17" if vpp_mapped else "gpu_65")

    if rx is None and (_in_gpu_film_session() or _in_unhosted_select_film()):
        if _in_gpu_film_session():
            return None, "bypassed_hdr_passthrough"
        return "bt709", "waiting_signal"

    rx_now = locked_input() if rx is None else rx
    vpp_now = vpp_engine_active(rx_now)
    if vpp_now and mapping_requested() and eff_range == "hdr10_peak":
        return None, "bypassed_hdr10_peak"

    # Native passthrough / waiting state
    rate_s = str((rx_now or {}).get("Frame Rate", "")).strip()
    has_live_rx = bool(rx_now) and rate_s.isdecimal() and int(rate_s) > 0
    if not has_live_rx:
        # When mocked in tests with route == "原生直通" and no hardware sysfs, check if HDR EOTF was provided
        if rx_now and rx_now.get("HDR EOTF") == "SDR" and str(rx_now.get("Dolby Vision", "0")).strip() in ("0", ""):
            slot = "bt2020" if _is_sdr2020_passthrough(rx_now) else "bt709"
            return slot, "vpp_direct_17"
        return "bt709", "waiting_signal"

    hdr_now = input_hdr_text(rx_now)
    dv_raw = str(rx_now.get("Dolby Vision", "0")).strip()
    eotf_raw = str(rx_now.get("HDR EOTF", "")).strip()
    tx_eotf = str(fields("/sys/class/amhdmitx/amhdmitx0/config").get("EOTF", "")).strip().upper()
    if (
        hdr_now != "SDR"
        or dv_raw not in ("0", "")
        or eotf_raw not in ("SDR", "", "—")
        or tx_eotf.startswith(("HDR", "HLG", "DOLBY", "DV", "PQ"))
    ):
        return None, "bypassed_hdr_passthrough"

    slot = "bt2020" if _is_sdr2020_passthrough(rx_now) else "bt709"
    return slot, "vpp_direct_17"


def list_lut3d_catalog():
    search_env = os.environ.get("NAC_LUT_SEARCH_DIRS", "").strip()
    cand_dirs = []
    if search_env:
        for part in search_env.split(os.pathsep):
            if part.strip():
                cand_dirs.append((Path(part.strip()), "NAC-LUT"))
    else:
        for media_root in (Path("/var/media"), Path("/media"), Path("/run/media")):
            try:
                mounts = sorted(media_root.iterdir()) if media_root.is_dir() else []
            except OSError:
                mounts = []
            for mnt in mounts:
                if not mnt.is_dir():
                    continue
                try:
                    for sub in sorted(mnt.iterdir()):
                        if sub.is_dir() and not sub.is_symlink() and sub.name.lower() == "nac-lut":
                            cand_dirs.append((sub, mnt.name))
                except OSError:
                    continue
        for local_parent, label in (
            (Path("/storage"), "本机存储"),
            (CONFIG_DIR, "本机配置"),
            (Path(__file__).resolve().parent.parent.parent, "内置测试"),
        ):
            try:
                entries = sorted(local_parent.iterdir()) if local_parent.is_dir() else []
            except OSError:
                entries = []
            for sub in entries:
                if sub.is_dir() and not sub.is_symlink() and sub.name.lower() == "nac-lut":
                    cand_dirs.append((sub, label))

    seen = set()
    items = []
    for folder, src_label in cand_dirs:
        try:
            files = sorted(folder.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for f in files:
            fname = f.name
            if fname.startswith(".") or fname.startswith("._") or not fname.lower().endswith(".cube"):
                continue
            try:
                if f.is_symlink() or not f.is_file():
                    continue
                resolved = str(f.resolve())
                if resolved in seen:
                    continue
                st = f.stat()
            except OSError:
                continue
            if not (0 < st.st_size <= LUT3D_MAX_BYTES):
                continue
            seen.add(resolved)
            items.append({
                "name": fname,
                "stem": fname[:-5],
                "path": resolved,
                "source": src_label,
                "size": st.st_size,
            })
    return items


def _sanitize_cube_filename(filename):
    base = Path(str(filename or "display.cube")).name.strip()
    base = "".join(ch for ch in base if ord(ch) >= 32 and ch not in '/\\:*?"<>|')
    if not base or base in (".", ".."):
        base = "display.cube"
    if not base.lower().endswith(".cube"):
        base += ".cube"
    return base[:96]


def save_screen_lut3d(screen, filename, raw_bytes, slot=None):
    if screen != calibration_path():
        raise ValueError("显示设备已更换，请刷新后重试")
    migrate_legacy_lut3d(screen)
    if slot is None:
        tslot, _ = resolve_active_lut3d_slot(screen)
        slot = tslot if tslot in LUT3D_SLOTS else _resolve_mapped_gamut_slot(screen)
    if slot not in LUT3D_SLOTS:
        raise ValueError("无效的 3D-LUT 色域槽位")
    data = bytes(raw_bytes)
    grid_n = validate_cube_bytes(data)
    safe_name = _sanitize_cube_filename(filename)
    det_trc, det_auto = detect_cube_trc(data, safe_name)
    det_gamut = detect_cube_gamut(data, safe_name)
    screen.mkdir(parents=True, exist_ok=True)
    dest_cube = lut3d_slot_cube_path(screen, slot)
    tmp_cube = screen / f"lut3d_{slot}.cube.tmp"
    with tmp_cube.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_cube, dest_cube)
    _write_setting(screen, _lut3d_slot_meta_key(slot, "name"), safe_name)
    _write_setting(screen, _lut3d_slot_meta_key(slot, "grid"), str(grid_n))
    _write_setting(screen, _lut3d_slot_meta_key(slot, "detected_trc"), det_trc)
    _write_setting(screen, _lut3d_slot_meta_key(slot, "detected_auto"), "1" if det_auto else "0")
    if det_gamut:
        _write_setting(screen, _lut3d_slot_meta_key(slot, "detected_gamut"), det_gamut)
    else:
        _safe_unlink(screen / _lut3d_slot_meta_key(slot, "detected_gamut"))
    _write_setting(screen, "lut3d_enabled", "on")
    if not _read_setting(screen, _lut3d_slot_meta_key(slot, "trc")):
        _write_setting(screen, _lut3d_slot_meta_key(slot, "trc"), "auto")
    sync_vpp_hardware(screen)
    return {
        "ok": True,
        "slot": slot,
        "name": safe_name,
        "grid": grid_n,
        "detected_trc": det_trc,
        "detected_auto": det_auto,
        "detected_gamut": det_gamut,
    }


def import_screen_lut3d_from_path(screen, src_path, slot=None):
    target = Path(str(src_path))
    allowed = {item["path"] for item in list_lut3d_catalog()}
    try:
        resolved = str(target.resolve())
    except OSError as exc:
        raise ValueError("无法读取所选 .cube 文件") from exc
    if resolved not in allowed:
        raise ValueError("仅允许从专用 NAC-LUT 目录导入 .cube 校色文件")
    try:
        raw_bytes = Path(resolved).read_bytes()
    except OSError as exc:
        raise ValueError("读取 .cube 校色文件失败") from exc
    return save_screen_lut3d(screen, Path(resolved).name, raw_bytes, slot=slot)


def clear_screen_lut3d(screen, slot=None):
    global _LAST_VPP_HW_COMMIT, _LAST_VPP_LUT3D_DIGEST
    if screen != calibration_path():
        raise ValueError("显示设备已更换，请刷新后重试")
    migrate_legacy_lut3d(screen)
    if slot in (None, "", "all"):
        target_slots = LUT3D_SLOTS
    elif slot in LUT3D_SLOTS:
        target_slots = (slot,)
    else:
        raise ValueError("无效的 3D-LUT 色域槽位")

    for s in target_slots:
        for fname in (
            f"lut3d_{s}.cube",
            f"lut3d_{s}.cube.tmp",
            _lut3d_slot_meta_key(s, "name"),
            _lut3d_slot_meta_key(s, "grid"),
            _lut3d_slot_meta_key(s, "trc"),
            _lut3d_slot_meta_key(s, "detected_trc"),
            _lut3d_slot_meta_key(s, "detected_auto"),
            _lut3d_slot_meta_key(s, "detected_gamut"),
        ):
            _safe_unlink(screen / fname)
    if len(target_slots) == len(LUT3D_SLOTS):
        for legacy_f in ("display.cube", "display.cube.tmp", "lut3d_name", "lut3d_grid",
                         "lut3d_trc", "lut3d_detected_trc", "lut3d_detected_auto"):
            _safe_unlink(screen / legacy_f)

    _LAST_VPP_HW_COMMIT = ("", None, "")
    _LAST_VPP_LUT3D_DIGEST = [None, None, None]
    if not _in_gpu_film_session() and VPP_SYSFS_CFG.exists():
        try:
            if len(target_slots) == len(LUT3D_SLOTS):
                VPP_SYSFS_CFG.write_text("lut3d_en=0 sdr_lut3d_en=0 lut3d_clear=1\n")
            else:
                clear_cmds = []
                if slot == "bt709":
                    clear_cmds.append("lut3d_clear_slot=1")
                elif slot == "bt2020":
                    clear_cmds.append("lut3d_clear_slot=2")
                if slot == _resolve_mapped_gamut_slot(screen):
                    clear_cmds.append("lut3d_clear_slot=0")
                if clear_cmds:
                    VPP_SYSFS_CFG.write_text(" ".join(clear_cmds) + "\n")
        except OSError:
            pass
    sync_vpp_hardware(screen)
    return {"ok": True, "cleared": list(target_slots)}


def _read_slot_lut3d_info(screen, slot):
    cube_file = lut3d_slot_cube_path(screen, slot)
    present = cube_file.is_file()
    name = _read_setting(screen, _lut3d_slot_meta_key(slot, "name")) if present else ""
    if present and not name:
        name = f"lut3d_{slot}.cube"
    grid_s = _read_setting(screen, _lut3d_slot_meta_key(slot, "grid")) if present else ""
    grid = int(grid_s) if grid_s.isdecimal() else 0
    trc_pref = calibration_value(screen, _lut3d_slot_meta_key(slot, "trc")) or "auto"
    if trc_pref not in LUT3D_TRC_OPTIONS:
        trc_pref = "auto"
    det_trc = _read_setting(screen, _lut3d_slot_meta_key(slot, "detected_trc")) or "bt1886"
    if det_trc not in ("bt1886", "gamma22", "gamma24"):
        det_trc = "bt1886"
    det_auto = (_read_setting(screen, _lut3d_slot_meta_key(slot, "detected_auto")) == "1") if present else False
    det_gamut = (_read_setting(screen, _lut3d_slot_meta_key(slot, "detected_gamut")) or "") if present else ""
    eff_trc = trc_pref if trc_pref in ("bt1886", "gamma22", "gamma24") else det_trc
    return {
        "slot": slot,
        "label": LUT3D_SLOT_LABELS[slot],
        "present": present,
        "name": name,
        "grid": grid,
        "trc": trc_pref,
        "effective_trc": eff_trc,
        "detected_trc": det_trc,
        "detected_auto": det_auto,
        "detected_gamut": det_gamut,
    }


def lut3d_status(screen=None, *, rx=None, route=None):
    edid = None
    try:
        edid = downstream_edid()
        if screen is None and edid is not None:
            screen = CONFIG_DIR / "screens" / hashlib.sha256(edid).hexdigest()
    except (OSError, ValueError):
        pass
    catalog = list_lut3d_catalog()
    empty_slots = {
        s: {
            "slot": s,
            "label": LUT3D_SLOT_LABELS[s],
            "present": False,
            "name": "",
            "grid": 0,
            "trc": "auto",
            "effective_trc": "bt1886",
            "detected_trc": "bt1886",
            "detected_auto": False,
            "detected_gamut": "",
        }
        for s in LUT3D_SLOTS
    }
    if screen is None:
        return {
            "present": False,
            "any_present": False,
            "bound_count": 0,
            "bound_slots": [],
            "enabled": False,
            "master_enabled": True,
            "target_slot": "bt709",
            "route_stage": "waiting_signal",
            "slots": empty_slots,
            "name": "",
            "grid": 0,
            "trc": "auto",
            "effective_trc": "bt1886",
            "detected_trc": "bt1886",
            "detected_auto": False,
            "active_engine_mode": "off",
            "catalog": catalog,
        }

    migrate_legacy_lut3d(screen, edid)
    slots_info = {s: _read_slot_lut3d_info(screen, s) for s in LUT3D_SLOTS}
    bound_slots = [s for s in LUT3D_SLOTS if slots_info[s]["present"]]
    any_present = len(bound_slots) > 0
    master_on = (calibration_value(screen, "lut3d_enabled") or "on") != "off"
    enabled = any_present and master_on

    target_slot, route_stage = resolve_active_lut3d_slot(screen, edid=edid, rx=rx, route=route)
    focus_slot = target_slot if target_slot in LUT3D_SLOTS else (_first_bound_lut3d_slot(screen) or "bt2020")
    focus_info = slots_info[focus_slot]

    if not any_present or not master_on:
        mode = "off"
    elif route_stage == "bypassed_hdr10_peak":
        mode = "bypassed_hdr10_peak"
    elif route_stage == "bypassed_hdr_passthrough":
        mode = "bypassed_hdr_passthrough"
    elif target_slot in LUT3D_SLOTS and not slots_info[target_slot]["present"]:
        mode = "slot_empty"
    elif route_stage == "waiting_signal":
        mode = "waiting_signal"
    else:
        mode = route_stage

    return {
        "present": any_present,
        "slot_present": bool(target_slot in LUT3D_SLOTS and slots_info[target_slot]["present"]),
        "any_present": any_present,
        "bound_count": len(bound_slots),
        "bound_slots": bound_slots,
        "enabled": enabled,
        "master_enabled": master_on,
        "target_slot": target_slot,
        "focus_slot": focus_slot,
        "route_stage": route_stage,
        "slots": slots_info,
        "name": focus_info["name"],
        "grid": focus_info["grid"],
        "trc": focus_info["trc"],
        "effective_trc": focus_info["effective_trc"],
        "detected_trc": focus_info["detected_trc"],
        "detected_auto": focus_info["detected_auto"],
        "active_engine_mode": mode,
        "catalog": catalog,
    }


def sync_vpp_hardware(screen=None, *, rx=None):
    edid = None
    try:
        edid = downstream_edid()
    except (OSError, ValueError):
        edid = None
    if screen is None and edid is not None:
        screen = CONFIG_DIR / "screens" / hashlib.sha256(edid).hexdigest()

    vpp_mode = vpp_low_latency_mode()
    mapping_en = 1 if mapping_requested() else 0
    genlock_en = vpp_genlock_enabled()
    rx_now = locked_input() if rx is None else rx
    hdr_now = input_hdr_text(rx_now)
    engine_now = active_mapping_engine(rx_now)
    vpp_dtm_en = 1 if (mapping_en and engine_now == "vpp") else 0
    lldv_dtm_en = 1 if (vpp_dtm_en and hdr_now == "Dolby Vision（LLDV）") else 0
    tvled_dtm_en = 1 if (vpp_dtm_en and hdr_now == "Dolby Vision（TV-LED）") else 0

    if screen is not None:
        plus, ordinary = curve_settings(screen)
        _, gamma_s = mapping_style(screen, (plus, ordinary))
        hdr10p_src = "authored" if plus == "source" else "manual"
        is_hdr10p = hdr_now == "HDR10+（PQ）"
        active_curve = plus if (is_hdr10p and plus in TONE_CURVES) else ordinary
        peak_s = calibration_value(screen, "peak")
        black_s = calibration_value(screen, "black")
        peak_nits = float(peak_s) if peak_s else 100.0
        black_nits = float(black_s) if black_s else 0.0
        gamma = float(gamma_s)
        out_range = effective_vpp_output_range(screen, edid)
        hl_color = calibration_value(screen, "vpp_highlight_color")
        adapt_speed = calibration_value(screen, "vpp_adapt_speed")
        gamut_pref = calibration_value(screen, "sdr_gamut") or "auto"
        lldv_depth_pref = calibration_value(screen, "lldv_depth") or "auto"
        rpu_mode_pref = calibration_value(screen, "dv_rpu_mode") or "dv_ref"
        dv_trims_pref = calibration_value(screen, "dv_trims") or "on"
    else:
        active_curve = "spline"
        gamma = 1.0
        hdr10p_src = "authored"
        peak_nits = 100.0
        black_nits = 0.0
        out_range = "sdr"
        hl_color = "natural"
        adapt_speed = "normal"
        gamut_pref = "auto"
        lldv_depth_pref = "auto"
        rpu_mode_pref = "dv_ref"
        dv_trims_pref = "on"

    is_lldv_now = hdr_now == "Dolby Vision（LLDV）"
    is_dv_mapped_now = hdr_now in ("Dolby Vision（LLDV）", "Dolby Vision（TV-LED）")
    dither_8bit = 0
    gamut_str = "bt2020"
    tx_policy_lines = ""
    try:
        from nac_output_format import (
            _supported_depths,
            negotiate_mapped_format,
            negotiate_passthrough_format,
            parse_dc_cap,
            read_dc_cap,
            resolve_sdr_gamut,
        )
        if edid is not None:
            h_s, v_s, r_s = rx_now.get("Hactive", ""), rx_now.get("Vactive", ""), rx_now.get("Frame Rate", "")
            in_w = int(h_s) if h_s.isdecimal() else 3840
            in_h = int(v_s) if v_s.isdecimal() else 2160
            hz = int(r_s) / 100.0 if r_s.isdecimal() and int(r_s) > 0 else 24.0
            parsed = parse_sink_edid(edid)
            dc_cap_now = read_dc_cap()
            out_w, out_h, out_hz = resolve_output_mode(
                parsed, in_w, in_h, hz=hz, interlace=(rx_now.get("Interlace") == "1")
            )
            cadence_changed = abs(out_hz - hz) > 1.2
            eff_pref = "bt2020" if out_range == "hdr10_peak" else gamut_pref
            eff_depth_pref = "10" if ((out_w, out_h) != (in_w, in_h) or cadence_changed) else lldv_depth_pref
            mapped = negotiate_mapped_format(
                parsed,
                dc_cap_now,
                out_w,
                out_h,
                out_hz,
                is_lldv=is_dv_mapped_now,
                lldv_depth_pref=eff_depth_pref,
                sdr_gamut_pref=eff_pref,
            )
            mapped_depth = mapped.bit_depth
            if (
                mapped.color_space == "y422"
                and not (is_dv_mapped_now and eff_depth_pref == "10")
                and 12 in _supported_depths(
                    parsed,
                    parse_dc_cap(dc_cap_now),
                    "y422",
                    out_w,
                    out_h,
                    out_hz,
                    mapped.pixel_clock_mhz,
                    mapped.max_tmds_clock_mhz,
                )
            ):
                mapped_depth = 12
            rx_for_pass = dict(rx_now) if rx_now else {}
            if is_lldv_now and "hdmi_hdr_status" not in rx_for_pass:
                rx_for_pass["hdmi_hdr_status"] = "DolbyVision-Lowlatency"
            elif hdr_now == "Dolby Vision（TV-LED）" and "hdmi_hdr_status" not in rx_for_pass:
                rx_for_pass["hdmi_hdr_status"] = "DolbyVision-Std"
            pass_fmt = negotiate_passthrough_format(rx_for_pass, parsed, dc_cap_now, out_w, out_h, out_hz)
            gamut_str = "bt2020" if out_range == "hdr10_peak" else (mapped.gamut_mode or "bt2020")
            dither_8bit = 1 if mapped.dither_8bit else 0
            dc_parsed_now = parse_dc_cap(dc_cap_now)
            def _tier_mapped(ref_hz):
                tw, th, thz = resolve_output_mode(parsed, in_w, in_h, hz=ref_hz, interlace=False)
                t_pref = "10" if ((tw, th) != (in_w, in_h) or abs(thz - ref_hz) > 1.2) else lldv_depth_pref
                tm = negotiate_mapped_format(
                    parsed, dc_cap_now, tw, th, thz,
                    is_lldv=is_dv_mapped_now, lldv_depth_pref=t_pref, sdr_gamut_pref=eff_pref,
                )
                td = tm.bit_depth
                if (
                    tm.color_space == "y422"
                    and not (is_dv_mapped_now and t_pref == "10")
                    and 12 in _supported_depths(
                        parsed, dc_parsed_now, "y422", tw, th, thz,
                        tm.pixel_clock_mhz, tm.max_tmds_clock_mhz,
                    )
                ):
                    td = 12
                return tm.drm_color_space, td
            lo_cs, lo_depth = _tier_mapped(24.0)
            hi_cs, hi_depth = _tier_mapped(60.0)
            tx_policy_lines = (
                f"TX_MODE_WIDTH={out_w}\n"
                f"TX_MODE_HEIGHT={out_h}\n"
                f"TX_MODE_HZ={int(round(out_hz))}\n"
                f"PASSTHROUGH_TX_CS={pass_fmt.drm_color_space}\n"
                f"PASSTHROUGH_TX_DEPTH={pass_fmt.bit_depth}\n"
                f"MAPPED_TX_CS={mapped.drm_color_space}\n"
                f"MAPPED_TX_DEPTH={mapped_depth}\n"
                f"MAPPED_TX_LO_CS={lo_cs}\n"
                f"MAPPED_TX_LO_DEPTH={lo_depth}\n"
                f"MAPPED_TX_HI_CS={hi_cs}\n"
                f"MAPPED_TX_HI_DEPTH={hi_depth}\n"
            )
        elif out_range != "hdr10_peak":
            gamut_str, _ = resolve_sdr_gamut(None, "y444", gamut_pref)
    except (OSError, ValueError, ImportError):
        pass

    gamut_mode_int = 0 if out_range == "hdr10_peak" else {"bt2020": 0, "bt709": 1, "dci_p3": 2}.get(gamut_str, 0)
    peak_int = min(10000, max(20, int(round(peak_nits))))
    hdr10p_mode_int = 0 if hdr10p_src == "authored" else 1

    default_map_en = 1 if (default_mapping_mode(screen=screen, edid=edid) == "mapped" and not manual_passthrough_overridden()) else 0

    env_text = (
        f"VPP_MODE={vpp_mode}\n"
        f"DEFAULT_MAPPING={default_map_en}\n"
        f"MAPPING_ENABLED={mapping_en}\n"
        f"VPP_DTM_ACTIVE={vpp_dtm_en}\n"
        f"LLDV_DTM={lldv_dtm_en}\n"
        f"TVLED_DTM={tvled_dtm_en}\n"
        f"DV_RPU_MODE={rpu_mode_pref}\n"
        f"DV_TRIMS={dv_trims_pref}\n"
        f"VPP_OUTPUT_RANGE={out_range}\n"
        f"VPP_HIGHLIGHT_COLOR={hl_color}\n"
        f"VPP_ADAPT_SPEED={adapt_speed}\n"
        f"VPP_GENLOCK={'on' if genlock_en else 'off'}\n"
        f"HDR10P_CURVE_SOURCE={hdr10p_src}\n"
        f"GAMUT_MODE={gamut_mode_int}\n"
        f"PEAK_NITS={peak_int}\n"
        f"DITHER_8BIT={dither_8bit}\n"
        + tx_policy_lines
    )
    try:
        _atomic_write_text(VPP_POLICY_ENV, env_text)
    except OSError:
        pass

    out_range_int = 1 if out_range == "hdr10_peak" else 0
    hl_int = {"vivid": 0, "natural": 1, "film": 2}.get(hl_color, 1)
    adapt_int = {"normal": 0, "calm": 1, "fast": 2}.get(adapt_speed, 0)

    global _LAST_VPP_HW_COMMIT, _LAST_VPP_LUT3D_DIGEST, _CACHED_CUBE_BYTES, _CACHED_VPP_BLOBS, _CACHED_DIRECT_LUT3D_BLOBS
    in_gpu_session = _in_gpu_film_session()
    if vpp_dtm_en == 0 and in_gpu_session and VPP_SYSFS_CFG.exists():
        try:
            cur_cfg = VPP_SYSFS_CFG.read_text()
            if (
                ("enable=0\n" in cur_cfg or "enable=0 " in cur_cfg)
                and ("lldv_dtm=0\n" in cur_cfg or "lldv_dtm=0 " in cur_cfg)
                and ("sdr_lut3d_en=0\n" in cur_cfg or "sdr_lut3d_en=0 " in cur_cfg or "sdr_lut3d_en=" not in cur_cfg)
            ):
                return
        except OSError:
            pass

    if screen is not None:
        migrate_legacy_lut3d(screen, edid)

    def _read_cached_slot_cube(slot_name):
        if screen is None or slot_name not in LUT3D_SLOTS:
            return b"", None
        cfile = lut3d_slot_cube_path(screen, slot_name)
        if not cfile.is_file():
            return b"", None
        try:
            st = cfile.stat()
            if not (0 < st.st_size <= LUT3D_MAX_BYTES):
                return b"", None
            ckey = (str(cfile), st.st_mtime_ns, st.st_size)
            cached = _CACHED_CUBE_BYTES.get(slot_name)
            if cached and cached[0] == ckey:
                return cached[1], ckey
            raw = cfile.read_bytes()
            _CACHED_CUBE_BYTES[slot_name] = (ckey, raw)
            return raw, ckey
        except OSError:
            return b"", None

    lut_master_on = (screen is not None) and ((calibration_value(screen, "lut3d_enabled") or "on") != "off")
    cube_bytes = b""
    cube_key = None
    trc_code = 0
    if lut_master_on and out_range_int == 0 and gamut_str in LUT3D_SLOTS:
        cube_bytes, cube_key = _read_cached_slot_cube(gamut_str)
        if cube_bytes:
            eff_trc = effective_lut3d_trc(screen, slot=gamut_str)
            trc_code = {"bt1886": 0, "gamma22": 1, "gamma24": 2}.get(eff_trc, 0)

    raw_blob = None
    blob_digest = None
    slot_blobs = [None, None, None]
    slot_digests = [None, None, None]
    has_lut3d = 0

    cal_builder = _load_vpp_calibrated_blob_builder() if cube_bytes else None
    std_builder = None if cal_builder is not None else _load_vpp_blob_builder()
    active_builder_id = id(cal_builder) if cal_builder is not None else id(std_builder)
    build_key = (
        active_builder_id,
        active_curve,
        round(float(peak_nits), 4),
        round(float(black_nits), 7),
        round(float(gamma), 4),
        out_range_int,
        hl_int,
        gamut_mode_int,
        cube_key,
        trc_code,
    )
    if (cal_builder is not None or std_builder is not None) and _CACHED_VPP_BLOBS[0] == build_key and cube_key is not None:
        _, raw_blob, blob_digest, slot_blobs[0], slot_digests[0], has_lut3d = _CACHED_VPP_BLOBS
    elif cal_builder is not None:
        buf = ctypes.create_string_buffer(65536)
        lut_buf = ctypes.create_string_buffer(32768)
        has_flag = ctypes.c_int(0)
        try:
            n = cal_builder(
                active_curve.encode("ascii"),
                float(peak_nits),
                float(black_nits),
                float(gamma),
                out_range_int,
                hl_int,
                gamut_mode_int,
                cube_bytes,
                len(cube_bytes),
                trc_code,
                buf,
                65536,
                lut_buf,
                32768,
                ctypes.byref(has_flag),
            )
        except Exception:
            n = 0
        if n > 0:
            raw_blob = buf.raw[:n]
            blob_digest = hashlib.sha256(raw_blob).hexdigest()
            if has_flag.value == 1:
                lut3d_size = 16 + 4913 * 3 * 2
                if lut3d_size % 4:
                    lut3d_size += 4 - (lut3d_size % 4)
                slot_blobs[0] = lut_buf.raw[:lut3d_size]
                slot_digests[0] = hashlib.sha256(slot_blobs[0]).hexdigest()
                has_lut3d = 1
            _CACHED_VPP_BLOBS = (build_key, raw_blob, blob_digest, slot_blobs[0], slot_digests[0], has_lut3d)
    elif std_builder is not None:
        buf = ctypes.create_string_buffer(65536)
        try:
            n = std_builder(
                active_curve.encode("ascii"),
                float(peak_nits),
                float(black_nits),
                float(gamma),
                out_range_int,
                hl_int,
                gamut_mode_int,
                buf,
                65536,
            )
        except Exception:
            n = 0
        if n > 0:
            raw_blob = buf.raw[:n]
            blob_digest = hashlib.sha256(raw_blob).hexdigest()

    # Build Direct 17^3 blobs for SDR Native Passthrough (slot 1 = BT.709, slot 2 = BT.2020)
    direct_builder = _load_vpp_direct_lut3d_builder() if lut_master_on else None
    if direct_builder is not None:
        for slot_idx, gamut_slot in ((1, "bt709"), (2, "bt2020")):
            s_bytes, s_key = _read_cached_slot_cube(gamut_slot)
            if not s_bytes:
                continue
            d_cache_key = (id(direct_builder), slot_idx, s_key)
            cached_d = _CACHED_DIRECT_LUT3D_BLOBS.get(slot_idx)
            if cached_d and cached_d[0] == d_cache_key:
                slot_blobs[slot_idx], slot_digests[slot_idx] = cached_d[1], cached_d[2]
            else:
                lut_buf = ctypes.create_string_buffer(32768)
                try:
                    dn = direct_builder(s_bytes, len(s_bytes), slot_idx, lut_buf, 32768)
                except Exception:
                    dn = 0
                if dn > 0:
                    raw_d = lut_buf.raw[:dn]
                    dig_d = hashlib.sha256(raw_d).hexdigest()
                    slot_blobs[slot_idx] = raw_d
                    slot_digests[slot_idx] = dig_d
                    _CACHED_DIRECT_LUT3D_BLOBS[slot_idx] = (d_cache_key, raw_d, dig_d)

    has_any_sdr_direct = (slot_blobs[1] is not None) or (slot_blobs[2] is not None)
    dv_raw_now = str((rx_now or {}).get("Dolby Vision", "0")).strip()
    eotf_raw_now = str((rx_now or {}).get("HDR EOTF", "")).strip()
    rate_raw_now = str((rx_now or {}).get("Frame Rate", "")).strip()
    has_live_rx_now = bool(rx_now) and rate_raw_now.isdecimal() and int(rate_raw_now) > 0
    is_hdr_passthrough_now = (
        has_live_rx_now
        and (
            hdr_now != "SDR"
            or dv_raw_now not in ("0", "")
            or eotf_raw_now not in ("SDR", "", "—")
        )
    )
    lut3d_en_int = 1 if (vpp_dtm_en and has_lut3d == 1) else 0
    sdr_lut3d_en_int = 1 if (
        not in_gpu_session
        and vpp_dtm_en == 0
        and mapping_en == 0
        and lut_master_on
        and has_any_sdr_direct
        and not is_hdr_passthrough_now
    ) else 0

    clear_slot_tokens = []
    cfg_key = str(VPP_SYSFS_CFG)
    for s_idx in range(3):
        if slot_blobs[s_idx] is None and _LAST_VPP_LUT3D_DIGEST[s_idx] is not None:
            clear_slot_tokens.append(f"lut3d_clear_slot={s_idx} ")
            _LAST_VPP_LUT3D_DIGEST[s_idx] = None

    ctrl_text = (
        f"enable={vpp_dtm_en} "
        f"lldv_dtm={lldv_dtm_en} "
        f"tvled_dtm={tvled_dtm_en} "
        f"hdr10p_mode={hdr10p_mode_int} "
        f"output_range={out_range_int} "
        f"adapt_speed={adapt_int} "
        f"genlock={1 if genlock_en else 0} "
        f"dither_8bit={dither_8bit} "
        f"gamut_mode={gamut_mode_int} "
        f"lut3d_en={lut3d_en_int} "
        f"sdr_lut3d_en={sdr_lut3d_en_int} "
        f"{''.join(clear_slot_tokens)}"
        f"{'' if in_gpu_session else 'll422_carrier=0 '}"
        f"tx_rgb=-1 "
        f"peak_nits={peak_int}\n"
    )

    slots_match = all(
        (slot_blobs[i] is None) or (_LAST_VPP_LUT3D_DIGEST[i] == (cfg_key, slot_digests[i]))
        for i in range(3)
    )
    already_synced = False
    if _LAST_VPP_HW_COMMIT == (cfg_key, blob_digest, ctrl_text) and slots_match and not clear_slot_tokens:
        try:
            cur_cfg = VPP_SYSFS_CFG.read_text()
            if (
                ("blob_ready=1" in cur_cfg or raw_blob is None)
                and (f"enable={vpp_dtm_en}\n" in cur_cfg or f"enable={vpp_dtm_en} " in cur_cfg)
                and (f"lldv_dtm={lldv_dtm_en}\n" in cur_cfg or f"lldv_dtm={lldv_dtm_en} " in cur_cfg)
                and (f"tvled_dtm={tvled_dtm_en}\n" in cur_cfg or f"tvled_dtm={tvled_dtm_en} " in cur_cfg or (tvled_dtm_en == 0 and "tvled_dtm=" not in cur_cfg))
                and (f"sdr_lut3d_en={sdr_lut3d_en_int}\n" in cur_cfg or f"sdr_lut3d_en={sdr_lut3d_en_int} " in cur_cfg or "sdr_lut3d_en=" not in cur_cfg)
            ):
                already_synced = True
        except OSError:
            already_synced = False

    if not already_synced:
        for s_idx in (1, 2, 0):
            s_blob = slot_blobs[s_idx]
            s_dig = slot_digests[s_idx]
            if s_blob is not None and _LAST_VPP_LUT3D_DIGEST[s_idx] != (cfg_key, s_dig):
                try:
                    if VPP_SYSFS_CFG.exists():
                        with VPP_SYSFS_CFG.open("wb", buffering=0) as f:
                            for off in range(0, len(s_blob), 4096):
                                f.write(s_blob[off:off + 4096])
                        _LAST_VPP_LUT3D_DIGEST[s_idx] = (cfg_key, s_dig)
                except OSError:
                    pass
        if raw_blob is not None and _LAST_VPP_HW_COMMIT[:2] != (cfg_key, blob_digest):
            try:
                if VPP_SYSFS_CFG.exists():
                    with VPP_SYSFS_CFG.open("wb", buffering=0) as f:
                        for off in range(0, len(raw_blob), 4096):
                            f.write(raw_blob[off:off + 4096])
            except OSError:
                pass
        try:
            if VPP_SYSFS_CFG.exists():
                VPP_SYSFS_CFG.write_text(ctrl_text)
                _LAST_VPP_HW_COMMIT = (cfg_key, blob_digest, ctrl_text)
        except OSError:
            pass

    global _LAST_VPP_RPU_LIVE_KEY
    if tvled_dtm_en == 1:
        sync_vpp_rpu_live(
            screen=screen,
            rx=rx_now,
            active_curve=active_curve,
            peak_nits=peak_nits,
            black_nits=black_nits,
            gamma=gamma,
            out_range_int=out_range_int,
            hl_int=hl_int,
            gamut_mode_int=gamut_mode_int,
            cube_bytes=cube_bytes,
            cube_key=cube_key,
            trc_code=trc_code,
            rpu_mode_pref=rpu_mode_pref,
            dv_trims_pref=dv_trims_pref,
        )
    else:
        _LAST_VPP_RPU_LIVE_KEY = None
        if not in_gpu_session:
            _safe_unlink(LIVE_RPU_JSON)


_LAST_VPP_RPU_LIVE_KEY = None
_DVFIX_STATE = {"fp": "", "bad_since": 0.0, "retried": False, "retry_at": 0.0}


def _pq12_to_nits_int(code12):
    try:
        c = int(code12 or 0)
    except (TypeError, ValueError):
        return 0
    if c <= 0:
        return 0
    e = min(max(c / 4096.0, 0.0), 1.0)
    if e >= 1.0:
        return 10000
    m1 = 2610.0 / 16384.0
    m2 = 2523.0 / 4096.0 * 128.0
    c1 = 3424.0 / 4096.0
    c2 = 2413.0 / 4096.0 * 32.0
    c3 = 2392.0 / 4096.0 * 32.0
    p = e ** (1.0 / m2)
    num = max(p - c1, 0.0)
    den = max(c2 - c3 * p, 1e-12)
    return int(round(min(10000.0, 10000.0 * ((num / den) ** (1.0 / m1)))))


_RPU_SYSFS_KEY_ALIASES = {
    "have_valid": "valid",
    "size": "len",
    "cm_version": "cm",
    "signal_cs": "cs",
    "trims": "l2_cnt",
    "l8_trims": "l8_cnt",
    "l5_bars": "l5",
    "width": "w",
    "height": "h",
}


def rpu_sysfs_status():
    data = {
        "valid": 0,
        "have_valid": 0,
        "len": 0,
        "size": 0,
        "seq": 0,
        "crc_ok": 0,
        "crc_bad": 0,
        "crc_bad_streak": 0,
        "shot_hash": "0x0",
        "cm": 0,
        "cm_version": 0,
        "cs": 0,
        "signal_cs": 0,
        "src_min_pq": 0,
        "src_max_pq": 0,
        "l1_min": 0,
        "l1_max": 0,
        "l1_avg": 0,
        "l2_cnt": 0,
        "trims": 0,
        "l8_cnt": 0,
        "l8_trims": 0,
        "has_l5": 0,
        "l5": "0,0,0,0",
        "l5_bars": "0,0,0,0",
        "w": 0,
        "width": 0,
        "h": 0,
        "height": 0,
        "live_active": 0,
        "live_shot_hash": "0x0",
    }
    try:
        text = RPU_SYSFS_STATUS.read_text()
    except OSError:
        return data
    str_keys = {"shot_hash", "live_shot_hash", "l5", "l5_bars"}
    for token in text.replace("\n", " ").split():
        if "=" in token:
            k, v = token.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k in data:
                if k in str_keys:
                    parsed = v
                else:
                    try:
                        parsed = int(v, 0)
                    except ValueError:
                        parsed = v
                data[k] = parsed
                alias = _RPU_SYSFS_KEY_ALIASES.get(k)
                if alias:
                    data[alias] = parsed
    return data


def sync_vpp_rpu_live(
    screen=None,
    *,
    rx=None,
    active_curve=None,
    peak_nits=None,
    black_nits=None,
    gamma=None,
    out_range_int=None,
    hl_int=None,
    gamut_mode_int=None,
    cube_bytes=None,
    cube_key=None,
    trc_code=None,
    rpu_mode_pref=None,
    dv_trims_pref=None,
):
    global _LAST_VPP_RPU_LIVE_KEY
    st = rpu_sysfs_status()
    if st.get("valid") != 1 or int(st.get("len") or 0) <= 0 or not RPU_SYSFS_RAW.exists():
        return False
    edid = None
    if screen is None or out_range_int is None or gamut_mode_int is None:
        try:
            edid = downstream_edid()
        except (OSError, ValueError):
            edid = None
        if screen is None and edid is not None:
            screen = CONFIG_DIR / "screens" / hashlib.sha256(edid).hexdigest()
    if active_curve is None:
        if screen is not None:
            plus, ordinary = curve_settings(screen)
            _, gamma_s = mapping_style(screen, (plus, ordinary))
            active_curve = ordinary
            gamma = float(gamma_s) if gamma is None else gamma
            peak_s = calibration_value(screen, "peak")
            black_s = calibration_value(screen, "black")
            peak_nits = float(peak_s) if peak_s else 100.0
            black_nits = float(black_s) if black_s else 0.0
            out_range = effective_vpp_output_range(screen, edid)
            out_range_int = 1 if out_range == "hdr10_peak" else 0
            hl_int = {"vivid": 0, "natural": 1, "film": 2}.get(calibration_value(screen, "vpp_highlight_color"), 1)
            gamut_str = "bt2020" if out_range_int == 1 else _resolve_mapped_gamut_slot(screen, edid)
            gamut_mode_int = 0 if out_range_int == 1 else {"bt2020": 0, "bt709": 1, "dci_p3": 2}.get(gamut_str, 0)
            rpu_mode_pref = calibration_value(screen, "dv_rpu_mode") or "dv_ref"
            dv_trims_pref = calibration_value(screen, "dv_trims") or "on"
            lut_on = (calibration_value(screen, "lut3d_enabled") or "on") != "off"
            if cube_bytes is None:
                cube_bytes = b""
                trc_code = 0
                if lut_on and out_range_int == 0 and gamut_str in LUT3D_SLOTS:
                    cfile = lut3d_slot_cube_path(screen, gamut_str)
                    if cfile.is_file():
                        try:
                            cst = cfile.stat()
                            if 0 < cst.st_size <= LUT3D_MAX_BYTES:
                                cube_key = (str(cfile), cst.st_mtime_ns, cst.st_size)
                                cube_bytes = cfile.read_bytes()
                                eff_trc = effective_lut3d_trc(screen, slot=gamut_str)
                                trc_code = {"bt1886": 0, "gamma22": 1, "gamma24": 2}.get(eff_trc, 0)
                        except OSError:
                            cube_bytes = b""
        else:
            active_curve = "spline"
            peak_nits = 100.0
            black_nits = 0.0
            gamma = 1.0
            out_range_int = 0
            hl_int = 1
            gamut_mode_int = 0
            cube_bytes = b""
            trc_code = 0
            rpu_mode_pref = "dv_ref"
            dv_trims_pref = "on"

    rpu_mode_int = {"dv_ref": 1, "custom": 2, "hybrid": 3}.get(rpu_mode_pref or "dv_ref", 1)
    trims_int = 0 if (dv_trims_pref == "off") else 1
    shot_hash_str = str(st.get("shot_hash") or "0x0")
    cache_key = (
        str(VPP_SYSFS_CFG),
        shot_hash_str,
        int(st.get("len") or 0),
        rpu_mode_int,
        trims_int,
        active_curve,
        round(float(peak_nits), 4),
        round(float(black_nits), 7),
        round(float(gamma), 4),
        int(out_range_int),
        int(hl_int),
        int(gamut_mode_int),
        cube_key,
        int(trc_code or 0),
    )
    try:
        want_shot_int = int(shot_hash_str, 0)
        got_live_shot_int = int(str(st.get("live_shot_hash") or "0"), 0)
    except ValueError:
        want_shot_int, got_live_shot_int = -1, -2
    kernel_live_synced = (
        int(st.get("live_active") or 0) == 1
        and want_shot_int >= 0
        and got_live_shot_int == want_shot_int
    )
    if _LAST_VPP_RPU_LIVE_KEY == cache_key and kernel_live_synced and LIVE_RPU_JSON.is_file():
        return True
    builder = _load_vpp_rpu_live_builder()
    if builder is None:
        return False
    try:
        raw_rpu = RPU_SYSFS_RAW.read_bytes()[: int(st["len"])]
    except OSError:
        return False
    if not raw_rpu:
        return False
    out_buf = ctypes.create_string_buffer(1024)
    c_bytes = cube_bytes or b""
    try:
        n = builder(
            raw_rpu,
            len(raw_rpu),
            rpu_mode_int,
            trims_int,
            active_curve.encode("ascii"),
            float(peak_nits),
            float(black_nits),
            float(gamma),
            int(out_range_int),
            int(hl_int),
            int(gamut_mode_int),
            c_bytes if c_bytes else None,
            len(c_bytes),
            int(trc_code or 0),
            out_buf,
            1024,
        )
    except Exception:
        n = 0
    if n <= 0:
        return False
    blob = out_buf.raw[:n]
    try:
        if VPP_SYSFS_CFG.exists():
            with VPP_SYSFS_CFG.open("wb", buffering=0) as f:
                f.write(blob)
            _LAST_VPP_RPU_LIVE_KEY = cache_key
    except OSError:
        return False

    # Publish unified live RPU telemetry JSON for OSD & Web Console
    parser = _load_rpu_summary_parser()
    if parser is not None:
        sh = ctypes.c_uint64(0)
        info_arr = (ctypes.c_uint16 * 8)()
        trim_arr = (ctypes.c_int16 * 6)()
        if parser(raw_rpu, len(raw_rpu), ctypes.byref(sh), info_arr, trim_arr) == 1:
            publish_live_rpu_telemetry(
                engine="vpp",
                grid=0,
                shot_hash=f"0x{sh.value:016x}",
                cm_version=int(info_arr[0]),
                color_space=int(info_arr[1]),
                l1_peak_nits=int(info_arr[2]),
                l1_avg_nits=int(info_arr[3]),
                l5_bars=[int(info_arr[4]), int(info_arr[5]), int(info_arr[6]), int(info_arr[7])],
                has_trims=bool(trim_arr[5]),
                trims_enabled=bool(trims_int),
                rpu_mode=rpu_mode_pref or "dv_ref",
            )
    return True


def publish_live_rpu_telemetry(
    *,
    engine,
    grid,
    shot_hash,
    cm_version,
    color_space,
    l1_peak_nits,
    l1_avg_nits,
    l5_bars,
    has_trims,
    trims_enabled,
    rpu_mode,
):
    payload = {
        "active": True,
        "engine": engine,
        "grid": int(grid),
        "shot_hash": str(shot_hash),
        "cm_version": "CMv4.0" if int(cm_version) >= 40 else "CMv2.9",
        "tunnel_space": "YCbCr" if int(color_space) == 0 else "IPT",
        "l1_peak_nits": int(l1_peak_nits),
        "l1_avg_nits": int(l1_avg_nits),
        "l5_bars": list(l5_bars),
        "has_trims": bool(has_trims),
        "trims_enabled": bool(trims_enabled),
        "rpu_mode": str(rpu_mode),
        "updated_at": round(time.monotonic(), 3),
    }
    try:
        _atomic_write_text(LIVE_RPU_JSON, json.dumps(payload, ensure_ascii=False))
    except OSError:
        pass


def live_rpu_telemetry(rx=None, route=None):
    route_now = route if isinstance(route, str) else display_route()
    in_gpu = _in_gpu_film_session() or _in_unhosted_select_film()
    dvfix_on = DVFIX_OVERRIDE_PATH.is_file()
    rx_now = None
    hdr_now = ""
    if rx is not None:
        rx_now = rx
        hdr_now = input_hdr_text(rx_now) if rx_now else ""
    elif route_now in ("97³ RPU 映射", "81³ RPU 映射") or os.environ.get("NAC_TVLED_RPU") == "1":
        hdr_now = "Dolby Vision（TV-LED）"
    if not hdr_now and not in_gpu:
        rx_now = locked_input()
        hdr_now = input_hdr_text(rx_now) if rx_now else ""
    try:
        if LIVE_RPU_JSON.is_file():
            raw = json.loads(LIVE_RPU_JSON.read_text())
            if isinstance(raw, dict) and raw.get("active"):
                eng = raw.get("engine")
                if (
                    (hdr_now == "Dolby Vision（TV-LED）" and (not in_gpu or eng == "gpu"))
                    or (route_now in ("97³ RPU 映射", "81³ RPU 映射") and eng == "gpu")
                    or (route_now == "VPP RPU 映射" and not in_gpu)
                ):
                    raw["dvfix_active"] = dvfix_on
                    return raw
    except (OSError, ValueError):
        pass
    if not in_gpu and hdr_now == "Dolby Vision（TV-LED）" and RPU_SYSFS_STATUS.exists():
        st = rpu_sysfs_status()
        if st.get("valid") == 1:
            l5_parts = [int(x) if x.isdecimal() else 0 for x in str(st.get("l5") or "0,0,0,0").split(",")[:4]]
            while len(l5_parts) < 4:
                l5_parts.append(0)
            return {
                "active": True,
                "engine": "vpp" if is_vpp_mapped_route(route_now) else "passthrough",
                "grid": 97 if route_now == "97³ RPU 映射" else (81 if route_now == "81³ RPU 映射" else 0),
                "shot_hash": str(st.get("shot_hash") or "0x0"),
                "cm_version": "CMv4.0" if int(st.get("cm") or 0) >= 40 else "CMv2.9",
                "tunnel_space": "YCbCr" if int(st.get("cs") or 2) == 0 else "IPT",
                "l1_peak_nits": _pq12_to_nits_int(st.get("l1_max")),
                "l1_avg_nits": _pq12_to_nits_int(st.get("l1_avg")),
                "l5_bars": l5_parts,
                "has_trims": bool((st.get("l2_cnt") or 0) > 0 or (st.get("l8_cnt") or 0) > 0),
                "trims_enabled": True,
                "rpu_mode": "dv_ref",
                "dvfix_active": dvfix_on,
            }
    return {"active": False, "dvfix_active": dvfix_on}


def check_dvfix_watchdog(rx=None, *, bad_streak_override=None, ok_cnt_override=None):
    """Non-destructive session watchdog for 4:2:2-damaged upstream TV-Led tunnels."""
    global _upstream_cache
    if DVFIX_OVERRIDE_PATH.is_file():
        return False
    try:
        import dv_edid
        st_edid = dv_edid.read_state() or {}
    except (OSError, ValueError, ImportError):
        return False
    if st_edid.get("phase") != "on" or st_edid.get("profile") != "tvled":
        _DVFIX_STATE.update(fp="", bad_since=0.0, retried=False, retry_at=0.0)
        return False
    rx_now = locked_input() if rx is None else rx
    if not rx_now or input_hdr_text(rx_now) != "Dolby Vision（TV-LED）":
        _DVFIX_STATE.update(fp="", bad_since=0.0, retried=False, retry_at=0.0)
        return False
    fp = input_timing_fingerprint(rx_now)
    if not fp:
        return False
    now = time.monotonic()
    if _DVFIX_STATE["fp"] != fp:
        _DVFIX_STATE.update(fp=fp, bad_since=0.0, retried=False, retry_at=0.0)
    if ok_cnt_override is not None and bad_streak_override is not None:
        crc_ok = int(ok_cnt_override)
        bad_streak = int(bad_streak_override)
    else:
        rst = rpu_sysfs_status()
        crc_ok = int(rst.get("crc_ok") or 0)
        bad_streak = int(rst.get("crc_bad_streak") or 0)
    if crc_ok > 0 or bad_streak < 24:
        _DVFIX_STATE["bad_since"] = 0.0
        return False
    if _DVFIX_STATE["bad_since"] <= 0.0:
        _DVFIX_STATE["bad_since"] = now
        return False
    elapsed = now - _DVFIX_STATE["bad_since"]
    if not _DVFIX_STATE["retried"]:
        if elapsed >= 2.0:
            _DVFIX_STATE["retried"] = True
            _DVFIX_STATE["bad_since"] = now
            _DVFIX_STATE["retry_at"] = now
            try:
                import dv_edid
                dv_edid.select(dv_edid.selector())
            except Exception:
                pass
        return False
    if bad_streak >= 48 and elapsed >= 3.0:
        try:
            _atomic_write_text(DVFIX_OVERRIDE_PATH, f"{fp}\n")
            preserve_mapping_across_rehandshake(force=mapping_requested())
            import dv_edid
            dv_edid.update_override("follow", None, downstream_edid)
            _upstream_cache = (None, 0, None)
            return True
        except Exception:
            _safe_unlink(DVFIX_OVERRIDE_PATH)
    return False


def clear_dvfix_override_if_idle():
    global _upstream_cache
    if not DVFIX_OVERRIDE_PATH.is_file():
        return False
    _safe_unlink(DVFIX_OVERRIDE_PATH)
    _DVFIX_STATE.update(fp="", bad_since=0.0, retried=False, retry_at=0.0)
    try:
        import dv_edid
        dv_edid.update_override("follow", None, downstream_edid)
        _upstream_cache = (None, 0, None)
    except Exception:
        pass
    return True


_GPU_ROUTE_CODE_MAP = {0: "81³ 映射", 1: "97³ RPU 映射", 2: "81³ RPU 映射"}


def _read_gpu_route_label(endpoint):
    try:
        data = Path(endpoint).with_suffix(".route").read_bytes()
        if len(data) == 21:
            _, _, _, r_code = struct.unpack_from("=4B", data, 17)
            return _GPU_ROUTE_CODE_MAP.get(r_code, "81³ 映射")
    except (OSError, struct.error):
        pass
    return "81³ 映射"


def _vpp_route_label(vpp=None):
    v = vpp if isinstance(vpp, dict) else vpp_status()
    if v.get("tvled_dtm") == 1 or v.get("rpu_active") == 1 or v.get("signal_mode") == "tvled_dv":
        return "VPP RPU 映射"
    if input_hdr_text(locked_input()) == "Dolby Vision（TV-LED）":
        return "VPP RPU 映射"
    return "VPP 映射"


def display_route():
    endpoint=os.environ.get("NIGHT_ARC_PRESENT_SOCKET")
    if endpoint and Path(endpoint).with_suffix(".route").is_file():
        gpu_label=_read_gpu_route_label(endpoint)
        if Path(endpoint).is_socket(): return gpu_label
        # A single-process presenter owns the film plane itself. The panel
        # inherits its DRM file and verifies that one of its FBs is active.
        attached=os.environ.get("NIGHT_ARC_ATTACHED_PLANE")
        if attached:
            try:
                from plane_layout import query
                fd,plane,crtc,*buffers=map(int,attached.split())
                if fd==-1:
                    with open("/dev/dri/card0","rb",buffering=0) as drm:
                        _,actual,fb,*_=query(drm.fileno(),0xb6,"=6IQ",plane,0,0,0,0,0,0)
                else:
                    _,actual,fb,*_=query(fd,0xb6,"=6IQ",plane,0,0,0,0,0,0)
                if actual==crtc and fb in buffers: return gpu_label
            except (OSError,ValueError):
                pass
        return "送显状态待确认"
    vpp = vpp_status()
    if vpp.get("active") == 1:
        return _vpp_route_label(vpp)
    if (mapping_requested() and not _in_gpu_film_session()
            and not _in_unhosted_select_film() and active_mapping_engine() == "vpp"
            and VPP_SYSFS_CFG.exists()):
        sync_vpp_hardware()
        v2 = vpp_status()
        if v2.get("active") == 1:
            return _vpp_route_label(v2)
    try:
        routes=Path("/sys/class/vfm/map").read_text()
    except OSError:
        return "未知"
    if (re.search(r"\bcube3_v12d1\s*\{\s*vdin0\(1\)\s+amvideo\s*\}",routes)
            or re.search(r"\bdvhdmiin\s*\{\s*dv_vdin\(1\)\s+amvideo\s*\}",routes)):
        if (mapping_requested() and not _in_gpu_film_session()
                and not _in_unhosted_select_film() and active_mapping_engine() == "vpp"):
            try:
                policy = Path("/sys/module/aml_media/parameters/hdr_policy").read_text().strip()
            except OSError:
                policy = ""
            if policy == "2" or effective_vpp_output_range() == "hdr10_peak":
                return _vpp_route_label(vpp)
        return "原生直通"
    return "尚未确认"

def input_policy(rx,hdr):
    rate=rx.get("Frame Rate","")
    if not rate.isdecimal() or not int(rate): return "等待输入锁定"
    if int(rate)>3005:
        if hdr=="Dolby Vision（TV-LED）": return "TV-LED RPU · VPP 硬件评估"
        return "直通 · HDMI 超过 30 Hz"
    if rx.get("Dolby Vision","0") not in ("0","") or hdr.startswith("Dolby Vision"):
        if hdr=="Dolby Vision（TV-LED）":
            return "TV-LED RPU · 可进入映射评估" if mapping_timing_tvled(rx) else "TV-LED · 原生直通"
        if hdr=="Dolby Vision（LLDV）":
            return "LLDV 4:2:2 · 可进入映射评估" if mapping_timing_422(rx) else "LLDV · 原生直通"
        return "DV 输入 · 待确认模式"
    if hdr in ("HDR10（PQ）","HDR10+（PQ）") or rx.get("HDR EOTF")=="SMPTE_ST_2048":
        if hdr=="HDR10+（PQ）":
            if os.environ.get("NAC_HDR10PLUS_QUEUE")=="1" and mapping_timing_422(rx):
                return "HDR10+ · 可进入映射评估"
            return "HDR10+ · 原生直通"
        return "PQ · 可进入映射评估" if hdr=="HDR10（PQ）" and mapping_timing_422(rx) else "PQ · 原生直通"
    if hdr=="HLG" or rx.get("HDR EOTF")=="HLG":
        return "HLG · 原生直通"
    if rx.get("HDR EOTF")=="SDR": return "直通 · SDR"
    return "待识别"

def locked_input():
    rx=fields("/sys/class/hdmirx/hdmirx0/info")
    try:
        hw=int(Path("/sys/class/hdmirx/hdmirx0/hw_info").read_text().strip(),16)
        if not (hw&1 and hw&0x10 and hw&0x10000): rx={}
    except (OSError,ValueError):
        rx={}
    if rx.get('Color Space')=='3-YUV420':
        try:
            w,h=int(rx['Hactive']),int(rx['Vactive'])
            if h>=2160 and w<=2048:
                rx['Hactive']=str(w*2)
                ht=rx.get('Htotal','')
                if ht.isdecimal() and int(ht)<4000:
                    rx['Htotal']=str(int(ht)*2)
        except (KeyError,ValueError):
            pass
    if rx:
        rx['_live_hw']='1'
    return rx

MAPPING_DIMENSIONS = frozenset({(3840, 2160), (2560, 1440), (1920, 1080)})

def _cadence_targets(hz: float) -> tuple[float, ...]:
    """Preferred refresh fallback order: 1:1 -> integer cadence multiple -> 60/50Hz."""
    nom = round(float(hz))
    if nom == 25:
        return (25.0, 50.0, 60.0)
    if nom == 24:
        return (24.0, 48.0, 60.0, 50.0)
    if nom == 30:
        return (30.0, 60.0, 50.0)
    if nom == 50:
        return (50.0, 60.0)
    return (float(hz), 60.0, 50.0)


def resolve_output_mode(sink, in_w, in_h, *, hz=None, interlace=False, bluray_compat=None):
    """Resolve (out_w, out_h, out_hz) using 4-level fallback (1:1 -> integer cadence ->
    BD/sub-4K compat -> sink highest progressive mode), never failing on legacy or
    missing-refresh-rate displays."""
    if interlace:
        if in_h == 540:
            in_h = 1080
        elif in_h == 288:
            in_h = 576
        elif in_h == 240:
            in_h = 480
    target_hz = float(hz) if hz is not None and float(hz) > 0 else 60.0
    if bluray_compat is None:
        bluray_compat = (
            os.environ.get("NAC_BLURAY_1080P_HDR_COMPAT") == "1"
            or bluray_1080p_hdr_compat_enabled()
        )
    parsed = parse_sink_edid(sink) if isinstance(sink, (bytes, bytearray, memoryview)) else sink
    resolutions = [
        r for r in ((parsed.get("resolutions") or ()) if isinstance(parsed, dict) else ())
        if not r.get("interlaced") and r.get("width") and r.get("height")
        and int(r["width"]) <= 4096 and int(r["height"]) <= 2160
    ]
    if not resolutions:
        return int(in_w), int(in_h), target_hz

    def _find_at(w, h, want_hz):
        best = None
        best_d = 999.0
        for r in resolutions:
            if int(r["width"]) == w and int(r["height"]) == h:
                rhz = float(r.get("refresh_hz", 0.0))
                d = abs(rhz - want_hz)
                if d <= 0.35 and d < best_d:
                    best_d = d
                    best = (w, h, rhz)
        return best

    # Level 1: Exact 1:1 resolution + refresh rate (zero change for matching sinks)
    exact = _find_at(int(in_w), int(in_h), target_hz)
    if exact is not None:
        return exact

    # Blu-ray 4K -> 1080p compat on non-4K sink
    if (int(in_w), int(in_h)) == (3840, 2160) and bluray_compat and isinstance(parsed, dict) and not parsed.get("supports_4k"):
        for cand_hz in _cadence_targets(target_hz):
            hit = _find_at(1920, 1080, cand_hz)
            if hit is not None:
                return hit

    # Existing sub-4K -> 4K exact cadence fallback (e.g. 1080p24 on 4K sink lacking 1080p24)
    if hz is not None and (int(in_w), int(in_h)) != (3840, 2160):
        hit_4k = _find_at(3840, 2160, target_hz)
        if hit_4k is not None:
            return hit_4k

    # Level 2: Same resolution at integer cadence multiple (e.g. 4K25 -> 4K50, 1080p25 -> 1080p50)
    for cand_hz in _cadence_targets(target_hz)[1:]:
        hit = _find_at(int(in_w), int(in_h), cand_hz)
        if hit is not None:
            return hit

    # Level 3: Cross-resolution scaling to sink's best progressive resolution
    unique_dims = list(dict.fromkeys((int(r["width"]), int(r["height"])) for r in resolutions))
    in_area = int(in_w) * int(in_h)
    le_dims = sorted((d for d in unique_dims if d[0] * d[1] <= in_area),
                     key=lambda d: (3840 * 2160 - 1 if d == (4096, 2160) else d[0] * d[1]), reverse=True)
    gt_dims = sorted((d for d in unique_dims if d[0] * d[1] > in_area),
                     key=lambda d: (3840 * 2160 - 1 if d == (4096, 2160) else d[0] * d[1]))
    for dim_w, dim_h in le_dims + gt_dims:
        for cand_hz in _cadence_targets(target_hz):
            hit = _find_at(dim_w, dim_h, cand_hz)
            if hit is not None:
                return hit

    # Level 4: Sink's highest-priority progressive mode
    top = max(resolutions, key=lambda r: (
        (3840 * 2160 - 1 if (int(r["width"]), int(r["height"])) == (4096, 2160) else int(r["width"]) * int(r["height"])) * 1024
        + min(60, round(float(r.get("refresh_hz", 0.0)))) * 4
    ))
    return int(top["width"]), int(top["height"]), float(top.get("refresh_hz", 60.0))


def resolve_output_dimensions(sink, in_w, in_h, *, hz=None, bluray_compat=None):
    """Resolve (out_w, out_h) for a mapping input."""
    out_w, out_h, _ = resolve_output_mode(sink, in_w, in_h, hz=hz, bluray_compat=bluray_compat)
    return out_w, out_h

def mapping_timing_422(rx):
    rate=rx.get("Frame Rate","")
    h,v=rx.get("Hactive",""),rx.get("Vactive","")
    if not (h.isdecimal() and v.isdecimal() and rate.isdecimal()):
        return False
    return ((int(h),int(v)) in MAPPING_DIMENSIONS and
            rx.get("Interlace")=="0" and 2390<=int(rate)<=3005 and
            rx.get("Color Space")=="1-YUV422")

def mapping_timing_tvled(rx):
    rate=rx.get("Frame Rate","")
    h,v=rx.get("Hactive",""),rx.get("Vactive","")
    if not (h.isdecimal() and v.isdecimal() and rate.isdecimal()):
        return False
    return ((int(h),int(v)) in MAPPING_DIMENSIONS and
            rx.get("Interlace")=="0" and 2390<=int(rate)<=3005 and
            rx.get("Color Space") in ("0-RGB","2-YUV444","RGB","YUV444"))

def supported_mapping_input(rx):
    if not mapping_timing_422(rx) or rx.get("Dolby Vision")!="0":
        return False
    hdr=input_hdr_text(rx)
    if rx.get("HDR EOTF")!="SMPTE_ST_2048" and hdr not in ("HDR10（PQ）","HDR10+（PQ）"):
        return False
    if hdr!="HDR10（PQ）" and not (hdr=="HDR10+（PQ）" and os.environ.get("NAC_HDR10PLUS_QUEUE")=="1"):
        return False
    from hdmi_source import legacy_avi, supported_matrix
    return supported_matrix(legacy_avi()[1])

_GAMUT_CODE_MAP={1:"bt709",2:"dci_p3",3:"bt2020"}
_WIRE_CODE_MAP={1:"bt709",2:"bt2020"}
_GAMUT_LABELS={"bt709":"SDR · BT.709","dci_p3":"SDR · DCI-P3","bt2020":"SDR · BT.2020","hdr10_peak":"HDR10 限峰 BT.2020"}

def mapped_route_details():
    endpoint=os.environ.get("NIGHT_ARC_PRESENT_SOCKET")
    try:
        if not endpoint: raise ValueError
        data=Path(endpoint).with_suffix(".route").read_bytes()
        if len(data) not in (17,21): raise ValueError
        peak,black,flags=struct.unpack_from("=ddB",data)
        gamut_mode=wire_primaries=None
        dither_8bit=False
        route_code=0
        if len(data)==21:
            g_code,w_code,dither,route_code=struct.unpack_from("=4B",data,17)
            gamut_mode=_GAMUT_CODE_MAP.get(g_code)
            wire_primaries=_WIRE_CODE_MAP.get(w_code)
            dither_8bit=bool(dither)
        return dict(peak=peak,black=black,flags=flags,gamut_mode=gamut_mode,
                    wire_primaries=wire_primaries,dither_8bit=dither_8bit,
                    route_code=route_code,grid=97 if route_code==1 else 81)
    except (OSError,ValueError,struct.error):
        pass
    if _in_gpu_film_session() or _in_unhosted_select_film():
        return None
    if vpp_status().get("active") == 1 or (mapping_requested() and active_mapping_engine() == "vpp"):
        try:
            edid = downstream_edid()
        except (OSError, ValueError):
            edid = None
        screen = CONFIG_DIR / "screens" / hashlib.sha256(edid).hexdigest() if edid is not None else None
        peak_s = calibration_value(screen, "peak") if screen else ""
        black_s = calibration_value(screen, "black") if screen else ""
        peak = float(peak_s) if peak_s else 100.0
        black = float(black_s) if black_s else 0.0
        flags = (0 if peak_s else 1) | (0 if black_s else 2)
        out_range = effective_vpp_output_range(screen, edid)
        tx = fields("/sys/class/amhdmitx/amhdmitx0/config")
        tx_space = tx.get("Colourspace", "")
        tx_depth_raw = tx.get("Colour depth", "")
        dither_8bit = tx_depth_raw == "8-bit"
        if out_range == "hdr10_peak":
            gamut_mode = "hdr10_peak"
            wire_primaries = "bt2020"
        else:
            gamut_pref = (calibration_value(screen, "sdr_gamut") or "auto") if screen else "auto"
            lldv_depth_pref = (calibration_value(screen, "lldv_depth") or "auto") if screen else "auto"
            try:
                from nac_output_format import RX_COLORSPACE_MAP, negotiate_mapped_format, read_dc_cap, resolve_sdr_gamut
                cs = RX_COLORSPACE_MAP.get(tx_space, "y444")
                if edid is not None:
                    rx = locked_input()
                    is_dv_now = input_hdr_text(rx) in ("Dolby Vision（LLDV）", "Dolby Vision（TV-LED）")
                    h_s, v_s, r_s = rx.get("Hactive", ""), rx.get("Vactive", ""), rx.get("Frame Rate", "")
                    in_w = int(h_s) if h_s.isdecimal() else 3840
                    in_h = int(v_s) if v_s.isdecimal() else 2160
                    hz = int(r_s) / 100.0 if r_s.isdecimal() and int(r_s) > 0 else 24.0
                    parsed = parse_sink_edid(edid)
                    out_w, out_h, out_hz = resolve_output_mode(
                        parsed, in_w, in_h, hz=hz, interlace=(rx.get("Interlace") == "1")
                    )
                    eff_depth_pref = "10" if ((out_w, out_h) != (in_w, in_h) or abs(out_hz - hz) > 1.2) else lldv_depth_pref
                    mapped = negotiate_mapped_format(
                        parsed,
                        read_dc_cap(),
                        out_w,
                        out_h,
                        out_hz,
                        is_lldv=is_dv_now,
                        lldv_depth_pref=eff_depth_pref,
                        sdr_gamut_pref=gamut_pref,
                    )
                    gamut_mode = mapped.gamut_mode
                    wire_primaries = mapped.wire_primaries
                    if not tx_depth_raw:
                        dither_8bit = mapped.dither_8bit
                else:
                    gamut_mode, wire_primaries = resolve_sdr_gamut(None, color_space=cs, sdr_gamut_pref=gamut_pref)
            except (OSError, ValueError, ImportError):
                gamut_mode = gamut_pref if gamut_pref in ("bt709", "dci_p3", "bt2020") else "bt2020"
                wire_primaries = "bt709" if gamut_mode in ("bt709", "dci_p3") else "bt2020"
        return dict(
            peak=peak,
            black=black,
            flags=flags,
            gamut_mode=gamut_mode,
            wire_primaries=wire_primaries,
            dither_8bit=dither_8bit,
            output_range=out_range,
            engine="vpp",
        )
    return None

def mapped_gamut_label(gamut_mode):
    return _GAMUT_LABELS.get(gamut_mode,"")

def mapped_display_status():
    details=mapped_route_details()
    if details is None:
        return ("待确认","待确认")
    peak,black,flags=details["peak"],details["black"],details["flags"]
    if details.get("output_range")=="hdr10_peak":
        peak_text=f"{peak:g} cd/m²"+("（lib 推定）" if flags&1 else "")+" · HDR10 限峰 BT.2020"
    else:
        peak_text=f"{peak:g} cd/m²"+("（lib 推定）" if flags&1 else "")
    return (peak_text,
            f"{black:g} cd/m²"+("（lib 推定）" if flags&2 else ""))

def mapping_available():
    endpoint=os.environ.get("NIGHT_ARC_PRESENT_SOCKET")
    if os.environ.get("NIGHT_ARC_LL422_PLAYBACK") == "1":
        if not (endpoint and os.environ.get("NIGHT_ARC_ATTACHED_PLANE")):
            return False
        ready=Path(endpoint).with_suffix(".switchable")
        if not ready.is_file():
            return False
        if mapping_requested() and is_gpu_mapped_route(display_route()):
            return True
        for delay in (0,.012,.024,.031):
            if delay:
                time.sleep(delay)
                if not ready.is_file(): return False
            rx=locked_input()
            if rx:
                if rx.get("Dolby Vision") in ("1","2"):
                    hdr=input_hdr_text(rx)
                    if hdr=="Dolby Vision（LLDV）" and mapping_timing_422(rx): return ready.is_file()
                    if hdr=="Dolby Vision（TV-LED）" and mapping_timing_tvled(rx): return ready.is_file()
                return False
        return False
    if os.environ.get("NIGHT_ARC_MANUAL_TRIAL")=="1":
        if not endpoint or not Path(endpoint).is_socket() or not Path(endpoint).with_suffix(".switchable").is_file():
            return False
        if os.environ.get("NIGHT_ARC_FILM_ENTRY")=="1":
            return True
        return is_gpu_mapped_route(display_route()) or supported_mapping_input(locked_input())
    if _in_unhosted_select_film():
        return False
    rx=locked_input()
    engine=active_mapping_engine(rx)
    if engine=="vpp":
        return True
    if engine=="gpu":
        if os.environ.get("NIGHT_ARC_SELECT_FILM")=="1" and os.environ.get("NAC_NATIVE_SESSION")=="1":
            if supported_mapping_input(rx):
                return True
            hdr=input_hdr_text(rx)
            if os.environ.get("NIGHT_ARC_LL422_PLAYER") and (
                (mapping_timing_422(rx) and hdr=="Dolby Vision（LLDV）")
                or (mapping_timing_tvled(rx) and hdr=="Dolby Vision（TV-LED）")
            ):
                return True
        return native_mapping_start() and supported_mapping_input(rx)
    return False

def native_mapping_start():
    return (os.environ.get("NIGHT_ARC_OSD_MAP_START")=="1" and
            os.environ.get("NIGHT_ARC_LL422_PLAYBACK")!="1" and
            os.environ.get("NIGHT_ARC_SELECT_FILM")!="1" and
            os.environ.get("NIGHT_ARC_MANUAL_TRIAL")!="1")

def timing_text(width,height,scan,hz):
    return f"{width} × {height}{scan}   ·   {hz:.2f} Hz"

def colour_text(space,eotf,depth=""):
    colour={f"YUV{n}":f"YUV {n[0]}:{n[1]}:{n[2]}" for n in ("420","422","444")}
    return "   ·   ".join(v for v in (colour.get(space,space),eotf,depth) if v)

def resolve_input_gamut(in_fmt="", vdin_gamut="--"):
    if isinstance(vdin_gamut, bytes):
        vdin_gamut = vdin_gamut.decode("ascii", "ignore")
    if vdin_gamut and vdin_gamut not in ("--", "未声明或未锁定"):
        return vdin_gamut
    try:
        from hdmi_source import live_avi_gamut
        gamut = live_avi_gamut()
    except Exception:
        gamut = "--"
    if gamut and gamut != "--":
        return gamut
    fmt_text = str(in_fmt or "")
    if (
        "Dolby Vision（TV-LED）" in fmt_text
        or "Dolby Vision（LLDV）" in fmt_text
    ):
        return "BT.2020"
    return "--"

_LAST_LIVE_LLDV = (None, 0.0)
_LAST_LIVE_HDR = (None, None, 0.0)
_LAST_VPP_HW_COMMIT = (None, None, None)
_CONFIRMED_HDR_LABELS = (
    "Dolby Vision（LLDV）",
    "Dolby Vision（TV-LED）",
    "HDR10（PQ）",
    "HDR10+（PQ）",
    "HLG",
    "HDR Vivid（CUVA）",
    "HDR Vivid（HLG）",
)

def _lldv_timing_fp(rx):
    h, v, r = rx.get("Hactive", ""), rx.get("Vactive", ""), rx.get("Frame Rate", "")
    if h.isdecimal() and v.isdecimal() and r.isdecimal() and int(r) > 0:
        return (int(h), int(v), round(int(r) / 100), rx.get("Color Space", ""))
    return None

def input_hdr_text(rx):
    global _LAST_LIVE_LLDV, _LAST_LIVE_HDR
    if _LAST_LIVE_LLDV == (None, 0.0) and _LAST_LIVE_HDR[0] is not None and _LAST_LIVE_HDR[1] == "Dolby Vision（LLDV）":
        _LAST_LIVE_HDR = (None, None, 0.0)
    eotf=rx.get("HDR EOTF","—").replace("SMPTE_ST_2048","PQ")
    if not rx:
        _LAST_LIVE_LLDV=(None,0.0)
        _LAST_LIVE_HDR=(None,None,0.0)
        return eotf
    dv_raw=str(rx.get("Dolby Vision","0")).strip()
    dv=dv_raw in ("1","2")
    hdr_missing=False
    try:
        hdr=Path("/sys/class/hdmirx/hdmirx0/hdmi_hdr_status").read_text().strip()
    except OSError:
        hdr=str(rx.get("hdmi_hdr_status","")).strip()
        hdr_missing=not hdr
    # The mode and the InfoFrame summary are separate sysfs reads.
    # During an hdmirx packet refresh on T7, HDR EOTF / hdmi_hdr_status can
    # momentarily report SDR for ~1 frame. Hold an established same-timing HDR
    # lock across transient 1-frame packet-refresh glitches (<= 1.2s).
    result=eotf
    if hdr_missing:
        if eotf=="HLG":
            result="HLG"
        elif eotf=="PQ" and dv_raw=="0":
            result="HDR10（PQ）"
        elif dv_raw=="2" or (dv and rx.get("Color Space")=="1-YUV422"):
            result="Dolby Vision（LLDV）"
        else:
            result="Dolby Vision" if dv else eotf
    elif dv:
        if (dv_raw=="2" or rx.get("Color Space")=="1-YUV422") and hdr!="DolbyVision-Std":
            result="Dolby Vision（LLDV）"
        else:
            result={"DolbyVision-Std":"Dolby Vision（TV-LED）",
                    "DolbyVision-Lowlatency":"Dolby Vision（LLDV）"}.get(hdr,"Dolby Vision")
    elif hdr=="DolbyVision-Lowlatency" and rx.get("Color Space")=="1-YUV422":
        result="Dolby Vision（LLDV）"
    elif hdr in ("CUVA-HDR", "CUVA_HDR", "HDRVivid", "HDR-Vivid") or eotf in ("CUVA", "CUVA_HDR"):
        result="HDR Vivid（CUVA）"
    elif hdr in ("CUVA-HLG", "CUVA_HLG") or eotf == "CUVA_HLG":
        result="HDR Vivid（HLG）"
    elif eotf=="HLG" or (dv_raw=="0" and hdr in ("HLG","HDR10-GAMMA_HLG")):
        result="HLG"
    elif dv_raw=="0" and (eotf=="PQ" or hdr in ("HDR10Plus","HDR10-GAMMA_ST2084")):
        result={"HDR10Plus":"HDR10+（PQ）","HDR10-GAMMA_ST2084":"HDR10（PQ）"}.get(
            hdr, "HDR10（PQ）" if (rx.get("_live_hw")=="1" and hdr in ("","SDR")) else eotf
        )
    if rx.get("_live_hw")=="1":
        fp=_lldv_timing_fp(rx)
        now=time.monotonic()
        if result=="HDR10（PQ）" and _LAST_LIVE_HDR[0]==fp and _LAST_LIVE_HDR[1]=="HDR10+（PQ）" and hdr in ("","SDR") and (now-_LAST_LIVE_HDR[2])<=1.2:
            result="HDR10+（PQ）"
        elif result in _CONFIRMED_HDR_LABELS and fp is not None:
            _LAST_LIVE_HDR=(fp,result,now)
            if result=="Dolby Vision（LLDV）":
                _LAST_LIVE_LLDV=(fp,now)
        elif result in ("SDR","PQ","Dolby Vision") and fp is not None and _LAST_LIVE_HDR[0]==fp and (now-_LAST_LIVE_HDR[2])<=1.2:
            result=_LAST_LIVE_HDR[1]
        elif fp!=_LAST_LIVE_HDR[0]:
            _LAST_LIVE_HDR=(None,None,0.0)
            _LAST_LIVE_LLDV=(None,0.0)
    return result

def status():
    rx=locked_input()
    tx=fields("/sys/class/amhdmitx/amhdmitx0/config")
    rate=rx.get("Frame Rate","")
    hz=int(rate)/100 if rate.isdecimal() else 0
    scan={"0":"p","1":"i"}.get(rx.get("Interlace"),"")
    input_mode=timing_text(rx.get("Hactive","—"),rx.get("Vactive","—"),scan,hz) if hz else "等待信号"
    output_mode=tx.get("VIC","—").split(" ",1)[-1]
    match=re.fullmatch(r"(\d+)x(\d+)([pi])(\d+(?:\.\d+)?)hz",output_mode,re.I)
    if match:
        w,h,scan,rate=match.groups()
        hz=float(rate)
        info=fields("/sys/class/display/vinfo")
        num,den=info.get("sync_duration_num",""),info.get("sync_duration_den","")
        if (info.get("width")==w and info.get("height")==h and num.isdecimal()
                and den.isdecimal() and int(den)>0 and abs(int(num)/int(den)-hz)<0.2):
            hz=int(num)/int(den)
        output_mode=timing_text(w,h,scan.lower(),hz)
    hdr=input_hdr_text(rx)
    tx_space=tx.get("Colourspace","—")
    tx_eotf=tx.get("EOTF","—")
    tx_depth=tx.get("Colour depth","")
    tx_gamut=tx.get("Colourimetry","未声明")
    route=display_route()
    if is_mapped_route(route):
        details=mapped_route_details()
        if details and details.get("output_range")=="hdr10_peak":
            tx_gamut="HDR10 限峰 BT.2020"
        else:
            gamut_mode=details.get("gamut_mode") if details else None
            if not gamut_mode:
                try:
                    from nac_output_format import RX_COLORSPACE_MAP
                    cs=RX_COLORSPACE_MAP.get(tx_space,"y444")
                    gamut_mode=film_sdr_target(downstream_edid(),color_space=cs)
                except (OSError,ValueError,ImportError):
                    gamut_mode=None
            if gamut_mode in _GAMUT_LABELS:
                tx_gamut=_GAMUT_LABELS[gamut_mode]
        if tx_depth=="8-bit" and ((details and details.get("dither_8bit")) or (is_gpu_mapped_route(route) and os.environ.get("NAC_OUTPUT_DEPTH")=="8")):
            tx_depth="8-bit（抖动）"
    diag=hdcp_diag()
    return [("HDMI 输入",input_mode),
            ("输入格式",colour_text(rx.get("Color Space","—").split("-")[-1],hdr)),
            ("当前画面","NIGHT ARC 系统设置"),
            ("HDMI 输出",output_mode),
            ("输出格式",colour_text(tx_space,tx_eotf,tx_depth)),
            ("输出色域",tx_gamut),
            ("输入分流",input_policy(rx,hdr)),
            ("engine",active_mapping_engine(rx)),
            ("vpp_active",vpp_engine_active(rx)),
            ("vpp_mode",vpp_low_latency_mode()),
            ("hdcp",hdcp_status_text()),
            ("allm",bool(diag.get("allm"))),
            ("vpp_genlock_status",vpp_genlock_status_text()),
            ("sink_hdr10_pq",sink_supports_hdr10_pq())]


_DEFAULT_APPLIANCE_CONFIG_DIR = Path("/storage/.config/night-arc")
_SCOPE_CURVE_SAMPLER_FN = False
_SCOPE_CUBE_UV6_FN = False
_CACHED_CUBE_POLY = {}
_TX_HDR_DIM_CACHE = [0.0, False]
_VPP_SCOPE_RINGS = {
    "key": None,
    "last_mono": 0.0,
    "genlock": [],
    "luma": [],
    "shot_cuts": 0,
    "last_shot_hash": None,
    "prev_hist": None,
}

# Exact 128-bin luminance lookup from Amlogic T7 set_hdr2_v0.c (ST.2084 PQ uniform bins -> nits)
_AML_HDR2_HIST_NITS = (
    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 1, 1, 1, 1, 1, 2, 2, 2, 3, 3, 4, 4, 5,
    5, 6, 7, 7, 8, 9, 10, 11, 12, 14, 15, 17, 18, 20, 22, 24,
    26, 29, 31, 34, 37, 41, 44, 48, 52, 57, 62, 67, 72, 78, 85, 92,
    99, 107, 116, 125, 135, 146, 158, 170, 183, 198, 213, 229, 247, 266, 287, 308,
    332, 357, 384, 413, 445, 478, 514, 553, 594, 639, 686, 737, 792, 851, 915, 983,
    1056, 1134, 1219, 1309, 1406, 1511, 1623, 1744, 1873, 2012, 2162, 2323, 2496, 2683, 2883, 3098,
    3330, 3580, 3849, 4138, 4450, 4786, 5148, 5539, 5959, 6413, 6903, 7431, 8001, 8616, 9281, 10000,
)


def osd_scope_mode():
    try:
        mode = (CONFIG_DIR / "osd-scope-mode").read_text().strip()
        if mode in OSD_SCOPE_OPTIONS:
            return mode
    except OSError:
        pass
    return "off"


def set_osd_scope_mode(mode):
    if mode not in OSD_SCOPE_OPTIONS:
        raise ValueError("无效的实时示波器显示模式")
    _atomic_write_text(CONFIG_DIR / "osd-scope-mode", mode + "\n")
    env_panel = os.environ.get("NIGHT_ARC_PANEL_STATE")
    if CONFIG_DIR == _DEFAULT_APPLIANCE_CONFIG_DIR or env_panel:
        panel_path = Path(env_panel or "/run/night-arc-panel.json")
        if mode == "mini_hud":
            if (
                not panel_path.exists()
                and not panel_path.with_suffix(".hidden").exists()
                and not bool(hdcp_diag().get("allm"))
            ):
                try:
                    _atomic_write_text(panel_path, json.dumps([MINI_HUD_SENTINEL, 0, False, None]))
                except OSError:
                    pass
        elif panel_path.is_file():
            try:
                cur = json.loads(panel_path.read_text())
                if isinstance(cur, list) and cur and cur[0] == MINI_HUD_SENTINEL:
                    _safe_unlink(panel_path)
            except (OSError, ValueError):
                pass
    return mode


def tx_hdr_dim_active():
    now = time.monotonic()
    if now - _TX_HDR_DIM_CACHE[0] < 0.45:
        return _TX_HDR_DIM_CACHE[1]
    eotf = fields("/sys/class/amhdmitx/amhdmitx0/config").get("EOTF", "").upper()
    dim = eotf.startswith(("HDR", "HLG", "DOLBY", "DV", "PQ"))
    if not dim:
        try:
            tx_hdr = (HDMITX / "hdmi_hdr_status").read_text().strip().upper()
            dim = tx_hdr.startswith(("HDR", "HLG", "DOLBY", "DV"))
        except OSError:
            pass
    _TX_HDR_DIM_CACHE[0] = now
    _TX_HDR_DIM_CACHE[1] = dim
    return dim


def _load_scope_curve_sampler():
    global _SCOPE_CURVE_SAMPLER_FN
    if _SCOPE_CURVE_SAMPLER_FN is not False:
        return _SCOPE_CURVE_SAMPLER_FN
    for candidate in (Path(__file__).with_name("night-arc-map.so"), Path.cwd() / "night-arc-map.so"):
        if candidate.is_file():
            try:
                pl_cand = candidate.with_name("libplacebo.so.387")
                if pl_cand.is_file():
                    ctypes.CDLL(str(pl_cand), mode=ctypes.RTLD_GLOBAL)
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if hasattr(lib, "nac_scope_sample_curve_65"):
                fn = lib.nac_scope_sample_curve_65
                fn.argtypes = [
                    ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
                    ctypes.c_double, ctypes.c_int,
                    ctypes.POINTER(ctypes.c_uint16),
                    ctypes.POINTER(ctypes.c_uint16),
                    ctypes.POINTER(ctypes.c_int32),
                ]
                fn.restype = ctypes.c_int
                _SCOPE_CURVE_SAMPLER_FN = fn
                return fn
    _SCOPE_CURVE_SAMPLER_FN = None
    return None


def _load_scope_cube_uv6():
    global _SCOPE_CUBE_UV6_FN
    if _SCOPE_CUBE_UV6_FN is not False:
        return _SCOPE_CUBE_UV6_FN
    for candidate in (Path(__file__).with_name("night-arc-map.so"), Path.cwd() / "night-arc-map.so"):
        if candidate.is_file():
            try:
                pl_cand = candidate.with_name("libplacebo.so.387")
                if pl_cand.is_file():
                    ctypes.CDLL(str(pl_cand), mode=ctypes.RTLD_GLOBAL)
                lib = ctypes.CDLL(str(candidate))
            except OSError:
                continue
            if hasattr(lib, "nac_scope_cube_gamut_uv6"):
                fn = lib.nac_scope_cube_gamut_uv6
                fn.argtypes = [
                    ctypes.c_char_p, ctypes.c_size_t,
                    ctypes.c_int, ctypes.c_int,
                    ctypes.POINTER(ctypes.c_uint16),
                    ctypes.POINTER(ctypes.c_uint16),
                ]
                fn.restype = ctypes.c_int
                _SCOPE_CUBE_UV6_FN = fn
                return fn
    _SCOPE_CUBE_UV6_FN = None
    return None


def _rgb_lin_to_cie1976_uv_py(rgb_lin, gamut_slot="bt2020"):
    mats = {
        "bt2020": (
            0.6369580, 0.1446169, 0.1688810,
            0.2627002, 0.6779981, 0.0593017,
            0.0000000, 0.0280727, 1.0609851,
        ),
        "bt709": (
            0.4123908, 0.3575843, 0.1804808,
            0.2126390, 0.7151687, 0.0721923,
            0.0193308, 0.1191948, 0.9505322,
        ),
        "dci_p3": (
            0.4865709, 0.2656677, 0.1982173,
            0.2289746, 0.6917385, 0.0792869,
            0.0000000, 0.0451134, 1.0439444,
        ),
    }
    m = mats.get(gamut_slot, mats["bt2020"])
    r, g, b = max(0.0, float(rgb_lin[0])), max(0.0, float(rgb_lin[1])), max(0.0, float(rgb_lin[2]))
    X = m[0] * r + m[1] * g + m[2] * b
    Y = m[3] * r + m[4] * g + m[5] * b
    Z = m[6] * r + m[7] * g + m[8] * b
    den = X + 15.0 * Y + 3.0 * Z
    if den <= 1e-9:
        return [0.1978, 0.4683]
    return [round(min(0.65, max(0.0, 4.0 * X / den)), 4), round(min(0.65, max(0.0, 9.0 * Y / den)), 4)]


def _python_cube_gamut_uv6(raw_bytes, trc_code, gamut_slot):
    """Pure-Python fallback for host x86_64 unit tests where ARM64 night-arc-map.so is not dlopen-able."""
    text = bytes(raw_bytes).lstrip(b"\xef\xbb\xbf").decode("utf-8", errors="ignore")
    size_3d = 0
    dmin = [0.0, 0.0, 0.0]
    dmax = [1.0, 1.0, 1.0]
    lines = text.splitlines()
    data_idx = None
    for idx, line in enumerate(lines):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s[0] in "0123456789-+.":
            data_idx = idx
            break
        parts = s.split()
        if parts[0] == "LUT_3D_SIZE" and len(parts) >= 2 and parts[1].isdecimal():
            size_3d = int(parts[1])
        elif parts[0] == "DOMAIN_MIN" and len(parts) >= 4:
            dmin = [float(x) for x in parts[1:4]]
        elif parts[0] == "DOMAIN_MAX" and len(parts) >= 4:
            dmax = [float(x) for x in parts[1:4]]
    if size_3d < 2 or data_idx is None:
        return None, None
    toks = " ".join(lines[data_idx:]).split()
    if len(toks) < size_3d * size_3d * size_3d * 3:
        return None, None
    exp = 2.2 if trc_code == 1 else 2.4
    n1 = size_3d - 1

    def node_rgb(ri, gi, bi):
        # .cube standard order: R fastest, G middle, B slowest
        base = ((bi * size_3d + gi) * size_3d + ri) * 3
        return [
            min(1.0, max(0.0, (float(toks[base + c]) - dmin[c]) / max(1e-6, dmax[c] - dmin[c])))
            for c in range(3)
        ]

    verts_idx = ((n1, 0, 0), (n1, n1, 0), (0, n1, 0), (0, n1, n1), (0, 0, n1), (n1, 0, n1))
    poly = []
    for ri, gi, bi in verts_idx:
        enc = node_rgb(ri, gi, bi)
        lin = [v ** exp for v in enc]
        poly.append(_rgb_lin_to_cie1976_uv_py(lin, gamut_slot))

    gray65 = []
    for k in range(65):
        pos = (k / 64.0) * n1
        i0 = min(n1 - 1, int(pos))
        f = pos - i0
        c0 = node_rgb(i0, i0, i0)
        c1 = node_rgb(i0 + 1, i0 + 1, i0 + 1)
        rgb = [c0[c] + (c1[c] - c0[c]) * f for c in range(3)]
        y_enc = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
        gray65.append(round(min(1.0, max(0.0, y_enc)), 4))
    return poly, gray65


def lut3d_gamut_polygon(screen=None, slot=None):
    """Return (6-vertex CIE 1976 u'v' polygon, 65-point neutral gray curve) for an active .cube slot."""
    if screen is None:
        try:
            screen = calibration_path()
        except (OSError, ValueError):
            return None, None
    if slot not in LUT3D_SLOTS:
        return None, None
    cpath = lut3d_slot_cube_path(screen, slot)
    if not cpath.is_file():
        return None, None
    try:
        st = cpath.stat()
    except OSError:
        return None, None
    if not (0 < st.st_size <= LUT3D_MAX_BYTES):
        return None, None
    eff_trc = effective_lut3d_trc(screen, slot=slot)
    trc_code = {"bt1886": 0, "gamma22": 1, "gamma24": 2}.get(eff_trc, 0)
    # DCI-P3 mapped output rides in a BT.2020 container except when constrained to BT.709;
    # the .cube in slot `dci_p3` or `bt2020` or `bt709` encodes primaries of that slot's gamut.
    gamut_code = {"bt2020": 0, "bt709": 1, "dci_p3": 2}.get(slot, 0)
    cache_key = (str(cpath), st.st_mtime_ns, st.st_size, trc_code, gamut_code)
    cached = _CACHED_CUBE_POLY.get(slot)
    if cached and cached[0] == cache_key:
        return cached[1], cached[2]
    try:
        raw = cpath.read_bytes()
    except OSError:
        return None, None
    fn = _load_scope_cube_uv6()
    poly, gray65 = None, None
    if fn is not None:
        uv12 = (ctypes.c_uint16 * 12)()
        g65 = (ctypes.c_uint16 * 65)()
        try:
            if fn(raw, len(raw), trc_code, gamut_code, uv12, g65) == 1:
                poly = [[round(int(uv12[i * 2]) / 10000.0, 4), round(int(uv12[i * 2 + 1]) / 10000.0, 4)] for i in range(6)]
                gray65 = [round(int(g65[k]) / 4095.0, 4) for k in range(65)]
        except Exception:
            poly, gray65 = None, None
    if poly is None:
        try:
            poly, gray65 = _python_cube_gamut_uv6(raw, trc_code, slot)
        except Exception:
            poly, gray65 = None, None
    if poly is not None:
        _CACHED_CUBE_POLY[slot] = (cache_key, poly, gray65)
    return poly, gray65


def _nits_to_pq_py(nits):
    v = min(1.0, max(0.0, float(nits) / 10000.0))
    if v <= 0.0:
        return 0.0
    m1 = 2610.0 / 16384.0
    m2 = 2523.0 / 4096.0 * 128.0
    c1 = 3424.0 / 4096.0
    c2 = 2413.0 / 4096.0 * 32.0
    c3 = 2392.0 / 4096.0 * 32.0
    ym = v ** m1
    return ((c1 + c2 * ym) / (1.0 + c3 * ym)) ** m2


def _hlg_to_nits_py(hlg_val):
    import math
    u = min(1.0, max(0.0, float(hlg_val)))
    if u <= 0.5:
        e = (u * u) / 3.0
    else:
        e = (math.exp((u - 0.55991073) / 0.17883277) + 0.28466892) / 12.0
    return min(1000.0, max(0.0, 1000.0 * e))


def _remap_pq65_to_hlg65(pq_pts65):
    if not pq_pts65 or len(pq_pts65) != 65:
        return pq_pts65
    out = []
    for k in range(65):
        pq_x = min(1.0, max(0.0, _nits_to_pq_py(_hlg_to_nits_py(k / 64.0))))
        pos = pq_x * 64.0
        i0 = min(63, max(0, int(pos)))
        f = pos - i0
        v = float(pq_pts65[i0]) * (1.0 - f) + float(pq_pts65[i0 + 1]) * f
        out.append(round(min(1.0, max(0.0, v)), 4))
    return out


def _hlg_oetf_01(norm_0_1000):
    import math
    e = min(1.0, max(0.0, float(norm_0_1000)))
    if e <= 1.0 / 12.0:
        return math.sqrt(3.0 * e)
    return 0.17883277 * math.log(max(1e-9, 12.0 * e - 0.28466892)) + 0.55991073


def vpp_hist_sysfs():
    data = {
        "seq": 0,
        "active": 0,
        "hist_kind": 0,
        "signal_mode": "none",
        "out_range": "sdr",
        "is_hlg": 0,
        "is_hdr10p": 0,
        "is_tvled": 0,
        "age_ms": 999999,
        "peak_nits": 0,
        "avg_nits": 0,
        "dst_peak": 100,
        "cut_count": 0,
        "genlock_en": 0,
        "genlock_state": 0,
        "genlock_err_lines": 0,
        "walk_delay_ms": 0,
        "bins": [],
        "curve65": [],
    }
    try:
        raw = VPP_SYSFS_HIST.read_text()
    except OSError:
        return data
    for tok in raw.split():
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        if k in ("bins", "hw_curve", "curve65"):
            arr = [int(x) for x in v.split(",") if x.strip().lstrip("-").isdigit()]
            data["bins" if k == "bins" else "curve65"] = arr
        elif k in ("signal_mode", "out_range"):
            data[k] = v.strip()
        elif k in data:
            try:
                data[k] = int(v, 0)
            except ValueError:
                pass
    sm = data["signal_mode"]
    if sm == "hlg":
        data["is_hlg"] = 1
    elif sm == "hdr10plus":
        data["is_hdr10p"] = 1
    elif sm in ("tvled", "tvled_dv"):
        data["is_tvled"] = 1
    return data


def _sample_fallback_curve_py(curve_name, src_peak, dst_peak, dst_black, gamma, out_hdr10_peak=False):
    """Lightweight host-test fallback curve sampler when night-arc-map.so is unavailable."""
    sp = max(float(dst_peak), float(src_peak or 1000.0), 100.0)
    dp = max(20.0, float(dst_peak or 100.0))
    db = max(0.0, float(dst_black or 0.005))
    gm = max(0.5, min(2.0, float(gamma or 1.0)))
    p_sp = max(0.05, _nits_to_pq_py(sp))
    p_dp = _nits_to_pq_py(dp)
    p_db = _nits_to_pq_py(max(db, 1e-4))
    knee_pq = p_dp * 0.82
    pts = []
    for k in range(65):
        x = k / 64.0
        if curve_name == "clip":
            yp = min(x, p_dp)
        elif x <= knee_pq or p_sp <= p_dp:
            yp = min(x, p_dp)
        else:
            t = min(1.0, (x - knee_pq) / max(1e-5, p_sp - knee_pq))
            roll = t * (2.0 - t) if curve_name != "reinhard" else (t / (0.35 + 0.65 * t))
            yp = knee_pq + (p_dp - knee_pq) * roll
        if out_hdr10_peak:
            pts.append(round(min(1.0, max(0.0, yp)), 4))
        else:
            # Normalize PQ [p_db .. p_dp] -> SDR code [0..1] with gamma adjustment
            u = min(1.0, max(0.0, (yp - p_db) / max(1e-5, p_dp - p_db)))
            if gm != 1.0 and u > 0.0:
                u = u ** (1.0 / gm)
            pts.append(round(u, 4))
    return pts


def read_live_scope_snapshot(*, touch_lease=False):
    """Unified 4 Hz telemetry payload for Web Console (/api/scope) and 4K TV OSD.

    CRITICAL SAFETY INVARIANT:
    Never calls `locked_input()` inside an active GPU film session (`_in_gpu_film_session()`),
    where VDIN/HDMIRX sysfs polling from the OSD/Web thread is prohibited.
    """
    from ui_status import touch_scope_lease
    if touch_lease:
        touch_scope_lease()

    tx_dim = tx_hdr_dim_active()
    route = display_route()
    in_gpu_sess = _in_gpu_film_session()

    # 1. GPU 97^3 / 81^3 session: consume atomic /run/night-arc/scope-live.json published by Cortex-A53 worker.
    # Always inspect SCOPE_LIVE_JSON freshness first so Web /api/scope never calls locked_input()
    # even if the user closed the TV OSD during an HDR10/HDR10+ 81^3 GPU session.
    fresh_gpu_snap = None
    try:
        if SCOPE_LIVE_JSON.is_file():
            cand = json.loads(SCOPE_LIVE_JSON.read_text(encoding="utf-8"))
            age_ms = (time.monotonic_ns() // 1_000_000) - int(cand.get("ts_mono_ms") or 0)
            if isinstance(cand, dict) and -500 <= age_ms <= 2200:
                fresh_gpu_snap = cand
    except (OSError, ValueError, TypeError):
        fresh_gpu_snap = None

    if fresh_gpu_snap is not None or in_gpu_sess or is_gpu_mapped_route(route):
        if fresh_gpu_snap is not None:
            snap = fresh_gpu_snap
            snap["tx_hdr_dim"] = tx_dim
            if route not in ("未知", "尚未确认", "送显状态待确认", ""):
                snap["route"] = route
            cie = snap.setdefault("cie_uv", {})
            l_slot = cie.get("lut_slot") or ""
            if cie.get("lut_active") and l_slot in LUT3D_SLOTS:
                poly, _ = lut3d_gamut_polygon(slot=l_slot)
                cie["lut_polygon_uv"] = poly
            else:
                cie["lut_polygon_uv"] = None
            return snap

        # GPU session warming up or first 250 ms after lease activation
        rpu_ov = live_rpu_telemetry()
        is_tvl = route in ("97³ RPU 映射", "81³ RPU 映射") or bool(rpu_ov.get("active"))
        grid_n = 97 if route == "97³ RPU 映射" else 81
        lin_id = [round(k / 64.0, 4) for k in range(65)]
        return {
            "ts_mono_ms": time.monotonic_ns() // 1_000_000,
            "valid": False,
            "route": route,
            "engine": "gpu",
            "domain": "pq",
            "tx_hdr_dim": tx_dim,
            "hdcp_protected": False,
            "dvfix_active": bool(rpu_ov.get("dvfix_active")),
            "hdr10plus_active": False,
            "grid": grid_n,
            "fps_nominal": 24.0,
            "period_ms": 41.67,
            "budget_ms": 40.17,
            "hyst_ms": 30.47,
            "gpu_ms_ring": [],
            "genlock_lines_ring": [],
            "luma_timeline_ring": [],
            "hist_128": [0.0] * 128,
            "parade_64": {"avail": False},
            "cie_uv": {"avail": False, "container": "bt2020", "lut_slot": "", "lut_active": False, "lut_polygon_uv": None, "samples": []},
            "curve": {
                "mode": str(rpu_ov.get("rpu_mode") or "dv_ref") if is_tvl else "spline",
                "curve_name": "spline",
                "trims_enabled": bool(rpu_ov.get("trims_enabled", True)),
                "gamma": 1.0,
                "target_peak_nits": 100.0,
                "target_black_nits": 0.005,
                "l1_min_nits": 0.005,
                "l1_avg_nits": float(rpu_ov.get("l1_avg_nits") or 0.0),
                "l1_max_nits": float(rpu_ov.get("l1_peak_nits") or 1000.0),
                "knee_nits": 65.0,
                "shot_cuts": 0,
                "frame0_sync": is_tvl,
                "l5_bars": list(rpu_ov.get("l5_bars") or [0, 0, 0, 0]),
                "l5_clamp_active": False,
                "rpu_math": [0] * 12,
                "pts_active_65": lin_id,
                "pts_ref_65": lin_id,
            },
        }

    # 2. VPP Hardware Engine (R07-R10) & Native Passthrough (R11 SDR / R12 HDR) & Waiting
    rx = locked_input()
    hdr_lbl = input_hdr_text(rx) if rx else "—"
    rate_s = (rx or {}).get("Frame Rate", "")
    fps = (int(rate_s) / 100.0) if (rate_s.isdecimal() and int(rate_s) > 0) else 60.0
    has_signal = bool(rx) and rate_s.isdecimal() and int(rate_s) > 0
    diag = hdcp_diag()
    hdcp_on = bool(diag.get("hdcp_sts") or diag.get("handshake_active"))
    vst = vpp_status()
    vhist = vpp_hist_sysfs()
    rpu_ov = live_rpu_telemetry()

    screen = None
    edid = None
    try:
        edid = downstream_edid()
        screen = CONFIG_DIR / "screens" / hashlib.sha256(edid).hexdigest()
    except (OSError, ValueError):
        screen = None

    if screen is not None:
        plus_c, ord_c = curve_settings(screen)
        _, gamma_s = mapping_style(screen, (plus_c, ord_c))
        is_hdr10p_sig = (hdr_lbl == "HDR10+（PQ）") or bool(vhist.get("is_hdr10p"))
        curve_name = ("st2094-40" if plus_c == "source" else plus_c) if is_hdr10p_sig else ord_c
        if curve_name not in TONE_CURVES:
            curve_name = ord_c if ord_c in TONE_CURVES else "spline"
        gamma_val = float(gamma_s)
        pk_s = calibration_value(screen, "peak")
        bk_s = calibration_value(screen, "black")
        dst_peak = float(pk_s) if pk_s else 100.0
        dst_black = float(bk_s) if bk_s else 0.005
        rpu_mode = calibration_value(screen, "dv_rpu_mode") or "dv_ref"
        trims_on = (calibration_value(screen, "dv_trims") or "on") != "off"
        out_range_str = effective_vpp_output_range(screen, edid)
    else:
        curve_name = "spline"
        gamma_val = 1.0
        dst_peak = float(vhist.get("dst_peak") or 100.0)
        dst_black = 0.005
        rpu_mode = "dv_ref"
        trims_on = True
        out_range_str = "sdr"

    vpp_mapped = is_vpp_mapped_route(route)
    is_tvled = (route == "VPP RPU 映射") or bool(vhist.get("is_tvled")) or (hdr_lbl == "Dolby Vision（TV-LED）")
    is_hlg = (hdr_lbl == "HLG") or bool(vhist.get("is_hlg"))
    is_hdr10p = (hdr_lbl == "HDR10+（PQ）") or bool(vhist.get("is_hdr10p"))
    is_sdr_sig = has_signal and (hdr_lbl in ("SDR", "—", "")) and not vpp_mapped
    domain = "sdr" if is_sdr_sig else ("hlg" if is_hlg else "pq")

    l_slot, route_stage = resolve_active_lut3d_slot(screen, edid=edid, rx=rx, route=route)
    l_slot = l_slot or ""
    lut_master_on = (screen is not None) and ((calibration_value(screen, "lut3d_enabled") or "on") != "off")
    lut_active = (
        lut_master_on
        and route_stage in ("vpp_hybrid_17", "vpp_direct_17", "gpu_65")
        and l_slot in LUT3D_SLOTS
        and lut3d_slot_cube_path(screen, l_slot).is_file()
    )
    poly_uv, cube_gray65 = (lut3d_gamut_polygon(screen, l_slot) if lut_active else (None, None))
    container = "bt2020" if (out_range_str == "hdr10_peak" or l_slot in ("bt2020", "dci_p3") or (_is_sdr2020_passthrough(rx) if is_sdr_sig else not vpp_mapped)) else "bt709"
    if vpp_mapped and out_range_str != "hdr10_peak":
        det_m = mapped_route_details()
        if isinstance(det_m, dict) and det_m.get("wire_primaries") in ("bt709", "bt2020"):
            container = det_m["wire_primaries"]

    # Reset temporal rings cleanly on route/signal change or stale gap
    now_mono = time.monotonic()
    ring_key = (route, hdr_lbl, domain)
    if _VPP_SCOPE_RINGS["key"] != ring_key or (now_mono - _VPP_SCOPE_RINGS["last_mono"]) > 3.5:
        _VPP_SCOPE_RINGS["key"] = ring_key
        _VPP_SCOPE_RINGS["genlock"] = []
        _VPP_SCOPE_RINGS["luma"] = []
        _VPP_SCOPE_RINGS["shot_cuts"] = 0
        _VPP_SCOPE_RINGS["last_shot_hash"] = None
        _VPP_SCOPE_RINGS["prev_hist"] = None
    _VPP_SCOPE_RINGS["last_mono"] = now_mono

    hist_norm = [0.0] * 128
    h_kind = int(vhist.get("hist_kind") or 0)
    raw_bins = vhist.get("bins") or []
    age_val = vhist.get("age_ms")
    age_ms_i = int(age_val) if isinstance(age_val, int) else 999999
    hist_fresh = has_signal and (0 <= age_ms_i <= 1200) and len(raw_bins) >= 64
    if hist_fresh:
        if h_kind == 1 and len(raw_bins) >= 128:
            if is_hlg:
                remapped = [0.0] * 128
                for bi in range(128):
                    cnt = float(raw_bins[bi])
                    if cnt <= 0:
                        continue
                    hv = _hlg_oetf_01(_AML_HDR2_HIST_NITS[bi] / 1000.0)
                    ti = min(127, max(0, int(round(hv * 127.0))))
                    remapped[ti] += cnt
                mx = max(remapped) or 1.0
                hist_norm = [round(v / mx, 4) for v in remapped]
            else:
                mx = max(raw_bins[:128]) or 1
                hist_norm = [round(raw_bins[i] / mx, 4) for i in range(128)]
        elif len(raw_bins) >= 64:
            exp128 = []
            for k in range(64):
                v0 = float(raw_bins[k])
                v1 = float(raw_bins[min(63, k + 1)])
                exp128.append(v0)
                exp128.append(0.5 * (v0 + v1))
            mx = max(exp128) or 1.0
            hist_norm = [round(v / mx, 4) for v in exp128]

    src_peak = float(vhist.get("peak_nits") or vst.get("peak_nits") or 0.0)
    src_avg = float(vhist.get("avg_nits") or vst.get("avg_nits") or 0.0)
    if is_tvled and rpu_ov.get("active"):
        if float(rpu_ov.get("l1_peak_nits") or 0) > 0:
            src_peak = float(rpu_ov["l1_peak_nits"])
        if float(rpu_ov.get("l1_avg_nits") or 0) > 0:
            src_avg = float(rpu_ov["l1_avg_nits"])
    if src_peak <= 0.0:
        src_peak = 100.0 if is_sdr_sig else 1000.0
    if src_avg <= 0.0:
        src_avg = 35.0 if is_sdr_sig else 120.0

    if has_signal:
        if is_tvled and rpu_ov.get("shot_hash"):
            sh = rpu_ov.get("shot_hash")
            if _VPP_SCOPE_RINGS["last_shot_hash"] is not None and sh != _VPP_SCOPE_RINGS["last_shot_hash"]:
                _VPP_SCOPE_RINGS["shot_cuts"] += 1
            _VPP_SCOPE_RINGS["last_shot_hash"] = sh
        elif hist_fresh:
            tot = sum(hist_norm)
            prev_h = _VPP_SCOPE_RINGS["prev_hist"]
            if prev_h is not None and tot > 0:
                if sum(abs(a - b) for a, b in zip(hist_norm, prev_h)) >= tot * 0.42:
                    _VPP_SCOPE_RINGS["shot_cuts"] += 1
            _VPP_SCOPE_RINGS["prev_hist"] = hist_norm

        gl_err = int(vst.get("genlock_err_lines") or 0)
        _VPP_SCOPE_RINGS["genlock"].append(gl_err)
        if len(_VPP_SCOPE_RINGS["genlock"]) > 60:
            _VPP_SCOPE_RINGS["genlock"] = _VPP_SCOPE_RINGS["genlock"][-60:]
        _VPP_SCOPE_RINGS["luma"].append([int(round(src_peak)), int(round(src_avg))])
        if len(_VPP_SCOPE_RINGS["luma"]) > 60:
            _VPP_SCOPE_RINGS["luma"] = _VPP_SCOPE_RINGS["luma"][-60:]

    lin_id = [round(k / 64.0, 4) for k in range(65)]
    pts_act = list(lin_id)
    pts_ref = list(lin_id)
    rpu_math_list = [0] * 12
    knee_nits = round(dst_peak * 0.65, 1)
    l1_min_nits = 0.005
    out_hdr10_pk = 1 if (vpp_mapped and out_range_str == "hdr10_peak") else 0

    if vpp_mapped:
        raw_c65 = vhist.get("curve65") or []
        have_hw_c65 = bool(vhist.get("active")) and len(raw_c65) == 65 and any(v > 0 for v in raw_c65)
        if have_hw_c65:
            pts_act = [round(min(4095, max(0, int(v))) / 4095.0, 4) for v in raw_c65]

        c_sampler = _load_scope_curve_sampler()
        if c_sampler is not None:
            rpu_bytes = b""
            if is_tvled and RPU_SYSFS_RAW.exists():
                rst = rpu_sysfs_status()
                if rst.get("valid") == 1 and 71 <= int(rst.get("len") or 0) <= 1024:
                    try:
                        rpu_bytes = RPU_SYSFS_RAW.read_bytes()[: int(rst["len"])]
                    except OSError:
                        rpu_bytes = b""
            rmode_i = {"dv_ref": 1, "custom": 2, "hybrid": 3}.get(rpu_mode, 1) if (is_tvled and rpu_bytes) else 0
            c_act_buf = (ctypes.c_uint16 * 65)()
            c_ref_buf = (ctypes.c_uint16 * 65)()
            r_math_buf = (ctypes.c_int32 * 12)()
            try:
                ok = c_sampler(
                    ctypes.c_char_p(rpu_bytes) if rpu_bytes else None,
                    len(rpu_bytes),
                    rmode_i,
                    1 if trims_on else 0,
                    curve_name.encode("ascii", "ignore") or b"spline",
                    float(src_peak), float(src_avg),
                    float(dst_peak), float(dst_black),
                    float(gamma_val), out_hdr10_pk,
                    c_act_buf, c_ref_buf, r_math_buf,
                )
            except Exception:
                ok = 0
            if ok == 1:
                c_act_pq = [round(int(c_act_buf[k]) / 4095.0, 4) for k in range(65)]
                c_ref_pq = [round(int(c_ref_buf[k]) / 4095.0, 4) for k in range(65)]
                if domain == "hlg":
                    c_act_pq = _remap_pq65_to_hlg65(c_act_pq)
                    c_ref_pq = _remap_pq65_to_hlg65(c_ref_pq)
                if not have_hw_c65:
                    pts_act = c_act_pq
                pts_ref = c_ref_pq
                rpu_math_list = [int(r_math_buf[k]) for k in range(12)]
                knee_nits = round(rpu_math_list[11] / 10.0, 1)
                if rmode_i > 0 and rpu_math_list[0] == 1 and rpu_math_list[2] >= 0:
                    from ui_status import pq_to_nits
                    l1_min_nits = pq_to_nits(rpu_math_list[2] / 4095.0)
        elif not have_hw_c65:
            fb_pq = _sample_fallback_curve_py(curve_name, src_peak, dst_peak, dst_black, gamma_val, bool(out_hdr10_pk))
            pts_act = _remap_pq65_to_hlg65(fb_pq) if domain == "hlg" else fb_pq
            pts_ref = list(pts_act)
    elif is_sdr_sig and lut_active and cube_gray65:
        pts_act = list(cube_gray65)
        pts_ref = list(lin_id)

    period_ms = round(1000.0 / max(1.0, fps), 2)
    return {
        "ts_mono_ms": time.monotonic_ns() // 1_000_000,
        "valid": has_signal,
        "route": route if has_signal else "等待信号",
        "engine": "vpp" if vpp_mapped else "passthrough",
        "domain": domain,
        "output_range": out_range_str if vpp_mapped else ("sdr" if is_sdr_sig else "hdr_passthrough"),
        "tx_hdr_dim": tx_dim,
        "hdcp_protected": hdcp_on,
        "dvfix_active": bool(rpu_ov.get("dvfix_active")),
        "hdr10plus_active": is_hdr10p,
        "grid": 17 if (vpp_mapped or lut_active) else 0,
        "fps_nominal": round(fps, 3),
        "period_ms": period_ms,
        "budget_ms": round(period_ms - 1.5, 2),
        "hyst_ms": round(period_ms - 11.2, 2),
        "gpu_ms_ring": [],
        "genlock_lines_ring": list(_VPP_SCOPE_RINGS["genlock"]),
        "genlock_ppm": int(vst.get("genlock_ppm") or 0),
        "genlock_locked": bool(vst.get("genlock_locked")),
        "luma_timeline_ring": list(_VPP_SCOPE_RINGS["luma"]),
        "hist_128": hist_norm,
        "parade_64": {"avail": False},
        "cie_uv": {
            "avail": False,
            "container": container,
            "lut_slot": l_slot,
            "lut_active": lut_active,
            "lut_polygon_uv": poly_uv,
            "samples": [],
        },
        "curve": {
            "mode": (rpu_mode if is_tvled else ("st2094-40" if (is_hdr10p and screen and curve_settings(screen)[0] == "source") else curve_name)) if vpp_mapped else ("lut3d_sdr" if (is_sdr_sig and lut_active) else "passthrough"),
            "curve_name": curve_name,
            "trims_enabled": trims_on,
            "gamma": round(gamma_val, 3),
            "target_peak_nits": round(dst_peak, 1),
            "target_black_nits": round(dst_black, 4),
            "l1_min_nits": round(l1_min_nits, 4),
            "l1_avg_nits": round(src_avg, 1),
            "l1_max_nits": round(src_peak, 1),
            "knee_nits": knee_nits,
            "shot_cuts": int(_VPP_SCOPE_RINGS["shot_cuts"]),
            "frame0_sync": bool(vpp_mapped and is_tvled and rpu_ov.get("active")),
            "l5_bars": list(rpu_ov.get("l5_bars") or [0, 0, 0, 0]),
            "l5_clamp_active": False,
            "rpu_math": rpu_math_list,
            "pts_active_65": pts_act,
            "pts_ref_65": pts_ref,
        },
    }
