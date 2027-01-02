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


SCOPE_LEASE_PATH = Path("/run/night-arc/scope.lease")
SCOPE_LIVE_PATH = Path("/run/night-arc/scope-live.json")
_SCOPE_LEASE_TTL_NS = 2_600_000_000
_last_lease_touch_ns = 0
_lease_check_cache = [0, False]


def _atomic_write_small(path: Path, text: str) -> None:
    import threading
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def touch_scope_lease(ttl_ns: int = _SCOPE_LEASE_TTL_NS) -> None:
    """Extend on-demand scope sampling lease when Web Console or TV OSD scope is active."""
    global _last_lease_touch_ns
    now = time.monotonic_ns()
    if now - _last_lease_touch_ns < 350_000_000 and SCOPE_LEASE_PATH.is_file():
        return
    _last_lease_touch_ns = now
    _atomic_write_small(SCOPE_LEASE_PATH, f"{now + int(ttl_ns)}\n")
    _lease_check_cache[0] = now
    _lease_check_cache[1] = True


def pq_to_nits(pq: float) -> float:
    """Convert ST.2084 PQ normalized [0..1] signal value to cd/m^2 (nits)."""
    p = float(pq)
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 10000.0
    e = p ** (1.0 / 78.84375)
    num = max(0.0, e - 0.8359375)
    den = max(1e-6, 18.8515625 - 18.6875 * e)
    return 10000.0 * ((num / den) ** (1.0 / 0.1593017578125))


def scope_demand_active() -> bool:
    """Return True if a viewer (Web /api/scope or visible TV OSD scope) renewed the lease."""
    now = time.monotonic_ns()
    if now - _lease_check_cache[0] < 180_000_000:
        return _lease_check_cache[1]
    active = False
    try:
        raw = SCOPE_LEASE_PATH.read_text(encoding="ascii").strip()
        if raw.isdecimal():
            active = now <= int(raw)
    except OSError:
        active = False
    _lease_check_cache[0] = now
    _lease_check_cache[1] = active
    return active


