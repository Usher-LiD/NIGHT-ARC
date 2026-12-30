"""Paint only the lower-left rectangle of the live controller's framebuffer."""
import mmap
import os
import re
import sys
import ctypes
import json
import time
from ui_status import network_status, ResourceUsage, set_panel_visible
from ui_language import translate
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
from settings import (ROOT, TABS, SYSTEM_PAGES, Settings, EDIT_LABELS, ENTER, BACK,
                      VIDEO_SWITCHES, DEFAULT_MAPPING_SWITCH, DEPTH_SWITCH, GAMUT_SWITCH,
                      EDID_SWITCH, DV_EDID_OPTIONS, DV_RPU_MODE_SWITCH, DV_RPU_MODE_OPTIONS, DV_TRIMS_SWITCH,
                      LUT3D_SWITCH, LUT3D_FILE_SWITCH, LUT3D_SLOT_ROW_NAMES, LUT3D_SLOT_GAMMA_NAMES,
                      LUT3D_TRC_KEYS, LUT3D_TRC_OPTIONS, lut3d_status_value, lut3d_route_banner,
                      option_text, CURVE_CHOICES,
                      VPP_LOW_LATENCY_SWITCH, VPP_OUTPUT_RANGE_SWITCH, VPP_HIGHLIGHT_COLOR_SWITCH,
                      VPP_ADAPT_SPEED_SWITCH, VPP_GENLOCK_SWITCH, VPP_LOW_LATENCY_OPTIONS,
                      VPP_LOW_LATENCY_HINTS, VPP_OUTPUT_RANGE_OPTIONS, VPP_HIGHLIGHT_COLOR_OPTIONS,
                      VPP_ADAPT_SPEED_OPTIONS, vpp_low_latency_mode_value, vpp_engine_active_value)
from backend import display_route, fields, SDR_GAMUT_OPTIONS, live_rpu_telemetry

_PICKER_OPTIONS={
    "sdr_gamut":SDR_GAMUT_OPTIONS,
    "vpp_low_latency_mode":VPP_LOW_LATENCY_OPTIONS,
    "vpp_output_range":VPP_OUTPUT_RANGE_OPTIONS,
    "vpp_highlight_color":VPP_HIGHLIGHT_COLOR_OPTIONS,
    "vpp_adapt_speed":VPP_ADAPT_SPEED_OPTIONS,
    "dv_rpu_mode":DV_RPU_MODE_OPTIONS,
    "edid_switch":DV_EDID_OPTIONS,
}

_ATOMIC_COMPOUND_RE=re.compile(
    r"Dolby\s+Vision|NIGHT\s+ARC|Gamma\s+2\.[24]|BT\.2446\s+A|"
    r"ST\s+2094-(?:10|40)|Linear\s+(?:light|\(PQ\))|(?:YUV|RGB)\s+4:[24]:[024]|"
    r"HDCP\s+[12]\.[24]|HDMI\s+(?:IN|Input|Output)|TV\s+OSD|"
    r"(?:DV|HDR10\+?)\s+\(",
    re.IGNORECASE,
)


def _is_inside_atomic(s,idx):
    for m in _ATOMIC_COMPOUND_RE.finditer(s):
        if m.start()<idx<m.end():
            return True
    return False


def _paren_depth_at(s,idx):
    depth=0
    for ch in s[:idx]:
        if ch in "(（":
            depth+=1
        elif ch in ")）" and depth>0:
            depth-=1
    return depth


def _safe_compound_cut(s,idx,floor=1):
    for m in _ATOMIC_COMPOUND_RE.finditer(s):
        if m.start()<idx<m.end() and m.start()>floor:
            idx=m.start()
            break
    if idx<len(s) and idx>floor:
        is_tok=lambda ch: ch.isascii() and (ch.isalnum() or ch in ".+-%")
        if is_tok(s[idx-1]) and is_tok(s[idx]):
            back=idx
            while back>floor and is_tok(s[back-1]):
                back-=1
            if back>floor:
                return back
    return idx


def output_ink():
    eotf=fields("/sys/class/amhdmitx/amhdmitx0/config").get("EOTF","").upper()
    if eotf.startswith(("HDR","HLG","DOLBY","DV","PQ")):
        return {"#e7f0fb":"#858c94","#97dbff":"#7194a6","#c3d0da":"#78828a",
                "#b7d3e4":"#788c98","#7bd1ff":"#63889d"}
    return {}


