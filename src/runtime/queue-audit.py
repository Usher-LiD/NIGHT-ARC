"""Audit bounded T7 queue trials independently of the EGL consumer's slot choices."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
from runpy import run_path
import select
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


HERE = Path(__file__).resolve().parent
verify_records = run_path(str(HERE / "verify-rewrite-windows.py"))["verify_records"]
REUSE = re.compile(r";nac_burst_reuse epoch=\d+ slot=(\d+) seq=(\d+)")


def run(directory, epoch, count):
    if count not in (360, 2160):
        raise ValueError("Unsupported trial length")
    seconds = int((count - 360) / 24) + (58 if os.environ.get("NIGHT_ARC_MAP") else 45)
    deadline = time.monotonic() + seconds
    epoch_tag = f" epoch={epoch} "
    reused = set()
    finish_at = deadline
    with TemporaryDirectory(prefix="night-arc-rewrite-", dir="/tmp") as tmp, ExitStack() as stack:
        scratch = Path(tmp)
        if (directory / "keep-rewrite-trace").exists():
            def save_trace():
                for name in ("bus.bin", "bus-summary", "slot-trace.txt", "slot-trace-ready", "expect-qualified"):
                    if (scratch / name).is_file():
                        shutil.copyfile(scratch / name, directory / name)
            stack.callback(save_trace)
        def finish(proc):
            (scratch / "stop").touch()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=4)

        def start(cmd, **options):
            proc = subprocess.Popen(cmd, **options)
            stack.callback(finish, proc)
            return proc

        fd = os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK)
        stack.callback(os.close, fd)
        os.lseek(fd, 0, os.SEEK_END)
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        bus_summary = stack.enter_context((scratch / "bus-summary").open("wb"))
        sampler = start([sys.executable, str(HERE / "sample-t7-write-path.py"), "--seconds", str(seconds+5),
                         "--trace", str(scratch / "bus.bin"), "--stop-file", str(scratch / "stop")],
                        stdout=bus_summary)
        tracer = start(["sh", str(HERE / "trace-queue-slots.sh"), tmp, str((seconds+5)*10), "audit"])
        with (directory / "history").open("w", buffering=1) as history:
            while time.monotonic() < deadline:
                if sampler.poll() is not None or tracer.poll() is not None:
                    raise RuntimeError("Hardware trace ended before the audit")
                if (scratch / "slot-trace-ready").exists() and (scratch / "bus.bin").exists():
                    (directory / "audit-ready").touch()
                    break
                time.sleep(.02)
            while time.monotonic() < finish_at:
                if not poller.poll(50):
                    continue
                line = os.read(fd, 16384).decode(errors="replace")
                if epoch_tag not in line:
                    continue
                if not any(n in line for n in (";nac_queue_", ";nac_burst_", ";nac_stream_rewrite")):
                    continue
                history.write(line)
                if ";nac_burst_write_while_held " in line:
                    raise RuntimeError("Write request while a slot was held")
                match = REUSE.search(line)
                if match:
                    key = match.groups()
                    if key in reused or len(reused) >= count:
                        raise RuntimeError(f"Unexpected reuse {key}")
                    reused.add(key)
                    if len(reused) == count:
                        # Selection precedes the native completion by two 4K24 frames.
                        # Keep recording past it; the verifier must find the real IRQ.
                        finish_at = min(deadline, time.monotonic()+.5)
        if len(reused) != count:
            raise RuntimeError(f"Observed {len(reused)}/{count} unique slot reuses")
        (scratch / "stop").touch()
        for proc in (sampler, tracer):
            if proc.wait(timeout=4) != 0:
                raise RuntimeError("Incomplete hardware trace")
        def read(name):
            root = directory if name in ("pool", "epoch", "history", "frames.jsonl") else scratch
            return (root / name).read_bytes()

        # The EGL reader buffers its JSONL output until close. It can finish after
        # the last VDIN reuse; no additional sampling is needed while it flushes.
        while time.monotonic() < deadline:
            frames = directory / "frames.jsonl"
            if frames.exists() and frames.read_bytes().count(b"\n") == count:
                break
            time.sleep(.1)
        if int(read("epoch")) != epoch:
            raise RuntimeError("Changed trial epoch")
        verified_start = time.monotonic()
        result = verify_records(read, count, reference=False, expect_qualified=(scratch/"expect-qualified").exists())
        result["verification_seconds"] = round(time.monotonic()-verified_start, 3)
        (directory/"rewrite-audit.json").write_text(json.dumps(dict(epoch=epoch, **result))+"\n")


if __name__ == "__main__":
    def terminate(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    run(Path(sys.argv[1]), int(sys.argv[2]), int(os.environ.get("NIGHT_ARC_FRAME_COUNT", "360")))
