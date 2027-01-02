"""Exercise the candidate OSD on a temporary framebuffer without activating it."""
from contextlib import ExitStack
import os
import socket
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import Mock, patch

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
_ON_APPLIANCE = Path("/sys/class/amhdmitx/amhdmitx0/hpd_state").is_file()
_HAS_REAL_PIL = True

try:
    import PIL  # noqa: F401
except ModuleNotFoundError:
    if _ON_APPLIANCE:
        raise
    _HAS_REAL_PIL = False

    def _install_pil_shim():
        def _parse_rgba(c):
            if isinstance(c, tuple):
                return (c[0], c[1], c[2], c[3] if len(c) > 3 else 255)
            if isinstance(c, str) and c.startswith("#") and len(c) == 7:
                return (int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16), 255)
            return (255, 255, 255, 255)

        class _FakeImage:
            def __init__(self, mode, size, color=(0, 0, 0, 0), raw_bgra=None):
                self.mode = mode
                self.width, self.height = max(1, int(size[0])), max(1, int(size[1]))
                if raw_bgra is not None:
                    self._buf = bytearray(raw_bgra)
                elif mode == "L":
                    v = color if isinstance(color, int) else 220
                    self._buf = bytearray([v]) * (self.width * self.height)
                else:
                    r, g, b, a = _parse_rgba(color)
                    self._buf = bytearray((b, g, r, a)) * (self.width * self.height)

            def __enter__(self): return self
            def __exit__(self, *a): return False
            @property
            def size(self): return (self.width, self.height)
            def getchannel(self, ch): return _FakeImage("L", (self.width, self.height), 220)
            def point(self, fn): return self
            def crop(self, box):
                l, t, r, b = map(int, box)
                return _FakeImage(self.mode, (max(1, r - l), max(1, b - t)), 220 if self.mode == "L" else (200, 220, 240, 255))
            def getbbox(self): return (3, 2, max(4, self.width - 3), max(3, self.height - 2))
            def resize(self, size, resample=None): return _FakeImage(self.mode, size, 220 if self.mode == "L" else (200, 220, 240, 255))
            def paste(self, im_or_color, box=None, mask=None): return None
            def alpha_composite(self, im, dest=(0, 0)): return None
            def getpixel(self, xy):
                x, y = int(xy[0]), int(xy[1])
                if 0 <= x < self.width and 0 <= y < self.height and len(self._buf) >= (y * self.width + x + 1) * 4:
                    o = (y * self.width + x) * 4
                    return (self._buf[o + 2], self._buf[o + 1], self._buf[o], self._buf[o + 3])
                return (0, 0, 0, 0)
            def tobytes(self, encoder="raw", rawmode="RGBA"):
                return bytes(self._buf)

        class _Resampling:
            LANCZOS = 1

        class _FakeImageMod:
            Resampling = _Resampling
            @staticmethod
            def new(mode, size, color=(0, 0, 0, 0)): return _FakeImage(mode, size, color)
            @staticmethod
            def open(path): return _FakeImage("RGBA", (128, 128), (123, 209, 255, 255))
            @staticmethod
            def frombytes(mode, size, data, decoder="raw", rawmode="BGRA"):
                return _FakeImage(mode, size, raw_bgra=data)

        class _FakeDraw:
            def __init__(self, im): self.im = im
            def rectangle(self, xy, fill=None, outline=None, width=1):
                if self.im.mode != "RGBA" or fill is None:
                    return
                r, g, b, a = _parse_rgba(fill)
                x0, y0, x1, y1 = [int(v) for v in xy]
                x0, y0 = max(0, x0), max(0, y0)
                x1, y1 = min(self.im.width - 1, x1), min(self.im.height - 1, y1)
                if x1 < x0 or y1 < y0:
                    return
                px = bytes((b, g, r, a)) * (x1 - x0 + 1)
                w = self.im.width
                for y in range(y0, y1 + 1):
                    s = (y * w + x0) * 4
                    self.im._buf[s:s + len(px)] = px
            def rounded_rectangle(self, xy, radius=0, fill=None, outline=None, width=1):
                self.rectangle(xy, fill=fill)
            def text(self, xy, text, font=None, fill=None, anchor=None): return None
            def textbbox(self, xy, text, font=None):
                w = int(font.getlength(text)) if font else len(str(text)) * 10
                h = getattr(font, "size", 18)
                return (xy[0], xy[1], xy[0] + max(1, w), xy[1] + h)

        class _FakeImageDrawMod:
            @staticmethod
            def Draw(im): return _FakeDraw(im)

        class _FakeFont:
            def __init__(self, size): self.size = max(1, int(size))
            def getlength(self, s):
                return float(sum(self.size if ord(ch) > 127 else self.size * 0.55 for ch in str(s)))
            def getbbox(self, s):
                return (0, 0, max(1, int(self.getlength(s))), self.size)

        class _FakeImageFontMod:
            @staticmethod
            def truetype(path, size): return _FakeFont(size)

        pil_pkg = types.ModuleType("PIL")
        pil_pkg.Image = _FakeImageMod
        pil_pkg.ImageDraw = _FakeImageDrawMod
        pil_pkg.ImageFont = _FakeImageFontMod
        sys.modules["PIL"] = pil_pkg
        sys.modules["PIL.Image"] = _FakeImageMod
        sys.modules["PIL.ImageDraw"] = _FakeImageDrawMod
        sys.modules["PIL.ImageFont"] = _FakeImageFontMod

    _install_pil_shim()

