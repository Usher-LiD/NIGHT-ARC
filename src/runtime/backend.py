"""NIGHT ARC settings backends. Commands run directly on the appliance."""
from pathlib import Path
import json
import os
import re
import select
import subprocess
import time
import tempfile
import hashlib
import struct
from decimal import Decimal, InvalidOperation

CONFIG_DIR = Path("/storage/.config/night-arc")
LIPSYNC_STATUS = Path("/run/nac-lipsync.json")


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


def preserve_mapping_across_rehandshake(ttl_sec=25.0):
    if mapping_requested():
        tmp = PRESERVE_MAPPING_UNTIL.with_suffix(".tmp")
        tmp.write_text(f"{time.monotonic() + float(ttl_sec):.3f}\n")
        tmp.replace(PRESERVE_MAPPING_UNTIL)
        return True
    PRESERVE_MAPPING_UNTIL.unlink(missing_ok=True)
    return False


def clear_preserved_mapping():
    PRESERVE_MAPPING_UNTIL.unlink(missing_ok=True)


def consume_preserved_mapping():
    try:
        deadline = float(PRESERVE_MAPPING_UNTIL.read_text().strip())
    except (OSError, ValueError):
        PRESERVE_MAPPING_UNTIL.unlink(missing_ok=True)
        return False
    PRESERVE_MAPPING_UNTIL.unlink(missing_ok=True)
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

def mapping_requested():
    return MAPPING_REQUEST.is_file()

def set_mapping_requested(enabled):
    if enabled:
        if mapping_available():
            if MAPPING_REQUEST.is_file() and not native_mapping_start(): return True
            MAPPING_REQUEST.touch()
            if native_mapping_start():
                try:
                    run("systemd-run","--collect","--unit=night-arc-osd-map-start",
                        "--property=RuntimeMaxSec=20","/bin/sh",
                        str(Path(__file__).with_name("watch-model")),"--from-osd")
                except Exception:
                    MAPPING_REQUEST.unlink(missing_ok=True)
                    raise
            return True
        return False
    else:
        MAPPING_REQUEST.unlink(missing_ok=True)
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
    mapped_active = route == "81³ 映射"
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
            or (mapped_active and live_route.startswith("mapped-"))
            or (route == "原生直通" and live_route.startswith("native-"))
            or route not in ("81³ 映射", "原生直通")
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
        cube_ms = 175 if (mapped_active or mapping_requested() or _edid_override_active()) else 60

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
    return _read_setting(screen,key)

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
    if key=="lldv_depth":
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
        return
    elif key=="gamma":
        if value not in GAMMA_STEPS: raise ValueError("无效的映射选项")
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
            (screen/key).unlink(missing_ok=True)
            return
        value=format(n,"f")
    else:
        raise ValueError("未知画面设置")
    screen.mkdir(parents=True,exist_ok=True)
    _write_setting(screen,key,value)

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


def parse_sink_edid(edid):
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
    mapped_active = route == "81³ 映射"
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
            or (mapped_active and live_route.startswith("mapped-"))
            or (route == "原生直通" and live_route.startswith("native-"))
            or route not in ("81³ 映射", "原生直通")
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
        cube_ms = 175 if (mapped_active or mapping_requested() or _edid_override_active()) else 60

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
    try:
        routes=Path("/sys/class/vfm/map").read_text()
    except OSError:
        return "未知"
    if (re.search(r"\bcube3_v12d1\s*\{\s*vdin0\(1\)\s+amvideo\s*\}",routes)
            or re.search(r"\bdvhdmiin\s*\{\s*dv_vdin\(1\)\s+amvideo\s*\}",routes)):
        return "原生直通"
    return "尚未确认"

