"""Unified HDMI TX output format negotiation and DRM connector property helpers."""
from __future__ import annotations

import array
from dataclasses import dataclass
import fcntl
from pathlib import Path
import re
import struct

import dv_edid

DRM_COLORSPACE = {"rgb": 0, "y422": 1, "y444": 2, "y420": 3}
COLORSPACE_NAMES = {code: name for name, code in DRM_COLORSPACE.items()}
ATTR_COLORSPACE_PREFIX = {"rgb": "rgb", "y422": "422", "y444": "444", "y420": "420"}

RX_COLORSPACE_MAP = {
    "0-RGB": "rgb",
    "1-YUV422": "y422",
    "2-YUV444": "y444",
    "3-YUV420": "y420",
    "RGB": "rgb",
    "YUV422": "y422",
    "YUV444": "y444",
    "YUV420": "y420",
}

TX_MAX_TMDS_MHZ = 600.0
DC_CAP_PATH = Path("/sys/class/amhdmitx/amhdmitx0/dc_cap")
HDMI_CONNECTOR_ID = 146

# Linux DRM UAPI ioctl constants (64-bit little-endian, matching kernel headers).
DRM_CLIENT_CAP_ATOMIC = 3
DRM_MODE_OBJECT_CONNECTOR = 0xC0C0C0C0
DRM_MODE_ATOMIC_TEST_ONLY = 0x0100
DRM_MODE_ATOMIC_ALLOW_MODESET = 0x0400

DRM_IOCTL_SET_CLIENT_CAP = 0x4010640D
DRM_IOCTL_MODE_GETPROPERTY = 0xC04064AA
DRM_IOCTL_MODE_OBJ_GETPROPERTIES = 0xC02064B9
DRM_IOCTL_MODE_ATOMIC = 0xC03864BC

_DC_CAP_RE = re.compile(r"\b(rgb|444|422|420)\s*,\s*(8|10|12|16)\s*bit\b", re.IGNORECASE)


@dataclass(frozen=True)
class OutputFormat:
    """Negotiated HDMI TX color space, depth, primaries, and clock metadata."""

    color_space: str
    bit_depth: int
    tunnel: str | None = None
    wire12: bool = False
    dither_8bit: bool = False
    wire_primaries: str | None = None
    gamut_mode: str | None = None
    pixel_clock_mhz: float = 0.0
    tmds_clock_mhz: float = 0.0
    max_tmds_clock_mhz: float = TX_MAX_TMDS_MHZ

    @property
    def drm_color_space(self) -> int:
        return DRM_COLORSPACE[self.color_space]

    @property
    def attr_str(self) -> str:
        return f"{ATTR_COLORSPACE_PREFIX[self.color_space]},{self.bit_depth}bit"

    def to_dict(self) -> dict:
        return {
            "color_space": self.color_space,
            "drm_color_space": self.drm_color_space,
            "bit_depth": self.bit_depth,
            "tunnel": self.tunnel,
            "wire12": self.wire12,
            "dither_8bit": self.dither_8bit,
            "wire_primaries": self.wire_primaries,
            "gamut_mode": self.gamut_mode,
            "pixel_clock_mhz": self.pixel_clock_mhz,
            "tmds_clock_mhz": self.tmds_clock_mhz,
            "max_tmds_clock_mhz": self.max_tmds_clock_mhz,
            "attr_str": self.attr_str,
        }

    def __getitem__(self, key: str):
        if key == "drm_color_space":
            return self.drm_color_space
        if key == "attr_str":
            return self.attr_str
        return getattr(self, key)


def read_dc_cap(path: Path = DC_CAP_PATH) -> str:
    """Read /sys/class/amhdmitx/amhdmitx0/dc_cap, returning empty string if absent."""
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def parse_dc_cap(dc_cap_text: str | None) -> dict[str, set[int]]:
    """Parse amhdmitx dc_cap text into supported bit-depth sets per color space.

    Note: Stock Amlogic kernels emit only ``422,12bit`` whenever CTA YCbCr 4:2:2
    is supported; in HDMI, 4:2:2 carries 8/10/12-bit samples in 12-bit framing.
    """
    if not dc_cap_text:
        return {}
    caps: dict[str, set[int]] = {}
    prefix_map = {"rgb": "rgb", "444": "y444", "422": "y422", "420": "y420"}
    for match in _DC_CAP_RE.finditer(dc_cap_text):
        cs = prefix_map[match.group(1).lower()]
        depth = int(match.group(2))
        bucket = caps.setdefault(cs, set())
        if cs == "y422":
            if depth >= 12:
                bucket.update((8, 10, 12))
            elif depth == 10:
                bucket.update((8, 10))
            else:
                bucket.add(depth)
        else:
            bucket.add(depth)
    return caps


