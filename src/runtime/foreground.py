"""Retry the external video route when HDMI becomes ready."""
import os
from contextlib import contextmanager
import ctypes
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from backend import downstream_edid, locked_input, reprobe_hdmi_output

BASE=Path(__file__).resolve().parent

def reconcile_mute_owner(marker, generation, boot, proc_root=Path("/proc"), *,
                         recover_idle=False, mute_control=Path("/sys/class/video/video_mute")):
    """Run before starting any video owner. The hardware mute resets at boot."""
    try:
        same_boot = generation.read_text().strip() == boot
    except FileNotFoundError:
        same_boot = False
    if same_boot and not recover_idle:
        return
    if marker.exists():
        # First upgrade can occur during the same boot. Only adopt an orphan.
        for proc in proc_root.glob("[0-9]*"):
            try:
                handles = list((proc/"fd").iterdir())
            except (FileNotFoundError, ProcessLookupError):
                continue
            for fd in handles:
                try:
                    if os.readlink(fd) == "/dev/vdin0":
                        raise RuntimeError("VDIN is still owned during mute marker migration")
                except (FileNotFoundError, ProcessLookupError):
                    continue
        if marker.is_symlink() or not marker.is_file():
            raise RuntimeError("Unrecognized native video mute marker")
        contents = marker.read_bytes()
        if contents not in (b"", b"owned-by-v13d1", b"owned-by-v13d1\n"):
            raise RuntimeError("Unrecognized native video mute marker")
        if same_boot and contents:
            mute_control.write_text("0\n")
        marker.unlink()
        print("NAC_HDMI_RECOVERY cleared orphaned video mute marker", flush=True)
    generation.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=generation.parent, delete=False, mode="w") as stamp:
        stamp.write(boot+"\n")
        stamp.flush()
    os.replace(stamp.name, generation)

def prepare_video_owner(*, recover_idle=False):
    reconcile_mute_owner(Path("/storage/v13d1_owned_mute.flag"),
                         Path("/run/nac-mute-owner.boot"),
                         Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                         recover_idle=recover_idle)

def initialize_panel(path):
    # Both files live in /run. Closing the panel deletes only its navigation
    # state, so restarting the service in the same boot respects that choice.
    initialized=path.with_suffix(".initialized")
    if initialized.exists(): return
    if not path.exists():
        tmp=path.with_suffix(".initial")
        tmp.write_text("[0,0,true,null]")
        tmp.replace(path)
    initialized.touch()

def video_profile():
    try:
        rx=locked_input()
        w,h,rate=(int(rx[k]) for k in ("Hactive","Vactive","Frame Rate"))
        if (rx.get("Interlace")=="0" and 720<=w<=4096 and 480<=h<=2160
                and 2300<=rate<=12035 and rx["HDR EOTF"] in ("SDR","SMPTE_ST_2048")):
            return w,h,round(rate/100),rx["HDR EOTF"]
    except (OSError,KeyError,ValueError):
        pass

@contextmanager
def monitor_released_receiver(player):
    if not player:
        yield
        return
    # Closing either video owner stops the receiver state machine. With just
    # 5 V and a TMDS clock, /info can keep reporting the old timing forever.
    api = ctypes.CDLL(str(Path(player).with_name("nac-ll422-queue-tvin.so")), use_errno=True)
    with open('/dev/vdin0', 'r+b', buffering=0) as port:
        if api.nac_tvin_open(port.fileno()) < 0:
            raise OSError(ctypes.get_errno(), 'open HDMI receiver for timing detection')
        try:
            yield
        finally:
            if api.nac_tvin_close(port.fileno()) < 0:
                raise OSError(ctypes.get_errno(), 'release HDMI receiver monitor')


def current_sink():
    try:
        return downstream_edid()
    except (OSError, ValueError):
        return None

def stop_waiting_ui(ui):
    if ui is not None:
        if ui.poll() is None:
            ui.terminate()
        ui.wait()

def wait_for_input(failed_profile=None, released_player=None):
    with monitor_released_receiver(released_player):
        previous = ui = None
        last_sink = None
        start = time.monotonic()
        next_ui, next_probe, backoff = start, start+2, 2
        try:
            while True:
                now = time.monotonic()
                sink = current_sink()
                profile = video_profile() if sink else None
                if sink != last_sink:
                    stop_waiting_ui(ui)
                    ui = previous = None
                    next_ui, next_probe, backoff = now, now+2, 2
                elif sink:
                    if profile and profile == previous and (profile != failed_profile or now >= start+5):
                        return profile, sink
                    if (ui is None or ui.poll() is not None) and now >= next_ui:
                        ui = subprocess.Popen([sys.executable, str(BASE/"overlay.py"), "--waiting"])
                        next_ui = now+2
                elif now >= next_probe:
                    try:
                        if reprobe_hdmi_output():
                            print("NAC_HDMI_RECOVERY requested physical EDID and DRM modes", flush=True)
                    except OSError as exc:
                        print(f"NAC_HDMI_RECOVERY output reprobe failed: {exc}", flush=True)
                    next_probe, backoff = now+backoff, min(backoff*2, 16)
                previous, last_sink = profile, sink
                time.sleep(.25)
        finally:
            stop_waiting_ui(ui)

