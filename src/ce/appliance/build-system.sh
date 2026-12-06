#!/usr/bin/env bash
# Build only inside a disposable extract of this Cube's verified SYSTEM.
set -euo pipefail
app=$(cd "$(dirname "$0")" && pwd)
ce=$(dirname "$app")
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
root=$scratch/root
unsquashfs -no-progress -d "$root" "$ce/recovery-SYSTEM.squashfs" > "$scratch/unpack.log"
units=$root/usr/lib/systemd/system
test "$(readlink "$units/default.target")" = kodi.target
test -x "$root/usr/lib/kodi/kodi.bin"
cmp "$root/usr/share/kodi/media/Fonts/arial.ttf" "$app/ui.ttf"
install -d "$root/usr/lib/night-arc"
for file in settings.py overlay.py ui_status.py ui_language.py ui-english.json backend.py foreground.py display_owner.py presentation.py plane_layout.py settings-display.so ui.ttf; do install -m 644 "$app/$file" "$root/usr/lib/night-arc/"; done
for file in native start; do install -m 755 "$app/$file" "$root/usr/lib/night-arc/"; done
rm -rf -- "$root/usr/lib/kodi" "$root/usr/share/kodi" "$root/usr/lib/python3.14/site-packages/kodi"
rm -f -- "$root"/usr/bin/kodi-* "$root/usr/bin/pastekodi" "$root"/usr/lib/tmpfiles.d/kodi*.conf
rm -f -- "$root/usr/share/wayland-sessions/kodi-gbm.desktop" "$root/usr/share/metainfo/org.xbmc.kodi.metainfo.xml"
find "$units" -maxdepth 2 -type l -name 'kodi*' -delete
rm -rf -- "$units"/kodi*.wants
rm -f -- "$units"/kodi*.service "$units/kodi.target"
ln -sfn graphical.target "$units/default.target"
install -m 644 "$app/night-arc.service" "$units/"
mkdir -p "$units/graphical.target.wants"
ln -s ../night-arc.service "$units/graphical.target.wants/night-arc.service"
test -L "$units/multi-user.target.wants/connman.service"
test -L "$units/multi-user.target.wants/sshd.service"
mksquashfs "$root" "$scratch/SYSTEM" -noappend -comp lzo -b 524288 -no-xattrs -no-progress -processors 4 > "$scratch/pack.log"
unsquashfs -ls "$scratch/SYSTEM" > "$scratch/files"
if grep -Eq '/usr/(share|lib)/kodi(/|$)|/kodi\.bin$|/system/kodi\.service$' "$scratch/files"; then exit 1; fi
unsquashfs -cat "$scratch/SYSTEM" usr/lib/night-arc/settings.py | cmp - "$app/settings.py"
unsquashfs -cat "$scratch/SYSTEM" usr/lib/night-arc/native | cmp - "$app/native"
mv "$scratch/SYSTEM" "$ce/night-arc-SYSTEM.squashfs"
sha256sum "$ce/night-arc-SYSTEM.squashfs"
