"""Offline tests for Step 2: output format negotiation, foreground/backend wiring, C tx_ready/420/color selection, and kernel patch."""
import ctypes
import fcntl
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import backend
import dv_edid
import foreground
import nac_output_format as fmt


def _dtd_bytes(pclk_10khz, h_act, h_blank, v_act, v_blank):
    b = bytearray(18)
    b[0:2] = pclk_10khz.to_bytes(2, "little")
    b[2] = h_act & 0xFF
    b[3] = h_blank & 0xFF
    b[4] = ((h_act >> 8) << 4) | ((h_blank >> 8) & 0xF)
    b[5] = v_act & 0xFF
    b[6] = v_blank & 0xFF
    b[7] = ((v_act >> 8) << 4) | ((v_blank >> 8) & 0xF)
    b[17] = 0x1E
    return bytes(b)


def _base_edid(dtds, *, name="TEST", b0_20=0x80, b0_24=0x0A, ext_count=1, max_pclk_10mhz=0):
    b0 = bytearray(128)
    b0[:8] = bytes.fromhex("00ffffffffffff00")
    b0[8:10] = b"\x05\xac"
    b0[18:21] = bytes((1, 4 if b0_20 != 0x80 else 3, b0_20))
    b0[24] = b0_24
    b0[35:38] = b"\x20\x00\x00"
    for i in range(8):
        b0[38 + i * 2 : 40 + i * 2] = b"\x01\x01"
    slots = list(dtds)
    slots.append(b"\x00\x00\x00\xfc\x00" + name.encode("ascii")[:13].ljust(13, b"\n"))
    if max_pclk_10mhz:
        slots.append(bytes((0, 0, 0, 0xFD, 0, 48, 75, 30, 90, max_pclk_10mhz, 0, 0x0A)) + b" " * 6)
    while len(slots) < 4:
        slots.append(b"\x00\x00\x00\x10" + b"\x00" * 14)
    b0[54:126] = b"".join(slots[:4])
    b0[126] = ext_count
    b0[127] = -sum(b0[:127]) & 0xFF
    return bytes(b0)


def _cta_edid(blocks, *, flags=0x70):
    body = b"".join(blocks)
    assert 4 + len(body) <= 127
    cta = bytearray(128)
    cta[0:4] = bytes((2, 3, 4 + len(body), flags))
    cta[4:127] = body.ljust(123, b"\x00")
    cta[127] = -sum(cta[:127]) & 0xFF
    return bytes(cta)


def _vsdb_14(*, dc=0x00, tmds_5mhz=33):
    payload = bytearray(b"\x03\x0c\x00\x10\x00")
    payload.append(dc)
    payload.append(tmds_5mhz)
    return bytes([(3 << 5) | len(payload)]) + bytes(payload)


def _make_sink_1_oled_dv():
    b0 = _base_edid([_dtd_bytes(59400, 3840, 560, 2160, 90)], name="LG OLED DV", ext_count=1)
    vdb = bytes([0x40 | 6, 97, 96, 95, 93, 16, 32])
    vsdb = _vsdb_14(dc=0x38, tmds_5mhz=60)
    hf = bytes.fromhex("68 d8 5d c4 01 78 80 03 00")  # 600MHz, 420 10+12bit
    clr = bytes.fromhex("e3 05 c0 00")  # BT2020_RGB | BT2020_YCC
    hdr = bytes.fromhex("e3 06 0c 01")  # PQ + HLG
    dv = bytes.fromhex("eb 01 46 d0 00 45 00 82 58 98 aa 5c")  # V2 TV-led + LLDV + 422 12-bit
    y420cmdb = bytes([0xE3, 0x0F, 0x03, 0x00])  # VIC 97, 96
    return b0 + _cta_edid([vdb, vsdb, hf, clr, hdr, dv, y420cmdb], flags=0x70)


def _make_sink_2_philips_lldv10():
    b0 = _base_edid([_dtd_bytes(59400, 3840, 560, 2160, 90)], name="PHILIPS 27M2N", ext_count=1)
    vdb = bytes([0x40 | 4, 97, 96, 93, 16])
    vsdb = _vsdb_14(dc=0x18, tmds_5mhz=60)  # 10-bit + dc_y444 (no 12-bit)
    hf = bytes.fromhex("68 d8 5d c4 01 78 80 01 00")  # 600MHz, 420 10-bit
    clr = bytes.fromhex("e3 05 c0 00")
    hdr = bytes.fromhex("e3 06 04 01")
    dv = bytes.fromhex("eb 01 46 d0 00 44 00 82 58 98 aa 5c")  # V2 LLDV, bit0=0 (no 422 12-bit)
    return b0 + _cta_edid([vdb, vsdb, hf, clr, hdr, dv], flags=0x70)


def _make_sink_3_hdr10plus_proj():
    b0 = _base_edid([_dtd_bytes(59400, 3840, 560, 2160, 90)], name="EPSON LS12000", ext_count=1)
    vdb = bytes([0x40 | 5, 97, 96, 93, 16, 32])
    vsdb = _vsdb_14(dc=0x38, tmds_5mhz=60)
    hf = bytes.fromhex("68 d8 5d c4 01 78 80 01 00")
    clr = bytes.fromhex("e3 05 c0 00")
    hdr = bytes.fromhex("e3 06 04 01")
    h10p = bytes.fromhex("e5 07 03 04 00 01")
    return b0 + _cta_edid([vdb, vsdb, hf, clr, hdr, h10p], flags=0x70)


def _make_sink_4_legacy_4k_300mhz_420():
    b0 = _base_edid([_dtd_bytes(29700, 3840, 560, 2160, 90)], name="LEGACY 4K300", ext_count=1)
    vdb = bytes([0x40 | 3, 93, 94, 16])
    vsdb = _vsdb_14(dc=0x18, tmds_5mhz=60)  # 300MHz, 10-bit
    clr = bytes.fromhex("e3 05 c0 00")
    hdr = bytes.fromhex("e3 06 04 01")
    y420vdb = bytes([0xE3, 0x0E, 96, 97])  # 4K50/60 420-only
    return b0 + _cta_edid([vdb, vsdb, clr, hdr, y420vdb], flags=0x70)