class GpuScopeSampler:
    """Zero-GPU-stall on-demand sparse frame & curve telemetry publisher.

    Copies 16 active rows (~180 KB @ 4K, <35 us) at 4 Hz ONLY while scope_demand_active()
    is True and while the main render thread legally owns the input DMA-BUF slot,
    then offloads T7 nibble unpacking, IPT/LMS/PQ/CIE u'v' math, and JSON serialization
    to a Cortex-A53 background thread via compiled C functions in night-arc-map.so/chain.so.
    """

    NUM_ROWS = 16

    def __init__(self, adapter_cdll, width: int, height: int, pitch: int,
                 nominal_fps: float = 24.0, is_tvled: bool = False):
        from collections import deque
        import ctypes as C
        import json
        import threading

        self._C = C
        self._json = json
        self._threading = threading
        self.width = int(width)
        self.height = int(height)
        self.pitch = int(pitch)
        self.nominal_fps = float(nominal_fps) if nominal_fps > 0 else 24.0
        self.is_tvled = bool(is_tvled)
        self.row_buf_bytes = self.NUM_ROWS * self.pitch
        self._bufs = [bytearray(self.row_buf_bytes), bytearray(self.row_buf_bytes)]
        self._mvs = [memoryview(b) for b in self._bufs]
        self._write_idx = 0
        self._pending = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._job = None

        self.gpu_ms_ring = deque(maxlen=60)
        self.luma_ring = deque(maxlen=60)
        self.shot_cuts = 0
        self._last_shot_hash = None
        self._prev_hist = None

        self._analyze_fn = getattr(adapter_cdll, "nac_scope_analyze_t7_rows", None)
        if self._analyze_fn is not None:
            self._analyze_fn.argtypes = [
                C.c_void_p, C.c_size_t,
                C.c_int, C.c_int, C.c_int,
                C.c_int, C.c_int, C.c_int,
                C.c_void_p, C.c_size_t, C.c_int, C.c_int,
                C.POINTER(C.c_uint32),
                C.POINTER(C.c_uint16),
                C.POINTER(C.c_uint16),
                C.POINTER(C.c_uint32),
            ]
            self._analyze_fn.restype = C.c_int

        self._curve_fn = getattr(adapter_cdll, "nac_scope_sample_curve_65", None)
        if self._curve_fn is not None:
            self._curve_fn.argtypes = [
                C.c_void_p, C.c_size_t, C.c_int, C.c_int,
                C.c_char_p,
                C.c_double, C.c_double, C.c_double, C.c_double,
                C.c_double, C.c_int,
                C.POINTER(C.c_uint16),
                C.POINTER(C.c_uint16),
                C.POINTER(C.c_int32),
            ]
            self._curve_fn.restype = C.c_int

        self._worker = threading.Thread(target=self._worker_loop, name="nac-a53-scope", daemon=True)
        self._worker.start()

    def note_gpu_ms(self, gpu_ms: float) -> None:
        if 0.1 <= gpu_ms <= 200.0:
            self.gpu_ms_ring.append(round(float(gpu_ms), 2))

    def maybe_capture(self, frame_idx: int, slot_fd: int, slot_mmap, *,
                      meta_rows: int = 0, l5_bars=(0, 0, 0, 0),
                      rpu_bytes: bytes | None = None,
                      rpu_mode: str = "dv_ref", trims_on: bool = True,
                      shot_hash: int = 0, grid: int = 81,
                      route_label: str = "81³ 映射",
                      curve_name: str = "spline", gamma: float = 1.0,
                      dst_peak: float = 100.0, dst_black: float = 0.005,
                      src_peak: float = 0.0, src_avg: float = 0.0,
                      src_peak_pq: float = 0.0, src_avg_pq: float = 0.0,
                      l1_min_nits: float = 0.005,
                      l1_avg_nits: float = 0.0, l1_max_nits: float = 0.0,
                      dvfix_active: bool = False,
                      hdr10plus_active: bool = False,
                      container: str = "bt2020",
                      lut_slot: str = "", lut_active: bool = False) -> bool:
        if self._analyze_fn is None or (frame_idx % 6) != 0 or self._pending:
            return False
        if not scope_demand_active():
            return False
        if slot_mmap is None or len(slot_mmap) < self.height * self.pitch:
            return False

        l5_l, l5_r, l5_t, l5_b = (int(l5_bars[0]), int(l5_bars[1]), int(l5_bars[2]), int(l5_bars[3]))
        y_lo = max(int(meta_rows), l5_t, 0)
        y_hi = min(self.height, self.height - max(0, l5_b))
        if y_hi - y_lo < self.NUM_ROWS * 2:
            y_lo = max(int(meta_rows), 0)
            y_hi = self.height
        span_y = max(self.NUM_ROWS, y_hi - y_lo)
        x0 = max(0, l5_l)
        x1 = min(self.width, self.width - max(0, l5_r))
        if x1 - x0 < 64:
            x0, x1 = 0, self.width

        bidx = self._write_idx
        dst_mv = self._mvs[bidx]
        p = self.pitch
        try:
            slot_mv = memoryview(slot_mmap)
            fcntl.ioctl(slot_fd, 0x40086200, struct.pack("=Q", 1))
            try:
                for r in range(self.NUM_ROWS):
                    y = min(self.height - 1, y_lo + ((r * 2 + 1) * span_y) // (self.NUM_ROWS * 2))
                    dst_mv[r * p:(r + 1) * p] = slot_mv[y * p:(y + 1) * p]
            finally:
                fcntl.ioctl(slot_fd, 0x40086200, struct.pack("=Q", 5))
        except OSError:
            return False

        with self._lock:
            self._write_idx = 1 - bidx
            self._job = (
                bidx, x0, x1,
                bytes(rpu_bytes) if rpu_bytes else b"",
                str(rpu_mode), bool(trims_on), int(shot_hash), int(grid),
                str(route_label), str(curve_name), float(gamma),
                float(dst_peak), float(dst_black),
                float(src_peak), float(src_avg),
                float(src_peak_pq), float(src_avg_pq),
                float(l1_min_nits), float(l1_avg_nits), float(l1_max_nits),
                tuple(int(v) for v in l5_bars[:4]),
                bool(dvfix_active), bool(hdr10plus_active),
                str(container), str(lut_slot), bool(lut_active),
            )
            self._pending = True
        self._wake.set()
        return True

    def _worker_loop(self) -> None:
        C = self._C
        try:
            os.sched_setaffinity(0, {0, 1, 2, 3})
        except (AttributeError, OSError):
            pass

        hist_arr = (C.c_uint32 * 128)()
        parade_arr = (C.c_uint16 * 576)()
        uv_arr = (C.c_uint16 * 1280)()
        stats_arr = (C.c_uint32 * 2)()
        c_act65 = (C.c_uint16 * 65)()
        c_ref65 = (C.c_uint16 * 65)()
        rpu_math = (C.c_int32 * 12)()

        while not self._stop.is_set():
            if not self._wake.wait(0.5):
                continue
            self._wake.clear()
            if self._stop.is_set():
                break
            with self._lock:
                job = self._job
                self._job = None
            if job is None:
                self._pending = False
                continue
            try:
                self._process_job(job, hist_arr, parade_arr, uv_arr, stats_arr,
                                  c_act65, c_ref65, rpu_math)
            except Exception:
                pass
            finally:
                self._pending = False

    def _process_job(self, job, hist_arr, parade_arr, uv_arr, stats_arr,
                     c_act65, c_ref65, rpu_math) -> None:
        C = self._C
        (bidx, x0, x1, rpu_raw, rpu_mode, trims_on, shot_hash, grid,
         route_label, curve_name, gamma, dst_peak, dst_black,
         src_peak, src_avg, src_peak_pq, src_avg_pq,
         l1_min_nits, l1_avg_nits, l1_max_nits,
         l5_bars, dvfix_active, hdr10plus_active,
         container, lut_slot, lut_active) = job
        if src_peak <= 0.0 and src_peak_pq > 0.0:
            src_peak = pq_to_nits(src_peak_pq)
        if src_avg <= 0.0 and src_avg_pq > 0.0:
            src_avg = pq_to_nits(src_avg_pq)

        raw_buf = self._bufs[bidx]
        c_buf = (C.c_uint8 * self.row_buf_bytes).from_buffer(raw_buf)
        rmode_i = {"dv_ref": 1, "custom": 2, "hybrid": 3}.get(rpu_mode, 1) if self.is_tvled else 0
        trims_i = 1 if trims_on else 0
        rpu_ptr = C.c_char_p(rpu_raw) if rpu_raw else None

        uv_n = self._analyze_fn(
            C.addressof(c_buf), self.row_buf_bytes,
            self.width, self.NUM_ROWS, self.pitch,
            x0, x1, 1 if (self.is_tvled and not dvfix_active) else 0,
            rpu_ptr, len(rpu_raw), rmode_i, trims_i,
            hist_arr, parade_arr, uv_arr, stats_arr,
        )
        if uv_n < 0:
            return

        meas_peak = float(stats_arr[0])
        meas_avg = float(stats_arr[1])
        eff_peak = l1_max_nits if (self.is_tvled and l1_max_nits > 0) else (src_peak if src_peak > 0 else meas_peak)
        eff_avg = l1_avg_nits if (self.is_tvled and l1_avg_nits > 0) else (src_avg if src_avg > 0 else meas_avg)

        if self.is_tvled and shot_hash:
            if self._last_shot_hash is not None and shot_hash != self._last_shot_hash:
                self.shot_cuts += 1
            self._last_shot_hash = shot_hash
        else:
            cur_h = [int(hist_arr[i]) for i in range(128)]
            tot = sum(cur_h)
            if self._prev_hist is not None and tot > 0:
                diff = sum(abs(a - b) for a, b in zip(cur_h, self._prev_hist))
                if diff * 100 >= tot * 42:
                    self.shot_cuts += 1
            self._prev_hist = cur_h

        self.luma_ring.append([int(round(eff_peak)), int(round(eff_avg))])

        max_bin = max((int(hist_arr[i]) for i in range(128)), default=1) or 1
        hist_norm = [round(int(hist_arr[i]) / max_bin, 4) for i in range(128)]

        parade = {"avail": True}
        for ci, ch_key in enumerate(("r", "g", "b")):
            base = ci * 64 * 3
            parade[ch_key] = [
                [int(parade_arr[base + col * 3]),
                 int(parade_arr[base + col * 3 + 1]),
                 int(parade_arr[base + col * 3 + 2])]
                for col in range(64)
            ]

        samples = [
            [round(int(uv_arr[k * 5]) / 10000.0, 4),
             round(int(uv_arr[k * 5 + 1]) / 10000.0, 4),
             int(uv_arr[k * 5 + 2]),
             int(uv_arr[k * 5 + 3]),
             int(uv_arr[k * 5 + 4])]
            for k in range(min(256, uv_n))
        ]

        is_passthrough = (route_label == "原生直通")
        pts_act = [round(k / 64.0, 4) for k in range(65)]
        pts_ref = list(pts_act)
        knee_nits = round(dst_peak * 0.65, 1)
        rpu_math_list = [0] * 12
        if not is_passthrough and self._curve_fn is not None:
            cname_b = (curve_name or "spline").encode("ascii", "ignore") or b"spline"
            ok = self._curve_fn(
                rpu_ptr if (self.is_tvled and not dvfix_active) else None,
                len(rpu_raw) if (self.is_tvled and not dvfix_active) else 0,
                rmode_i, trims_i, cname_b,
                eff_peak, eff_avg, dst_peak, dst_black, gamma, 0,
                c_act65, c_ref65, rpu_math,
            )
            if ok == 1:
                pts_act = [round(int(c_act65[k]) / 4095.0, 4) for k in range(65)]
                pts_ref = [round(int(c_ref65[k]) / 4095.0, 4) for k in range(65)]
                rpu_math_list = [int(rpu_math[k]) for k in range(12)]
                knee_nits = round(rpu_math_list[11] / 10.0, 1)
                if self.is_tvled and not dvfix_active and rpu_math_list[0] == 1 and rpu_math_list[2] >= 0:
                    l1_min_nits = pq_to_nits(rpu_math_list[2] / 4095.0)

        period_ms = round(1000.0 / self.nominal_fps, 2)
        budget_ms = round(period_ms - 1.5, 2)
        hyst_ms = round(budget_ms - 9.7, 2)

        payload = {
            "ts_mono_ms": time.monotonic_ns() // 1_000_000,
            "valid": True,
            "route": route_label,
            "engine": "passthrough" if is_passthrough else "gpu",
            "domain": "pq",
            "hdcp_protected": False,
            "dvfix_active": dvfix_active,
            "hdr10plus_active": hdr10plus_active,
            "grid": 0 if is_passthrough else grid,
            "fps_nominal": round(self.nominal_fps, 3),
            "period_ms": period_ms,
            "budget_ms": budget_ms,
            "hyst_ms": hyst_ms,
            "gpu_ms_ring": [] if is_passthrough else list(self.gpu_ms_ring),
            "genlock_lines_ring": [],
            "luma_timeline_ring": list(self.luma_ring),
            "hist_128": hist_norm,
            "parade_64": parade,
            "cie_uv": {
                "avail": True,
                "container": container,
                "lut_slot": "" if is_passthrough else lut_slot,
                "lut_active": False if is_passthrough else lut_active,
                "samples": samples,
            },
            "curve": {
                "mode": "passthrough" if is_passthrough else (rpu_mode if (self.is_tvled and not dvfix_active) else curve_name),
                "curve_name": curve_name,
                "trims_enabled": trims_on,
                "gamma": round(gamma, 3),
                "target_peak_nits": round(dst_peak, 1),
                "target_black_nits": round(dst_black, 4),
                "l1_min_nits": round(l1_min_nits, 4),
                "l1_avg_nits": round(eff_avg, 1),
                "l1_max_nits": round(eff_peak, 1),
                "knee_nits": knee_nits,
                "shot_cuts": self.shot_cuts,
                "frame0_sync": bool(not is_passthrough and self.is_tvled and not dvfix_active),
                "l5_bars": list(l5_bars),
                "l5_clamp_active": bool(self.is_tvled and any(v > 0 for v in l5_bars)),
                "rpu_math": rpu_math_list,
                "pts_active_65": pts_act,
                "pts_ref_65": pts_ref,
            },
        }
        _atomic_write_small(SCOPE_LIVE_PATH, self._json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        try:
            self._worker.join(timeout=0.4)
        except RuntimeError:
            pass
        try:
            SCOPE_LIVE_PATH.unlink(missing_ok=True)
        except OSError:
            pass