def _coerce_sink_edid(sink_edid) -> dict:
    if isinstance(sink_edid, dict):
        return sink_edid
    if isinstance(sink_edid, (bytes, bytearray, memoryview)):
        return dv_edid.parse_sink_edid(bytes(sink_edid))
    return {
        "has_cta": False,
        "color_spaces": {"rgb": True, "y444": False, "y422": False, "y420": False},
        "bit_depths": [8],
        "max_bit_depth": 8,
        "gamuts": {"bt709": True, "bt2020_ycc": False, "bt2020_rgb": False, "dci_p3": False},
        "hdr": {"pq": False, "hlg": False, "hdr10plus": False, "dv": False, "dv_tv_led": False, "dv_lldv": False, "dv_422_12bit": False},
        "max_tmds_clock_mhz": 165,
        "y420_vics": [],
        "dtds": [],
        "capabilities": set(),
    }


def estimate_pixel_clock_mhz(width: int, height: int, hz: float, sink_edid: dict | None = None) -> float:
    """Return standard pixel clock (MHz) for common CEA/PC modes or matching DTDs."""
    rate = float(hz)
    if (width, height) in ((3840, 2160), (4096, 2160)):
        if rate >= 95.0:
            return 1188.0
        if rate >= 45.0:
            return 594.0
        return 297.0
    if (width, height) == (2560, 1440) and 45.0 <= rate <= 75.0:
        return 241.5
    if (width, height) == (1920, 1080):
        if rate >= 95.0:
            return 297.0
        if rate >= 45.0:
            return 148.5
        return 74.25
    if (width, height) == (1280, 720):
        return 74.25 if rate >= 24.5 else 59.4
    if (width, height) in ((720, 480), (720, 576)):
        return 27.0
    if (width, height) == (640, 480) and rate <= 65.0:
        return 25.175

    if sink_edid:
        for dtd in sink_edid.get("dtds") or ():
            if (dtd.get("width") == width and dtd.get("height") == height
                    and not dtd.get("interlaced") and abs(float(dtd.get("refresh_hz", 0.0)) - rate) <= 1.5):
                return float(dtd["pclk_mhz"])

    for vw, vh, vhz, vinter, vpclk in dv_edid.CTA_VICS.values():
        if vw == width and vh == height and not vinter and abs(vhz - rate) <= 1.5:
            return float(vpclk)

    if (width, height) == (2560, 1440):
        return 241.5 * (rate / 60.0)
    return width * height * rate * 1.12 / 1_000_000.0


def calc_tmds_clock_mhz(pixel_clock_mhz: float, color_space: str, bit_depth: int) -> float:
    """Compute required TMDS character clock in MHz for a mode and pixel format."""
    cs = color_space.lower()
    if cs in ("rgb", "y444", "444"):
        return float(pixel_clock_mhz) * (bit_depth / 8.0)
    if cs in ("y422", "422"):
        return float(pixel_clock_mhz)
    if cs in ("y420", "420"):
        return 0.5 * float(pixel_clock_mhz) * (bit_depth / 8.0)
    raise ValueError(f"Unsupported color space: {color_space!r}")


def _effective_max_tmds_mhz(sink_info: dict) -> float:
    sink_tmds = float(sink_info.get("max_tmds_clock_mhz") or 0)
    if sink_tmds > 0:
        return min(sink_tmds, TX_MAX_TMDS_MHZ)
    return TX_MAX_TMDS_MHZ


def _is_y420_mode(sink_info: dict, width: int, height: int, hz: float) -> bool:
    y420_vics = sink_info.get("y420_vics") or ()
    if not y420_vics:
        return width >= 3840 and height >= 2160 and hz >= 45.0
    for vic in y420_vics:
        timing = dv_edid.CTA_VICS.get(vic)
        if timing is None:
            continue
        vw, vh, vhz, vinter, _ = timing
        if vw == width and vh == height and not vinter and abs(vhz - hz) <= 0.6:
            return True
    return False


