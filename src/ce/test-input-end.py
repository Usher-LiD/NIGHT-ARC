"""Replay the queue reader and short-session acceptance branch with field evidence."""
import ast
import errno
import os
from pathlib import Path
import select
import subprocess
import tarfile
import tempfile
import time
from types import SimpleNamespace

here = Path(__file__).parent
code = (here / "resident-loop.py").read_text()
fn = next(f for f in ast.parse(code).body if getattr(f, "name", None) == "queue_notices")
reader = ast.get_source_segment(code, fn)
shell = (here / "run-night-arc-burst.sh").read_text()
branch = shell[shell.index('    if { [ "$reader_rc" = 75 ]'):shell.index('    [ "$reader_rc" -eq 0 ]')]
with tempfile.TemporaryDirectory() as temp:
    directory = Path(temp)
    for flags, error, expected in [(select.POLLIN, errno.ESHUTDOWN, 75), (select.POLLHUP, errno.ESHUTDOWN, 75),
                                  (select.POLLIN, errno.EIO, errno.EIO), (select.POLLERR, errno.ESHUTDOWN, None),
                                  (select.POLLHUP, errno.EAGAIN, -1)]:
        def ioctl(*args):
            raise OSError(error, os.strerror(error))
        poller = SimpleNamespace(register=lambda *a: None, poll=lambda ms: [(7, flags)])
        ns = dict(select=SimpleNamespace(**{k:getattr(select,k) for k in ("POLLIN","POLLHUP","POLLERR","POLLNVAL")},
                                         poll=lambda:poller), DIR=directory, EPOCH=12, COUNT=360, PLAYBACK=False,
                  clock=time.monotonic_ns, os=os, time=time, fcntl=SimpleNamespace(ioctl=ioctl))
        exec(reader, ns)
        try:
            next(ns["queue_notices"](SimpleNamespace(fileno=lambda:7), {}))
        except SystemExit as e:
            assert expected == e.code
        except OSError as e:
            assert expected == e.errno
        except RuntimeError:
            assert expected == -1
        else:
            raise AssertionError("unexpected frame")
    for trial in ("EgUqNR", "l9zvRV"):
        with tarfile.open(here / f"integrated-test.{trial}-complete.tar.gz") as t:
            def read(name): return t.extractfile("./"+name).read().decode()
            epoch = read("epoch").strip()
            native, retirement = read("native"), read("retirement")
            assert "Errno 108" in read("reader.err")
        rc = "0" if trial=="EgUqNR" else "1"
        for fault in ("", "stale", "retained", "pool", "display", "reader", "kind"):
            (directory/"native").write_text(native.replace("V13D1_CONFIRMED_", "OTHER_") if fault=="kind"
                                          else native+("\nNIGHT_ARC_PRESENT_ERROR\n" if fault=="display" else ""))
            (directory/"retirement").write_text(retirement.replace(" retired=1"," retired=0") if fault=="retained" else retirement)
            (directory/"reader.log").write_text(f"capture_queue_ended epoch={epoch if fault!='stale' else '1'} delivered=5\n")
            (directory/"pool").write_text("active=1" if fault=="pool" else "active=0 epoch=0 slots=0 writer_enabled=0\n")
            script = ('set -eu\ndir=$PWD\ndisplay_trial=1\nplayback=0\nepoch='+epoch+'\nreader_rc='+("1" if fault=="reader" else "75")+
                      '\ndmesg() { cat retirement; }\n(exit '+rc+') & pid=$!\nsleep 5 & audit=$!\ntrap \'kill "$audit" 2>/dev/null || :\' EXIT\n'+
                      branch.replace("/sys/class/vdin/vdin0/nac_pool_session", '"$dir/pool"').replace("trap - EXIT","true")+'\nexit 1')
            result=subprocess.run(["sh","-c",script],cwd=directory)
            assert (result.returncode==0) == (not fault), (trial,fault,result.returncode)
print("PASS queue ioctl/poll and both archived sessions, including six rejected faults per session")
