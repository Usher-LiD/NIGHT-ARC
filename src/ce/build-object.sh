#!/usr/bin/env bash
# Run inside WSL with unshare --mount --propagation private.
set -euo pipefail
[[ $(readlink /proc/self/ns/mnt) != "$(readlink /proc/1/ns/mnt)" ]]
here=$(cd "$(dirname "$0")" && pwd)
if [[ $# -eq 2 ]]; then set -- "$1" "$(realpath "$2")"; fi
ws=${NAC_CE_WS:-/home/cube3/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22}
base=$ws/build/linux-968a93c28223f72ff94e706eabb0277292bac878
retire=false
write_stop=false
pool_retire=false
reset_stop=false
playback=false
ll422_chart=false
ll422_tmds=false
ll422_queue=false
ll422_present=false
ll422_preimport=false
gpu900=false
early_exit=false
route_recovery=false
gpu950=false
ll444_afbce=false
sdr12_static=false
sdr12_wire=false
hdr_exit=false
hdr10plus=false
candidate06=false
candidate08=false
if [[ ${1:-} == --candidate08-boot ]]; then candidate08=true; shift; set -- --candidate06-boot "$@"; fi
if [[ ${1:-} == --candidate06-boot ]]; then candidate06=true; shift; set -- --hdr10plus-boot "$@"; fi
if [[ ${1:-} == --hdr10plus-boot ]]; then hdr10plus=true; shift; set -- --hdr-exit-boot "$@"; fi
if [[ ${1:-} == --hdr-exit-boot ]]; then hdr_exit=true; shift; set -- --route-recovery-boot "$@"; fi
if [[ ${1:-} == --route-recovery-boot ]]; then route_recovery=true; shift; set -- --early-exit-boot "$@"; fi
if [[ ${1:-} == --early-exit-boot ]]; then early_exit=true; shift; set -- --gpu900-boot "$@"; fi
if [[ ${1:-} == --ll444-afbce-boot ]]; then ll444_afbce=true; shift; set -- --gpu900-boot "$@"; fi
if [[ ${1:-} == --gpu950-boot ]]; then gpu950=true; shift; set -- --gpu900-boot "$@"; fi
if [[ ${1:-} == --gpu900-boot ]]; then gpu900=true; shift; set -- --ll422-preimport-boot "$@"; fi
if [[ ${1:-} == --sdr12-wire-boot ]]; then sdr12_wire=true; shift; set -- --sdr12-static-boot "$@"; fi
if [[ ${1:-} == --sdr12-static-boot ]]; then sdr12_static=true; shift; set -- --sdr2020-vpp-boot "$@"; fi
if [[ ${1:-} == --ll422-preimport-boot ]]; then ll422_preimport=true; shift; set -- --ll422-present-boot "$@"; fi
if [[ ${1:-} == --ll422-present-boot ]]; then ll422_present=true; ll422_queue=true; shift; set -- --sdr2020-vpp-boot "$@"; fi
if [[ ${1:-} == --ll422-queue-boot ]]; then ll422_queue=true; shift; set -- --playback-boot "$@"; fi
if [[ ${1:-} == --ll422-tmds-boot ]]; then ll422_tmds=true; shift; set -- --ll422-chart-boot "$@"; fi
if [[ ${1:-} == --ll422-chart-boot ]]; then ll422_chart=true; shift; set -- --playback-boot "$@"; fi
source_metadata=false
sdr2020_native=false
sdr2020_vpp=false
if [[ ${1:-} == --sdr2020-vpp-boot ]]; then sdr2020_vpp=true; shift; set -- --sdr2020-boot "$@"; fi
if [[ ${1:-} == --sdr2020-boot ]]; then sdr2020_native=true; shift; set -- --playback-boot "$@"; fi
if [[ ${1:-} == --source-metadata-boot ]]; then source_metadata=true; shift; set -- --playback-boot "$@"; fi
if [[ ${1:-} == --playback-boot ]]; then playback=true; shift; set -- --reset-stop-boot "$@"; fi
if [[ ${1:-} == --reset-stop-boot ]]; then reset_stop=true; pool_retire=true; fi
if [[ ${1:-} == --pool-retire-boot ]]; then pool_retire=true; fi
if [[ ${1:-} == --write-stop-boot || $pool_retire == true ]]; then write_stop=true; fi
if [[ ${1:-} == --retire-boot || $write_stop == true ]]; then
    retire=true
    shift
    set -- --queue-boot "$@"
fi
stream=false
[[ ${1:-} != --stream-boot && ${1:-} != --queue-boot ]] || stream=true
stopped_fd=false
if [[ $stream == true || ${1:-} == --stopped-fd-boot || ${1:-} == --burst-boot || ${1:-} == --live-fd-boot ]]; then stopped_fd=true; fi
scratch=$(mktemp -d)
cleanup() {
    cd /
    if mountpoint -q "$scratch/tree"; then umount -l "$scratch/tree"; fi
    if mountpoint -q "$scratch"; then
        umount -l "$scratch"
    elif [[ -d "$scratch/upper" ]] && ! mountpoint -q "$scratch/tree"; then
        rm -rf -- "$scratch/upper" "$scratch/work" "$scratch/tree"
        rm -f -- "$scratch/final-symbols"
    fi
    rmdir "$scratch"
}
trap cleanup EXIT
if [[ ${1:-} != --vsync-boot && ${1:-} != --slot-boot && $stopped_fd == false ]]; then
    mount -t tmpfs tmpfs "$scratch"
fi
mkdir "$scratch"/{tree,upper,work}
mount --bind "$ws" "$ws"
mount -o remount,bind,ro "$ws"
mount -t overlay overlay -o "lowerdir=$base,upperdir=$scratch/upper,workdir=$scratch/work" "$scratch/tree"
cd "$scratch/tree"
if $gpu950; then
    python3 "$here/prepare-nac-gpu900.py" --with-950
elif $gpu900; then
    python3 "$here/prepare-nac-gpu900.py"
fi
patch --fuzz=0 -p1 < "$here/nac-kernel-base.patch"
scripts/config --enable AMLOGIC_NAC_CORE
unit=common_drivers/drivers/media/vin/tvin/vdin/vdin_drv
echo "1c5123bc70afe825790dd1eb6622ea6f5c8f0e866083dc9c436da0f6b7a99b32  $unit.c" | sha256sum -c -
patch --fuzz=0 -p1 < "$here/owner-control.patch"
patch --fuzz=0 -p1 < "$here/amly422-canvas.patch"
patch --fuzz=0 -p1 < "$here/vdin-work-drain.patch"
owner=common_drivers/drivers/media/nac_core/nac_core_owner
echo "0441a2c58fdb34a973ab33724eed31efc03aa8b1561e5906603a58807f2b385f  $owner.c" | sha256sum -c -
patch --fuzz=0 -p1 < "$here/receiver-stop.patch"
patch --fuzz=0 -p1 < "$here/mif-stop-samples.patch"
patch --fuzz=0 -p1 < "$here/file-owner.patch"
if [[ ${1:-} == --vsync-object || ${1:-} == --vsync-boot || ${1:-} == --slot-boot || ${1:-} == --slot-stop-object || $stopped_fd == true ]]; then
    patch --fuzz=0 -p1 < "$here/mif-vsync-samples.patch"
fi
if [[ ${1:-} == --slot-boot || ${1:-} == --slot-stop-object || $stopped_fd == true ]]; then
    hold_args=()
    if [[ $1 == --slot-stop-object || $stopped_fd == true ]]; then hold_args+=(--through-stop); fi
    python3 "$here/prepare-slot-hold.py" "${hold_args[@]}"
    python3 "$here/test-slot-hold.py" "${unit%/*}/vdin_vf.c" "${hold_args[@]}"
fi
if $stopped_fd; then
    fd_args=()
    if [[ $stream == true || $1 == --burst-boot || $1 == --live-fd-boot ]]; then fd_args+=(--live); fi
    python3 "$here/prepare-stopped-fd.py" "${fd_args[@]}"
fi
if [[ ${1:-} == --queue-boot ]]; then python3 "$here/prepare-queue.py"; elif $stream; then python3 "$here/prepare-stream.py"; elif [[ ${1:-} == --burst-boot ]]; then python3 "$here/prepare-burst.py"; fi
if $retire; then
    python3 "$here/test-display-retire.py"
    python3 "$here/prepare-display-retire.py"
    if $write_stop; then python3 "$here/prepare-write-stop.py"; fi
    if $pool_retire; then
        pool_args=()
        if $reset_stop; then pool_args+=(--reset-stop); fi
        python3 "$here/prepare-pool-retire.py" "${pool_args[@]}"
        if $playback; then python3 "$here/prepare-playback-queue.py"; fi
        if $source_metadata; then python3 "$here/prepare-source-metadata.py"; fi
        if $sdr2020_native; then patch --fuzz=0 -p1 < "$here/sdr2020-native.patch"; fi
        if $sdr2020_vpp; then patch --fuzz=0 -p1 < "$here/sdr2020-vpp.patch"; fi
    fi
fi
python3 "$here/test-receiver-stop.py" "$unit.c" "$owner.c"
python3 "$here/test-file-owner.py" "$unit.c" "$owner.c"
if $ll422_queue; then
    patch --fuzz=0 -p1 < "$here/ll422-queue.patch"
    python3 "$here/test-receiver-stop.py" "$unit.c" "$owner.c" --ll422
    if $ll422_preimport; then python3 "$here/prepare-ll422-preimport.py"; fi
    if $early_exit; then patch --fuzz=0 -p1 < "$here/hdr-early-exit.patch"; fi
    if $hdr_exit; then python3 "$here/prepare-route-recovery.py" --hdr-exit
    elif $route_recovery; then python3 "$here/prepare-route-recovery.py"; fi
    if $hdr10plus; then python3 "$here/prepare-source-metadata.py" --dual-queue; fi
    if $candidate06; then
        patch --fuzz=0 -p1 < "$here/nac-meson-hdmi-format.patch"
        patch --fuzz=0 -p1 < "$here/nac-2k-timing.patch"
        patch --fuzz=0 -p1 < "$here/nac-vdin-multires.patch"
        patch --fuzz=0 -p1 < "$here/nac-hdmirx-phy-diag.patch"
        if $candidate08; then
            python3 "$here/prepare-candidate08.py"
        fi
        python3 "$here/test-receiver-stop.py" "$unit.c" "$owner.c" --ll422
        python3 "$here/test-file-owner.py" "$unit.c" "$owner.c"
    fi
fi
sm=${unit%/*}/vdin_sm
export PATH="$ws/toolchain/lib/clang/bin:$ws/toolchain/bin:$PATH"
media=common_drivers/drivers/media
if $ll422_chart; then
    dbg=${unit%/*}/vdin_debug.c
    grep -Fq 'DEFINE_SHOW_VDIN(seq_file_vdin_state);' "$dbg"
    grep -Fq '{"state", S_IFREG | 0644, &seq_file_vdin_state_fops},' "$dbg"
    cp "$here/nac-ll422-snapshot.inc" "${unit%/*}/"
    sed -i '/^DEFINE_SHOW_VDIN(seq_file_vdin_state);/a #include "nac-ll422-snapshot.inc"' "$dbg"
    sed -i '/{"state", S_IFREG | 0644, \&seq_file_vdin_state_fops},/a\	{"nac_ll422_chart", 0400, \&nac_chart_fops},' "$dbg"
fi
if $ll422_tmds; then python3 "$here/prepare-tmds-chart.py"; fi
if $ll444_afbce; then python3 "$here/prepare-tmds-chart.py" --ll444-afbce; fi
if $sdr12_static; then python3 "$here/prepare-nac-sdr12-static.py"; fi
if $sdr12_wire; then python3 "$here/prepare-tmds-chart.py" --sdr12-loop; fi
make -s -j4 ARCH=arm64 LLVM=1 LLVM_IAS=1 "$media/"
if $candidate06; then
    make -s -j4 ARCH=arm64 LLVM=1 LLVM_IAS=1 common_drivers/drivers/drm/
    test -s "$scratch/upper/common_drivers/drivers/drm/meson_hdmi.o"
fi
test -s "$scratch/upper/$unit.o"
test -s "$scratch/upper/$sm.o"
test -s "$scratch/upper/$owner.o"
file "$unit.o" "$sm.o" "$owner.o"
sha256sum "$unit.o" "$sm.o" "$owner.o"

archive=$media/built-in.a
ar t "$archive" | grep -E '/?vdin_(drv|sm)\.o$'
llvm-nm "$unit.o" | grep -E ' T vdin_queue_work$'
llvm-nm "$sm.o" | grep -E ' U vdin_queue_work$'

if [[ ${1:-} == --boot || ${1:-} == --vsync-boot || ${1:-} == --slot-boot || $stopped_fd == true ]]; then
    test -f "$2"
    make -s -j4 ARCH=arm64 LLVM=1 LLVM_IAS=1 Image.lzo
    llvm-nm vmlinux > "$scratch/final-symbols"
    for symbol in capture_bind_write vdin_nac_pool_bind_file nac_core_file_ended; do
        grep -E " [Tt] ${symbol}(\..*)?$" "$scratch/final-symbols"
    done
    target="$here/nac-file-owner-boot.img"
    if [[ $1 == --vsync-boot || $1 == --slot-boot || $stopped_fd == true ]]; then
        target="$here/nac-vsync-boot.img"
        grep -aFq "nac_mif_vsync epoch=" vmlinux
        python3 "$here/verify-probe-offsets.py" "$unit.o"
    fi
    if [[ $1 == --slot-boot || $stopped_fd == true ]]; then
        target="$here/nac-slot-hold-boot.img"
        if [[ $stream == true || $1 == --burst-boot ]]; then grep -aFq "nac_burst_return epoch=" vmlinux; else grep -aFq "nac_slot_hold epoch=" vmlinux; fi
    fi
    if $stopped_fd; then
        target="$here/nac-stopped-fd-boot.img"
        grep -E ' [Tt] stopped_fd_ioctl(\..*)?$' "$scratch/final-symbols"
        grep -aFq "nac_slot_irq epoch=" vmlinux
    fi
    if [[ $1 == --live-fd-boot ]]; then target="$here/nac-live-fd-boot.img"; fi
    if [[ $1 == --burst-boot ]]; then target="$here/nac-burst-boot.img"; fi
    if $stream; then target="$here/nac-stream-boot.img"; grep -aFq "nac_stream_rewrite epoch=" vmlinux; fi
    if [[ $1 == --queue-boot ]]; then target="$here/nac-queue-boot.img"; grep -aFq "nac_queue_display epoch=" vmlinux; fi
    if $retire; then
        grep -aFq "arc_display_stop held=" vmlinux
        target="$here/nac-display-retire-boot.img"
    fi
    if $write_stop; then
        grep -aFq "arc_wr epoch=" vmlinux
        target="$here/nac-write-stop-boot.img"
    fi
    if $pool_retire; then
        grep -aFq "arc_retire epoch=" vmlinux
        target="$here/nac-pool-retire-boot.img"
    fi
    if $reset_stop; then
        grep -aFq "arc_reset_stop epoch=" vmlinux
        target="$here/nac-reset-stop-boot.img"
    fi
    if $playback; then
        grep -aFq 'nac_playback' vmlinux
        target="$here/nac-playback-boot.img"
    fi
    if $source_metadata; then
        grep -E ' [Tt] vdin_nac_queue_pop' "$scratch/final-symbols"
        target="$here/nac-source-metadata-boot.img"
    fi
    if $ll422_chart; then
        grep -aFq 'nac_ll422_chart' vmlinux
        target="$here/nac-ll422-chart-boot.img"
    fi
    if $ll422_queue; then
        grep -aFq 'capture_ll422' vmlinux
        target="$here/nac-ll422-queue-boot.img"
    fi
    if $ll422_tmds; then
        grep -aFq 'nac_ll422_tmds' vmlinux
        grep -Eq ' [Tt] nac_wire_open(\..*)?$' "$scratch/final-symbols"
        grep -aFq 'nac_tmds:v2' vmlinux
        target="$here/nac-ll422-tmds-boot.img"
    fi
    if $sdr2020_native; then
        grep -E ' [Tt] vdin_hdmi_sdr_signal' "$scratch/final-symbols"
        target="$here/nac-sdr2020-native-boot.img"
    fi
    if $sdr2020_vpp; then
        for obj in amcsc amcsc_pip; do
            test -s "$scratch/upper/$media/enhancement/amvecm/$obj.o"
        done
        target="$here/nac-sdr2020-vpp-boot.img"
    fi
    if $ll422_present; then target="$here/nac-ll422-present-boot.img"; fi
    if $sdr12_static; then
        test -s "$scratch/upper/$media/video_processor/video_composer/video_composer.o"
        grep -aFq 'nac_sdr12_static:' vmlinux
        target="$here/nac-sdr12-static-boot.img"
    fi
    if $sdr12_wire; then
        grep -aFq 'nac_sdr12_tmds' vmlinux
        grep -Eq ' [Tt] nac_wire_open(\..*)?$' "$scratch/final-symbols"
        target="$here/nac-sdr12-wire-boot.img"
    fi
    if $ll422_preimport; then
        grep -Eq ' [Tt] nac_ll422_preimport_fd(\..*)?$' "$scratch/final-symbols"
        target="$here/nac-ll422-preimport-boot.img"
    fi
    if $gpu900; then
        test -s "$scratch/upper/common_drivers/drivers/clk/meson/t7.o"
        target="$here/nac-gpu900-boot.img"
        if $early_exit; then target="$here/nac-early-exit-boot.img"; fi
        if $route_recovery; then target="$here/nac-route-recovery-boot.img"; fi
        if $hdr_exit; then
            grep -aFq 'nac_hdr_vsync: paused noisy capture VSYNC' vmlinux
            target="$here/nac-hdr-exit-recovery-boot.img"
            if $hdr10plus; then
                rx_object=common_drivers/drivers/media/vin/tvin/hdmirx/hdmi_rx_drv.o
                test -s "$scratch/upper/$rx_object"
                nm -u "$rx_object" | grep -E ' U is_hdr10plus_enable$'
                target="$here/nac-hdr10plus-boot.img"
                if $candidate06; then
                    target="$here/nac-candidate06-boot.img"
                    if $candidate08; then
                        test -s "$scratch/upper/$media/enhancement/amvecm/nac_vpp_tmo.o"
                        grep -E ' [Tt] nac_vpp_on_vsync_frame(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_vpp_sdr_lut3d_enabled(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_vpp_post_lut3d_needs_teardown(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_vpp_disable_post_lut3d_vsync(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_vpp_force_bypass_post_lut3d(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_vpp_peek_policy_dirty(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_hdmitx21_is_hdr_or_dv(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_hdmirx_hdcp_active(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_vpp_tvled_dtm_enabled(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_vpp_record_hw_rpu(\..*)?$' "$scratch/final-symbols"
                        grep -E ' [Tt] nac_tvcore_tunnel_proc(\..*)?$' "$scratch/final-symbols"
                        target="$here/nac-candidate08-boot.img"
                    fi
                fi
            fi
        fi
        if $gpu950; then target="$here/nac-gpu950-boot.img"; fi
        if $ll444_afbce; then
            grep -Eq ' [Tt] nac_wire_open(\..*)?$' "$scratch/final-symbols"
            grep -aFq 'nac_ll444_tmds' vmlinux
            target="$here/nac-ll444-afbce-boot.img"
        fi
    fi
    python3 "$here/pack-boot.py" "$2" arch/arm64/boot/Image.lzo "$target"
fi
