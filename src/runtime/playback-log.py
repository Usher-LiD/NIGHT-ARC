"""Keep a finite set of lifecycle records for one playback session in /run."""
import re
import sys

events = re.compile(rb"^(NAC_OWNER_WRITER_STARTED|V13D1_CONFIRMED_RX_LOSS|V13D1_CONFIRMED_TIMING_CHANGE|"
                    rb"V13D1_STOP_DEC_RC|V13D1_CLOSE_VDIN_RC|V13D1_EXIT_RC|NIGHT_ARC_SDR_READY|NIGHT_ARC_FIRST_FLIP|"
                    rb"capture_queue_ended|capture_peer_ended)(?=[= ])")
errors = re.compile(rb"NIGHT_ARC_PRESENT_ERROR|Traceback|^V13D1_\w+_RC=-[0-9]+|^V13D1_FAIL_")
exception = re.compile(rb"^(?:[\w.]+Error|[\w.]+Exception|SystemExit):")


def collect(source, sink):
    seen = set()
    for line in source:
        match = events.match(line)
        key = match[1] if match else None
        if errors.search(line):
            key = b"error"
        elif exception.match(line):
            key = b"exception-detail"
        if key is not None and key not in seen:
            seen.add(key)
            sink.write(line.rstrip()[:1024]+b"\n")
            sink.flush()


if __name__ == "__main__":
    collect(sys.stdin.buffer, sys.stdout.buffer)
