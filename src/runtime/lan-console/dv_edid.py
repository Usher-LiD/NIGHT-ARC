"""Verified, reversible upstream declarations for the two Port-A EDID banks."""
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time


RX = Path("/sys/class/hdmirx/hdmirx0")
JOURNAL = Path("/run/night-arc-dv-edid.json")
DVFIX_OVERRIDE = Path("/run/night-arc/dvfix-override")
SCREEN_PREFS_DIR = Path("/storage/.config/night-arc/edid-prefs")
DOLBY = bytes.fromhex("01 46 d0 00")
# V2 lab target for banks without a Dolby block: BT.2020-like primaries,
# ~1000 cd/m², standard + low latency, 12-bit 4:2:2, no deep-color 4:4:4.
LAB_TARGET = bytes.fromhex("45 00 82 58 98 aa 5c")
# Dolby V2 Target Max PQ = 2055 + 65 * field. Field 31 gives PQ 4070 (~9434 nits).
MANUAL_MAX_PQ_FIELD = 31

HDR_FLAGS = ("hdr10", "hdr10plus")
HDR10PLUS_OUI = bytes.fromhex("8b8490")
HDMI14_OUI = bytes.fromhex("030c00")
HF_OUI = bytes.fromhex("d85dc4")

UHD_3840_VICS = frozenset({93, 94, 95, 96, 97, 103, 104, 105, 106, 107, 114, 116, 117, 118, 119, 120})
DCI_4096_VICS = frozenset({98, 99, 100, 101, 102, 115, 218, 219})
UHD_4K50_60_VICS = frozenset({96, 97, 101, 102, 106, 107})
HIGH_RATE_4K_VICS = frozenset({96, 97, 101, 102, 106, 107, 114, 115, 116, 117, 118, 119, 120, 218, 219})

# (width, height, refresh_hz, interlaced, pclk_mhz)
CTA_VICS = {
    1: (640, 480, 60.0, False, 25.175),
    2: (720, 480, 60.0, False, 27.0),
    3: (720, 480, 60.0, False, 27.0),
    4: (1280, 720, 60.0, False, 74.25),
    5: (1920, 1080, 60.0, True, 74.25),
    6: (720, 480, 60.0, True, 27.0),
    7: (720, 480, 60.0, True, 27.0),
    16: (1920, 1080, 60.0, False, 148.5),
    17: (720, 576, 50.0, False, 27.0),
    18: (720, 576, 50.0, False, 27.0),
    19: (1280, 720, 50.0, False, 74.25),
    20: (1920, 1080, 50.0, True, 74.25),
    21: (720, 576, 50.0, True, 27.0),
    22: (720, 576, 50.0, True, 27.0),
    31: (1920, 1080, 50.0, False, 148.5),
    32: (1920, 1080, 24.0, False, 74.25),
    33: (1920, 1080, 25.0, False, 74.25),
    34: (1920, 1080, 30.0, False, 74.25),
    60: (1280, 720, 24.0, False, 59.4),
    61: (1280, 720, 25.0, False, 74.25),
    62: (1280, 720, 30.0, False, 74.25),
    63: (1920, 1080, 120.0, False, 297.0),
    64: (1920, 1080, 100.0, False, 297.0),
    93: (3840, 2160, 24.0, False, 297.0),
    94: (3840, 2160, 25.0, False, 297.0),
    95: (3840, 2160, 30.0, False, 297.0),
    96: (3840, 2160, 50.0, False, 594.0),
    97: (3840, 2160, 60.0, False, 594.0),
    98: (4096, 2160, 24.0, False, 297.0),
    99: (4096, 2160, 25.0, False, 297.0),
    100: (4096, 2160, 30.0, False, 297.0),
    101: (4096, 2160, 50.0, False, 594.0),
    102: (4096, 2160, 60.0, False, 594.0),
    103: (3840, 2160, 24.0, False, 297.0),
    104: (3840, 2160, 25.0, False, 297.0),
    105: (3840, 2160, 30.0, False, 297.0),
    106: (3840, 2160, 50.0, False, 594.0),
    107: (3840, 2160, 60.0, False, 594.0),
    114: (3840, 2160, 48.0, False, 594.0),
    115: (4096, 2160, 48.0, False, 594.0),
    116: (3840, 2160, 48.0, False, 594.0),
    117: (3840, 2160, 100.0, False, 1188.0),
    118: (3840, 2160, 120.0, False, 1188.0),
    119: (3840, 2160, 100.0, False, 1188.0),
    120: (3840, 2160, 120.0, False, 1188.0),
    218: (4096, 2160, 100.0, False, 1188.0),
    219: (4096, 2160, 120.0, False, 1188.0),
}

HDMI_VIC_TO_CTA = {1: 95, 2: 94, 3: 93, 4: 98}

ESTABLISHED_TIMINGS = (
    # byte 35 (bit 7..0)
    (35, 0x80, (720, 400, 70.0, False, 28.32)),
    (35, 0x40, (720, 400, 88.0, False, 35.5)),
    (35, 0x20, (640, 480, 60.0, False, 25.175)),
    (35, 0x10, (640, 480, 67.0, False, 30.24)),
    (35, 0x08, (640, 480, 72.0, False, 31.5)),
    (35, 0x04, (640, 480, 75.0, False, 31.5)),
    (35, 0x02, (800, 600, 56.0, False, 36.0)),
    (35, 0x01, (800, 600, 60.0, False, 40.0)),
    # byte 36 (bit 7..0)
    (36, 0x80, (800, 600, 72.0, False, 50.0)),
    (36, 0x40, (800, 600, 75.0, False, 49.5)),
    (36, 0x20, (832, 624, 75.0, False, 57.28)),
    (36, 0x10, (1024, 768, 87.0, True, 44.9)),
    (36, 0x08, (1024, 768, 60.0, False, 65.0)),
    (36, 0x04, (1024, 768, 70.0, False, 75.0)),
    (36, 0x02, (1024, 768, 75.0, False, 78.75)),
    (36, 0x01, (1280, 1024, 75.0, False, 135.0)),
    # byte 37 (bit 7)
    (37, 0x80, (1152, 870, 75.0, False, 100.0)),
)

STANDARD_3840_DTDS = {
    97: bytes.fromhex("08 e8 00 30 f2 70 5a 80 b0 58 8a 00 50 1d 74 00 00 1e"),
    96: bytes.fromhex("08 e8 00 a0 f5 70 5a 80 20 58 8a 00 50 1d 74 00 00 1e"),
    95: bytes.fromhex("04 74 00 30 f2 70 5a 80 b0 58 8a 00 50 1d 74 00 00 1e"),
    94: bytes.fromhex("04 74 00 a0 f5 70 5a 80 20 58 8a 00 50 1d 74 00 00 1e"),
    93: bytes.fromhex("04 74 00 7c f6 70 5a 80 fc 58 8a 00 50 1d 74 00 00 1e"),
}


def checked(data):
    if (len(data) != 256 or data[:8] != bytes.fromhex("00ffffffffffff00")
            or data[126] != 1 or data[128] != 2 or data[129] < 3
            or sum(data[:128]) % 256 or sum(data[128:]) % 256):
        raise ValueError("输入口 EDID 格式或校验无效")
    return data


def normalize_edid(data, *, base_count_only=False):
    if len(data) < 128 or data[:8] != bytes.fromhex("00ffffffffffff00"):
        raise ValueError("EDID 头无效")
    count = data[126]
    # HDMI Forum EEODB is the first data block of the first CTA extension.
    if (not base_count_only and count == 1 and len(data) >= 256 and
            data[128:130] == b"\x02\x03" and data[130] >= 7 and
            data[132:134] == b"\xe2\x78"):
        count = max(count, data[134])
    size = 128 * (1 + count)
    if len(data) < size or any(sum(data[i:i+128]) % 256 for i in range(0, size, 128)):
        raise ValueError("EDID 数据不完整或校验失败")
    return bytes(data[:size])


def cta_blocks(cta):
    end = cta[2]
    if not 4 <= end <= 127:
        raise ValueError("输入口 CTA 数据边界无效")
    pos = 4
    while pos < end:
        if cta[pos] == 0:
            if any(cta[pos:end]):
                raise ValueError("输入口 CTA 填充字节无效")
            break
        following = pos + 1 + (cta[pos] & 31)
        if following > end:
            raise ValueError("输入口 CTA 数据块截断")
        yield cta[pos:following]
        pos = following


def _decode_svd(svd):
    if 129 <= svd <= 192:
        return svd & 0x7F, True
    return svd, False


def _decode_dtd(desc):
    pclk_10khz = int.from_bytes(desc[0:2], "little")
    if pclk_10khz == 0:
        return None
    h_active = desc[2] | ((desc[4] & 0xF0) << 4)
    h_blank = desc[3] | ((desc[4] & 0x0F) << 8)
    v_field = desc[5] | ((desc[7] & 0xF0) << 4)
    v_blank = desc[6] | ((desc[7] & 0x0F) << 8)
    interlaced = bool(desc[17] & 0x80)
    h_total = h_active + h_blank
    v_total = v_field + v_blank
    if h_active == 0 or v_field == 0 or h_total == 0 or v_total == 0:
        return None
    v_active = v_field * 2 if interlaced else v_field
    refresh_hz = (pclk_10khz * 10000.0) / (h_total * v_total)
    return {
        "width": h_active,
        "height": v_active,
        "refresh_hz": round(refresh_hz, 3),
        "interlaced": interlaced,
        "pclk_mhz": pclk_10khz / 100.0,
        "raw": bytes(desc),
    }


