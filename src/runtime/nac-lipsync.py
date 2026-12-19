"""Follow stable T7 video latency independently of the display thread."""
import argparse
from collections import deque
from functools import lru_cache
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import socket
import statistics
import struct
import time
from typing import NamedTuple, Optional

from dv_edid import cta_blocks
import backend
from backend import CONFIG_DIR, cec_lipsync_enabled


VIDEO = Path("/sys/class/video")
TX = Path("/sys/class/amhdmitx/amhdmitx0")
CEC = Path("/sys/class/aocec")
POLICY = Path("/sys/module/aml_media/parameters/hdr_policy")
VPP_STATUS = Path("/sys/class/amvecm/nac_vpp_status")
RUNDIR = Path("/run/nac-lipsync")
LIPSYNC_STATUS = Path("/run/nac-lipsync.json")
SAMPLE = struct.Struct("=5Q")


def read(path):
    return path.read_text().strip()


class Output(NamedTuple):
    sink: str
    address: int
    timing: str
    eotf: str
    gamut: str
    depth: str
    edid_latency_ms: Optional[int]


@lru_cache(maxsize=8)
def sink_latency(edid, interlaced):
    if (len(edid) < 128 or edid[:8] != bytes.fromhex("00ffffffffffff00")
            or len(edid) % 128
            or any(sum(edid[i:i+128]) % 256 for i in range(0, len(edid), 128))):
        raise ValueError("Invalid downstream EDID")
    extensions = edid[126]
    first_cta = edid[128:256]
    if (extensions == 1 and first_cta[:2] == bytes((2, 3)) and first_cta[2] >= 7
            and first_cta[4:6] == bytes.fromhex("e278") and first_cta[6] > 1):
        extensions = first_cta[6]
    if len(edid) != 128 * (extensions + 1):
        raise ValueError("Incomplete downstream EDID")
    values = set()
    for offset in range(128, len(edid), 128):
        cta = edid[offset:offset+128]
        if cta[0] != 2 or cta[1] < 3 or cta[2] == 0:
            continue
        for block in cta_blocks(cta):
            if block[0] >> 5 != 3 or block[1:4] != bytes.fromhex("030c00"):
                continue
            if len(block) < 11 or not block[8] & 0x80:
                continue
            index = 11 if interlaced and block[8] & 0x40 else 9
            if len(block) < index + 2 or not 1 <= block[index] <= 251:
                continue
            values.add((block[index] - 1) * 2)
    return values.pop() if len(values) == 1 else None


def confirmed_output():
    if read(TX / "hpd_state") != "1":
        return None
    rx = int(read(Path("/sys/class/hdmirx/hdmirx0/hw_info")), 16)
    if rx & 0x10011 != 0x10011:
        return None
    config = dict(line.split(": ", 1) for line in read(TX / "config").splitlines() if ": " in line)
    timing = config.get("VIC", "").split()
    if len(timing) != 2 or not {"EOTF", "Colourimetry", "Colour depth"} <= config.keys():
        return None
    # The real downstream EDID is independent of the upstream DV override.
    edid = bytes.fromhex(read(TX / "rawedid"))
    display_ms = sink_latency(edid, bool(re.search(r"i\d+hz$", timing[1])))
    pa = int(read(CEC / "physical_addr"), 16)
    if pa in (0, 65535) or not int(read(CEC / "fun_cfg"), 16) & 1:
        return None
    return Output(hashlib.sha256(edid).hexdigest(), pa, timing[1], config["EOTF"],
                  config["Colourimetry"], config["Colour depth"], display_ms)


class LatestFlip:
    def __init__(self):
        self.sample = None

    def receive(self, sock):
        while True:
            try:
                packet = sock.recv(SAMPLE.size + 2)
            except BlockingIOError:
                break
            if len(packet) == SAMPLE.size:
                route = "mapped-ll422"
            elif len(packet) == SAMPLE.size + 1 and packet[-1:] == b"H":
                route = "mapped-hdr"
            else:
                continue
            epoch, seq, irq, vblank, flip = SAMPLE.unpack_from(packet)
            if not 0 < irq < flip <= time.monotonic_ns() or flip - irq > 500_000_000:
                continue
            if self.sample and flip <= self.sample[4]:
                continue
            self.sample = (epoch, seq, irq, vblank, flip, route)


def _read_vpp_status():
    data = {"active": 0, "walk_delay_ms": 0, "frames": 0}
    try:
        text = read(VPP_STATUS)
    except OSError:
        return data
    for token in text.replace("\n", " ").split():
        if "=" in token:
            k, v = token.split("=", 1)
            k = k.strip()
            if k in data:
                try:
                    data[k] = int(v.strip(), 0)
                except ValueError:
                    pass
    return data


