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
VPP_POLICY_ENV = Path("/run/night-arc/vpp-policy.env")
VPP_SYSFS_CFG = Path("/sys/class/amvecm/nac_vpp_cfg")
VPP_SYSFS_STATUS = Path("/sys/class/amvecm/nac_vpp_status")
HDCP_DIAG_SYSFS = Path("/sys/class/hdmirx/hdmirx0/nac_hdcp_diag")
HDCP_SESSION_LATCH = Path("/run/night-arc/hdcp-session-latched")
GPU_FALLBACK_VPP_LATCH = Path("/run/night-arc/gpu-fallback-vpp")
MANUAL_PASSTHROUGH_OVERRIDE = Path("/run/night-arc/manual-passthrough-override")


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
        if default_mapping_mode() == "mapped" and active_mapping_engine() in ("gpu", "vpp"):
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
    mapped_active = route in ("81³ 映射", "VPP 映射")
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
            or (route == "81³ 映射" and live_route.startswith("mapped-") and live_route != "mapped-vpp")
            or (route == "VPP 映射" and live_route == "mapped-vpp")
            or (route == "原生直通" and (live_route.startswith("native-") or live_route == "passthrough"))
            or route not in ("81³ 映射", "VPP 映射", "原生直通")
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
        if route == "VPP 映射" or (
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
        if state.get("profile","422")!="off": overrides.append("LLDV" if state.get("profile")=="ll422" else "DV")
        if state.get("hdr10plus"): overrides.append("HDR10+（含 HDR10）")
        elif state.get("hdr10"): overrides.append("HDR10")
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
        "signal_mode": 0,
        "hdr10p_active": 0,
        "output_range": 0,
        "gamut_mode": 0,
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
        if hdr != "Dolby Vision（LLDV）":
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
    if rx.get("Color Space") != "1-YUV422":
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

    is_lldv_now = hdr_now == "Dolby Vision（LLDV）"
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
                is_lldv=is_lldv_now,
                lldv_depth_pref=eff_depth_pref,
                sdr_gamut_pref=eff_pref,
            )
            mapped_depth = mapped.bit_depth
            if (
                mapped.color_space == "y422"
                and not (is_lldv_now and eff_depth_pref == "10")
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
            pass_fmt = negotiate_passthrough_format(rx_for_pass, parsed, dc_cap_now, out_w, out_h, out_hz)
            gamut_str = "bt2020" if out_range == "hdr10_peak" else (mapped.gamut_mode or "bt2020")
            dither_8bit = 1 if mapped.dither_8bit else 0
            dc_parsed_now = parse_dc_cap(dc_cap_now)
            def _tier_mapped(ref_hz):
                tw, th, thz = resolve_output_mode(parsed, in_w, in_h, hz=ref_hz, interlace=False)
                t_pref = "10" if ((tw, th) != (in_w, in_h) or abs(thz - ref_hz) > 1.2) else lldv_depth_pref
                tm = negotiate_mapped_format(
                    parsed, dc_cap_now, tw, th, thz,
                    is_lldv=is_lldv_now, lldv_depth_pref=t_pref, sdr_gamut_pref=eff_pref,
                )
                td = tm.bit_depth
                if (
                    tm.color_space == "y422"
                    and not (is_lldv_now and t_pref == "10")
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

    ctrl_text = (
        f"enable={vpp_dtm_en} "
        f"lldv_dtm={lldv_dtm_en} "
        f"hdr10p_mode={hdr10p_mode_int} "
        f"output_range={out_range_int} "
        f"adapt_speed={adapt_int} "
        f"genlock={1 if genlock_en else 0} "
        f"dither_8bit={dither_8bit} "
        f"gamut_mode={gamut_mode_int} "
        f"{'' if _in_gpu_film_session() else 'll422_carrier=0 '}"
        f"tx_rgb=-1 "
        f"peak_nits={peak_int}\n"
    )
    global _LAST_VPP_HW_COMMIT
    if vpp_dtm_en == 0 and _in_gpu_film_session() and VPP_SYSFS_CFG.exists():
        try:
            cur_cfg = VPP_SYSFS_CFG.read_text()
            if (
                ("enable=0\n" in cur_cfg or "enable=0 " in cur_cfg)
                and ("lldv_dtm=0\n" in cur_cfg or "lldv_dtm=0 " in cur_cfg)
            ):
                return
        except OSError:
            pass
    raw_blob = None
    blob_digest = None
    builder = _load_vpp_blob_builder()
    if builder is not None:
        buf = ctypes.create_string_buffer(65536)
        try:
            n = builder(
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

    already_synced = False
    cfg_key = str(VPP_SYSFS_CFG)
    if _LAST_VPP_HW_COMMIT == (cfg_key, blob_digest, ctrl_text):
        try:
            cur_cfg = VPP_SYSFS_CFG.read_text()
            if (
                ("blob_ready=1" in cur_cfg or raw_blob is None)
                and (f"enable={vpp_dtm_en}\n" in cur_cfg or f"enable={vpp_dtm_en} " in cur_cfg)
                and (f"lldv_dtm={lldv_dtm_en}\n" in cur_cfg or f"lldv_dtm={lldv_dtm_en} " in cur_cfg)
            ):
                already_synced = True
        except OSError:
            already_synced = False

    if not already_synced:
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


def display_route():
    endpoint=os.environ.get("NIGHT_ARC_PRESENT_SOCKET")
    if endpoint and Path(endpoint).with_suffix(".route").is_file():
        if Path(endpoint).is_socket(): return "81³ 映射"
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
                if actual==crtc and fb in buffers: return "81³ 映射"
            except (OSError,ValueError):
                pass
        return "送显状态待确认"
    vpp = vpp_status()
    if vpp.get("active") == 1:
        return "VPP 映射"
    if (mapping_requested() and not _in_gpu_film_session()
            and not _in_unhosted_select_film() and active_mapping_engine() == "vpp"
            and VPP_SYSFS_CFG.exists()):
        sync_vpp_hardware()
        if vpp_status().get("active") == 1:
            return "VPP 映射"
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
                return "VPP 映射"
        return "原生直通"
    return "尚未确认"

def input_policy(rx,hdr):
    rate=rx.get("Frame Rate","")
    if not rate.isdecimal() or not int(rate): return "等待输入锁定"
    if int(rate)>3005: return "直通 · HDMI 超过 30 Hz"
    if rx.get("Dolby Vision","0") not in ("0","") or hdr.startswith("Dolby Vision"):
        if hdr=="Dolby Vision（TV-LED）": return "TV-LED · 原生直通"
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
        if len(data)==21:
            g_code,w_code,dither,_=struct.unpack_from("=4B",data,17)
            gamut_mode=_GAMUT_CODE_MAP.get(g_code)
            wire_primaries=_WIRE_CODE_MAP.get(w_code)
            dither_8bit=bool(dither)
        return dict(peak=peak,black=black,flags=flags,gamut_mode=gamut_mode,
                    wire_primaries=wire_primaries,dither_8bit=dither_8bit)
    except (OSError,ValueError,struct.error):
        pass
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
                    is_lldv_now = input_hdr_text(rx) == "Dolby Vision（LLDV）"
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
                        is_lldv=is_lldv_now,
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
        if mapping_requested() and display_route()=="81³ 映射":
            return True
        for delay in (0,.012,.024,.031):
            if delay:
                time.sleep(delay)
                if not ready.is_file(): return False
            rx=locked_input()
            if rx:
                if not mapping_timing_422(rx): return False
                if rx.get("Dolby Vision") in ("1","2"):
                    hdr=input_hdr_text(rx)
                    if hdr=="Dolby Vision（LLDV）": return ready.is_file()
                    if hdr=="Dolby Vision（TV-LED）": return False
        return False
    if os.environ.get("NIGHT_ARC_MANUAL_TRIAL")=="1":
        if not endpoint or not Path(endpoint).is_socket() or not Path(endpoint).with_suffix(".switchable").is_file():
            return False
        if os.environ.get("NIGHT_ARC_FILM_ENTRY")=="1":
            return True
        return display_route()=="81³ 映射" or supported_mapping_input(locked_input())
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
            if (os.environ.get("NIGHT_ARC_LL422_PLAYER") and mapping_timing_422(rx)
                    and input_hdr_text(rx)=="Dolby Vision（LLDV）"):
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
    if route in ("81³ 映射","VPP 映射"):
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
        if tx_depth=="8-bit" and ((details and details.get("dither_8bit")) or (route=="81³ 映射" and os.environ.get("NAC_OUTPUT_DEPTH")=="8")):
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
