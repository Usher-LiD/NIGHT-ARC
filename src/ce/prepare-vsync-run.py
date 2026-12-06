"""Generate the menu-follow watchdog for the locally verified VSYNC image."""
from hashlib import sha256
from pathlib import Path

here = Path(__file__).resolve().parent
runner = (here / "run-file-owner.sh").read_text()
kernel = sha256((here / "nac-vsync-boot.img").read_bytes()).hexdigest()
binary = sha256((here / "v13d1-vsync-menu.aarch64").read_bytes()).hexdigest()
for old, new in (
    ("v13d1-owner.aarch64", "v13d1-vsync-menu.aarch64"),
    ("5bd24ff94004a94c024eca8989e4b934e5f61fcbfb27240124a94220b8fe76a9", binary),
    ("60bb1d0b5dfb188a275d121c875cb024066944d5b3c9cdee0035ea0b6c141833", kernel),
    ("NAC_FileOwner_", "NAC_Vsync_"),
    ('    cat "$slots" > "$DIR/pool-after.txt"',
     """    dmesg | grep -F "nac_mif_vsync epoch=$epoch " > "$DIR/vsync.txt" || fail NO_VSYNC_SAMPLES
    cat "$slots" > "$DIR/pool-after.txt" """.rstrip()),
):
    if runner.count(old) != 1:
        raise ValueError(f"Expected exactly one occurrence of {old}")
    runner = runner.replace(old, new)
(here / "run-vsync-menu.sh").write_bytes(runner.encode())
