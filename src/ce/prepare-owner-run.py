"""Render the historical watchdog with pinned local candidate files and a one-shot observer."""
from hashlib import sha256
from pathlib import Path

here = Path(__file__).resolve().parent
kernel_hash = sha256((here / "nac-file-owner-boot.img").read_bytes()).hexdigest()
elf_hash = sha256((here / "v13d1-owner.aarch64").read_bytes()).hexdigest()
script = (here / "preview-menu-22.sh").read_text()
trace = (here / "observe-rotation-22.sh").read_text()
old_kernel = "5363097070750e5e48321cb4b4cc721c9dc410404c51c893cd9ef23be36b56ef"
old_elf = "d5c39287ac6cd2260ae0cef2f8d652a927fd7bd79e8786df0b14e2f86138e1b7"
script = script.replace("--run-two-cycles", "--run-owner").replace("BIN=/storage/v13d1_auto", "BIN=/storage/nac-file-owner/v13d1-owner.aarch64")
script = script.replace(old_kernel,kernel_hash).replace(old_elf,elf_hash)
script = script.replace('case "$(uname -v)" in "#22 "*) ;; *) fail WRONG_RUNNING_KERNEL;; esac',
'''test -w /sys/kernel/debug/nac_core/capture_bind || fail CAPTURE_BIND_MISSING
  test "$(cat /proc/sys/kernel/random/boot_id)" != a5897921-95d9-4de3-a90d-1ce026ec64cb || fail STILL_ON_ORIGINAL_BOOT''')
trace = trace[trace.index("group=nac_rotation_"):]
script = script.replace("\npreflight\n", "\nobserve_owner() (\nset -eu\nT=/sys/kernel/tracing\nKP=$T/kprobe_events\n" + trace + "\n)\npreflight\n")
script = script.replace('ARCH="/storage/V13D1_TwoCycle_', 'ARCH="/storage/NAC_FileOwner_')
script = script.replace('echo \'V13D1_FOLLOW_START=1 STARTING_1080_MENU=1 USER_MAY_START_4K_FILM_ONLY_IF_MENU_VISIBLE\'', '''epoch=$(date +%s)
echo "NAC_MENU_STARTING epoch=$epoch"
menu_reported=0
observed=0''').replace('"$BIN" --follow-trial 320','"$BIN" --owner-follow 320 "$epoch"')
marker='  snapshot "live_${count}"'
script = script.replace(marker,'''  if [ "$menu_reported" = 0 ] && grep -q 'V13D1_NATIVE_ACTIVE=1 PROFILE=1' "$DIR/native.txt"; then
    echo 'NAC_EXTERNAL_MENU_ROUTE_ACTIVE=1'
    menu_reported=1
  fi
  if [ "$observed" = 0 ] && grep -q "NAC_OWNER_WRITER_STARTED epoch=$epoch" "$DIR/native.txt"; then
    observed=1
    slots=/sys/class/vdin/vdin0/nac_pool_slots
    cat "$slots" > "$DIR/pool-before.txt" || fail POOL_READ_FAILED
    observe_owner > "$DIR/owner-trace.txt" || fail TRACE_FAILED
    cat "$slots" > "$DIR/pool-after.txt" || fail POOL_READ_FAILED
    before=$(sha256sum "$DIR/pool-before.txt") || fail POOL_HASH_FAILED
    after=$(sha256sum "$DIR/pool-after.txt") || fail POOL_HASH_FAILED
    [ "${before%% *}" = "${after%% *}" ] || fail POOL_CHANGED
  fi
'''+marker)
start=script.index('if [ "$NATIVE_RC" -ne 0 ];then RC=20')
script=script[:start]+'''[ "$NATIVE_RC" = 0 ] || fail NATIVE_FAILED 20
[ "$observed" = 1 ] || fail NO_OWNER_TRACE 21
grep -q "active=1 epoch=$epoch armed=0 arm_epoch=0 attempted=1 writer_started=0 gpu_read=0" /sys/class/vdin/vdin0/nac_mif_arm || fail UNEXPECTED_POST_STOP_STATE
route_present && fail ROUTE_STILL_ACTIVE
printf 'NAC_OWNER_EVIDENCE_COLLECTED epoch=%s\\n' "$epoch"
RC=0
exit 0
'''
script = script.replace("KERNEL22=1", "CANDIDATE_HASH_VERIFIED=1")
(here/"run-file-owner.sh").write_bytes(script.encode())
current = script.replace("--run-owner", "--run-current").replace("--owner-follow", "--owner-current")
current = current.replace("DIM=1920x1080.*EOTF=SDR", "DIM=3840x2160.*EOTF=SMPTE_ST_2048")
current = current.replace("MODE_NAME=1080p60hz", "MODE_NAME=2160p24hz")
current = current.replace("INPUT_NOT_1080P60_SDR", "INPUT_NOT_4K24_PQ").replace("NO_VALID_1080P60_TX_MODE","NO_VALID_2160P24_TX_MODE")
current = current.replace("V13D1_INPUT_PROFILE=1080P60_SDR", "V13D1_INPUT_PROFILE=2160P24_PQ")
current = current.replace("NAC_MENU_STARTING", "NAC_CURRENT_FILM_STARTING")
(here/"run-current-film.sh").write_bytes(current.encode())