def observation(output, flip):
    try:
        policy = read(POLICY)
    except OSError:
        policy = ""
    rx_fields = dict(line.split(": ", 1) for line in
                     read(Path("/sys/class/hdmirx/hdmirx0/info")).splitlines() if ": " in line)
    rate = rx_fields.get("Frame Rate", "")
    output_rate = re.search(r"[pi](\d+)hz$", output[2])
    if not rate.isdecimal() or not output_rate or abs(int(rate) / 100 - int(output_rate[1])) > .3:
        return None
    if policy == "2" and output.eotf == "SDR" and flip:
        epoch, seq, irq, vblank, stamp, route = flip
        if time.monotonic_ns() - stamp < 700_000_000:
            return (route, epoch), (seq, vblank), (stamp - irq) / 1_000_000
    vpp = _read_vpp_status()
    vpp_active = vpp["active"] == 1
    if policy not in ("1", "2") and not vpp_active:
        return None
    try:
        routes = read(Path("/sys/class/vfm/map"))
    except OSError:
        routes = ""
    match = re.search(r"(dvhdmiin|cube3_v12d1)\s*\{\s*(?:dv_vdin|vdin0)\(1\)\s+amvideo\s*\}", routes)
    if not match and not vpp_active:
        return None
    try:
        address = read(VIDEO / "frame_addr").split("-")[0]
        addr_val = int(address, 16)
    except (OSError, ValueError):
        address = "0"
        addr_val = 0
    if not addr_val and not (vpp_active and vpp["frames"] > 0):
        return None
    frame_id = address if addr_val else f"vpp-{vpp['frames']}"
    walk = None
    try:
        walk = int(read(VIDEO / "vframe_walk_delay"))
    except (OSError, ValueError):
        if vpp_active:
            walk = vpp["walk_delay_ms"]
    if walk is None or not (0 <= walk <= 500):
        return None
    if policy == "2" and not vpp_active and walk <= 0:
        return None
    vpp_mapped = vpp_active
    if not vpp_mapped and policy == "2":
        try:
            vpp_mapped = backend.mapping_requested() and backend.active_mapping_engine() == "vpp"
        except (OSError, ValueError):
            vpp_mapped = False
    if vpp_mapped:
        route_name = "mapped-vpp"
    elif match:
        route_name = "native-" + match[1]
    else:
        route_name = "passthrough"
    return (route_name, 0), frame_id, walk


class StableWindow:
    def __init__(self):
        self.key = self.frame = None
        self.values = deque(maxlen=5)

    def accept(self, key, frame, value):
        if key != self.key:
            self.key, self.frame = key, None
            self.values.clear()
        if frame == self.frame:
            return None
        self.frame = frame
        self.values.append(value)
        if len(self.values) == self.values.maxlen:
            ordered = sorted(self.values)
            # Ignore single outliers, but never publish a mixed phase.
            if ordered[-2] - ordered[0] <= 6 or ordered[-1] - ordered[1] <= 6:
                return statistics.median(ordered)
        return None


def target_ms(calibrations, output, route, observed, relative_test, display_report=None):
    if relative_test:
        return observed
    key = "|".join((*output[2:6], route))
    # Existing profiles already include the sink. Adding EDID here would count it twice.
    residual = calibrations.get(output.sink, {}).get(key)
    if type(residual) in (int, float) and math.isfinite(residual):
        return observed + residual
    # One route correction can be measured on the Cube and reused with any sink.
    # IRQ-to-flip and the native walk counter omit different pipeline segments.
    # Without their corrections we can still follow changes in the internal interval.
    # With a known sink delay, the initial estimate uses the measured Cube interval.
    # A calibrated correction can subsequently account for the uncovered endpoints.
    correction = calibrations.get("cube", {}).get(key, 0)
    downstream = output.edid_latency_ms if display_report is None else display_report
    if downstream is None or type(correction) not in (int, float) or not math.isfinite(correction):
        return None
    return observed + correction + downstream


def latency_breakdown(calibrations, output, route, observed, relative_test, display_report=None):
    key = "|".join((*output[2:6], route))
    sink_ms = output.edid_latency_ms if display_report is None else display_report
    if relative_test:
        cube_ms = observed
        target = observed
    else:
        residual = calibrations.get(output.sink, {}).get(key)
        if type(residual) in (int, float) and math.isfinite(residual):
            target = observed + residual
            cube_ms = target - sink_ms if sink_ms is not None else target
        else:
            correction = calibrations.get("cube", {}).get(key, 0)
            if type(correction) not in (int, float) or not math.isfinite(correction):
                cube_ms = None
                target = None
            else:
                cube_ms = observed + correction
                target = cube_ms + sink_ms if sink_ms is not None else None
    cube_rounded = round(cube_ms) if cube_ms is not None else None
    sink_rounded = round(sink_ms) if sink_ms is not None else None
    if target is not None:
        recommended = round(target)
    elif cube_rounded is not None:
        recommended = cube_rounded + (sink_rounded or 0)
    else:
        recommended = None
    return {
        "cube_latency_ms": cube_rounded,
        "sink_latency_ms": sink_rounded,
        "recommended_player_delay_ms": recommended,
        "target_ms": target,
    }


