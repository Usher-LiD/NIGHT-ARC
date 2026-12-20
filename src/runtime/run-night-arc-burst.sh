#!/bin/sh
# Invoked as a bounded systemd service; ExecStopPost restores the foreground.
set -eu
cd /storage/nac-file-owner
dir=$1
arm=/storage/v13d1_remote_arm.flag
state=/sys/class/vdin/vdin0/nac_mif_arm
route=/sys/class/vfm/map
unit=night-arc.service
policy=/sys/module/aml_media/parameters/hdr_policy
target=/sys/module/aml_media/parameters/force_output
playback=${NIGHT_ARC_PLAYBACK:-0}
film_entry=${NIGHT_ARC_FILM_ENTRY:-0}
if [ "$film_entry" = 1 ]; then [ "$playback" = 1 ] || exit 2; fi
if [ "$playback" = 1 ]; then
    [ "$dir" = /run/night-arc-present/session ] && [ "${3:-}" = mapping-display ] || exit 2
    mkdir -p "$dir"
fi
if [ "${2:-}" = restore ]; then
    if [ -w /sys/class/amvecm/nac_vpp_cfg ]; then
        printf 'll422_carrier=0\n' > /sys/class/amvecm/nac_vpp_cfg 2>/dev/null || :
    fi
    if [ -f "$dir/restore-hdr-policy" ]; then
        read -r old_policy old_target < "$dir/restore-hdr-policy"
        echo "$old_policy" > "$policy"
        echo "$old_target" > "$target"
    fi
    if [ -f "$dir/own-arm" ]; then
        rm -f "$arm"
        if grep -q 'cube3_v12d1 {' "$route"; then echo 'rm cube3_v12d1' > "$route"; fi
        mute=/storage/v13d1_owned_mute.flag
        if [ "$(cat "$mute" 2>/dev/null || true)" = owned-by-v13d1 ]; then
            echo 0 > /sys/class/video/video_mute
            rm -f "$mute"
        fi
    fi
    # ExecStopPost also runs after an interrupted reader. Preserve the state
    # after its processes have stopped and before the daily owner opens VDIN.
    if [ -s "$dir/epoch" ]; then
        cat "$state" > "$dir/arm-after-stop" || :
        cat /sys/class/vdin/vdin0/nac_bridge_state > "$dir/bridge-after-stop" || :
        cat /sys/class/vdin/vdin0/nac_pool_slots > "$dir/pool-after-stop" || :
        cat "$route" > "$dir/route-after-stop" || :
        epoch=$(cat "$dir/epoch") || epoch=
        case "$epoch" in
            ''|*[!0-9]*) ;;
            *) dmesg | grep -E "(nac_mif_stop|nac: capture) epoch=$epoch " > "$dir/driver-stop" || : ;;
        esac
        case "$epoch" in
            ''|*[!0-9]*) ;;
            *) dmesg | grep -E "(arc_wr|arc_wait|arc_reset_stop|arc_retire) epoch=$epoch " > "$dir/retirement" || : ;;
        esac
    fi
    if [ "$playback" = 1 ]; then
        if [ -s "$dir/previous-playback" ]; then
            set -- /sys/module/*/parameters/nac_playback
            cat "$dir/previous-playback" > "$1"
        fi
        # One bounded summary for the last session; systemd removes the rest.
        tmp=$(mktemp /run/night-arc-playback-last.XXXXXX)
        for name in epoch displayed reader.log native session-result; do
            if [ -f "$dir/$name" ]; then echo "$name"; tail -c 12288 "$dir/$name"; fi
        done > "$tmp"
        mv "$tmp" /run/night-arc-playback-last
    fi
    if [ -f "$dir/restore-display" ]; then systemctl start "$unit"; fi
    exit
fi
mode=${3:-burst}
reader_script=stream-gpu.py
display_trial=0
owner_arg=--owner-current
if [ "$mode" = mapping-display ]; then display_trial=1; fi
if [ "$mode" = mapping ] || [ "$mode" = mapping-atlas ] || [ "$display_trial" = 1 ]; then
    if [ "${2:-}" = run ]; then
        # RX reports HDMI cadence in hundredths of a frame per second.
        # Keep the native foreground owner for high-rate inputs.
        rate=$(awk -F': *' '$1=="Frame Rate" {print $2; exit}' /sys/class/hdmirx/hdmirx0/info)
        case "$rate" in ''|*[!0-9]*) echo "HDMI input rate unavailable" >&2; exit 1;; esac
        [ "$rate" -gt 0 ] || exit 1
        if [ "$rate" -gt 3000 ]; then
            printf 'native-bypass rate100=%s\n' "$rate" | tee "$dir/mapping-mode"
            exit 0
        fi
    fi
    if [ "$mode" = mapping-atlas ] || [ "$display_trial" = 1 ]; then
        export NIGHT_ARC_MAP_MODE=atlas NIGHT_ARC_LIVE_VOLUME=1
    fi
    printf '%s\n' "$mode" > "$dir/mapping-mode"
    engine_lock=placebo-trial.lock
    runner_dir=$(dirname "$(readlink -f "$0")")
    if [ -f "$runner_dir/development.sha256" ]; then
        [ "$(dirname "$runner_dir")" = "$PWD" ]
        engine_lock="$runner_dir/placebo-trial.lock"
        (cd "$runner_dir" && for f in placebo-trial.lock night-arc-map.so libplacebo.so.387; do
            expected=$(awk -v f="$f" '$2==f {print $1;exit}' development.sha256)
            [ -n "$expected" ] && printf '%s  %s\n' "$expected" "$f" | sha256sum -c - || exit 1
        done)
    fi
    read -r tag commit engine < "$engine_lock"
    case "$engine" in ''|*[!0-9a-f]*) exit 2;; esac
    [ "${#engine}" -eq 64 ]
    version_dir="placebo-$tag-$engine"
    if [ -f "$runner_dir/development.sha256" ]; then
        version_dir=$(basename "$runner_dir")
    fi
    reader_script="$version_dir/stream-gpu.py"
    if [ "$display_trial" = 1 ]; then
        export NIGHT_ARC_OUTPUT_PROFILE=sdr-bt2020
        export NIGHT_ARC_NATIVE_PEAK=1 OPENBLAS_NUM_THREADS=1
        export PYTHONPATH="/storage/nac-file-owner/overlay-numpy-2.4.6${PYTHONPATH:+:$PYTHONPATH}"
        preview=0
        if [ "${NIGHT_ARC_HANDOFF_TRIAL:-0}" = 1 ]; then
            [ "${NIGHT_ARC_FRAME_COUNT:-0}" = 2160 ] && [ ! -e /run/night-arc-early-sdr-trial ] || exit 2
            if [ "${NIGHT_ARC_MANUAL_TRIAL:-0}" = 1 ]; then
                touch "$dir/manual-switch"
            else
                preview=360
                echo "$preview" > "$dir/preview-frames"
            fi
        fi
        # Mapping remains a manual choice in the foreground OSD.
        [ "${NIGHT_ARC_MANUAL_TRIAL:-0}" = 1 ] || [ -f /run/night-arc-mapping-request ] || { echo 'Enable mapping in the OSD before the display trial' >&2; exit 1; }
        (cd "$version_dir" && sha256sum -c foreground.sha256)
        reader_script="$version_dir/foreground-reader.py"
        export NIGHT_ARC_VOLUME_COPY=direct-queued
        export NIGHT_ARC_EARLY_NATIVE_STATS=1
        export NIGHT_ARC_OUTPUT_BUFFERS=3
        export NIGHT_ARC_PRIME_SCANOUT=1
        if [ -e /run/night-arc-frac-trial ]; then export NIGHT_ARC_FRAC_TRIAL=1; fi
        if [ -e /run/night-arc-early-sdr-trial ]; then export NIGHT_ARC_EARLY_SDR_TRIAL=1; fi
        if [ -e /run/night-arc-shader-cache-test ]; then
            (cd "$version_dir" && sha256sum -c shader-cache.sha256)
            export NIGHT_ARC_SHADER_CACHE="$PWD/$version_dir/shader-cache.bin"
        fi
        echo "$NIGHT_ARC_OUTPUT_BUFFERS" > "$dir/output-buffer-count"
        printf '%s\n' "$NIGHT_ARC_VOLUME_COPY" > "$dir/volume-copy"
        export NIGHT_ARC_READER_READY="$dir/reader-ready" NIGHT_ARC_PRESENT_SOCKET="${RUNTIME_DIRECTORY:-$dir}/present.sock"
        export NIGHT_ARC_DISPLAY_OWNER="$PWD/$version_dir/display_owner.py"
    fi
    cp "$engine_lock" "$dir/placebo-version"
    sha256sum "$version_dir"/*.so* "$reader_script" > "$dir/mapping-files.sha256"
    export NIGHT_ARC_MAP="/storage/nac-file-owner/$version_dir/night-arc-map.so"
    mode=queue
fi
bin=./v13d1-owner.aarch64
expected=5bd24ff94004a94c024eca8989e4b934e5f61fcbfb27240124a94220b8fe76a9
if [ "$mode" = stream ] || [ "$mode" = queue ]; then
    bin=./v13d1-owner-display.aarch64
    expected=b6c23dfc936dbd881f216eb23eb7816e1907fad2de8198c5401157527f69eca8
fi
if [ "$display_trial" = 1 ]; then
    bin="$version_dir/native-capture-trial"
    owner_arg=--foreground-current
fi
grep -qw vdin_nac_burst_op /proc/kallsyms
grep -Eq '^active=0 epoch=0 armed=0 arm_epoch=0 attempted=0 writer_started=[01] gpu_read=0$' "$state"
systemctl is-active --quiet "$unit"
main_pid=$(systemctl show -p MainPID --value "$unit")
ui_dir=$(python3 - "$main_pid" <<'PY'
from pathlib import Path
import sys
args = Path("/proc", sys.argv[1], "cmdline").read_bytes().split(b"\0")
scripts = [Path(arg.decode()) for arg in args if arg.endswith(b"/foreground.py")]
if len(scripts) != 1 or not scripts[0].is_file():
    raise SystemExit("Cannot locate active NIGHT ARC foreground")
print(scripts[0].resolve().parent)
PY
)
if [ "$display_trial" = 1 ]; then
    # Keep settings and its fonts in the active UI directory, and record
    # the actual labels painted by the versioned trial overlay.
    if [ -f "$version_dir/overlay.py" ]; then
        export NIGHT_ARC_OVERLAY="$PWD/$version_dir/overlay.py"
        export PYTHONPATH="$ui_dir${PYTHONPATH:+:$PYTHONPATH}"
    else
        export NIGHT_ARC_OVERLAY="$ui_dir/overlay.py"
    fi
    # Share both the open tab and the absence of the file after Back.
    export NIGHT_ARC_PANEL_STATE=/run/night-arc-panel.json
fi
if grep -q 'cube3_v12d1 {' "$route"; then
    python3 - "$ui_dir/native" <<'PY'
from pathlib import Path
import sys
for proc in Path("/proc").glob("[0-9]*"):
    try:
        if (proc/"exe").resolve() in (Path(sys.argv[1]).resolve(), Path(sys.argv[1]).with_name("native-capture-trial").resolve()) and "/night-arc.service" in (proc/"cgroup").read_text() and any(fd.resolve() == Path("/dev/vdin0") for fd in (proc/"fd").iterdir()):
            break
    except OSError:
        continue
else:
    raise SystemExit("Cannot confirm foreground route owner")
PY
fi
for marker in /storage/v13*_remote_arm.flag /storage/v13*_owned_mute.flag; do
    [ ! -e "$marker" ] || { echo "Busy: $marker"; exit 1; }
done
rx=/sys/class/hdmirx/hdmirx0/info
attempt=0
while [ "$attempt" -lt 40 ]; do
    cat "$rx" > "$dir/input"
    grep -qx 'HDR EOTF: SMPTE_ST_2048' "$dir/input" && break
    attempt=$((attempt+1))
    sleep 0.05
done
grep -qx "Hactive: ${NAC_FRAME_WIDTH:-3840}" "$dir/input"
grep -qx "Vactive: ${NAC_FRAME_HEIGHT:-2160}" "$dir/input"
rx_rate=$(awk -F': *' '$1=="Frame Rate" {print $2; exit}' "$dir/input")
case "$rx_rate" in ''|*[!0-9]*) exit 1;; esac
[ "$rx_rate" -ge 2390 ] && [ "$rx_rate" -le 3005 ]
grep -qx 'HDR EOTF: SMPTE_ST_2048' "$dir/input"
grep -qx 'Color Space: 1-YUV422' "$dir/input"
if [ "$display_trial" = 1 ]; then
    grep -qx 'Dolby Vision: 0' "$dir/input"
    if [ "$playback" = 1 ]; then
        set -- /sys/module/*/parameters/nac_playback
        [ "$#" = 1 ] && [ -f "$1" ] || exit 1
        cat "$1" > "$dir/previous-playback"
        echo Y > "$1"
        grep -qx Y "$1"
    else
    count=${NIGHT_ARC_FRAME_COUNT:-360}
    case "$count" in 360|2160) ;; *) exit 2;; esac
    set -- /sys/module/*/parameters/nac_trial_frames
    if [ -f "$1" ]; then
        [ "$#" = 1 ] && echo "$count" > "$1" && [ "$(cat "$1")" = "$count" ] || exit 1
    else
        [ "$count" = 360 ] || exit 1
    fi
    echo "$count" > "$dir/frame-count"
    fi
    echo "${NIGHT_ARC_PHASE_MS:-0}" > "$dir/requested-phase-offset-ms"
    cat /proc/meminfo > "$dir/memory-before"
    [ "$(cat "$policy") $(cat "$target")" = "1 0" ]
    cat /sys/class/amhdmitx/amhdmitx0/config > "$dir/tx-bypass"
    if [ "$film_entry" != 1 ]; then grep -qx 'EOTF: HDR10' "$dir/tx-bypass"; fi
    # Fault the trial UI resources into the file cache while HDR is visible.
    # Record device uptime so the handoff can be aligned with DRM events.
    stamp() { read -r up unused < /proc/uptime; printf '%s %s\n' "$1" "$up" >> "$dir/startup-times"; }
    stamp before_preload
    cat "$bin" "$NIGHT_ARC_OVERLAY" "$ui_dir/ui.ttf" "$ui_dir/settings.py" "$ui_dir/settings-display.so" > /dev/null
    stamp before_foreground_stop
fi
if [ "$film_entry" = 1 ]; then
    # The supervisor is alive. The menu owner's dedicated exit confirms it
    # has already closed VDIN. The film owner will establish native HDR.
    [ "$ui_dir" = "$PWD/$version_dir" ] || exit 1
else
    touch "$dir/restore-display"
    systemctl stop "$unit"
fi
if [ "$display_trial" = 1 ]; then stamp foreground_stopped; fi
! grep -q 'cube3_v12d1 {' "$route" || exit 1
grep -Eq '^active=0 epoch=0 armed=0 arm_epoch=0 attempted=0 writer_started=[01] gpu_read=0$' "$state"
if [ "$display_trial" = 0 ]; then echo "$expected  $bin" | sha256sum -c -; fi
if [ "$film_entry" != 1 ]; then
    "$bin" --probe > "$dir/probe"
    if [ "$display_trial" = 1 ]; then stamp probe_finished; fi
    grep -q 'MODE_MATCH=SELECTED MODE_NAME=' "$dir/probe"
fi
if [ "$display_trial" = 1 ]; then
    printf '1 0\n' > "$dir/restore-hdr-policy"
    if [ "${NAC_SINK_SDR_ONLY:-0}" = 1 ]; then
        case "${NAC_NATIVE_SDR_PRIMARIES:-${NAC_SDR_PRIMARIES:-}}" in bt709|p3) native_sdr=1;; bt2020) native_sdr=2;; *) exit 2;; esac
        echo "$native_sdr" > "$target"
        echo 2 > "$policy"
    fi
fi
touch "$dir/own-arm"
echo armed-for-v13d1 > "$arm"
epoch=$(date +%s)
echo "$epoch" > "$dir/epoch"
if [ "$mode" = stream ] || [ "$mode" = queue ]; then
    if [ "$mode" = queue ] && [ "$playback" != 1 ]; then
        grep -qw vdin_nac_queue_pop /proc/kallsyms
        audit_program="$(dirname "$(readlink -f "$0")")/queue-audit.py"
        if [ ! -f "$audit_program" ]; then audit_program="$PWD/queue-audit.py"; fi
        python3 "$audit_program" "$dir" "$epoch" 2> "$dir/audit.err" &
        audit=$!
        i=0
        until [ -f "$dir/audit-ready" ]; do
            kill -0 "$audit"; i=$((i+1)); [ "$i" -lt 60 ]; sleep .1
        done
    fi
    if [ "$playback" = 1 ]; then
        mkfifo "$dir/reader.pipe" "$dir/native.pipe"
        python3 "$runner_dir/playback-log.py" < "$dir/reader.pipe" > "$dir/reader.log" &
        reader_log_pid=$!
        python3 "$runner_dir/playback-log.py" < "$dir/native.pipe" > "$dir/native" &
        native_log_pid=$!
        python3 -u "$reader_script" "$dir" "$epoch" "$mode" > "$dir/reader.pipe" 2>&1 &
    else
        python3 "$reader_script" "$dir" "$epoch" "$mode" > "$dir/reader.log" 2> "$dir/reader.err" &
    fi
    reader=$!
    i=0
    until [ "$display_trial" = 1 ] || [ -f "$dir/reader-ready" ]; do
        kill -0 "$reader"
        i=$((i+1)); [ "$i" -lt 200 ]; sleep 0.05
    done
fi
if [ "$display_trial" = 1 ]; then stamp before_native_start; fi
if [ "$playback" = 1 ]; then
    "$bin" "$owner_arg" 320 "$epoch" > "$dir/native.pipe" 2>&1 &
else
    "$bin" "$owner_arg" 320 "$epoch" > "$dir/native" 2>&1 &
fi
pid=$!
trap 'kill -TERM "$pid" 2>/dev/null || true' EXIT
i=0
until grep -q "NAC_OWNER_WRITER_STARTED epoch=$epoch" "$dir/native"; do
    kill -0 "$pid"
    i=$((i+1)); [ "$i" -lt 400 ]; sleep 0.05
done
if [ "$display_trial" = 1 ]; then
    stamp writer_started
    printf '%s\n' "$epoch" > "$dir/writer-started.tmp"
    mv "$dir/writer-started.tmp" "$dir/writer-started"
fi
cat /sys/class/vdin/vdin0/nac_pool_slots > "$dir/pool"
if [ "$display_trial" = 1 ]; then cat /proc/meminfo > "$dir/memory-active"; fi
if [ "$mode" = stream ] || [ "$mode" = queue ]; then
    reader_rc=0
    wait "$reader" || reader_rc=$?
    if [ "$playback" = 1 ]; then
        wait "$reader_log_pid"
        case "$reader_rc" in 75|76) ;; *) exit 1;; esac
    fi
    if { [ "$reader_rc" = 75 ] || { [ "$playback" = 1 ] && [ "$reader_rc" = 76 ]; }; } && [ "$display_trial" = 1 ]; then
        # The generation changed before COUNT. Never wait for fictitious
        # remaining flips. Native must finish the observed input transition.
        if [ "$reader_rc" = 76 ]; then
            grep -Eq "^capture_peer_ended epoch=$epoch completed=[0-9]+ error=(ConnectionError|BrokenPipeError|ConnectionResetError|ConnectionAbortedError)$" "$dir/reader.log" || exit 1
        else
            grep -Eq "^capture_queue_ended epoch=$epoch delivered=[0-9]+$" "$dir/reader.log" || exit 1
        fi
        i=0
        until grep -q '^V13D1_EXIT_RC=' "$dir/native"; do
            # Native can exit before the final line reaches the log collector.
            if [ "$playback" != 1 ]; then kill -0 "$pid" || exit 1; fi
            i=$((i+1)); [ "$i" -lt 60 ] || exit 1
            sleep .1
        done
        native_rc=0
        wait "$pid" || native_rc=$?
        if [ "$playback" = 1 ]; then wait "$native_log_pid"; fi
        trap - EXIT
        [ "$native_rc" -le 1 ] || exit 1
        grep -Eq '^V13D1_CONFIRMED_(RX_LOSS|TIMING_CHANGE)=1 ' "$dir/native" || exit 1
        grep -q "^V13D1_EXIT_RC=$native_rc " "$dir/native" || exit 1
        if grep -Eq 'NIGHT_ARC_PRESENT_ERROR|Traceback|^V13D1_[A-Z_]*_RC=-[0-9]+|^V13D1_FAIL_' "$dir/native"; then exit 1; fi
        grep -q '^V13D1_STOP_DEC_RC=0 ' "$dir/native" && grep -qx 'V13D1_CLOSE_VDIN_RC=0' "$dir/native" || exit 1
        dmesg | grep -Eq "arc_retire epoch=$epoch last=[01] rdma=1 gpu=1 mif=1 display=1 refs=1 retired=1$" || exit 1
        grep -q '^active=0 epoch=0 slots=0 ' /sys/class/vdin/vdin0/nac_pool_session || exit 1
        # The independent audit intentionally expects a full clip. Stop it
        # only once all short-session evidence has been verified.
        if [ "$playback" != 1 ]; then
            audit_rc=0
            kill -TERM "$audit" 2>/dev/null || :
            wait "$audit" || audit_rc=$?
            case "$audit_rc" in 0|143) ;; *) exit "$audit_rc";; esac
        fi
        echo "input-ended epoch=$epoch" > "$dir/session-result"
        exit 0
    fi
    [ "$reader_rc" -eq 0 ] || exit "$reader_rc"
    if [ "$display_trial" = 1 ]; then
        # Reader exit only means the last READY was sent. Let the owner log
        # its matching flip and detach the plane before stopping native.
        i=0
        while :; do
            native_frames=$preview
            if [ -f "$dir/native-sequences" ]; then native_frames=$(wc -l < "$dir/native-sequences"); fi
            if [ -f "$dir/flips.csv" ] && [ "$(wc -l < "$dir/flips.csv")" -eq $((count-native_frames+1)) ] && [ ! -e "${NIGHT_ARC_PRESENT_SOCKET%.sock}.route" ]; then break; fi
            kill -0 "$pid"; i=$((i+1)); [ "$i" -lt 50 ]; sleep .1
        done
        # The mapped plane is detached. Native video must follow its input
        # while the independent slot audit finishes collecting evidence.
        read -r old_policy old_target < "$dir/restore-hdr-policy"
        echo "$old_policy" > "$policy"
        echo "$old_target" > "$target"
        cat /proc/uptime > "$dir/native-policy-restored"
        cat /sys/class/vdin/vdin0/nac_bridge_state > "$dir/bridge-after-flips" || :
        if [ "${NIGHT_ARC_HANDOFF_TRIAL:-0}" = 1 ] && [ "${NIGHT_ARC_OSD_STARTED:-0}" != 1 ]; then
            python3 - "$dir" "$pid" <<'PY'
import os,sys,time
from pathlib import Path
directory=Path(sys.argv[1])
pid=int(sys.argv[2])
def fields(path):
    return dict(line.split(': ',1) for line in Path(path).read_text().splitlines() if ': ' in line)
start=time.monotonic()
last=None
changed=None
with (directory/'native-hdr-handoff').open('x',buffering=1) as log:
    while time.monotonic()-start<120:
        now=time.monotonic()
        rx=fields('/sys/class/hdmirx/hdmirx0/info')
        tx=fields('/sys/class/amhdmitx/amhdmitx0/config')
        state=(rx.get('Frame Rate'),rx.get('HDR EOTF'),tx.get('VIC'),tx.get('EOTF'),tx.get('Colourimetry'))
        if state!=last: print(now,*state,file=log); last=state
        try: os.kill(pid,0)
        except ProcessLookupError:
            print(now,'native exited',file=log)
            break
        rate=rx.get('Frame Rate','')
        film=rx.get('Hactive')==os.environ.get('NAC_FRAME_WIDTH','3840') and rx.get('Vactive')==os.environ.get('NAC_FRAME_HEIGHT','2160') and rate.isdecimal() and 2390<=int(rate)<=3005 and rx.get('HDR EOTF')=='SMPTE_ST_2048'
        if film: changed=None
        elif changed is None: changed=now
        elif now-changed>=2: break
        time.sleep(.2)
    print(time.monotonic(),'observation ended',file=log)
PY
        fi
    fi
    audit_rc=0
    if [ "$mode" = queue ]; then wait "$audit" || audit_rc=$?; fi
    kill -TERM "$pid" 2>/dev/null || ! kill -0 "$pid" 2>/dev/null
    rc=0; wait "$pid" || rc=$?
    [ "$rc" -le 1 ]
    trap - EXIT
    grep -q 'V13D1_STOP_DEC_RC=0' "$dir/native"
    grep -q 'V13D1_CLOSE_VDIN_RC=0' "$dir/native"
    exit "$audit_rc"
fi
python3 sample-burst.py "$epoch" > "$dir/addresses.csv" &
sampler=$!
python3 read-burst.py "$epoch" > "$dir/frames.jsonl" 2> "$dir/reader.err"
wait "$sampler"
wait "$pid"
trap - EXIT
dmesg | grep "nac_burst_.* epoch=$epoch " > "$dir/history"
python3 verify-burst.py "$dir"
