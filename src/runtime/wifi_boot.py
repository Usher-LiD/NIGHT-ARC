"""Give ConnMan a bounded second chance to join a saved network at boot,
including automatic radio soft-cycle and Amlogic SDIO Wi-Fi hardware reset
when warm reboots leave mt7921s unable to scan."""
import json
import os
from pathlib import Path
import re
import subprocess
import time

CONNMAN_CACHE_DIRS = (Path("/storage/.cache/connman"), Path("/var/lib/connman"))
KNOWN_SDIO_MODULES = ("mt7921s", "brcmfmac", "dhd")


def run_cmd(argv, timeout=12):
    try:
        result = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env=dict(os.environ, LC_ALL="C"),
        )
        return result.stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def query(*args):
    return run_cmd(["connmanctl", *args], timeout=8)


def fields(output):
    return dict(re.findall(r"^\s*([\w.]+) = (.*)$", output, re.M))


def default_has_saved_wifi():
    for root in CONNMAN_CACHE_DIRS:
        try:
            if root.is_dir() and any(p.is_dir() and p.name.startswith("wifi_") for p in root.iterdir()):
                return True
        except OSError:
            continue
    return False


def default_wlan_present():
    return Path("/sys/class/net/wlan0").exists()


def detect_wifi_driver():
    try:
        drv = Path("/sys/class/net/wlan0/device/driver").resolve().name
        if drv:
            return drv
    except OSError:
        pass
    try:
        mods = {ln.split()[0] for ln in Path("/proc/modules").read_text(errors="replace").splitlines() if ln.strip()}
        for cand in KNOWN_SDIO_MODULES:
            if cand in mods:
                return cand
    except OSError:
        pass
    return "mt7921s"


def soft_cycle_wifi(call, sleep):
    call("disable", "wifi")
    sleep(2)
    call("enable", "wifi")
    sleep(3)
    call("scan", "wifi")


def hard_reset_sdio_wifi(call, exec_cmd, sleep, wlan_present, driver_name=None):
    drv = driver_name or detect_wifi_driver()
    call("disable", "wifi")
    exec_cmd(["ip", "link", "set", "wlan0", "down"], timeout=5)
    sleep(1)
    if drv:
        exec_cmd(["modprobe", "-r", drv], timeout=10)
        sleep(1)
    # CoreELEC's wifi_dummy toggles WIFI_REG_ON GPIO power and runs sdio_reinit()
    exec_cmd(["modprobe", "wifi_dummy"], timeout=15)
    sleep(2)
    if drv:
        exec_cmd(["modprobe", drv], timeout=12)
    for _ in range(8):
        if wlan_present():
            break
        sleep(1)
    call("enable", "wifi")
    sleep(3)
    tech = call("technologies")
    if "/net/connman/technology/wifi" not in tech:
        exec_cmd(["systemctl", "restart", "wpa_supplicant", "connman"], timeout=20)
        sleep(4)
        call("enable", "wifi")
        sleep(2)
    call("scan", "wifi")


