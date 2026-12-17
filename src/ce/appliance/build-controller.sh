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
echo "ec907288a1ec92525e3bbba618f08056e51ef49af3de917b5a8279735d762098  src/v13d1_follow.inc" | sha256sum -c -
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
    native) expected=a0e12559b9bb3ffe67b9e915c1c5fbed274f91b59aa1ba9f55d4ce03dcb71bb1 ;;
    native-ll422-candidate) expected=021fe4f3c635ea877ccf7f667c61806b5139d71ba6db73e63260a2da492c17cb ;;
    *) expected=dfcb7f7c30393827b90f9d4643b15fb69dd20d86801c09e9af52416e0edf0e3c ;;
esac
echo "$expected  $here/$output" | sha256sum -c -
if [[ $target == native-capture-trial ]]; then exit 0; fi
aarch64-linux-gnu-gcc -shared -fPIC -O2 -Wall -Wextra -Werror -I "$uapi" -I "$src/drm_uapi" "$here/settings-display.c" -o "$here/settings-display.so"