def _supported_depths(
    sink_info: dict,
    dc_caps: dict[str, set[int]],
    cs: str,
    width: int,
    height: int,
    hz: float,
    pclk: float,
    max_tmds: float,
) -> set[int]:
    color_spaces = sink_info.get("color_spaces") or {}
    if cs == "rgb":
        if not color_spaces.get("rgb", True):
            return set()
    elif cs == "y420":
        if not color_spaces.get("y420"):
            return set()
        if pclk <= 300.0 and not _is_y420_mode(sink_info, width, height, hz):
            return set()
        if sink_info.get("y420_vics") and not _is_y420_mode(sink_info, width, height, hz):
            return set()
    elif not color_spaces.get(cs):
        return set()

    sink_depths = {int(d) for d in (sink_info.get("bit_depths") or (8,)) if d in (8, 10, 12)}
    if not sink_depths:
        sink_depths = {8}

    if cs == "y420":
        raw = sink_info.get("_raw")
        if isinstance(raw, dict):
            hf = raw.get("hf") or {}
            extra = hf.get("extra", b"")
            dc420 = extra[0] if extra else 0
            y420_depths = {8}
            if dc420 & 1:
                y420_depths.add(10)
            if dc420 & 2:
                y420_depths.update((10, 12))
            sink_depths = y420_depths

    if dc_caps:
        if cs not in dc_caps:
            return set()
        depths = sink_depths & dc_caps[cs]
    else:
        depths = set(sink_depths)

    return {
        d for d in depths
        if calc_tmds_clock_mhz(pclk, cs, d) <= max_tmds + 1e-6
    }


def _select_first_valid(
    candidates: list[str],
    depth_order: tuple[int, ...],
    sink_info: dict,
    dc_caps: dict[str, set[int]],
    width: int,
    height: int,
    hz: float,
    pclk: float,
    max_tmds: float,
    *,
    depth_first: bool = False,
) -> tuple[str, int] | None:
    if depth_first:
        for depth in depth_order:
            for cs in candidates:
                if depth in _supported_depths(sink_info, dc_caps, cs, width, height, hz, pclk, max_tmds):
                    return cs, depth
    else:
        for cs in candidates:
            depths = _supported_depths(sink_info, dc_caps, cs, width, height, hz, pclk, max_tmds)
            for depth in depth_order:
                if depth in depths:
                    return cs, depth
    return None