def recover(
    call=query,
    clock=time.monotonic,
    sleep=time.sleep,
    *,
    exec_cmd=run_cmd,
    has_saved_wifi=default_has_saved_wifi,
    wlan_present=default_wlan_present,
    driver_name=None,
):
    start = clock()
    next_attempt = start + 18
    scans = attempts = resets = 0
    soft_resets = hw_resets = 0
    reason = "waiting-for-connman"
    tried = {}
    rejected = set()
    while clock() - start < 180:
        state = fields(call("state"))
        if state.get("OfflineMode") == "True":
            reason = "offline-mode"
            break
        if state.get("OfflineMode") == "False":
            services = []
            for line in call("services").splitlines():
                parts = line.split()
                if parts and (line.lstrip().startswith("*") or parts[-1].startswith("ethernet_")):
                    if re.fullmatch(r"(?:wifi|ethernet)_[A-Za-z0-9_]+", parts[-1]):
                        services.append(parts[-1])
            active = False
            candidates = []
            for service in services:
                props = fields(call("services", service))
                status = props.get("State")
                if status in ("online", "ready", "association", "configuration"):
                    if status in ("ready", "online") and re.search(
                        r"\bAddress=(?!0\.0\.0\.0\b)\d+\.", props.get("IPv4", "")
                    ):
                        reason = service.split("_", 1)[0] + "-ready"
                        return reason, attempts, scans, resets
                    active = True
                if not service.startswith("wifi_") or props.get("Favorite") != "True" or props.get("AutoConnect") != "True":
                    continue
                if props.get("Error") in ("invalid-key", "auth-failed", "pin-missing"):
                    rejected.add(service)
                if service not in rejected and status in ("idle", "failure", "disconnect"):
                    candidates.append(service)
            if active:
                reason = "waiting-for-link-or-address"
            else:
                tech = call("technologies").split("/net/connman/technology/")
                wifi = next((fields(x) for x in tech if x.startswith("wifi\n")), {})
                saved = has_saved_wifi()
                has_wlan = wlan_present()
                reason = "waiting-for-wifi"
                if clock() >= next_attempt:
                    if candidates and wifi.get("Powered") == "True":
                        if attempts == 2 and soft_resets < 1:
                            soft_resets += 1
                            resets += 1
                            soft_cycle_wifi(call, sleep)
                            scans += 1
                            next_attempt = clock() + 14
                            reason = "wifi-soft-cycled"
                        elif attempts < 4:
                            service = min(candidates, key=lambda s: tried.get(s, 0))
                            tried[service] = tried.get(service, 0) + 1
                            attempts += 1
                            reply = call("connect", service).lower()
                            if any(err in reply for err in ("invalid-key", "invalid key", "authentication failed")):
                                rejected.add(service)
                            next_attempt = clock() + 18
                            reason = "connection-requested"
                        elif hw_resets < 1:
                            hw_resets += 1
                            resets += 1
                            hard_reset_sdio_wifi(call, exec_cmd, sleep, wlan_present, driver_name)
                            scans += 1
                            attempts = 0
                            next_attempt = clock() + 14
                            reason = "wifi-sdio-reset"
                        else:
                            next_attempt = clock() + 20
                    elif saved:
                        if has_wlan and wifi.get("Powered") == "False":
                            call("enable", "wifi")
                            scans += 1
                            call("scan", "wifi")
                            next_attempt = clock() + 10
                            reason = "wifi-enabled"
                        elif not has_wlan:
                            if (clock() - start) >= 35 and hw_resets < 1:
                                hw_resets += 1
                                resets += 1
                                hard_reset_sdio_wifi(call, exec_cmd, sleep, wlan_present, driver_name)
                                scans += 1
                                next_attempt = clock() + 14
                                reason = "wifi-sdio-reset"
                            else:
                                next_attempt = clock() + 8
                        elif wifi.get("Powered") == "True":
                            if scans < 2:
                                scans += 1
                                call("scan", "wifi")
                                next_attempt = clock() + 12
                            elif soft_resets < 1:
                                soft_resets += 1
                                resets += 1
                                soft_cycle_wifi(call, sleep)
                                scans += 1
                                next_attempt = clock() + 14
                                reason = "wifi-soft-cycled"
                            elif hw_resets < 1:
                                hw_resets += 1
                                resets += 1
                                hard_reset_sdio_wifi(call, exec_cmd, sleep, wlan_present, driver_name)
                                scans += 1
                                next_attempt = clock() + 14
                                reason = "wifi-sdio-reset"
                            elif scans < 6:
                                scans += 1
                                call("scan", "wifi")
                                next_attempt = clock() + 15
                            else:
                                next_attempt = clock() + 20
                    else:
                        if wifi.get("Powered") == "True" and scans < 2:
                            scans += 1
                            call("scan", "wifi")
                        next_attempt = clock() + 20
                if rejected and not candidates:
                    reason = "authentication-failed"
                elif attempts >= 4 and hw_resets >= 1:
                    reason = "connection-retries-exhausted"
                elif wifi.get("Powered") == "False" and not saved:
                    reason = "wifi-powered-off"
        sleep(4)
    return reason, attempts, scans, resets


if __name__ == "__main__":
    outcome, attempts, scans, resets = recover()
    record = dict(
        boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        result=outcome,
        connections=attempts,
        scans=scans,
        resets=resets,
    )
    print(json.dumps(record), flush=True)
    path = Path("/storage/.config/night-arc-wifi/last-boots.json")
    try:
        history = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        history = []
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps((history + [record])[-8:]) + "\n")
    tmp.replace(path)