def _make_sink_5_rgb8_monitor():
    return _base_edid(
        [_dtd_bytes(14850, 1920, 280, 1080, 45)],
        name="DELL 1080 RGB8",
        b0_20=0xA5,
        b0_24=0x02,
        ext_count=0,
        max_pclk_10mhz=17,
    )


def _make_sink_6_1440p60_300mhz():
    b0 = _base_edid([_dtd_bytes(24150, 2560, 160, 1440, 41)], name="QHD 300MHZ", ext_count=1)
    vdb = bytes([0x40 | 2, 16, 4])
    vsdb = _vsdb_14(dc=0x10, tmds_5mhz=60)  # 300MHz, RGB 10bit only, no dc_y444
    return b0 + _cta_edid([vdb, vsdb], flags=0x20)  # Y444=1, Y422=0


def _make_sink_7_rgb_bt2020_hdr_monitor():
    b0 = _base_edid([_dtd_bytes(59400, 3840, 560, 2160, 90)], name="OLED RGB2020", ext_count=1)
    vdb = bytes([0x40 | 3, 97, 93, 16])
    vsdb = _vsdb_14(dc=0x10, tmds_5mhz=60)  # RGB 10-bit
    hf = bytes.fromhex("68 d8 5d c4 01 78 80 00 00")  # 600MHz
    clr = bytes.fromhex("e3 05 80 00")  # BT2020_RGB ONLY (BT2020_YCC = 0)
    hdr = bytes.fromhex("e3 06 04 01")
    return b0 + _cta_edid([vdb, vsdb, hf, clr, hdr], flags=0x40)  # Y444=0, Y422=0


def _make_sink_8_sdr_yuv_projector():
    b0 = _base_edid([_dtd_bytes(14850, 1920, 280, 1080, 45)], name="BENQ SDR PROJ", ext_count=1)
    vdb = bytes([0x40 | 4, 16, 31, 32, 4])
    vsdb = _vsdb_14(dc=0x38, tmds_5mhz=45)  # 225MHz, 10/12-bit
    return b0 + _cta_edid([vdb, vsdb], flags=0x70)


