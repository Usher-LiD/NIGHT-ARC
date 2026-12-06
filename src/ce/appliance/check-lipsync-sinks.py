"""Offline regression for changing HDMI sinks during dynamic latency tracking."""
from pathlib import Path
import os
import runpy
import socket
import time
import unittest


HERE = Path(__file__).resolve().parent
controller = runpy.run_path(str(HERE / "nac-lipsync.py"))
sink_latency = controller["sink_latency"]
target_ms = controller["target_ms"]
PHILIPS = (HERE.parent / "edid-candidate/sink-27M2N6800ML.bin").read_bytes()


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


if __name__ == "__main__":
    unittest.main()
