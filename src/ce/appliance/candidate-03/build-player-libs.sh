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
export LD_LIBRARY_PATH="$tc/x86_64-linux-gnu/aarch64-libreelec-linux-gnu/lib:$tc/lib:${LD_LIBRARY_PATH:-}"
ce_cc=("$tc/bin/aarch64-libreelec-linux-gnu-gcc")
if [[ ! -x /home/cube3/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22/toolchain/bin/ccache && -x "$tc/bin/aarch64-libreelec-linux-gnu-gcc-16.2.0" ]]; then
    ce_cc=("$tc/bin/aarch64-libreelec-linux-gnu-gcc-16.2.0" "--sysroot=$tc/aarch64-libreelec-linux-gnu/sysroot")
fi
"${ce_cc[@]}" -std=c11 -O2 -shared -fPIC \
    -I "$pl/source/src/include" -I "$pl/build/src/include" \
    "$gpu/ll422-chain-probe.c" "$gpu/scene-stats.c" "$gpu/nac_dvcurve.c" \
    -L "$pl/build/src" -lplacebo -lm -Wl,-rpath,'$ORIGIN' -o "$work/chain.so"
cd "$work"
sha256sum -c <<'SUMS'
b0632fb006723c383d3760ad92c0f627717ab4ef63d5c9ae2969ef8f9d266f08  display.so
ce426eed00d94faafdec7b9b973efd2fd8b26fca13b7f2d83a60edd9bcc6b419  nac-ll422-queue-tvin.so
d02e14b0b4723cd7ae441d489c345e2bc43345c2e5292ee00582adf08ef6a6d9  chain.so
SUMS
install -m 755 display.so nac-ll422-queue-tvin.so chain.so "$dest/"