import backend
import overlay as overlay_mod
import settings
import ui_language
from ui_status import ResourceUsage
from overlay import Overlay

_HAS_REAL_UI_TTF = _HAS_REAL_PIL and (_HERE / "ui.ttf").is_file()


def _build_host_mock_edid() -> bytes:
    b0 = bytearray(128)
    b0[:8] = bytes.fromhex("00ffffffffffff00")
    b0[8:10] = bytes.fromhex("4dd9")
    b0[18:20] = bytes([1, 4])
    b0[54:72] = bytes.fromhex("023a801871382d40582c4500a05a0000001e")
    b0[72:77] = bytes.fromhex("000000fc00")
    b0[77:90] = b"SONY PJ  *00\n"
    b0[126] = 1
    b0[127] = (-sum(b0[:127])) & 0xFF
    cta = bytearray(128)
    cta[0], cta[1], cta[3] = 0x02, 0x03, 0xF0
    blocks = bytearray([
        (2 << 5) | 3, 93, 97, 16,
        (3 << 5) | 7, 0x03, 0x0C, 0x00, 0x10, 0x00, 0x38, 0x3C,
        (7 << 5) | 3, 0x05, 0xC0, 0x00,
        (7 << 5) | 3, 0x06, 0x0C, 0x00,
    ])
    cta[2] = 4 + len(blocks)
    cta[4:4 + len(blocks)] = blocks
    cta[127] = (-sum(cta[:127])) & 0xFF
    return bytes(b0 + cta)

# Replay BlueZ registration, including a failure after the LE link comes up.
# The user's existing bond must never be removed or paired again by this check.
with tempfile.TemporaryDirectory() as folder:
    cli=Path(folder)/"bluetoothctl"
    cli.write_text("""#!/bin/sh
if [ "$1" = info ]; then
    printf '  Paired: no\\n'
    exit 0
fi
[ "$1 $2" = '--agent NoInputNoOutput' ] || exit 1
echo 'Agent registered'
read -r cmd && [ "$cmd" = 'default-agent' ] || exit 1
echo 'Default agent request successful'
read -r cmd && [ "$cmd" = 'scan on' ] || exit 1
read -r cmd && [ "$cmd" = 'pair 00:11:22:33:44:55' ] || exit 1
echo "$BT_TEST_RESULT"
read -r cmd
""")
    cli.chmod(0o700)
    with patch.dict(os.environ,PATH=folder+os.pathsep+os.environ["PATH"],BT_TEST_RESULT="Pairing successful"):
        backend.bond_bluetooth("00:11:22:33:44:55")
        os.environ["BT_TEST_RESULT"]="Failed to pair: org.bluez.Error.AuthenticationFailed"
        try: backend.bond_bluetooth("00:11:22:33:44:55")
        except RuntimeError as exc: assert "AuthenticationFailed" in str(exc)
        else: raise AssertionError("BlueZ rejected the bond")

