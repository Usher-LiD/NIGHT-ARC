"""Display calibration for the active sink."""
import time
import struct
from backend import calibration_path, calibration_value, curve_settings, mapping_style

class FramePolicy:
    def __init__(self):
        self.display=(0.,0.)
        self.effective_display=None
        self.style=("spline","1.00")
        self.prefer_authored=True
        self.plus_curve="source"
        self.default_flags=3
        self.next_check=0.

    def refresh(self):
        now=time.monotonic()
        if now<self.next_check: return
        self.next_check=now+.25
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
        except (OSError,ValueError):
            peak,black=0.,0.
            self.default_flags=3
            self.style=("spline","1.00")
            self.prefer_authored=True
            self.plus_curve="source"
        self.display=peak,black

    def display_packet(self):
        if self.effective_display is None: return b""
        return struct.pack("=ddB",*self.effective_display,self.default_flags)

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
