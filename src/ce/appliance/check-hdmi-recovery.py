"""Replay field inputs through the foreground; hardware reads and the clock are simulated."""
import bisect
import importlib.util
import json
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import patch
import zipfile

import foreground as fg

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("console_server", HERE/"console-server.py")
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)


class EndOfTrace(Exception):
    pass


class Recovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with zipfile.ZipFile(HERE.parent/"nac-field-epson-20261206-1857.zip") as archive:
            cls.events = []
            for name in archive.namelist():
                if name.startswith("events"):
                    for line in archive.read(name).splitlines():
                        if line.startswith(b"{"):
                            cls.events.append(json.loads(line))

    def replay(self, boot, begin, duration):
        rows = sorted((e for e in self.events if e["boot"].startswith(boot) and
                       e["data"].get("state") and "display" in e["data"].get("context", {})),
                      key=lambda e:e["mono_ms"])
        times = [r["mono_ms"]/1000 for r in rows]
        now = begin
        probes = []
        def row():
            idx = bisect.bisect_right(times, now)-1
            self.assertGreaterEqual(idx, 0)
            return rows[idx]["data"]
        def advance(seconds):
            nonlocal now
            now += seconds
            if now > begin+duration:
                raise EndOfTrace
        def sink():
            data = row()
            if data["state"]["hpd"] == "1":
                return data["context"]["display"].get("sha256")
        def locked():
            state = row()["state"]
            return state["rx"] if state["rx_locked"] else {}
        def probe():
            if row()["state"]["hpd"] == "1":
                probes.append(now)
                return True
            return False
        with patch.object(fg, "time", monotonic=lambda:now, sleep=advance), \
                patch.object(fg,"current_sink",sink), patch.object(fg,"locked_input",locked), \
                patch.object(fg,"reprobe_hdmi_output",probe), patch.object(fg.subprocess,"Popen") as ui:
            ui.return_value.poll.return_value = None
            try:
                result = fg.wait_for_input()
            except EndOfTrace:
                result = None
        return result, now, probes, ui.call_count

    def test_late_epson_edid(self):
        result, now, _, _ = self.replay("163d23cf",261.25,35)
        self.assertEqual(result[0], (3840,2160,60,"SDR"))
        self.assertTrue(result[1].startswith("17123e40a5"))
        self.assertTrue(283.36 <= now <= 284.25, now)

    def test_no_edid_after_hpd(self):
        result, _, probes, menus = self.replay("5a53ad42",83.5,49)
        self.assertIsNone(result)
        self.assertGreaterEqual(len(probes),3)
        self.assertEqual(menus,0)

    def test_other_display_4096_transition(self):
        hit = next(e for e in self.events if e["boot"].startswith("b7e91043") and
                   e["data"].get("context",{}).get("display",{}).get("sha256","").startswith("b12d74b010")
                   and "4096" in e["data"].get("state",{}).get("tx",{}).get("VIC","") and
                   e["data"]["state"].get("rx_locked"))
        result, _, _, _ = self.replay("b7e91043",hit["mono_ms"]/1000,12)
        self.assertEqual(result[0][:2], (3840,2160))

    def test_running_native_owner(self):
        for samples, expected_stops in (([None,b"old",b"old"],0),([None]*5,1),([b"new"]*5,1)):
            with self.subTest(samples=samples), patch.object(fg,"current_sink",side_effect=samples), \
                    patch.object(fg.subprocess,"Popen") as start, patch.object(fg,"time") as clock:
                owner=start.return_value.__enter__.return_value
                ticks=iter([i*.75 for i in range(30)])
                clock.monotonic.side_effect=lambda:next(ticks)
                owner.wait.side_effect=lambda timeout=None: throw_timeout() if timeout and \
                    owner.wait.call_count<=len(samples) else 0
                def throw_timeout():
                    raise subprocess.TimeoutExpired("native",.75)
                self.assertEqual(fg.run_native("native",{},b"old"),0)
                self.assertEqual(owner.terminate.call_count,expected_stops)

    def test_mute_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            marker, stamp = root/"marker", root/"run.boot"
            marker.touch()
            proc = root/"proc"
            fd = proc/"1/fd/4"
            fd.parent.mkdir(parents=True)
            fd.symlink_to("/dev/vdin0")
            with self.assertRaises(RuntimeError):
                fg.reconcile_mute_owner(marker,stamp,"new",proc)
            self.assertTrue(marker.exists())
            fd.unlink()
            fg.reconcile_mute_owner(marker,stamp,"new",proc)
            self.assertFalse(marker.exists())
            marker.write_bytes(b"owned-by-v13d1\n")
            fg.reconcile_mute_owner(marker,stamp,"new",proc)
            self.assertTrue(marker.exists())
            mute=root/"mute"
            fg.reconcile_mute_owner(marker,stamp,"new",proc,recover_idle=True,mute_control=mute)
            self.assertEqual(mute.read_text(),"0\n")
            marker.touch()
            fg.reconcile_mute_owner(marker,stamp,"next",proc)
            self.assertFalse(marker.exists())
            marker.write_bytes(b"foreign")
            with self.assertRaises(RuntimeError):
                fg.reconcile_mute_owner(marker,stamp,"later",proc)

    def test_rehandshake(self):
        for case in ("valid","late","no-display","io-error","recover"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder, \
                    patch.object(web,"HANDSHAKE_PENDING",Path(folder)/"pending"), \
                    patch.object(web,"backend",create=True) as backend, patch.object(web,"dv_edid") as edid, \
                    patch.object(web.subprocess,"run") as systemctl, patch.object(web.time,"sleep"), \
                    patch.object(fg,"prepare_video_owner") as prepare:
                edid.read_state.return_value = {"phase":"recover" if case=="recover" else "on","hdr10plus":True}
                edid.selector.return_value = 2
                backend.reprobe_hdmi_output.return_value = case!="no-display"
                backend.downstream_edid.return_value = b"test"
                if case=="recover":
                    with self.assertRaises(ValueError): web.rehandshake()
                    systemctl.assert_not_called()
                    continue
                if case=="late":
                    backend.downstream_edid.side_effect=ValueError("EDID")
                if case=="io-error":
                    backend.reprobe_hdmi_output.side_effect=OSError("DDC")
                    with self.assertRaises(OSError): web.rehandshake()
                else:
                    self.assertTrue(web.rehandshake()["ok"])
                self.assertEqual([c.args[0] for c in systemctl.call_args_list],
                                 [["systemctl","stop","night-arc.service"],["systemctl","start","night-arc.service"]])
                prepare.assert_called_once_with(recover_idle=True)
                if case=="valid":
                    edid.select.assert_called_once_with(2)
                    self.assertFalse(web.HANDSHAKE_PENDING.exists())
                else:
                    edid.select.assert_not_called()
                    self.assertTrue(web.HANDSHAKE_PENDING.exists())
                    backend.downstream_edid.side_effect=None
                    web.notify_player(b"test")
                    edid.select.assert_called_once_with(2)
                    self.assertFalse(web.HANDSHAKE_PENDING.exists())
                edid.update_override.assert_called_once_with("follow",None,backend.downstream_edid)


if __name__ == "__main__":
    unittest.main()