class FormatNegotiationTests(unittest.TestCase):
    def test_tmds_clock_math(self):
        self.assertAlmostEqual(fmt.estimate_pixel_clock_mhz(3840, 2160, 60), 594.0)
        self.assertAlmostEqual(fmt.estimate_pixel_clock_mhz(3840, 2160, 50), 594.0)
        self.assertAlmostEqual(fmt.estimate_pixel_clock_mhz(3840, 2160, 24), 297.0)
        self.assertAlmostEqual(fmt.estimate_pixel_clock_mhz(3840, 2160, 23.976), 297.0)
        self.assertAlmostEqual(fmt.estimate_pixel_clock_mhz(2560, 1440, 60), 241.5)
        self.assertAlmostEqual(fmt.estimate_pixel_clock_mhz(1920, 1080, 60), 148.5)
        self.assertAlmostEqual(fmt.estimate_pixel_clock_mhz(1920, 1080, 24), 74.25)

        self.assertAlmostEqual(fmt.calc_tmds_clock_mhz(594.0, "rgb", 8), 594.0)
        self.assertAlmostEqual(fmt.calc_tmds_clock_mhz(594.0, "y444", 10), 742.5)
        self.assertAlmostEqual(fmt.calc_tmds_clock_mhz(594.0, "y422", 12), 594.0)
        self.assertAlmostEqual(fmt.calc_tmds_clock_mhz(594.0, "y420", 8), 297.0)
        self.assertAlmostEqual(fmt.calc_tmds_clock_mhz(594.0, "y420", 10), 371.25)
        self.assertAlmostEqual(fmt.calc_tmds_clock_mhz(241.5, "rgb", 10), 301.875)

    def test_eight_sinks_passthrough_and_mapped(self):
        # 1. OLED DV (600MHz, TV-LED + LLDV 12-bit, BT2020 YCC & RGB)
        s1 = _make_sink_1_oled_dv()
        dc1 = "420,12bit\n420,10bit\n420,8bit\n444,12bit\n444,10bit\n444,8bit\n422,12bit\nrgb,12bit\nrgb,10bit\nrgb,8bit\n"
        p_tvled = fmt.negotiate_passthrough_format({"Dolby Vision": "1", "Color Space": "0-RGB"}, s1, dc1, 3840, 2160, 24)
        self.assertEqual((p_tvled.color_space, p_tvled.bit_depth, p_tvled.tunnel), ("rgb", 8, "tv-led"))
        p_lldv = fmt.negotiate_passthrough_format({"Dolby Vision": "2", "Color Space": "1-YUV422"}, s1, dc1, 3840, 2160, 24)
        self.assertEqual((p_lldv.color_space, p_lldv.bit_depth, p_lldv.tunnel), ("y422", 12, "lldv-native"))
        p_4k60 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "2-YUV444"}, s1, dc1, 3840, 2160, 60)
        self.assertEqual((p_4k60.color_space, p_4k60.bit_depth, p_4k60.tunnel), ("y444", 8, None))
        p_4k24 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "2-YUV444"}, s1, dc1, 3840, 2160, 24)
        self.assertEqual((p_4k24.color_space, p_4k24.bit_depth), ("y444", 8))
        p_4k60_hdr = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048", "Color Depth": "8"}, s1, dc1, 3840, 2160, 60)
        self.assertEqual((p_4k60_hdr.color_space, p_4k60_hdr.bit_depth), ("y422", 12))
        p_4k60_sdr422 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Color Depth": "8"}, s1, dc1, 3840, 2160, 60)
        self.assertEqual((p_4k60_sdr422.color_space, p_4k60_sdr422.bit_depth), ("y444", 8))
        p_4k24_hdr = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048"}, s1, dc1, 3840, 2160, 24)
        self.assertEqual((p_4k24_hdr.color_space, p_4k24_hdr.bit_depth), ("y444", 10))
        m_lldv = fmt.negotiate_mapped_format(s1, dc1, 3840, 2160, 24, is_lldv=True, lldv_depth_pref="auto")
        self.assertEqual((m_lldv.color_space, m_lldv.bit_depth, m_lldv.wire12, m_lldv.dither_8bit, m_lldv.wire_primaries),
                         ("y422", 12, True, False, "bt2020"))
        m_lldv10 = fmt.negotiate_mapped_format(s1, dc1, 3840, 2160, 24, is_lldv=True, lldv_depth_pref="10")
        self.assertEqual((m_lldv10.color_space, m_lldv10.bit_depth, m_lldv10.wire12, m_lldv10.dither_8bit, m_lldv10.wire_primaries),
                         ("y444", 10, False, False, "bt2020"))
        m_709 = fmt.negotiate_mapped_format(s1, dc1, 3840, 2160, 24, is_lldv=False, sdr_gamut_pref="bt709")
        self.assertEqual((m_709.color_space, m_709.bit_depth, m_709.wire_primaries), ("y444", 10, "bt709"))

        # 2. Philips 10-bit LLDV monitor (stock kernel prints 422,12bit even though EDID has no 12-bit/DV 422 12-bit)
        s2 = _make_sink_2_philips_lldv10()
        dc2 = "420,10bit\n420,8bit\n444,10bit\n444,8bit\n422,12bit\nrgb,10bit\nrgb,8bit\n"
        m2 = fmt.negotiate_mapped_format(s2, dc2, 3840, 2160, 24, is_lldv=True, lldv_depth_pref="auto")
        self.assertEqual((m2.color_space, m2.bit_depth, m2.wire12, m2.dither_8bit, m2.wire_primaries),
                         ("y444", 10, False, False, "bt2020"))
        p2 = fmt.negotiate_passthrough_format({"Dolby Vision": "2", "Color Space": "1-YUV422"}, s2, dc2, 3840, 2160, 24)
        self.assertEqual((p2.color_space, p2.bit_depth, p2.tunnel), ("y422", 10, "lldv-native"))

        # 3. HDR10+ 600MHz projector (no DV, 12-bit DC36)
        s3 = _make_sink_3_hdr10plus_proj()
        dc3 = "444,12bit\n444,10bit\n444,8bit\n422,12bit\nrgb,12bit\nrgb,10bit\nrgb,8bit\n"
        p3 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "1-YUV422", "HDR EOTF": "SMPTE_ST_2048"}, s3, dc3, 3840, 2160, 24)
        self.assertEqual((p3.color_space, p3.bit_depth), ("y444", 10))
        p3_sdr = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "1-YUV422", "HDR EOTF": "SDR", "Color Depth": "8"}, s3, dc3, 3840, 2160, 60)
        self.assertEqual((p3_sdr.color_space, p3_sdr.bit_depth), ("y444", 8))
        m3 = fmt.negotiate_mapped_format(s3, dc3, 3840, 2160, 24, is_lldv=False)
        self.assertEqual((m3.color_space, m3.bit_depth, m3.wire_primaries, m3.dither_8bit), ("y444", 10, "bt2020", False))

        # 4. Legacy 300MHz 4K 420-only projector
        s4 = _make_sink_4_legacy_4k_300mhz_420()
        dc4 = "420,8bit\n444,10bit\n444,8bit\n422,12bit\nrgb,10bit\nrgb,8bit\n"
        p4_60 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "2-YUV444"}, s4, dc4, 3840, 2160, 60)
        self.assertEqual((p4_60.color_space, p4_60.bit_depth), ("y420", 8))
        p4_50 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "3-YUV420"}, s4, dc4, 3840, 2160, 50)
        self.assertEqual((p4_50.color_space, p4_50.bit_depth), ("y420", 8))
        m4_24 = fmt.negotiate_mapped_format(s4, dc4, 3840, 2160, 24, is_lldv=False)
        # 444,10bit & rgb,10bit = 371.25MHz > 300MHz; y422,10bit = 297MHz <= 300MHz!
        self.assertEqual((m4_24.color_space, m4_24.bit_depth, m4_24.dither_8bit), ("y422", 10, False))

        # 5. Pure RGB 8-bit 1080p monitor (DVI / PC monitor)
        s5 = _make_sink_5_rgb8_monitor()
        dc5 = "rgb,8bit\n"
        p5_444 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "2-YUV444"}, s5, dc5, 1920, 1080, 60)
        self.assertEqual((p5_444.color_space, p5_444.bit_depth), ("rgb", 8))
        p5_422 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "1-YUV422"}, s5, dc5, 1920, 1080, 60)
        self.assertEqual((p5_422.color_space, p5_422.bit_depth), ("rgb", 8))
        # Unmapped LLDV control must NOT block or fail on non-DV RGB monitor
        p5_lldv = fmt.negotiate_passthrough_format({"Dolby Vision": "2", "Color Space": "1-YUV422"}, s5, dc5, 1920, 1080, 24)
        self.assertEqual((p5_lldv.color_space, p5_lldv.bit_depth, p5_lldv.tunnel), ("rgb", 8, "lldv-native"))
        m5 = fmt.negotiate_mapped_format(s5, dc5, 1920, 1080, 24, is_lldv=False)
        self.assertEqual((m5.color_space, m5.bit_depth, m5.dither_8bit, m5.wire_primaries), ("rgb", 8, True, "bt709"))

        # 6. 2560x1440p60 300MHz monitor (241.5MHz -> 10-bit RGB = 301.875 > 300)
        s6 = _make_sink_6_1440p60_300mhz()
        dc6 = "444,8bit\nrgb,10bit\nrgb,8bit\n"
        p6 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "0-RGB"}, s6, dc6, 2560, 1440, 60)
        self.assertEqual((p6.color_space, p6.bit_depth), ("rgb", 8))
        m6 = fmt.negotiate_mapped_format(s6, dc6, 2560, 1440, 60, is_lldv=False)
        self.assertEqual((m6.color_space, m6.bit_depth, m6.dither_8bit, m6.wire_primaries), ("y444", 8, True, "bt709"))

        # 7. RGB-only BT.2020 RGB 10-bit HDR monitor (no YCC, bt2020_rgb=True, bt2020_ycc=False)
        s7 = _make_sink_7_rgb_bt2020_hdr_monitor()
        dc7 = "rgb,10bit\nrgb,8bit\n"
        p7 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "2-YUV444", "HDR EOTF": "SMPTE_ST_2048"}, s7, dc7, 3840, 2160, 24)
        self.assertEqual((p7.color_space, p7.bit_depth), ("rgb", 10))
        m7 = fmt.negotiate_mapped_format(s7, dc7, 3840, 2160, 24, is_lldv=False)
        self.assertEqual((m7.color_space, m7.bit_depth, m7.dither_8bit, m7.wire_primaries), ("rgb", 10, False, "bt2020"))
        # Same RGB monitor without bt2020_rgb must fall back to bt709 even if bt2020_ycc were set
        s7_no_rgb2020 = dv_edid.parse_sink_edid(s7)
        s7_no_rgb2020["gamuts"] = {"bt709": True, "bt2020_ycc": True, "bt2020_rgb": False, "dci_p3": False}
        m7_no = fmt.negotiate_mapped_format(s7_no_rgb2020, dc7, 3840, 2160, 24)
        self.assertEqual(m7_no.wire_primaries, "bt709")

        # 8. SDR-only YUV444/422 225MHz 1080p projector
        s8 = _make_sink_8_sdr_yuv_projector()
        dc8 = "444,12bit\n444,10bit\n444,8bit\n422,12bit\nrgb,12bit\nrgb,10bit\nrgb,8bit\n"
        p8 = fmt.negotiate_passthrough_format({"Dolby Vision": "0", "Color Space": "2-YUV444"}, s8, dc8, 1920, 1080, 60)
        self.assertEqual((p8.color_space, p8.bit_depth), ("y444", 8))
        m8 = fmt.negotiate_mapped_format(s8, dc8, 1920, 1080, 24)
        self.assertEqual((m8.color_space, m8.bit_depth, m8.dither_8bit, m8.wire_primaries), ("y444", 10, False, "bt709"))

    def test_drm_atomic_connector_helper(self):
        prop_map = {10: ("color_space", 2), 11: ("color_depth", 8), 12: ("color_force", 0), 13: ("UPDATE", 0)}
        commits = []

        def fake_ioctl(fd, req, arg, mutate=False):
            if req == fmt.DRM_IOCTL_SET_CLIENT_CAP:
                cap, val = struct.unpack("=QQ", arg)
                self.assertEqual((cap, val), (fmt.DRM_CLIENT_CAP_ATOMIC, 1))
                return 0
            if req == fmt.DRM_IOCTL_MODE_OBJ_GETPROPERTIES:
                p_ptr, v_ptr, count, obj_id, obj_type = struct.unpack("=QQIII4x", arg)
                self.assertEqual((obj_id, obj_type), (146, fmt.DRM_MODE_OBJECT_CONNECTOR))
                ids = list(prop_map.keys())
                if count == 0:
                    struct.pack_into("=QQIII4x", arg, 0, p_ptr, v_ptr, len(ids), obj_id, obj_type)
                    return 0
                (ctypes.c_uint32 * len(ids)).from_address(p_ptr)[:] = ids
                (ctypes.c_uint64 * len(ids)).from_address(v_ptr)[:] = [prop_map[i][1] for i in ids]
                return 0
            if req == fmt.DRM_IOCTL_MODE_GETPROPERTY:
                _, _, pid, _, _, _, _ = struct.unpack("=QQII32sII", arg)
                name = prop_map[pid][0].encode("ascii")
                struct.pack_into("=32s", arg, 24, name)
                return 0
            if req == fmt.DRM_IOCTL_MODE_ATOMIC:
                flags, count_objs, objs_ptr, cnt_ptr, props_ptr, vals_ptr, _, _ = struct.unpack("=II6Q", arg)
                self.assertEqual(count_objs, 1)
                n_props = ctypes.c_uint32.from_address(cnt_ptr).value
                pids = list((ctypes.c_uint32 * n_props).from_address(props_ptr))
                vals = list((ctypes.c_uint64 * n_props).from_address(vals_ptr))
                commits.append((flags, dict(zip((prop_map[i][0] for i in pids), vals))))
                return 0
            raise AssertionError(f"Unexpected ioctl {req:#x}")

        with patch.object(fcntl, "ioctl", side_effect=fake_ioctl):
            prev = fmt.set_connector_color_format(99, "rgb", 10)
        self.assertEqual(prev, {"color_space": 2, "color_depth": 8, "color_force": 0, "UPDATE": 0})
        self.assertEqual(commits, [
            (fmt.DRM_MODE_ATOMIC_ALLOW_MODESET | fmt.DRM_MODE_ATOMIC_TEST_ONLY,
             {"color_space": 0, "color_depth": 10, "color_force": 1, "UPDATE": 1}),
            (fmt.DRM_MODE_ATOMIC_ALLOW_MODESET,
             {"color_space": 0, "color_depth": 10, "color_force": 1, "UPDATE": 1}),
        ])

    def test_yuv420_doubling_and_foreground_env(self):
        # backend.locked_input + foreground.video_profile cover 4K50 ht=2640, 4K60 ht=2200, 4K24/25/30, 4096 ht=2200
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            for h_in, ht_in, rate_str, h_exp, ht_exp, hz_exp in (
                ("1920", "2200", "6000", "3840", "4400", 60),
                ("1920", "2640", "5000", "3840", "5280", 50),
                ("1920", "2750", "2400", "3840", "5500", 24),
                ("1920", "2640", "2500", "3840", "5280", 25),
                ("1920", "2200", "3000", "3840", "4400", 30),
                ("2048", "2200", "6000", "4096", "4400", 60),
            ):
                info = {"Color Space": "3-YUV420", "Hactive": h_in, "Htotal": ht_in,
                        "Vactive": "2160", "Vtotal": "2250", "Frame Rate": rate_str,
                        "Interlace": "0", "HDR EOTF": "SDR"}
                with patch.object(foreground, "locked_input", return_value=dict(info)):
                    self.assertEqual(foreground.video_profile(), (int(h_exp), 2160, hz_exp, "SDR"))
                with patch.object(backend, "fields", return_value=dict(info)), \
                     patch.object(backend, "Path") as mock_path:
                    mock_path.return_value.read_text.return_value = "0x10011\n"
                    rx = backend.locked_input()
                    self.assertEqual((rx["Hactive"], rx["Htotal"]), (h_exp, ht_exp))

        # Non-EDID sink argument (e.g. check-hdmi-recovery mock b"old") must not raise
        s5 = _make_sink_5_rgb8_monitor()
        s4 = _make_sink_4_legacy_4k_300mhz_420()
        captured_envs = []

        def fake_popen(cmd, env=None, **kwargs):
            captured_envs.append((cmd, env))
            class DummyProc:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def wait(self, timeout=None): return 0
            return DummyProc()

        with patch.object(foreground.subprocess, "Popen", side_effect=fake_popen):
            self.assertEqual(foreground.run_native(Path("/tmp/native"), {"KEEP": "1"}, b"old"), 0)
        self.assertEqual(captured_envs[0][1], {"KEEP": "1"})

        # Waiting UI env negotiation for pure RGB monitor and 300MHz 4K60 420-only projector
        wait_env_rgb = {}
        with patch("nac_output_format.read_dc_cap", return_value="rgb,8bit\n"):
            self.assertTrue(foreground._apply_passthrough_env(wait_env_rgb, s5, for_waiting=True))
        self.assertEqual((wait_env_rgb["NAC_TX_COLORSPACE"], wait_env_rgb["NAC_TX_COLORDEPTH"], wait_env_rgb["NAC_SINK_SDR_ONLY"]), ("0", "8", "1"))

        wait_env_420 = {}
        with patch("nac_output_format.read_dc_cap", return_value="420,8bit\n444,8bit\nrgb,8bit\n"):
            self.assertTrue(foreground._apply_passthrough_env(wait_env_420, s4, for_waiting=True))
        self.assertEqual((wait_env_420["NAC_TX_COLORSPACE"], wait_env_420["NAC_TX_COLORDEPTH"]), ("3", "8"))

        # foreground.run_native sets NAC_SINK_SDR_ONLY=1 and NAC_TX_COLORSPACE/COLORDEPTH
        captured_envs.clear()

        with patch.object(foreground, "locked_input", return_value={
                "Color Space": "2-YUV444", "Hactive": "1920", "Vactive": "1080",
                "Frame Rate": "6000", "Interlace": "0", "HDR EOTF": "SDR", "Dolby Vision": "0"
             }), \
             patch("nac_output_format.read_dc_cap", return_value="rgb,8bit\n"), \
             patch.object(foreground.subprocess, "Popen", side_effect=fake_popen):
            rc = foreground.run_native(Path("/tmp/native"), {}, s5)
            self.assertEqual(rc, 0)
        self.assertEqual(captured_envs[0][1]["NAC_SINK_SDR_ONLY"], "1")
        self.assertEqual(captured_envs[0][1]["NAC_TX_COLORSPACE"], "0")
        self.assertEqual(captured_envs[0][1]["NAC_TX_COLORDEPTH"], "8")

        # foreground.run_film sets NAC_SINK_SDR_ONLY=1, NAC_TX_COLORSPACE/DEPTH, NAC_SDR_PRIMARIES
        s7 = _make_sink_7_rgb_bt2020_hdr_monitor()
        orig_path = Path
        orig_tempdir = tempfile.TemporaryDirectory
        with tempfile.TemporaryDirectory() as tmp:
            cfg = orig_path(tmp) / "cfg"
            req_path = orig_path(tmp) / "mapping-request"
            def patched_path(*args):
                if args == ("/run/night-arc-mapping-request",):
                    return req_path
                if args == ("/run",):
                    return orig_path(tmp)
                return orig_path(*args)

            class _DummyProc:
                def __init__(self, rc=0):
                    self._rc = rc
                def __enter__(self):
                    return self
                def __exit__(self, *_a):
                    return False
                def wait(self, timeout=None):
                    return self._rc
                def terminate(self):
                    pass

            run_cmds = []
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(backend, "downstream_edid", return_value=s5), \
                 patch.object(foreground, "Path", side_effect=patched_path), \
                 patch("nac_output_format.read_dc_cap", return_value="rgb,8bit\n"), \
                 patch.object(foreground.subprocess, "Popen", side_effect=lambda cmd, **kw: run_cmds.append(cmd) or _DummyProc(0)):
                self.assertEqual(foreground.run_film(), 0)
            args_s5 = run_cmds[0]
            self.assertIn("--setenv=NAC_SINK_SDR_ONLY=1", args_s5)
            self.assertIn("--setenv=NAC_TX_COLORSPACE=0", args_s5)
            self.assertIn("--setenv=NAC_TX_COLORDEPTH=8", args_s5)
            self.assertIn("--setenv=NAC_SDR_PRIMARIES=bt709", args_s5)

            run_cmds.clear()
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(backend, "downstream_edid", return_value=s7), \
                 patch.object(foreground, "Path", side_effect=patched_path), \
                 patch("nac_output_format.read_dc_cap", return_value="rgb,10bit\nrgb,8bit\n"), \
                 patch.object(foreground.subprocess, "Popen", side_effect=lambda cmd, **kw: run_cmds.append(cmd) or _DummyProc(0)):
                self.assertEqual(foreground.run_film(), 0)
            args_s7 = run_cmds[0]
            self.assertFalse(any(a.startswith("--setenv=NAC_SINK_SDR_ONLY=") for a in args_s7))
            self.assertIn("--setenv=NAC_TX_COLORSPACE=0", args_s7)
            self.assertIn("--setenv=NAC_TX_COLORDEPTH=10", args_s7)
            self.assertIn("--setenv=NAC_SDR_PRIMARIES=bt2020", args_s7)

            # foreground.run_ll422 differentiates 12-bit OLED vs 10-bit Philips
            s1 = _make_sink_1_oled_dv()
            s2 = _make_sink_2_philips_lldv10()
            dc1 = "444,12bit\n444,10bit\n444,8bit\n422,12bit\nrgb,12bit\nrgb,10bit\nrgb,8bit\n"
            dc2 = "444,10bit\n444,8bit\n422,12bit\nrgb,10bit\nrgb,8bit\n"
            ll_envs = []
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(backend, "downstream_edid", return_value=s1), \
                 patch.object(foreground, "Path", side_effect=patched_path), \
                 patch.object(foreground.tempfile, "TemporaryDirectory", side_effect=lambda **kw: orig_tempdir(dir=tmp)), \
                 patch("nac_output_format.read_dc_cap", return_value=dc1), \
                 patch.object(foreground.subprocess, "Popen", side_effect=lambda cmd, **kw: ll_envs.append(kw["env"]) or _DummyProc(0)):
                self.assertEqual(foreground.run_ll422(orig_path(tmp) / "player.py"), 0)
            self.assertEqual((ll_envs[0]["NAC_LL422_WIRE12"], ll_envs[0]["NAC_LL422_OUTPUT_DEPTH"],
                              ll_envs[0]["NAC_TX_COLORSPACE"], ll_envs[0]["NAC_TX_COLORDEPTH"]), ("1", "12", "1", "12"))

            ll_envs.clear()
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(backend, "downstream_edid", return_value=s2), \
                 patch.object(foreground, "Path", side_effect=patched_path), \
                 patch.object(foreground.tempfile, "TemporaryDirectory", side_effect=lambda **kw: orig_tempdir(dir=tmp)), \
                 patch("nac_output_format.read_dc_cap", return_value=dc2), \
                 patch.object(foreground.subprocess, "Popen", side_effect=lambda cmd, **kw: ll_envs.append(kw["env"]) or _DummyProc(0)):
                self.assertEqual(foreground.run_ll422(orig_path(tmp) / "player.py"), 0)
            self.assertEqual((ll_envs[0]["NAC_LL422_WIRE12"], ll_envs[0]["NAC_LL422_OUTPUT_DEPTH"],
                              ll_envs[0]["NAC_TX_COLORSPACE"], ll_envs[0]["NAC_TX_COLORDEPTH"]), ("0", "10", "2", "10"))

    def test_compiled_c_tx_ready_color_pick_and_420(self):
        ce = REPO / "src/ce"
        app = ce / "appliance"
        base = REPO / "src/controller-base"
        uapi = None
        for cand in (
            Path(os.environ["NAC_UAPI"]) if os.environ.get("NAC_UAPI") else None,
            REPO.parent / "nac-recovered/cube3-v6d-build/common_drivers_rc1/include/uapi",
            REPO / "tests/stubs/uapi",
        ):
            if cand is not None:
                try:
                    if cand.is_dir() and os.access(cand, os.R_OK | os.X_OK):
                        uapi = cand
                        break
                except OSError:
                    continue
        if uapi is None:
            self.skipTest("CoreELEC UAPI headers not present")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            work = t / "build"
            shutil.copytree(base / "src", work / "src")
            for f in ("keyboard-osd.inc", "osd-art.h", "hdmi-color.h"):
                shutil.copy(ce / f, work / "src" / f)
            for f in ("overlay.inc", "navigation.inc", "menu.inc"):
                shutil.copy(app / f, work / "src" / f)
            subprocess.run([sys.executable, str(ce / "prepare-keyboard-osd.py")], cwd=work, check=True)
            subprocess.run([sys.executable, str(app / "candidate-03/prepare-native.py")], cwd=work, check=True)

            # 1) Original --selftest passes
            host_bin = t / "host_native"
            subprocess.run(
                ["cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                 "-I", str(uapi), "-I", str(base / "drm_uapi"), "-I", str(work / "src"),
                 str(work / "src/v13d1_auto.c"), str(work / "src/v13b_timing_guard.c"),
                 str(work / "src/v13d1_phy_policy.c"), "-o", str(host_bin)],
                check=True,
            )
            selftest = subprocess.run([str(host_bin), "--selftest"], capture_output=True, text=True, check=True)
            self.assertIn("V13B_SELFTEST=PASS", selftest.stdout)

            # 2) Direct C harness testing v13d1_tx_ready, nac_pick_tx_color, and 3-YUV420 read_rx_info
            auto_src = (work / "src/v13d1_auto.c").read_text().replace("int main(int argc,char **argv)", "int orig_main(int argc,char **argv)")
            (work / "src/v13d1_test_unit.c").write_text(auto_src + r"""
#include <assert.h>
int main(int argc, char **argv) {
    (void)argc; (void)argv;
    /* Check v13d1_tx_ready scenarios via NAC_HDMI_TX_PATH / NAC_RX_HDR_PATH */
    if (getenv("TEST_TX_READY")) {
        int profile = atoi(getenv("TEST_PROFILE"));
        int w = atoi(getenv("TEST_W")), h = atoi(getenv("TEST_H"));
        return v13d1_tx_ready(w, h, profile) ? 0 : 1;
    }
    if (getenv("TEST_PICK_COLOR")) {
        struct drm_mode_modeinfo m = {0};
        m.clock = (unsigned)atoi(getenv("TEST_CLOCK_KHZ"));
        int cs = -1, depth = -1;
        if (nac_pick_tx_color(&m, &cs, &depth)) return 2;
        printf("%d %d\n", cs, depth);
        return 0;
    }
    if (getenv("TEST_RX_420")) {
        /* Test read_rx_info with injected temp file path */
        FILE *f = fopen(getenv("TEST_RX_420"), "r");
        assert(f != NULL);
        rx_info tmp = {0}; bool rx420 = false; tmp.interlace = -1;
        char line[512];
        while (fgets(line, sizeof(line), f)) {
            char *s = trim(line);
            (void)value_after_colon(s, "Hactive", &tmp.h);
            (void)value_after_colon(s, "Vactive", &tmp.v);
            (void)value_after_colon(s, "Htotal", &tmp.ht);
            (void)value_after_colon(s, "Vtotal", &tmp.vt);
            (void)value_after_colon(s, "Frame Rate", &tmp.rate100);
            (void)value_after_colon(s, "Interlace", &tmp.interlace);
            if (!strcmp(s, "Color Space: 3-YUV420")) rx420 = true;
        }
        fclose(f);
        if (rx420 && tmp.v >= 2160 && tmp.h <= 2048) {
            tmp.h *= 2;
            if (tmp.ht < 4000) tmp.ht *= 2;
        }
        printf("%d %d %d\n", tmp.h, tmp.ht, tmp.v);
        return 0;
    }
    return 99;
}
""")
            unit_bin = t / "unit_c"
            subprocess.run(
                ["cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                 "-I", str(uapi), "-I", str(base / "drm_uapi"), "-I", str(work / "src"),
                 str(work / "src/v13d1_test_unit.c"), str(work / "src/v13b_timing_guard.c"),
                 str(work / "src/v13d1_phy_policy.c"), "-o", str(unit_bin)],
                check=True,
            )

            tx_cfg = t / "tx_config"
            rx_hdr = t / "rx_hdr"
            dc_cap = t / "dc_cap"

            def run_tx_ready(cfg_text, *, hdr_text="NONE", sdr_only="0", profile="1", w="1920", h="1080"):
                tx_cfg.write_text(cfg_text)
                rx_hdr.write_text(hdr_text)
                env = os.environ.copy()
                env.update({
                    "TEST_TX_READY": "1",
                    "NAC_HDMI_TX_PATH": str(tx_cfg),
                    "NAC_RX_HDR_PATH": str(rx_hdr),
                    "NAC_RX_INFO_PATH": str(t / "missing_rx"),
                    "NAC_SINK_SDR_ONLY": sdr_only,
                    "TEST_PROFILE": profile,
                    "TEST_W": w,
                    "TEST_H": h,
                })
                return subprocess.run([str(unit_bin)], env=env).returncode == 0

            # RGB with Colourimetry: unknown passes for SDR, HDR10, and SDR-only PQ
            self.assertTrue(run_tx_ready("VIC: 16 1920x1080p60hz\nColourspace: RGB\nEOTF: SDR\nColourimetry: unknown\n", profile="1", w="1920", h="1080"))
            self.assertTrue(run_tx_ready("VIC: 93 3840x2160p24hz\nColourspace: RGB\nEOTF: HDR10\nColourimetry: unknown\n", profile="2", w="3840", h="2160"))
            self.assertTrue(run_tx_ready("VIC: 93 3840x2160p24hz\nColourspace: RGB\nEOTF: SDR\nColourimetry: unknown\n", sdr_only="1", profile="4", w="3840", h="2160"))
            # PQ without NAC_SINK_SDR_ONLY must NOT pass on SDR
            self.assertFalse(run_tx_ready("VIC: 93 3840x2160p24hz\nColourspace: YUV444\nEOTF: SDR\nColourimetry: BT.709\n", sdr_only="0", profile="2", w="3840", h="2160"))
            # LLDV native passthrough passes on DV-LL or SDR even without NAC_SINK_SDR_ONLY
            self.assertTrue(run_tx_ready("VIC: 93 3840x2160p24hz\nColourspace: YUV422\nEOTF: DV-LL\nColourimetry: BT.2020\n", hdr_text="DolbyVision-Lowlatency\n", profile="2", w="3840", h="2160"))
            self.assertTrue(run_tx_ready("VIC: 93 3840x2160p24hz\nColourspace: YUV444\nEOTF: SDR\nColourimetry: BT.709\n", hdr_text="DolbyVision-Lowlatency\n", profile="2", w="3840", h="2160"))

            # C fallback picks RGB 8-bit when dc_cap has only rgb,8bit (never YUV444)
            dc_cap.write_text("rgb,8bit\n")
            res = subprocess.run(
                [str(unit_bin)],
                env={**os.environ, "TEST_PICK_COLOR": "1", "TEST_CLOCK_KHZ": "148500", "NAC_DC_CAP_PATH": str(dc_cap)},
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(res.stdout.strip(), "0 8")

            # C fallback drops out-of-bandwidth env on 4K60 300MHz 420-only projector
            dc_cap.write_text("420,8bit\n444,8bit\nrgb,8bit\n")
            res2 = subprocess.run(
                [str(unit_bin)],
                env={**os.environ, "TEST_PICK_COLOR": "1", "TEST_CLOCK_KHZ": "594000",
                     "NAC_DC_CAP_PATH": str(dc_cap), "NAC_TX_COLORSPACE": "2",
                     "NAC_TX_COLORDEPTH": "10", "NAC_TX_MAX_TMDS_MHZ": "300"},
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(res2.stdout.strip(), "3 8")

            # 4K50 3-YUV420 ht=2640 doubles to 3840, ht=5280
            rx_info = t / "rx_info"
            rx_info.write_text("Color Space: 3-YUV420\nHactive: 1920\nHtotal: 2640\nVactive: 2160\nVtotal: 2250\nFrame Rate: 5000\nInterlace: 0\n")
            res420 = subprocess.run(
                [str(unit_bin)],
                env={**os.environ, "TEST_RX_420": str(rx_info)},
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(res420.stdout.strip(), "3840 5280 2160")

            # Also verify ll422 and hdr10plus controller variants compile, pass --selftest, and retain tx_ready/420 fixes
            for mode, extra_prep in (("ll422", "prepare-capture-trial.py"), ("hdr10plus", "candidate-03/prepare-hdr10plus.py")):
                w = t / f"work_{mode}"
                shutil.copytree(base / "src", w / "src")
                subprocess.run(["patch", "--fuzz=0", "-p1", "-i", str(ce / "v13d1-owner.patch")], cwd=w, check=True, capture_output=True)
                shutil.copy(ce / "v13d1-owner.inc", w / "src/v13d1-owner.inc")
                for f in ("keyboard-osd.inc", "osd-art.h", "hdmi-color.h"):
                    shutil.copy(ce / f, w / "src" / f)
                for f in ("overlay.inc", "navigation.inc", "menu.inc", "tv-led.inc"):
                    shutil.copy(app / f, w / "src" / f)
                subprocess.run([sys.executable, str(ce / "prepare-keyboard-osd.py")], cwd=w, check=True)
                subprocess.run([sys.executable, str(app / "prepare-controller.py")], cwd=w, check=True)
                subprocess.run([sys.executable, str(app / extra_prep)], cwd=w, check=True)
                b = t / f"host_{mode}"
                subprocess.run(
                    ["cc", "-pthread", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                     "-I", str(uapi), "-I", str(base / "drm_uapi"), "-I", str(w / "src"),
                     str(w / "src/v13d1_auto.c"), str(w / "src/v13b_timing_guard.c"),
                     str(w / "src/v13d1_phy_policy.c"), "-o", str(b)],
                    check=True,
                )
                out = subprocess.run([str(b), "--selftest"], capture_output=True, text=True, check=True)
                self.assertIn("V13B_SELFTEST=PASS", out.stdout)

            # Verify settings-display.c, settings-display-film.c, and fallback/settings-display.c compile and pick RGB 8-bit
            sd_unit = t / "sd_unit"
            sd_harness = t / "sd_harness.c"
            sd_harness.write_text(f"""
#define main orig_sd_main
#include "{app / 'settings-display.c'}"
#undef main
int main(void) {{
    struct drm_mode_modeinfo m = {{0}};
    m.clock = 148500;
    int cs = -1, depth = -1;
    if (nac_pick_tx_color(&m, &cs, &depth)) return 2;
    printf("%d %d\\n", cs, depth);
    return 0;
}}
""")
            subprocess.run(
                ["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                 "-I", str(uapi), "-I", str(base / "drm_uapi"), str(sd_harness), "-o", str(sd_unit)],
                check=True,
            )
            dc_cap.write_text("rgb,8bit\n")
            sd_res = subprocess.run(
                [str(sd_unit)],
                env={**os.environ, "NAC_DC_CAP_PATH": str(dc_cap)},
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(sd_res.stdout.strip(), "0 8")

            # Compile settings-display-film.c and fallback/settings-display.c on host with -Wall -Wextra -Werror
            fb_harness = t / "fb_harness.c"
            fb_harness.write_text(f"""
#define main orig_fb_main
#include "{app / 'candidate-03/fallback/settings-display.c'}"
#undef main
int main(void) {{
    struct drm_mode_modeinfo m = {{0}};
    m.clock = 594000;
    int cs = -1, depth = -1;
    if (nac_pick_tx_color(&m, &cs, &depth)) return 2;
    printf("%d %d\\n", cs, depth);
    return 0;
}}
""")
            fb_bin = t / "fb_unit"
            subprocess.run(
                ["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                 "-I", str(base / "drm_uapi"), str(fb_harness), "-o", str(fb_bin)],
                check=True,
            )
            dc_cap.write_text("420,8bit\n444,8bit\nrgb,8bit\n")
            fb_res = subprocess.run(
                [str(fb_bin)],
                env={**os.environ, "NAC_DC_CAP_PATH": str(dc_cap), "NAC_TX_MAX_TMDS_MHZ": "300"},
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(fb_res.stdout.strip(), "3 8")

            film_dir = t / "film_work"
            (film_dir / "appliance").mkdir(parents=True)
            shutil.copy(ce / "nac-ll422-trial-display.c", film_dir / "nac-ll422-trial-display.c")
            shutil.copy(ce / "hdmi-color.h", film_dir / "hdmi-color.h")
            shutil.copy(app / "candidate-03/settings-display-film.c", film_dir / "appliance/settings-display.c")
            subprocess.run(
                ["cc", "-shared", "-fPIC", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                 "-I", str(uapi), "-I", str(base / "drm_uapi"),
                 str(film_dir / "nac-ll422-trial-display.c"), "-o", str(film_dir / "display.so")],
                check=True,
            )

    def test_kernel_patch_dry_run(self):
        patch_file = REPO / "src/ce/nac-meson-hdmi-format.patch"
        common = Path(
            os.environ.get("NAC_COMMON_DRIVERS")
            or (REPO.parent / "nac-recovered/cube3-v6d-build/common_drivers_rc1")
        )
        try:
            has_common = common.is_dir() and os.access(common, os.R_OK | os.X_OK)
        except OSError:
            has_common = False
        if not has_common:
            self.skipTest("Kernel common_drivers_rc1 not present")
        res = subprocess.run(
            ["patch", "--fuzz=0", "--dry-run", "-p2", "-d", str(common)],
            input=patch_file.read_text(),
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertIn("meson_hdmi.c", res.stdout)


if __name__ == "__main__":
    unittest.main()
