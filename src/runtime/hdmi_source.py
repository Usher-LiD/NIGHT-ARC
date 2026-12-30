"""Source-side CTA packets captured with a VDIN queue descriptor on T7."""
import struct

_AVI_EXT_GAMUTS = (
    "xvYCC601",
    "xvYCC709",
    "sYCC601",
    "opYCC601",
    "opRGB",
    "BT.2020 CL",
    "BT.2020",
)


def decode_avi_gamut_packet(packet):
    """Decode CTA-861 AVI InfoFrame colorimetry for any HDMI color space (RGB/YUV)."""
    if len(packet) < 17:
        return "--"
    length = packet[2]
    if not (packet[0] == 0x82 and packet[1] in (2, 3, 4) and 13 <= length <= len(packet) - 4):
        return "--"
    if sum(packet[:4 + length]) % 256 != 0:
        return "--"
    c = (packet[5] >> 6) & 3
    ec = (packet[6] >> 4) & 7
    if c == 1:
        return "BT.601"
    if c == 2:
        return "BT.709"
    if c != 3:
        return "--"
    return _AVI_EXT_GAMUTS[ec] if ec < len(_AVI_EXT_GAMUTS) else "Extended"


def live_avi_gamut(dev_path="/dev/hdmirx0"):
    """Read live CTA-861 AVI colorimetry directly from hdmirx0 without VDIN start lag."""
    import fcntl
    packet = bytearray(20)
    try:
        with open(dev_path, "rb", buffering=0) as rx:
            fcntl.ioctl(rx, 0x80144817, packet, True)
    except OSError:
        return "--"
    return decode_avi_gamut_packet(packet)


def legacy_avi():
    """Old queue ABI only exposes live AVI. The capture matrix is unknown."""
    import fcntl
    packet = bytearray(20)
    record = bytearray(72)
    try:
        with open('/dev/hdmirx0', 'rb', buffering=0) as rx:
            fcntl.ioctl(rx, 0x80144817, packet, True)
    except OSError:
        return bytes(record)
    if packet[0] == 0x82 and packet[1] in (2, 3, 4) and packet[2] >= 13 and (packet[4] >> 5 & 7) == 1:
        record[1] = (packet[5] >> 6) | ((packet[6] >> 4 & 7) << 4)
        quantization = packet[8] >> 6
        record[2] = quantization + 1 if quantization < 2 else 0
    return bytes(record)


def supported_matrix(code):
    return (code & 15) in (0, 1, 2) or code == 0x63


def valid_vsif(vsi):
    return (len(vsi) == 32 and vsi[:3] == b'\x81\x01\x1b' and vsi[5:8] == b'\x8b\x84\x90'
            and (sum(vsi[:3])+sum(vsi[4:])) % 256 == 0 and vsi[8] >> 6 in (0, 1))


class FramePackets:
    """Resolve same-frame or one-frame-early VSIF within one queue generation."""
    def __init__(self):
        self.pending = None
        self.expected = None
        self.encoding = None

    def align(self, seq, record):
        vsi = record[36:68]
        pending = self.pending if seq == self.expected and record[:3] == self.encoding else None
        self.pending = self.expected = None
        if valid_vsif(vsi) and vsi[31] & 0x40:
            return record
        if valid_vsif(vsi):
            self.pending = vsi
            self.expected = (seq + 1) & 0xffffffff
            self.encoding = record[:3]
        return record[:36] + (pending or bytes(32)) + record[68:]


def decode(record):
    if len(record) != 72:
        raise ValueError('Invalid VDIN source record length')
    levels, color = record[:2]
    values = [0.] * 25
    count = 0
    drm = record[4:34]
    if drm[:3] == b'\x87\x01\x1a' and drm[4:6] == b'\x02\x00' and sum(drm) % 256 == 0:
        xy = struct.unpack_from('<8H', drm, 6)
        points = list(zip(xy[:6:2], xy[1:6:2]))
        red = max(points, key=lambda xy: xy[0])
        green = max(points, key=lambda xy: xy[1])
        blue = min(points, key=lambda xy: sum(xy))
        def valid_xy(pair):
            x,y=pair
            return 0 < x < 50000 and 0 < y < 50000 and x+y <= 50000
        if len({red, green, blue}) == 3 and all(map(valid_xy,points)):
            values[:6] = [v / 50000 for pair in (red, green, blue) for v in pair]
        if valid_xy(xy[6:]):
            values[6:8] = [v / 50000 for v in xy[6:]]
        peak, minimum, cll, fall = struct.unpack_from('<4H', drm, 22)
        values[8:12] = [minimum / 10000, peak, cll, fall]
    # T7 stores one reserved byte between HB2 and PB0. PB0 is the checksum.
    vsi = record[36:68]
    if valid_vsif(vsi):
        values[12] = 16 * vsi[9]
        count = vsi[19] >> 4
        target = (vsi[8] >> 1 & 31) * 32
        knee_x = ((vsi[19] & 15) << 6) | (vsi[20] >> 2)
        knee_y = ((vsi[20] & 3) << 8) | vsi[21]
        if target and count <= 9 and (count or knee_x or knee_y):
            values[13:16] = [target, knee_x / 1023, knee_y / 1023]
            values[16:16+count] = [x / 255 for x in vsi[22:22+count]]
        else:
            count = 0
    return levels if levels in (1,2) else 0, color, count, tuple(values)


def distribution(record):
    vsi=record[36:68]
    if not valid_vsif(vsi):
        return 0,0
    # Last MaxRGB histogram point substitutes for absent MaxSCL. Application
    # version 1 overloads the 5% bin with Nit99Y; zero is the unset sentinel.
    return 16*vsi[18], 16*vsi[11] if vsi[8] >> 6 == 1 else 0
