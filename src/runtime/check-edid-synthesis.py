"""Offline unit and integration tests for Step 1: layered EDID synthesis, CEC 0xA7, latency status, and UI/backend wiring."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import dv_edid
import backend
import ui_language


def _load_lipsync_module():
    spec = importlib.util.spec_from_file_location("nac_lipsync", HERE / "nac-lipsync.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dtd_bytes(pclk_10khz, h_act, h_blank, v_act, v_blank, h_fp=48, h_sync=32, v_fp=3, v_sync=5, interlaced=False):
    b = bytearray(18)
    b[0:2] = pclk_10khz.to_bytes(2, "little")
    b[2] = h_act & 0xFF
    b[3] = h_blank & 0xFF
    b[4] = ((h_act >> 8) << 4) | ((h_blank >> 8) & 0xF)
    b[5] = v_act & 0xFF
    b[6] = v_blank & 0xFF
    b[7] = ((v_act >> 8) << 4) | ((v_blank >> 8) & 0xF)
    b[8] = h_fp & 0xFF
    b[9] = h_sync & 0xFF
    b[10] = ((v_fp & 0xF) << 4) | (v_sync & 0xF)
    b[11] = (((h_fp >> 8) & 3) << 6) | (((h_sync >> 8) & 3) << 4) | (((v_fp >> 4) & 3) << 2) | ((v_sync >> 4) & 3)
    b[17] = 0x9E if interlaced else 0x1E
    return bytes(b)


def _name_desc(name):
    raw = name.encode("ascii")[:13].ljust(13, b"\n")
    return bytes.fromhex("00 00 00 fc 00") + raw


def _range_desc(min_v=48, max_v=75, min_h=30, max_h=90, max_pclk_10mhz=17):
    return bytes((0, 0, 0, 0xFD, 0, min_v, max_v, min_h, max_h, max_pclk_10mhz, 0, 0x0A, 0x20, 0x20, 0x20, 0x20, 0x20, 0x20))


def _make_base_block(
    dtds,
    *,
    name="TEST DISP",
    edid_minor=3,
    b0_20=0x80,
    b0_24=0x0A,
    established=(0x20, 0x00, 0x00),
    std_timings=(),
    ext_count=1,
    range_limits=None,
):
    b0 = bytearray(128)
    b0[:8] = bytes.fromhex("00ffffffffffff00")
    b0[8:10] = b"\x05\xac"
    b0[18] = 1
    b0[19] = edid_minor
    b0[20] = b0_20
    b0[24] = b0_24
    b0[35:38] = bytes(established)
    for i in range(8):
        val = std_timings[i] if i < len(std_timings) else (0x01, 0x01)
        b0[38 + i * 2 : 40 + i * 2] = bytes(val)
    slots = list(dtds)
    if name and len(slots) < 4:
        slots.append(_name_desc(name))
    if range_limits and len(slots) < 4:
        slots.append(range_limits)
    dummy = b"\x00\x00\x00\x10" + b"\x00" * 14
    while len(slots) < 4:
        slots.append(dummy)
    b0[54:126] = b"".join(slots[:4])
    b0[126] = ext_count
    b0[127] = -sum(b0[:127]) & 0xFF
    return bytes(b0)


def _make_cta_block(blocks, flags=0x70, dtds=()):
    records = b"".join(blocks)
    tail = b"".join(dtds)
    assert 4 + len(records) + len(tail) <= 127
    cta = bytearray(128)
    cta[0] = 2
    cta[1] = 3
    cta[2] = 4 + len(records)
    cta[3] = flags
    cta[4:127] = (records + tail).ljust(123, b"\x00")
    cta[127] = -sum(cta[:127]) & 0xFF
    return bytes(cta)


def _vsdb_14(dc=0x00, tmds_5mhz=33, flags8=0x00, latency=None, ilatency=None, hdmi_vics=(), three_d=False):
    payload = bytearray(b"\x03\x0c\x00\x10\x00")
    payload.append(dc)
    payload.append(tmds_5mhz)
    f8 = flags8
    if latency is not None:
        f8 |= 0x80
    if ilatency is not None:
        f8 |= 0x40
    if hdmi_vics or three_d:
        f8 |= 0x20
    payload.append(f8)
    if latency is not None:
        payload.extend(latency)
    if ilatency is not None:
        payload.extend(ilatency)
    if hdmi_vics or three_d:
        payload.append(0x80 if three_d else 0x00)
        payload.append(len(hdmi_vics) << 5)
        payload.extend(hdmi_vics)
    return bytes([(3 << 5) | len(payload)]) + bytes(payload)


def _make_1080p60_rgb_128():
    dtd_1080p60 = _dtd_bytes(14850, 1920, 280, 1080, 45, 88, 44, 4, 5)
    return _make_base_block(
        [dtd_1080p60],
        name="DELL 1080P",
        edid_minor=4,
        b0_20=0xA5,  # 8-bit digital
        b0_24=0x02,  # RGB 4:4:4 only
        established=(0x20, 0x00, 0x00),  # 640x480@60
        ext_count=0,
        range_limits=_range_desc(min_v=56, max_v=76, max_pclk_10mhz=17),
    )


def _make_1080p24_50_60_projector(video_latency_ms=40):
    dtd_1080p60 = _dtd_bytes(14850, 1920, 280, 1080, 45, 88, 44, 4, 5)
    b0 = _make_base_block([dtd_1080p60], name="BENQ 1080P", b0_24=0x0A, ext_count=1)
    vdb = bytes([0x40 | 6, 16 | 0x80, 31, 32, 4, 19, 1])
    aud = bytes.fromhex("23 09 07 07")
    lat = (video_latency_ms // 2 + 1, 1)
    vsdb = _vsdb_14(dc=0x30, tmds_5mhz=45, latency=lat)
    cta = _make_cta_block([vdb, aud, vsdb], flags=0x71)
    return b0 + cta


def _make_1440p60_monitor(with_high_refresh=False):
    # 2560x1440@60Hz CVT-RB: 241.5 MHz, 2560+160=2720, 1440+41=1481
    dtd_1440p60 = _dtd_bytes(24150, 2560, 160, 1440, 41, 48, 32, 3, 5)
    dtds = [dtd_1440p60]
    blocks = [
        bytes([0x40 | 3, 16, 4, 1]),
        _vsdb_14(dc=0x10, tmds_5mhz=60),
    ]
    if with_high_refresh:
        # 2560x1440@120Hz ~497.75 MHz
        dtds.append(_dtd_bytes(49775, 2560, 160, 1440, 82))
        blocks.append(bytes.fromhex("68 d8 5d c4 01 78 80 00 00"))
    b0 = _make_base_block(dtds, name="QHD 2560", b0_24=0x0A, ext_count=1)
    cta = _make_cta_block(blocks, flags=0x30)
    return b0 + cta


def _make_sony_4096_3840_projector(video_latency_ms=50):
    # Sony VPL projector: Block 0 has 3840x2160p60 and 1920x1080p60 DTDs,
    # while CTA SVD leads with 4096x2160 VICs (102, 101, 98, 218, 219) + HDMI_VIC 4.
    dtd_3840p60 = dv_edid.STANDARD_3840_DTDS[97]
    dtd_1080p60 = _dtd_bytes(14850, 1920, 280, 1080, 45)
    b0 = _make_base_block([dtd_3840p60, dtd_1080p60], name="SONY VPL", b0_24=0x0A, ext_count=1)
    # SVDs: 102(4096p60), 97(3840p60), 101(4096p50), 96(3840p50), 98(4096p24), 93(3840p24), 218(4096p100), 219(4096p120), 16(1080p60)
    svds = [102, 97, 101, 96, 98, 93, 218, 219, 16]
    vdb = bytes([0x40 | len(svds)] + svds)
    lat = (video_latency_ms // 2 + 1, 1)
    vsdb = _vsdb_14(dc=0x38, tmds_5mhz=60, latency=lat, hdmi_vics=(4, 1, 2, 3), three_d=True)
    hf = bytes.fromhex("68 d8 5d c4 01 78 80 03 00")
    clr = bytes.fromhex("e3 05 c0 80")  # BT2020_RGB | BT2020_YCC + DCI-P3
    hdr = bytes.fromhex("e6 06 04 01 78 5a 10")
    y420vdb = bytes([0xE3, 0x0E, 101, 96])
    y420cmdb = bytes([0xE3, 0x0F, 0x0F, 0x00])  # bits 0..3 -> svds 102,97,101,96
    cta = _make_cta_block([vdb, vsdb, hf, clr, hdr, y420vdb, y420cmdb], flags=0x71)
    return b0 + cta


def _make_multiblock_eeodb_4k(video_latency_ms=50):
    dtd_3840p60 = dv_edid.STANDARD_3840_DTDS[97]
    b0 = _make_base_block([dtd_3840p60], name="AVR+OLED", ext_count=1)
    # Block 1 has EEODB declaring 2 extensions (total 3 blocks = 384 bytes)
    eeodb = bytes.fromhex("e3 78 02 00")[:3]  # Wait: tag 7 len 3 -> 0xe3 0x78 0x02 0x00? EEODB length=3: header 0xe3, ext 0x78, count 0x02, reserved? No, len=2: 0xe2 0x78 0x02
    # Wait: normalize_edid checks data[130]>=7 and data[132:134]==b"\xe2\x78" -> count=data[134]
    eeodb = bytes.fromhex("e2 78 02")
    svds = [97, 96, 95, 93, 16, 31, 32]
    vdb = bytes([0x40 | len(svds)] + svds)
    # Large AVR audio block (10 SADs = 31 bytes)
    aud = bytes([0x20 | 30] + [0x09, 0x7F, 0x07] * 10)
    vsdb = _vsdb_14(dc=0x38, tmds_5mhz=60, latency=(video_latency_ms // 2 + 1, 1), hdmi_vics=(1, 2, 3))
    hf = bytes.fromhex("68 d8 5d c4 01 78 80 03 00")
    cta1 = _make_cta_block([eeodb, vdb, aud, vsdb, hf], flags=0x70)
    clr = bytes.fromhex("e3 05 c0 00")
    hdr = bytes.fromhex("e3 06 0c 01")
    dv = bytes.fromhex("eb 01 46 d0 00 44 00 82 58 98 aa 5c")
    cta2 = _make_cta_block([clr, hdr, dv], flags=0x70, dtds=[dv_edid.STANDARD_3840_DTDS[93]])
    return b0 + cta1 + cta2


class EdidSynthesisTests(unittest.TestCase):
    def test_1080p60_rgb8_128byte_monitor(self):
        sink = _make_1080p60_rgb_128()
        parsed = dv_edid.parse_sink_edid(sink)
        self.assertEqual(parsed["model"], "DELL 1080P")
        self.assertEqual(parsed["bit_depths"], [8])
        self.assertEqual(parsed["color_spaces"], {"rgb": True, "y444": False, "y422": False, "y420": False})
        self.assertFalse(parsed["supports_4k"])
        self.assertIsNone(parsed["video_latency_ms"])

        # All injections OFF: pure RGB 8-bit SDR, no 1080p24 fabrication, no 4K, 60 ms Video_Latency
        up_off = dv_edid.build_upstream_edid(sink, inject_dv=False, inject_hdr10=False, inject_hdr10plus=False)
        self.assertEqual(len(up_off), 256)
        dv_edid.checked(up_off)
        p_off = dv_edid.parse_sink_edid(up_off)
        self.assertEqual(p_off["bit_depths"], [8])
        self.assertEqual(p_off["color_spaces"], {"rgb": True, "y444": False, "y422": False, "y420": False})
        self.assertEqual(p_off["gamuts"], {"bt709": True, "bt2020_ycc": False, "bt2020_rgb": False, "dci_p3": False})
        self.assertFalse(any(p_off["hdr"].values()))
        self.assertNotIn(32, p_off["vics"])
        self.assertIn(16, p_off["vics"])
        self.assertFalse(p_off["supports_4k"])
        self.assertFalse(p_off["scdc_present"])
        self.assertEqual(p_off["video_latency_ms"], 60)

        # inject_dv=True without bluray compat: Y444+Y422, 10/12-bit, BT.2020, LLDV, no 4K, 176ms (175ms quantized), no SCDC
        up_dv = dv_edid.build_upstream_edid(sink, inject_dv=True, inject_hdr10=False, inject_hdr10plus=False)
        dv_edid.checked(up_dv)
        p_dv = dv_edid.parse_sink_edid(up_dv)
        self.assertTrue(p_dv["color_spaces"]["y444"] and p_dv["color_spaces"]["y422"])
        self.assertEqual(p_dv["bit_depths"], [8, 10, 12])
        self.assertTrue(p_dv["gamuts"]["bt2020_ycc"] and p_dv["gamuts"]["bt2020_rgb"])
        self.assertTrue(p_dv["hdr"]["dv"] and p_dv["hdr"]["dv_lldv"] and p_dv["hdr"]["dv_422_12bit"])
        self.assertFalse(p_dv["hdr"]["pq"])
        self.assertFalse(p_dv["hdr"]["hdr10plus"])
        self.assertFalse(p_dv["supports_4k"])
        self.assertFalse(p_dv["scdc_present"])
        self.assertGreaterEqual(p_dv["max_tmds_clock_mhz"], 225)
        self.assertLessEqual(p_dv["max_tmds_clock_mhz"], 300)
        self.assertEqual(p_dv["video_latency_ms"], 176)

        # bluray_1080p_hdr_compat=True with HDR10: adds ONLY VIC 93 (2160p24), never 2160p50/60, no Y420, no SCDC
        up_bd = dv_edid.build_upstream_edid(
            sink, inject_dv=False, inject_hdr10=True, inject_hdr10plus=False, bluray_1080p_hdr_compat=True
        )
        dv_edid.checked(up_bd)
        p_bd = dv_edid.parse_sink_edid(up_bd)
        self.assertIn(93, p_bd["svd_vics"])
        self.assertFalse(any(v in p_bd["vics"] for v in (94, 95, 96, 97, 101, 102)))
        self.assertFalse(p_bd["color_spaces"]["y420"])
        self.assertFalse(p_bd["scdc_present"])
        self.assertTrue(p_bd["hdr"]["pq"] and not p_bd["hdr"]["hdr10plus"] and not p_bd["hdr"]["dv"])
        self.assertEqual(p_bd["max_tmds_clock_mhz"], 300)

        # bluray_1080p_hdr_compat=True with all injections OFF must NOT add VIC 93
        up_bd_off = dv_edid.build_upstream_edid(
            sink, inject_dv=False, inject_hdr10=False, inject_hdr10plus=False, bluray_1080p_hdr_compat=True
        )
        self.assertNotIn(93, dv_edid.parse_sink_edid(up_bd_off)["vics"])

    def test_1080p24_projector_and_latency_addition(self):
        sink = _make_1080p24_50_60_projector(video_latency_ms=40)
        up_hdr10plus = dv_edid.build_upstream_edid(
            sink, inject_dv=False, inject_hdr10=False, inject_hdr10plus=True
        )
        dv_edid.checked(up_hdr10plus)
        p = dv_edid.parse_sink_edid(up_hdr10plus)
        self.assertEqual(p["svd_vics"], [16, 31, 32, 4, 19, 1])
        self.assertTrue(p["hdr"]["pq"] and p["hdr"]["hdr10plus"])
        self.assertFalse(p["hdr"]["dv"])
        self.assertFalse(p["scdc_present"])
        # 175 + 40 = 215 -> round(215/2)+1 = 109 -> (109-1)*2 = 216
        self.assertEqual(p["video_latency_ms"], 216)

        up_passthru = dv_edid.build_upstream_edid(
            sink, inject_dv=False, inject_hdr10=False, inject_hdr10plus=False
        )
        self.assertEqual(dv_edid.parse_sink_edid(up_passthru)["video_latency_ms"], 100)  # 60 + 40

        up_override = dv_edid.build_upstream_edid(
            sink, inject_dv=True, inject_hdr10=False, inject_hdr10plus=False, video_latency_ms=224
        )
        self.assertEqual(dv_edid.parse_sink_edid(up_override)["video_latency_ms"], 224)

    def test_2k_2560x1440_capping_and_high_refresh(self):
        sink_60 = _make_1440p60_monitor(with_high_refresh=False)
        up_60 = dv_edid.build_upstream_edid(sink_60, inject_dv=True, inject_hdr10=True, inject_hdr10plus=False)
        dv_edid.checked(up_60)
        p = dv_edid.parse_sink_edid(up_60)
        self.assertEqual((p["dtds"][0]["width"], p["dtds"][0]["height"]), (2560, 1440))
        self.assertEqual(p["svd_vics"], [16, 4, 1])
        self.assertFalse(p["supports_4k"])
        self.assertFalse(p["scdc_present"])
        self.assertEqual(p["max_tmds_clock_mhz"], 300)

        sink_120 = _make_1440p60_monitor(with_high_refresh=True)
        up_120 = dv_edid.build_upstream_edid(sink_120, inject_dv=False, inject_hdr10=True, inject_hdr10plus=False)
        dv_edid.checked(up_120)
        p120 = dv_edid.parse_sink_edid(up_120)
        self.assertTrue(p120["scdc_present"])
        self.assertEqual(p120["max_tmds_clock_mhz"], 600)

    def test_sony_4096_plus_3840_strips_dci_4096_and_remaps_vsdb_and_y420(self):
        sink = _make_sony_4096_3840_projector(video_latency_ms=50)
        p_sink = dv_edid.parse_sink_edid(sink)
        self.assertTrue(p_sink["supports_4k"] and p_sink["supports_4096"])
        self.assertTrue(p_sink["gamuts"]["dci_p3"])
        self.assertEqual(p_sink["hdmi_vics"], [4, 1, 2, 3])

        up = dv_edid.build_upstream_edid(sink, inject_dv=True, inject_hdr10=False, inject_hdr10plus=False)
        dv_edid.checked(up)
        p_up = dv_edid.parse_sink_edid(up)
        self.assertTrue(p_up["supports_4k"])
        self.assertFalse(p_up["supports_4096"])
        # Preferred DTD must now be 3840x2160, and 4096x2160 completely gone
        self.assertEqual((p_up["dtds"][0]["width"], p_up["dtds"][0]["height"]), (3840, 2160))
        self.assertFalse(any(d["width"] == 4096 for d in p_up["dtds"]))
        self.assertFalse(any(v in dv_edid.DCI_4096_VICS for v in p_up["vics"]))
        # HDMI_VIC 4 removed, 1..3 retained, and latency inserted BEFORE HDMI_Video_present
        self.assertEqual(p_up["hdmi_vics"], [1, 2, 3])
        self.assertEqual(p_up["video_latency_ms"], 224)  # 175 + 50 = 225 -> round(112.5)+1=113 -> 224
        # Y420CMDB remapped to surviving 97 and 96 only
        self.assertEqual(set(p_up["y420_vics"]), {97, 96})
        self.assertTrue(p_up["scdc_present"])
        self.assertEqual(p_up["max_tmds_clock_mhz"], 600)
        # Ensure nac-lipsync sink_latency reads our injected VSDB identically
        lipsync = _load_lipsync_module()
        self.assertEqual(lipsync.sink_latency(up, False), 224)
        self.assertEqual(lipsync.sink_latency(up, True), 224)
        # Backward compatibility of backend.sink_capabilities
        caps_up = backend.sink_capabilities(up)
        self.assertTrue({"DV", "LLDV", "DV 422 12-bit", "PQ", "BT.2020", "BT.2020 YCC", "BT.2020 RGB", "Deep Color 36"} <= caps_up)

    def test_pure_dci_4096_only_not_bridged(self):
        dtd_2048p24 = _dtd_bytes(14850, 2048, 250, 1080, 45)
        b0 = _make_base_block([dtd_2048p24], name="DCI ONLY", ext_count=1)
        cta = _make_cta_block([bytes([0x40 | 1, 98]), _vsdb_14(hdmi_vics=(4,))])
        sink = b0 + cta
        up = dv_edid.build_upstream_edid(sink, inject_dv=False, inject_hdr10=False, inject_hdr10plus=False)
        p = dv_edid.parse_sink_edid(up)
        self.assertTrue(p["supports_4096"])
        self.assertFalse(p["supports_4k"])

    def test_multiblock_eeodb_fits_256_bytes(self):
        sink = _make_multiblock_eeodb_4k(video_latency_ms=50)
        p_sink = dv_edid.parse_sink_edid(sink)
        self.assertEqual(p_sink["blocks"], 3)
        up = dv_edid.build_upstream_edid(sink, inject_dv=True, inject_hdr10=False, inject_hdr10plus=True)
        dv_edid.checked(up)
        p_up = dv_edid.parse_sink_edid(up)
        self.assertEqual(p_up["blocks"], 2)
        self.assertTrue(p_up["hdr"]["dv"] and p_up["hdr"]["pq"] and p_up["hdr"]["hdr10plus"])
        self.assertEqual(p_up["video_latency_ms"], 224)


class RuntimeAndUiTests(unittest.TestCase):
    def test_dv_edid_override_flow_and_compat_switch(self):
        sink = _make_1080p60_rgb_128()
        fallback = _make_multiblock_eeodb_4k(0)[:256]
        # Build clean 256-byte banks for mock RX
        bank0 = dv_edid.build_upstream_edid(_make_1080p24_50_60_projector(0))
        bank1 = dv_edid.build_upstream_edid(_make_1080p24_50_60_projector(0))
        current_banks = [bank0, bank1]
        current_sel = [0]

        def fake_snapshot():
            return current_banks[current_sel[0] & 1]

        def fake_load(profiles):
            current_banks[:] = [bytes(p) for p in profiles]

        def fake_select(val):
            current_sel[0] = val

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            journal = tmp_path / "journal.json"
            cfg = tmp_path / "config"
            with patch.object(dv_edid, "JOURNAL", journal), \
                 patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(dv_edid, "selector", side_effect=lambda: current_sel[0]), \
                 patch.object(dv_edid, "select", side_effect=fake_select), \
                 patch.object(dv_edid, "snapshot", side_effect=fake_snapshot), \
                 patch.object(dv_edid, "load_banks", side_effect=fake_load):
                dv_edid.update_override("follow", None, lambda: sink)
                self.assertEqual(dv_edid.status(), "off")
                self.assertFalse(dv_edid.parse_sink_edid(current_banks[0])["supports_4k"])

                dv_edid.set_hdr("hdr10", True, lambda: sink)
                self.assertNotIn(93, dv_edid.parse_sink_edid(current_banks[0])["svd_vics"])

                backend.set_bluray_1080p_hdr_compat(True)
                dv_edid.update_override("follow", None, lambda: sink)
                self.assertIn(93, dv_edid.parse_sink_edid(current_banks[0])["svd_vics"])

                backend.set_bluray_1080p_hdr_compat(False)
                dv_edid.update_override("follow", None, lambda: sink)
                self.assertNotIn(93, dv_edid.parse_sink_edid(current_banks[0])["svd_vics"])

    def test_backend_delay_summary_and_translations(self):
        sink = _make_1080p24_50_60_projector(video_latency_ms=50)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lipsync_json = tmp_path / "nac-lipsync.json"
            journal = tmp_path / "journal.json"
            with patch.object(backend, "LIPSYNC_STATUS", lipsync_json), \
                 patch.object(backend, "CONFIG_DIR", tmp_path / "cfg"), \
                 patch.object(dv_edid, "JOURNAL", journal), \
                 patch.object(backend, "display_route", return_value="原生直通"), \
                 patch.object(backend, "mapping_requested", return_value=False), \
                 patch.object(backend, "downstream_edid", return_value=sink):
                summary = backend.lipsync_delay_summary()
                self.assertEqual(summary["cube_latency_ms"], 60)
                self.assertEqual(summary["sink_latency_ms"], 50)
                self.assertEqual(summary["recommended_player_delay_ms"], 110)
                self.assertEqual(summary["text"], "110 ms (NAC 60 + 显示 50)")
                self.assertEqual(ui_language.translate(summary["text"], "en"), "110 ms (NAC 60 + Display 50)")

                # With DV injection active, idle baseline switches to 175 ms
                journal.write_text(json.dumps({"phase": "on", "profile": "ll422"}))
                summary2 = backend.lipsync_delay_summary()
                self.assertEqual(summary2["cube_latency_ms"], 175)
                self.assertEqual(summary2["recommended_player_delay_ms"], 225)
                self.assertEqual(summary2["text"], "225 ms (NAC 175 + 显示 50)")
                self.assertEqual(ui_language.translate(summary2["text"], "en"), "225 ms (NAC 175 + Display 50)")

                # Live measurement from nac-lipsync.json overrides baseline when route matches
                lipsync_json.write_text(json.dumps({
                    "enabled": True, "live": True, "route": "mapped-ll422",
                    "cube_latency_ms": 179, "sink_latency_ms": 50, "recommended_player_delay_ms": 229,
                }))
                with patch.object(backend, "display_route", return_value="81³ 映射"):
                    summary3 = backend.lipsync_delay_summary()
                    self.assertTrue(summary3["live"])
                    self.assertEqual(summary3["recommended_player_delay_ms"], 229)

            self.assertEqual(ui_language.translate("碟机 1080p HDR 兼容", "en"), "BD 1080p HDR Compat")
            self.assertEqual(ui_language.translate("建议前端音频延迟", "en"), "Suggested Audio Delay")
            self.assertEqual(
                ui_language.translate("175 ms (NAC 175 + 显示 未声明)", "en"),
                "175 ms (NAC 175 + Display Unspecified)",
            )
            self.assertEqual(ui_language.translate("显示设备声明", "en"), "Display Capabilities")

    def test_console_server_actions_and_snapshot(self):
        spec = importlib.util.spec_from_file_location("console_server", HERE / "lan-console/console-server.py")
        web = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(web)
        sink = _make_1080p24_50_60_projector(video_latency_ms=50)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg"
            with patch.object(backend, "CONFIG_DIR", cfg), \
                 patch.object(backend, "downstream_edid", return_value=sink), \
                 patch.object(web, "backend", backend, create=True), \
                 patch.object(web, "dv_edid") as mock_edid, \
                 patch.object(web, "ui_language", ui_language, create=True), \
                 patch.object(web, "ui_status", create=True) as mock_status, \
                 patch.object(web, "field_log", create=True) as mock_log, \
                 patch.object(web, "resources", create=True) as mock_res, \
                 patch.object(web, "OPTIONS", {}, create=True), \
                 patch.object(web, "RELEASE", HERE, create=True), \
                 patch.object(web, "session", return_value=False):
                mock_edid.test_state.return_value = {"phase": "off", "profile": None}
                mock_edid.read_state.return_value = {}
                mock_edid.manual_capability.return_value = "available"
                mock_status.network_status.return_value = "Wi-Fi 192.168.1.2"
                mock_status.panel_visible.return_value = True
                mock_log.recording.return_value = True
                mock_res.sample.return_value = {}

                # Toggle bluray-1080p-hdr-compat ON -> updates config & triggers update_override("follow", ...)
                self.assertTrue(web.apply({"action": "bluray-1080p-hdr-compat", "value": True})["ok"])
                self.assertTrue(backend.bluray_1080p_hdr_compat_enabled())
                mock_edid.update_override.assert_called_once_with("follow", None, backend.downstream_edid)

                # Rollback if EDID resynthesis raises
                mock_edid.update_override.side_effect = ValueError("EDID fail")
                with self.assertRaises(ValueError):
                    web.apply({"action": "bluray-1080p-hdr-compat", "value": False})
                self.assertTrue(backend.bluray_1080p_hdr_compat_enabled())

                # Snapshot exposes bluray1080pHdrCompat & lipsyncDelay
                with patch.object(backend, "display_route", return_value="原生直通"), \
                     patch.object(backend, "status", return_value=[("HDMI 输入", "等待信号")]), \
                     patch.object(backend, "edid_status", return_value=[("末端设备", "BENQ 1080P", None)]), \
                     patch.object(backend, "mapping_available", return_value=False), \
                     patch.object(backend, "mapping_requested", return_value=False), \
                     patch.object(backend, "calibration_path", side_effect=ValueError("skip")), \
                     patch.object(backend, "LIPSYNC_STATUS", Path(tmp) / "missing.json"):
                    snap = web.snapshot()
                    self.assertTrue(snap["bluray1080pHdrCompat"])
                    self.assertEqual(snap["lipsyncDelay"]["sink_latency_ms"], 50)
                    self.assertEqual(snap["lipsyncDelay"]["recommended_player_delay_ms"], 110)

    def test_settings_and_overlay_rows_without_pil(self):
        fake_pil = types.ModuleType("PIL")
        for sub in ("Image", "ImageDraw", "ImageFont"):
            setattr(fake_pil, sub, types.SimpleNamespace())
        with patch.dict(sys.modules, {"PIL": fake_pil, "PIL.Image": fake_pil.Image, "PIL.ImageDraw": fake_pil.ImageDraw, "PIL.ImageFont": fake_pil.ImageFont}):
            settings_mod = importlib.import_module("settings")
            importlib.reload(settings_mod)
            dummy = object.__new__(settings_mod.Settings)
            dummy.tab = 1
            dummy.index = 0
            dummy.in_list = False
            dummy.detail = None
            dummy.picker = None
            dummy.switch_choice = None
            dummy.work = None
            dummy.bt_scan = None
            dummy.message = ""
            dummy.edid_state = {"hdr10": {"capability": "available", "enabled": False}, "hdr10plus": {"capability": "available", "enabled": False}}
            dummy.edid_control = lambda: (settings_mod.EDID_SWITCH, "关闭", "edid_switch")
            dummy.locale = "zh-CN"

            with tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "cfg"
                with patch.object(backend, "CONFIG_DIR", cfg), \
                     patch.object(settings_mod, "video_rows", return_value=[("映射开关", "原生直通", "bypass_only")]), \
                     patch.object(settings_mod, "status", return_value=[("HDMI 输入", "等待信号"), ("当前画面", "NIGHT ARC 系统设置")]), \
                     patch.object(settings_mod, "edid_status", return_value=[("末端设备", "BENQ", None), ("EDID", "已校验 · 256 字节", None)]), \
                     patch.object(settings_mod, "display_route", return_value="原生直通"), \
                     patch.object(backend, "display_route", return_value="原生直通"), \
                     patch.object(backend, "downstream_edid", side_effect=ValueError("末端未连接")), \
                     patch.object(backend, "LIPSYNC_STATUS", Path(tmp) / "missing.json"):
                    dummy.reload()
                    labels = [r[0] for r in dummy.rows]
                    self.assertIn(settings_mod.BD_COMPAT_SWITCH, labels)
                    self.assertIn(settings_mod.SYNC_SWITCH, labels)
                    dummy.tab = 0
                    overview = dict((k, v) for k, v, _ in dummy.overview_rows())
                    self.assertIn("建议前端音频延迟", overview)
                    self.assertIn("NAC 60", overview["建议前端音频延迟"])

                    # Also verify Overlay draw and hint text generation
                    drawn_texts = []
                    class _FakeFont:
                        def getlength(self, text):
                            return len(str(text)) * 6
                        def getbbox(self, text):
                            return (0, 0, max(1, len(str(text)) * 6), 14)
                    class _FakeChannel:
                        def getbbox(self):
                            return (0, 0, 10, 10)
                    class _FakeImg:
                        def __init__(self, w, h):
                            self.width, self.height = w, h
                        def getchannel(self, _):
                            return _FakeChannel()
                        def crop(self, _):
                            return self
                        def resize(self, sz, _):
                            return _FakeImg(*sz)
                        def alpha_composite(self, *a):
                            pass
                        def paste(self, *a):
                            pass
                        def tobytes(self, *a):
                            return b"\x00" * (self.width * self.height * 4)
                    class _FakeDraw:
                        def text(self, pos, s, **kwargs):
                            drawn_texts.append(s)
                        def rectangle(self, *a, **kwargs):
                            pass
                        def textbbox(self, *a, **kwargs):
                            return (0, 0, 40, 16)
                    fake_pil.Image.new = lambda mode, sz, color=None: _FakeImg(*sz)
                    fake_pil.Image.Resampling = types.SimpleNamespace(LANCZOS=1)
                    fake_pil.ImageDraw.Draw = lambda im: _FakeDraw()
                    overlay_mod = importlib.import_module("overlay")
                    importlib.reload(overlay_mod)
                    ov = object.__new__(overlay_mod.Overlay)
                    ov.tab = 0
                    ov.index = 0
                    ov.in_list = False
                    ov.detail = None
                    ov.picker = None
                    ov.pending = None
                    ov.edit = None
                    ov.switch_choice = None
                    ov.work = None
                    ov.bt_scan = None
                    ov.message = ""
                    ov.locale = "zh-CN"
                    ov.web_hidden = False
                    ov.scale = 1
                    ov.w, ov.h, ov.paint_width, ov.paint_height, ov.pitch, ov.x, ov.y = 1632, 528, 1632, 528, 1632 * 4, 0, 0
                    ov.fb = bytearray(ov.w * ov.h * 4)
                    ov.font = {16: _FakeFont(), 18: _FakeFont(), 19: _FakeFont(), 22: _FakeFont()}
                    ov.arc = _FakeImg(20, 20)
                    ov.usage_bar_left = 200
                    ov.input_gamut = lambda _: b"BT.709"
                    ov.usage_rows = lambda: ()
                    ov.edid_state = dummy.edid_state
                    ov.edid_control = dummy.edid_control
                    ov.rows = ov.overview_rows()
                    ov.draw()
                    self.assertTrue(any("建议前端音频延迟" in t for t in drawn_texts))

                    # Check Picture tab hints for BD compat and CEC lipsync
                    ov.tab = 1
                    ov.in_list = True
                    ov.reload()
                    drawn_texts.clear()
                    ov.index = next(i for i, r in enumerate(ov.rows) if r[2] == "bluray-1080p-hdr-compat")
                    ov.draw()
                    self.assertTrue(any("2160p24" in t for t in drawn_texts))
                    drawn_texts.clear()
                    ov.index = next(i for i, r in enumerate(ov.rows) if r[2] == "cec-lipsync")
                    ov.draw()
                    self.assertTrue(any("建议前端音频延迟" in t for t in drawn_texts))

    def test_lipsync_status_json_write_and_read(self):
        lipsync = _load_lipsync_module()
        with tempfile.TemporaryDirectory() as tmp:
            status_path = Path(tmp) / "nac-lipsync.json"
            lipsync.write_lipsync_status({
                "enabled": True,
                "live": True,
                "route": "mapped-ll422",
                "cube_latency_ms": 175,
                "sink_latency_ms": 50,
                "recommended_player_delay_ms": 225,
                "cec_reported_ms": 224,
            }, path=status_path)
            with patch.object(backend, "LIPSYNC_STATUS", status_path), \
                 patch.object(backend, "display_route", return_value="81³ 映射"):
                summary = backend.lipsync_delay_summary()
                self.assertEqual(summary["cube_latency_ms"], 175)
                self.assertEqual(summary["sink_latency_ms"], 50)
                self.assertEqual(summary["recommended_player_delay_ms"], 225)
                self.assertTrue(summary["live"])

    def test_tvled_v2_vsvdb_3tier_and_dvfix_session_override(self):
        base_4k = _make_sony_4096_3840_projector()
        # Verify byte-for-byte parity between runtime/dv_edid.py and lan-console/dv_edid.py
        self.assertEqual(
            (HERE / "dv_edid.py").read_bytes(),
            (HERE / "lan-console/dv_edid.py").read_bytes(),
        )
        # Exact 12-byte Dolby V2 VSVDB (0xeb = Extended Tag len 11, OUI 00-D0-46, V2 + DM v4.x + Standard & LL 422 12-bit)
        v2_block = dv_edid.manual_tvled_dolby_block(base_4k)
        self.assertEqual(len(v2_block), 12)
        self.assertEqual(v2_block[:8], bytes.fromhex("eb0146d0004919fa"))
        self.assertEqual(v2_block[5] >> 5, 2)       # VSVDB v2
        self.assertEqual(v2_block[7] & 0x03, 0x02)  # Interface = 2 (Standard TV-Led + Low-Latency 4:2:2 12-bit)

        tvled_edid = dv_edid.build_upstream_edid(base_4k, inject_dv="tvled")
        dv_edid.checked(tvled_edid)
        p_tv = dv_edid.parse_sink_edid(tvled_edid)
        self.assertTrue(p_tv["hdr"]["dv"] and p_tv["hdr"]["dv_lldv"] and p_tv["hdr"]["dv_422_12bit"])
        self.assertEqual(dv_edid.dolby_payload(tvled_edid)[2] & 0x03, 0x02)

        ll_edid = dv_edid.build_upstream_edid(base_4k, inject_dv="ll422")
        dv_edid.checked(ll_edid)
        self.assertEqual(dv_edid.dolby_payload(ll_edid)[2] & 0x03, 0x00)  # Low-Latency only

        bank0 = dv_edid.build_upstream_edid(base_4k)
        current_banks = [bank0, bank0]
        current_sel = [0]
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            journal = td / "journal.json"
            dvfix = td / "dvfix-override"
            prefs_dir = td / "screen-prefs"
            prefs_dir.mkdir(parents=True)
            with patch.object(dv_edid, "JOURNAL", journal), \
                 patch.object(dv_edid, "DVFIX_OVERRIDE", dvfix), \
                 patch.object(dv_edid, "SCREEN_PREFS_DIR", prefs_dir), \
                 patch.object(backend, "CONFIG_DIR", td / "cfg"), \
                 patch.object(dv_edid, "selector", side_effect=lambda: current_sel[0]), \
                 patch.object(dv_edid, "select", side_effect=lambda v: current_sel.__setitem__(0, v)), \
                 patch.object(dv_edid, "snapshot", side_effect=lambda: current_banks[current_sel[0] & 1]), \
                 patch.object(dv_edid, "load_banks", side_effect=lambda p: current_banks.__setitem__(slice(None), [bytes(x) for x in p])):
                # off -> tvled -> ll422 -> tvled direct switching
                dv_edid.set_profile("tvled", lambda: base_4k)
                self.assertEqual(dv_edid.test_state()["profile"], "tvled")
                self.assertEqual(dv_edid.test_state()["effectiveProfile"], "tvled")
                self.assertEqual(dv_edid.load_screen_prefs(base_4k)["profile"], "tvled")
                self.assertEqual(dv_edid.dolby_payload(current_banks[0])[2] & 0x03, 0x02)

                dv_edid.set_profile("ll422", lambda: base_4k)
                self.assertEqual(dv_edid.test_state()["profile"], "ll422")
                self.assertEqual(dv_edid.dolby_payload(current_banks[0])[2] & 0x03, 0x00)

                dv_edid.set_profile("tvled", lambda: base_4k)
                self.assertEqual(dv_edid.dolby_payload(current_banks[0])[2] & 0x03, 0x02)

                # Non-destructive DVFIX session wire fallback: rewrites wire to LL-only while stored pref stays tvled
                dvfix.write_text("ll422\n")
                dv_edid.update_override("follow", None, lambda: base_4k)
                ts_fix = dv_edid.test_state()
                self.assertEqual(ts_fix["profile"], "tvled")
                self.assertEqual(ts_fix["effectiveProfile"], "ll422")
                self.assertTrue(ts_fix["dvfixActive"])
                self.assertEqual(dv_edid.load_screen_prefs(base_4k)["profile"], "tvled")
                self.assertEqual(dv_edid.dolby_payload(current_banks[0])[2] & 0x03, 0x00)

                # Clearing DVFIX restores V2 Standard + LL on the wire automatically
                dvfix.unlink()
                dv_edid.update_override("follow", None, lambda: base_4k)
                ts_clr = dv_edid.test_state()
                self.assertEqual(ts_clr["effectiveProfile"], "tvled")
                self.assertFalse(ts_clr["dvfixActive"])
                self.assertEqual(dv_edid.dolby_payload(current_banks[0])[2] & 0x03, 0x02)


if __name__ == "__main__":
    unittest.main()