def _cta_descriptors(cta):
    end = cta[2]
    if end == 0:
        return []
    if not 4 <= end <= 127:
        raise ValueError("CTA 数据边界无效")
    out = []
    pos = end
    while pos + 18 <= 127 and any(cta[pos:pos + 18]):
        out.append(bytes(cta[pos:pos + 18]))
        pos += 18
    return out


def _parse_hdmi14_vsdb(block):
    pa = bytes(block[4:6]) if len(block) >= 6 else b"\x10\x00"
    dc_flags = block[6] if len(block) >= 7 else 0
    tmds_clk1 = block[7] if len(block) >= 8 else 0
    flags8 = block[8] if len(block) >= 9 else 0
    cnc = flags8 & 0x0F
    idx = 9
    v_lat = a_lat = iv_lat = ia_lat = None
    has_latency = bool(flags8 & 0x80)
    has_ilatency = bool(flags8 & 0x40)
    if has_latency:
        if idx + 1 < len(block):
            v_lat, a_lat = block[idx], block[idx + 1]
        idx += 2
    if has_ilatency:
        if idx + 1 < len(block):
            iv_lat, ia_lat = block[idx], block[idx + 1]
        idx += 2
    hdmi_video_hdr = 0
    hdmi_vics = []
    hdmi_3d_bytes = b""
    if (flags8 & 0x20) and idx < len(block):
        hdmi_video_hdr = block[idx]
        idx += 1
        if idx < len(block):
            len_byte = block[idx]
            idx += 1
            vic_len = len_byte >> 5
            d3_len = len_byte & 0x1F
            hdmi_vics = list(block[idx:idx + vic_len])
            idx += vic_len
            hdmi_3d_bytes = bytes(block[idx:idx + d3_len])
    video_ms = (v_lat - 1) * 2 if has_latency and v_lat is not None and 1 <= v_lat <= 251 else None
    audio_ms = (a_lat - 1) * 2 if has_latency and a_lat is not None and 1 <= a_lat <= 251 else None
    ivideo_ms = (iv_lat - 1) * 2 if has_ilatency and iv_lat is not None and 1 <= iv_lat <= 251 else None
    return {
        "pa": pa,
        "dc_flags": dc_flags,
        "tmds_mhz": tmds_clk1 * 5 if tmds_clk1 else 0,
        "flags8": flags8,
        "cnc": cnc,
        "has_latency": has_latency,
        "has_ilatency": has_ilatency,
        "v_lat": v_lat,
        "a_lat": a_lat,
        "iv_lat": iv_lat,
        "ia_lat": ia_lat,
        "video_latency_ms": video_ms,
        "audio_latency_ms": audio_ms,
        "interlaced_video_latency_ms": ivideo_ms,
        "hdmi_video_hdr": hdmi_video_hdr,
        "hdmi_vics": hdmi_vics,
        "hdmi_3d_bytes": hdmi_3d_bytes,
    }


def _dv_interfaces(payload):
    version = payload[0] >> 5
    if version == 0 and len(payload) == 17:
        return {"TV-led"}
    if version == 1 and len(payload) in (7, 10):
        return {"TV-led", "LLDV"} if payload[3] & 1 else {"TV-led"}
    if version == 2 and len(payload) >= 7:
        return {"TV-led", "LLDV"} if payload[2] & 2 else {"LLDV"}
    return set()


