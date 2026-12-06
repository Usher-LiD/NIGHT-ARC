"""Read a compact NIGHT ARC resource snapshot without changing the video route."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import time


def text(path):
    return Path(path).read_text()


def counters(path):
    return {key: int(value, 0) for key, value in
            re.findall(r"(\w+)=(0x[\da-fA-F]+|\d+)", text(path))}


def service_processes(unit):
    group = Path("/sys/fs/cgroup/system.slice", unit, "cgroup.procs")
    if not group.exists():
        return []
    processes = []
    for pid in group.read_text().split():
        proc = Path("/proc", pid)
        try:
            status = (proc/"status").read_text()
            pss = re.search(r"^Pss:\s+(\d+)", (proc/"smaps_rollup").read_text(), re.M)
            command = (proc/"cmdline").read_bytes().split(b"\0")
            role = next((Path(os.fsdecode(a)).name for a in command if a.endswith(b".py")),
                        (proc/"comm").read_text().strip())
            processes.append(dict(pid=int(pid), role=role, fds=len(list((proc/"fd").iterdir())),
                                  threads=int(re.search(r"^Threads:\s+(\d+)",status,re.M)[1]),
                                  pss_kib=int(pss[1]) if pss else None))
        except (ProcessLookupError, FileNotFoundError):
            continue
    return processes


def snapshot():
    vdin = Path("/sys/class/vdin/vdin0")
    buf = text("/sys/kernel/debug/dma_buf/bufinfo")
    objects, size = map(int, re.search(r"^Total (\d+) objects, (\d+) bytes",buf,re.M).groups())
    exporters = Counter()
    for line in buf.splitlines():
        fields = line.split()
        if len(fields)==6 and fields[0].isdecimal() and len(fields[1])==8:
            exporters[fields[4]] += int(fields[0])
    if sum(exporters.values()) != size:
        raise ValueError("DMA-BUF exporter totals disagree with the driver total")
    fb_ids = sorted(map(int,re.findall(r"^framebuffer\[(\d+)\]:",text("/sys/kernel/debug/dri/0/framebuffer"),re.M)))
    memory = dict(re.findall(r"^(\w+):\s+(\d+) kB",text("/proc/meminfo"),re.M))
    cma = Path("/sys/kernel/debug/cma/cma-linux,codec")
    mali = text("/sys/kernel/debug/mali0/gpu_memory")
    tx = text("/sys/class/amhdmitx/amhdmitx0/config")
    return dict(boot=text("/proc/sys/kernel/random/boot_id").strip(), monotonic_ns=time.monotonic_ns(),
                pool=counters(vdin/"nac_pool_session"), bridge=counters(vdin/"nac_bridge_state"),
                dma_buf=dict(objects=objects, bytes=size, exporter_bytes=dict(exporters)),
                drm_fb=fb_ids, mali_pages=int(re.search(r"total used_pages\s+(\d+)",mali)[1]),
                codec_cma_pages={k:int((cma/k).read_text()) for k in ("count","used","maxchunk")},
                memory_kib={k:int(memory[k]) for k in ("CmaFree","Slab","SUnreclaim","MemAvailable")},
                hdmi=dict(re.findall(r"^(VIC|EOTF|Colourimetry): *([^\n]+)",tx,re.M)),
                processes={u:service_processes(u) for u in ("night-arc.service","night-arc-model-capture.service")})


if __name__ == "__main__":
    print(json.dumps(snapshot()))