def negotiate_passthrough_format(
    rx_info: dict | None,
    sink_edid,
    dc_cap_text: str | None,
    width: int,
    height: int,
    hz: float,
) -> OutputFormat:
    """Choose the HDMI TX color space and bit depth for native passthrough."""
    rx = rx_info or {}
    sink_info = _coerce_sink_edid(sink_edid)
    dc_caps = parse_dc_cap(dc_cap_text)
    pclk = estimate_pixel_clock_mhz(width, height, hz, sink_info)
    max_tmds = _effective_max_tmds_mhz(sink_info)

    dv = str(rx.get("Dolby Vision", "0")).strip()
    hdr_status = str(rx.get("hdmi_hdr_status", "")).strip()
    rx_cs = RX_COLORSPACE_MAP.get(str(rx.get("Color Space", "")).strip())
    if dv == "1" and hdr_status != "DolbyVision-Lowlatency" and rx_cs != "y422":
        return OutputFormat(
            color_space="rgb",
            bit_depth=8,
            tunnel="tv-led",
            pixel_clock_mhz=pclk,
            tmds_clock_mhz=calc_tmds_clock_mhz(pclk, "rgb", 8),
            max_tmds_clock_mhz=max_tmds,
        )
    if dv == "2" or (dv == "1" and (hdr_status == "DolbyVision-Lowlatency" or rx_cs == "y422")):
        # Keep existing native LLDV passthrough in YUV 4:2:2 12-bit when supported by the sink.
        lldv_order = ["y422", "y444", "rgb"]
        if pclk > 300.0:
            lldv_order.append("y420")
        if rx_cs and rx_cs != "y422":
            lldv_order = [rx_cs] + [c for c in lldv_order if c != rx_cs]
        picked = _select_first_valid(
            lldv_order, (12, 10, 8), sink_info, dc_caps, width, height, hz, pclk, max_tmds
        )
        cs, depth = picked if picked else ("rgb", 8)
        return OutputFormat(
            color_space=cs,
            bit_depth=depth,
            tunnel="lldv-native",
            pixel_clock_mhz=pclk,
            tmds_clock_mhz=calc_tmds_clock_mhz(pclk, cs, depth),
            max_tmds_clock_mhz=max_tmds,
        )

    rx_eotf = str(rx.get("HDR EOTF", "")).strip()
    rx_depth = str(rx.get("Color Depth", "")).strip()
    rx_depth_int = int(rx_depth) if rx_depth.isdecimal() else 8
    is_hdr = (
        rx_eotf in ("SMPTE_ST_2048", "HLG", "CUVA", "CUVA_HDR", "CUVA_HLG", "HDR_VIVID")
        or "CUVA" in rx_eotf
        or "HDR_VIVID" in rx_eotf
    )
    fallback_order = ["y444", "rgb", "y422"] + (["y420"] if pclk > 300.0 else [])
    if rx_cs == "rgb":
        candidates = ["rgb"] + [c for c in fallback_order if c != "rgb"]
    elif rx_cs == "y420" and pclk > 300.0:
        candidates = ["y420"] + [c for c in fallback_order if c != "y420"]
    elif rx_cs == "y444":
        candidates = ["y444"] + [c for c in fallback_order if c != "y444"]
    elif rx_cs == "y422" and pclk > 300.0 and (is_hdr or rx_depth_int >= 10):
        # 4K50/60 HDR (or 10-bit) 4:2:2 stays 4:2:2 12-bit, matching VPP mapped output.
        candidates = ["y422", "y420", "y444", "rgb"]
    elif is_hdr and pclk > 300.0:
        candidates = ["y444", "rgb", "y420", "y422"]
    else:
        candidates = fallback_order

    if rx_depth_int >= 12 or (rx_cs == "y422" and pclk > 300.0 and (is_hdr or rx_depth_int >= 10)):
        depths = (12, 10, 8)
    elif rx_depth_int >= 10 or is_hdr:
        depths = (10, 12, 8)
    else:
        depths = (8, 10, 12)
    use_depth_first = pclk > 300.0 and (is_hdr or rx_depth_int >= 10) and rx_cs != "y420"
    picked = _select_first_valid(
        candidates,
        depths,
        sink_info,
        dc_caps,
        width,
        height,
        hz,
        pclk,
        max_tmds,
        depth_first=use_depth_first,
    )
    cs, depth = picked if picked else ("rgb", 8)
    return OutputFormat(
        color_space=cs,
        bit_depth=depth,
        tunnel=None,
        pixel_clock_mhz=pclk,
        tmds_clock_mhz=calc_tmds_clock_mhz(pclk, cs, depth),
        max_tmds_clock_mhz=max_tmds,
    )


def resolve_sdr_gamut(
    sink_edid,
    color_space: str = "y444",
    sdr_gamut_pref: str = "auto",
) -> tuple[str, str]:
    """Resolve (gamut_mode, wire_primaries) for mapped SDR output.

    dci_p3 always targets the native Display-P3 container with non-2020 HDMI
    wire signaling (bt709), while auto follows the sink's BT.2020 capability
    in the active color space.
    """
    pref = (sdr_gamut_pref or "auto").strip()
    if pref == "bt709":
        return "bt709", "bt709"
    if pref == "dci_p3":
        return "dci_p3", "bt709"
    if pref == "bt2020":
        return "bt2020", "bt2020"
    sink_info = _coerce_sink_edid(sink_edid)
    gamuts = sink_info.get("gamuts") or {}
    key = "bt2020_rgb" if color_space.lower() == "rgb" else "bt2020_ycc"
    if gamuts.get(key):
        return "bt2020", "bt2020"
    return "bt709", "bt709"


def colourimetry_matches(tx: dict, expected_gamut: str) -> bool:
    """Check whether amhdmitx Colourimetry matches expected_gamut or is unknown on RGB."""
    colourimetry = str(tx.get("Colourimetry", "")).strip()
    if colourimetry == expected_gamut:
        return True
    cs = str(tx.get("Colourspace", "")).strip().upper()
    return cs in ("RGB", "0-RGB") and colourimetry == "unknown"


def _wire_primaries(sink_info: dict, color_space: str, sdr_gamut_pref: str) -> str:
    return resolve_sdr_gamut(sink_info, color_space, sdr_gamut_pref)[1]


