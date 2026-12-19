"""Track the T7 display path with a known marker while the candidate owns the planes."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import re
import time

TX_DEBUG = Path("/sys/class/amhdmitx/amhdmitx0/debug")
OSD_HDR = (0x38a0, 0x5b00, 0x5b50)
TX_REGS = (0x236, 0xb00, 0xb0e, 0xb14, 0xb16, 0xb17, 0xb18, 0xb1a, 0xb44, 0xb45,
           0xb46, 0xd20, 0xd21, 0xc00, 0xd00, 0xd80)


def tx_read(log, address):
    os.lseek(log,0,os.SEEK_END)
    TX_DEBUG.write_text(f"rh{address:x}\n")
    pattern = re.compile(rb"HDMI reg\[" + f"{address:x}".encode() + rb"\]=([0-9a-fA-F]+)")
    deadline = time.monotonic()+.6
    while time.monotonic()<deadline:
        try:
            match = pattern.search(os.read(log,8192))
            if match:
                return int(match[1],16)
        except BlockingIOError:
            time.sleep(.002)
    raise RuntimeError(f"Missing TX readback for {address:x}")


def registers(read, log):
    return {
        "osd_hdr": {hex(base): {field: read(base+offset) for field,offset in
            (("ctrl",0),("matrix_in",0x3b),("matrix_out",0x3c),("coef00_01",2),
             ("coef02_10",3),("offset_0_1",0xa))} for base in OSD_HDR},
        "vpu": {hex(r):read(r) for r in (0x2743,0x27fc,0x271b,0x3d6d,0x3d7d,0x3dbd,
                                          0x392d,0x32bd,0x39ad)},
        "tx": {hex(r):tx_read(log,r) for r in TX_REGS},
    }


def sample_markers(read, select, pixel):
    result = {}
    for tap in (16,48,4,36,8,40):
        select(read,tap)
        result[tap] = [pixel(384+col*768,320) for col in range(5)]
    return result


def channel_order(marker):
    # The TX can take the high byte directly only when the axes are raw
    # and separate. Do not fit an inverse color matrix here.
    high = [[value >> 4 for value in sample] for sample in marker]
    if high[0] != [0,0,0] or high[-1] != [255,255,255]:
        return None
    primaries = high[1:4]
    if any(sorted(p) != [0,0,255] for p in primaries):
        return None
    axes = [p.index(255) for p in primaries]
    return axes if len(set(axes)) == 3 else None


def _tx_offline():
    for name in ("hpd_state", "ready"):
        p = Path("/sys/class/amhdmitx/amhdmitx0") / name
        try:
            if p.exists() and p.read_text().strip() != "1":
                return True
        except OSError:
            return True
    return False


@contextmanager
def override(read,write,reg,value):
    original = read(reg)
    try:
        write(reg,value)
        if read(reg) != value:
            raise RuntimeError(f"Register {reg:x} did not latch {value:x}")
        yield
    finally:
        try:
            write(reg,original)
            if read(reg) != original:
                if _tx_offline():
                    print(f"NAC_SDR12_RESTORE_OFFLINE_SKIP reg={reg:x}", flush=True)
                else:
                    raise RuntimeError(f"Register {reg:x} did not restore {original:x}")
        except (OSError, RuntimeError) as exc:
            if _tx_offline():
                print(f"NAC_SDR12_RESTORE_OFFLINE_SKIP reg={reg:x} err={exc}", flush=True)
            else:
                raise


def set_up_carrier(scope, state, read, log, select, pixel):
    def write_vpu(address,value):
        Path("/sys/class/amvecm/reg").write_text(f"wv {address:x} {value:x}")
    def write_tx(address,value):
        TX_DEBUG.write_text(f"wh{address:x} {value:x}\n")
    def read_tx(address):
        return tx_read(log,address)
    def axes_now():
        select(read,40)
        return [pixel(384+c*768,320) for c in range(5)]
    base = state["before"]
    if (base["vpu"]["0x2743"] != 0x800009 or (base["vpu"]["0x271b"] >> 5) & 7
            or [read_tx(a) for a in (0xb16,0xb17,0xb18,0xb44,0xb45,0xb46)] != [0x40,4,0,0,5,0x2a]):
        raise RuntimeError("Unknown VPU or HDMI TX component mapping")
    attempts = state["matrix_trials"] = []
    for addr in (0x38a0,0x5b50):
        ctrl = read(addr)
        if ctrl & (1<<13) or not ctrl & (1<<16) or read(addr+0x3b)!=1:
            continue
        for reg,mask in ((addr+0x3b,1),(addr,1<<16)):
            temporary = ExitStack()
            with temporary:
                temporary.enter_context(override(read,write_vpu,reg,read(reg)&~mask))
                mark = axes_now()
                order = channel_order(mark)
                attempts.append(dict(reg=hex(reg),marker=mark,axes=order))
                if order is not None:
                    scope.enter_context(temporary.pop_all())
                    break
        if attempts and attempts[-1]["axes"] is not None:
            break
    if not attempts or attempts[-1]["axes"] is None:
        raise RuntimeError("No isolated byte-preserving OSD matrix bypass confirmed")
    # The T7 TX selects from 0=Y,1=Cb,2=Cr. Ch2/Ch1/Ch0 must be R/G/B.
    red,green,blue = attempts[-1]["axes"]
    selector = (red << 9) | (blue << 6) | (green << 3)
    state["output_selector"] = selector
    scope.enter_context(override(read,write_vpu,0x2743,read(0x2743)&~3))
    # Follow the driver's complete low-then-high transaction before verifying.
    def read_selector(address):
        return read_tx(address) | (read_tx(address+1)<<8)
    def write_selector(address,value):
        write_tx(address,value&255)
        write_tx(address+1,value>>8)
    scope.enter_context(override(read_selector,write_selector,0xb44,selector))
    # Keep the TX's native 422 output mask (top 8 bits on all three lanes),
    # AVI and deep-color packet timing. Only the redundant packing is bypassed.
    state["candidate"] = registers(read,log)


@contextmanager
def inspect_path(mode,read,select,pixel,report):
    if mode not in ("inspect","carrier"):
        raise ValueError("Unknown T7 transport test")
    state = report["transport"] = {"mode":mode}
    log = os.open("/dev/kmsg",os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        state["before"] = registers(read,log)
        state["marker_path"] = sample_markers(read,select,pixel)
        try:
            with ExitStack() as scope:
                if mode=="carrier":
                    set_up_carrier(scope,state,read,log,select,pixel)
                yield
                state["end_of_sampling"] = registers(read,log)
                if mode=="carrier" and state["end_of_sampling"] != state["candidate"]:
                    raise RuntimeError("Carrier routing changed during the measurement")
        finally:
            state["after"] = registers(read,log)
            if state["before"] != state["after"]:
                raise RuntimeError("Display transport did not restore")
    finally:
        os.close(log)
