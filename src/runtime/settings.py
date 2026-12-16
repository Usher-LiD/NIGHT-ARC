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
    "peak": "25 35 48 60 75 85 100 120 150 200 250 300 400".split(),
    "black": "0 0.001 0.002 0.003 0.005 0.008 0.01 0.02 0.03 0.05 0.1 0.2 0.5".split(),
}
EDID_SWITCH="EDID 注入 DV（LLDV）"
HDR_SWITCHES={"EDID 注入 HDR10":"hdr10","EDID 注入 HDR10+":"hdr10plus"}
DEPTH_SWITCH="LLDV 映射输出位深"
GAMUT_SWITCH="映射输出色域"
BD_COMPAT_SWITCH="碟机 1080p HDR 兼容"
SYNC_SWITCH="音画同步（CEC+EDID）"
VIDEO_SWITCHES={"映射开关":("逐帧映射","原生直通"),EDID_SWITCH:("开启","关闭"),
                BD_COMPAT_SWITCH:("开启","关闭"),
                SYNC_SWITCH:("开启","关闭"),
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

def option_text(key,value):
    if key=="hdr10plus_choice" and value=="source": return CURVE_CHOICES[value]
    if key in ("ordinary_curve","hdr10plus_choice") and value in CURVE_HINTS:
        return f"{TONE_CURVES[value]} · {CURVE_HINTS[value]}"
    if key=="sdr_gamut": return SDR_GAMUT_OPTIONS.get(value,value)
    if key in CALIBRATION_STEPS: return value+" cd/m²" if value else "未标定"
    return value
EDIT_LABELS={"password":"Wi-Fi 密码","dns":"DNS 服务器","ipv4":"IPv4 地址、子网掩码、网关"}

def video_rows():
    available=mapping_available()
    rows=[("映射开关","逐帧映射" if available and mapping_requested() and not native_mapping_start() else "原生直通","mapping_request" if available else "bypass_only")]
    try:
        screen=calibration_path()
        curve_key=input_curve_key()
        values={curve_key:option_text(curve_key,calibration_value(screen,curve_key)),"gamma":mapping_style(screen)[1]}
        for key,label in VIDEO_OPTIONS:
            if key=="curve_choice": key=curve_key
            rows.append((label,values[key] if key in values else calibration_value(screen,key) or "未标定",key))
        depth=calibration_value(screen,"lldv_depth") or "auto"
        rows.append((DEPTH_SWITCH,LLDV_DEPTH_OPTIONS.get(depth,LLDV_DEPTH_OPTIONS["10"]),("lldv_depth",screen)))
        gamut=calibration_value(screen,"sdr_gamut") or "auto"
        rows.append((GAMUT_SWITCH,SDR_GAMUT_OPTIONS.get(gamut,SDR_GAMUT_OPTIONS["auto"]),"sdr_gamut"))
    except (OSError,ValueError):
        labels=[label for _,label in VIDEO_OPTIONS]
        return rows[:1]+[(label,"等待EDID",None) for label in [*labels,DEPTH_SWITCH,GAMUT_SWITCH]]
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
    if phase=="on" and state.get("profile")=="ll422":
        return EDID_SWITCH,"开启","edid_switch"
    if phase in ("recover","on"):
        return EDID_SWITCH,"恢复原 EDID","edid_restore"
    capability=state.get("manual422") if phase=="off" else None
    if capability=="available":
        return EDID_SWITCH,"关闭","edid_switch"
    return EDID_SWITCH,"已仅声明 LLDV 4:2:2" if capability=="native" else "等待EDID",None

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

def toggle_power():
    powered="Powered: yes" in run("bluetoothctl","show")
    return ("蓝牙电源","开启" if powered else "关闭",command("bluetoothctl","power","off" if powered else "on"))

class Settings:
    def status_rows(self):
        return [(a,b,None) for a,b in status()]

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
        mapped=route=="81³ 映射"
        first=[("HDMI 输入",signal.get("HDMI 输入","—"),None),
               ("HDMI 输出",signal.get("HDMI 输出","—"),None),
               ("画面处理","逐帧映射" if mapped else route,None),
               ("EDID"," · ".join(summary[k] for k in ("末端设备","EDID") if k in summary),None)]
        shown={k for k,_,_ in first}|{"当前画面","处理方式"}
        rows=first+[row for row in rows if row[0] not in shown]
        rows.extend((k,summary[k],None) for k in ("显示设备声明","输入口声明","手动注入","DV 配置") if k in summary)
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
            if self.detail and self.detail[0] in ("wifi","bt"):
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
                                   (SYNC_SWITCH,"开启" if cec_lipsync_enabled() else "关闭","cec-lipsync")]
            elif section=="服务":
                on=subprocess.run(["systemctl","is-active","--quiet","sshd"]).returncode==0
                rows=[("SSH","开启" if on else "关闭",functools.partial(ssh,not on))]
        except Exception as exc: self.message=str(exc)
        self.rows=rows
        if not categories: self.index=max(0,min(self.index,max(len(rows)-1,0)))
        if self.picker and self.picker[1] in ("ordinary_curve","hdr10plus_choice","sdr_gamut"):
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
                label(690,y,str(value)[:36]+unit,23,"#a0c5da")
        if self.picker:
            _,key,options=self.picker
            first=min(max(0,self.choice-1),len(options)-3)
            top=min(197+self.index*64+42,510)
            box((680,top,1050,top+112),6,fill="#233c50")
            for j,item in enumerate(options[first:first+3],first):
                y=top+(j-first)*36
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
                elif isinstance(act,tuple) and act[0]=="lldv_depth":
                    if self.switch_choice and self.switch_choice!=val:
                        choice=next(k for k,v in LLDV_DEPTH_OPTIONS.items() if v==self.switch_choice)
                        self.start(functools.partial(save_calibration,act[1],act[0],choice))
                    self.switch_choice=None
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
                elif name==EDID_SWITCH:
                    choice=self.switch_choice
                    if act=="edid_restore" or (act=="edid_switch" and choice and choice!=val):
                        self.edid_state={}
                        self.edid_poll=None
                        self.next_edid_poll=0
                        self.start(functools.partial(edid_request,"ll422" if act=="edid_switch" and choice=="开启" else "off"))
                    self.switch_choice=None
                elif name in VIDEO_SWITCHES:
                    enabled=(self.switch_choice or val)==VIDEO_SWITCHES[name][0]
                    if act in ("mapping_request","bypass_only") and (not enabled or (act=="mapping_request" and mapping_available())) and (mapping_requested()!=enabled or (enabled and native_mapping_start())):
                        self.start(functools.partial(set_mapping_requested,enabled))
                    self.switch_choice=None
                elif act in ("peak","black","ordinary_curve","hdr10plus_choice","gamma","sdr_gamut"):
                    try:
                        screen=calibration_path()
                        if act in ("ordinary_curve","hdr10plus_choice"):
                            options=list(CURVE_CHOICES if act=="hdr10plus_choice" else TONE_CURVES)
                            current=calibration_value(screen,act)
                        elif act=="gamma":
                            options=list(GAMMA_STEPS)
                            current=mapping_style(screen)[1]
                        elif act=="sdr_gamut":
                            options=list(SDR_GAMUT_OPTIONS)
                            current=calibration_value(screen,"sdr_gamut") or "auto"
                            if current not in options: current="auto"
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
        next_check=next_refresh=0
        while True:
            now=time.monotonic()
            if now>=next_check:
                next_check=now+2
                for p in Path("/dev/input").glob("event*"):
                    if p not in self.inputs.values():
                        try: self.inputs[os.open(p,os.O_RDONLY|os.O_NONBLOCK)]=p
                        except OSError: pass
            if now>=next_refresh:
                next_refresh=now+.5
                if not self.prepare_refresh(): continue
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
                    elif usage_changed: self.draw_usage()
                elif self.refresh_bluetooth(now) or status_changed or language_changed: self.draw()
                elif usage_changed: self.draw_usage()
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
            if self.work and self.work.done():
                try: self.work.result(); self.message="操作完成"
                except Exception as exc: self.message=str(exc)
                self.work=None; self.reload(); self.draw()

if __name__=="__main__":
    Settings(*map(int,sys.argv[1:])).loop()