def parse_sink_edid(raw):
    """Parse complete capabilities, timings, color spaces, bit depths, and latency from a sink EDID."""
    edid = normalize_edid(bytes(raw))
    b0 = edid[:128]
    digital = bool(b0[20] & 0x80)
    edid_14 = b0[18] == 1 and b0[19] >= 4

    model = "未知"
    b0_dtds = []
    b0_other_descs = []
    for pos in range(54, 126, 18):
        desc = b0[pos:pos + 18]
        if desc[:2] != b"\x00\x00":
            parsed = _decode_dtd(desc)
            if parsed is not None:
                b0_dtds.append(parsed)
        else:
            if desc[:5] == bytes.fromhex("000000fc00"):
                model = desc[5:18].decode("ascii", "replace").strip("\x00\n ") or "未知"
            if desc[3] != 0x10 and any(desc[5:]):
                b0_other_descs.append(bytes(desc))

    resolutions = []
    seen_res = set()

    def add_res(width, height, refresh_hz, interlaced, vic=None, source="dtd"):
        key = (width, height, round(refresh_hz), bool(interlaced))
        if key not in seen_res:
            seen_res.add(key)
            resolutions.append({
                "width": width,
                "height": height,
                "refresh_hz": round(refresh_hz, 3),
                "interlaced": bool(interlaced),
                "vic": vic,
                "source": source,
            })

    for d in b0_dtds:
        add_res(d["width"], d["height"], d["refresh_hz"], d["interlaced"], source="dtd")

    for offset, mask, (w, h, hz, inter, _) in ESTABLISHED_TIMINGS:
        if b0[offset] & mask:
            add_res(w, h, hz, inter, source="established")

    for pos in range(38, 54, 2):
        b1, b2 = b0[pos], b0[pos + 1]
        if (b1, b2) in ((0x01, 0x01), (0x00, 0x00)):
            continue
        w = (b1 + 31) * 8
        aspect = b2 >> 6
        if aspect == 0:
            h = w if (b0[18] == 1 and b0[19] < 3) else (w * 10) // 16
        elif aspect == 1:
            h = (w * 3) // 4
        elif aspect == 2:
            h = (w * 4) // 5
        else:
            h = (w * 9) // 16
        hz = (b2 & 0x3F) + 60
        add_res(w, h, float(hz), False, source="standard")

    bit_depths = {8}
    if digital and edid_14:
        bpc_code = (b0[20] >> 4) & 7
        bpc_map = {1: 6, 2: 8, 3: 10, 4: 12, 5: 14, 6: 16}
        if bpc_code in bpc_map:
            bpc = bpc_map[bpc_code]
            if bpc >= 10:
                bit_depths.add(10)
            if bpc >= 12:
                bit_depths.add(12)
            if bpc > 12:
                bit_depths.add(bpc)

    y444 = False
    y422 = False
    if digital and edid_14:
        enc = (b0[24] >> 3) & 3
        if enc in (1, 3):
            y444 = True
        if enc in (2, 3):
            y422 = True

    has_cta = False
    has_audio = False
    cta_flags = 0
    cta_dtds = []
    svd_entries = []  # raw SVD bytes
    svd_vics = []
    y420_only_vics = []
    y420_mapped_vics = set()
    y420_all_vics = False
    hdmi14_info = None
    hf_info = None
    colorimetry_b3 = 0
    colorimetry_b4 = 0
    has_colorimetry = False
    hdr_static_block = None
    hdr10plus_blocks = []
    dv_block = None
    other_cta_blocks = []
    caps = set()

    for offset in range(128, len(edid), 128):
        cta = edid[offset:offset + 128]
        if cta[0] != 2 or cta[1] < 3 or cta[2] == 0:
            continue
        has_cta = True
        if offset == 128:
            cta_flags = cta[3]
        if cta[3] & 0x20:
            y444 = True
        if cta[3] & 0x10:
            y422 = True
        if cta[3] & 0x40:
            has_audio = True
        for raw_desc in _cta_descriptors(cta):
            parsed = _decode_dtd(raw_desc)
            if parsed is not None:
                cta_dtds.append(parsed)
                add_res(parsed["width"], parsed["height"], parsed["refresh_hz"], parsed["interlaced"], source="cta_dtd")
        for block in cta_blocks(cta):
            tag = block[0] >> 5
            if tag == 1:
                has_audio = True
                other_cta_blocks.append(bytes(block))
            elif tag == 2:
                for b in block[1:]:
                    if b in (0, 128, 254, 255):
                        continue
                    vic, _ = _decode_svd(b)
                    svd_entries.append(b)
                    svd_vics.append(vic)
                    if vic in CTA_VICS:
                        w, h, hz, inter, _ = CTA_VICS[vic]
                        add_res(w, h, hz, inter, vic=vic, source="svd")
            elif tag == 3 and len(block) >= 4:
                oui = block[1:4]
                if oui == HDMI14_OUI:
                    hdmi14_info = _parse_hdmi14_vsdb(block)
                    if hdmi14_info["dc_flags"] & 0x10:
                        bit_depths.add(10)
                    if hdmi14_info["dc_flags"] & 0x20:
                        bit_depths.update((10, 12))
                        caps.add("Deep Color 36")
                    if hdmi14_info["dc_flags"] & 0x40:
                        bit_depths.update((10, 12, 16))
                    for hvic in hdmi14_info["hdmi_vics"]:
                        cta_vic = HDMI_VIC_TO_CTA.get(hvic)
                        if cta_vic and cta_vic in CTA_VICS:
                            w, h, hz, inter, _ = CTA_VICS[cta_vic]
                            add_res(w, h, hz, inter, vic=cta_vic, source="hdmi_vic")
                elif oui == HF_OUI and len(block) >= 7:
                    hf_dc420 = block[7] if len(block) >= 8 else 0
                    if hf_dc420 & 1:
                        bit_depths.add(10)
                    if hf_dc420 & 2:
                        bit_depths.update((10, 12))
                    if hf_dc420 & 4:
                        bit_depths.update((10, 12, 16))
                    hf_info = {
                        "version": block[4],
                        "tmds_mhz": block[5] * 5 if block[5] else 0,
                        "flags": block[6],
                        "scdc_present": bool(block[6] & 0x80),
                        "extra": bytes(block[7:]),
                        "raw": bytes(block),
                    }
                elif oui == HDR10PLUS_OUI:
                    caps.add("HDR10+")
                    hdr10plus_blocks.append(bytes(block))
                else:
                    other_cta_blocks.append(bytes(block))
            elif tag == 4:
                other_cta_blocks.append(bytes(block))
            elif tag == 7 and len(block) >= 2:
                ext_tag = block[1]
                if ext_tag == 0x78:
                    continue  # HF-EEODB, never carried into 2-block upstream EDID
                elif ext_tag == 0x05 and len(block) >= 4:
                    has_colorimetry = True
                    colorimetry_b3 |= block[2]
                    colorimetry_b4 |= block[3]
                    if block[2] & 0xE0:
                        caps.add("BT.2020")
                    if block[2] & 0x40:
                        caps.add("BT.2020 YCC")
                    if block[2] & 0x80:
                        caps.add("BT.2020 RGB")
                elif ext_tag == 0x06 and len(block) >= 4:
                    hdr_static_block = bytes(block)
                    if block[2] & 4:
                        caps.add("PQ")
                    if block[2] & 8:
                        caps.add("HLG")
                elif ext_tag == 0x07:
                    keep = bytearray()
                    for entry in dynamic_entries(block):
                        if entry[1:3] == b"\x04\x00":
                            caps.add("HDR10+")
                            hdr10plus_blocks.append(bytes([0xE1 + len(entry), 7]) + entry)
                        else:
                            keep.extend(entry)
                    if keep:
                        other_cta_blocks.append(bytes([0xE1 + len(keep), 7]) + bytes(keep))
                elif ext_tag == 0x01 and len(block) >= 5:
                    oui = block[2:5]
                    if oui == DOLBY[1:]:
                        dv_block = bytes(block)
                        caps.add("DV")
                        ifaces = _dv_interfaces(block[5:])
                        caps.update(ifaces)
                        if ifaces and (block[5] & 1):
                            caps.add("DV 422 12-bit")
                            bit_depths.update((10, 12))
                    elif oui == HDR10PLUS_OUI:
                        caps.add("HDR10+")
                        hdr10plus_blocks.append(bytes(block))
                    else:
                        other_cta_blocks.append(bytes(block))
                elif ext_tag == 0x0E:
                    for b in block[2:]:
                        if b and b not in y420_only_vics:
                            y420_only_vics.append(b)
                            if b in CTA_VICS:
                                w, h, hz, inter, _ = CTA_VICS[b]
                                add_res(w, h, hz, inter, vic=b, source="y420vdb")
                elif ext_tag == 0x0F:
                    if len(block) == 2:
                        y420_all_vics = True
                    else:
                        for byte_idx, byte_val in enumerate(block[2:]):
                            for bit_idx in range(8):
                                if byte_val & (1 << bit_idx):
                                    idx = byte_idx * 8 + bit_idx
                                    if idx < len(svd_vics):
                                        y420_mapped_vics.add(svd_vics[idx])
                else:
                    other_cta_blocks.append(bytes(block))
            else:
                other_cta_blocks.append(bytes(block))

    if y420_all_vics:
        y420_mapped_vics.update(svd_vics)
    y420_vics = list(dict.fromkeys(y420_only_vics + [v for v in svd_vics if v in y420_mapped_vics]))

    all_dtds = b0_dtds + cta_dtds
    max_dtd_pclk = max((d["pclk_mhz"] for d in all_dtds), default=0.0)
    max_svd_pclk = max((CTA_VICS[v][4] for v in svd_vics if v in CTA_VICS), default=0.0)
    max_mode_pclk = max(max_dtd_pclk, max_svd_pclk)

    vsdb_tmds = hdmi14_info["tmds_mhz"] if hdmi14_info else 0
    hf_tmds = hf_info["tmds_mhz"] if hf_info else 0
    max_tmds = max(vsdb_tmds, hf_tmds)
    if max_tmds == 0:
        max_tmds = max(165, int(math.ceil(max_mode_pclk / 5.0) * 5)) if max_mode_pclk > 165 else 165

    hdmi_vics = hdmi14_info["hdmi_vics"] if hdmi14_info else []
    all_vics = list(dict.fromkeys(
        svd_vics + [HDMI_VIC_TO_CTA[v] for v in hdmi_vics if v in HDMI_VIC_TO_CTA] + y420_only_vics
    ))

    supports_4k = (
        any(v in UHD_3840_VICS for v in all_vics)
        or any(v in (1, 2, 3) for v in hdmi_vics)
        or any(d["width"] == 3840 and d["height"] == 2160 for d in all_dtds)
    )
    supports_4096 = (
        any(v in DCI_4096_VICS for v in all_vics)
        or 4 in hdmi_vics
        or any(d["width"] == 4096 and d["height"] == 2160 for d in all_dtds)
    )

    return {
        "model": model,
        "blocks": len(edid) // 128,
        "has_cta": has_cta,
        "has_audio": has_audio,
        "digital": digital,
        "color_spaces": {
            "rgb": True,
            "y444": y444,
            "y422": y422,
            "y420": bool(y420_vics),
        },
        "bit_depths": sorted(bit_depths),
        "max_bit_depth": max(bit_depths),
        "gamuts": {
            "bt709": True,
            "bt2020_ycc": bool(colorimetry_b3 & 0x40),
            "bt2020_rgb": bool(colorimetry_b3 & 0x80),
            "dci_p3": bool(colorimetry_b4 & 0x80),
        },
        "hdr": {
            "pq": "PQ" in caps,
            "hlg": "HLG" in caps,
            "hdr10plus": "HDR10+" in caps,
            "dv": "DV" in caps,
            "dv_tv_led": "TV-led" in caps,
            "dv_lldv": "LLDV" in caps,
            "dv_422_12bit": "DV 422 12-bit" in caps,
        },
        "max_tmds_clock_mhz": max_tmds,
        "vsdb_tmds_mhz": vsdb_tmds,
        "hf_tmds_mhz": hf_tmds,
        "scdc_present": bool(hf_info and hf_info["scdc_present"]),
        "resolutions": resolutions,
        "vics": all_vics,
        "svd_vics": svd_vics,
        "y420_vics": y420_vics,
        "hdmi_vics": hdmi_vics,
        "dtds": all_dtds,
        "video_latency_ms": hdmi14_info["video_latency_ms"] if hdmi14_info else None,
        "interlaced_video_latency_ms": hdmi14_info["interlaced_video_latency_ms"] if hdmi14_info else None,
        "audio_latency_ms": hdmi14_info["audio_latency_ms"] if hdmi14_info else None,
        "supports_4k": supports_4k,
        "supports_4096": supports_4096,
        "capabilities": caps,
        # Internal raw descriptors/blocks used by build_upstream_edid
        "_raw": {
            "edid": edid,
            "cta_flags": cta_flags,
            "b0_dtds": b0_dtds,
            "b0_other_descs": b0_other_descs,
            "cta_dtds": cta_dtds,
            "svd_entries": svd_entries,
            "y420_only_vics": y420_only_vics,
            "y420_mapped_vics": y420_mapped_vics,
            "hdmi14": hdmi14_info,
            "hf": hf_info,
            "has_colorimetry": has_colorimetry,
            "colorimetry_b3": colorimetry_b3,
            "colorimetry_b4": colorimetry_b4,
            "hdr_static_block": hdr_static_block,
            "hdr10plus_blocks": list(dict.fromkeys(hdr10plus_blocks)),
            "dv_block": dv_block,
            "other_cta_blocks": other_cta_blocks,
        },
    }


def _match_b0_vics(info):
    """Derive exact CTA VICs only from timings actually declared in Block 0 (for 128-byte EDIDs)."""
    matched = []
    seen = set()
    for res in info["resolutions"]:
        w, h, hz, inter = res["width"], res["height"], res["refresh_hz"], res["interlaced"]
        for vic, (vw, vh, vhz, vinter, _) in CTA_VICS.items():
            if w == vw and h == vh and inter == vinter and abs(hz - vhz) <= 0.6:
                if vic not in seen:
                    seen.add(vic)
                    matched.append(vic)
                break
    return matched