def requested_for(frame, address):
    """Match CEC 0xA7 Request Current Latency for target PA, 0.0.0.0 root, or parameterless queries."""
    if len(frame) < 2 or frame[0] & 15 != 15 or frame[1] != 0xA7:
        return False
    if len(frame) == 2:
        return True
    if len(frame) != 4:
        return False
    pa = int.from_bytes(frame[2:4], "big")
    target = int.from_bytes(address, "big") if isinstance(address, (bytes, bytearray, tuple)) else address
    return pa in (target, 0)


def write_lipsync_status(payload, path=LIPSYNC_STATUS):
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False))
    tmp.replace(path)


def _baseline_cube_ms():
    vpp = _read_vpp_status()
    if vpp["active"] == 1:
        walk = vpp["walk_delay_ms"]
        return walk if 0 < walk <= 500 else 15
    vpp_mode = "auto"
    engine = "none"
    mapped_req = False
    try:
        vpp_mode = backend.vpp_low_latency_mode()
        engine = backend.active_mapping_engine()
        mapped_req = backend.mapping_requested()
    except (OSError, ValueError):
        pass
    if vpp_mode == "force" or (engine == "vpp" and mapped_req):
        return 15
    try:
        if read(POLICY) == "2":
            return 15 if engine == "vpp" else 175
    except OSError:
        pass
    try:
        import dv_edid
        state = dv_edid.read_state() or {}
        if state.get("phase") == "on" and (
            state.get("profile", "off") != "off" or state.get("hdr10") or state.get("hdr10plus")
        ):
            return 15 if vpp_mode == "force" else 175
    except (OSError, ValueError, ImportError):
        pass
    return 60


class CecBus:
    def __init__(self):
        self.fd = None
        self.output = self.display_ms = None
        self.next_request = 0
        self.requested = False
        self.last_check = 0

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
        self.fd = self.output = self.display_ms = None
        self.requested = False

    def send(self, packet):
        if self.fd is None or os.write(self.fd, packet) != len(packet):
            raise OSError("CEC transmit did not complete")

    def poll(self, output):
        now = time.monotonic()
        if self.fd is None or now >= self.last_check + 2:
            self.last_check = now
            status = read(CEC / "dump_status").splitlines()
            if ("addr_enable:0x0" not in status or
                    f"open_count:{int(self.fd is not None)}" not in status):
                self.close()
                return False
            if self.fd is None:
                self.fd = os.open("/dev/aocec", os.O_RDWR | os.O_NONBLOCK)
        if output != self.output:
            self.output, self.display_ms, self.requested = output, None, False
        for _ in range(64):
            if not select.select([self.fd], [], [], 0)[0]:
                break
            msg = os.read(self.fd, 16)
            if not msg:
                break
            if len(msg) < 2 or msg[0] & 15 != 15:
                continue
            if requested_for(msg, output.address):
                self.requested = True
            elif len(msg) >= 6:
                pa = int.from_bytes(msg[2:4], "big")
                if (msg[0] in (0x0f, 0xff) and msg[1] == 0xa8 and pa == 0
                        and len(msg) == (7 if msg[5] & 3 == 3 else 6) and 1 <= msg[4] <= 251):
                    self.display_ms = (msg[4] - 1) * 2
        if self.display_ms is None and now >= self.next_request:
            self.next_request = now + 61
            self.send(bytes.fromhex("ff a7 00 00"))
        return True


class Reporter:
    def __init__(self, sender):
        self.sender = sender
        self.last = self.output = None

    def update(self, output, value, requested=False):
        if value is None or not 0 <= value <= 500:
            self.output, self.last = None, None
            return None
        encoded = 1 + math.floor(value / 2 + .5)
        if not requested and self.output == output and self.last is not None:
            if abs(encoded - self.last) <= 2:
                return None
        address = output[1]
        # No HAL owns an address in the tested installation. Use unregistered
        # broadcast only for DALS; never impersonate the TV (logical address 0).
        packet = bytes((0xff, 0xa8, address >> 8, address & 255, encoded, 0))
        self.sender(packet)
        self.output, self.last = output, encoded
        return packet.hex(" ")


