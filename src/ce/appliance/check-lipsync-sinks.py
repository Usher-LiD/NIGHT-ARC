"""Offline regression for changing HDMI sinks during dynamic latency tracking."""
from pathlib import Path
import os
import runpy
import socket
import sys
import time
import unittest


HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "nac-lipsync.py"
if not SCRIPT.exists():
    SCRIPT = HERE.parent.parent / "runtime/nac-lipsync.py"
if str(SCRIPT.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT.parent))
controller = runpy.run_path(str(SCRIPT))
sink_latency = controller["sink_latency"]
target_ms = controller["target_ms"]
requested_for = controller["requested_for"]
latency_breakdown = controller["latency_breakdown"]


def _fallback_edid():
    base = bytearray(128)
    base[:8] = bytes.fromhex("00ffffffffffff00")
    base[18:21] = bytes((1, 3, 0x80))
    base[126] = 1
    base[127] = -sum(base[:127]) % 256
    cta = bytearray(128)
    vsdb = bytes.fromhex("67 03 0c 00 10 00 b8 3c")
    cta[:4] = bytes((2, 3, 4 + len(vsdb), 0x30))
    cta[4:4 + len(vsdb)] = vsdb
    cta[127] = -sum(cta[:127]) % 256
    return bytes(base + cta)


PHILIPS_PATH = HERE.parent / "edid-candidate/sink-27M2N6800ML.bin"
PHILIPS = PHILIPS_PATH.read_bytes() if PHILIPS_PATH.exists() else _fallback_edid()


def example_sink(progressive, interlaced=None):
    base = bytearray(PHILIPS[:128])
    base[126] = 1
    base[127] = -sum(base[:127]) % 256
    data = bytearray.fromhex("03 0c 00 10 00 00 00 80")
    data.extend((progressive, 1))
    if interlaced is not None:
        data[7] |= 0x40
        data.extend((interlaced, 1))
    cta = bytearray(128)
    cta[:5] = bytes((2, 3, 5 + len(data), 0, 0x60 | len(data)))
    cta[5:5+len(data)] = data
    cta[-1] = -sum(cta[:-1]) % 256
    return bytes(base + cta)


