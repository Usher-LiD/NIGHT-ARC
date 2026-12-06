"""Independent HDMI settings screen. DRM is owned by settings-display."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import functools
import re
import mmap
import os
import select
import struct
import subprocess
import sys
import time

from PIL import Image, ImageDraw, ImageFont
from backend import connections, connect_wifi, devices, run, ssh, status, technologies

ROOT=Path(__file__).resolve().parent
TABS=["当前状态","网络","连接","蓝牙","服务"]
ENTER={28,96,352,353}
BACK={1,158,174}
KEYS={**dict(zip(range(2,14),"1234567890-=")),**dict(zip(range(16,28),"qwertyuiop[]")),
      **dict(zip(range(30,42),"asdfghjkl;'"+chr(96))),43:chr(92),**dict(zip(range(44,54),"zxcvbnm,./")),57:" "}
SHIFT=str.maketrans("1234567890-=[];'/,.\x60\\","!@#$%^&*()_+{}:\"?<>~|")
EVENT=struct.Struct("llHHi")

def command(*args):
    return functools.partial(run,*args)

def toggle_power():
    powered="Powered: yes" in run("bluetoothctl","show")
    return ("蓝牙电源","开启" if powered else "关闭",command("bluetoothctl","power","off" if powered else "on"))

class Settings:
    def __init__(self,fd,w,h,pitch,offset):
        self.w,self.h,self.pitch=w,h,pitch
        self.fb=mmap.mmap(fd,pitch*h,offset=offset)
        self.scale=min(w/1280,h/720)
        self.origin=((w-1280*self.scale)/2,(h-720*self.scale)/2)
        self.font={s:ImageFont.truetype(str(ROOT/"ui.ttf"),max(1,round(s*self.scale))) for s in (18,23,29,44)}
        self.tab=self.index=0
        self.in_list=False
        self.detail=None
        self.pending=None
        self.edit=None
        self.value=self.message=""
        self.work=None
        self.pool=ThreadPoolExecutor(1)
        self.rows=[]
        self.shift=set()
        self.inputs={}
        self.reload()

    def reload(self):
        rows=[]
        try:
            if self.detail:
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
                        def pair():
                            run("bluetoothctl","--agent","NoInputNoOutput","--timeout","45","pair",ident,timeout=50)
                            run("bluetoothctl","trust",ident)
                        rows.append(("配对并信任","",pair))
                    if "Connected: yes" in info: rows.append(("断开设备","",command("bluetoothctl","disconnect",ident)))
                    else: rows.append(("连接设备","",command("bluetoothctl","connect",ident)))
                    rows.append(("移除设备","",command("bluetoothctl","remove",ident)))
            elif self.tab==0: rows=[(a,b,None) for a,b in status()]
            elif self.tab==1:
                for key,on in technologies().items():
                    if key in ("wifi","ethernet"):
                        rows.append(({"wifi":"Wi-Fi","ethernet":"有线网络"}[key],"开启" if on else "关闭",
                                     command("connmanctl","disable" if on else "enable",key)))
                rows.append(("本机地址","   ".join(re.findall(r"\binet6? ([^/ ]+)/",run("ip","-o","addr","show","scope","global"))) or "未分配",None))
            elif self.tab==2:
                rows=[("扫描 Wi-Fi","",command("connmanctl","scan","wifi"))]
                for name,ident,active,known in connections():
                    rows.append((name,"已连接" if active else "已保存" if known else "",("wifi",name,ident,active,known)))
            elif self.tab==3:
                rows=[toggle_power(),("扫描设备","8 秒",lambda:run("bluetoothctl","--timeout","8","scan","on"))]
                for ident,name in devices(): rows.append((name,ident,("bt",name,ident,False,False)))
            elif self.tab==4:
                on=subprocess.run(["systemctl","is-active","--quiet","sshd"]).returncode==0
                rows=[("SSH","开启" if on else "关闭",functools.partial(ssh,not on))]
        except Exception as exc: self.message=str(exc)
        self.rows=rows
        self.index=min(self.index,max(len(rows)-1,0))

    def draw(self):
        im=Image.new("RGB",(self.w,self.h),(15,21,30))
        d=ImageDraw.Draw(im)
        def point(x,y):
            return round(self.origin[0]+x*self.scale),round(self.origin[1]+y*self.scale)
        def box(rect,radius,**kwargs):
            x,y,r,b=rect
            d.rounded_rectangle((*point(x,y),*point(r,b)),round(radius*self.scale),**kwargs)
        def label(x,y,s,size=23,color="#e7f0fb"):
            d.text(point(x,y),s,font=self.font[size],fill=color)
        label(60,46,"NIGHT ARC",44)
        label(61,117,"系统设置",23,"#83cefa")
        for i,tab in enumerate(TABS):
            y=197+i*70
            if i==self.tab: box((44,y-7,290,y+45),9,fill="#243c50")
            label(66,y,tab,23,"#91d7ff" if i==self.tab else "#b7c3cf")
        title=self.detail[1] if self.detail else TABS[self.tab]
        label(340,116,title,29)
        first=max(0,self.index-5)
        for j,(name,value,action) in enumerate(self.rows[first:first+6],first):
            y=197+(j-first)*64
            if self.in_list and j==self.index: box((325,y-7,1225,y+43),8,fill="#29475e")
            label(345,y,name[:27]); label(690,y,str(value)[:36],23,"#a0c5da")
        if self.pending or self.edit:
            box((306,270,1224,431),14,fill="#28445a",outline="#86cfff",width=2)
            label(340,296,self.pending[0] if self.pending else {"password":"Wi-Fi 密码","dns":"DNS 服务器","ipv4":"IPv4 地址  子网掩码  网关"}[self.edit],29)
            label(340,355,("Enter 确认    Esc 取消" if self.pending else ("•"*len(self.value) if self.edit=="password" else self.value)[-50:]),23)
        label(56,638,self.message[:70],18,"#89d5ff")
        label(56,673,"↑ ↓  选择      → / Enter  进入      ← / Esc  返回      F10  返回外部画面",18,"#acbccb")
        data=im.convert("RGBA").tobytes("raw","BGRA")
        if self.pitch==self.w*4: self.fb[:]=data
        else:
            for y in range(self.h): self.fb[y*self.pitch:y*self.pitch+self.w*4]=data[y*self.w*4:(y+1)*self.w*4]

    def start(self,fn):
        self.message="正在执行…"; self.work=self.pool.submit(fn)

    def key(self,k):
        if self.work: return True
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
            if k in ENTER: self.start(self.pending[1])
            self.pending=None
            return True
        if k==68: return False
        if k in BACK or k==105:
            if self.detail: self.detail=None; self.index=0
            elif self.in_list: self.in_list=False
            elif k in BACK: return False
        elif k in (103,108):
            step=1 if k==108 else -1
            if self.in_list: self.index=max(0,min(len(self.rows)-1,self.index+step))
            else: self.tab=(self.tab+step)%len(TABS); self.index=0
        elif k in ENTER or k==106:
            if not self.in_list: self.in_list=True
            elif self.rows:
                name,val,act=self.rows[self.index]
                if isinstance(act,tuple): self.detail=act; self.index=0
                elif isinstance(act,str): self.edit=act; self.value=""
                elif callable(act):
                    if name.startswith("扫描"): self.start(act)
                    else: self.pending=(name+"？",act)
        self.reload()
        return True

    def loop(self):
        self.draw()
        print("NIGHT_ARC_SETTINGS_READY",flush=True)
        next_check=0
        while True:
            now=time.monotonic()
            if now>=next_check:
                next_check=now+2
                for p in Path("/dev/input").glob("event*"):
                    if p not in self.inputs.values():
                        try: self.inputs[os.open(p,os.O_RDONLY|os.O_NONBLOCK)]=p
                        except OSError: pass
                if self.tab==0 and not self.work: self.reload(); self.draw()
            ready=select.select(list(self.inputs),[],[],.2)[0]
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