def negotiate_mapped_format(
    sink_edid,
    dc_cap_text: str | None,
    width: int,
    height: int,
    hz: float,
    *,
    is_lldv: bool = False,
    is_dv_mapped: bool = False,
    lldv_depth_pref: str = "auto",
    sdr_gamut_pref: str = "auto",
) -> OutputFormat:
    """Choose the HDMI TX format and wire primaries for dynamic tone-mapped output."""
    sink_info = _coerce_sink_edid(sink_edid)
    dc_caps = parse_dc_cap(dc_cap_text)
    pclk = estimate_pixel_clock_mhz(width, height, hz, sink_info)
    max_tmds = _effective_max_tmds_mhz(sink_info)
    hdr = sink_info.get("hdr") or {}
    caps = sink_info.get("capabilities") or set()
    sink_depths = {int(d) for d in (sink_info.get("bit_depths") or (8,))}
    color_spaces = sink_info.get("color_spaces") or {}
    dv_mapped = bool(is_lldv or is_dv_mapped)

    if dv_mapped and lldv_depth_pref in ("auto", "12"):
        dv_12_capable = bool(hdr.get("dv_422_12bit"))
        edid_12_capable = bool(color_spaces.get("y422") and (12 in sink_depths or "Deep Color 36" in caps))
        dc_cap_422_12 = (not dc_caps) or (12 in dc_caps.get("y422", set()))
        tmds_422 = calc_tmds_clock_mhz(pclk, "y422", 12)
        if (dv_12_capable or edid_12_capable) and dc_cap_422_12 and tmds_422 <= max_tmds + 1e-6:
            gamut_mode, wire_primaries = resolve_sdr_gamut(sink_info, "y422", sdr_gamut_pref)
            return OutputFormat(
                color_space="y422",
                bit_depth=12,
                wire12=True,
                dither_8bit=False,
                wire_primaries=wire_primaries,
                gamut_mode=gamut_mode,
                pixel_clock_mhz=pclk,
                tmds_clock_mhz=tmds_422,
                max_tmds_clock_mhz=max_tmds,
            )

    candidates = ["y444", "rgb", "y422"]
    if pclk > 300.0:
        picked = _select_first_valid(
            candidates, (10,), sink_info, dc_caps, width, height, hz, pclk, max_tmds, depth_first=True
        )
        if picked == ("y422", 10) and lldv_depth_pref != "10":
            if 12 in _supported_depths(sink_info, dc_caps, "y422", width, height, hz, pclk, max_tmds):
                picked = ("y422", 12)
        if picked is None:
            picked = _select_first_valid(
                ["y422"], (12, 10), sink_info, dc_caps, width, height, hz, pclk, max_tmds, depth_first=True
            )
        if picked is None:
            picked = _select_first_valid(
                ["y420"], (10, 12), sink_info, dc_caps, width, height, hz, pclk, max_tmds, depth_first=True
            )
        if picked is None:
            picked = _select_first_valid(
                candidates + ["y420"], (8,), sink_info, dc_caps, width, height, hz, pclk, max_tmds, depth_first=True
            )
    else:
        picked = _select_first_valid(
            candidates, (10, 8), sink_info, dc_caps, width, height, hz, pclk, max_tmds, depth_first=True
        )
    cs, depth = picked if picked else ("rgb", 8)
    gamut_mode, wire_primaries = resolve_sdr_gamut(sink_info, cs, sdr_gamut_pref)
    return OutputFormat(
        color_space=cs,
        bit_depth=depth,
        wire12=(cs == "y422" and depth == 12),
        dither_8bit=(depth == 8),
        wire_primaries=wire_primaries,
        gamut_mode=gamut_mode,
        pixel_clock_mhz=pclk,
        tmds_clock_mhz=calc_tmds_clock_mhz(pclk, cs, depth),
        max_tmds_clock_mhz=max_tmds,
    )


def _drm_query(drm_fd: int, ioctl_num: int, layout: str, *args) -> tuple:
    buf = bytearray(struct.pack(layout, *args))
    fcntl.ioctl(drm_fd, ioctl_num, buf, True)
    return struct.unpack(layout, buf)