def serve(calibrations, relative_test):
    bus = CecBus()
    reporter = Reporter(bus.send)
    window, latest = StableWindow(), LatestFlip()
    RUNDIR.mkdir(mode=0o700, exist_ok=True)
    lock = os.open(RUNDIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run_listener(calibrations, relative_test, reporter, window, latest, bus)
    finally:
        bus.close()
        os.close(lock)


def run_listener(calibrations, relative_test, reporter, window, latest, bus):
    path = RUNDIR / "frames.sock"
    if path.is_socket():
        path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.bind(str(path))
        sock.setblocking(False)
        last_status = None
        last_json = None
        def status(value):
            nonlocal last_status
            if last_status != value:
                tmp = RUNDIR / "status.tmp"
                tmp.write_text(value)
                tmp.replace(RUNDIR / "status")
                last_status = value
        def publish_json(payload):
            nonlocal last_json
            if payload != last_json:
                write_lipsync_status(payload)
                last_json = payload
        try:
            last_evidence = None
            while True:
                try:
                    latest.receive(sock)
                    if not cec_lipsync_enabled():
                        bus.close()
                        reporter.output = last_evidence = latest.sample = None
                        window = StableWindow()
                        status("关闭")
                        base_cube = _baseline_cube_ms()
                        publish_json({
                            "enabled": False,
                            "live": False,
                            "route": None,
                            "cube_latency_ms": base_cube,
                            "sink_latency_ms": None,
                            "recommended_player_delay_ms": base_cube,
                            "cec_reported_ms": None,
                        })
                        continue
                    output = confirmed_output()
                    if not output:
                        bus.close()
                    ready = output and bus.poll(output)
                    obs = observation(output, latest.sample) if ready else None
                    if not obs:
                        window = StableWindow()
                        reporter.output = None
                        status("等待稳定信号" if not output or ready else "CEC 接口占用")
                        sink_ms = (bus.display_ms if ready and bus.display_ms is not None
                                   else output.edid_latency_ms if output else None)
                        base_cube = _baseline_cube_ms()
                        publish_json({
                            "enabled": True,
                            "live": False,
                            "route": None,
                            "cube_latency_ms": base_cube,
                            "sink_latency_ms": sink_ms,
                            "recommended_player_delay_ms": base_cube + (sink_ms or 0),
                            "cec_reported_ms": None,
                        })
                        continue
                    route, frame, value = obs
                    key = output, route
                    if window.key != key:
                        status("等待稳定信号")
                    median = window.accept(key, frame, value)
                    if median is None:
                        continue
                    info = latency_breakdown(calibrations, output, route[0], median, relative_test, bus.display_ms)
                    target = info["target_ms"]
                    packet = reporter.update(output, target, bus.requested)
                    if packet:
                        bus.requested = False
                    if target is None:
                        status(f"仅跟踪 Cube · {median:.0f} ms · 末端未提供延迟")
                    elif packet or reporter.last is not None:
                        status("已报告延迟" + f" · {(reporter.last-1)*2} ms")
                    else:
                        status("等待有效延迟")
                    publish_json({
                        "enabled": True,
                        "live": True,
                        "route": route[0],
                        "cube_latency_ms": info["cube_latency_ms"],
                        "sink_latency_ms": info["sink_latency_ms"],
                        "recommended_player_delay_ms": info["recommended_player_delay_ms"],
                        "cec_reported_ms": (reporter.last - 1) * 2 if reporter.last is not None else None,
                    })
                    if (packet or last_evidence is None or last_evidence[0] != window.key
                            or abs(median - last_evidence[1]) > 4):
                        print(json.dumps(dict(route=route[0], epoch=route[1], observed_ms=round(median, 3),
                                              samples=list(window.values), output=output[2:6], packet=packet,
                                              sink_edid_ms=output.edid_latency_ms, sink_cec_ms=bus.display_ms, target_ms=target,
                                              relative_test=relative_test)), flush=True)
                        last_evidence = window.key, median
                except (OSError, ValueError):
                    bus.close()
                    window = StableWindow()
                    status("等待有效延迟")
                finally:
                    time.sleep(.19)
        finally:
            path.unlink(missing_ok=True)
            (RUNDIR / "status").unlink(missing_ok=True)
            LIPSYNC_STATUS.unlink(missing_ok=True)


if __name__ == "__main__":
    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calibrations", type=Path)
    parser.add_argument("--relative-test", action="store_true",
                        help="Bench only: put the measured internal interval onto the wire.")
    args = parser.parse_args()
    profile = args.calibrations or CONFIG_DIR / "cec-lipsync.json"
    try:
        calibrations = json.loads(profile.read_text())
    except FileNotFoundError:
        if args.calibrations:
            raise
        calibrations = {}
    serve(calibrations, args.relative_test)
