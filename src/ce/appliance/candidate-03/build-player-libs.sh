#!/usr/bin/env bash
# Build the three shared libraries installed under player/ in Candidate-03.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
ce=$(cd "$here/../.." && pwd)
gpu="$ce/../gpu/placebo"
uapi=${NAC_UAPI:?Set NAC_UAPI to the matching common_drivers/include/uapi}
pl=${NAC_PLACEBO_WORK:?Set NAC_PLACEBO_WORK to the matching libplacebo work directory}
tc=${NIGHT_ARC_CE_TOOLCHAIN:?Set NIGHT_ARC_CE_TOOLCHAIN to the CoreELEC toolchain directory}
dest=$(realpath -m "${1:?Specify an output directory}")
mkdir -p "$dest"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work/appliance"
cp "$ce/nac-ll422-trial-display.c" "$ce/hdmi-color.h" "$work/"
cp "$here/settings-display-film.c" "$work/appliance/settings-display.c"
cc=aarch64-linux-gnu-gcc
drm="$ce/../controller-base/drm_uapi"
"$cc" -O2 -shared -fPIC -I "$uapi" -I "$drm" "$work/nac-ll422-trial-display.c" -o "$work/display.so"
"$cc" -O2 -shared -fPIC -I "$uapi" "$ce/nac-ll422-queue-tvin.c" -o "$work/nac-ll422-queue-tvin.so"
"$tc/bin/aarch64-libreelec-linux-gnu-gcc" -O2 -shared -fPIC \
    -I "$pl/source/src/include" -I "$pl/build/src/include" \
    "$gpu/ll422-chain-probe.c" "$gpu/scene-stats.c" \
    -L "$pl/build/src" -lplacebo -Wl,-rpath,'$ORIGIN' -o "$work/chain.so"
cd "$work"
sha256sum -c <<'SUMS'
3c6d2336cd0fb123bb7360f33796650f316a887c95fdf04d449c363338b5d64e  display.so
2a030e00a2a3cedf091b7c6dd27163372ab1125e550fd689fc763b7f78dcc310  nac-ll422-queue-tvin.so
b377afd3f1f6e6576dd8656ebefa5a364c8c4ef9306613d7d64f1593913c0e0f  chain.so
SUMS
install -m 755 display.so nac-ll422-queue-tvin.so chain.so "$dest/"
