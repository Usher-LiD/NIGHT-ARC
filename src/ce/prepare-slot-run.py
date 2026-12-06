"""Pin the stopped-pool diagnostic runner to the independently built image."""
from hashlib import sha256
from pathlib import Path

here = Path(__file__).resolve().parent
runner = (here / "run-current-film.sh").read_text()
digest = sha256((here / "nac-slot-hold-boot.img").read_bytes()).hexdigest()
for old, new in (
    ("60bb1d0b5dfb188a275d121c875cb024066944d5b3c9cdee0035ea0b6c141833", digest),
    ("NAC_FileOwner_", "NAC_SlotHold_"),
    ('sleep 2\nprintf \'0\\n\' > "$instance/tracing_on"', 'sleep 4\nprintf \'0\\n\' > "$instance/tracing_on"'),
    ('while kill -0 "$NATIVE_PID" 2>/dev/null;do\n  sleep 2',
     'while kill -0 "$NATIVE_PID" 2>/dev/null;do\n  if [ "$observed" = 0 ]; then sleep 0.2; else sleep 2; fi'),
    ('echo "V13D1_NATIVE_RC=$NATIVE_RC"',
     '''echo "V13D1_NATIVE_RC=$NATIVE_RC"
dmesg | grep -E "nac_(slot_hold|slot_release|mif_vsync) epoch=$epoch " > "$DIR/slot-history.txt" || fail NO_SLOT_HISTORY'''),
):
    if runner.count(old) != 1:
        raise ValueError(f"Unexpected runner context: {old}")
    runner = runner.replace(old, new)
(here / "run-slot-current.sh").write_bytes(runner.encode())
