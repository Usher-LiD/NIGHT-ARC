"""Bounded, CPU-only field diagnostics. Run independently of the video services."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
import uuid
import zipfile

import backend


ROOT = backend.CONFIG_DIR / "diagnostics"
RUN = Path("/run")
ALIVE = RUN / "nac-field-log/last-write"
JOURNAL_READY = RUN / "nac-field-log/journal-ready"
TX = Path("/sys/class/amhdmitx/amhdmitx0")
RX = Path("/sys/class/hdmirx/hdmirx0")
VIDEO = Path("/sys/class/video")
VPP = Path("/sys/class/amvecm")
BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
LIMIT = 2 * 1024 * 1024
FILES = 8
HEARTBEAT = 60
JOURNAL_PATTERN = (r"NIGHT_ARC_(FIRST_FLIP|SDR_(READY|REQUEST)|PRESENT_ERROR)|NAC_(LL422_ROUTE|OWNER_|(?:GPU|LL422)_HANDOFF_VPP|DVFIX)|"
                   r"NAC_HDMI_RECOVERY|V13D1_(ABORT_STALE_MUTE|CONFIRMED|STOP_DEC_RC|CLOSE_VDIN_RC|EXIT_RC|FAIL_|MODE_MATCH)|"
                   r"nac_vpp|nac_rpu|nac_hdcp|"
                   r"observed_ms|timeout|timed out|fail|error|retire|quarantin|reboot|"
                   r"irq .*nobody cared|disabling irq|watchdog|kernel panic|out of memory|oom-kill|"
                   r"Oops|Call trace|Unable to handle|BUG:|hotplug|hdmi.*(hpd|unlock)|"
                   r"arc_(mif_stop|retire|reset_stop)|nac_mif_stop|Main process exited|Scheduled restart")


def read(path, size=8192):
    try:
        with Path(path).open("rb") as src:
            return src.read(size).decode("utf-8", "replace").strip()
    except OSError:
        return ""


def select(data, keys):
    return {k: data[k] for k in keys if k in data}


def revision(path):
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def utc(stamp=None):
    return datetime.fromtimestamp(time.time() if stamp is None else stamp, timezone.utc).isoformat(timespec="milliseconds")


@contextmanager
def locked():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (ROOT / ".lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def logpath(index, stem):
    return ROOT / (f"{stem}.{index}.jsonl" if index else f"{stem}.jsonl")


def write(kind, data, *, marked=False, durable=False):
    record = dict(utc=utc(), boot=BOOT, mono_ms=time.monotonic_ns() // 1_000_000, event=kind, data=data)
    line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    stem, limit, count = ("marks", 256 * 1024, 2) if marked else ("events", LIMIT, FILES)
    with locked():
        path = logpath(0, stem)
        if path.exists() and path.stat().st_size + len(line) > limit:
            for i in range(count - 1, 0, -1):
                old = logpath(i - 1, stem)
                if old.exists():
                    old.replace(logpath(i, stem))
        with path.open("ab") as dst:
            dst.write(line)
            if durable or marked:
                dst.flush()
                os.fsync(dst.fileno())
        if durable or marked:
            directory = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    return record


def recording():
    try:
        age = time.monotonic() - float(ALIVE.read_text())
        return 0 <= age < HEARTBEAT + 10 and JOURNAL_READY.is_file()
    except (OSError, ValueError):
        return False


def archive():
    # Holding open descriptors gives each download a consistent cutoff even during rotation.
    opened = []
    try:
        with locked():
            for stem, count in (("events", FILES), ("marks", 2)):
                for i in reversed(range(count)):
                    p = logpath(i, stem)
                    if p.exists():
                        f = p.open("rb")
                        opened.append((f, p.name, os.fstat(f.fileno()).st_size))
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            z.writestr("info.json", json.dumps(dict(schema=1, exported_utc=utc(), boot=BOOT,
                       release=Path(__file__).resolve().parent.name, recording=recording(),
                       order="Highest numbered file is oldest; unnumbered is newest. mono_ms is per boot.")))
            for f, name, length in opened:
                remaining = length
                with z.open(name, "w") as entry:
                    while remaining > 0:
                        chunk = f.read(min(262144, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        if b"\x00" in chunk:
                            chunk = chunk.replace(b"\x00", b"")
                        if chunk:
                            entry.write(chunk)
        return output.getvalue()
    finally:
        for f, _, _ in opened:
            f.close()


def sample():
    rx = backend.locked_input()
    info = backend.fields("/sys/class/display/vinfo")
    routes = read("/sys/class/vfm/map")
    hdr = RUN / "night-arc-present"
    ll = list(RUN.glob("nac-ll422-panel-*"))
    presenters = ([("hdr", hdr)] if hdr.is_dir() else []) + [("ll422", p) for p in ll]
    return dict(rx=select(rx, ("Hactive", "Vactive", "Frame Rate", "Interlace", "Color Space",
                               "HDR EOTF", "Dolby Vision", "audio receive data")),
                rx_locked=bool(rx), rx_hdr=backend.input_hdr_text(rx) if rx else None,
                rx_hdr_register=read(RX / "hdmi_hdr_status"), rx_reported_depth=rx.get("Color Depth"),
                tx=backend.fields(TX / "config"), tx_hdr_register=read(TX / "hdmi_hdr_status"),
                hpd=read(TX / "hpd_state"), tx_ready=read(TX / "ready"),
                sync=select(info, ("sync_duration_num", "sync_duration_den")),
                vfm=re.findall(r"(?:dvhdmiin|cube3_v12d1)\s*\{[^}\n]+\}", routes),
                disable_video=read(VIDEO / "disable_video"), video_mute=read(VIDEO / "video_mute"),
                hdr_policy=read("/sys/module/aml_media/parameters/hdr_policy"), edid_selector=read(RX / "edid_select"),
                rx_auth=read(RX / "hdcp_auth_sts"), tx_video_mute=read(TX / "vid_mute"),
                edid_override_revision=revision(RUN / "night-arc-dv-edid.json"),
                presenter=[dict(kind=k, ready=(p / "present.switchable").is_file(),
                                mapped_route_published=(p / "present.route").is_file()) for k, p in presenters],
                requested=backend.mapping_requested(), panel_open=(RUN / "night-arc-panel.json").exists()
                and not (RUN / "night-arc-panel.hidden").exists(), cec_enabled=backend.cec_lipsync_enabled(),
                cec_status=read(RUN / "nac-lipsync/status"),
                engine=backend.active_mapping_engine(rx),
                vpp_mode=backend.vpp_low_latency_mode(),
                vpp_genlock=backend.vpp_genlock_enabled(),
                hdcp_ver=backend.hdcp_diag().get("hdcp_ver", 0),
                dvfix_active=(RUN / "night-arc/dvfix-override").is_file(),
                rpu_live=backend.live_rpu_telemetry(rx))


def signature(state):
    # Preserve measured frequency/delay in the record. Small meter jitter is not a route change.
    rx = state["rx"].copy()
    rate = rx.pop("Frame Rate", "")
    rx["nominal_hz"] = round(int(rate) / 100) if rate.isdecimal() else None
    return dict(state, rx=rx, cec_status=state["cec_status"].split(" · ")[0])


def context():
    try:
        edid = backend.downstream_edid()
        digest = hashlib.sha256(edid).hexdigest()
        display = dict(sha256=digest, model=backend.display_model(edid),
                       capabilities=sorted(backend.sink_capabilities(edid)))
        screen = backend.CONFIG_DIR / "screens" / digest
        display["settings"] = {key: backend.calibration_value(screen, key) for key in
                               ("peak", "black", "gamma", "ordinary_curve", "hdr10plus_choice", "lldv_depth",
                                "sdr_gamut", "vpp_output_range", "vpp_highlight_color", "vpp_adapt_speed",
                                "dv_rpu_mode", "dv_trims", "default_mapping",
                                "lut3d_enabled", "lut3d_bt709", "lut3d_dci_p3", "lut3d_bt2020")}
    except (ValueError, OSError) as exc:
        display = {"unavailable": str(exc)[:120]}
    try:
        overrides = select(json.loads(read(RUN / "night-arc-dv-edid.json", 32768)),
                           ("phase", "profile", "hdr10", "hdr10plus", "selector"))
    except (TypeError, ValueError):
        overrides = None
    # Counts only. No DMA buffer is acquired, mapped or read by the recorder.
    totals = re.search(r"Total (\d+) objects, (\d+) bytes", read("/sys/kernel/debug/dma_buf/bufinfo", 262144))
    pool = read("/sys/class/vdin/vdin0/nac_pool_slots", 4096).splitlines()
    packets = read(TX / "hdmitx_pkt_dump").splitlines()
    frames = read(VIDEO / "vframe_states").splitlines()
    return dict(display=display, edid_overrides=overrides, vdin0_pool=pool[:1],
                hdr_flip_progress=read(RUN / "night-arc-present/session/displayed"),
                vframe_state=[s for s in frames if s.startswith(("vframe", "vf index=", "cur vpts="))][:10],
                tx_packet_fields=[s for s in packets if s.startswith(("AVI.colorspace:", "AVI.colorimetry:",
                                  "AVI.extended_colorimetry:", "AVI.quantization_range:", "DRM.eotf:",
                                  "GCP.set_avmute:", "VSIF.", "DV."))][:32],
                video_layer1=read(VIDEO / "video_layer1_state"), rx_hw=read(RX / "hw_info"),
                rx_phy_diag=read(RX / "nac_phy_diag", 4096), rx_phy_bw4_eq=read(RX / "nac_phy_bw4_eq"),
                nac_hdcp_diag=read(RX / "nac_hdcp_diag", 4096) or None,
                nac_vpp_status=read(VPP / "nac_vpp_status", 4096) or None,
                nac_rpu_status=read(VPP / "nac_rpu_status", 4096) or None,
                vpp_policy_env=read(RUN / "night-arc/vpp-policy.env", 4096) or None,
                hdcp_session_latched=read(RUN / "night-arc/hdcp-session-latched", 256) or None,
                dvfix_override=read(RUN / "night-arc/dvfix-override", 256) or None,
                dma_buf=dict(objects=int(totals[1]), bytes=int(totals[2])) if totals else None,
                cec_physical_address=read("/sys/class/aocec/physical_addr"))


def mark(note, client_time=None):
    if not isinstance(note, str) or len(note) > 160:
        raise ValueError("问题描述最多 160 个字符")
    if client_time is not None and (not isinstance(client_time, str) or len(client_time) > 40):
        raise ValueError("客户端时间无效")
    ident = uuid.uuid4().hex[:12]
    row = write("incident", dict(id=ident, note=note.strip(), client_time=client_time,
                state=sample(), context=context(), recorder_active=recording()), marked=True)
    return dict(id=ident, utc=row["utc"], recording=row["data"]["recorder_active"])


def session_summaries(seen):
    for name in ("night-arc-playback-last", "nac-ll422-last-session.json"):
        path = RUN / name
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        version = (st.st_ino, st.st_mtime_ns, st.st_size)
        if version == seen.get(name):
            continue
        if name.endswith(".json"):
            if st.st_size > 262144:
                data = {"summary_too_large_bytes": st.st_size}
            else:
                try:
                    info = json.loads(read(path, 262144))
                except ValueError:
                    continue
                data = select(info, ("epoch", "end", "delivered", "presented", "toggles", "mode", "input",
                                     "output", "prewarm_ms", "retired_claim"))
                data["transport12"] = [select(item, ("config", "avi", "first_flip_verified", "setup_ns"))
                                       for item in (info.get("transport12") or [])[-2:]]
        else:
            data = {"summary": read(path, 64 * 1024)}
        write("session_summary", dict(file=name, file_utc=utc(st.st_mtime), **data), durable=True)
        seen[name] = version


def journal(stop):
    # This CoreELEC build has journal matches but no PCRE2. Filter messages in the worker.
    cec_unit = "nac-lipsync@" + Path(__file__).resolve().parent.name + ".service"
    interesting = re.compile(JOURNAL_PATTERN, re.I)
    args = ["journalctl", "-b", "--follow", "--since=-10s", "--no-pager", "-o", "json",
            "--output-fields=MESSAGE,_SYSTEMD_UNIT,UNIT,_TRANSPORT,PRIORITY", "_SYSTEMD_UNIT=night-arc.service", "+",
            "_SYSTEMD_UNIT=night-arc-model-capture.service", "+",
            "_SYSTEMD_UNIT=" + cec_unit, "+", "UNIT=night-arc.service", "UNIT=night-arc-model-capture.service",
            "UNIT=" + cec_unit, "UNIT=night-arc-web.service", "+", "_TRANSPORT=kernel",
            *(f"PRIORITY={n}" for n in range(7))]
    while not stop.is_set():
        with subprocess.Popen(args, stdout=subprocess.PIPE) as proc:
            JOURNAL_READY.touch()
            start = time.monotonic()
            count = skipped = 0
            for line in proc.stdout:
                if stop.is_set():
                    break
                now = time.monotonic()
                if now - start >= 10:
                    if skipped:
                        write("journal_rate_limit", {"skipped": skipped})
                    start, count, skipped = now, 0, 0
                entry = json.loads(line)
                msg = entry.get("MESSAGE")
                if not isinstance(msg, str) or msg.startswith(("NIGHT_ARC_OSD_DRAWN", "V13D1_LIVE_TICK")):
                    continue
                if not entry.get("UNIT") and not interesting.search(msg):
                    continue
                if count >= 30:
                    skipped += 1
                    continue
                count += 1
                write("journal", dict(source=entry.get("UNIT") or entry.get("_SYSTEMD_UNIT") or entry.get("_TRANSPORT"),
                      msg=msg[:1500], journal_utc=utc(int(entry["__REALTIME_TIMESTAMP"]) / 1e6),
                      journal_mono_ms=int(entry["__MONOTONIC_TIMESTAMP"]) // 1000,
                      cursor=entry.get("__CURSOR")))
            proc.terminate()
        JOURNAL_READY.unlink(missing_ok=True)
        if not stop.is_set():
            write("journal_interrupted", {"returncode": proc.returncode})
            stop.wait(5)


def run():
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    write("recorder_start", dict(release=Path(__file__).resolve().parent.name, kernel=os.uname().release), durable=True)
    for p in Path("/sys/fs/pstore").glob("*ramoops*"):
        if not p.is_file():
            continue
        raw = read(p, 512 * 1024)
        faults = [s[-320:] for s in raw.splitlines() if re.search(
            r"Kernel panic|Oops:|Unable to handle kernel|watchdog.*lockup|Call trace:|\b(?:pc|lr)\s*:", s, re.I)]
        if faults:
            write("prior_kernel_record", dict(file=p.name, sha256=hashlib.sha256(raw.encode()).hexdigest(),
                  source_boot_unknown=True, lines=faults[-30:]))
    worker = threading.Thread(target=journal, args=(stop,), daemon=True)
    worker.start()
    previous = None
    heartbeat = 0
    seen = {}
    while not stop.is_set():
        if not worker.is_alive():
            raise RuntimeError("journal reader exited")
        state = sample()
        key = signature(state)
        now = time.monotonic()
        if key != previous or now >= heartbeat:
            write("change" if previous != key else "heartbeat", dict(state=state, context=context()),
                  durable=previous != key)
            ALIVE.write_text(str(now))
            previous, heartbeat = key, now + HEARTBEAT
        session_summaries(seen)
        stop.wait(1)
    write("recorder_stop", {}, durable=True)
    ALIVE.unlink(missing_ok=True)
    JOURNAL_READY.unlink(missing_ok=True)


if __name__ == "__main__":
    run()
