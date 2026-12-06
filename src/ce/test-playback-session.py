"""Exercise the frame limit and the bounded log collector without an HDMI device."""
import ast
from contextlib import redirect_stdout
import errno
import io
import os
from pathlib import Path
import runpy
import select
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import Mock

here = Path(__file__).resolve().parent
collect = runpy.run_path(str(here / "playback-log.py"))["collect"]
sink = io.BytesIO()
lines = (b"tick 12345\nV13D1_STOP_DEC_RC=0 ok\n" * 10000 +
         b"V13D1_FAIL_X " + b"x" * 4096 +
         b"\ncapture_queue_ended epoch=1 delivered=12000\nTraceback (most recent call last):\n"
         b"ConnectionResetError: grant socket closed\n")
collect(io.BytesIO(lines), sink)
assert len(sink.getvalue().splitlines()) == 4 and len(sink.getbuffer()) < 1200
assert b"ConnectionResetError: grant socket closed" in sink.getvalue()

source = (here / "resident-loop.py").read_text()
node, = [n for n in ast.parse(source).body if getattr(n, "name", "") == "queue_notices"]
with tempfile.TemporaryDirectory() as path:
    calls = 0
    def pop(ctl, op, token, mutate):
        global calls
        if calls == 12000:
            raise OSError(errno.ESHUTDOWN, "retired")
        calls += 1
        token[:] = struct.pack("=4Q", 1, calls % 10, calls, calls)
    poll = Mock()
    poll.poll.return_value = [(42, select.POLLIN)]
    env = dict(DIR=Path(path), EPOCH=1, COUNT=360, PLAYBACK=False, select=select,
               os=os, time=time, clock=time.monotonic_ns, struct=struct,
               fcntl=SimpleNamespace(ioctl=pop))
    exec(ast.get_source_segment(source, node), env)
    ctl = Mock()
    ctl.fileno.return_value = 42
    from unittest.mock import patch
    with patch.object(select, "poll", return_value=poll):
        assert len(list(env["queue_notices"](ctl, {}))) == 360
        env["PLAYBACK"] = True
        calls = 0
        captured = io.StringIO()
        with redirect_stdout(captured):
            try:
                for slot, seq, irq in env["queue_notices"](ctl, {}):
                    assert slot == seq % 10 and seq == irq
            except SystemExit as exc:
                assert exc.code == 75
            else:
                raise AssertionError("Expected a retired generation")
        assert captured.getvalue() == "capture_queue_ended epoch=1 delivered=12000\n"
        peer = Mock()
        peer.fileno.return_value = 77
        poll.poll.return_value = [(77, select.POLLRDHUP), (42, select.POLLHUP)]
        with redirect_stdout(io.StringIO()):
            try:
                next(env["queue_notices"](ctl, {}, peer))
            except SystemExit as exc:
                assert exc.code == 75
            else:
                raise AssertionError("A simultaneous hangup must consume the driver's retirement")
        poll.poll.return_value = [(77, select.POLLRDHUP)]
        try:
            next(env["queue_notices"](ctl, {}, peer))
        except ConnectionError:
            pass
        else:
            raise AssertionError("Peer hangup alone must not count as input retirement")

# Run the actual supervisor's input-end branch with independently varied
# reader, native, driver and pool evidence. No device access is needed here.
supervisor = (here / "run-night-arc-burst.sh").read_text()
start = supervisor.index('    reader_rc=0\n')
end = supervisor.index('    [ "$reader_rc" -eq 0 ]', start)
branch = supervisor[start:end].replace("/sys/class/vdin/vdin0/nac_pool_session", '"$dir/pool"')
script = """set -eu
dir=$1; playback=1; display_trial=1; epoch=7
dmesg() { cat "$dir/driver"; }
(exit "$2") & reader=$!
(exit 0) & reader_log_pid=$!
(exit 0) & native_log_pid=$!
(exit 1) & pid=$!
""" + branch + "\nexit 88\n"
with tempfile.TemporaryDirectory() as path:
    root = Path(path)
    for code, missing, expected in [(75, "", 0), (76, "", 0), (76, "native", 1),
                                    (76, "driver", 1), (76, "pool", 1), (1, "", 1)]:
        reader = ("capture_peer_ended epoch=7 completed=2640 error=ConnectionResetError"
                  if code == 76 else "capture_queue_ended epoch=7 delivered=2640")
        (root / "reader.log").write_text(reader + "\n")
        (root / "native").write_text("V13D1_EXIT_RC=1 done\nV13D1_STOP_DEC_RC=0 ok\nV13D1_CLOSE_VDIN_RC=0\n" +
                                    ("" if missing == "native" else "V13D1_CONFIRMED_TIMING_CHANGE=1 rate=5999\n"))
        (root / "driver").write_text("arc_retire epoch=7 last=1 rdma=1 gpu=1 mif=1 display=1 refs=1 retired=" +
                                    ("0" if missing == "driver" else "1") + "\n")
        (root / "pool").write_text("active=0 epoch=0 slots=0 writer_enabled=0\n" if missing != "pool" else "active=1\n")
        result = subprocess.run(["sh", "-c", script, "supervisor", path, str(code)])
        assert result.returncode == expected, (code, missing, result.returncode)
print("PASS: bounded queues and logs, 12000 deliveries, both shutdown orders and supervisor retirement gates")