def _pack_hdmi14_vsdb(hdmi14, dc_flags, tmds_mhz, kept_hdmi_vics, total_video_ms):
    pa = hdmi14["pa"] if hdmi14 else b"\x10\x00"
    cnc = hdmi14["cnc"] if hdmi14 else 0
    hdmi_video_hdr = hdmi14["hdmi_video_hdr"] if hdmi14 else 0
    hdmi_3d_bytes = hdmi14["hdmi_3d_bytes"] if hdmi14 else b""

    payload = bytearray(b"\x03\x0c\x00")
    payload.extend(pa)
    payload.append(dc_flags)
    payload.append(max(0, min(68, int(math.ceil(tmds_mhz / 5.0)))) if tmds_mhz else 0)

    flags8 = cnc
    inject_lat = total_video_ms is not None
    keep_sink_lat = (not inject_lat) and bool(hdmi14 and hdmi14["has_latency"] and hdmi14["v_lat"] is not None)
    keep_sink_ilat = keep_sink_lat and bool(hdmi14 and hdmi14["has_ilatency"] and hdmi14["iv_lat"] is not None)

    if inject_lat:
        flags8 |= 0x80
    elif keep_sink_lat:
        flags8 |= 0x80
        if keep_sink_ilat:
            flags8 |= 0x40

    has_video_extra = bool(kept_hdmi_vics or (hdmi_video_hdr & 0x80) or hdmi_3d_bytes)
    if has_video_extra:
        flags8 |= 0x20
    payload.append(flags8)

    if inject_lat:
        encoded_video = min(251, max(1, int(round(total_video_ms / 2.0)) + 1))
        payload.append(encoded_video)
        payload.append(1)  # 0 ms audio latency (audio splits at AVR / dual-HDMI player)
    elif keep_sink_lat:
        payload.append(hdmi14["v_lat"])
        payload.append(hdmi14["a_lat"])
        if keep_sink_ilat:
            payload.append(hdmi14["iv_lat"])
            payload.append(hdmi14["ia_lat"])

    if has_video_extra:
        max_3d = 31 - (len(payload) + 2 + len(kept_hdmi_vics))
        trimmed_3d = hdmi_3d_bytes if len(hdmi_3d_bytes) <= max_3d else b""
        out_hdr = hdmi_video_hdr if (trimmed_3d or not hdmi_3d_bytes) else (hdmi_video_hdr & 0x18)
        if kept_hdmi_vics or (out_hdr & 0x80) or trimmed_3d:
            payload.append(out_hdr)
            payload.append((len(kept_hdmi_vics) << 5) | len(trimmed_3d))
            payload.extend(kept_hdmi_vics)
            payload.extend(trimmed_3d)
        else:
            payload[7] &= ~0x20

    if len(payload) > 31:
        payload = payload[:31]
    return bytes([(3 << 5) | len(payload)]) + bytes(payload)


def _pack_hf_vsdb(hf_info, tmds_mhz, any_inj):
    rate_byte = max(69, min(255, int(math.ceil(tmds_mhz / 5.0))))
    if hf_info:
        flags = hf_info["flags"]
        if tmds_mhz > 340:
            flags |= 0x80  # SCDC_Present
        extra = hf_info["extra"]
        if any_inj and extra:
            extra = bytes([extra[0] | 0x03]) + extra[1:]
        payload = bytearray(HF_OUI) + bytes([hf_info["version"] or 1, rate_byte, flags]) + extra
    else:
        payload = bytearray(HF_OUI) + bytes([1, rate_byte, 0x80])
    if len(payload) > 31:
        payload = payload[:31]
    return bytes([(3 << 5) | len(payload)]) + bytes(payload)


def _trim_audio_block(block, max_len):
    """Trim SADs to fit CTA budget if a multi-block AVR EDID overflows 127 bytes."""
    if len(block) <= max_len:
        return block
    sad_count = (max_len - 1) // 3
    if sad_count <= 0:
        return b""
    sads = [block[i:i + 3] for i in range(1, len(block) - 2, 3)]
    # Prefer core bitstreams/LPCM (formats 1=LPCM, 2=AC3, 7=DTS, 10=DD+, 11=DTS-HD, 12=MLP/TrueHD)
    priority = {1: 0, 12: 1, 11: 2, 10: 3, 2: 4, 7: 5}
    sads.sort(key=lambda s: priority.get((s[0] >> 3) & 0xF, 9))
    kept = b"".join(sads[:sad_count])
    return bytes([(1 << 5) | len(kept)]) + kept


