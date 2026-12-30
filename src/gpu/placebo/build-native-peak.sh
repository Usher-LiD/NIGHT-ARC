#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=${NIGHT_ARC_PL_BUILD:-/home/cube3/night-arc-placebo}
read -r tag commit < "$here/upstream.lock"
base="$root/$tag"
[[ $(git -C "$base" rev-parse HEAD) == "$commit" ]]
git -C "$base" diff --quiet HEAD --
patch=${NIGHT_ARC_PL_PATCH:-$here/gles-native-peak.patch}
id=$(sha256sum "$patch" | cut -c1-16)
work="$root/native-peak-$commit-$id"
src="$work/source"
out="$work/build"
mkdir -p "$work"
if [[ ! -e $src ]]; then
    staging=$(mktemp -d "$work/source.XXXXXX")
    cp -a "$base/." "$staging/"
    git -C "$staging" apply "$patch"
    mv -T "$staging" "$src"
fi
cmp <(git -C "$src" diff HEAD --) "$patch"
tc=${NIGHT_ARC_CE_TOOLCHAIN:-/home/cube3/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22/toolchain}
export PATH="$tc/bin:$PATH"
export LD_LIBRARY_PATH="$tc/x86_64-linux-gnu/aarch64-libreelec-linux-gnu/lib:$tc/lib:${LD_LIBRARY_PATH:-}"
if [[ ! -f $out/build.ninja ]]; then
    meson setup "$out" "$src" --cross-file "$here/ce-aarch64.ini" \
        "-Dc_args=-I$src/3rdparty/Vulkan-Headers/include -mno-outline-atomics" \
        -Dcpp_args=-mno-outline-atomics --buildtype=release --default-library=shared \
        -Dauto_features=disabled -Dopengl=enabled -Ddemos=false -Dtests=false -Dbench=false
fi
if [[ ! -f $out/src/libplacebo.so.387 ]]; then
    meson compile -C "$out" -j4
fi
cc=("$tc/bin/aarch64-libreelec-linux-gnu-gcc")
if [[ ! -x /home/cube3/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22/toolchain/bin/ccache && -x "$tc/bin/aarch64-libreelec-linux-gnu-gcc-16.2.0" ]]; then
    cc=("$tc/bin/aarch64-libreelec-linux-gnu-gcc-16.2.0" "--sysroot=$tc/aarch64-libreelec-linux-gnu/sysroot")
fi
for entry in mapper native-pass-probe ll422-chain-probe; do
    out_name="$entry.so"
    if [[ $entry == ll422-chain-probe ]]; then out_name="chain.so"; fi
    "${cc[@]}" -std=c11 -O2 -Wall -Werror -fPIC -shared "$here/$entry.c" "$here/scene-stats.c" "$here/nac_dvcurve.c" \
        -I"$src/src/include" -I"$out/src/include" -L"$out/src" -lplacebo -lm \
        -Wl,-rpath,'$ORIGIN' -o "$out/$out_name"
done
echo "$out"
