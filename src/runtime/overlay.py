"""Paint only the lower-left rectangle of the live controller's framebuffer."""
import mmap
import os
import re
import sys
import ctypes
import json
import time
from ui_status import network_status, ResourceUsage, set_panel_visible, touch_scope_lease
from ui_language import translate
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
from settings import (ROOT, TABS, SYSTEM_PAGES, Settings, EDIT_LABELS, ENTER, BACK,
                      VIDEO_SWITCHES, DEFAULT_MAPPING_SWITCH, DEPTH_SWITCH, GAMUT_SWITCH,
                      EDID_SWITCH, DV_EDID_OPTIONS, DV_RPU_MODE_SWITCH, DV_RPU_MODE_OPTIONS, DV_TRIMS_SWITCH,
                      LUT3D_SWITCH, LUT3D_FILE_SWITCH, LUT3D_SLOT_ROW_NAMES, LUT3D_SLOT_GAMMA_NAMES,
                      LUT3D_TRC_KEYS, LUT3D_TRC_OPTIONS, lut3d_status_value, lut3d_route_banner,
                      option_text, CURVE_CHOICES, TONE_CURVES,
                      OSD_SCOPE_SWITCH, OSD_SCOPE_OPTIONS, osd_scope_mode_value,
                      VPP_LOW_LATENCY_SWITCH, VPP_OUTPUT_RANGE_SWITCH, VPP_HIGHLIGHT_COLOR_SWITCH,
                      VPP_ADAPT_SPEED_SWITCH, VPP_GENLOCK_SWITCH, VPP_LOW_LATENCY_OPTIONS,
                      VPP_LOW_LATENCY_HINTS, VPP_OUTPUT_RANGE_OPTIONS, VPP_HIGHLIGHT_COLOR_OPTIONS,
                      VPP_ADAPT_SPEED_OPTIONS, vpp_low_latency_mode_value, vpp_engine_active_value)
import backend as _backend_mod
from backend import display_route, fields, SDR_GAMUT_OPTIONS, live_rpu_telemetry