def build_upstream_edid(
    sink_edid: bytes,
    *,
    inject_dv: bool | str = False,
    inject_hdr10: bool = False,
    inject_hdr10plus: bool = False,
    bluray_1080p_hdr_compat: bool = False,
    video_latency_ms: int | None = None,
    dv_block: bytes | None = None,
    mapping_enabled: bool = True,
    lipsync_enabled: bool = True,
    vpp_low_latency_mode: str = "auto",
) -> bytes:
    """Build a 256-byte layered upstream EDID following sink geometry/timings and NAC HDR/latency policies."""
    info = parse_sink_edid(sink_edid)
    raw = info["_raw"]
    edid = raw["edid"]

    dv_mode = (
        "off" if (inject_dv is False or inject_dv == "off" or not inject_dv)
        else ("tvled" if inject_dv == "tvled" else "ll422")
    )
    any_inj = bool(dv_mode != "off" or inject_hdr10 or inject_hdr10plus)
    strip_4096 = bool(info["supports_4k"] and info["supports_4096"])
    compat_2160p24 = bool(bluray_1080p_hdr_compat and not info["supports_4k"] and any_inj)

    # --- Layer 1: Block 0 timings & descriptors ---
    b0 = bytearray(edid[:128])
    b0[126] = 1
    if any_inj and info["digital"]:
        b0[24] |= 0x18  # RGB 4:4:4 + YCbCr 4:4:4 + YCbCr 4:2:2
        if b0[18] == 1 and b0[19] >= 4:
            bpc = (b0[20] >> 4) & 7
            if bpc in (1, 2, 3):
                b0[20] = (b0[20] & ~0x70) | 0x40

    b0_dtds = list(raw["b0_dtds"])
    cta_dtds = list(raw["cta_dtds"])
    b0_other = list(raw["b0_other_descs"])

    if compat_2160p24:
        patched_other = []
        for desc in b0_other:
            if desc[:4] == b"\x00\x00\x00\xfd":
                d = bytearray(desc)
                if d[5] > 23:
                    d[5] = 23
                if 0 < d[9] < 30:
                    d[9] = 30
                patched_other.append(bytes(d))
            else:
                patched_other.append(desc)
        b0_other = patched_other

    # --- Layer 2: CTA SVD & HDMI_VIC filtering ---
    if info["has_cta"]:
        svd_entries = list(raw["svd_entries"])
    else:
        svd_entries = _match_b0_vics(info)

    if strip_4096:
        svd_entries = [b for b in svd_entries if _decode_svd(b)[0] not in DCI_4096_VICS]
        b0_dtds = [d for d in b0_dtds if not (d["width"] == 4096 and d["height"] == 2160)]
        cta_dtds = [d for d in cta_dtds if not (d["width"] == 4096 and d["height"] == 2160)]
        kept_hdmi_vics = [v for v in info["hdmi_vics"] if v != 4]
        y420_only = [v for v in raw["y420_only_vics"] if v not in DCI_4096_VICS]
        y420_mapped = {v for v in raw["y420_mapped_vics"] if v not in DCI_4096_VICS}
    else:
        kept_hdmi_vics = list(info["hdmi_vics"]) if info["supports_4k"] else []
        y420_only = list(raw["y420_only_vics"])
        y420_mapped = set(raw["y420_mapped_vics"])

    surviving_svd_vics = [_decode_svd(b)[0] for b in svd_entries]
    if compat_2160p24 and 93 not in surviving_svd_vics:
        svd_entries.append(93)
        surviving_svd_vics.append(93)

    if strip_4096:
        had_b0_4096_preferred = bool(raw["b0_dtds"] and raw["b0_dtds"][0]["width"] == 4096 and raw["b0_dtds"][0]["height"] == 2160)
        has_b0_3840_preferred = bool(b0_dtds and b0_dtds[0]["width"] == 3840 and b0_dtds[0]["height"] == 2160)
        if had_b0_4096_preferred and not has_b0_3840_preferred:
            idx_b0 = next((i for i, d in enumerate(b0_dtds) if d["width"] == 3840 and d["height"] == 2160), None)
            if idx_b0 is not None:
                b0_dtds.insert(0, b0_dtds.pop(idx_b0))
            else:
                idx_cta = next((i for i, d in enumerate(cta_dtds) if d["width"] == 3840 and d["height"] == 2160), None)
                if idx_cta is not None:
                    b0_dtds.insert(0, cta_dtds.pop(idx_cta))
                else:
                    promoted_vic = next(
                        (v for v in (97, 96, 95, 94, 93)
                         if v in surviving_svd_vics or (v in (95, 94, 93) and {95: 1, 94: 2, 93: 3}[v] in kept_hdmi_vics)),
                        93,
                    )
                    raw_dtd = STANDARD_3840_DTDS[promoted_vic]
                    b0_dtds.insert(0, _decode_dtd(raw_dtd))

    # Pack Block 0 descriptor slots (4 x 18 bytes): Preferred DTD first, then remaining DTDs + name/limits
    b0_slots = [d["raw"] for d in b0_dtds[:4]]
    for desc in b0_other:
        if len(b0_slots) < 4:
            b0_slots.append(desc)
        elif len(b0_dtds) > 2 and desc[:4] in (b"\x00\x00\x00\xfc", b"\x00\x00\x00\xfd"):
            # Keep monitor name / range limits in Block 0 and spill extra DTDs to CTA if room
            cta_dtds.insert(0, b0_dtds[len(b0_slots) - 1])
            b0_slots[-1] = desc
    while len(b0_slots) < 4 and cta_dtds:
        b0_slots.append(cta_dtds.pop(0)["raw"])
    dummy = b"\x00\x00\x00\x10" + b"\x00" * 14
    while len(b0_slots) < 4:
        b0_slots.append(dummy)
    b0[54:126] = b"".join(b0_slots[:4])
    b0[127] = -sum(b0[:127]) & 255

    # --- Layer 3: Y420 & TMDS / HF-VSDB policy ---
    has_4k50_60 = any(v in UHD_4K50_60_VICS for v in surviving_svd_vics) or any(v in UHD_4K50_60_VICS for v in y420_only)
    if not has_4k50_60:
        y420_only = []
        y420_mapped = set()

    max_svd_pclk = max((CTA_VICS[v][4] for v in surviving_svd_vics if v in CTA_VICS), default=0.0)
    max_hvic_pclk = max((CTA_VICS[HDMI_VIC_TO_CTA[v]][4] for v in kept_hdmi_vics if v in HDMI_VIC_TO_CTA), default=0.0)
    max_dtd_pclk = max((d["pclk_mhz"] for d in b0_dtds + cta_dtds), default=0.0)
    max_pclk = max(max_svd_pclk, max_hvic_pclk, max_dtd_pclk)

    has_4k50_60_non_y420 = any(v in HIGH_RATE_4K_VICS for v in surviving_svd_vics)
    needs_hf_vsdb = bool(
        has_4k50_60_non_y420
        or max_dtd_pclk > 340.0
        or (info["hf_tmds_mhz"] > 340 and has_4k50_60)
    )

    min_mode_tmds = int(math.ceil(max_pclk / 5.0) * 5) if max_pclk > 0 else 165
    if any_inj:
        req_inj = 300 if max_pclk > 165.0 else 225
        vsdb_tmds = min(340, max(req_inj, min(min_mode_tmds, 340), min(info["vsdb_tmds_mhz"], 340)))
    else:
        if info["vsdb_tmds_mhz"] > 0:
            vsdb_tmds = min(340, max(min(min_mode_tmds, 340), min(info["vsdb_tmds_mhz"], 340)))
        else:
            vsdb_tmds = min(340, max(165, min(min_mode_tmds, 340)))

    if needs_hf_vsdb:
        if info["hf_tmds_mhz"] > 0:
            hf_tmds = max(info["hf_tmds_mhz"], 600 if max_pclk > 340.0 else 340)
        else:
            hf_tmds = 600 if max_pclk > 340.0 else 340
    else:
        hf_tmds = 0

    # --- Layer 4: Color, Deep Color, HDR, DV, and Latency ---
    cta_flags = raw["cta_flags"] & 0xC0  # Basic Audio + Underscan
    if any_inj:
        cta_flags |= 0x30  # YCbCr 4:4:4 + YCbCr 4:2:2
    else:
        if info["color_spaces"]["y444"]:
            cta_flags |= 0x20
        if info["color_spaces"]["y422"]:
            cta_flags |= 0x10
    if info["has_audio"]:
        cta_flags |= 0x40
    cta_flags |= (raw["cta_flags"] & 0x0F) if info["has_cta"] else 0

    sink_dc = raw["hdmi14"]["dc_flags"] if raw["hdmi14"] else 0
    out_dc = (sink_dc | 0x30) if any_inj else sink_dc

    if video_latency_ms is not None:
        total_video_ms = max(0, int(video_latency_ms))
    elif lipsync_enabled:
        sink_video_ms = info["video_latency_ms"] if info["video_latency_ms"] is not None else 0
        nac_base = (15 if vpp_low_latency_mode == "force" else 175) if (mapping_enabled and any_inj) else 60
        total_video_ms = nac_base + sink_video_ms
    else:
        total_video_ms = None

    # Build CTA Data Blocks
    core_blocks = []
    if svd_entries:
        # Split SVD into chunks of max 31 bytes if needed
        for idx in range(0, len(svd_entries), 31):
            chunk = bytes(svd_entries[idx:idx + 31])
            core_blocks.append(bytes([(2 << 5) | len(chunk)]) + chunk)

    audio_blocks = [b for b in raw["other_cta_blocks"] if b[0] >> 5 == 1]
    speaker_blocks = [b for b in raw["other_cta_blocks"] if b[0] >> 5 == 4]
    misc_blocks = [b for b in raw["other_cta_blocks"] if b[0] >> 5 not in (1, 4)]

    vsdb_block = _pack_hdmi14_vsdb(raw["hdmi14"], out_dc, vsdb_tmds, kept_hdmi_vics, total_video_ms)
    core_blocks.append(vsdb_block)

    if needs_hf_vsdb and hf_tmds > 340:
        core_blocks.append(_pack_hf_vsdb(raw["hf"], hf_tmds, any_inj))

    # Colorimetry Data Block (0x05)
    if any_inj:
        b3 = raw["colorimetry_b3"] | 0xC0  # BT.2020 YCC + BT.2020 RGB
        b4 = raw["colorimetry_b4"]
        core_blocks.append(bytes([0xE3, 0x05, b3, b4]))
    elif raw["has_colorimetry"]:
        core_blocks.append(bytes([0xE3, 0x05, raw["colorimetry_b3"], raw["colorimetry_b4"]]))

    # HDR Static Metadata (0x06)
    need_pq = bool(inject_hdr10 or inject_hdr10plus or info["hdr"]["pq"])
    if need_pq or raw["hdr_static_block"] is not None:
        base_hdr = bytearray(raw["hdr_static_block"] or b"\xe3\x06\x00\x01")
        if len(base_hdr) < 4:
            base_hdr.extend(b"\x01" * (4 - len(base_hdr)))
        if inject_hdr10 or inject_hdr10plus:
            base_hdr[2] |= 0x04
            base_hdr[3] |= 0x01
        base_hdr[0] = 0xE0 | (len(base_hdr) - 1)
        core_blocks.append(bytes(base_hdr))

    # HDR10+ (0x90848B / Dynamic HDR 0x0004)
    if inject_hdr10plus:
        plus_list = raw["hdr10plus_blocks"] or [bytes.fromhex("e5 01 8b 84 90 01")]
        core_blocks.extend(plus_list)
    elif raw["hdr10plus_blocks"]:
        core_blocks.extend(raw["hdr10plus_blocks"])

    # Dolby Vision VSVDB (0x00D046)
    if dv_mode != "off":
        if dv_block:
            core_blocks.append(bytes(dv_block))
        elif dv_mode == "tvled":
            core_blocks.append(manual_tvled_dolby_block(edid))
        else:
            core_blocks.append(manual_dolby_block(edid))
    elif raw["dv_block"] is not None:
        core_blocks.append(raw["dv_block"])

    # YCbCr 4:2:0 blocks (only when 4K50/60 VICs exist)
    if has_4k50_60:
        if y420_only:
            chunk = bytes(y420_only[:30])
            core_blocks.append(bytes([0xE0 | (1 + len(chunk)), 0x0E]) + chunk)
        if y420_mapped:
            bitmap_len = (len(surviving_svd_vics) + 7) // 8
            bitmap = bytearray(bitmap_len)
            for idx, vic in enumerate(surviving_svd_vics):
                if vic in y420_mapped:
                    bitmap[idx // 8] |= 1 << (idx % 8)
            if any(bitmap):
                core_blocks.append(bytes([0xE0 | (1 + len(bitmap)), 0x0F]) + bytes(bitmap))

    # Budget CTA Block 1 within 123 bytes (4..127)
    def pack_records(extra_blocks, dtds_bytes):
        rec = bytearray()
        # Keep Audio/Speaker near VDB/VSDB for standard CTA ordering
        inserted_audio = False
        for blk in core_blocks:
            rec.extend(blk)
            if not inserted_audio and (blk[0] >> 5) == 2:
                for ab in extra_blocks:
                    if (ab[0] >> 5) in (1, 4):
                        rec.extend(ab)
                inserted_audio = True
        if not inserted_audio:
            for ab in extra_blocks:
                if (ab[0] >> 5) in (1, 4):
                    rec.extend(ab)
        for mb in extra_blocks:
            if (mb[0] >> 5) not in (1, 4):
                rec.extend(mb)
        return bytes(rec), dtds_bytes

    extra_all = audio_blocks + speaker_blocks + misc_blocks
    cta_dtd_bytes = b"".join(d["raw"] for d in cta_dtds)
    records, tail_dtds = pack_records(extra_all, cta_dtd_bytes)

    if 4 + len(records) + len(tail_dtds) > 127:
        # 1. Trim excess CTA DTDs (Block 0 already carries up to 4 DTDs)
        while tail_dtds and 4 + len(records) + len(tail_dtds) > 127:
            tail_dtds = tail_dtds[:-18]
    if 4 + len(records) + len(tail_dtds) > 127:
        # 2. Drop non-audio/non-speaker optional CTA blocks (e.g. FreeSync, VFPDB, VCDB)
        records, tail_dtds = pack_records(audio_blocks + speaker_blocks, tail_dtds)
    if 4 + len(records) + len(tail_dtds) > 127:
        # 3. Trim oversized Audio SAD lists from multi-block AVR EDIDs
        other_len = sum(len(b) for b in core_blocks) + sum(len(b) for b in speaker_blocks)
        budget = 123 - other_len
        trimmed_audio = []
        if audio_blocks and budget >= 4:
            blk = _trim_audio_block(audio_blocks[0], budget)
            if blk:
                trimmed_audio.append(blk)
        records, tail_dtds = pack_records(trimmed_audio + speaker_blocks, tail_dtds)
    if 4 + len(records) + len(tail_dtds) > 127:
        records, tail_dtds = pack_records([], b"")
    if 4 + len(records) + len(tail_dtds) > 127 and svd_entries:
        # 4. Last-resort SVD priority trim for huge 384/512-byte AVR/micro-projector EDIDs:
        # keep all standard 16:9 4K/1080p/720p (24/25/30/50/60Hz) VICs first.
        keep_priority = {97, 96, 95, 94, 93, 16, 31, 32, 33, 34, 4, 19, 63, 64, 1, 2, 17}
        non_svd = [b for b in core_blocks if (b[0] >> 5) != 2]
        svd_budget = 123 - sum(len(b) for b in non_svd) - 1
        if svd_budget >= 1:
            pri_svds = [b for b in svd_entries if _decode_svd(b)[0] in keep_priority]
            rest_svds = [b for b in svd_entries if _decode_svd(b)[0] not in keep_priority]
            trimmed_svds = (pri_svds + rest_svds)[:min(31, svd_budget)]
            core_blocks = ([bytes([(2 << 5) | len(trimmed_svds)]) + bytes(trimmed_svds)] if trimmed_svds else []) + non_svd
            records, tail_dtds = pack_records([], b"")
    if 4 + len(records) + len(tail_dtds) > 127:
        raise ValueError("输入口 EDID 没有容纳所选数据块的空间")

    cta = bytearray(128)
    cta[0] = 0x02
    cta[1] = 0x03
    cta[2] = 4 + len(records)
    cta[3] = cta_flags
    cta[4:127] = (records + tail_dtds).ljust(123, b"\x00")
    cta[127] = -sum(cta[:127]) & 255
    return checked(bytes(b0) + bytes(cta))


def dolby_payload(edid):
    """The caller supplies a complete, checksum-validated EDID (sink or RX)."""
    found = None
    for offset in range(128, len(edid), 128):
        cta = edid[offset:offset+128]
        if cta[0] != 2 or cta[1] < 3 or cta[2] == 0:
            continue
        for block in cta_blocks(cta):
            if block[0] >> 5 != 7 or block[1:5] != DOLBY:
                continue
            data = bytes(block[5:])
            if found is not None or not data:
                raise ValueError("Dolby 能力块无效")
            version = data[0] >> 5
            if not ((version == 0 and len(data) == 17) or
                    (version == 1 and len(data) in (7, 10)) or
                    (version == 2 and len(data) >= 7)):
                raise ValueError("Dolby 能力块版本待识别")
            found = data
    return found


def supports_ll422(data):
    if not data or not data[0] & 1:
        return False
    version = data[0] >> 5
    return version == 2 or (version == 1 and bool(data[3] & 1))


def manual_capability(sink, upstream):
    def only_ll422(data):
        return (supports_ll422(data) and data[0] >> 5 == 2
                and data[2] & 3 == 0 and not (data[3] | data[4]) & 1)

    display, port = dolby_payload(sink), dolby_payload(upstream)
    if only_ll422(display) and only_ll422(port) and port[2] >> 3 == MANUAL_MAX_PQ_FIELD:
        return "native"
    return "available"


def manual_dolby_block(sink):
    display = dolby_payload(sink)
    # V2 can advertise LL alone. Retain the sink's black level and primaries
    # when available; raise its advertised peak only for manual injection.
    data = bytearray(display if display and display[0] >> 5 == 2 else LAB_TARGET)
    data[0] |= 1   # YUV 4:2:2 12-bit
    data[2] = (MANUAL_MAX_PQ_FIELD << 3) | (data[2] & 0x04)  # Low Latency only
    data[3] &= ~1  # Together these two bits advertise deep-color RGB/YUV444.
    data[4] &= ~1
    return bytes([0xe0 | (len(DOLBY) + len(data))]) + DOLBY + data


def manual_tvled_dolby_block(sink):
    display = dolby_payload(sink)
    # 12-byte Dolby V2 VSVDB declaring Standard (TV-Led 8-bit RGB tunnel with
    # full embedded RPU) + Low-Latency 12-bit 4:2:2, DM v4.x, and ~9434 cd/m²
    # Target Max PQ so upstream sources send unclipped native RPU metadata.
    base = display if (display and display[0] >> 5 == 2 and len(display) >= 7) else LAB_TARGET
    data = bytearray(base[:7])
    data[0] = (2 << 5) | (2 << 2) | 0x01  # V2 + DM v4.x + YUV422 12-bit
    data[1] = (12 << 1) | (data[1] & 0x01 if display else 0x01)
    data[2] = (MANUAL_MAX_PQ_FIELD << 3) | (data[2] & 0x04) | 0x02  # Standard + Low-Latency
    data[3] &= ~1
    data[4] &= ~1
    return bytes([0xe0 | (len(DOLBY) + len(data))]) + DOLBY + data


def test_profile(original, mode="422", manual_block=None):
    if mode not in ("422", "ll422", "tvled") or (mode in ("ll422", "tvled") and manual_block is None):
        raise ValueError("未知的 DV 测试档")
    cta = bytearray(checked(original)[128:])
    records = bytearray()
    found = False
    for block in cta_blocks(cta):
        if block[0] >> 5 == 7 and block[1:5] == DOLBY:
            if found:
                raise ValueError("输入口存在重复的 Dolby 数据块")
            found = True
            payload = block[5:]
            records.extend(manual_block if mode in ("ll422", "tvled") else dolby_block(payload))
        else:
            records.extend(block)
    if not found:
        records.extend(manual_block if mode in ("ll422", "tvled") else dolby_block(LAB_TARGET))
    cta[3] |= 0x10
    return replace_records(original, cta, records)


def replace_records(original, cta, records):
    # Keep complete 18-byte timing/monitor descriptors, including their zero tails.
    end = pos = cta[2]
    while pos + 18 <= 127 and any(cta[pos:pos + 18]):
        pos += 18
    if any(cta[pos:127]):
        raise ValueError("输入口 CTA 时序区无法无损移动")
    descriptors = cta[end:pos]
    offset = 4 + len(records)
    if offset + len(descriptors) > 127:
        raise ValueError("输入口 EDID 没有容纳所选数据块的空间")
    cta[2] = offset
    cta[4:127] = (records + descriptors).ljust(123, b"\0")
    cta[127] = -sum(cta[:127]) & 255
    return checked(original[:128] + bytes(cta))


def plus_vendor(block):
    return (block[0] >> 5 == 3 and block[1:4] == HDR10PLUS_OUI or
            block[0] >> 5 == 7 and block[1:5] == b"\x01" + HDR10PLUS_OUI)


def dynamic_entries(block):
    pos = 2
    while pos < len(block):
        end = pos + 1 + block[pos]
        if block[pos] < 2 or end > len(block):
            raise ValueError("CTA 动态 HDR 能力块截断")
        yield bytes(block[pos:end])
        pos = end


def hdr_declarations(sink):
    """Extract PQ/static Type 1 and HDR10+ transports from the display."""
    sink = normalize_edid(sink)
    static = ""
    plus = []
    for offset in range(128, len(sink), 128):
        cta = sink[offset:offset+128]
        if cta[0] != 2 or cta[1] < 3 or not cta[2]:
            continue
        for block in cta_blocks(cta):
            if block[0] >> 5 == 7 and block[1:2] == b"\x06":
                if len(block) < 4:
                    raise ValueError("显示设备静态 HDR 能力块截断")
                if block[2] & 4:
                    static = bytes([block[3] & 1]).hex() + block[4:].hex()
            elif plus_vendor(block):
                plus.append(block.hex())
            elif block[0] >> 5 == 7 and block[1:2] == b"\x07":
                for entry in dynamic_entries(block):
                    if entry[1:3] == b"\x04\x00":
                        plus.append((bytes([0xe1 + len(entry), 7]) + entry).hex())
    return {
        "static": static,
        "plus": list(dict.fromkeys(plus)),
    }


def follow_hdr(original, native, hdr10, hdr10plus):
    cta = bytearray(checked(original)[128:])
    blocks = []
    plus = [bytes.fromhex(v) for v in native.get("plus", ())]
    if hdr10plus and not plus:
        plus.append(bytes.fromhex("e5 01 8b 84 90 01"))
    pq = bool(native.get("static") or hdr10 or plus)
    metadata = bytes.fromhex(native.get("static", "")) or b"\x01"
    static_seen = False
    for block in cta_blocks(cta):
        if plus_vendor(block):
            continue
        if block[0] >> 5 == 7 and block[1:2] == b"\x07":
            keep = b"".join(e for e in dynamic_entries(block) if e[1:3] != b"\x04\x00")
            if not keep:
                continue
            block = bytes([0xe1 + len(keep), 7]) + keep
        if block[0] >> 5 == 7 and block[1:2] == b"\x06":
            if static_seen or len(block) < 4:
                raise ValueError("输入口静态 HDR 能力块无效")
            static_seen = True
            flags = block[2] & ~4
            if pq:
                payload = bytes([6, flags | 4, (block[3] & ~1) | metadata[0]]) + metadata[1:]
                block = bytes([0xe0 + len(payload)]) + payload
            elif block[2] & 4:
                # Retain metadata shared with any remaining HDR transfer functions.
                block = (bytes([block[0], 6, flags]) + block[3:] if flags & ~1
                         else bytes([0xe3, 6, flags, block[3] & ~1]))
        blocks.append(bytes(block))
    if pq and not static_seen:
        blocks.append(bytes([0xe2 + len(metadata), 6, 4]) + metadata)
    if (hdr10 or hdr10plus) and not native.get("static"):
        for i, block in enumerate(blocks):
            if block[0] >> 5 == 7 and block[1:2] == b"\x05":
                if len(block) < 4:
                    raise ValueError("输入口色域能力块截断")
                blocks[i] = block[:2] + bytes([block[2] | 0x40]) + block[3:]
                break
        else:
            blocks.append(bytes([0xe3, 0x05, 0x40, 0x00]))
    for block in plus:
        if block[1:2] == b"\x07" and block[0] >> 5 == 7:
            for i, other in enumerate(blocks):
                if other[0] >> 5 == 7 and other[1:2] == b"\x07" and len(other)+len(block)-2 <= 32:
                    blocks[i] = bytes([other[0]+len(block)-2]) + other[1:] + block[2:]
                    break
            else:
                blocks.append(block)
        else:
            blocks.append(block)
    if blocks == list(cta_blocks(cta)):
        return original
    return replace_records(original, cta, b"".join(blocks))


def hdr_profile(original, plus):
    cta = bytearray(checked(original)[128:])
    blocks = list(cta_blocks(cta))
    for tag, mask, second in ((6, 4, 1), (5, 0x40, 0)):
        found = [i for i, b in enumerate(blocks) if b[0] >> 5 == 7 and b[1:2] == bytes([tag])]
        if len(found) > 1:
            raise ValueError("输入口 CTA 能力块重复")
        if found:
            i = found[0]
            block = bytearray(blocks[i])
            if len(block) < 4:
                raise ValueError("输入口 CTA 能力块截断")
            block[2] |= mask
            block[3] |= second
            blocks[i] = block
        else:
            blocks.append(bytes((0xe3, tag, mask, second)))
    if plus and not any((b[0] >> 5 == 3 and b[1:4] == HDR10PLUS_OUI) or
                        (b[0] >> 5 == 7 and b[1:5] == b"\x01" + HDR10PLUS_OUI) for b in blocks):
        blocks.append(bytes.fromhex("e5 01 8b 84 90 01"))
    if blocks == list(cta_blocks(cta)):
        return original
    return replace_records(original, cta, b"".join(blocks))


def dolby_block(payload):
    data = bytearray(payload if len(payload) >= 7 and payload[0] >> 5 == 2 else LAB_TARGET)
    data[0] |= 1                      # YUV422 12 bit
    data[2] |= 2                      # Standard + LL
    return bytes([0xe0 | (len(DOLBY) + len(data))]) + DOLBY + data


def selector():
    match = re.search(r"0x([0-9a-fA-F]+)\s*$", (RX/"edid_select").read_text())
    if not match or Path("/sys/module/aml_media/parameters/port_map").read_text().strip() != "0":
        raise ValueError("无法确认 Cube 的 HDMI IN 端口")
    value = int(match[1], 16)
    if value & 15 not in (0, 1, 2, 4):
        raise ValueError("未知的输入口 EDID 档位")
    return value


def select(value):
    (RX/"edid_select").write_text(f"{value:x}")
    with open("/dev/hdmirx0", "rb", buffering=0) as device:
        fcntl.ioctl(device, 0x40014813, b"\x01")  # HDMI_IOC_EDID_UPDATE_WITH_PORT
    time.sleep(3)
    if selector() != value:
        raise ValueError("输入口 EDID 档位未生效")


def snapshot():
    for _ in range(3):
        with open("/dev/kmsg", "rb", buffering=0,
                  opener=lambda p, f: os.open(p, f | os.O_NONBLOCK)) as log:
            log.seek(0, 2)
            (RX/"debug").write_text("edid")
            records = []
            for _ in range(512):
                try:
                    records.append(os.read(log.fileno(), 16384).partition(b";")[2])
                except BlockingIOError:
                    break
        body = b"".join(records).rpartition(b"Port-A")[2].partition(b"Port-B")[0]
        parts = re.findall(rb"(?<![0-9a-f])[0-9a-f]{128}(?![0-9a-f])", body)
        try:
            return checked(bytes.fromhex(b"".join(parts).decode()))
        except ValueError:
            time.sleep(0.05)
    raise ValueError("无法核实 HDMI IN 的 EDID 回读")


def load_banks(profiles):
    payload = b"\x01" + b"".join(checked(profile) for profile in profiles)
    if len(payload) != 513:
        raise ValueError("缺少输入口 EDID 档位")
    with (RX/"edid_with_port").open("wb", buffering=0) as port:
        if port.write(payload) != len(payload):
            raise OSError("输入口 EDID 写入不完整")


def read_state():
    try:
        return json.loads(JOURNAL.read_text())
    except FileNotFoundError:
        return None


def test_state():
    state = read_state()
    phase = state["phase"] if state else "off"
    profile = state.get("profile", "422") if phase == "on" else None
    if profile == "off":
        return {"phase": "off", "profile": None}
    if profile in ("ll422", "tvled") and not current_manual_profile(state):
        profile = f"legacy-{profile}"
    eff_profile = "ll422" if (profile == "tvled" and DVFIX_OVERRIDE.is_file()) else profile
    result = {"phase": phase, "profile": profile, "effectiveProfile": eff_profile, "dvfixActive": bool(profile == "tvled" and DVFIX_OVERRIDE.is_file())}
    if state and state.get("rollback_failed"):
        result["rollbackFailed"] = True
        result["rollbackError"] = state.get("rollback_error", "")
    return result


def status():
    return test_state()["phase"]


def current_manual_profile(state):
    if state.get("phase") != "on" or state.get("max_pq_field") != MANUAL_MAX_PQ_FIELD:
        return False
    prof = state.get("profile")
    if prof == "ll422":
        return bool(state.get("ll422_only"))
    if prof == "tvled":
        return bool(state.get("tvled_v2"))
    return False


def save(state):
    with tempfile.NamedTemporaryFile(mode="w", dir=JOURNAL.parent, delete=False) as tmp:
        try:
            json.dump(state, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp.name, JOURNAL)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def install(profiles, initial):
    load_banks(profiles)
    selection = initial & 15
    # End on the original selection, or restore automatic selection explicitly.
    order = (1, 0) if selection == 0 else (0, 1)
    for bank in order:
        select((initial & ~15) | bank)
        if snapshot() != profiles[bank]:
            raise ValueError("HDMI IN 的 EDID 与写入内容不一致")
    if selection not in (0, 1):
        select(initial)
        if snapshot() not in profiles:
            raise ValueError("自动档 EDID 回读不一致")


def restore(state):
    initial = state["selector"]
    state["phase"] = "recover"
    save(state)
    if "banks" in state:
        install([bytes.fromhex(s) for s in state["banks"]], initial)
    elif selector() != initial:
        select(initial)
    JOURNAL.unlink()


def set_profile(mode, read_sink=None):
    if mode not in ("off", "422", "ll422", "tvled"):
        raise ValueError("未知的 DV 测试档")
    if mode != "tvled":
        DVFIX_OVERRIDE.unlink(missing_ok=True)
    update_override("dv", mode, read_sink)


def set_hdr(kind, enabled, read_sink):
    if kind not in HDR_FLAGS or type(enabled) is not bool:
        raise ValueError("无效的 HDR 注入选项")
    update_override(kind, enabled, read_sink)


def effective_banks(originals, state):
    mode = state["profile"]
    dvfix_ll = (mode == "tvled" and DVFIX_OVERRIDE.is_file())
    eff_mode = "ll422" if dvfix_ll else mode
    if "sink_edid" in state:
        sink = bytes.fromhex(state["sink_edid"])
        inject_dv = eff_mode if eff_mode != "off" else False
        inject_hdr10 = bool(state.get("hdr10"))
        inject_hdr10plus = bool(state.get("hdr10plus"))
        compat = bool(state.get("bluray_1080p_hdr_compat"))
        lipsync = state.get("cec_lipsync", True)
        vpp_mode = state.get("vpp_low_latency_mode", "auto")
        if dvfix_ll:
            block = manual_dolby_block(sink)
        else:
            block = bytes.fromhex(state.get("dv_block", "")) or None
        if eff_mode == "422" and not block:
            payload = dolby_payload(originals[0]) or LAB_TARGET
            block = dolby_block(payload)
        upstream = build_upstream_edid(
            sink,
            inject_dv=inject_dv,
            inject_hdr10=inject_hdr10,
            inject_hdr10plus=inject_hdr10plus,
            bluray_1080p_hdr_compat=compat,
            dv_block=block,
            lipsync_enabled=bool(lipsync),
            vpp_low_latency_mode=vpp_mode,
        )
        return [upstream for _ in originals]
    profiles = originals
    if eff_mode != "off":
        block = manual_dolby_block(originals[0]) if dvfix_ll else bytes.fromhex(state.get("dv_block", ""))
        profiles = [test_profile(data, eff_mode, block or None) for data in profiles]
    if "native_hdr" in state:
        profiles = [follow_hdr(data, state["native_hdr"], state.get("hdr10"),
                               state.get("hdr10plus")) for data in profiles]
    elif state.get("hdr10") or state.get("hdr10plus"):
        profiles = [hdr_profile(data, state.get("hdr10plus")) for data in profiles]
    return profiles


def _runtime_flags():
    compat = False
    lipsync = True
    vpp_mode = "auto"
    try:
        import backend
        if hasattr(backend, "bluray_1080p_hdr_compat_enabled"):
            compat = bool(backend.bluray_1080p_hdr_compat_enabled())
        if hasattr(backend, "cec_lipsync_enabled"):
            lipsync = bool(backend.cec_lipsync_enabled())
        if hasattr(backend, "vpp_low_latency_mode"):
            mode = backend.vpp_low_latency_mode()
            if mode in ("auto", "auto_allm", "force"):
                vpp_mode = mode
    except ImportError:
        pass
    return compat, lipsync, vpp_mode


def _screen_pref_path(sink: bytes) -> Path:
    return SCREEN_PREFS_DIR / f"{hashlib.sha256(sink).hexdigest()}.json"


def load_screen_prefs(sink: bytes):
    try:
        path = _screen_pref_path(sink)
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        profile = data.get("profile", "off")
        if profile not in ("off", "ll422", "tvled"):
            profile = "off"
        return {
            "profile": profile,
            "hdr10": bool(data.get("hdr10", False)),
            "hdr10plus": bool(data.get("hdr10plus", False)),
        }
    except (OSError, ValueError):
        return None


def save_screen_prefs(sink: bytes, state: dict) -> None:
    try:
        if not SCREEN_PREFS_DIR.parent.is_dir():
            return
        SCREEN_PREFS_DIR.mkdir(parents=True, exist_ok=True)
        path = _screen_pref_path(sink)
        payload = {
            "profile": state.get("profile", "off") if state.get("profile") in ("off", "ll422", "tvled") else "off",
            "hdr10": bool(state.get("hdr10", False)),
            "hdr10plus": bool(state.get("hdr10plus", False)),
        }
        with tempfile.NamedTemporaryFile(mode="w", dir=SCREEN_PREFS_DIR, delete=False, encoding="utf-8") as tmp:
            json.dump(payload, tmp, sort_keys=True)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    except OSError:
        pass


def update_override(
    kind,
    value,
    read_sink,
    *,
    bluray_1080p_hdr_compat=None,
    lipsync_enabled=None,
    vpp_low_latency_mode=None,
):
    previous = read_state()
    if previous and previous["phase"] != "on":
        if kind == "reset" or value == "off" or value is False:
            restore(previous)
            previous = None
        else:
            raise ValueError("请先恢复测试前 EDID")
    previous_mode = previous.get("profile", "422") if previous else "off"
    legacy = previous_mode not in ("422", "off", "ll422", "tvled") or (
        previous_mode in ("ll422", "tvled") and not current_manual_profile(previous))
    if legacy and not (kind == "reset" or (kind == "dv" and value == "off")):
        raise ValueError("请先恢复测试前 EDID")
    state = dict(previous or {}, profile=previous_mode)
    sink = read_sink() if read_sink else None
    sink_changed = False
    if sink is not None:
        sink = normalize_edid(sink)
        prev_sink_hex = previous.get("sink_edid") if previous else None
        sink_changed = (prev_sink_hex != sink.hex())
        state["sink_edid"] = sink.hex()
        state["native_hdr"] = hdr_declarations(sink)
        for flag, field in (("hdr10", "static"), ("hdr10plus", "plus")):
            if state["native_hdr"].get(field):
                if kind == flag and value is True:
                    raise ValueError("显示设备已支持")
                state.pop(flag, None)
    default_compat, default_lipsync, default_vpp_mode = _runtime_flags()
    if sink is not None or "sink_edid" in state:
        state["bluray_1080p_hdr_compat"] = default_compat if bluray_1080p_hdr_compat is None else bool(bluray_1080p_hdr_compat)
        state["cec_lipsync"] = default_lipsync if lipsync_enabled is None else bool(lipsync_enabled)
        state["vpp_low_latency_mode"] = default_vpp_mode if vpp_low_latency_mode is None else vpp_low_latency_mode
    if kind == "follow" and sink is not None and sink_changed:
        DVFIX_OVERRIDE.unlink(missing_ok=True)
        prefs = load_screen_prefs(sink)
        if prefs is not None:
            for flag, field in (("hdr10", "static"), ("hdr10plus", "plus")):
                if state["native_hdr"].get(field):
                    state.pop(flag, None)
                else:
                    state[flag] = bool(prefs.get(flag, False))
            want_prof = prefs.get("profile", "off")
            if want_prof == "tvled":
                state["profile"] = "tvled"
                state.pop("ll422_only", None)
                state.update(dv_block=manual_tvled_dolby_block(sink).hex(), tvled_v2=True,
                             max_pq_field=MANUAL_MAX_PQ_FIELD)
            elif want_prof == "ll422":
                try:
                    if manual_capability(sink, snapshot()) == "available":
                        state["profile"] = "ll422"
                        state.pop("tvled_v2", None)
                        state.update(dv_block=manual_dolby_block(sink).hex(), ll422_only=True,
                                     max_pq_field=MANUAL_MAX_PQ_FIELD)
                    else:
                        state["profile"] = "off"
                except (OSError, ValueError):
                    state["profile"] = "off"
            else:
                state["profile"] = "off"
        elif previous is not None and previous.get("sink_edid"):
            state.update(profile="off", hdr10=False, hdr10plus=False)
    if kind == "dv" and value in ("ll422", "tvled") and previous_mode != value:
        if sink is None:
            raise ValueError("等待识别显示设备和输入口 EDID")
        if previous_mode not in ("off", "ll422", "tvled"):
            raise ValueError("请先恢复测试前 EDID")
        if value == "ll422":
            if previous_mode == "off" and manual_capability(sink, snapshot()) == "native":
                raise ValueError("DV 已仅声明 LLDV 4:2:2 12-bit")
            state.pop("tvled_v2", None)
            state.update(dv_block=manual_dolby_block(sink).hex(), ll422_only=True,
                         max_pq_field=MANUAL_MAX_PQ_FIELD)
        else:
            DVFIX_OVERRIDE.unlink(missing_ok=True)
            state.pop("ll422_only", None)
            state.update(dv_block=manual_tvled_dolby_block(sink).hex(), tvled_v2=True,
                         max_pq_field=MANUAL_MAX_PQ_FIELD)
    if previous_mode == "ll422" and not state.get("dv_block") and not legacy:
        # Migrate an active journal written by the previous DV-only release.
        payload = dolby_payload(snapshot())
        if not payload:
            raise ValueError("请先恢复测试前 EDID")
        state["dv_block"] = (bytes([0xe0 | (4+len(payload))]) + DOLBY + payload).hex()
    if kind == "reset":
        DVFIX_OVERRIDE.unlink(missing_ok=True)
        state.update(profile="off", hdr10=False, hdr10plus=False)
    elif kind != "follow":
        state["profile" if kind == "dv" else kind] = value
    state.pop("vivid", None)
    if state.get("profile") == "off":
        for key in ("dv_block", "ll422_only", "tvled_v2", "max_pq_field"):
            state.pop(key, None)
    if not state.get("native_hdr") and not state.get("sink_edid") and state["profile"] == "off" and not any(state.get(k) for k in HDR_FLAGS):
        if previous:
            restore(previous)
        return
    if previous == state:
        if kind == "follow":
            expected = effective_banks([bytes.fromhex(v) for v in state["banks"]], state)
            if selector() != state["selector"] or snapshot() not in expected:
                install(expected, state["selector"])
        return
    initial = previous["selector"] if previous else selector()
    state.update(selector=initial, phase="recover")
    originals = [bytes.fromhex(s) for s in state.get("banks", [])]
    if not previous:
        save(state)
    try:
        if not originals:
            for bank in (0, 1):
                target = (initial & ~15) | bank
                if selector() != target:
                    select(target)
                originals.append(snapshot())
        profiles = effective_banks(originals, state)
        if sink is not None and normalize_edid(read_sink()) != sink:
            raise ValueError("显示设备已更换，请刷新")
        state.update(phase="recover", banks=[data.hex() for data in originals])
        save(state)
        before = effective_banks(originals, dict(previous, profile=previous_mode)) if previous and not legacy else originals
        if legacy or profiles != before:
            install(profiles, initial)
        elif selector() != initial:
            select(initial)
            if snapshot() not in profiles:
                raise ValueError("输入口 EDID 回读不一致")
        if sink is not None and normalize_edid(read_sink()) != sink:
            raise ValueError("显示设备已更换，请刷新")
        state["phase"] = "on"
        state.pop("rollback_failed", None)
        state.pop("rollback_error", None)
        state.pop("error", None)
        save(state)
        if kind in ("dv", "hdr10", "hdr10plus", "reset") and sink is not None:
            save_screen_prefs(sink, state)
    except Exception as orig_exc:
        try:
            if previous and "banks" in state:
                rollback = dict(previous, profile=previous_mode)
                if "dv_block" not in rollback and previous_mode == "ll422" and "dv_block" in state:
                    rollback["dv_block"] = state["dv_block"]
                save(dict(previous, phase="recover"))
                install(effective_banks(originals, rollback), initial)
                save(previous)
            else:
                restore(state)
        except Exception as rb_exc:
            failed_state = dict(previous or state, phase="recover", rollback_failed=True,
                                error=str(orig_exc)[:180], rollback_error=str(rb_exc)[:180])
            if "banks" in state and "banks" not in failed_state:
                failed_state["banks"] = state["banks"]
            try:
                save(failed_state)
            except OSError:
                pass
            print(f"DV_EDID rollback failed after {orig_exc!r}: {rb_exc!r}", file=sys.stderr, flush=True)
        raise


def set_enabled(enabled):
    set_profile("422" if enabled else "off")