class SinkChange(unittest.TestCase):
    def test_actual_and_declared_latency(self):
        self.assertIsNone(sink_latency(PHILIPS, False))
        for code, ms in ((0, None), (1, 0), (16, 30), (251, 500), (252, None), (255, None)):
            self.assertEqual(sink_latency(example_sink(code), False), ms)
        self.assertEqual(sink_latency(example_sink(16), True), 30)
        self.assertEqual(sink_latency(example_sink(16, 31), True), 60)
        self.assertEqual(sink_latency(example_sink(16, 31), False), 30)
        self.assertRaises(ValueError, sink_latency, PHILIPS[:-128], False)

    def test_one_cube_profile_across_displays(self):
        output = controller["Output"]("screen-a", 0x2000, "3840x2160p24hz", "SDR", "BT.2020", "10-bit", 30)
        route = "mapped-ll422"
        key = "|".join((*output[2:6], route))
        profile = {"cube": {key: 8}}
        other = output._replace(sink="screen-b", edid_latency_ms=60)
        for endpoint in (output, other):
            for observed in (121.508, 163.224):
                self.assertAlmostEqual(target_ms(profile, endpoint, route, observed, False),
                                       observed + 8 + endpoint.edid_latency_ms)
        self.assertEqual(target_ms({}, other, route, 120, False), 180)
        self.assertEqual(target_ms(profile, other, "native-dvhdmiin", 120, False), 180)
        unknown = other._replace(edid_latency_ms=None)
        self.assertIsNone(target_ms(profile, unknown, route, 120, False))
        self.assertEqual(target_ms(profile, unknown, route, 120, False, 42), 170)
        self.assertEqual(target_ms(profile, unknown, route, 120, True), 120)
        profile["screen-b"] = {key: 44}
        self.assertEqual(target_ms(profile, other, route, 120, False), 164)

    def test_missing_total_preserves_wire_silence(self):
        sent = []
        reporter = controller["Reporter"](sent.append)
        for value in (None, -1, 501, float("nan")):
            self.assertIsNone(reporter.update(None, value))
        self.assertEqual(sent, [])

    def test_a1h_query_and_display_update(self):
        output = controller["Output"]("display", 0x2100, "3840x2160p24hz", "SDR", "BT.2020", "12-bit", 30)
        bus = controller["CecBus"]()
        wire, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        with wire, peer:
            bus.fd = os.dup(wire.fileno())
            self.addCleanup(bus.close)
            bus.last_check = time.monotonic()
            self.assertTrue(bus.poll(output))
            self.assertEqual(peer.recv(16), bytes.fromhex("ff a7 00 00"))
            reporter = controller["Reporter"](bus.send)
            initial = target_ms({}, output, "mapped-ll422", 100, False, bus.display_ms)
            reporter.update(output, initial)
            self.assertEqual(peer.recv(16), bytes.fromhex("ff a8 21 00 42 00"))
            self.assertIsNone(reporter.update(output, initial))
            peer.send(bytes.fromhex("5f a7 21 00"))
            bus.poll(output)
            self.assertTrue(bus.requested)
            reporter.update(output, initial, bus.requested)
            self.assertEqual(peer.recv(16), bytes.fromhex("ff a8 21 00 42 00"))
            bus.requested = False
            peer.send(bytes.fromhex("0f a8 00 00 15 00"))
            peer.send(bytes.fromhex("ff a8 21 00 42 00"))
            bus.poll(output)
            self.assertEqual(bus.display_ms, 40)
            actual = target_ms({}, output, "mapped-ll422", 100, False, bus.display_ms)
            reporter.update(output, actual)
            self.assertEqual(peer.recv(16), bytes.fromhex("ff a8 21 00 47 00"))
            bus.poll(output._replace(sink="other-display"))
            self.assertIsNone(bus.display_ms)

    def test_a7_root_and_parameterless_queries(self):
        self.assertTrue(requested_for(bytes.fromhex("5f a7 21 00"), 0x2100))
        self.assertTrue(requested_for(bytes.fromhex("5f a7 00 00"), 0x2100))
        self.assertTrue(requested_for(bytes.fromhex("5f a7"), 0x2100))
        self.assertFalse(requested_for(bytes.fromhex("5f a7 11 00"), 0x2100))
        self.assertFalse(requested_for(bytes.fromhex("50 a7 00 00"), 0x2100))

        output = controller["Output"]("display", 0x2100, "3840x2160p24hz", "SDR", "BT.2020", "12-bit", 50)
        bus = controller["CecBus"]()
        wire, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        with wire, peer:
            bus.fd = os.dup(wire.fileno())
            self.addCleanup(bus.close)
            bus.last_check = time.monotonic()
            self.assertTrue(bus.poll(output))
            self.assertEqual(peer.recv(16), bytes.fromhex("ff a7 00 00"))
            reporter = controller["Reporter"](bus.send)
            info = latency_breakdown({}, output, "mapped-ll422", 175, False, bus.display_ms)
            self.assertEqual(info["cube_latency_ms"], 175)
            self.assertEqual(info["sink_latency_ms"], 50)
            self.assertEqual(info["recommended_player_delay_ms"], 225)
            reporter.update(output, info["target_ms"])
            expected_reply = peer.recv(16)
            self.assertEqual(expected_reply[:4], bytes.fromhex("ff a8 21 00"))

            # Yamaha/Sony/Pioneer/Onkyo root query (0.0.0.0)
            peer.send(bytes.fromhex("5f a7 00 00"))
            bus.poll(output)
            self.assertTrue(bus.requested)
            self.assertIsNotNone(reporter.update(output, info["target_ms"], bus.requested))
            self.assertEqual(peer.recv(16), expected_reply)
            bus.requested = False

            # Parameterless 0xA7 query
            peer.send(bytes.fromhex("5f a7"))
            bus.poll(output)
            self.assertTrue(bus.requested)
            self.assertIsNotNone(reporter.update(output, info["target_ms"], bus.requested))
            self.assertEqual(peer.recv(16), expected_reply)
            bus.requested = False

            # Query addressed to another physical address must be ignored
            peer.send(bytes.fromhex("5f a7 11 00"))
            bus.poll(output)
            self.assertFalse(bus.requested)


if __name__ == "__main__":
    unittest.main()