def input_policy(rx,hdr):
    rate=rx.get("Frame Rate","")
    if not rate.isdecimal() or not int(rate): return "等待输入锁定"
    if int(rate)>3005: return "直通 · HDMI 超过 30 Hz"
    if rx.get("Dolby Vision","0") not in ("0",""):
        if hdr=="Dolby Vision（TV-LED）": return "TV-LED · 原生直通"
        if hdr=="Dolby Vision（LLDV）":
            return "LLDV 4:2:2 · 可进入映射评估" if mapping_timing_422(rx) else "LLDV · 原生直通"
        return "DV 输入 · 待确认模式"
    if rx.get("HDR EOTF")=="SDR": return "直通 · SDR"
    if rx.get("HDR EOTF")=="SMPTE_ST_2048":
        if hdr=="HDR10+（PQ）":
            if os.environ.get("NAC_HDR10PLUS_QUEUE")=="1" and mapping_timing_422(rx):
                return "HDR10+ · 可进入映射评估"
            return "HDR10+ · 原生直通"
        return "PQ · 可进入映射评估" if hdr=="HDR10（PQ）" and mapping_timing_422(rx) else "PQ · 原生直通"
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
    return rx

MAPPING_DIMENSIONS = frozenset({(3840, 2160), (2560, 1440), (1920, 1080)})

def resolve_output_dimensions(sink, in_w, in_h, *, hz=None, bluray_compat=None):
    """Resolve (out_w, out_h) for a mapping input, honoring 4K->1080p BD compat
    and falling back to 3840x2160 when a 4K sink omits the exact sub-4K movie cadence."""
    if bluray_compat is None:
        bluray_compat = (
            os.environ.get("NAC_BLURAY_1080P_HDR_COMPAT") == "1"
            or bluray_1080p_hdr_compat_enabled()
        )
    parsed = parse_sink_edid(sink) if isinstance(sink, (bytes, bytearray, memoryview)) else sink
    resolutions = (parsed.get("resolutions") or ()) if isinstance(parsed, dict) else ()
    if (in_w, in_h) == (3840, 2160) and bluray_compat:
        if isinstance(parsed, dict) and not parsed.get("supports_4k"):
            has_1080 = any(
                r.get("width") == 1920 and r.get("height") == 1080 and not r.get("interlaced")
                for r in resolutions
            )
            if has_1080:
                return 1920, 1080
    if hz is not None and (in_w, in_h) != (3840, 2160) and resolutions:
        has_exact = any(
            r.get("width") == in_w and r.get("height") == in_h and not r.get("interlaced")
            and abs(float(r.get("refresh_hz", 0.0)) - float(hz)) <= 1.2
            for r in resolutions
        )
        if not has_exact:
            has_4k_hz = any(
                r.get("width") == 3840 and r.get("height") == 2160 and not r.get("interlaced")
                and abs(float(r.get("refresh_hz", 0.0)) - float(hz)) <= 1.2
                for r in resolutions
            )
            if has_4k_hz:
                return 3840, 2160
    return in_w, in_h

def mapping_timing_422(rx):
    rate=rx.get("Frame Rate","")
    h,v=rx.get("Hactive",""),rx.get("Vactive","")
    if not (h.isdecimal() and v.isdecimal() and rate.isdecimal()):
        return False
    return ((int(h),int(v)) in MAPPING_DIMENSIONS and
            rx.get("Interlace")=="0" and 2390<=int(rate)<=3005 and
            rx.get("Color Space")=="1-YUV422")

def supported_mapping_input(rx):
    if not mapping_timing_422(rx) or rx.get("HDR EOTF")!="SMPTE_ST_2048" or rx.get("Dolby Vision")!="0":
        return False
    hdr=input_hdr_text(rx)
    if hdr!="HDR10（PQ）" and not (hdr=="HDR10+（PQ）" and os.environ.get("NAC_HDR10PLUS_QUEUE")=="1"):
        return False
    from hdmi_source import legacy_avi, supported_matrix
    return supported_matrix(legacy_avi()[1])

_GAMUT_CODE_MAP={1:"bt709",2:"dci_p3",3:"bt2020"}
_WIRE_CODE_MAP={1:"bt709",2:"bt2020"}
_GAMUT_LABELS={"bt709":"SDR · BT.709","dci_p3":"SDR · DCI-P3","bt2020":"SDR · BT.2020"}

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
        return None