# Replay menu -> new HDR metadata -> presenter socket -> first GPU frame.
# Pressing OK before readiness must not leave a pending request in /run.
with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET) as server:
    endpoint=Path(folder)/"present.sock"
    ready=endpoint.with_suffix(".switchable")
    request=Path(folder)/"request"
    with patch.dict(os.environ,{"NIGHT_ARC_SELECT_FILM":"1","NIGHT_ARC_OSD_MAP_START":"1",
                                "NIGHT_ARC_MANUAL_TRIAL":"0","NIGHT_ARC_PRESENT_SOCKET":str(endpoint)}), \
         patch.object(backend,"MAPPING_REQUEST",request),patch.object(backend,"locked_input") as rx, \
         patch.object(settings,"input_curve_key",return_value="ordinary_curve"), \
         patch.object(backend,"run") as launch:
        def check(available):
            assert backend.mapping_available()==available
            assert settings.video_rows()[0][2]==("mapping_request" if available else "bypass_only")
            assert isinstance(backend.live_rpu_telemetry(), dict)
            backend.set_mapping_requested(True)
            assert request.exists()==available
            backend.set_mapping_requested(False)
        check(False)
        with patch.dict(os.environ,{"NIGHT_ARC_MANUAL_TRIAL":"1","NIGHT_ARC_FILM_ENTRY":"1"}):
            check(False)
            server.bind(str(endpoint))
            check(False)
            ready.touch()
            for _ in range(4): check(True)
            ready.unlink()
            check(False)
        rx.assert_not_called()
        launch.assert_not_called()

with tempfile.TemporaryDirectory() as scratch:
    proc=Path(scratch)
    (proc/"stat").write_text("cpu 50 0 50 900 0 0 0 0 10 0")
    (proc/"meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 625 kB\n")
    (proc/"gpu").write_text("128")
    zone=proc/"class/thermal/thermal_zone6"
    zone.mkdir(parents=True)
    (zone/"type").write_text("gpu_thermal")
    (zone/"temp").write_text("55400")
    cpu_zone=zone.with_name("thermal_zone7")
    cpu_zone.mkdir()
    (cpu_zone/"type").write_text("a53_thermal")
    (cpu_zone/"temp").write_text("48600")
    meter=ResourceUsage(proc,proc/"gpu",proc/"gpu-times",sysfs=proc)
    initial=meter.sample()
    assert (initial["cpu"],initial["gpu"],initial["memory"])==(None,50,38)
    assert (initial["a73_c"],initial["a53_c"],initial["gpu_c"])==(None,49,55)
    (zone/"temp").write_text("unavailable")
    (proc/"stat").write_text("cpu 70 0 55 975 0 0 0 0 20 0")
    meter.next_sample=0
    assert meter.sample()["cpu"]==25
    assert meter.sample()["gpu_c"] is None
    (proc/"gpu").unlink()
    meter.next_sample=0
    assert meter.sample()["gpu"] is None
    (proc/"gpu-times").write_text("busy_time: 4294967290 idle_time: 100")
    meter.next_sample=0
    meter.sample()
    (proc/"gpu-times").write_text("busy_time: 4 idle_time: 130")
    meter.next_sample=0
    assert meter.sample()["gpu"]==25

def _enter_host_mocks():
    stack = ExitStack()
    stack.enter_context(patch.object(backend, "CONFIG_DIR", Path(stack.enter_context(tempfile.TemporaryDirectory()))))
    if not _ON_APPLIANCE:
        mock_edid = _build_host_mock_edid()
        stack.enter_context(patch.object(backend, "downstream_edid", return_value=mock_edid))
        stack.enter_context(patch.object(
            backend, "upstream_caps",
            return_value={"PQ", "HLG", "HDR10+", "BT.2020", "DV", "TV-led", "LLDV"},
        ))
        mock_cdll = stack.enter_context(patch.object(overlay_mod.ctypes, "CDLL"))
        mock_cdll.return_value.settings_input_gamut.return_value = b"BT.2020"
        if _HAS_REAL_PIL and not (_HERE / "ui.ttf").is_file():
            from PIL import ImageFont as _RealIF
            _orig_tt = _RealIF.truetype
            _sys_ttfs = [
                p for p in (
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                    "/usr/share/fonts/TTF/DejaVuSans.ttf",
                ) if Path(p).is_file()
            ]
            def _fallback_tt(path, size, *a, **kw):
                if Path(path).is_file():
                    return _orig_tt(path, size, *a, **kw)
                if _sys_ttfs:
                    return _orig_tt(_sys_ttfs[0], size, *a, **kw)
                return _RealIF.load_default()
            stack.enter_context(patch.object(_RealIF, "truetype", side_effect=_fallback_tt))
    return stack

