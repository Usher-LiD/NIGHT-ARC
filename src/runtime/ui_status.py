"""Read host counters for the OSD and LAN console without GPU work or disk logging."""
import fcntl
import os
from pathlib import Path
import socket
import struct
import tempfile
import time


PANEL_STATE = Path("/run/night-arc-panel.json")


def panel_visible(path=PANEL_STATE):
    return path.is_file() and not path.with_suffix(".hidden").exists()


def set_panel_visible(visible, path=PANEL_STATE):
    hidden = path.with_suffix(".hidden")
    if not visible:
        hidden.touch(exist_ok=True)
    # The native controller watches the navigation file to start the OSD.
    # Preserve the current tab, including if the remote just opened it.
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".panel-") as tmp:
            tmp.write(b"[0,0,true,null]")
            tmp.flush()
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
    if visible:
        hidden.unlink(missing_ok=True)


def network_status():
    """Show physical links and their LAN IPv4 addresses without starting a helper."""
    defaults=[]
    try:
        lines=Path("/proc/net/route").read_text().splitlines()[1:]
        for line in lines:
            dev,dst,_,flags,_,_,metric,mask,*_=line.split()
            if dst==mask=="00000000" and int(flags,16)&1:
                defaults.append((int(metric),dev))
    except (OSError,ValueError):
        pass
    default=min(defaults)[1] if defaults else None
    links=[]
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        for iface in sorted(Path("/sys/class/net").iterdir()):
            if not (iface/"device").exists(): continue
            try:
                if (iface/"type").read_text().strip()!="1": continue
                wifi=(iface/"wireless").exists() or iface.name.startswith("wlan")
                label="Wi-Fi" if wifi else "有线"
                if not int((iface/"flags").read_text().strip(),16)&1: value="未启用"
                elif (iface/"carrier").read_text().strip()!="1": value="未连接"
                else:
                    try:
                        data=fcntl.ioctl(sock,0x8915,struct.pack("256s",os.fsencode(iface.name)))
                        value=socket.inet_ntoa(data[20:24])
                    except OSError:
                        value="已连 · 等待 IPv4"
                    if iface.name==default: value+="（默认）"
                links.append(label+" "+value)
            except OSError:
                continue
    return "　·　".join(links) or "等待网络接口"


class ResourceUsage:
    def __init__(self, proc=Path("/proc"), gpu=Path("/sys/class/mpgpu/utilization"),
                 gpu_times=Path("/sys/kernel/debug/mali0/dvfs_utilization"), sysfs=Path("/sys"), interval=5):
        self.proc, self.gpu = proc, gpu
        self.gpu_times = gpu_times
        self.last_gpu = None
        self.previous = None
        self.next_sample = 0
        self.interval = interval
        self.values = {"cpu": None, "gpu": None, "memory": None}
        self.temperatures = {}
        for zone in (sysfs/"class/thermal").glob("thermal_zone*"):
            try:
                self.temperatures[(zone/"type").read_text().strip()] = zone/"temp"
            except OSError:
                continue

    @staticmethod
    def temperature_c(path):
        if path is not None:
            try:
                value = int(path.read_text().split()[0])
                if value > 0:
                    return round(value / 1000)
            except (OSError, ValueError, IndexError):
                pass
        return None

    def sample(self):
        now = time.monotonic()
        if now < self.next_sample:
            return self.values
        self.next_sample = now + self.interval
        cpu = gpu = memory = None
        available_kib = total_kib = None
        try:
            with (self.proc / "stat").open() as stats:
                name, *columns = stats.readline().split()
            ticks = list(map(int, columns[:8]))
            if name == "cpu" and len(ticks) >= 5:
                total, idle = sum(ticks), ticks[3] + ticks[4]
                if self.previous is not None:
                    elapsed = total - self.previous[0]
                    idle_time = idle - self.previous[1]
                    if 0 <= idle_time <= elapsed and elapsed:
                        cpu = round(100 * (elapsed - idle_time) / elapsed)
                self.previous = total, idle
        except (OSError, ValueError):
            self.previous = None
        try:
            counters = {}
            for line in (self.proc / "meminfo").read_text().splitlines():
                key, value = line.split(":", 1)
                if key in ("MemAvailable", "MemTotal"):
                    counters[key] = int(value.split()[0])
            total, available = counters["MemTotal"], counters["MemAvailable"]
            if total > 0 and 0 <= available <= total:
                available_kib, total_kib = available, total
                memory = round(100 * (total - available) / total)
        except (OSError, ValueError, KeyError, IndexError):
            pass
        try:
            # The T7 Bifrost mpgpu class reports 0..256, as in get_mali_utilization().
            raw = int(self.gpu.read_text().strip())
            if 0 <= raw <= 256:
                gpu = raw * 100 // 256
        except (OSError, ValueError):
            pass
        # The JM driver exports cumulative 32-bit busy/idle ticks. Prefer the
        # interval average during playback. Some systems expose only mpgpu.
        try:
            fields = self.gpu_times.read_text().split()
            if fields[0::2] != ["busy_time:", "idle_time:"]:
                raise ValueError("Unknown GPU counters")
            busy, idle = map(int, fields[1::2])
            if self.last_gpu and now - self.last_gpu[2] <= 30:
                active = (busy - self.last_gpu[0]) & 0xffffffff
                resting = (idle - self.last_gpu[1]) & 0xffffffff
                if active + resting:
                    gpu = round(100 * active / (active + resting))
            self.last_gpu = busy, idle, now
        except (OSError, ValueError):
            self.last_gpu = None
        self.values = {"cpu": cpu, "gpu": gpu, "memory": memory,
                       "memory_available_kib": available_kib, "memory_total_kib": total_kib}
        # On the Cube the SoC thermal zone is wired to the A73 sensor.
        for label, zone in (("a73","soc_thermal"), ("a53","a53_thermal"), ("gpu","gpu_thermal")):
            self.values[label+"_c"] = self.temperature_c(self.temperatures.get(zone))
        return self.values
