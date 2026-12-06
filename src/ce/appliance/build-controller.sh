#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
ce=$(dirname "$here")
src=${NAC_CONTROLLER_BASE:-"$ce/../controller-base"}
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
cd "$scratch"
cp -r "$src/src" .
echo "4640ddbaddf8499e7a8973ae08698bd56de933c17aeb755c7aff1b166b75548c  src/v13d1_auto.c" | sha256sum -c -
echo "92cb88b1c1b60d0866dac6aab1a80d84d283757ad74d5bbe59a49919cd42fb8e  src/v13d1_follow.inc" | sha256sum -c -
target=native
controller_generator="$here/candidate-03/prepare-native.py"
capture_generator="$here/candidate-03/prepare-hdr10plus.py"
if [[ ${1:-} == --capture-trial || ${1:-} == --ll422-controller || ${1:-} == --hdr10plus-controller ]]; then
    patch --fuzz=0 -p1 < "$ce/v13d1-owner.patch"
    cp "$ce/v13d1-owner.inc" src/
    target=native-capture-trial
    controller_generator="$here/prepare-controller.py"
    if [[ ${1:-} == --ll422-controller ]]; then
        capture_generator="$here/prepare-capture-trial.py"
    fi
elif [[ $# != 0 ]]; then
    exit 2
fi
cp "$ce/keyboard-osd.inc" "$ce/osd-art.h" "$ce/hdmi-color.h" "$here/overlay.inc" "$here/navigation.inc" "$here/menu.inc" src/
python3 "$ce/prepare-keyboard-osd.py"
python3 "$controller_generator"
if [[ $target == native-capture-trial ]]; then
    cp "$here/tv-led.inc" src/
    python3 "$capture_generator"
fi
uapi=${NAC_UAPI:-/home/cube3/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22/build/linux-968a93c28223f72ff94e706eabb0277292bac878/common_drivers/include/uapi}
args=(-pthread -std=gnu11 -Wall -Wextra -Werror -O2 -I "$uapi" -I "$src/drm_uapi" -I src src/v13d1_auto.c src/v13b_timing_guard.c src/v13d1_phy_policy.c)
cc "${args[@]}" -o host
./host --selftest | tail -1
output=$target
if [[ ${1:-} == --ll422-controller ]]; then output=native-ll422-candidate; fi
if [[ ${1:-} == --hdr10plus-controller ]]; then output=nac-hdr10plus-controller; fi
aarch64-linux-gnu-gcc -static "${args[@]}" -o "$here/$output"
case "$output" in
    native) expected=bf51eb4934a0b887211d538c31d3b4558c73e2e6a304c86c9d55aa24278d9db1 ;;
    native-ll422-candidate) expected=f30a8179c91fb472364205268263953174712a6be8d0c9277ca20a94233a02a8 ;;
    *) expected=f48654cc7d1956a343049f4b915c47985f002fb98d4253461108a2f7b87a45fc ;;
esac
echo "$expected  $here/$output" | sha256sum -c -
if [[ $target == native-capture-trial ]]; then exit 0; fi
aarch64-linux-gnu-gcc -shared -fPIC -O2 -Wall -Wextra -Werror -I "$uapi" -I "$src/drm_uapi" "$here/settings-display.c" -o "$here/settings-display.so"
