"""Independent HDMI settings screen. DRM is owned by settings-display."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import functools
from http.client import HTTPConnection
import json
import re
import mmap
import os
import select
import struct
import subprocess
import sys
import time

from PIL import Image, ImageDraw, ImageFont
import backend
from backend import connections, connect_wifi, devices, run, ssh, status, technologies
from backend import bluetooth_discovery, stop_discovery, pair_bluetooth
from backend import edid_status, display_route
from backend import mapping_requested, set_mapping_requested, mapping_available, native_mapping_start
from backend import calibration_path, calibration_value, save_calibration, mapping_style, TONE_CURVES, GAMMA_STEPS
from backend import mapped_display_status
from backend import LLDV_DEPTH_OPTIONS, SDR_GAMUT_OPTIONS, CURVE_CHOICES, input_curve_key
from backend import cec_lipsync_enabled, set_cec_lipsync
from backend import bluray_1080p_hdr_compat_enabled, set_bluray_1080p_hdr_compat, suggested_audio_delay_text
from decimal import Decimal
import ui_language

ROOT=Path(__file__).resolve().parent
TABS=["当前状态","画面处理","系统设置"]
SYSTEM_PAGES=("网络","连接","蓝牙","服务","语言","重启")
ENTER={28,96,352,353}
BACK={1,158,174}
KEYS={**dict(zip(range(2,14),"1234567890-=")),**dict(zip(range(16,28),"qwertyuiop[]")),
      **dict(zip(range(30,42),"asdfghjkl;'"+chr(96))),43:chr(92),**dict(zip(range(44,54),"zxcvbnm,./")),57:" "}
SHIFT=str.maketrans("1234567890-=[];'/,.\x60\\","!@#$%^&*()_+{}:\"?<>~|")
EVENT=struct.Struct("llHHi")

CALIBRATION_STEPS={
    "peak": "25 35 48 60 75 85 100 120 150 200 250 300 400 500 600 800 1000 1500".split(),
    "black": "0 0.001 0.002 0.003 0.005 0.008 0.01 0.02 0.03 0.05 0.1 0.2 0.5".split(),
}
EDID_SWITCH="EDID 注入 DV"
DV_EDID_OPTIONS=getattr(backend,"DV_EDID_OPTIONS",{"tvled":"TV-LED","ll422":"LLDV","off":"关闭"})
HDR_SWITCHES={"EDID 注入 HDR10":"hdr10","EDID 注入 HDR10+":"hdr10plus"}
DEFAULT_MAPPING_SWITCH="默认处理模式"
DEFAULT_MAPPING_OPTIONS=getattr(backend,"DEFAULT_MAPPING_OPTIONS",{"passthrough":"原生直通","mapped":"自动映射"})
DV_RPU_MODE_SWITCH="杜比 RPU 模式"
DV_RPU_MODE_OPTIONS=getattr(backend,"DV_RPU_MODES",{"dv_ref":"杜比基准","custom":"自选曲线","hybrid":"混合旗舰"})
DV_TRIMS_SWITCH="调色师微调（L2/L8）"
DV_TRIMS_OPTIONS=getattr(backend,"DV_TRIMS_OPTIONS",{"on":"开启","off":"关闭"})
DEPTH_SWITCH="杜比映射输出位深"
GAMUT_SWITCH="映射输出色域"
LUT3D_SWITCH="3D-LUT 校色"
LUT3D_FILE_SWITCH="3D-LUT 校色表"
LUT3D_SLOTS=getattr(backend,"LUT3D_SLOTS",("bt709","dci_p3","bt2020"))
LUT3D_SLOT_LABELS=getattr(backend,"LUT3D_SLOT_LABELS",{"bt709":"BT.709","dci_p3":"DCI-P3","bt2020":"BT.2020"})
LUT3D_SLOT_ROW_NAMES={"bt709":"BT.709 校色表","dci_p3":"DCI-P3 校色表","bt2020":"BT.2020 校色表"}
LUT3D_SLOT_GAMMA_NAMES={"bt709":"BT.709 Gamma 基准","dci_p3":"DCI-P3 Gamma 基准","bt2020":"BT.2020 Gamma 基准"}
LUT3D_TRC_KEYS=frozenset({"lut3d_trc","lut3d_bt709_trc","lut3d_dci_p3_trc","lut3d_bt2020_trc"})
LUT3D_ENABLED_OPTIONS=getattr(backend,"LUT3D_ENABLED_OPTIONS",{"on":"开启","off":"关闭"})
LUT3D_TRC_OPTIONS=getattr(backend,"LUT3D_TRC_OPTIONS",{"auto":"自动识别","bt1886":"BT.1886","gamma22":"Gamma 2.2","gamma24":"Gamma 2.4"})
LUT3D_TRC_LABELS=getattr(backend,"LUT3D_TRC_LABELS",{"bt1886":"BT.1886","gamma22":"Gamma 2.2","gamma24":"Gamma 2.4"})
BD_COMPAT_SWITCH="碟机 1080p HDR 兼容"
SYNC_SWITCH="音画同步（CEC+EDID）"
OSD_SCOPE_SWITCH="实时光影示波器"
OSD_SCOPE_OPTIONS=getattr(backend,"OSD_SCOPE_OPTIONS",{"off":"关闭","status":"状态栏展开","mini_hud":"观影迷你浮窗"})
VPP_LOW_LATENCY_SWITCH="VPP 低延迟模式"
VPP_OUTPUT_RANGE_SWITCH="VPP 输出动态范围"
VPP_HIGHLIGHT_COLOR_SWITCH="高光色彩倾向"
VPP_ADAPT_SPEED_SWITCH="动态适应速度"
VPP_GENLOCK_SWITCH="帧率同步锁相 (Genlock)"
VPP_LOW_LATENCY_OPTIONS={"auto":"自动（97³ / 81³ 优先）","auto_allm":"自动（含 ALLM 游戏联动）","force":"强制开启"}
VPP_LOW_LATENCY_HINTS={
    "auto":"非加密 ≤30p 电影走 Mali 97³ (≤25p) / 81³ 精算；高帧率 50/60p、HDCP 加密、HLG 等自动切换 VPP 硬件低延迟处理",
    "auto_allm":"除自动兜底外，识别主机/PC 游戏 ALLM 信号时自动切入 ~8ms VPP 超低延迟模式",
    "force":"所有格式强制走 VPP 硬件引擎，零 GPU 负载、超低延迟",
}
VPP_OUTPUT_RANGE_OPTIONS={"sdr":"SDR（投影标准）","hdr10_peak":"HDR10 限峰（电视高亮）"}
VPP_HIGHLIGHT_COLOR_OPTIONS={"vivid":"鲜艳保色","natural":"电影自然","film":"胶片通透"}
VPP_ADAPT_SPEED_OPTIONS={"normal":"标准","calm":"沉稳防闪烁","fast":"敏捷响应"}
_STATUS_META_KEYS=frozenset({"engine","vpp_active","vpp_mode","hdcp","allm","vpp_genlock_status","sink_hdr10_pq"})
VIDEO_SWITCHES={"映射开关":("逐帧映射","原生直通"),
                DEFAULT_MAPPING_SWITCH:(DEFAULT_MAPPING_OPTIONS["mapped"],DEFAULT_MAPPING_OPTIONS["passthrough"]),
                DV_TRIMS_SWITCH:("开启","关闭"),
                BD_COMPAT_SWITCH:("开启","关闭"),
                SYNC_SWITCH:("开启","关闭"),
                VPP_GENLOCK_SWITCH:("开启","关闭"),
                LUT3D_SWITCH:("开启","关闭"),
                **{name:("开启","关闭") for name in HDR_SWITCHES},
                DEPTH_SWITCH:tuple(LLDV_DEPTH_OPTIONS.values())}
VIDEO_OPTIONS=(("curve_choice","映射曲线"),("gamma","Gamma 修正"),("peak","幕面亮度峰值"),("black","幕面黑位亮度"))
CURVE_HINTS={
    "spline":"场景自适应（默认）", "bt2390":"高光平滑收拢",
    "mobius":"保留近黑比例", "bt2446a":"HDR 转 SDR 标准法",
    "st2094-40":"贝塞尔曲线", "st2094-10":"兼顾场景平均亮度",
    "reinhard":"渐进压缩亮部", "hable":"电影感明暗过渡",
    "gamma":"幂函数压缩", "linear":"按感知亮度缩放",
    "linearlight":"按实际亮度缩放", "clip":"超限直接截断",
}

def _backend_str(name,default=""):
    fn=getattr(backend,name,None)
    if callable(fn):
        try:
            val=fn()
            if isinstance(val,str): return val
        except (OSError,ValueError):
            pass
    return default

def _backend_bool(name,default=False):
    fn=getattr(backend,name,None)
    if callable(fn):
        try:
            val=fn()
            if isinstance(val,bool): return val
        except (OSError,ValueError):
            pass
    return default

def vpp_low_latency_mode_value():
    val=_backend_str("vpp_low_latency_mode","auto")
    return val if val in VPP_LOW_LATENCY_OPTIONS else "auto"

def osd_scope_mode_value():
    val=_backend_str("osd_scope_mode","off")
    return val if val in OSD_SCOPE_OPTIONS else "off"

def set_osd_scope_mode_value(mode):
    fn=getattr(backend,"set_osd_scope_mode",None)
    if not callable(fn): raise ValueError("当前固件不支持实时示波器设置")
    return fn(mode)

def set_vpp_low_latency_mode_value(mode):
    fn=getattr(backend,"set_vpp_low_latency_mode",None)
    if not callable(fn): raise ValueError("当前固件不支持 VPP 低延迟模式")
    return fn(mode)

def vpp_genlock_value():
    return _backend_bool("vpp_genlock_enabled",True)

def set_vpp_genlock_value(enabled):
    fn=getattr(backend,"set_vpp_genlock",None)
    if not callable(fn): raise ValueError("当前固件不支持 Genlock 设置")
    return fn(enabled)

def vpp_engine_active_value():
    fn=getattr(backend,"vpp_engine_active",None)
    if callable(fn):
        try:
            val=fn()
            if isinstance(val,bool): return val
        except (OSError,ValueError):
            pass
    return display_route() in ("VPP 映射", "VPP RPU 映射")

def sink_supports_hdr10_pq_value():
    fn=getattr(backend,"sink_supports_hdr10_pq",None)
    if callable(fn):
        try:
            val=fn()
            if isinstance(val,bool): return val
        except (OSError,ValueError):
            pass
    try:
        return "PQ" in backend.sink_capabilities(backend.downstream_edid())
    except (OSError,ValueError):
        return False

def effective_vpp_output_range_value(screen):
    fn=getattr(backend,"effective_vpp_output_range",None)
    if callable(fn):
        try:
            val=fn(screen)
            if isinstance(val,str) and val in VPP_OUTPUT_RANGE_OPTIONS: return val
        except (OSError,ValueError):
            pass
    raw=calibration_value(screen,"vpp_output_range") or "sdr"
    if raw=="hdr10_peak" and sink_supports_hdr10_pq_value():
        return "hdr10_peak"
    return "sdr"

def save_vpp_output_range(screen,value):
    if value=="hdr10_peak" and not sink_supports_hdr10_pq_value():
        raise ValueError("当前显示设备不支持 HDR10 PQ，已锁定 SDR")
    return save_calibration(screen,"vpp_output_range",value)

def hdcp_status_value():
    return _backend_str("hdcp_status_text","") or "—"

def vpp_genlock_status_value():
    return _backend_str("vpp_genlock_status_text","") or "—"

def lut3d_status_value(screen=None):
    fn=getattr(backend,"lut3d_status",None)
    if callable(fn):
        try:
            val=fn(screen)
            if isinstance(val,dict): return val
        except (OSError,ValueError):
            pass
    empty_slots={s:{"slot":s,"label":LUT3D_SLOT_LABELS[s],"present":False,"name":"","grid":0,"trc":"auto",
                    "effective_trc":"bt1886","detected_trc":"bt1886","detected_auto":False,"detected_gamut":""}
                 for s in LUT3D_SLOTS}
    return {"present":False,"any_present":False,"bound_count":0,"bound_slots":[],"enabled":False,
            "master_enabled":True,"target_slot":"bt709","focus_slot":"bt709","route_stage":"waiting_signal",
            "slots":empty_slots,"name":"","grid":0,"trc":"auto","effective_trc":"bt1886",
            "detected_trc":"bt1886","detected_auto":False,"active_engine_mode":"off","catalog":[]}

def lut3d_route_banner(info):
    tslot=info.get("target_slot")
    tlabel=LUT3D_SLOT_LABELS.get(tslot,"")
    stage=info.get("route_stage") or ""
    if stage=="bypassed_hdr10_peak":
        return "当前信号：HDR10 限峰（自动旁路）"
    if stage=="bypassed_hdr_passthrough":
        return "当前信号：HDR 原生直通（自动旁路）"
    if stage=="vpp_direct_17" and tlabel:
        return f"当前调用：{tlabel}（SDR 直通）"
    if stage in ("gpu_65","vpp_hybrid_17") and tlabel:
        return f"当前调用：{tlabel}（动态映射）"
    return "等待信号锁定 · 按色域自动匹配"

def lut3d_file_summary(info):
    bound=int(info.get("bound_count") or 0)
    if bound<=0:
        cat=info.get("catalog") or []
        return f"未导入（发现 {len(cat)} 份）" if cat else "未导入"
    if not info.get("master_enabled",True):
        return f"已关闭 · 已绑 {bound} 槽"
    mode=info.get("active_engine_mode") or "off"
    tslot=info.get("target_slot")
    tlabel=LUT3D_SLOT_LABELS.get(tslot,"")
    if mode=="vpp_direct_17" and tlabel:
        return f"{tlabel} 直通生效 · {bound} 槽"
    if mode in ("gpu_65","vpp_hybrid_17") and tlabel:
        return f"{tlabel} 映射生效 · {bound} 槽"
    if mode=="slot_empty" and tlabel:
        return f"{tlabel} 未导入 · 已绑 {bound} 槽"
    if mode=="bypassed_hdr_passthrough":
        return f"HDR 直通旁路 · {bound} 槽"
    if mode=="bypassed_hdr10_peak":
        return f"HDR10 限峰旁路 · {bound} 槽"
    return f"已就绪 · 已绑 {bound} 槽"

def lut3d_slot_picker_options(screen,slot):
    if slot not in LUT3D_SLOTS:
        raise ValueError("无效的 3D-LUT 色域槽位")
    info=lut3d_status_value(screen)
    sinfo=(info.get("slots") or {}).get(slot) or {}
    opts=[f"import:{slot}:{item['path']}" for item in (info.get("catalog") or []) if item.get("path")]
    if sinfo.get("present"):
        opts.append(f"clear:{slot}")
    return opts,info

def lut3d_picker_options(screen,slot=None):
    info=lut3d_status_value(screen)
    eff_slot=slot if slot in LUT3D_SLOTS else (info.get("focus_slot") or info.get("target_slot") or "bt2020")
    if eff_slot not in LUT3D_SLOTS:
        eff_slot="bt2020"
    sinfo=(info.get("slots") or {}).get(eff_slot) or {}
    opts=[f"import:{eff_slot}:{item['path']}" for item in (info.get("catalog") or []) if item.get("path")]
    if sinfo.get("present"):
        opts.extend([f"trc:{eff_slot}:auto",f"trc:{eff_slot}:bt1886",f"trc:{eff_slot}:gamma22",f"trc:{eff_slot}:gamma24",f"clear:{eff_slot}"])
    return opts,info

def apply_lut3d_picker_choice(screen,choice_val):
    if choice_val.startswith("import:"):
        rest=choice_val[7:]
        slot=None
        for cand in LUT3D_SLOTS:
            if rest.startswith(cand+":"):
                slot=cand
                rest=rest[len(cand)+1:]
                break
        fn=getattr(backend,"import_screen_lut3d_from_path",None)
        if not callable(fn): raise ValueError("当前固件不支持 3D-LUT 导入")
        try:
            return fn(screen,rest,slot=slot)
        except TypeError:
            return fn(screen,rest)
    if choice_val.startswith("trc:"):
        rest=choice_val[4:]
        slot=None
        for cand in LUT3D_SLOTS:
            if rest.startswith(cand+":"):
                slot=cand
                rest=rest[len(cand)+1:]
                break
        key=f"lut3d_{slot}_trc" if slot in LUT3D_SLOTS else "lut3d_trc"
        return save_calibration(screen,key,rest)
    if choice_val=="clear" or choice_val.startswith("clear:"):
        slot=choice_val[6:] if choice_val.startswith("clear:") else None
        fn=getattr(backend,"clear_screen_lut3d",None)
        if not callable(fn): raise ValueError("当前固件不支持清除 3D-LUT")
        try:
            return fn(screen,slot=slot)
        except TypeError:
            return fn(screen)
    raise ValueError("未知 3D-LUT 操作")

def lut3d_detail_rows():
    try:
        screen=calibration_path()
    except (OSError,ValueError):
        return [(LUT3D_SWITCH,"等待EDID",None)]+[(LUT3D_SLOT_ROW_NAMES[s],"等待EDID",None) for s in LUT3D_SLOTS]
    info=lut3d_status_value(screen)
    any_p=bool(info.get("any_present"))
    master_on=bool(info.get("master_enabled",True))
    tslot=info.get("target_slot")
    mode=info.get("active_engine_mode") or "off"
    rows=[
        (LUT3D_SWITCH,("开启" if master_on else "关闭") if any_p else "未导入",("lut3d_enabled",screen) if any_p else None),
    ]
    slots=info.get("slots") or {}
    for s in LUT3D_SLOTS:
        sinfo=slots.get(s) or {}
        row_title=LUT3D_SLOT_ROW_NAMES[s]
        if sinfo.get("present"):
            name=str(sinfo.get("name") or f"lut3d_{s}.cube")
            stem=name[:-5] if name.lower().endswith(".cube") else name
            grid=sinfo.get("grid") or 0
            summary=f"{stem} · {grid}³" if grid else stem
            if tslot==s and mode in ("vpp_direct_17","gpu_65","vpp_hybrid_17"):
                summary="● "+summary
            rows.append((row_title,summary,f"lut3d_slot:{s}"))
            trc_key=f"lut3d_{s}_trc"
            trc_val=sinfo.get("trc") or "auto"
            rows.append((LUT3D_SLOT_GAMMA_NAMES[s],option_text(trc_key,trc_val,slot_info=sinfo),trc_key))
        else:
            empty_label="未导入（当前调用）" if tslot==s else "未导入"
            rows.append((row_title,empty_label,f"lut3d_slot:{s}"))
    return rows

def is_tvled_live_input():
    try:
        route_now = display_route()
        if route_now in ("97³ RPU 映射", "81³ RPU 映射", "VPP RPU 映射"):
            return True
        if os.environ.get("NIGHT_ARC_FILM_ENTRY") == "1" or backend._in_unhosted_select_film():
            return False
        if backend._in_gpu_film_session():
            return bool(backend.live_rpu_telemetry().get("active"))
        if backend.live_rpu_telemetry().get("active"):
            return True
        rx = backend.locked_input()
        if rx and backend.input_hdr_text(rx) == "Dolby Vision（TV-LED）":
            return True
    except (OSError, ValueError):
        pass
    return False

def option_text(key,value,slot_info=None):
    if key=="hdr10plus_choice" and value=="source": return CURVE_CHOICES[value]
    if key in ("ordinary_curve","hdr10plus_choice") and value in CURVE_HINTS:
        return f"{TONE_CURVES[value]} · {CURVE_HINTS[value]}"
    if key=="dv_rpu_mode": return DV_RPU_MODE_OPTIONS.get(value,value)
    if key=="edid_switch": return DV_EDID_OPTIONS.get(value,value)
    if key=="sdr_gamut": return SDR_GAMUT_OPTIONS.get(value,value)
    if key=="vpp_low_latency_mode": return VPP_LOW_LATENCY_OPTIONS.get(value,value)
    if key=="vpp_output_range": return VPP_OUTPUT_RANGE_OPTIONS.get(value,value)
    if key=="vpp_highlight_color": return VPP_HIGHLIGHT_COLOR_OPTIONS.get(value,value)
    if key=="vpp_adapt_speed": return VPP_ADAPT_SPEED_OPTIONS.get(value,value)
    if key=="osd_scope_mode": return OSD_SCOPE_OPTIONS.get(value,value)
    if key in LUT3D_TRC_KEYS:
        if value=="auto":
            if slot_info is None:
                info=lut3d_status_value()
                slot=key[6:-4] if key.startswith("lut3d_") and key.endswith("_trc") and key!="lut3d_trc" else info.get("focus_slot")
                slot_info=(info.get("slots") or {}).get(slot) or info
            det=LUT3D_TRC_LABELS.get((slot_info or {}).get("detected_trc","bt1886"),"BT.1886")
            return f"自动识别（{det}）"
        return LUT3D_TRC_LABELS.get(value,value)
    if key=="lut3d_select" or (isinstance(key,str) and key.startswith("lut3d_slot:")):
        if isinstance(value,str) and value.startswith("import:"):
            rest=value[7:]
            for cand in LUT3D_SLOTS:
                if rest.startswith(cand+":"):
                    rest=rest[len(cand)+1:]
                    break
            p_name=Path(rest).name
            stem=p_name[:-5] if p_name.lower().endswith(".cube") else p_name
            return f"导入：{stem}"
        if isinstance(value,str) and value.startswith("trc:"):
            parts=value.split(":")
            t_val=parts[-1]
            t_slot=parts[1] if len(parts)==3 else None
            if t_val=="auto":
                info=lut3d_status_value()
                sinfo=((info.get("slots") or {}).get(t_slot) if t_slot else None) or info
                det=LUT3D_TRC_LABELS.get(sinfo.get("detected_trc","bt1886"),"BT.1886")
                return f"基准：自动（{det}）"
            return f"基准：{LUT3D_TRC_LABELS.get(t_val,t_val)}"
        if value=="clear" or (isinstance(value,str) and value.startswith("clear:")):
            return "清除此槽位校色表"
    if key in CALIBRATION_STEPS: return value+" cd/m²" if value else "未标定"
    return value
EDIT_LABELS={"password":"Wi-Fi 密码","dns":"DNS 服务器","ipv4":"IPv4 地址、子网掩码、网关"}

def video_rows():
    available=mapping_available()
    vpp_active=vpp_engine_active_value()
    vpp_mode=vpp_low_latency_mode_value()
    tvled_now=is_tvled_live_input()
    rows=[
        ("映射开关","逐帧映射" if available and mapping_requested() and (vpp_active or not native_mapping_start()) else "原生直通","mapping_request" if available else "bypass_only"),
        (VPP_LOW_LATENCY_SWITCH,VPP_LOW_LATENCY_OPTIONS.get(vpp_mode,VPP_LOW_LATENCY_OPTIONS["auto"]),"vpp_low_latency_mode"),
    ]
    try:
        screen=calibration_path()
        def_map=calibration_value(screen,"default_mapping") or "passthrough"
        rows.insert(1,(DEFAULT_MAPPING_SWITCH,DEFAULT_MAPPING_OPTIONS.get(def_map,DEFAULT_MAPPING_OPTIONS["passthrough"]),("default_mapping",screen)))
        rpu_mode=calibration_value(screen,"dv_rpu_mode") or "dv_ref"
        if rpu_mode not in DV_RPU_MODE_OPTIONS:
            rpu_mode="dv_ref"
        if tvled_now:
            trims_on=(calibration_value(screen,"dv_trims") or "on")!="off"
            rows.append((DV_RPU_MODE_SWITCH,DV_RPU_MODE_OPTIONS[rpu_mode],"dv_rpu_mode"))
            rows.append((DV_TRIMS_SWITCH,"开启" if trims_on else "关闭",("dv_trims",screen)))
        curve_key=input_curve_key()
        values={curve_key:option_text(curve_key,calibration_value(screen,curve_key)),"gamma":mapping_style(screen)[1]}
        for key,label in VIDEO_OPTIONS:
            if key=="curve_choice":
                if tvled_now and rpu_mode=="dv_ref":
                    rows.append((label,"由杜比基准接管",None))
                    continue
                key=curve_key
            rows.append((label,values[key] if key in values else calibration_value(screen,key) or "未标定",key))
        gamut_locked=False
        if vpp_active:
            pq_ok=sink_supports_hdr10_pq_value()
            eff_range=effective_vpp_output_range_value(screen)
            rows.append((VPP_OUTPUT_RANGE_SWITCH,VPP_OUTPUT_RANGE_OPTIONS.get(eff_range,VPP_OUTPUT_RANGE_OPTIONS["sdr"]),"vpp_output_range" if pq_ok else None))
            hl_color=calibration_value(screen,"vpp_highlight_color") or "natural"
            rows.append((VPP_HIGHLIGHT_COLOR_SWITCH,VPP_HIGHLIGHT_COLOR_OPTIONS.get(hl_color,VPP_HIGHLIGHT_COLOR_OPTIONS["natural"]),"vpp_highlight_color"))
            if tvled_now:
                rows.append((VPP_ADAPT_SPEED_SWITCH,"由 RPU 帧级切镜接管",None))
            else:
                adapt=calibration_value(screen,"vpp_adapt_speed") or "normal"
                rows.append((VPP_ADAPT_SPEED_SWITCH,VPP_ADAPT_SPEED_OPTIONS.get(adapt,VPP_ADAPT_SPEED_OPTIONS["normal"]),"vpp_adapt_speed"))
            rows.append((VPP_GENLOCK_SWITCH,"开启" if vpp_genlock_value() else "关闭","vpp_genlock"))
            gamut_locked=(eff_range=="hdr10_peak")
        else:
            depth=calibration_value(screen,"lldv_depth") or "auto"
            rows.append((DEPTH_SWITCH,LLDV_DEPTH_OPTIONS.get(depth,LLDV_DEPTH_OPTIONS["10"]),("lldv_depth",screen)))
        if gamut_locked:
            rows.append((GAMUT_SWITCH,"BT.2020（HDR10 固定）",None))
        else:
            gamut=calibration_value(screen,"sdr_gamut") or "auto"
            rows.append((GAMUT_SWITCH,SDR_GAMUT_OPTIONS.get(gamut,SDR_GAMUT_OPTIONS["auto"]),"sdr_gamut"))
        lut_info=lut3d_status_value(screen)
        if not lut_info.get("any_present"):
            rows.append((LUT3D_SWITCH,"未导入",None))
        elif gamut_locked:
            rows.append((LUT3D_SWITCH,"自动旁路（HDR10 限峰）",None))
        else:
            rows.append((LUT3D_SWITCH,"开启" if lut_info.get("master_enabled",True) else "关闭",("lut3d_enabled",screen)))
        rows.append((LUT3D_FILE_SWITCH,lut3d_file_summary(lut_info),("lut3d_menu",LUT3D_FILE_SWITCH)))
    except (OSError,ValueError):
        rows.insert(1,(DEFAULT_MAPPING_SWITCH,"等待EDID",None))
        labels=[label for _,label in VIDEO_OPTIONS]
        fallback=[(label,"等待EDID",None) for label in labels]
        if vpp_active:
            fallback.extend([
                (VPP_OUTPUT_RANGE_SWITCH,"等待EDID",None),
                (VPP_HIGHLIGHT_COLOR_SWITCH,"等待EDID",None),
                (VPP_ADAPT_SPEED_SWITCH,"等待EDID",None),
                (VPP_GENLOCK_SWITCH,"开启" if vpp_genlock_value() else "关闭","vpp_genlock"),
            ])
        else:
            fallback.append((DEPTH_SWITCH,"等待EDID",None))
        fallback.append((GAMUT_SWITCH,"等待EDID",None))
        fallback.append((LUT3D_SWITCH,"等待EDID",None))
        fallback.append((LUT3D_FILE_SWITCH,"等待EDID",None))
        return rows+fallback
    return rows

def command(*args):
    return functools.partial(run,*args)

def edid_request(mode=None):
    # The web service owns both EDID banks and can finish a handshake even
    # when the HDMI mode change replaces this overlay process.
    conn=HTTPConnection("127.0.0.1",80,timeout=4 if mode is None else 90)
    try:
        if mode is None:
            conn.request("GET","/api/dv-edid")
        else:
            action,value=mode if isinstance(mode,tuple) else ("dv-edid-test",mode)
            conn.request("POST","/api/action",json.dumps({"action":action,"value":value}),
                         {"Content-Type":"application/json"})
        response=conn.getresponse()
        result=json.load(response)
        if response.status!=200:
            raise ValueError(result.get("error","EDID 服务不可用"))
        return result
    finally:
        conn.close()

def edid_row(state):
    phase=state.get("phase")
    prof=state.get("profile")
    if phase=="on" and prof=="tvled":
        label_val="TV-LED（已降级 LLDV）" if state.get("dvfixActive") else "TV-LED"
        return EDID_SWITCH,label_val,"edid_switch"
    if phase=="on" and prof=="ll422":
        return EDID_SWITCH,"LLDV","edid_switch"
    if phase in ("recover","on") and prof!="off":
        return EDID_SWITCH,"恢复原 EDID","edid_restore"
    capability=state.get("manual422") if phase in ("off","on") else None
    if capability in ("available","native"):
        return EDID_SWITCH,"关闭","edid_switch"
    return EDID_SWITCH,"等待EDID",None

def hdr_rows(state):
    for label,key in HDR_SWITCHES.items():
        item=state.get(key,{})
        capability=item.get("capability")
        if capability=="native":
            yield label,"显示设备已支持",None
        elif capability=="available":
            yield label,"开启" if item.get("enabled") else "关闭","hdr_switch"
        else:
            yield label,"等待EDID",None

def reboot_device():
    run("systemctl","--no-block","reboot")

_DEFAULT_CONFIG_DIR = Path("/storage/.config/night-arc")

def set_bluray_compat_request(enabled):
    if backend.CONFIG_DIR != _DEFAULT_CONFIG_DIR:
        set_bluray_1080p_hdr_compat(enabled)
        return {"ok": True}
    try:
        return edid_request(("bluray-1080p-hdr-compat", enabled))
    except OSError:
        set_bluray_1080p_hdr_compat(enabled)
        return {"ok": True}

def set_cec_lipsync_request(enabled):
    if backend.CONFIG_DIR != _DEFAULT_CONFIG_DIR:
        set_cec_lipsync(enabled)
        return {"ok": True}
    try:
        return edid_request(("cec-lipsync", enabled))
    except OSError:
        set_cec_lipsync(enabled)
        return {"ok": True}

def set_vpp_low_latency_request(mode):
    if backend.CONFIG_DIR != _DEFAULT_CONFIG_DIR:
        set_vpp_low_latency_mode_value(mode)
        return {"ok": True}
    try:
        return edid_request(("vpp-low-latency", mode))
    except OSError:
        set_vpp_low_latency_mode_value(mode)
        return {"ok": True}

def set_osd_scope_mode_request(mode):
    if backend.CONFIG_DIR != _DEFAULT_CONFIG_DIR:
        set_osd_scope_mode_value(mode)
        return {"ok": True}
    try:
        return edid_request(("osd_scope_mode", mode))
    except OSError:
        set_osd_scope_mode_value(mode)
        return {"ok": True}

def toggle_power():
    powered="Powered: yes" in run("bluetoothctl","show")
    return ("蓝牙电源","开启" if powered else "关闭",command("bluetoothctl","power","off" if powered else "on"))

class Settings:
    def status_rows(self):
        raw=status()
        items=raw.items() if isinstance(raw,dict) else raw
        return [(a,b,None) for a,b in items if a not in _STATUS_META_KEYS]

    def __init__(self,fd,w,h,pitch,offset):
        self.w,self.h,self.pitch=w,h,pitch
        self.fb=mmap.mmap(fd,pitch*h,offset=offset)
        self.scale=min(w/1280,h/720)
        self.origin=((w-1280*self.scale)/2,(h-720*self.scale)/2)
        self.font={s:ImageFont.truetype(str(ROOT/"ui.ttf"),max(1,round(s*self.scale))) for s in (18,23,29,44)}
        self.init_navigation()

    def init_navigation(self):
        self.locale=ui_language.language()
        self.tab=self.index=0
        self.in_list=False
        self.detail=None
        self.pending=None
        self.edit=None
        self.picker=None
        self.switch_choice=None
        self.value=self.message=""
        self.work=None
        self.bt_scan=None
        self.next_bt_refresh=0
        self.pool=ThreadPoolExecutor(1)
        self.edid_state={}
        self.edid_poll=None
        self.next_edid_poll=0
        self.rows=[]
        self.shift=set()
        self.inputs={}
        self.reload()

    def overview_rows(self):
        rows=self.status_rows()
        summary={k:v for k,v,_ in edid_status()}
        signal={k:v for k,v,_ in rows}
        route=display_route()
        mapped=getattr(backend,"is_mapped_route",lambda r: r in ("81³ 映射","VPP 映射"))(route) or route=="逐帧映射"
        vpp_active=vpp_engine_active_value()
        first=[("HDMI 输入",signal.get("HDMI 输入","—"),None),
               ("HDMI 输出",signal.get("HDMI 输出","—"),None),
               ("画面处理",route,None),
               ("EDID"," · ".join(summary[k] for k in ("末端设备","EDID") if k in summary),None)]
        shown={k for k,_,_ in first}|{"当前画面","处理方式"}
        rows=first+[row for row in rows if row[0] not in shown]
        rows.extend((k,summary[k],None) for k in ("显示设备声明","输入口声明","手动注入","DV 配置") if k in summary)
        rows.append(("HDCP 状态",hdcp_status_value(),None))
        if vpp_active:
            rows.append(("锁相与延迟",vpp_genlock_status_value(),None))
        rows.append(("建议前端音频延迟",suggested_audio_delay_text(),None))
        if mapped:
            rows.extend((k,v,None) for k,v in zip(("幕面亮度峰值","幕面黑位亮度"),mapped_display_status()))
        return rows

    def system_section(self):
        if TABS[self.tab]!="系统设置": return None
        if not self.detail: return SYSTEM_PAGES[self.index]
        if self.detail[0]=="system": return self.detail[1]
        return "蓝牙" if self.detail[0]=="bt" else "连接"

    def edid_control(self):
        if self.edid_poll and self.edid_poll.done():
            try:
                self.edid_state=self.edid_poll.result()
            except Exception:
                self.edid_state={}
            self.edid_poll=None
        now=time.monotonic()
        if self.edid_poll is None and not self.work and now>=self.next_edid_poll:
            self.next_edid_poll=now+2
            self.edid_poll=self.pool.submit(edid_request)
        return edid_row(self.edid_state)

    def reload(self):
        rows=[]
        categories=TABS[self.tab]=="系统设置" and not self.detail
        if categories: self.index=max(0,min(self.index,len(SYSTEM_PAGES)-1))
        section=self.system_section()
        if section!="蓝牙" and self.bt_scan:
            stop_discovery(self.bt_scan)
            self.bt_scan=None
        try:
            if self.detail and self.detail[0]=="video":
                self.detail=None
                self.index=0
            if self.detail and self.detail[0]=="lut3d":
                if TABS[self.tab]!="画面处理":
                    self.detail=None
                else:
                    rows=lut3d_detail_rows()
            if self.detail and self.detail[0]=="lut3d":
                pass
            elif self.detail and self.detail[0] in ("wifi","bt"):
                kind,name,ident,active,known=self.detail
                if kind=="wifi":
                    if active: rows.append(("断开连接","",command("connmanctl","disconnect",ident)))
                    elif known or not ident.startswith("wifi_") or ident.endswith("_none"):
                        rows.append(("连接","",command("connmanctl","connect",ident)))
                    else: rows.append(("输入密码并连接","","password"))
                    rows.append(("自动获取 IPv4","DHCP",command("connmanctl","config",ident,"--ipv4","dhcp")))
                    rows.append(("手动配置 IPv4","地址 / 子网掩码 / 网关","ipv4"))
                    rows.append(("DNS 服务器","空格分隔","dns"))
                    if known and ident.startswith("wifi_"):
                        rows.append(("忘记网络","",command("connmanctl","config",ident,"--remove")))
                else:
                    info=run("bluetoothctl","info",ident)
                    if "Paired: yes" not in info:
                        rows.append(("配对并连接","",functools.partial(pair_bluetooth,ident)))
                    if "Connected: yes" in info: rows.append(("断开设备","",command("bluetoothctl","disconnect",ident)))
                    else: rows.append(("连接设备","",command("bluetoothctl","connect",ident)))
                    rows.append(("移除设备","",command("bluetoothctl","remove",ident)))
            elif self.tab==0:
                rows=self.overview_rows()
            elif section=="网络":
                for key,on in technologies().items():
                    if key in ("wifi","ethernet"):
                        rows.append(({"wifi":"Wi-Fi","ethernet":"有线网络"}[key],"开启" if on else "关闭",
                                     command("connmanctl","disable" if on else "enable",key)))
                rows.append(("本机地址","   ".join(re.findall(r"\binet6? ([^/ ]+)/",run("ip","-o","addr","show","scope","global"))) or "未分配",None))
            elif section=="连接":
                rows=[("扫描 Wi-Fi","",command("connmanctl","scan","wifi"))]
                for name,ident,active,known in connections():
                    rows.append((name,"已连接" if active else "已保存" if known else "",("wifi",name,ident,active,known)))
            elif section=="蓝牙":
                rows=[toggle_power(),("扫描设备","扫描中" if self.bt_scan else "","scan_bt")]
                for ident,name in sorted(devices(),key=lambda item:(item[1].casefold(),item[0])):
                    rows.append((name,ident,("bt",name,ident,False,False)))
            elif section=="语言":
                rows=[(label,"使用中" if code==self.locale else "",("language",code))
                      for code,label in ui_language.LANGUAGES.items()]
            elif section=="重启":
                rows=[("重启 NIGHT ARC","整机重启",reboot_device)]
            elif TABS[self.tab]=="画面处理":
                rows=video_rows()+[self.edid_control(),*hdr_rows(self.edid_state),
                                   (BD_COMPAT_SWITCH,"开启" if bluray_1080p_hdr_compat_enabled() else "关闭","bluray-1080p-hdr-compat"),
                                   (SYNC_SWITCH,"开启" if cec_lipsync_enabled() else "关闭","cec-lipsync"),
                                   (OSD_SCOPE_SWITCH,OSD_SCOPE_OPTIONS.get(osd_scope_mode_value(),OSD_SCOPE_OPTIONS["off"]),"osd_scope_mode")]
            elif section=="服务":
                on=subprocess.run(["systemctl","is-active","--quiet","sshd"]).returncode==0
                rows=[("SSH","开启" if on else "关闭",functools.partial(ssh,not on))]
        except Exception as exc: self.message=str(exc)
        self.rows=rows
        if not categories: self.index=max(0,min(self.index,max(len(rows)-1,0)))
        if self.picker and (self.picker[1] in ("ordinary_curve","hdr10plus_choice","sdr_gamut",
                                               "vpp_low_latency_mode","vpp_output_range",
                                               "vpp_highlight_color","vpp_adapt_speed","lut3d_select",
                                               "dv_rpu_mode","edid_switch","osd_scope_mode")
                            or self.picker[1] in LUT3D_TRC_KEYS
                            or (isinstance(self.picker[1],str) and self.picker[1].startswith("lut3d_slot:"))):
            if not rows or rows[self.index][2]!=self.picker[1]:
                self.picker=None
        if categories or not rows or not rows[self.index][2] or rows[self.index][2]=="bypass_only":
            self.switch_choice=None

    def draw(self):
        im=Image.new("RGBA",(self.w,self.h),(15,21,30,255))
        d=ImageDraw.Draw(im)
        def point(x,y):
            return round(self.origin[0]+x*self.scale),round(self.origin[1]+y*self.scale)
        def box(rect,radius,**kwargs):
            x,y,r,b=rect
            d.rounded_rectangle((*point(x,y),*point(r,b)),round(radius*self.scale),**kwargs)
        def label(x,y,s,size=23,color="#e7f0fb",raw=False):
            d.text(point(x,y),s if raw else ui_language.translate(s,self.locale),font=self.font[size],fill=color)
        label(60,46,"NIGHT ARC",44)
        label(61,117,"系统设置",23,"#83cefa")
        for i,tab in enumerate(TABS):
            y=185+i*62
            if i==self.tab: box((44,y-7,290,y+45),9,fill="#243c50")
            label(66,y,tab,23,"#91d7ff" if i==self.tab else "#b7c3cf")
        system=TABS[self.tab]=="系统设置"
        title=self.detail[1] if self.detail else TABS[self.tab]
        label(340,116,title,29,raw=self.detail and self.detail[0] in ("wifi","bt"))
        if system:
            for j,name in enumerate(SYSTEM_PAGES):
                y=197+j*64
                if name==self.system_section():
                    box((325,y-7,496,y+43),8,fill="#29475e" if self.in_list and not self.detail else "#243c50")
                label(345,y,name)
        first=max(0,self.index-5) if not system or self.detail else 0
        for j,(name,value,action) in enumerate(self.rows[first:first+6],first):
            y=197+(j-first)*64
            start=502 if system else 325
            if self.in_list and j==self.index and (not system or self.detail): box((start,y-7,1225,y+43),8,fill="#29475e")
            label(start+20,y,name[:27],raw=isinstance(action,tuple) and action[0] in ("wifi","bt"))
            if TABS[self.tab]=="画面处理" and name in VIDEO_SWITCHES and action not in (None,"edid_restore"):
                for i,item in enumerate(VIDEO_SWITCHES[name]):
                    x=690+205*i
                    if item==value: box((x-8,y-4,x+184,y+37),5,fill="#335b74")
                    if self.in_list and j==self.index and action and item==(self.switch_choice or value):
                        box((x-8,y-4,x+184,y+37),5,fill="#45675d")
                    label(x,y,item,23,"#66727d" if i==0 and action in (None,"bypass_only") else "#e7f0fb")
            else:
                unit=" cd/m²" if action in ("peak","black") and value!="未标定" else ""
                label(690,y,str(value)[:36]+unit,23,"#a0c5da" if action else "#66727d")
        if self.picker:
            _,key,options=self.picker
            shown_opts=min(3,len(options))
            first_opt=max(0,min(self.choice-1,len(options)-shown_opts))
            top=min(197+(self.index-first)*64+42,510)
            box((680,top,1050,top+shown_opts*36+4),6,fill="#233c50")
            for j,item in enumerate(options[first_opt:first_opt+shown_opts],first_opt):
                y=top+(j-first_opt)*36
                if j==self.choice: box((682,y,1048,y+35),4,fill="#335b74")
                label(698,y,option_text(key,item),23)
        if self.pending or self.edit:
            box((306,270,1224,431),14,fill="#28445a",outline="#86cfff",width=2)
            label(340,296,self.pending[0] if self.pending else EDIT_LABELS[self.edit],29)
            label(340,355,("Enter 确认    Esc 取消" if self.pending else ("•"*len(self.value) if self.edit=="password" else self.value)[-50:]),23)
        label(56,638,self.message[:70],18,"#89d5ff")
        label(56,673,"↑ ↓  选择      → / Enter  进入      ← / Esc  返回      F10  返回外部画面",18,"#acbccb")
        data=im.tobytes("raw","BGRA")
        if self.pitch==self.w*4: self.fb[:]=data
        else:
            for y in range(self.h): self.fb[y*self.pitch:y*self.pitch+self.w*4]=data[y*self.w*4:(y+1)*self.w*4]

    def start(self,fn):
        self.message="正在执行…"; self.work=self.pool.submit(fn)

    def key(self,k):
        if self.work: return True
        if self.picker:
            screen,key,options=self.picker
            if k in (103,108):
                self.choice=max(0,min(len(options)-1,self.choice+(1 if k==108 else -1)))
            elif k in ENTER:
                if key=="vpp_low_latency_mode":
                    self.start(functools.partial(set_vpp_low_latency_request,options[self.choice]))
                elif key=="osd_scope_mode":
                    self.start(functools.partial(set_osd_scope_mode_request,options[self.choice]))
                elif key=="edid_switch":
                    self.edid_state={}
                    self.edid_poll=None
                    self.next_edid_poll=0
                    self.start(functools.partial(edid_request,options[self.choice]))
                elif key=="vpp_output_range":
                    self.start(functools.partial(save_vpp_output_range,screen,options[self.choice]))
                elif key=="lut3d_select" or (isinstance(key,str) and key.startswith("lut3d_slot:")):
                    self.start(functools.partial(apply_lut3d_picker_choice,screen,options[self.choice]))
                else:
                    self.start(functools.partial(save_calibration,screen,key,options[self.choice]))
                self.picker=None
            elif k in BACK:
                self.picker=None
            return True
        if self.edit:
            if k in BACK: self.edit=None; self.value=""
            elif k in ENTER:
                ident=self.detail[2]
                text=self.value
                if self.edit=="password": fn=functools.partial(connect_wifi,ident,text)
                else:
                    import ipaddress
                    parts=text.split()
                    try:
                        if not parts or self.edit=="ipv4" and len(parts)!=3: raise ValueError()
                        for a in parts: ipaddress.ip_address(a)
                    except ValueError: self.message="地址格式无效"; return True
                    args=["--ipv4","manual"] if self.edit=="ipv4" else ["--nameservers"]
                    fn=command("connmanctl","config",ident,*args,*parts)
                self.edit=None; self.value=""; self.start(fn)
            elif k==14: self.value=self.value[:-1]
            elif k in KEYS and len(self.value)<128:
                c=KEYS[k]; self.value+=c.upper().translate(SHIFT) if self.shift else c
            return True
        if self.pending:
            if k not in ENTER and k not in BACK: return True
            if k in ENTER: self.start(self.pending[1])
            self.pending=None
            return True
        if self.tab==0 and (k in ENTER or k in (103,108)): return True
        if TABS[self.tab]=="系统设置" and self.in_list:
            if not self.detail:
                if k in BACK or k==105 or (k==103 and self.index==0):
                    self.in_list=False
                elif k in (103,108):
                    index=max(0,min(len(SYSTEM_PAGES)-1,self.index+(1 if k==108 else -1)))
                    if index!=self.index:
                        self.index=index
                        self.message=""
                        self.reload()
                elif k==106 or k in ENTER:
                    if self.rows:
                        self.detail=("system",self.system_section())
                        self.index=0
                return True
            if k==105 or k in BACK:
                section=self.system_section()
                if self.detail[0]=="system":
                    self.detail=None
                    self.index=SYSTEM_PAGES.index(section)
                else:
                    ident=self.detail[2]
                    self.detail=("system",section)
                    self.index=0
                    self.reload()
                    self.index=next((i for i,(_,_,act) in enumerate(self.rows)
                                     if isinstance(act,tuple) and act[2]==ident),0)
                self.message=""
                return True
            if k in (103,108):
                self.index=max(0,min(len(self.rows)-1,self.index+(1 if k==108 else -1)))
                return True
        if TABS[self.tab]=="画面处理" and self.detail and self.detail[0]=="lut3d":
            if k in BACK:
                self.switch_choice=None
                self.detail=None
                self.message=""
                self.reload()
                self.index=next((i for i,(rname,_,_) in enumerate(self.rows) if rname==LUT3D_FILE_SWITCH),0)
                return True
            if k in (103,108):
                self.switch_choice=None
                self.index=max(0,min(len(self.rows)-1,self.index+(1 if k==108 else -1)))
                return True
            if k in (105,106):
                if self.rows:
                    name,_,action=self.rows[self.index]
                    if name in VIDEO_SWITCHES and action:
                        self.switch_choice=VIDEO_SWITCHES[name][int(k==106)]
                        return True
                if k==105:
                    self.switch_choice=None
                    self.detail=None
                    self.message=""
                    self.reload()
                    self.index=next((i for i,(rname,_,_) in enumerate(self.rows) if rname==LUT3D_FILE_SWITCH),0)
                return True
        if self.tab and not self.detail:
            if k in BACK or k in (103,108):
                self.switch_choice=None
            if not self.in_list and (k==108 or k in ENTER):
                self.in_list=True
                if TABS[self.tab]!="系统设置": self.index=0
                return True
            if self.in_list and (k in BACK or (k==103 and self.index==0)):
                self.in_list=False
                return True
            if self.in_list and k in (105,106):
                name,_,action=self.rows[self.index]
                if name in VIDEO_SWITCHES and action and action!="edid_restore":
                    if k==106 or action!="bypass_only":
                        self.switch_choice=VIDEO_SWITCHES[name][int(k==106)]
                return True
        if k in (105,106) and self.detail:
            return True
        if k in (105,106):
            self.tab=(self.tab+(1 if k==106 else -1))%len(TABS)
            self.in_list=False
            self.detail=None
            self.index=0
            self.message=""
        elif k in BACK:
            if not self.detail: return False
            kind,name=self.detail[:2]
            if kind in ("wifi","bt"):
                self.detail=("system","连接" if kind=="wifi" else "蓝牙")
                self.index=0
            else:
                self.index=SYSTEM_PAGES.index(name)
                self.detail=None
        elif k in (103,108):
            step=1 if k==108 else -1
            dest=self.index+step
            self.index=max(0,min(len(self.rows)-1,dest))
        elif k in ENTER:
            if self.rows:
                name,val,act=self.rows[self.index]
                if isinstance(act,tuple) and act[0]=="language":
                    try:
                        ui_language.set_language(act[1])
                        self.locale=act[1]
                        self.message=""
                    except OSError as exc: self.message=str(exc)
                elif isinstance(act,tuple) and act[0] in ("lldv_depth","default_mapping","lut3d_enabled","dv_trims"):
                    if self.switch_choice and self.switch_choice!=val:
                        opt_map=(LLDV_DEPTH_OPTIONS if act[0]=="lldv_depth"
                                 else DEFAULT_MAPPING_OPTIONS if act[0]=="default_mapping"
                                 else DV_TRIMS_OPTIONS if act[0]=="dv_trims"
                                 else LUT3D_ENABLED_OPTIONS)
                        choice=next(k for k,v in opt_map.items() if v==self.switch_choice)
                        self.start(functools.partial(save_calibration,act[1],act[0],choice))
                    self.switch_choice=None
                elif isinstance(act,tuple) and act[0]=="lut3d_menu":
                    self.switch_choice=None
                    self.detail=("lut3d",LUT3D_FILE_SWITCH)
                    self.in_list=True
                    self.index=0
                    self.message=""
                    self.reload()
                elif isinstance(act,tuple): self.detail=act; self.index=0
                elif name in HDR_SWITCHES:
                    choice=self.switch_choice
                    if act=="hdr_switch" and choice and choice!=val:
                        self.next_edid_poll=0
                        self.start(functools.partial(edid_request,(HDR_SWITCHES[name],choice=="开启")))
                    self.switch_choice=None
                elif act=="bluray-1080p-hdr-compat":
                    if self.switch_choice and self.switch_choice!=val:
                        self.edid_state={}
                        self.edid_poll=None
                        self.next_edid_poll=0
                        self.start(functools.partial(set_bluray_compat_request,self.switch_choice=="开启"))
                    self.switch_choice=None
                elif act=="cec-lipsync":
                    if self.switch_choice and self.switch_choice!=val:
                        self.start(functools.partial(set_cec_lipsync_request,self.switch_choice=="开启"))
                    self.switch_choice=None
                elif act=="vpp_genlock":
                    if self.switch_choice and self.switch_choice!=val:
                        self.start(functools.partial(set_vpp_genlock_value,self.switch_choice=="开启"))
                    self.switch_choice=None
                elif name==EDID_SWITCH:
                    if act=="edid_restore":
                        self.edid_state={}
                        self.edid_poll=None
                        self.next_edid_poll=0
                        self.start(functools.partial(edid_request,"off"))
                        self.switch_choice=None
                    elif act=="edid_switch":
                        options=list(DV_EDID_OPTIONS)
                        cur_prof=self.edid_state.get("profile") if self.edid_state.get("phase")=="on" else None
                        if cur_prof not in options:
                            cur_prof="tvled" if val.upper().startswith("TV-LED") else ("ll422" if val in ("LLDV","开启") else "off")
                        self.choice=options.index(cur_prof) if cur_prof in options else 0
                        self.picker=None,"edid_switch",options
                        self.switch_choice=None
                elif name in VIDEO_SWITCHES:
                    enabled=(self.switch_choice or val)==VIDEO_SWITCHES[name][0]
                    if act in ("mapping_request","bypass_only") and (not enabled or (act=="mapping_request" and mapping_available())) and (mapping_requested()!=enabled or (enabled and native_mapping_start())):
                        self.start(functools.partial(set_mapping_requested,enabled))
                    self.switch_choice=None
                elif act=="vpp_low_latency_mode":
                    options=list(VPP_LOW_LATENCY_OPTIONS)
                    current=vpp_low_latency_mode_value()
                    self.choice=options.index(current)
                    self.picker=None,act,options
                elif act=="osd_scope_mode":
                    options=list(OSD_SCOPE_OPTIONS)
                    current=osd_scope_mode_value()
                    self.choice=options.index(current) if current in options else 0
                    self.picker=None,act,options
                elif act=="lut3d_select" or (isinstance(act,str) and act.startswith("lut3d_slot:")):
                    try:
                        screen=calibration_path()
                        if isinstance(act,str) and act.startswith("lut3d_slot:"):
                            slot=act.split(":",1)[1]
                            options,info=lut3d_slot_picker_options(screen,slot)
                        else:
                            options,info=lut3d_picker_options(screen)
                        if not options:
                            self.message="未在 U 盘或本机 NAC-LUT 目录检测到 .cube 校色文件"
                            return True
                        self.choice=0
                        self.picker=screen,act,options
                    except (ValueError,OSError) as exc: self.message=str(exc)
                elif act in LUT3D_TRC_KEYS:
                    try:
                        screen=calibration_path()
                        options=list(LUT3D_TRC_OPTIONS)
                        current=calibration_value(screen,act) or "auto"
                        if current not in options: current="auto"
                        self.choice=options.index(current)
                        self.picker=screen,act,options
                    except (ValueError,OSError) as exc: self.message=str(exc)
                elif act in ("peak","black","ordinary_curve","hdr10plus_choice","gamma","sdr_gamut",
                             "vpp_output_range","vpp_highlight_color","vpp_adapt_speed","dv_rpu_mode"):
                    try:
                        screen=calibration_path()
                        if act=="dv_rpu_mode":
                            options=list(DV_RPU_MODE_OPTIONS)
                            current=calibration_value(screen,"dv_rpu_mode") or "dv_ref"
                            if current not in options: current="dv_ref"
                        elif act in ("ordinary_curve","hdr10plus_choice"):
                            options=list(CURVE_CHOICES if act=="hdr10plus_choice" else TONE_CURVES)
                            current=calibration_value(screen,act)
                        elif act=="gamma":
                            options=list(GAMMA_STEPS)
                            current=mapping_style(screen)[1]
                        elif act=="sdr_gamut":
                            options=list(SDR_GAMUT_OPTIONS)
                            current=calibration_value(screen,"sdr_gamut") or "auto"
                            if current not in options: current="auto"
                        elif act=="vpp_output_range":
                            if not sink_supports_hdr10_pq_value():
                                self.message="当前显示设备不支持 HDR10 PQ，已锁定 SDR"
                                return True
                            options=list(VPP_OUTPUT_RANGE_OPTIONS)
                            current=effective_vpp_output_range_value(screen)
                            if current not in options: current="sdr"
                        elif act=="vpp_highlight_color":
                            options=list(VPP_HIGHLIGHT_COLOR_OPTIONS)
                            current=calibration_value(screen,"vpp_highlight_color") or "natural"
                            if current not in options: current="natural"
                        elif act=="vpp_adapt_speed":
                            options=list(VPP_ADAPT_SPEED_OPTIONS)
                            current=calibration_value(screen,"vpp_adapt_speed") or "normal"
                            if current not in options: current="normal"
                        else:
                            current=calibration_value(screen,act)
                            options=list(CALIBRATION_STEPS[act])
                            if current and current not in options:
                                options.append(current)
                                options.sort(key=Decimal)
                            options.insert(0,"")
                        self.choice=options.index(current)
                        self.picker=screen,act,options
                    except (ValueError,OSError) as exc: self.message=str(exc)
                elif act=="scan_bt":
                    if self.bt_scan is None:
                        try:
                            self.bt_scan=bluetooth_discovery(60)
                            self.next_bt_refresh=0
                            self.message=""
                        except OSError as exc: self.message=str(exc)
                elif isinstance(act,str): self.edit=act; self.value=""
                elif callable(act):
                    if name.startswith("扫描"): self.start(act)
                    else: self.pending=(name+"？",act)
        self.reload()
        return True

    def loop(self):
        try:
            self.input_loop()
        finally:
            if self.bt_scan: stop_discovery(self.bt_scan)

    def refresh_bluetooth(self,now):
        if self.bt_scan is None or self.work or now<self.next_bt_refresh: return False
        self.next_bt_refresh=now+1
        result=self.bt_scan.poll()
        if result is not None:
            self.bt_scan=None
            if result: self.message="扫描未完成，请检查蓝牙电源"
        if self.detail and self.detail[0]=="bt": return False
        previous=[row[:2] for row in self.rows]
        # BlueZ may add, reorder or remove devices while the user presses OK.
        # Keep focus on the same address, or go back to the scan control.
        selected=self.rows[self.index][1] if self.detail and 2<=self.index<len(self.rows) else None
        self.reload()
        if selected:
            self.index=next((i for i,(_,v,_) in enumerate(self.rows) if v==selected),min(1,max(0,len(self.rows)-1)))
        return previous!=[row[:2] for row in self.rows] or result is not None

    def prepare_refresh(self):
        return True

    def input_loop(self):
        print("NIGHT_ARC_SETTINGS_READY",flush=True)
        next_check=next_refresh=next_menu_refresh=0
        while True:
            now=time.monotonic()
            if now>=next_check:
                next_check=now+2
                for p in Path("/dev/input").glob("event*"):
                    if p not in self.inputs.values():
                        try: self.inputs[os.open(p,os.O_RDONLY|os.O_NONBLOCK)]=p
                        except OSError: pass
            if now>=next_refresh:
                if not self.prepare_refresh():
                    next_refresh=next_menu_refresh=now+.5
                    continue
                scope_on=bool(callable(getattr(self,"scope_refresh_active",None)) and self.scope_refresh_active())
                next_refresh=now+(.25 if scope_on else .5)
                if getattr(self,"view","menu")=="mini_hud":
                    locale=ui_language.language()
                    if self.locale!=locale:
                        self.locale=locale
                        self.reload()
                        self.draw()
                    elif hasattr(self,"draw_scope"):
                        self.draw_scope()
                    next_menu_refresh=now+.5
                elif now>=next_menu_refresh:
                    next_menu_refresh=now+.5
                    locale=ui_language.language()
                    language_changed=self.locale!=locale
                    if language_changed:
                        self.locale=locale
                        self.reload()
                    usage_changed=self.refresh_usage() if hasattr(self,"refresh_usage") else False
                    status_changed=self.refresh_overview() if hasattr(self,"refresh_overview") else False
                    if TABS[self.tab]!="系统设置" and not self.work:
                        previous=self.rows
                        self.reload()
                        if self.rows!=previous or status_changed or language_changed: self.draw()
                        else:
                            if usage_changed: self.draw_usage()
                            if scope_on and hasattr(self,"draw_scope"): self.draw_scope()
                    elif self.refresh_bluetooth(now) or status_changed or language_changed: self.draw()
                    elif usage_changed: self.draw_usage()
                elif scope_on and hasattr(self,"draw_scope"):
                    self.draw_scope()
            ready=select.select(list(self.inputs),[],[],max(0,min(.2,next_refresh-time.monotonic())))[0]
            for fd in ready:
                try: data=os.read(fd,EVENT.size*32)
                except OSError: data=b""
                if not data: os.close(fd); del self.inputs[fd]; continue
                for _,__,typ,k,value in EVENT.iter_unpack(data):
                    if typ!=1: continue
                    if k in (42,54):
                        if value: self.shift.add(k)
                        else: self.shift.discard(k)
                    elif value==1:
                        if not self.key(k): return
                        self.draw()
                        next_menu_refresh=time.monotonic()+.5
            if self.work and self.work.done():
                try: self.work.result(); self.message="操作完成"
                except Exception as exc: self.message=str(exc)
                self.work=None; self.reload(); self.draw()
                next_menu_refresh=time.monotonic()+.5

if __name__=="__main__":
    Settings(*map(int,sys.argv[1:])).loop()