def mapped_gamut_label(gamut_mode):
    return _GAMUT_LABELS.get(gamut_mode,"")

def mapped_display_status():
    details=mapped_route_details()
    if details is None:
        return ("待确认","待确认")
    peak,black,flags=details["peak"],details["black"],details["flags"]
    return (f"{peak:g} cd/m²"+("（lib 推定）" if flags&1 else ""),
            f"{black:g} cd/m²"+("（lib 推定）" if flags&2 else ""))

def mapping_available():
    endpoint=os.environ.get("NIGHT_ARC_PRESENT_SOCKET")
    if os.environ.get("NIGHT_ARC_LL422_PLAYBACK") == "1":
        if not (endpoint and os.environ.get("NIGHT_ARC_ATTACHED_PLANE")):
            return False
        ready=Path(endpoint).with_suffix(".switchable")
        if not ready.is_file():
            return False
        # The current presenter publishes .route only after its first verified
        # flip and withdraws .switchable on exit. While that request is live
        # the user can always switch back, including between RX status reads.
        if mapping_requested() and display_route()=="81³ 映射":
            return True
        # The T7 can report DV=0 between two valid 4:2:2 LLDV packets.
        # Require a positive identification in this same presenter's session.
        for delay in (0,.012,.024,.031):
            if delay:
                time.sleep(delay)
                if not ready.is_file(): return False
            rx=locked_input()
            if rx:
                if not mapping_timing_422(rx): return False
                if rx.get("Dolby Vision")=="1":
                    hdr=input_hdr_text(rx)
                    if hdr=="Dolby Vision（LLDV）": return ready.is_file()
                    if hdr=="Dolby Vision（TV-LED）": return False
        return False
    if os.environ.get("NIGHT_ARC_MANUAL_TRIAL")=="1":
        if not endpoint or not Path(endpoint).is_socket() or not Path(endpoint).with_suffix(".switchable").is_file():
            return False
        # In the daily movie session the display owner publishes this only
        # after the first GPU-ready packet and revokes it on session teardown.
        if os.environ.get("NIGHT_ARC_FILM_ENTRY")=="1":
            return True
        return display_route()=="81³ 映射" or supported_mapping_input(locked_input())
    return native_mapping_start() and supported_mapping_input(locked_input())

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

def input_hdr_text(rx):
    eotf=rx.get("HDR EOTF","—").replace("SMPTE_ST_2048","PQ")
    if not rx:
        return eotf
    dv=rx.get("Dolby Vision")=="1"
    try:
        hdr=Path("/sys/class/hdmirx/hdmirx0/hdmi_hdr_status").read_text().strip()
    except OSError:
        return "Dolby Vision" if dv else eotf
    # The mode and the InfoFrame summary are separate sysfs reads.
    # During a transition only label formats whose observations agree.
    if dv:
        return {"DolbyVision-Std":"Dolby Vision（TV-LED）",
                "DolbyVision-Lowlatency":"Dolby Vision（LLDV）"}.get(hdr,"Dolby Vision")
    if rx.get("Dolby Vision")=="0" and eotf=="PQ":
        return {"HDR10Plus":"HDR10+（PQ）","HDR10-GAMMA_ST2084":"HDR10（PQ）"}.get(hdr,eotf)
    return eotf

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
    if display_route()=="81³ 映射":
        details=mapped_route_details()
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
        if tx_depth=="8-bit" and ((details and details.get("dither_8bit")) or os.environ.get("NAC_OUTPUT_DEPTH")=="8"):
            tx_depth="8-bit（抖动）"
    return [("HDMI 输入",input_mode),
            ("输入格式",colour_text(rx.get("Color Space","—").split("-")[-1],hdr)),
            ("当前画面","NIGHT ARC 系统设置"),
            ("HDMI 输出",output_mode),
            ("输出格式",colour_text(tx_space,tx_eotf,tx_depth)),
            ("输出色域",tx_gamut),
            ("输入分流",input_policy(rx,hdr))]