class Overlay(Settings):
    usage_top = 452
    usage_row_height = 22

    def prepare_refresh(self):
        if self.panel_path is None: return True
        hidden=self.panel_path.with_suffix(".hidden").exists()
        changed=hidden!=self.web_hidden
        self.web_hidden=hidden
        if hidden:
            if changed: self.clear_panel()
            return False
        if getattr(self,"view",None)=="hidden":
            if not self.resume_panel(): return False
            self.view="menu"
            changed=True
        if changed: self.draw()
        return True

    def handle_hidden_key(self,k):
        if not self.panel_path or not (self.web_hidden or self.panel_path.with_suffix(".hidden").exists()):
            return False
        if k in ENTER:
            set_panel_visible(True,self.panel_path)
        self.prepare_refresh()
        return True

    def save_panel(self,opened):
        name=os.environ.get("NIGHT_ARC_PANEL_STATE")
        if not name: return
        path=Path(name)
        if not opened:
            path.unlink(missing_ok=True)
            return
        # Store navigation only. Credentials, pending actions and drafts are transient.
        tmp=path.with_suffix(".tmp")
        tmp.write_text(json.dumps([TABS[self.tab],self.index,self.in_list,self.detail]))
        tmp.replace(path)

    def resume_panel(self):
        name=os.environ.get("NIGHT_ARC_PANEL_STATE")
        if not name: return False
        try:
            tab,self.index,self.in_list,self.detail=json.loads(Path(name).read_text())
            if isinstance(tab,int):
                tab=("当前状态","EDID","画面处理","系统设置")[tab]
                if tab=="EDID": tab="当前状态"
            self.tab=TABS.index(tab)
            if self.tab==0:
                self.index,self.in_list,self.detail=0,False,None
        except (OSError,ValueError,IndexError,TypeError):
            return False
        if self.detail: self.detail=tuple(self.detail)
        self.reload()
        return True

    def key(self,k):
        if self.handle_hidden_key(k): return True
        opened=super().key(k)
        if not opened: self.clear_panel()
        self.save_panel(opened)
        return opened

    def __init__(self, fd, width, height, pitch, offset):
        name=os.environ.get("NIGHT_ARC_PANEL_STATE")
        self.panel_path=Path(name) if name else None
        self.web_hidden=bool(self.panel_path and self.panel_path.with_suffix(".hidden").exists())
        self.scale=2 if width>=3840 else 1
        self.pitch=pitch
        self.w,self.h=1632*self.scale,528*self.scale
        if width>=self.w+48*self.scale and height>=self.h+48*self.scale:
            self.x=min(48*self.scale,max(0,width-720*self.scale))
            self.paint_width=min(self.w,width-self.x)
            self.paint_height=self.h
            self.y=height-self.paint_height-48*self.scale
        else:
            mx=min(48*self.scale,max(8,width//40))
            my=min(48*self.scale,max(8,height//24))
            fit=min(1.0,max(1,width-2*mx)/self.w,max(1,height-2*my)/self.h)
            self.paint_width=max(1,min(width,round(self.w*fit)))
            self.paint_height=max(1,min(height,round(self.h*fit)))
            self.x=min(mx,max(0,width-self.paint_width))
            self.y=max(0,height-self.paint_height-my)
        if self.paint_width<=0 or self.paint_height<=0 or self.y<0 or pitch<width*4:
            raise ValueError("Invalid overlay geometry")
        self.fb=mmap.mmap(fd,pitch*height,offset=offset)
        self.font={size:ImageFont.truetype(str(ROOT/"ui.ttf"),size*self.scale) for size in (16,17,18,19,22)}
        with Image.open(ROOT/"night-arc-logo.png") as brand:
            arc=brand.getchannel("A").crop((0,0,114,brand.height))
            arc=arc.crop(arc.getbbox())
            self.arc=arc.resize((36*self.scale,round(36*self.scale*arc.height/arc.width)),
                                Image.Resampling.LANCZOS)
        self.input_gamut=ctypes.CDLL(str(ROOT/"settings-display.so")).settings_input_gamut
        self.input_gamut.argtypes=[ctypes.c_int]
        self.input_gamut.restype=ctypes.c_char_p
        self.resources=ResourceUsage(interval=1)
        self.usage=self.resources.sample()
        self.painted_usage=()
        self.usage_bar_left=round(self.font[16].getlength("CPU (A73 100°C / A53 100°C)"))+32*self.scale
        self.init_navigation()
        if self.web_hidden: self.clear_panel()

    def _video_viewport_first(self,visible=None):
        if visible is None:
            visible=min(21,len(self.rows))
        max_first=max(0,len(self.rows)-visible)
        scroll=getattr(self,"video_scroll",0)
        if self.index<scroll:
            scroll=self.index
        elif self.index>=scroll+visible:
            scroll=self.index-(visible-1)
        scroll=max(0,min(scroll,max_first))
        self.video_scroll=scroll
        return scroll

    def status_rows(self):
        rows=[("处理方式",display_route(),None) if k=="当前画面" else (k,v,a)
              for k,v,a in super().status_rows()]
        hdmi_in=next((v for k,v,_ in rows if k=="HDMI 输入"),"等待信号")
        in_fmt=next((v for k,v,_ in rows if k=="输入格式"),"")
        gamut="--" if hdmi_in=="等待信号" else self.input_gamut(202).decode("ascii")
        if hdmi_in!="等待信号" and gamut=="--":
            import backend as _backend
            fn=getattr(_backend,"resolve_input_gamut",None)
            if callable(fn):
                gamut=fn(in_fmt=in_fmt,vdin_gamut=gamut)
        rows.insert(2,("输入色域","未声明或未锁定" if gamut=="--" else gamut,None))
        rows.append(("局域网",network_status(),None))
        return rows

    def refresh_usage(self):
        sample=self.resources.sample()
        if sample is self.usage: return False
        before=self.usage_rows()
        self.usage=sample
        return before!=self.usage_rows()

    def usage_rows(self):
        def temperature(sensor):
            value=self.usage.get(sensor)
            return "—" if value is None else f"{value}°C"
        def gib(key):
            kib=self.usage.get(key)
            return "—" if kib is None else f"{kib / 1048576:.2f}"
        memory=f"{translate('内存',self.locale)} ({gib('memory_available_kib')} / {gib('memory_total_kib')} GiB)"
        return ((f"CPU (A73 {temperature('a73_c')} / A53 {temperature('a53_c')})",self.usage["cpu"]),
                (f"GPU ({temperature('gpu_c')})",self.usage["gpu"]),
                (memory,self.usage["memory"]))

    def usage_row(self,label,value,ink):
        z=self.scale
        height=self.usage_row_height*z
        row=Image.new("RGBA",(720*z,height),(20,27,35,160))
        d=ImageDraw.Draw(row)
        font=self.font[16]
        accent=ink.get("#7bd1ff","#7bd1ff")
        bar=self.usage_bar_left
        right=703*z
        end=right-round(font.getlength("100%"))-12*z
        d.rectangle((0,0,3*z-1,height-1),fill=accent)
        d.text((18*z,17*z),label,font=font,anchor="ls",fill=ink.get("#97dbff","#97dbff"))
        d.rectangle((bar,8*z,end-1,14*z-1),fill="#405361")
        if value:
            d.rectangle((bar,8*z,bar+max(1,round((end-bar)*value/100))-1,14*z-1),fill=accent)
        d.text((right,17*z),"—" if value is None else f"{value}%",font=font,anchor="rs",
               fill=ink.get("#e7f0fb","#e7f0fb"))
        return row

    def draw_usage(self):
        # The video display runs independently. Only copy the small changed OSD strip.
        if self.web_hidden or getattr(self,"view","menu")!="menu": return
        if self.paint_width!=self.w or self.paint_height!=self.h:
            self.draw()
            return
        rows=self.usage_rows()
        ink=output_ink()
        for i,values in enumerate(rows):
            if self.painted_usage and values==self.painted_usage[i] and ink==self.painted_usage_ink:
                continue
            image=self.usage_row(*values,ink)
            pixels=memoryview(image.tobytes("raw","BGRa"))
            stride=image.width*4
            top=self.y+(self.usage_top+i*self.usage_row_height)*self.scale
            for y in range(image.height):
                start=(top+y)*self.pitch+self.x*4
                self.fb[start:start+stride]=pixels[y*stride:(y+1)*stride]
        self.painted_usage,self.painted_usage_ink=rows,ink

    def refresh_overview(self):
        overview=self.overview_rows()
        ink=output_ink()
        changed=overview!=getattr(self,"overview",None) or ink!=getattr(self,"overview_ink",None)
        self.overview=overview
        self.overview_ink=ink
        return changed

    def clear_panel(self):
        blank=bytes(self.paint_width*4)
        for y in range(self.paint_height):
            start=(self.y+y)*self.pitch+self.x*4
            self.fb[start:start+len(blank)]=blank

    def paint(self,im):
        if self.paint_width!=self.w or self.paint_height!=self.h:
            im=im.resize((self.paint_width,self.paint_height),Image.Resampling.LANCZOS)
        data=memoryview(im.tobytes("raw","BGRa"))
        n=self.paint_width*4
        for y in range(im.height):
            start=(self.y+self.paint_height-im.height+y)*self.pitch+self.x*4
            self.fb[start:start+n]=data[y*n:(y+1)*n]

    def draw(self):
        if self.web_hidden: return
        z=self.scale
        tr=lambda s:translate(s,self.locale)
        ink=output_ink()
        im=Image.new("RGBA",(self.w,self.h))
        origin_x=0
        d=ImageDraw.Draw(im)
        def text(x,y,value,size=19,color="#e7f0fb",limit=None):
            value=tr(str(value))
            f=self.font[size]
            if limit and f.getlength(value)>limit*z:
                while value and f.getlength(value+"…")>limit*z: value=value[:-1]
                value+="…"
            d.text(((origin_x+x)*z,y*z),value,font=f,fill=ink.get(color,color))
        def wrap_hint_lines(value,width,size=16):
            full=tr(str(value)).strip()
            if not full:
                return []
            f=self.font[size]
            max_px=max(1,width*z)
            if f.getlength(full)<=max_px:
                return [full]
            cut=len(full)
            while cut>1 and f.getlength(full[:cut])>max_px:
                cut-=1
            # Prefer a natural clause/word break where BOTH line 1 and line 2 fit in max_px.
            seps=(("；",True),("; ",True),(" · ",False),("，",True),(", ",True),("、",True),(" ",False))
            for require_both_fit in (True,False):
                min_pos=1 if require_both_fit else max(1,cut*60//100)
                for sep,keep_sep in seps:
                    search_end=min(len(full),cut+(0 if keep_sep else len(sep)))
                    pos=full.rfind(sep,min_pos,search_end+1)
                    while pos>=min_pos:
                        if sep==" " and _is_inside_atomic(full,pos):
                            pos=full.rfind(sep,min_pos,pos)
                            continue
                        end1=pos+(len(sep.rstrip()) if keep_sep else 0)
                        l1=full[:end1].rstrip()
                        l2=full[pos+len(sep):].lstrip(" ·")
                        if l1 and f.getlength(l1)<=max_px and (not require_both_fit or f.getlength(l2)<=max_px):
                            if f.getlength(l2)>max_px:
                                while l2 and f.getlength(l2+"…")>max_px:
                                    l2=l2[:-1]
                                l2+="…"
                            return [l1,l2] if l2 else [l1]
                        pos=full.rfind(sep,min_pos,pos)
            # Avoid splitting compound terms (Dolby Vision, NIGHT ARC) or ASCII word/number tokens
            safe_cut=_safe_compound_cut(full,cut,1)
            l1=full[:safe_cut].rstrip()
            l2=full[safe_cut:].lstrip()
            if f.getlength(l2)>max_px:
                while l2 and f.getlength(l2+"…")>max_px:
                    l2=l2[:-1]
                l2+="…"
            return [l1,l2] if l2 else [l1]
        def draw_hint(x,value,width,color="#97dbff"):
            lines=wrap_hint_lines(value,width,16)
            self._last_hint_lines=lines
            if len(lines)==1:
                d.text(((origin_x+x)*z,492*z),lines[0],font=self.font[16],fill=ink.get(color,color))
            elif len(lines)>=2:
                d.text(((origin_x+x)*z,482*z),lines[0],font=self.font[16],fill=ink.get(color,color))
                d.text(((origin_x+x)*z,502*z),lines[1],font=self.font[16],fill=ink.get(color,color))
            return len(lines)
        def rect(x,y,w,h,color):
            d.rectangle(((origin_x+x)*z,y*z,(origin_x+x+w)*z-1,(y+h)*z-1),fill=color)
        def measure(label,size=19,raw=False):
            return int(self.font[size].getlength(str(label) if raw else tr(str(label)))/z+1)
        def cell_text(x,y,w,h,label,size=19,color="#e7f0fb",raw=False,left=False):
            if not label: return
            text_val=str(label) if raw else tr(label)
            font=self.font[size]
            max_px=max(1,(w-4)*z)
            if font.getlength(text_val)>max_px:
                while text_val and font.getlength(text_val+"…")>max_px:
                    text_val=text_val[:-1]
                text_val+="…"
            a,b,r,base=font.getbbox(text_val)
            glyph=Image.new("RGBA",(max(1,r-a),max(1,base-b)))
            ImageDraw.Draw(glyph).text((-a,-b),text_val,font=font,fill=ink.get(color,color))
            bounds=glyph.getchannel("A").getbbox()
            if not bounds: return
            glyph=glyph.crop(bounds)
            offset=0 if left else max(0,(w*z-glyph.width)//2)
            im.alpha_composite(glyph,((origin_x+x)*z+offset,y*z+(h*z-glyph.height)//2))
        pane=286
        if self.tab:
            system=TABS[self.tab]=="系统设置"
            content_x=30+max(map(measure,SYSTEM_PAGES))+16 if system else 0
            row_font_size=19 if system else 18
            names=min(320,max((measure(k,size=row_font_size,raw=isinstance(act,tuple) and act[0] in ("wifi","bt"))+14 for k,_,act in self.rows),default=80))
            controls=content_x+22+names+10
            options_width=0
            for name,v,action in self.rows:
                if TABS[self.tab]=="画面处理" and name in VIDEO_SWITCHES and action not in (None,"edid_restore"):
                    required=2*(max(measure(opt,size=18) for opt in VIDEO_SWITCHES[name])+18)+6
                else:
                    required=measure(v,size=row_font_size)+20
                    if action in ("peak","black"): required+=64
                    if action in _PICKER_OPTIONS:
                        required=max(required,max(measure(option_text(action,key),size=18) for key in _PICKER_OPTIONS[action])+34)
                    if action in LUT3D_TRC_KEYS:
                        required=max(required,max(measure(option_text(action,key),size=18) for key in LUT3D_TRC_OPTIONS)+34)
                    if (action=="lut3d_select" or (isinstance(action,str) and action.startswith("lut3d_slot:"))) and self.picker and self.picker[1]==action:
                        required=max(required,min(340,max((measure(option_text(action,opt),size=16) for opt in self.picker[2]),default=160)+34))
                    if action in ("ordinary_curve","hdr10plus_choice"):
                        required=max(required,max(measure(option_text(action,key),size=18) for key in CURVE_CHOICES if key!="source" or action=="hdr10plus_choice")+34)
                options_width=max(options_width,required)
            pane=min(900,max(content_x+pane,controls+options_width+24))
            if self.pending or self.edit: pane=max(pane,360)
            if TABS[self.tab]=="画面处理" and self.detail and self.detail[0]=="lut3d":
                pane=max(pane,520)
            val_width=pane-controls-22
        rect(0,0,720+pane,528,(20,27,35,160))
        rect(0,0,3,528,ink.get("#7bd1ff","#7bd1ff"))
        im.paste(ink.get("#7bd1ff","#7bd1ff"),(18*z,24*z-self.arc.height//2,
                 18*z+self.arc.width,24*z-self.arc.height//2+self.arc.height),self.arc)
        text(62,10,"NIGHT ARC",22)
        for i,tab in enumerate(TABS):
            tab=tr(tab)
            x=(304,736,873)[i]
            if i==self.tab:
                if self.in_list: rect(x-6,38,123,2,ink.get("#7bd1ff","#7bd1ff"))
                else: rect(x-6,8,123,32,(48,76,96,215))
            bounds=d.textbbox((0,0),tab,font=self.font[19])
            origin=((x-6+123/2)*z-(bounds[0]+bounds[2])/2,
                    24*z-(bounds[1]+bounds[3])/2)
            color="#97dbff" if i==self.tab else "#c3d0da"
            d.text(origin,tab,font=self.font[19],fill=ink.get(color,color))
        values={k:str(v) for k,v,_ in (self.rows if self.tab==0 else (getattr(self,"overview",None) or self.overview_rows()))}
        def value(key):
            return values.get(key,"—")
        vpp_active=vpp_engine_active_value()
        pic_lines=["当前处理  "+value("画面处理"),
                   "HDCP 状态  "+value("HDCP 状态")]
        rpu_ov=live_rpu_telemetry()
        if rpu_ov.get("active"):
            cm_v=rpu_ov.get("cm_version","CMv2.9")
            p_nit=int(rpu_ov.get("l1_peak_nits") or 0)
            a_nit=int(rpu_ov.get("l1_avg_nits") or 0)
            if p_nit>0:
                pic_lines.append(f"杜比 RPU  {cm_v} · L1 {p_nit}/{a_nit} nit")
            else:
                pic_lines.append(f"杜比 RPU  {cm_v} · {rpu_ov.get('tunnel_space','IPT')}")
        elif rpu_ov.get("dvfix_active"):
            pic_lines.append("链路自愈  已降级 LLDV")
        if vpp_active:
            pic_lines.append("锁相与延迟  "+value("锁相与延迟"))
        pic_lines.append("建议前端音频延迟  "+value("建议前端音频延迟"))
        if "幕面亮度峰值" in values or "幕面黑位亮度" in values:
            if len(pic_lines)>=4:
                pic_lines.append("幕面标定  "+value("幕面亮度峰值")+" / "+value("幕面黑位亮度"))
            else:
                pic_lines.extend(k+"  "+value(k) for k in ("幕面亮度峰值","幕面黑位亮度") if k in values)
        lut_ov=lut3d_status_value()
        if lut_ov.get("any_present"):
            l_mode=lut_ov.get("active_engine_mode") or "off"
            l_slot={"bt709":"BT.709","dci_p3":"DCI-P3","bt2020":"BT.2020"}.get(lut_ov.get("target_slot"),"")
            if l_mode=="vpp_direct_17" and l_slot:
                pic_lines.append(f"3D-LUT  {l_slot} 直通激活")
            elif l_mode in ("gpu_65","vpp_hybrid_17") and l_slot:
                pic_lines.append(f"3D-LUT  {l_slot} 映射激活")
        groups=[
            (("HDMI 输入",[value("HDMI 输入"),value("输入格式"),"色域  "+value("输入色域")]),
             ("HDMI 输出",[value("HDMI 输出"),value("输出格式"),"色域  "+value("输出色域")])),
            (("EDID",[value("EDID"),"显示设备声明  "+value("显示设备声明"),
                          "输入口声明  "+value("输入口声明"),"手动注入  "+value("手动注入")]),
             ("画面处理",pic_lines))]
        groups=[[(tr(title),[tr(line) for line in lines]) for title,lines in row] for row in groups]
        font=self.font[16]
        def _split_status_chunk(text,min_pos,max_px):
            cut=len(text)
            while cut>min_pos+1 and font.getlength(text[:cut])>max_px:
                cut-=1
            # Tier 1: top-level list/clause separators outside parentheses.
            # Tier 2: word/slash breaks outside parentheses and outside atomic compounds (e.g. Dolby Vision).
            # Tier 3: inside-parentheses fallback, still never splitting atomic compounds.
            tiers=(
                (((" · ",False),("、",True),("，",True),(", ",True),("；",True),("; ",True)),True),
                (((" / ",False),(" ",False)),True),
                (((" · ",False),(" / ",False),(" ",False)),False),
            )
            for tier_seps,require_top_level in tiers:
                best_pos=-1
                best_keep=False
                best_len=0
                for sep,keep_sep in tier_seps:
                    search_end=min(len(text),cut+(0 if keep_sep else len(sep)))
                    pos=text.rfind(sep,min_pos,search_end+1)
                    while pos>=min_pos:
                        if require_top_level and _paren_depth_at(text,pos)>0:
                            pos=text.rfind(sep,min_pos,pos)
                            continue
                        if sep==" " and _is_inside_atomic(text,pos):
                            pos=text.rfind(sep,min_pos,pos)
                            continue
                        end1=pos+(len(sep.rstrip()) if keep_sep else 0)
                        if end1>min_pos and font.getlength(text[:end1].rstrip())<=max_px:
                            if pos>best_pos:
                                best_pos,best_keep,best_len=pos,keep_sep,len(sep)
                            break
                        pos=text.rfind(sep,min_pos,pos)
                if best_pos>=min_pos:
                    end1=best_pos+(best_len if best_keep else 0)
                    head=text[:end1].rstrip(" ,")
                    tail=text[best_pos+best_len:].lstrip(" ·,、")
                    return head,tail
            # Never split inside an atomic compound (Dolby Vision, NIGHT ARC) or ASCII token.
            safe_cut=_safe_compound_cut(text,cut,min_pos)
            return text[:safe_cut].rstrip(),text[safe_cut:].lstrip()

        def wrap_status_lines(raw_lines,width):
            max_px=width*z
            out=[]
            for line in raw_lines:
                if font.getlength(line)<=max_px:
                    out.append(line)
                    continue
                if "  " in line:
                    head,tail=line.split("  ",1)
                    if head and font.getlength(head)<=max_px:
                        out.append(head)
                        rem="  "+tail
                        while rem and font.getlength(rem)>max_px:
                            part,rest=_split_status_chunk(rem,2,max_px)
                            if not part.strip():
                                break
                            out.append(part)
                            rem=("  "+rest) if rest else ""
                        if rem.strip():
                            out.append(rem)
                        continue
                rem=line
                indent=""
                while rem and font.getlength(indent+rem)>max_px:
                    full=indent+rem
                    part,rest=_split_status_chunk(full,len(indent)+1,max_px)
                    if not part.strip():
                        break
                    out.append(part)
                    rem=rest
                    indent="  "
                if rem:
                    out.append(indent+rem)
            return out
        row_tops=(46,172)
        row_limits=(160,414)
        left=337
        line_step=21
        for row,sections in enumerate(groups):
            top=row_tops[row]
            limit_y=row_limits[row]
            for (title,lines),x,width in zip(sections,(18,33+left),(left-6,674-left)):
                text(x+(width-self.font[19].getlength(title)/z)/2,top,title,19,"#97dbff")
                y=top+24
                wrapped=wrap_status_lines(lines,width)
                avail_h=limit_y-y
                if len(wrapped)>1 and (len(wrapped)-1)*line_step+16>avail_h:
                    step=max(17,(avail_h-16)//(len(wrapped)-1))
                else:
                    step=line_step
                for line in wrapped:
                    if y+16>limit_y:
                        break
                    text(x,y,line,16,limit=width)
                    y+=step
            rect(23+left,top+3,1,limit_y-top-3,"#304452")
            if row==0:
                rect(16,164,688,1,"#304452")
        rect(16,418,688,1,"#304452")
        text(18,423,"局域网",16,"#97dbff")
        text(94,423,value("局域网"),16,limit=610)
        usage=self.usage_rows()
        for i,values_in_row in enumerate(usage):
            im.paste(self.usage_row(*values_in_row,ink),(0,(self.usage_top+i*self.usage_row_height)*z))
        origin_x=720
        if TABS[self.tab]=="画面处理":
            in_lut_detail=bool(self.detail and self.detail[0]=="lut3d")
            if in_lut_detail:
                lut_banner_info=lut3d_status_value()
                cell_text(22,44,210,24,"‹ 3D-LUT 校色表",18,"#97dbff",left=True)
                cell_text(236,44,pane-256,24,lut3d_route_banner(lut_banner_info),16,"#c3d0da")
                rect(16,71,pane-32,1,"#304452")
                row_top,row_height,row_font=78,28,18
            elif len(self.rows)>=21:
                row_top,row_height,row_font=43,20,16
            elif len(self.rows)==20:
                row_top,row_height,row_font=44,21,16
            elif len(self.rows)>17:
                row_top,row_height,row_font=44,23,17
            elif len(self.rows)>16:
                row_top,row_height,row_font=45,25,18
            else:
                row_top,row_height,row_font=47,27,18
            first=0 if in_lut_detail else self._video_viewport_first()
            visible=len(self.rows) if in_lut_detail else min(21,len(self.rows)-first)
            for j,(name,value,action) in enumerate(self.rows[first:first+visible],first):
                y=row_top+row_height*(j-first)
                if self.in_list and self.index==j: rect(12,y-1,pane-24,row_height-1,(48,76,96,215))
                cell_text(22,y-1,names,row_height-1,name,row_font,left=True)
                if name in VIDEO_SWITCHES and action not in (None,"edid_restore"):
                    for i,item in enumerate(VIDEO_SWITCHES[name]):
                        w=(val_width-4)//2
                        x=controls+(val_width-2*w-4)//2+(w+4)*i
                        if value==item: rect(x,y-1,w,row_height-2,(51,91,116,240))
                        if self.in_list and self.index==j and action and item==(self.switch_choice or value):
                            rect(x,y-1,w,row_height-2,(52,82,72,240) if ink else (69,103,93,240))
                        color="#97dbff" if item==value else "#b7d3e4"
                        if i==0 and action=="bypass_only": color="#66727d"
                        cell_text(x,y-1,w,row_height-2,item,row_font,color)
                else:
                    is_sub=isinstance(action,tuple) and action[0]=="lut3d_menu"
                    cell_text(controls,y-1,val_width-18,row_height-1,value+(" cd/m²" if action in ("peak","black") and value!="未标定" else ""),row_font,"#b7d3e4" if action else "#66727d")
                    if action and action!="edid_restore":
                        cell_text(controls+val_width-18,y-1,18,row_height-1,"▸" if is_sub else "▾",row_font)
            hint=self.message
            if self.picker and self.picker[1]=="vpp_low_latency_mode" and hint in ("","操作完成"):
                hint=VPP_LOW_LATENCY_HINTS.get(self.picker[2][self.choice],"")
            elif self.in_list and self.rows and hint in ("","操作完成"):
                row_name,row_val,row_act=self.rows[self.index]
                if row_name==VPP_LOW_LATENCY_SWITCH:
                    hint=VPP_LOW_LATENCY_HINTS.get(vpp_low_latency_mode_value(),"")
                elif row_name==VPP_OUTPUT_RANGE_SWITCH:
                    hint="当前显示设备不支持 HDR10 PQ，已锁定 SDR" if row_act is None else "SDR 为投影标准输出；HDR10 限峰适配支持 PQ 的电视"
                elif row_name==GAMUT_SWITCH:
                    hint="HDR10 限峰模式下容器固定为 BT.2020" if row_act is None else "观影中实时生效"
                elif row_name==LUT3D_SWITCH:
                    if row_act is None:
                        hint="HDR10 限峰输出时自动旁路 SDR 3D-LUT" if "旁路" in str(row_val) else "请先在下方槽位从 NAC-LUT 目录导入 .cube 文件"
                    else:
                        hint="实时切换对比校色前后画面（支持 SDR 直通与动态映射）"
                elif row_name==LUT3D_FILE_SWITCH:
                    hint="按确定进入 BT.709 / DCI-P3 / BT.2020 三色域校色表管理"
                elif row_name==LUT3D_SLOT_ROW_NAMES["bt709"]:
                    hint="覆盖普通 SDR 原生直通与 BT.709 映射输出（按返回键回上一级）"
                elif row_name==LUT3D_SLOT_ROW_NAMES["dci_p3"]:
                    hint="覆盖「映射输出色域 = DCI-P3」时的动态映射输出（按返回键回上一级）"
                elif row_name==LUT3D_SLOT_ROW_NAMES["bt2020"]:
                    hint="覆盖 BT.2020 动态映射输出与 SDR2020 原生直通（按返回键回上一级）"
                elif row_name in LUT3D_SLOT_GAMMA_NAMES.values():
                    hint="自动识别 .cube 头部或文件名标注的目标 Gamma，也可手动指定"
                elif row_name==VPP_HIGHLIGHT_COLOR_SWITCH:
                    hint="控制 VPP 高光饱和度滚降，仅 VPP 模式生效"
                elif row_name==VPP_ADAPT_SPEED_SWITCH:
                    hint="TV-LED RPU 信号按帧级切镜实时同步曲线，无需平滑滤波" if row_act is None else "控制 VPP 帧间亮度平滑响应速度"
                elif row_name==DV_RPU_MODE_SWITCH:
                    hint="杜比基准完全遵循 RPU 3 锚点与 L2/L8 微调；混合旗舰融合自选高光曲线"
                elif row_name==DV_TRIMS_SWITCH:
                    hint="保留调色师针对低亮度目标屏设定的明暗与饱和微调"
                elif row_name=="映射曲线" and row_act is None:
                    hint="当前由杜比基准 RPU 接管；切换杜比 RPU 模式可启用自选或混合曲线"
                elif row_name==EDID_SWITCH:
                    hint="TV-LED 声明完整内嵌 RPU 隧道（推荐）；不支持的旧链路可选 LLDV"
                elif row_name==VPP_GENLOCK_SWITCH:
                    hint="微调像素时钟相位防止帧重复或丢帧"
                elif row_name==DEFAULT_MAPPING_SWITCH:
                    hint="入片时自动进入映射或保持直通（按显示设备记忆）"
                elif row_name==DEPTH_SWITCH:
                    hint="下次播放杜比视界时生效"
                elif row_act=="cec-lipsync":
                    from backend import cec_lipsync_status, suggested_audio_delay_text
                    hint=f"{cec_lipsync_status()} · 建议前端音频延迟 {suggested_audio_delay_text()}"
                elif row_act=="bluray-1080p-hdr-compat":
                    hint="非 4K 设备开启 HDR/DV 时追加 2160p24"
                elif row_name in ("EDID 注入 HDR10","EDID 注入 HDR10+"):
                    hint="HDR10+ 注入包含基础 HDR10"
            hint_lines=draw_hint(20,hint,pane-40,"#97dbff")
            if self.picker:
                _,key,options=self.picker
                shown_opts=min(5,len(options))
                first_opt=max(0,min(self.choice-shown_opts//2,len(options)-shown_opts))
                picker_h=shown_opts*27+3
                top=row_top+(self.index-first)*row_height+row_height-1
                picker_limit=479 if hint_lines>1 else 486
                if top+picker_h>picker_limit: top=max(row_top-1,row_top+(self.index-first)*row_height-picker_h)
                rect(controls,top,val_width,picker_h,(29,47,60,250))
                for i,item in enumerate(options[first_opt:first_opt+shown_opts],first_opt):
                    y=top+(i-first_opt)*27
                    if i==self.choice: rect(controls+2,y,val_width-4,26,(51,91,116,245))
                    cell_text(controls,y,val_width,26,option_text(key,item),16)
        elif TABS[self.tab]=="系统设置":
            section=self.system_section()
            for j,name in enumerate(SYSTEM_PAGES):
                y=60+j*37
                if name==section:
                    if self.in_list and not self.detail: rect(10,y-2,content_x-14,32,(48,76,96,215))
                    rect(10,y+4,2,20,ink.get("#7bd1ff","#7bd1ff"))
                cell_text(15,y-2,content_x-23,32,name,19,"#97dbff" if name==section else "#c3d0da")
            rect(content_x,54,1,max(len(SYSTEM_PAGES)*37,410),"#304452")
            device=self.detail and self.detail[0] in ("wifi","bt")
            if device: cell_text(content_x+12,44,pane-content_x-24,24,self.detail[1],16,"#97dbff",raw=True)
            sys_visible=10
            first=max(0,min(self.index-(sys_visible-1),max(0,len(self.rows)-sys_visible))) if self.detail else 0
            for j,(k,v,act) in enumerate(self.rows[first:first+sys_visible],first):
                y=(74 if device else 60)+(j-first)*37
                if self.detail and j==self.index: rect(content_x+8,y-2,pane-content_x-20,32,(48,76,96,215))
                cell_text(content_x+14,y-2,names+8 if v else pane-content_x-28,32,k,raw=isinstance(act,tuple) and act[0] in ("wifi","bt"))
                if v: cell_text(controls,y-2,val_width,32,v,19,"#b7d3e4")
            if len(self.rows)>sys_visible:
                track=37*sys_visible
                height=max(24,track*sys_visible//len(self.rows))
                y=(74 if device else 60)+first*(track-height)//(len(self.rows)-sys_visible)
                rect(pane-7,y,2,height,ink.get("#7bd1ff","#7bd1ff"))
            if self.pending or self.edit:
                rect(content_x+8,150,pane-content_x-20,108,(40,68,90,235))
                cell_text(content_x+14,156,pane-content_x-32,40,self.pending[0] if self.pending else EDIT_LABELS[self.edit],22)
                cell_text(content_x+14,203,pane-content_x-32,40,"确定 / 返回" if self.pending else ("•"*len(self.value) if self.edit=="password" else self.value))
            draw_hint(19,self.message,pane-40,"#97dbff")
        self.paint(im)
        self.painted_usage,self.painted_usage_ink=usage,ink
        if os.environ.get("NIGHT_ARC_OUTPUT_PROFILE")=="sdr-bt2020":
            snapshot={k:values.get(k,"—") for k in ("HDMI 输入","输入色域","HDMI 输出","输出格式","输出色域","画面处理")}
            snapshot["栏目"]=TABS[self.tab]
            if TABS[self.tab]=="画面处理" and self.in_list and self.rows:
                snapshot["焦点"]=self.rows[self.index][0]
            if snapshot!=getattr(self,"last_drawn_signal",None):
                print("NIGHT_ARC_OSD_DRAWN",time.monotonic_ns(),json.dumps(snapshot,ensure_ascii=True),flush=True)
                self.last_drawn_signal=snapshot


class WaitingOverlay(Overlay):
    view="status"

    def key(self,k):
        if self.view=="menu":
            if not super().key(k): self.view="hidden"
        elif self.handle_hidden_key(k):
            return True
        elif k in ENTER:
            self.tab=self.index=0
            self.detail=None
            self.reload()
            self.view="menu"
            self.save_panel(True)
        elif k in BACK:
            self.view="hidden"
        return True

    def draw(self):
        if self.web_hidden: return
        if self.view=="menu":
            return super().draw()
        im=Image.new("RGBA",(self.w,self.h))
        if self.view=="status":
            z=self.scale
            d=ImageDraw.Draw(im)
            d.rectangle((0,self.h-44*z,478*z,self.h),fill=(20,27,35,160))
            d.text((14*z,self.h-36*z),translate("NIGHT ARC   等待可用输入   ·   确定打开菜单",self.locale),
                   font=self.font[19],fill=output_ink().get("#e7f0fb","#e7f0fb"))
        self.paint(im)

def waiting_display():
    drm=ctypes.CDLL(str(ROOT/"settings-display.so"))
    surface=ctypes.create_string_buffer(drm.surface_size())
    if drm.open_display(surface): return 1
    # The first fields of settings_surface describe the mmap-able framebuffer.
    class Buffer(ctypes.Structure):
        _fields_=[("fd",ctypes.c_int),("width",ctypes.c_uint32),("height",ctypes.c_uint32),
                  ("pitch",ctypes.c_uint32),("offset",ctypes.c_uint64)]
    b=Buffer.from_buffer(surface)
    ui=WaitingOverlay(b.fd,b.width,b.height,b.pitch,b.offset)
    if ui.resume_panel(): ui.view="menu"
    elif os.environ.get("NIGHT_ARC_PANEL_STATE"): ui.view="hidden"
    ui.draw()
    if drm.present_display(surface): return 1
    try: ui.loop()
    finally: ui.clear_panel()
    return 0

if __name__=="__main__":
    if sys.argv[1:]==["--waiting"]: sys.exit(waiting_display())
    ui=Overlay(*map(int,sys.argv[1:]))
    ui.resume_panel()
    ui.save_panel(True)
    ui.draw()
    print("NIGHT_ARC_OVERLAY_READY",flush=True)
    try: ui.loop()
    finally: ui.clear_panel()
