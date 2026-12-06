"""Read T7 VDIN/VPU write-path status on a running Cube; never change a register."""
from collections import Counter
import argparse
from contextlib import nullcontext
import json
import mmap
import os
from pathlib import Path
import struct
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--trace", type=Path, help="exclusive binary output: two u64 timestamps, then u32 registers in the reported order")
parser.add_argument("--seconds", type=int, choices=range(1, 301), default=2, metavar="1..300")
parser.add_argument("--stop-file", type=Path, help="finish early and report when this file appears")
args = parser.parse_args()
node = Path("/proc/device-tree/codec_io")
if node.joinpath("compatible").read_bytes().rstrip(b"\0") != b"amlogic, meson-t7, codec-io":
    raise SystemExit("unexpected codec_io device")
regions = list(struct.iter_unpack(">QQ", node.joinpath("reg").read_bytes()))
if regions.count((0xff000000, 0x40000)) != 1:
    raise SystemExit("unexpected codec_io VCBUS window")
regs = {"local": 0x12c4, "l2": 0x27a1, "async": 0x27ad, "gate": 0x27a3,
        "reset": 0x410d, "request": 0x1220, "base16": 0x12cc, "chroma16": 0x12cd,
        "rdma": 0x1115, "rdma_fifo": 0x1116, "input": 0x1202}
record = struct.Struct("<QQ" + "I" * len(regs))
counts = {name: Counter() for name in regs}
idle = invalid = samples = 0
fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)
try:
    with mmap.mmap(fd, 0x40000, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ,
                   offset=0xff000000) as bus, (args.trace.open("xb") if args.trace else nullcontext()) as trace:
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline:
            if args.stop_file and samples % 32 == 0 and args.stop_file.exists():
                break
            start = time.monotonic_ns()
            values = {k: struct.unpack_from("<I", bus, v * 4)[0] for k, v in regs.items()}
            if trace:
                trace.write(record.pack(start, time.monotonic_ns(), *values.values()))
            for k, value in values.items():
                counts[k][hex(value)] += 1
            if 0xffffffff in values.values():
                invalid += 1
            elif (values["local"] & 4 == 0 and values["l2"] & 12 == 0
                  and values["async"] & 0x70000 == 0x70000):
                idle += 1
            samples += 1
            time.sleep(.001 if trace else .0001)
finally:
    os.close(fd)
print(json.dumps(dict(samples=samples, idle=idle, invalid=invalid, registers=counts,
                      trace_fields=list(regs))))