_HOST_MOCK_STACK = _enter_host_mocks()
for width,height in ((1920,1080),(3840,2160)):
    with tempfile.TemporaryFile() as fb, tempfile.TemporaryDirectory() as scratch:
        fb.truncate(width*height*4)
        ui=Overlay(fb.fileno(),width,height,width*4,0)
        try:
            with patch.object(settings,'run',return_value="") as command, \
                 patch.object(settings,"technologies",return_value={"wifi":True}), \
                 patch.object(settings,"connections",return_value=[("Test Wi-Fi","wifi_test",True,True)]), \
                 patch.object(settings,"devices",return_value=[("00:11:22:33:44:55","测试遥控器")]):
                assert ui.tab==0 and {"EDID","画面处理"}<={k for k,_,_ in ui.rows[:5]}
                for key in (108,103,28):
                    assert ui.key(key) and ui.index==0 and ui.detail is None
                ui.draw()
                # Measure the rendered glyphs against the selected tab cell.
                from PIL import Image
                z=ui.scale
                frame=Image.frombytes("RGBA",(width,height),ui.fb[:],"raw","BGRA")
                if _HAS_REAL_UI_TTF:
                    assert frame.getpixel((ui.x+10*z,ui.y+45*z))==(13,17,22,160)
                    assert frame.getpixel((ui.x+300*z,ui.y+9*z))[3]==215
                    assert frame.getpixel((0,0))[3]==0
                    for i in range(len(settings.TABS)):
                        x=ui.x+(298,730,867)[i]*z
                        y=ui.y+8*z
                        cell=frame.crop((x,y,x+123*z,y+32*z))
                        box=cell.getchannel("R").point(lambda r:255 if r>100 else 0).getbbox()
                        assert box and abs(box[0]+box[2]-cell.width)<=3 and abs(box[1]+box[3]-cell.height)<=3,box
                assert not ui.key(1)
                ui.key(105)
                assert settings.TABS[ui.tab]=="系统设置"
                assert not ui.in_list and ui.system_section()=="网络" and ui.rows[0][:2]==("Wi-Fi","开启")
                ui.key(108)
                assert ui.in_list and ui.index==0
                ui.key(106)
                assert ui.detail==("system","网络")
                ui.key(105)
                assert ui.detail is None and ui.in_list
                ui.key(108)
                assert ui.system_section()=="连接" and ui.rows[1][0]=="Test Wi-Fi"
                ui.key(108)
                assert ui.system_section()=="蓝牙" and ui.rows[2][0]=="测试遥控器"
                ui.draw()
                sidebar=Image.frombytes("RGBA",(width,height),ui.fb[:],"raw","BGRA")
                def pixel(image,x,y): return image.getpixel((ui.x+(720+x)*z,ui.y+y*z))
                if _HAS_REAL_UI_TTF:
                    assert pixel(sidebar,11,134)[3]==215 and pixel(sidebar,112,59)[3]==160
                ui.key(352)
                ui.key(108)
                scan=Mock()
                scan.poll.return_value=None
                with patch.object(settings,"bluetooth_discovery",return_value=scan) as discovery:
                    ui.key(352)
                    discovery.assert_called_once_with(60)
                    assert ui.work is None and ui.rows[1][1]=="扫描中"
                ui.key(108)
                with patch.object(settings,"devices",return_value=[("AA:BB:CC:DD:EE:FF","Other"),("00:11:22:33:44:55","测试遥控器")]):
                    assert ui.refresh_bluetooth(100) and ui.index==3
                assert ui.refresh_bluetooth(102) and ui.index==2
                ui.key(352)
                assert ui.detail[:2]==("bt","测试遥控器") and ui.rows[0][0]=="配对并连接"
                ui.draw()
                ui.key(1)
                assert ui.detail==("system","蓝牙") and ui.index==2
                ui.key(105)
                assert ui.detail is None and ui.index==2
                ui.key(108)
                scan.terminate.assert_called_once()
                assert ui.system_section()=="服务" and [r[0] for r in ui.rows]==["SSH"]
                ui.key(108)
                assert ui.system_section()=="语言"
                with patch.object(ui_language,"LANGUAGE_FILE",Path(scratch)/"language"):
                    ui.key(106)
                    ui.key(108)
                    ui.key(28)
                    assert ui.locale==ui_language.language()=="en" and ui.rows[1][1]=="使用中"
                    ui.draw()
                    ui.key(103)
                    ui.key(28)
                    assert ui.locale==ui_language.language()=="zh-CN"
                    ui.key(1)
                ui.key(108)
                assert ui.system_section()=="重启" and ui.rows[0][2] is settings.reboot_device
                ui.key(106)
                command.reset_mock()
                ui.key(28)
                assert ui.pending
                ui.draw()
                ui.key(1)
                command.assert_not_called()
                ui.key(352)
                ui.key(352)
                ui.work.result()
                ui.work=None
                command.assert_called_once_with('systemctl','--no-block','reboot')
                ui.key(1)
                assert ui.in_list and ui.index==settings.SYSTEM_PAGES.index("重启")
                ui.key(1)
                assert not ui.in_list
                ui.key(106)
                assert settings.TABS[ui.tab]=="当前状态"
                values={k:v for k,v,_ in ui.rows}
                sink=backend.downstream_edid()
                assert str(len(sink)) in values["EDID"]
                assert "上游候选" not in values
                assert values["输入口声明"] and values["DV 配置"]
                ui.draw()
                sample=(ui.y+150*z)*width*4+(ui.x+750*z)*4+3
                if _HAS_REAL_UI_TTF:
                    assert ui.fb[sample-3:sample+1]==ui.fb[sample-740*z*4-3:sample-740*z*4+1]
                    outer=sample+400*z*4
                    assert ui.fb[outer]==0
                ui.key(106)
                ui.draw()
                # Curve descriptions expand the right pane beyond the status-only width.
                right_edge=(ui.y+150*z)*width*4+(ui.x+ui.paint_width-1)*4+3
                # Compare panel padding; adding a row can put text at the old sample.
                pad=(ui.y+150*z)*width*4+(ui.x+726*z)*4
                assert ui.tab==1
                if _HAS_REAL_UI_TTF:
                    assert ui.fb[right_edge]==0 and ui.fb[pad:pad+4]==ui.fb[pad-720*z*4:pad-720*z*4+4]
                with patch.object(ui,"overview_rows",return_value=[("画面处理","81³ 映射",None)]):
                    assert ui.refresh_overview()
                    ui.draw()
                    assert ui.overview==[("画面处理","81³ 映射",None)]
                ui.key(105)
                ui.draw()
                if _HAS_REAL_UI_TTF:
                    assert ui.fb[sample-3:sample+1]==ui.fb[sample-740*z*4-3:sample-740*z*4+1]
                ui.key(106)
                screen=Path(scratch)/'screen'
                with patch.object(settings,'mapping_available',return_value=True), patch.object(backend,'mapping_available',return_value=True), patch.object(settings,'calibration_path',return_value=screen), patch.object(backend,'calibration_path',return_value=screen), patch.object(backend,'MAPPING_REQUEST',Path(scratch)/'map'), patch.object(settings,'display_route',return_value='原生直通'), patch.object(settings,'vpp_engine_active_value',return_value=False), patch.object(backend,'vpp_engine_active',return_value=False), patch.object(backend,'input_hdr_text',return_value='HDR10+（PQ）') as hdr:
                    ui.reload()
                    assert [row[0] for row in ui.rows]==['映射开关',settings.DEFAULT_MAPPING_SWITCH,settings.VPP_LOW_LATENCY_SWITCH,'映射曲线','Gamma 修正','幕面亮度峰值','幕面黑位亮度',settings.DEPTH_SWITCH,settings.GAMUT_SWITCH,settings.LUT3D_SWITCH,settings.LUT3D_FILE_SWITCH,settings.EDID_SWITCH,*settings.HDR_SWITCHES,settings.BD_COMPAT_SWITCH,settings.SYNC_SWITCH,settings.OSD_SCOPE_SWITCH]
                    with patch.object(backend,"CONFIG_DIR",Path(scratch)/"cec-settings"):
                        ui.key(108)
                        while ui.rows[ui.index][0]!=settings.BD_COMPAT_SWITCH: ui.key(108)
                        assert ui.rows[ui.index][1]=="关闭"
                        with patch.object(settings,"edid_request",side_effect=OSError("offline")):
                            ui.key(105)
                            ui.key(352)
                            ui.work.result()
                            ui.work=None
                            ui.reload()
                            assert backend.bluray_1080p_hdr_compat_enabled() is True and ui.rows[ui.index][1]=="开启"
                            ui.key(106)
                            ui.key(352)
                            ui.work.result()
                            ui.work=None
                            ui.reload()
                            assert backend.bluray_1080p_hdr_compat_enabled() is False and ui.rows[ui.index][1]=="关闭"
                        while ui.rows[ui.index][0]!=settings.SYNC_SWITCH: ui.key(108)
                        assert ui.rows[ui.index][1]=="开启"
                        for key,want in ((106,False),(105,True)):
                            ui.key(key)
                            assert backend.cec_lipsync_enabled()!=want
                            ui.key(352)
                            ui.work.result()
                            ui.work=None
                            ui.reload()
                            assert backend.cec_lipsync_enabled()==want
                        ui.key(1)
                    assert backend.curve_settings(screen)==("source","spline")
                    for language in ("en","zh-CN"):
                        ui.locale=language
                        ui.draw()
                        pixels=Image.frombytes("RGBA",(width,height),ui.fb[:],"raw","BGRA")
                        left=ui.x+(720+22)*z
                        row_top,height_per_row=(44,23) if len(ui.rows)>17 else ((45,25) if len(ui.rows)==17 else (47,27))
                        shown=len(ui.rows)
                        if _HAS_REAL_UI_TTF:
                            for j in range(shown):
                                y=ui.y+(row_top+j*height_per_row)*z
                                cell=pixels.crop((left-3*z,y,left+75*z,y+(height_per_row-1)*z))
                                box=cell.getchannel("A").point(lambda a:255 if a>205 else 0).getbbox()
                                assert box and abs(box[0]-3*z)<=1,(language,j,box)
                    assert not ui.in_list
                    ui.key(108)
                    while ui.rows[ui.index][0]!=settings.DEPTH_SWITCH: ui.key(108)
                    assert ui.rows[ui.index][1]=="12-bit 优先"
                    ui.key(106)
                    assert not (screen/"lldv_depth").exists()
                    ui.key(352)
                    ui.work.result()
                    ui.work=None
                    ui.reload()
                    assert ui.rows[ui.index][1]=="10-bit 兼容"
                    ui.key(105)
                    ui.key(352)
                    ui.work.result()
                    ui.work=None
                    ui.reload()
                    ui.key(108)
                    assert ui.rows[ui.index][0]==settings.GAMUT_SWITCH and ui.rows[ui.index][1]=="跟随显示设备"
                    ui.key(352)
                    assert ui.picker==(screen,"sdr_gamut",list(backend.SDR_GAMUT_OPTIONS)) and ui.choice==0
                    ui.key(108)
                    ui.key(108)
                    assert ui.choice==2 and not (screen/"sdr_gamut").exists()
                    ui.key(352)
                    ui.work.result()
                    ui.work=None
                    ui.reload()
                    assert ui.rows[ui.index][1]=="DCI-P3" and (screen/"sdr_gamut").read_text().strip()=="dci_p3"
                    ui.key(1)
                    def _verify_edid_rows():
                        state={"phase":"off","manual422":"available"}
                        with patch.object(ui,"edid_control",side_effect=lambda: settings.edid_row(state)), patch.object(settings,"edid_request") as submit:
                            ui.key(108)
                            while ui.rows[ui.index][0]!=settings.EDID_SWITCH: ui.key(108)
                            assert ui.rows[ui.index]==(settings.EDID_SWITCH,"关闭","edid_switch")
                            ui.key(352)
                            assert ui.picker==(None,"edid_switch",["tvled","ll422","off"]) and ui.choice==2
                            ui.key(103)
                            ui.key(103)
                            assert ui.choice==0
                            submit.assert_not_called()
                            ui.key(352)
                            ui.work.result()
                            submit.assert_called_once_with("tvled")
                            ui.work=None
                            state.update(phase="on",profile="tvled")
                            ui.reload()
                            assert ui.rows[ui.index]==(settings.EDID_SWITCH,"TV-LED","edid_switch")
                            ui.key(352)
                            assert ui.choice==0
                            ui.key(108)
                            ui.key(352)
                            ui.work.result()
                            assert submit.call_args.args==("ll422",)
                            ui.work=None
                            state.update(phase="on",profile="ll422")
                            ui.reload()
                            ui.key(352)
                            ui.key(108)
                            ui.key(352)
                            ui.work.result()
                            assert submit.call_args.args==("off",)
                            ui.work=None
                            state.update(phase="off",manual422="unknown")
                            ui.reload()
                            ui.key(352)
                            assert ui.rows[ui.index][2] is None and not ui.work and ui.picker is None
                            state.update(phase="on",profile="444")
                            ui.reload()
                            assert ui.rows[ui.index][1]=="恢复原 EDID"
                            ui.key(352)
                            ui.work.result()
                            assert submit.call_args.args==("off",) and submit.call_count==4
                            ui.work=None
                            ui.edid_state={"hdr10":{"capability":"native","enabled":False},
                                           "hdr10plus":{"capability":"available","enabled":False}}
                            ui.key(108)
                            ui.key(105)
                            ui.key(352)
                            assert ui.rows[ui.index][1]=="显示设备已支持" and not ui.work
                            ui.key(108)
                            ui.key(105)
                            assert submit.call_count==4
                            ui.key(352)
                            ui.work.result()
                            assert submit.call_args.args==(("hdr10plus",True),)
                            ui.work=None
                            ui.key(1)
                    _verify_edid_rows()
                    ui.draw()
                    rendered=Image.frombytes("RGBA",(width,height),ui.fb[:],"raw","BGRA")
                    ui.key(108)
                    assert ui.index==0 and ui.in_list
                    with patch.object(settings,'mapping_available',return_value=False):
                        ui.reload()
                        assert ui.rows[0]==('映射开关','原生直通','bypass_only')
                        ui.key(105)
                        assert ui.switch_choice is None
                        ui.key(352)
                        assert not ui.work and not backend.mapping_requested()
                    ui.reload()
                    ui.key(106)
                    assert settings.TABS[ui.tab]=='画面处理' and not ui.work
                    ui.key(105)
                    assert not ui.work and not backend.mapping_requested()
                    ui.key(1)
                    ui.key(108)
                    ui.key(352)
                    assert not ui.work and not backend.mapping_requested()
                    ui.key(105)
                    ui.key(352)
                    ui.work.result()
                    ui.work=None
                    ui.reload()
                    assert ui.rows[0][1]=='逐帧映射'
                    ui.key(106)
                    assert not ui.work and backend.mapping_requested()
                    ui.key(28)
                    ui.work.result()
                    ui.work=None
                    assert not backend.mapping_requested()
                    ui.key(103)
                    assert not ui.in_list
                    ui.key(106)
                    assert settings.TABS[ui.tab]=='系统设置'
                    ui.key(105)
                    ui.key(352)
                    assert ui.in_list and ui.index==0
                    ui.key(108)
                    assert ui.index==1 and ui.rows[ui.index][0]==settings.DEFAULT_MAPPING_SWITCH and ui.rows[ui.index][1]=="原生直通"
                    ui.key(105)
                    ui.key(352)
                    ui.work.result()
                    ui.work=None
                    ui.reload()
                    assert ui.rows[ui.index][1]=="自动映射" and (screen/"default_mapping").read_text().strip()=="mapped"
                    ui.key(106)
                    ui.key(352)
                    ui.work.result()
                    ui.work=None
                    ui.message="操作完成"
                    ui.reload()
                    assert ui.rows[ui.index][1]=="原生直通" and (screen/"default_mapping").read_text().strip()=="passthrough"
                    ui.key(108)
                    assert ui.index==2 and ui.rows[ui.index][0]==settings.VPP_LOW_LATENCY_SWITCH
                    for loc in ("zh-CN","en"):
                        ui.locale=loc
                        for vmode in ("auto","auto_allm","force"):
                            with patch.object(overlay_mod if "overlay_mod" in globals() else __import__("overlay"),"vpp_low_latency_mode_value",return_value=vmode):
                                ui.draw()
                                hlines=getattr(ui,"_last_hint_lines",[])
                                assert 1<=len(hlines)<=2 and all("…" not in ln for ln in hlines),(loc,vmode,hlines)
                                if vmode=="auto":
                                    assert len(hlines)==2,(loc,hlines)
                                    tail="低延迟处理" if loc=="zh-CN" else "VPP hardware."
                                    assert hlines[-1].endswith(tail),(loc,hlines)
                    ui.locale="zh-CN"
                    ui.draw()
                    ui.key(108)
                    assert ui.index==3 and ui.rows[ui.index][0]=="映射曲线"
                    ui.key(103)
                    assert ui.index==2
                    for key,setting in [('hdr10plus_choice','bt2390'),('gamma','1.10'),('peak','48'),('black','0.005')]:
                        ui.key(108)
                        ui.key(352)
                        options=ui.picker[2]
                        if key=="hdr10plus_choice":
                            assert options[0]=="source" and set(options[1:])==set(settings.CURVE_HINTS)
                            for curve in options[1:]:
                                assert settings.option_text(key,curve)==f"{settings.TONE_CURVES[curve]} · {settings.CURVE_HINTS[curve]}"
                        while ui.choice<options.index(setting): ui.key(108)
                        while ui.choice>options.index(setting): ui.key(103)
                        ui.draw()
                        ui.key(352)
                        ui.work.result()
                        ui.work=None
                        assert backend.calibration_value(screen,key)==setting
                        ui.key(352)
                        ui.key(108)
                        ui.key(1)
                        assert ui.picker is None and backend.calibration_value(screen,key)==setting
                        if key=="hdr10plus_choice":
                            assert backend.curve_settings(screen)==("bt2390","spline")
                            ui.key(352)
                            while ui.choice: ui.key(103)
                            ui.key(352)
                            ui.work.result()
                            ui.work=None
                            ui.reload()
                            assert backend.curve_settings(screen)==("source","spline")
                            assert ui.rows[ui.index][1]=="HDR10+ 自带曲线"
                            hdr.return_value="HDR10（PQ）"
                            ui.reload()
                            ui.key(352)
                            assert ui.picker[1]=="ordinary_curve" and "source" not in ui.picker[2]
                            ui.key(108)
                            ui.key(352)
                            ui.work.result()
                            ui.work=None
                            assert backend.curve_settings(screen)==("source","bt2390")
                            hdr.return_value="HDR10+（PQ）"
                            ui.reload()
                            assert ui.rows[ui.index][1]=="HDR10+ 自带曲线"
                    assert ui.detail is None
                    def _verify_tvled_osd_rows():
                        for tv_vpp, tv_route, exp_len in ((False, "97³ RPU 映射", 19), (True, "VPP RPU 映射", 22)):
                            with patch.object(settings, "display_route", return_value=tv_route), \
                                 patch.object(backend, "display_route", return_value=tv_route), \
                                 patch.object(settings, "vpp_engine_active_value", return_value=tv_vpp), \
                                 patch.object(backend, "vpp_engine_active", return_value=tv_vpp):
                                ui.reload()
                                assert len(ui.rows)==exp_len, (tv_route, len(ui.rows), [r[0] for r in ui.rows])
                                assert settings.DV_RPU_MODE_SWITCH in [r[0] for r in ui.rows]
                                assert settings.DV_TRIMS_SWITCH in [r[0] for r in ui.rows]
                                assert ui.rows[-1][0] == settings.OSD_SCOPE_SWITCH
                                for loc in ("zh-CN", "en"):
                                    ui.locale = loc
                                    ui.index = 0
                                    ui.draw()
                                    if exp_len == 22:
                                        ui.index = 20
                                        ui.draw()
                                        assert ui.video_scroll == 0
                                        ui.index = 21
                                        ui.draw()
                                        assert ui.video_scroll == 1
                                if not tv_vpp:
                                    with patch.object(backend, "CONFIG_DIR", Path(scratch) / "scope-settings"), \
                                         patch.dict(os.environ, {
                                             "NIGHT_ARC_LL422_PLAYBACK": "1",
                                             "NIGHT_ARC_PRESENT_SOCKET": "/run/night-arc-present/present.sock",
                                         }), patch.object(backend, "locked_input", side_effect=AssertionError("locked_input called in GPU session")):
                                        saved_tab = ui.tab
                                        for smode in ("off", "status", "mini_hud"):
                                            backend.set_osd_scope_mode(smode)
                                            for t_idx in (0, 1):
                                                ui.tab = t_idx
                                                ui.draw()
                                                if hasattr(ui, "draw_scope"):
                                                    ui.draw_scope()
                                        backend.set_osd_scope_mode("off")
                                        ui.tab = saved_tab
                                ui.locale = "zh-CN"
                    _verify_tvled_osd_rows()
                print(width,height,values['EDID'],values['输入口声明'],values['DV 配置'],'OSD checks passed')
        finally:
            ui.pool.shutdown()
            ui.fb.close()
_HOST_MOCK_STACK.close()
