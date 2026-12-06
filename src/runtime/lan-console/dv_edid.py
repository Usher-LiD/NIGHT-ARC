"""Verified, reversible upstream declarations for the two Port-A EDID banks."""
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import time


RX = Path("/sys/class/hdmirx/hdmirx0")
JOURNAL = Path("/run/night-arc-dv-edid.json")
DOLBY = bytes.fromhex("01 46 d0 00")
# V2 lab target for banks without a Dolby block: BT.2020-like primaries,
# ~1000 cd/m², standard + low latency, 12-bit 4:2:2, no deep-color 4:4:4.
LAB_TARGET = bytes.fromhex("45 00 82 58 98 aa 5c")
# Dolby V2 Target Max PQ = 2055 + 65 * field. Field 31 gives PQ 4070 (~9434 nits).
MANUAL_MAX_PQ_FIELD = 31


def checked(data):
    if (len(data) != 256 or data[:8] != bytes.fromhex("00ffffffffffff00")
            or data[126] != 1 or data[128] != 2 or data[129] < 3
            or sum(data[:128]) % 256 or sum(data[128:]) % 256):
        raise ValueError("输入口 EDID 格式或校验无效")
    return data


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


def test_profile(original, mode="422", manual_block=None):
    if mode not in ("422", "ll422") or (mode == "ll422" and manual_block is None):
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
            records.extend(manual_block if mode == "ll422" else dolby_block(payload))
        else:
            records.extend(block)
    if not found:
        records.extend(manual_block if mode == "ll422" else dolby_block(LAB_TARGET))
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


HDR_FLAGS = ("hdr10", "hdr10plus")
HDR10PLUS_OUI = bytes.fromhex("8b8490")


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
    """Extract only PQ/static Type 1 and the HDR10+ transports from the display."""
    from backend import normalize_edid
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
    return {"static": static, "plus": list(dict.fromkeys(plus))}


def follow_hdr(original, native, hdr10, hdr10plus):
    cta = bytearray(checked(original)[128:])
    blocks = []
    plus = [bytes.fromhex(v) for v in native["plus"]]
    if hdr10plus and not plus:
        plus.append(bytes.fromhex("e5 01 8b 84 90 01"))
    pq = bool(native["static"] or hdr10 or plus)
    metadata = bytes.fromhex(native["static"]) or b"\x01"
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
    if (hdr10 or hdr10plus) and not native["static"]:
        for i, block in enumerate(blocks):
            if block[0] >> 5 == 7 and block[1:2] == b"\x05":
                if len(block) < 4:
                    raise ValueError("输入口色域能力块截断")
                blocks[i] = block[:2] + bytes([block[2] | 0x40]) + block[3:]
                break
        else:
            blocks.append(bytes.fromhex("e3 05 40 00"))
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
    # Only add the BT.2020 YCC capability used by the capture route.
    for tag, mask, second in ((6, 4, 1), (5, 0x40, 0)):
        found = [i for i,b in enumerate(blocks) if b[0] >> 5 == 7 and b[1:2] == bytes([tag])]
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
        return {"phase":"off", "profile":None}
    if profile == "ll422" and not current_manual_profile(state):
        profile = "legacy-ll422"
    return {"phase": phase, "profile": profile}


def status():
    return test_state()["phase"]


def current_manual_profile(state):
    return (state.get("phase") == "on" and state.get("profile") == "ll422" and
            state.get("ll422_only") and state.get("max_pq_field") == MANUAL_MAX_PQ_FIELD)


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
    if mode not in ("off", "422", "ll422"):
        raise ValueError("未知的 DV 测试档")
    update_override("dv", mode, read_sink)


def set_hdr(kind, enabled, read_sink):
    if kind not in HDR_FLAGS or type(enabled) is not bool:
        raise ValueError("无效的 HDR 注入选项")
    update_override(kind, enabled, read_sink)


def effective_banks(originals, state):
    mode = state["profile"]
    profiles = originals
    if mode != "off":
        block = bytes.fromhex(state.get("dv_block", ""))
        profiles = [test_profile(data, mode, block or None) for data in profiles]
    if "native_hdr" in state:
        profiles = [follow_hdr(data, state["native_hdr"], state.get("hdr10"),
                               state.get("hdr10plus")) for data in profiles]
    elif state.get("hdr10") or state.get("hdr10plus"):
        profiles = [hdr_profile(data, state.get("hdr10plus")) for data in profiles]
    return profiles


def update_override(kind, value, read_sink):
    previous = read_state()
    if previous and previous["phase"] != "on":
        if kind == "reset" or value == "off" or value is False:
            restore(previous)
            previous = None
        else:
            raise ValueError("请先恢复测试前 EDID")
    previous_mode = previous.get("profile", "422") if previous else "off"
    legacy = previous_mode not in ("422", "off", "ll422") or (
        previous_mode == "ll422" and not current_manual_profile(previous))
    if legacy and not (kind == "reset" or (kind == "dv" and value == "off")):
        raise ValueError("请先恢复测试前 EDID")
    state = dict(previous or {}, profile=previous_mode)
    sink = read_sink() if read_sink else None
    if sink is not None:
        state["native_hdr"] = hdr_declarations(sink)
        for flag, field in (("hdr10", "static"), ("hdr10plus", "plus")):
            if state["native_hdr"][field]:
                if kind == flag and value is True:
                    raise ValueError("显示设备已支持")
                state.pop(flag, None)
    if kind == "dv" and value == "ll422" and previous_mode != value:
        if sink is None:
            raise ValueError("等待识别显示设备和输入口 EDID")
        if previous_mode != "off":
            raise ValueError("请先恢复测试前 EDID")
        if manual_capability(sink,snapshot()) == "native":
            raise ValueError("DV 已仅声明 LLDV 4:2:2 12-bit")
        state.update(dv_block=manual_dolby_block(sink).hex(), ll422_only=True,
                     max_pq_field=MANUAL_MAX_PQ_FIELD)
    if previous_mode == "ll422" and not state.get("dv_block") and not legacy:
        # Migrate an active journal written by the previous DV-only release.
        payload = dolby_payload(snapshot())
        if not payload:
            raise ValueError("请先恢复测试前 EDID")
        state["dv_block"] = (bytes([0xe0 | (4+len(payload))]) + DOLBY + payload).hex()
    if kind == "reset":
        state.update(profile="off", hdr10=False, hdr10plus=False)
    elif kind != "follow":
        state["profile" if kind == "dv" else kind] = value
    if not state.get("native_hdr") and state["profile"] == "off" and not any(state.get(k) for k in HDR_FLAGS):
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
        if sink is not None and read_sink() != sink:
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
        if sink is not None and read_sink() != sink:
            raise ValueError("显示设备已更换，请刷新")
        state["phase"] = "on"
        save(state)
    except Exception:
        if previous and "banks" in state:
            rollback = dict(previous, profile=previous_mode)
            if "dv_block" not in rollback and previous_mode=="ll422" and "dv_block" in state:
                rollback["dv_block"]=state["dv_block"]
            save(dict(previous,phase="recover"))
            install(effective_banks(originals, rollback), initial)
            save(previous)
        else:
            restore(state)
        raise


def set_enabled(enabled):
    set_profile("422" if enabled else "off")
