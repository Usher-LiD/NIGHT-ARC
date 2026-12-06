#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
ce=$(cd "$here/../../.." && pwd)
base="$ce/../controller-base"
uapi=${NAC_UAPI:?Set NAC_UAPI to the matching common_drivers/include/uapi}
dest=$(realpath -m "${1:?Specify an output directory}")
mkdir -p "$dest"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
cp -r "$base/src" .
cp "$here/keyboard-osd.inc" "$here/osd-art.h" src/
python3 "$ce/prepare-keyboard-osd.py"
python3 "$here/prepare-controller.py"
aarch64-linux-gnu-gcc -static -pthread -std=gnu11 -Wall -Wextra -Werror -O2 \
    -I "$uapi" -I "$base/drm_uapi" -I src src/v13d1_auto.c src/v13b_timing_guard.c src/v13d1_phy_policy.c -o native
aarch64-linux-gnu-gcc -static -O2 -Wall -Wextra -Werror -I "$base/drm_uapi" "$here/settings-display.c" -o settings-display
# Reproduce the three fixed-length label edits used when packaging SYSTEM.
python3 - "$ce/build-nac-fallback-system.py" <<'PY'
from pathlib import Path
import runpy
import sys

p = Path("native")
data = p.read_bytes()
for suffix in runpy.run_path(sys.argv[1])["LABELS"]:
    old = b"LUMA_" + suffix + b"\0"
    if data.count(old) != 1:
        raise SystemExit("Unexpected controller label")
    data = data.replace(old, b"NAC_" + suffix + b"\0\0")
p.write_bytes(data)
PY
sha256sum -c <<'SUMS'
db0e49a3d05284b7f8496d42a419741804453750e33a903c6213a31e38d9b0d4  native
e30bafff9f8d89a18bd6f23c75ba63bbc362fdbd254d1f22300945963d9c26d3  settings-display
SUMS
install -m 755 native settings-display "$dest/"
