"""Cache the foreground's actual premultiplied writes for the active primary."""
import os
import struct


def shadow_geometry(width=None, height=None):
    if width is None:
        width = int(os.environ.get("NAC_OUTPUT_WIDTH") or os.environ.get("NAC_FRAME_WIDTH") or "3840")
    if height is None:
        height = int(os.environ.get("NAC_OUTPUT_HEIGHT") or os.environ.get("NAC_FRAME_HEIGHT") or "2160")
    scale = 2 if width >= 3840 else 1
    w, h = 1632 * scale, 528 * scale
    x = min(48 * scale, max(0, width - 720 * scale))
    w = min(w, width - x)
    y = height - h - 48 * scale
    return x, y, w, h


X, Y, W, H = shadow_geometry()
TW, TH = 192, 32
COLS = (W + TW - 1) // TW
ROWS = (H + TH - 1) // TH
VERSIONS = struct.Struct(f"={COLS*ROWS}Q")
PIXELS = 8192
SIZE = PIXELS + 4 * W * H


class PanelWrites:
    def __init__(self, primary, pitch, shared, rect=None):
        self.primary = primary
        self.pitch = pitch
        self.shared = shared
        self.x, self.y, self.w, self.h = rect or (X, Y, W, H)
        self.cols = (self.w + TW - 1) // TW
        self.dirty = set()

    def __setitem__(self, key, value):
        self.primary[key] = value
        row, col = divmod(key.start, self.pitch)
        row -= self.y
        start = col - self.x * 4
        end = start + len(value)
        if not (0 <= row < self.h and 0 <= start < end <= 4 * self.w and key.stop - key.start == len(value)):
            raise ValueError("Unexpected OSD write outside the active menu")
        pos = PIXELS + 4 * self.w * row + start
        data = bytes(value)
        old = self.shared[pos:pos + len(data)]
        if old == data:
            return
        self.shared[pos:pos + len(data)] = data
        for x in range(start // (4 * TW), 1 + (end - 1) // (4 * TW)):
            tile = (row // TH) * self.cols + x
            if tile not in self.dirty:
                a = max(0, x * TW * 4 - start)
                b = min(len(data), (x + 1) * TW * 4 - start)
                if old[a:b] != data[a:b]:
                    self.dirty.add(tile)

    def publish(self):
        for tile in self.dirty:
            off = 24 + 8 * tile
            version = struct.unpack_from("=Q", self.shared, off)[0]
            struct.pack_into("=Q", self.shared, off, version + 1)


def rectangles(old, new, w=W, h=H):
    if old is None:
        return [(0, 0, w, h)]
    cols = (w + TW - 1) // TW
    rows = (h + TH - 1) // TH
    result = []
    for y in range(rows):
        columns = [x for x in range(cols) if old[y * cols + x] != new[y * cols + x]]
        if not columns:
            continue
        x = columns[0] * TW
        rw = min(w, (columns[-1] + 1) * TW) - x
        rh = min(TH, h - y * TH)
        if result and result[-1][0] == x and result[-1][2] == rw and result[-1][1] + result[-1][3] == y * TH:
            ox, oy, ow, oh = result[-1]
            result[-1] = (ox, oy, ow, oh + rh)
        else:
            result.append((x, y * TH, rw, rh))
    return result