_PICKER_OPTIONS={
    "sdr_gamut":SDR_GAMUT_OPTIONS,
    "vpp_low_latency_mode":VPP_LOW_LATENCY_OPTIONS,
    "vpp_output_range":VPP_OUTPUT_RANGE_OPTIONS,
    "vpp_highlight_color":VPP_HIGHLIGHT_COLOR_OPTIONS,
    "vpp_adapt_speed":VPP_ADAPT_SPEED_OPTIONS,
    "dv_rpu_mode":DV_RPU_MODE_OPTIONS,
    "edid_switch":DV_EDID_OPTIONS,
    "osd_scope_mode":OSD_SCOPE_OPTIONS,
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
    hdr_tx=eotf.startswith(("HDR","HLG","DOLBY","DV","PQ"))
    if not hdr_tx:
        try:
            st=Path("/sys/class/amhdmitx/amhdmitx0/hdmi_hdr_status").read_text().strip().upper()
            hdr_tx=st.startswith(("HDR","HLG","DOLBY","DV"))
        except OSError:
            pass
    if hdr_tx:
        return {"#e7f0fb":"#858c94","#97dbff":"#7194a6","#c3d0da":"#78828a",
                "#b7d3e4":"#788c98","#7bd1ff":"#63889d"}
    return {}


_MINI_HUD_SENTINEL = getattr(_backend_mod, "MINI_HUD_SENTINEL", "__mini_hud__")
_CIE_GAMUT_UV = {
    "bt2020": ((0.5568, 0.5165), (0.0556, 0.5868), (0.1593, 0.1258)),
    "dci_p3": ((0.4964, 0.5203), (0.0991, 0.5779), (0.1754, 0.1579)),
    "bt709":  ((0.4507, 0.5229), (0.1250, 0.5625), (0.1754, 0.1579)),
}
_D65_UV = (0.1978, 0.4683)


def _clamp_hdr_rgba(r, g, b, a, dim=False):
    if not dim:
        return (int(r), int(g), int(b), int(a))
    mx = max(int(r), int(g), int(b), 1)
    if mx <= 148:
        return (int(r), int(g), int(b), int(a))
    k = 148.0 / mx
    return (min(148, int(round(r * k))), min(148, int(round(g * k))), min(148, int(round(b * k))), int(a))


def scope_ink(tx_hdr_dim=None):
    if tx_hdr_dim is None:
        fn = getattr(_backend_mod, "tx_hdr_dim_active", None)
        tx_hdr_dim = bool(fn()) if callable(fn) else bool(output_ink())
    d = bool(tx_hdr_dim)
    c = lambda r, g, b, a: _clamp_hdr_rgba(r, g, b, a, d)
    return {
        "hdr_dim": d,
        "card_bg": c(14, 21, 30, 186),
        "mini_bg": c(13, 20, 28, 162),
        "plot_bg": c(10, 15, 22, 198),
        "border": c(62, 92, 114, 175),
        "grid": c(44, 64, 80, 128),
        "accent": c(123, 209, 255, 240),
        "hist_fill": c(58, 164, 224, 112),
        "hist_edge": c(116, 206, 252, 220),
        "curve_act": c(134, 226, 255, 248),
        "curve_ref": c(142, 164, 182, 170),
        "clip": c(236, 170, 78, 212),
        "par_r": c(236, 98, 104, 216),
        "par_r_fill": c(220, 82, 90, 88),
        "par_g": c(92, 218, 146, 216),
        "par_g_fill": c(76, 196, 128, 88),
        "par_b": c(98, 168, 248, 216),
        "par_b_fill": c(82, 148, 228, 88),
        "cie_2020": c(88, 128, 156, 158),
        "cie_p3": c(136, 176, 112, 155),
        "cie_709": c(132, 180, 210, 176),
        "cie_lut": c(102, 232, 176, 232),
        "gpu_ok": c(104, 218, 164, 228),
        "gpu_warn": c(238, 154, 78, 228),
        "txt_pri": c(231, 240, 251, 255),
        "txt_acc": c(151, 219, 255, 255),
        "txt_dim": c(164, 182, 196, 245),
        "txt_warn": c(240, 184, 102, 255),
    }


def _allm_active_fast():
    fn = getattr(_backend_mod, "hdcp_diag", None)
    if callable(fn):
        try:
            return bool(fn().get("allm"))
        except (OSError, ValueError):
            pass
    return False


def _draw_line(d, pts, fill, width=1):
    if len(pts) < 2:
        return
    if hasattr(d, "line"):
        d.line(pts, fill=fill, width=max(1, int(width)))
    else:
        w = max(1, int(width))
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            d.rectangle((min(x0, x1), min(y0, y1), max(x0, x1) + w, max(y0, y1) + w), fill=fill)


def _draw_poly(d, pts, fill=None, outline=None, width=1):
    if len(pts) < 3:
        return
    if hasattr(d, "polygon") and fill is not None:
        d.polygon(pts, fill=fill)
    if outline is not None:
        _draw_line(d, list(pts) + [pts[0]], outline, width=width)


def _nits_to_pq_x(nits):
    fn = getattr(_backend_mod, "_nits_to_pq_py", None)
    if callable(fn):
        return fn(nits)
    v = min(1.0, max(0.0, float(nits) / 10000.0))
    if v <= 0.0:
        return 0.0
    ym = v ** 0.1593017578125
    return ((0.8359375 + 18.8515625 * ym) / (1.0 + 18.6875 * ym)) ** 78.84375


class Overlay(Settings):
    usage_top = 452
    usage_row_height = 22
    view = "menu"

    def scope_refresh_active(self):
        if self.web_hidden:
            return False
        v_now = getattr(self, "view", "menu")
        if v_now == "mini_hud":
            return osd_scope_mode_value() == "mini_hud" and not _allm_active_fast()
        if v_now == "menu" and self.tab == 0:
            return osd_scope_mode_value() in ("status", "mini_hud")
        return False

    def _read_scope_snapshot(self):
        fn = getattr(_backend_mod, "read_live_scope_snapshot", None)
        if callable(fn):
            try:
                return fn(touch_lease=True)
            except Exception:
                pass
        touch_scope_lease()
        return {"valid": False, "route": display_route(), "engine": "passthrough", "domain": "pq",
                "tx_hdr_dim": bool(output_ink()), "hist_128": [0.0] * 128, "parade_64": {"avail": False},
                "cie_uv": {"avail": False}, "curve": {"pts_active_65": [k / 64.0 for k in range(65)],
                "pts_ref_65": [k / 64.0 for k in range(65)], "target_peak_nits": 100.0}}

    def prepare_refresh(self):
        if self.panel_path is None:
            if getattr(self, "view", "menu") == "mini_hud" and (osd_scope_mode_value() != "mini_hud" or _allm_active_fast()):
                self.clear_panel()
                self.view = "hidden"
                return False
            return True
        hidden=self.panel_path.with_suffix(".hidden").exists()
        changed=hidden!=self.web_hidden
        self.web_hidden=hidden
        if hidden:
            if changed: self.clear_panel()
            return False
        if getattr(self,"view",None)=="mini_hud":
            if osd_scope_mode_value()!="mini_hud" or _allm_active_fast() or not self.panel_path.exists():
                self.clear_panel()
                self.save_panel(False)
                self.view="hidden"
                return False
        if getattr(self,"view",None)=="hidden":
            if not self.resume_panel(): return False
            if getattr(self,"view",None) not in ("menu","mini_hud"):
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
        tmp=path.with_suffix(".tmp")
        if getattr(self,"view","menu")=="mini_hud":
            tmp.write_text(json.dumps([_MINI_HUD_SENTINEL,0,False,None]))
        else:
            # Store navigation only. Credentials, pending actions and drafts are transient.
            tmp.write_text(json.dumps([TABS[self.tab],self.index,self.in_list,self.detail]))
        tmp.replace(path)

    def resume_panel(self):
        name=os.environ.get("NIGHT_ARC_PANEL_STATE")
        if not name: return False
        p=Path(name)
        try:
            tab,idx,in_list,detail=json.loads(p.read_text())
            if tab==_MINI_HUD_SENTINEL:
                if osd_scope_mode_value()!="mini_hud" or _allm_active_fast():
                    p.unlink(missing_ok=True)
                    return False
                self.tab,self.index,self.in_list,self.detail=0,0,False,None
                self.view="mini_hud"
                self.reload()
                return True
            if isinstance(tab,int):
                tab=("当前状态","EDID","画面处理","系统设置")[tab]
                if tab=="EDID": tab="当前状态"
            self.tab=TABS.index(tab)
            self.index,self.in_list,self.detail=idx,in_list,detail
            if self.tab==0:
                self.index,self.in_list,self.detail=0,False,None
        except (OSError,ValueError,IndexError,TypeError):
            return False
        if self.detail: self.detail=tuple(self.detail)
        self.view="menu"
        self.reload()
        return True

    def key(self,k):
        if self.handle_hidden_key(k): return True
        if getattr(self,"view","menu")=="mini_hud":
            if k in ENTER:
                self.tab=self.index=0
                self.in_list=False
                self.detail=None
                self.view="menu"
                self.reload()
                self.save_panel(True)
                return True
            if k in BACK:
                self.clear_panel()
                self.save_panel(False)
                return False
            return True
        opened=super().key(k)
        if not opened:
            if osd_scope_mode_value()=="mini_hud" and not _allm_active_fast():
                self.view="mini_hud"
                self.clear_panel()
                self.save_panel(True)
                return True
            self.clear_panel()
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
        self.font={size:ImageFont.truetype(str(ROOT/"ui.ttf"),size*self.scale) for size in (13,14,16,17,18,19,22)}
        self._scope_bg_cache={}
        self.view=getattr(type(self),"view","menu")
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

    def _render_hist_curve_plot(self, d, bx, by, bw, bh, snap, pal, *, compact=False):
        z = self.scale
        d.rectangle((bx, by, bx + bw - 1, by + bh - 1), fill=pal["plot_bg"], outline=pal["border"], width=max(1, z))
        pad_x = (8 if compact else 12) * z
        pad_t = (20 if compact else 24) * z
        pad_b = (14 if compact else 18) * z
        px0, py0 = bx + pad_x, by + pad_t
        pw, ph = max(16, bw - 2 * pad_x), max(16, bh - pad_t - pad_b)
        for q in (1, 2, 3):
            gy = py0 + (ph * q) // 4
            _draw_line(d, [(px0, gy), (px0 + pw - 1, gy)], pal["grid"], 1)
            gx = px0 + (pw * q) // 4
            _draw_line(d, [(gx, py0), (gx, py0 + ph - 1)], pal["grid"], 1)

        hist = snap.get("hist_128") or []
        if len(hist) >= 16:
            n_bins = len(hist)
            pts = [(px0, py0 + ph - 1)]
            top_pts = []
            for i in range(0, n_bins, 2 if compact else 1):
                hv = min(1.0, max(0.0, float(hist[i])))
                # Gentle gamma lift so shadow/highlight populations stay legible
                hy = (hv ** 0.55) if hv > 0 else 0.0
                xx = px0 + int(round(i * (pw - 1) / max(1, n_bins - 1)))
                yy = py0 + ph - 1 - int(round(hy * (ph - 3 * z)))
                pts.append((xx, yy))
                top_pts.append((xx, yy))
            pts.append((px0 + pw - 1, py0 + ph - 1))
            _draw_poly(d, pts, fill=pal["hist_fill"])
            _draw_line(d, top_pts, pal["hist_edge"], max(1, z))

        curve = snap.get("curve") or {}
        domain = snap.get("domain") or "pq"
        dst_pk = float(curve.get("target_peak_nits") or 100.0)
        if domain == "pq" and 15.0 <= dst_pk <= 9999.0:
            cx_pk = px0 + int(round(_nits_to_pq_x(dst_pk) * (pw - 1)))
            _draw_line(d, [(cx_pk, py0), (cx_pk, py0 + ph - 1)], pal["clip"], max(1, z))

        ref65 = curve.get("pts_ref_65") or []
        act65 = curve.get("pts_active_65") or []
        if len(ref65) == 65 and ref65 != act65:
            r_pts = [
                (px0 + int(round(k * (pw - 1) / 64.0)),
                 py0 + ph - 1 - int(round(min(1.0, max(0.0, float(ref65[k]))) * (ph - 2 * z))))
                for k in range(0, 65, 2 if compact else 1)
            ]
            _draw_line(d, r_pts, pal["curve_ref"], max(1, z))
        if len(act65) == 65:
            a_pts = [
                (px0 + int(round(k * (pw - 1) / 64.0)),
                 py0 + ph - 1 - int(round(min(1.0, max(0.0, float(act65[k]))) * (ph - 2 * z))))
                for k in range(0, 65, 2 if compact else 1)
            ]
            _draw_line(d, a_pts, pal["curve_act"], max(2, 2 * z if not compact else z + 1))

        tr = lambda s: translate(s, self.locale)
        title = tr("亮度直方图 & 动态曲线") if not compact else tr("实时曲线 & 亮度分布")
        d.text((bx + 8 * z, by + 4 * z), title, font=self.font[13 if compact else 14], fill=pal["txt_acc"])
        if domain == "pq":
            ticks = (("1", 1.0), ("100", 100.0), ("1k", 1000.0), ("10k", 10000.0)) if compact else (
                ("0.1", 0.1), ("1", 1.0), ("10", 10.0), ("100", 100.0), ("1k", 1000.0), ("4k", 4000.0), ("10k", 10000.0)
            )
            for lbl, nit in ticks:
                tx = px0 + int(round(_nits_to_pq_x(nit) * (pw - 1)))
                d.text((min(bx + bw - 20 * z, max(px0, tx - 6 * z)), py0 + ph + 1 * z), lbl,
                       font=self.font[13], fill=pal["txt_dim"])
        else:
            for lbl, frac in (("0%", 0.0), ("50%", 0.5), ("100%", 1.0)):
                tx = px0 + int(round(frac * (pw - 1)))
                d.text((min(bx + bw - 28 * z, max(px0, tx - 8 * z)), py0 + ph + 1 * z), lbl,
                       font=self.font[13], fill=pal["txt_dim"])

    def _render_cie_plot(self, d, bx, by, bw, bh, snap, pal):
        z = self.scale
        tr = lambda s: translate(s, self.locale)
        d.rectangle((bx, by, bx + bw - 1, by + bh - 1), fill=pal["plot_bg"], outline=pal["border"], width=max(1, z))
        d.text((bx + 8 * z, by + 4 * z), tr("CIE 1976 u'v' 色域矢量"), font=self.font[14], fill=pal["txt_acc"])
        pad = 14 * z
        px0, py0 = bx + pad, by + 24 * z
        side = max(24, min(bw - 2 * pad, bh - 36 * z))
        px0 = bx + (bw - side) // 2
        uv_pt = lambda u, v: (
            px0 + int(round(min(1.0, max(0.0, u / 0.62)) * (side - 1))),
            py0 + side - 1 - int(round(min(1.0, max(0.0, v / 0.62)) * (side - 1))),
        )
        _draw_poly(d, [uv_pt(*p) for p in _CIE_GAMUT_UV["bt2020"]], outline=pal["cie_2020"], width=max(1, z))
        _draw_poly(d, [uv_pt(*p) for p in _CIE_GAMUT_UV["dci_p3"]], outline=pal["cie_p3"], width=max(1, z))
        _draw_poly(d, [uv_pt(*p) for p in _CIE_GAMUT_UV["bt709"]], outline=pal["cie_709"], width=max(1, z))
        wx, wy = uv_pt(*_D65_UV)
        _draw_line(d, [(wx - 4 * z, wy), (wx + 4 * z, wy)], pal["txt_dim"], 1)
        _draw_line(d, [(wx, wy - 4 * z), (wx, wy + 4 * z)], pal["txt_dim"], 1)

        cie = snap.get("cie_uv") or {}
        poly = cie.get("lut_polygon_uv")
        if isinstance(poly, list) and len(poly) >= 3:
            _draw_poly(d, [uv_pt(p[0], p[1]) for p in poly], outline=pal["cie_lut"], width=max(2, 2 * z))
        hdr_dim = pal["hdr_dim"]
        for pt in (cie.get("samples") or []):
            if len(pt) >= 5:
                sx, sy = uv_pt(float(pt[0]), float(pt[1]))
                sc = _clamp_hdr_rgba(pt[2], pt[3], pt[4], 220, hdr_dim)
                d.rectangle((sx - z, sy - z, sx + z, sy + z), fill=sc)
        cont = (cie.get("container") or "bt2020").upper().replace("BT", "BT.")
        l_tag = f" · 3D-LUT {(cie.get('lut_slot') or '').upper()}" if cie.get("lut_active") else ""
        foot = f"{cont}{l_tag}" if cie.get("avail") else f"{cont}{l_tag} · {tr('硬件域锁定')}"
        d.text((bx + 8 * z, by + bh - 16 * z), foot, font=self.font[13], fill=pal["txt_dim"])

    def _render_parade_or_luma(self, d, bx, by, bw, bh, snap, pal):
        z = self.scale
        tr = lambda s: translate(s, self.locale)
        d.rectangle((bx, by, bx + bw - 1, by + bh - 1), fill=pal["plot_bg"], outline=pal["border"], width=max(1, z))
        par = snap.get("parade_64") or {}
        px0, py0 = bx + 10 * z, by + 24 * z
        pw, ph = max(24, bw - 20 * z), max(24, bh - 36 * z)
        if par.get("avail") and all(isinstance(par.get(k), list) and len(par[k]) >= 8 for k in ("r", "g", "b")):
            d.text((bx + 8 * z, by + 4 * z), tr("RGB 三通道分量示波器 (Parade)"), font=self.font[14], fill=pal["txt_acc"])
            col_w = max(8, (pw - 12 * z) // 3)
            for ci, (ck, c_line, c_fill) in enumerate((("r", pal["par_r"], pal["par_r_fill"]),
                                                       ("g", pal["par_g"], pal["par_g_fill"]),
                                                       ("b", pal["par_b"], pal["par_b_fill"]))):
                cx0 = px0 + ci * (col_w + 6 * z)
                d.rectangle((cx0, py0, cx0 + col_w - 1, py0 + ph - 1), outline=pal["grid"], width=1)
                cols = par[ck]
                nc = len(cols)
                upper, lower, mid = [], [], []
                for idx, triplet in enumerate(cols):
                    xx = cx0 + int(round(idx * (col_w - 1) / max(1, nc - 1)))
                    p10, p50, p95 = [min(1.0, max(0.0, float(v) / 1000.0)) for v in triplet[:3]]
                    upper.append((xx, py0 + ph - 1 - int(round(p95 * (ph - 2)))))
                    mid.append((xx, py0 + ph - 1 - int(round(p50 * (ph - 2)))))
                    lower.append((xx, py0 + ph - 1 - int(round(p10 * (ph - 2)))))
                _draw_poly(d, upper + list(reversed(lower)), fill=c_fill)
                _draw_line(d, mid, c_line, max(1, z))
            return

        ttl = tr("HDCP 加密保护 · 15s 场景亮度轨迹") if snap.get("hdcp_protected") else tr("15s 场景峰值与平均亮度轨迹")
        d.text((bx + 8 * z, by + 4 * z), ttl, font=self.font[14], fill=pal["txt_warn"] if snap.get("hdcp_protected") else pal["txt_acc"])
        for q in (1, 2, 3):
            gy = py0 + (ph * q) // 4
            _draw_line(d, [(px0, gy), (px0 + pw - 1, gy)], pal["grid"], 1)
        lring = snap.get("luma_timeline_ring") or []
        if len(lring) >= 2:
            pk_pts, av_pts = [], []
            for idx, item in enumerate(lring):
                xx = px0 + int(round(idx * (pw - 1) / max(1, len(lring) - 1)))
                pk_y = _nits_to_pq_x(item[0]) if len(item) >= 1 else 0.0
                av_y = _nits_to_pq_x(item[1]) if len(item) >= 2 else 0.0
                pk_pts.append((xx, py0 + ph - 1 - int(round(pk_y * (ph - 2)))))
                av_pts.append((xx, py0 + ph - 1 - int(round(av_y * (ph - 2)))))
            _draw_line(d, av_pts, pal["curve_ref"], max(1, z))
            _draw_line(d, pk_pts, pal["curve_act"], max(2, 2 * z))
        cv = snap.get("curve") or {}
        d.text((bx + 8 * z, by + bh - 16 * z),
               f"Max {int(round(float(cv.get('l1_max_nits') or 0)))} nit  ·  Avg {int(round(float(cv.get('l1_avg_nits') or 0)))} nit",
               font=self.font[13], fill=pal["txt_dim"])

    def _render_timing_plot(self, d, bx, by, bw, bh, snap, pal):
        z = self.scale
        tr = lambda s: translate(s, self.locale)
        d.rectangle((bx, by, bx + bw - 1, by + bh - 1), fill=pal["plot_bg"], outline=pal["border"], width=max(1, z))
        px0, py0 = bx + 10 * z, by + 24 * z
        pw, ph = max(24, bw - 20 * z), max(24, bh - 38 * z)
        eng = snap.get("engine") or "passthrough"
        if eng == "gpu":
            d.text((bx + 8 * z, by + 4 * z), tr("GPU 帧预算示波器 (60 帧)"), font=self.font[14], fill=pal["txt_acc"])
            bgt = max(8.0, float(snap.get("budget_ms") or 40.2))
            max_ms = max(bgt * 1.18, 25.0)
            by_line = py0 + ph - 1 - int(round(min(1.0, bgt / max_ms) * (ph - 2)))
            _draw_line(d, [(px0, by_line), (px0 + pw - 1, by_line)], pal["clip"], max(1, z))
            gring = snap.get("gpu_ms_ring") or []
            if gring:
                pts = [
                    (px0 + int(round(i * (pw - 1) / max(1, len(gring) - 1))),
                     py0 + ph - 1 - int(round(min(1.0, max(0.0, float(v) / max_ms)) * (ph - 2))))
                    for i, v in enumerate(gring)
                ]
                if len(pts) == 1:
                    pts.append((px0 + pw - 1, pts[0][1]))
                _draw_line(d, pts, pal["gpu_warn"] if gring[-1] > bgt else pal["gpu_ok"], max(2, 2 * z))
                foot = f"{gring[-1]:.1f} ms / {bgt:.1f} ms ({snap.get('grid', 81)}³)"
            else:
                foot = f"— / {bgt:.1f} ms ({snap.get('grid', 81)}³)"
            d.text((bx + 8 * z, by + bh - 16 * z), foot, font=self.font[13], fill=pal["txt_dim"])
            return

        d.text((bx + 8 * z, by + 4 * z), tr("HPLL 帧同步锁相误差 (Genlock)"), font=self.font[14], fill=pal["txt_acc"])
        mid_y = py0 + ph // 2
        _draw_line(d, [(px0, mid_y), (px0 + pw - 1, mid_y)], pal["grid"], 1)
        glring = snap.get("genlock_lines_ring") or []
        if glring:
            pts = [
                (px0 + int(round(i * (pw - 1) / max(1, len(glring) - 1))),
                 mid_y - int(round(max(-1.0, min(1.0, float(v) / 8.0)) * (ph // 2 - 2))))
                for i, v in enumerate(glring)
            ]
            if len(pts) == 1:
                pts.append((px0 + pw - 1, pts[0][1]))
            _draw_line(d, pts, pal["gpu_ok"], max(2, 2 * z))
            last_ln = int(glring[-1])
            ppm = int(snap.get("genlock_ppm") or 0)
            foot = f"{last_ln:+d} ln  ·  {ppm:+d} ppm"
        else:
            foot = tr("直通零帧缓冲延迟")
        d.text((bx + 8 * z, by + bh - 16 * z), foot, font=self.font[13], fill=pal["txt_dim"])

    def _clamp_px(self, value, font, max_px):
        s = str(value)
        if max_px <= 0 or font.getlength(s) <= max_px:
            return s
        while s and font.getlength(s + "…") > max_px:
            s = s[:-1]
        return (s + "…") if s else ""

    def _scope_mode_label(self, snap, *, with_gamma=False):
        tr = lambda s: translate(s, self.locale)
        cv = snap.get("curve") or {}
        m_key = str(cv.get("mode") or "")
        if m_key == "passthrough" or snap.get("engine") == "passthrough":
            if m_key == "lut3d_sdr":
                l_slot = ((snap.get("cie_uv") or {}).get("lut_slot") or "SDR").upper().replace("BT", "BT.")
                return f"3D-LUT {l_slot}"
            return tr("1:1 线性直通")
        if m_key == "lut3d_sdr":
            l_slot = ((snap.get("cie_uv") or {}).get("lut_slot") or "SDR").upper().replace("BT", "BT.")
            return f"3D-LUT {l_slot}"
        if m_key in DV_RPU_MODE_OPTIONS:
            return tr(DV_RPU_MODE_OPTIONS[m_key]) + (" + L2/L8" if cv.get("trims_enabled") else "")
        m_lbl = TONE_CURVES.get(m_key) or tr(m_key or "—")
        if with_gamma and cv.get("gamma"):
            m_lbl = f"{m_lbl} · γ{float(cv['gamma']):.2f}"
        return m_lbl

    def _build_status_scope_image(self, snap):
        z = self.scale
        tr = lambda s: translate(s, self.locale)
        w, h = 864 * z, 466 * z
        pal = scope_ink(snap.get("tx_hdr_dim"))
        im = Image.new("RGBA", (w, h), (20, 27, 35, 160))
        d = ImageDraw.Draw(im)
        cv = snap.get("curve") or {}
        rt_txt = tr(str(snap.get("route") or "等待信号"))
        m_lbl = self._scope_mode_label(snap, with_gamma=False)
        head_l = f"{rt_txt}  ·  {m_lbl}"
        if not snap.get("valid"):
            head_r = tr("等待输入锁定")
        elif snap.get("engine") == "passthrough":
            if snap.get("domain") == "sdr":
                head_r = f"SDR  ·  Cut #{int(cv.get('shot_cuts') or 0)}"
            else:
                head_r = (
                    f"Peak {int(round(float(cv.get('l1_max_nits') or 0)))} / "
                    f"Avg {int(round(float(cv.get('l1_avg_nits') or 0)))} nit  ·  "
                    f"Cut #{int(cv.get('shot_cuts') or 0)}"
                )
        else:
            head_r = (
                f"Peak {int(round(float(cv.get('l1_max_nits') or 0)))} / "
                f"Avg {int(round(float(cv.get('l1_avg_nits') or 0)))} -> "
                f"{int(round(float(cv.get('target_peak_nits') or 100)))} nit  ·  "
                f"Cut #{int(cv.get('shot_cuts') or 0)}"
            )
        rw = int(self.font[14].getlength(head_r))
        max_left_px = max(80 * z, w - rw - 22 * z)
        head_l = self._clamp_px(head_l, self.font[16], max_left_px)
        d.text((6 * z, 2 * z), head_l, font=self.font[16], fill=pal["txt_pri"])
        d.text((max(6 * z, w - rw - 8 * z), 4 * z), head_r, font=self.font[14], fill=pal["txt_acc"])

        self._render_hist_curve_plot(d, 4 * z, 26 * z, 468 * z, 214 * z, snap, pal)
        self._render_cie_plot(d, 482 * z, 26 * z, 376 * z, 214 * z, snap, pal)
        self._render_parade_or_luma(d, 4 * z, 250 * z, 468 * z, 212 * z, snap, pal)
        self._render_timing_plot(d, 482 * z, 250 * z, 376 * z, 212 * z, snap, pal)
        return im

    def _build_mini_hud_image(self, snap):
        z = self.scale
        tr = lambda s: translate(s, self.locale)
        mw, mh = 576 * z, 192 * z
        pal = scope_ink(snap.get("tx_hdr_dim"))
        im = Image.new("RGBA", (mw, mh), pal["mini_bg"])
        d = ImageDraw.Draw(im)
        d.rectangle((0, 0, 3 * z - 1, mh - 1), fill=pal["accent"])
        self._render_hist_curve_plot(d, 10 * z, 10 * z, 344 * z, 172 * z, snap, pal, compact=True)

        cv = snap.get("curve") or {}
        rt_txt = tr(str(snap.get("route") or "等待信号"))
        m_lbl = self._scope_mode_label(snap, with_gamma=True)
        tx = 364 * z
        max_col_px = 202 * z
        d.text((tx, 14 * z), "NIGHT ARC SCOPE", font=self.font[13], fill=pal["txt_acc"])
        d.text((tx, 38 * z), self._clamp_px(rt_txt, self.font[17], max_col_px), font=self.font[17], fill=pal["txt_pri"])
        d.text((tx, 66 * z), self._clamp_px(m_lbl, self.font[14], max_col_px), font=self.font[14], fill=pal["txt_acc"])
        src_line = (
            tr("等待输入锁定") if not snap.get("valid")
            else f"Src {int(round(float(cv.get('l1_max_nits') or 0)))} / {int(round(float(cv.get('l1_avg_nits') or 0)))} nit"
        )
        dst_line = (
            f"1:1 · Cut #{int(cv.get('shot_cuts') or 0)}" if snap.get("engine") == "passthrough"
            else f"Dst {int(round(float(cv.get('target_peak_nits') or 100)))} nit · Cut #{int(cv.get('shot_cuts') or 0)}"
        )
        d.text((tx, 94 * z), self._clamp_px(src_line, self.font[14], max_col_px), font=self.font[14], fill=pal["txt_pri"])
        d.text((tx, 118 * z), self._clamp_px(dst_line, self.font[14], max_col_px), font=self.font[14], fill=pal["txt_dim"])
        gring = snap.get("gpu_ms_ring") or []
        glring = snap.get("genlock_lines_ring") or []
        if snap.get("engine") == "gpu" and gring:
            perf = f"GPU {gring[-1]:.1f}/{float(snap.get('budget_ms') or 40.2):.1f} ms"
        elif glring:
            perf = f"Genlock {int(glring[-1]):+d} ln"
        else:
            perf = tr("按返回键隐藏浮窗")
        d.text((tx, 144 * z), self._clamp_px(perf, self.font[13], max_col_px), font=self.font[13], fill=pal["txt_acc"])
        d.text((tx, 166 * z), self._clamp_px(tr("确定: 菜单 · 返回: 隐藏"), self.font[13], max_col_px), font=self.font[13], fill=pal["txt_dim"])
        return im

    def draw_scope(self):
        if self.web_hidden or not self.scope_refresh_active():
            return
        if self.paint_width != self.w or self.paint_height != self.h:
            self.draw()
            return
        z = self.scale
        snap = self._read_scope_snapshot()
        v_now = getattr(self, "view", "menu")
        if not snap.get("valid"):
            idle_key = (v_now, self.tab, snap.get("route"), bool(snap.get("tx_hdr_dim")), self.locale)
            if idle_key == getattr(self, "_last_idle_scope_key", None):
                return
            self._last_idle_scope_key = idle_key
        else:
            self._last_idle_scope_key = None
        if v_now == "mini_hud":
            sub = self._build_mini_hud_image(snap)
            x_off, y_off = 0, 336 * z
        elif self.tab == 0:
            sub = self._build_status_scope_image(snap)
            x_off, y_off = 724 * z, 48 * z
        else:
            return
        pixels = memoryview(sub.tobytes("raw", "BGRa"))
        stride = sub.width * 4
        left_b = (self.x + x_off) * 4
        top_y = self.y + y_off
        for r in range(sub.height):
            start = (top_y + r) * self.pitch + left_b
            self.fb[start:start + stride] = pixels[r * stride:(r + 1) * stride]

    def draw(self):
        if self.web_hidden: return
        z=self.scale
        if getattr(self,"view","menu")=="mini_hud":
            im=Image.new("RGBA",(self.w,self.h))
            snap=self._read_scope_snapshot()
            im.paste(self._build_mini_hud_image(snap),(0,336*z))
            self.paint(im)
            return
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
        status_scope_on=(self.tab==0 and osd_scope_mode_value() in ("status","mini_hud"))
        pane=880 if status_scope_on else 286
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
        if status_scope_on:
            snap=self._read_scope_snapshot()
            im.paste(self._build_status_scope_image(snap),(724*z,48*z))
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
            if not in_lut_detail and len(self.rows)>visible and visible>0:
                track=row_height*visible
                thumb_h=max(24,track*visible//len(self.rows))
                thumb_y=row_top+first*(track-thumb_h)//max(1,len(self.rows)-visible)
                rect(pane-7,thumb_y,2,thumb_h,ink.get("#7bd1ff","#7bd1ff"))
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
                elif row_name==OSD_SCOPE_SWITCH:
                    hint="网页控制台始终常驻显示；电视端可展开状态栏或退出菜单后保留左下迷你浮窗"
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
        self._last_idle_scope_key=None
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
        if self.view in ("menu","mini_hud"):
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
        if self.view in ("menu","mini_hud"):
            return super().draw()
        if self.view=="hidden":
            self.clear_panel()
            return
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
    if ui.resume_panel():
        if getattr(ui,"view","status") not in ("menu","mini_hud"):
            ui.view="menu"
    elif os.environ.get("NIGHT_ARC_PANEL_STATE"): ui.view="hidden"
    ui.draw()
    if drm.present_display(surface): return 1
    try: ui.loop()
    finally: ui.clear_panel()
    return 0

if __name__=="__main__":
    import signal as _signal
    _signal.signal(_signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        os.sched_setaffinity(0, {0, 1, 2, 3})
    except (AttributeError, OSError):
        pass
    if sys.argv[1:]==["--waiting"]: sys.exit(waiting_display())
    ui=Overlay(*map(int,sys.argv[1:]))
    if not ui.resume_panel():
        ui.view="menu"
    ui.save_panel(True)
    ui.draw()
    print("NIGHT_ARC_OVERLAY_READY",flush=True)
    try: ui.loop()
    finally: ui.clear_panel()