def run_native(native, env, sink):
    # The input timing can stay locked while the projector is unplugged.
    with subprocess.Popen([str(native), "--appliance", "auto"], env=env) as owner:
        changed = None
        while True:
            try:
                return owner.wait(timeout=.75)
            except subprocess.TimeoutExpired:
                sampled = current_sink()
                if sampled == sink:
                    changed = None
                elif changed is None:
                    changed = time.monotonic()
                elif time.monotonic()-changed >= 1.5:
                    print("NAC_HDMI_RECOVERY downstream EDID lost or changed; releasing native route", flush=True)
                    owner.terminate()
                    owner.wait()
                    return 0

def run_film():
    from backend import downstream_edid,sink_capabilities,film_sdr_target,sdr_target
    try:
        sink=downstream_edid()
        primaries=film_sdr_target(sink)
        sdr_only="PQ" not in sink_capabilities(sink)
    except (OSError,ValueError):
        return 1
    runner=str(BASE/"run-night-arc-burst.sh")
    directory="/run/night-arc-present/session"
    # A previous movie's button press must not turn the new native picture
    # into SDR before the viewer selects mapping for this session.
    request=Path("/run/night-arc-mapping-request")
    request.unlink(missing_ok=True)
    try:
        return subprocess.run([
            "systemd-run","--wait","--collect","--unit=night-arc-model-capture",
            "--property=BindsTo=night-arc.service","--property=After=night-arc.service",
            "--property=RuntimeDirectory=night-arc-present",
            f"--property=ExecStopPost=/bin/sh {runner} {directory} restore mapping-display",
            "--setenv=NIGHT_ARC_FILM_ENTRY=1","--setenv=NIGHT_ARC_PLAYBACK=1",
            "--setenv=NAC_SDR_PRIMARIES="+primaries,
            *(["--setenv=NAC_SINK_SDR_ONLY=1","--setenv=NAC_NATIVE_SDR_PRIMARIES="+sdr_target(sink)] if sdr_only else []),
            *(["--setenv=NAC_HDR10PLUS_QUEUE=1"] if os.environ.get("NAC_HDR10PLUS_QUEUE")=="1" else []),
            "--setenv=NIGHT_ARC_MANUAL_TRIAL=1","--setenv=NIGHT_ARC_OSD_STARTED=1",
            "/bin/sh",runner,directory,"run","mapping-display"]).returncode
    finally:
        request.unlink(missing_ok=True)


def run_ll422(player):
    from backend import downstream_edid, lldv_output_depth, film_sdr_target
    request = Path("/run/night-arc-mapping-request")
    request.unlink(missing_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="nac-ll422-film-", dir="/run") as folder:
            result = Path(folder) / "session.json"
            env = os.environ.copy()
            try:
                sink = downstream_edid()
            except (OSError, ValueError):
                return 1
            env["NAC_SDR_PRIMARIES"] = film_sdr_target(sink)
            if not env.get("NAC_LL422_AUDIT_DIR") or "NAC_LL422_WIRE12" not in env:
                depth=lldv_output_depth(sink)
                env["NAC_LL422_OUTPUT_DEPTH"]=str(depth)
                env["NAC_LL422_WIRE12"]="1" if depth==12 else "0"
                for flag in ("EQUAL_LOOKUP","TWO_PAIRS","CACHED_PANEL","FILM_TILES"):
                    env["NAC_LL422_"+flag]=env["NAC_LL422_WIRE12"]
                for flag in ("STARTUP_OVERLAP","ARM_REAL_FRAME","STARTUP_READ_AHEAD",
                             "READ_BEFORE_FLIP","FAST_AVI_CHECK"):
                    env["NAC_LL422_"+flag]="1"
            loader_path = env.get("LD_LIBRARY_PATH")
            env["LD_LIBRARY_PATH"] = str(BASE) + (os.pathsep + loader_path if loader_path else "")
            try:
                if downstream_edid() != sink:
                    return 1
            except (OSError, ValueError):
                return 1
            code = subprocess.run([sys.executable, "-B", str(player), str(BASE),
                                   str(result), "--playback"], env=env).returncode
            if result.exists():
                result.replace("/run/nac-ll422-last-session.json")
            return code
    finally:
        request.unlink(missing_ok=True)

def main():
    prepare_video_owner()
    Path("/run/night-arc-mapping-request").unlink(missing_ok=True)
    os.environ["NIGHT_ARC_OVERLAY"] = str(BASE / "overlay.py")
    with tempfile.TemporaryDirectory(prefix="night-arc-ui-") as folder:
        os.environ["NIGHT_ARC_DISPLAY_OWNER"]=str(BASE/"display_owner.py")
        os.environ["NIGHT_ARC_PRESENT_SOCKET"]=str(Path(folder)/"present.sock")
        os.environ["NIGHT_ARC_PANEL_STATE"]="/run/night-arc-panel.json"
        initialize_panel(Path(os.environ["NIGHT_ARC_PANEL_STATE"]))
        movie_owner=os.environ.get("NIGHT_ARC_SELECT_FILM")=="1"
        player = os.environ.get("NIGHT_ARC_LL422_PLAYER")
        skip_initial=False
        failed=None
        while True:
            profile,sink=wait_for_input(failed, player)
            failed=None
            env=os.environ.copy()
            if skip_initial: env["NIGHT_ARC_SKIP_INITIAL_FILM"]="1"
            native = (Path(player).with_name("native-ll422-candidate") if player and movie_owner
                      else BASE / ("native-capture-trial" if movie_owner else "native"))
            code=run_native(native,env,sink)
            if player and movie_owner and code == 79:
                skip_initial = run_ll422(Path(player)) != 0
            elif movie_owner and code==78:
                skip_initial=run_film()!=0
            else:
                skip_initial=False
                if code: failed=profile


if __name__ == "__main__":
    main()