def get_connector_properties(drm_fd: int, connector_id: int = HDMI_CONNECTOR_ID) -> dict[str, tuple[int, int]]:
    """Query DRM connector property IDs and current values via atomic client cap."""
    fcntl.ioctl(drm_fd, DRM_IOCTL_SET_CLIENT_CAP, struct.pack("=QQ", DRM_CLIENT_CAP_ATOMIC, 1))
    layout = "=QQIII4x"
    count = _drm_query(drm_fd, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, layout, 0, 0, 0, connector_id, DRM_MODE_OBJECT_CONNECTOR)[2]
    ids = array.array("I", [0]) * count
    vals = array.array("Q", [0]) * count
    got = _drm_query(
        drm_fd,
        DRM_IOCTL_MODE_OBJ_GETPROPERTIES,
        layout,
        ids.buffer_info()[0],
        vals.buffer_info()[0],
        count,
        connector_id,
        DRM_MODE_OBJECT_CONNECTOR,
    )[2]
    if got != count:
        raise RuntimeError("Connector properties changed during query")
    out: dict[str, tuple[int, int]] = {}
    for prop_id, val in zip(ids, vals):
        _, _, _, _, raw_name, _, _ = _drm_query(
            drm_fd, DRM_IOCTL_MODE_GETPROPERTY, "=QQII32sII", 0, 0, prop_id, 0, b"", 0, 0
        )
        name = raw_name.partition(b"\0")[0].decode("ascii", "replace")
        out[name] = (int(prop_id), int(val))
    return out


def commit_connector_properties(
    drm_fd: int,
    prop_values: dict[str, int],
    *,
    connector_id: int = HDMI_CONNECTOR_ID,
    allow_modeset: bool = True,
    test_only: bool = True,
) -> dict[str, int]:
    """Atomically commit connector properties and return previous property values."""
    existing = get_connector_properties(drm_fd, connector_id)
    missing = [name for name in prop_values if name not in existing]
    if missing:
        raise KeyError(f"Missing DRM connector properties: {missing}")

    objs = array.array("I", [connector_id])
    counts = array.array("I", [len(prop_values)])
    prop_ids = array.array("I", [existing[name][0] for name in prop_values])
    values = array.array("Q", [int(val) for val in prop_values.values()])

    base_flags = DRM_MODE_ATOMIC_ALLOW_MODESET if allow_modeset else 0
    if test_only:
        test_req = struct.pack(
            "=II6Q",
            base_flags | DRM_MODE_ATOMIC_TEST_ONLY,
            1,
            objs.buffer_info()[0],
            counts.buffer_info()[0],
            prop_ids.buffer_info()[0],
            values.buffer_info()[0],
            0,
            0,
        )
        fcntl.ioctl(drm_fd, DRM_IOCTL_MODE_ATOMIC, test_req)

    commit_req = struct.pack(
        "=II6Q",
        base_flags,
        1,
        objs.buffer_info()[0],
        counts.buffer_info()[0],
        prop_ids.buffer_info()[0],
        values.buffer_info()[0],
        0,
        0,
    )
    fcntl.ioctl(drm_fd, DRM_IOCTL_MODE_ATOMIC, commit_req)
    return {name: existing[name][1] for name in prop_values}


def set_connector_color_format(
    drm_fd: int,
    color_space: str | int,
    bit_depth: int,
    *,
    connector_id: int = HDMI_CONNECTOR_ID,
    color_force: int = 1,
    update: int = 1,
    test_only: bool = True,
) -> dict[str, int]:
    """Atomically commit color_space, color_depth, color_force, and UPDATE on HDMI connector."""
    cs_val = DRM_COLORSPACE[color_space] if isinstance(color_space, str) else int(color_space)
    if cs_val not in COLORSPACE_NAMES:
        raise ValueError(f"Invalid DRM color_space: {color_space!r}")
    if int(bit_depth) not in (8, 10, 12, 16):
        raise ValueError(f"Invalid color_depth: {bit_depth!r}")

    existing = get_connector_properties(drm_fd, connector_id)
    payload: dict[str, int] = {
        "color_space": cs_val,
        "color_depth": int(bit_depth),
    }
    if "color_force" in existing:
        payload["color_force"] = int(color_force)
    if "UPDATE" in existing:
        payload["UPDATE"] = int(update)
    return commit_connector_properties(
        drm_fd, payload, connector_id=connector_id, allow_modeset=True, test_only=test_only
    )
