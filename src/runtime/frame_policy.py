"""Display calibration for the active sink."""
import os
import time
import struct
from backend import calibration_path, calibration_value, curve_settings, downstream_edid, mapping_style
import backend as _backend_mod
from nac_output_format import resolve_sdr_gamut

_GAMUT_CODE = {"bt709": 1, "dci_p3": 2, "bt2020": 3}
_WIRE_CODE = {"bt709": 1, "bt2020": 2}
_DRM_CS_NAMES = {"0": "rgb", "1": "y422", "2": "y444", "3": "y420"}


class FramePolicy:
    def __init__(self, color_space=None, output_bit_depth=None):
        self.display=(0.,0.)
        self.effective_display=None
        self.style=("spline","1.00")
        self.prefer_authored=True
        self.plus_curve="source"
        self.default_flags=3
        self.next_check=0.
        if color_space is None:
            color_space = os.environ.get("NAC_ACTIVE_COLORSPACE") or _DRM_CS_NAMES.get(
                os.environ.get("NAC_TX_COLORSPACE"), "y444"
            )
        self.color_space = color_space
        if output_bit_depth is None:
            raw_depth = os.environ.get("NAC_OUTPUT_DEPTH") or os.environ.get("NAC_LL422_OUTPUT_DEPTH") or "10"
            output_bit_depth = int(raw_depth) if raw_depth in ("8", "10", "12") else 10
        self.output_bit_depth = int(output_bit_depth)
        init_wire = os.environ.get("NAC_SDR_PRIMARIES") or "bt2020"
        if init_wire not in ("bt709", "bt2020"):
            init_wire = "bt2020"
        init_mode = os.environ.get("NAC_SDR_GAMUT_MODE") or init_wire
        if init_mode not in _GAMUT_CODE:
            init_mode = init_wire
        self.sdr_gamut_pref = "auto"
        self.gamut_mode = init_mode
        self.wire_primaries = init_wire
        self.lut3d_spec = ("", 0, 0, 0)
        self.dv_rpu_mode = "dv_ref"
        self.dv_trims = "on"
        self.route_code = 0

    def _resolve_gamut(self, pref):
        if pref in ("bt709", "dci_p3", "bt2020"):
            return resolve_sdr_gamut(b"", color_space=self.color_space, sdr_gamut_pref=pref)
        try:
            edid = downstream_edid()
        except (OSError, ValueError):
            edid = None
        if edid is not None:
            return resolve_sdr_gamut(edid, color_space=self.color_space, sdr_gamut_pref=pref)
        return self.gamut_mode, self.wire_primaries

    def refresh(self):
        now=time.monotonic()
        if now<self.next_check: return
        self.next_check=now+.25
        gamut_pref="auto"
        try:
            screen=calibration_path()
            curves=curve_settings(screen)
            self.style=mapping_style(screen,curves)
            self.plus_curve=curves[0]
            self.prefer_authored=self.plus_curve=="source"
            p=calibration_value(screen,'peak')
            b=calibration_value(screen,'black')
            peak=float(p or 0)
            black=float(b or 0)
            if (p and not 0<peak<=10000) or not 0<=black<10000 or (p and b and black>=peak):
                raise ValueError('display range')
            self.default_flags=int(not p) | (int(not b)<<1)
            gamut_pref=calibration_value(screen,'sdr_gamut') or "auto"
            resolved_gamut,resolved_wire=self._resolve_gamut(gamut_pref)
            mig_fn=getattr(_backend_mod,"migrate_legacy_lut3d",None)
            if callable(mig_fn):
                mig_fn(screen)
            lut_en=(calibration_value(screen,'lut3d_enabled') or "on") != "off"
            slot_fn=getattr(_backend_mod,"lut3d_slot_cube_path",None)
            cube_file=slot_fn(screen,resolved_gamut) if callable(slot_fn) else (screen/f"lut3d_{resolved_gamut}.cube")
            if not cube_file.is_file() and not callable(slot_fn) and (screen/"display.cube").is_file():
                cube_file=screen/"display.cube"
            eff_trc_fn=getattr(_backend_mod,"effective_lut3d_trc",None)
            if callable(eff_trc_fn):
                try:
                    trc_str=eff_trc_fn(screen,slot=resolved_gamut)
                except TypeError:
                    trc_str=eff_trc_fn(screen)
            else:
                trc_str=calibration_value(screen,f'lut3d_{resolved_gamut}_trc') or calibration_value(screen,'lut3d_trc') or "bt1886"
            trc_code={"bt1886":0,"gamma22":1,"gamma24":2}.get(trc_str,0)
            if lut_en and cube_file.is_file():
                st=cube_file.stat()
                if 0<st.st_size<=12*1024*1024:
                    lut_spec=(str(cube_file),st.st_mtime_ns,st.st_size,trc_code)
                else:
                    lut_spec=("",0,0,0)
            else:
                lut_spec=("",0,0,0)
            rpu_mode=calibration_value(screen,'dv_rpu_mode') or "dv_ref"
            if rpu_mode not in ("dv_ref","custom","hybrid"):
                rpu_mode="dv_ref"
            dv_trims=calibration_value(screen,'dv_trims') or "on"
            if dv_trims not in ("on","off"):
                dv_trims="on"
        except (OSError,ValueError):
            peak,black=0.,0.
            self.default_flags=3
            self.style=("spline","1.00")
            self.prefer_authored=True
            self.plus_curve="source"
            gamut_pref="auto"
            resolved_gamut,resolved_wire=self._resolve_gamut(gamut_pref)
            lut_spec=("",0,0,0)
            rpu_mode="dv_ref"
            dv_trims="on"
        self.display=peak,black
        self.sdr_gamut_pref=gamut_pref
        self.gamut_mode,self.wire_primaries=resolved_gamut,resolved_wire
        self.lut3d_spec=lut_spec
        self.dv_rpu_mode=rpu_mode
        self.dv_trims=dv_trims

    def display_packet(self):
        if self.effective_display is None: return b""
        return struct.pack(
            "=ddB4B",
            *self.effective_display,
            self.default_flags,
            _GAMUT_CODE.get(self.gamut_mode, 3),
            _WIRE_CODE.get(self.wire_primaries, 2),
            1 if self.output_bit_depth == 8 else 0,
            int(self.route_code) & 0xFF,
        )

    def source_style(self, fields, hdr10plus=False):
        # A positive target denotes a validated author curve, including one
        # with a knee and no intermediate Bezier anchors.
        if self.prefer_authored and fields is not None and fields[3][13] > 0:
            return "st2094-40", self.style[1]
        if hdr10plus and not self.prefer_authored:
            return self.plus_curve,self.style[1]
        return self.style

    def source_metadata(self, fields):
        levels, color, anchors, values = fields
        if self.prefer_authored or not values[13]:
            return fields
        # Remove only the authored OOTF, including for a manually selected
        # ST 2094-40. Keep static mastering data, scene average and histogram.
        return levels, color, 0, values[:13] + (0.,) * 12
