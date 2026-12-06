"""Reproduce the AVI ordering regression with the transmitter state observed on T7."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import sys

import nac_ll422_transport as output


class SignalTest(unittest.TestCase):
    def test_ten_bit_avi_arrives_on_second_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            tx=Path(directory)
            (tx/"dc_cap").write_text("444,10bit\n")
            (tx/"config").write_text("VIC: 93 3840x2160p24hz\nColour depth: 10-bit\nColourspace: YUV444\n")
            now=[0.]
            def advance(seconds):
                now[0]+=seconds
            def signal(*args):
                return now[0]>=.065,[],[]
            layout=Mock()
            report={}
            policy=Mock()
            with patch.object(output,"TX",tx),patch.dict(sys.modules,plane_layout=layout), \
                 patch.object(output,"check_signal",side_effect=signal), \
                 patch.object(output.time,"monotonic",side_effect=lambda:now[0]), \
                 patch.object(output.time,"sleep",side_effect=advance):
                with output.ten_bit_output(3,policy,report) as verify:
                    verify()
                layout.properties.assert_not_called()
                self.assertEqual(report["path"],"reuse")
                policy.assert_called_with(False)

    def test_existing_ten_bit_connector_is_verified_without_modeset(self):
        with tempfile.TemporaryDirectory() as directory:
            tx=Path(directory)
            (tx/"dc_cap").write_text("444,10bit\n")
            def signal(gamut):
                (tx/"config").write_text("VIC: 93 3840x2160p24hz\nColour depth: 10-bit\n"
                    f"Colourspace: YUV444\nEOTF: SDR\nColourimetry: {gamut}\n")
                (tx/"hdmitx_pkt_dump").write_text(f"AVI.colorspace: 444\nAVI.colorimetry: Extended\nAVI.extended_colorimetry: {gamut}\n")
            def switch(on=True):
                signal("BT.2020" if on else "BT.709")
            switch(False)
            layout=Mock()
            with patch.object(output,"TX",tx),patch.dict(sys.modules,plane_layout=layout):
                with output.ten_bit_output(3,switch) as verify:
                    verify()
                    signal("BT.709")
                    with self.assertRaises(RuntimeError): verify()
                layout.properties.assert_not_called()
                self.assertFalse(output.check_signal(10,"444")[0])

    def test_switch_and_rollback(self):
        for fail in ("", "stale-avi", "flip"):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                path=Path(directory)
                events=[]
                def state(gamut, avi):
                    (path/"config").write_text("VIC: 93 3840x2160p24hz\nColour depth: 12-bit\n"
                        "Colourspace: YUV422\nEOTF: SDR\nColourimetry: "+gamut+"\n")
                    (path/"hdmitx_pkt_dump").write_text("AVI.colorspace: 422\nAVI.colorimetry: Extended\n"
                        "AVI.extended_colorimetry: "+avi+"\n")
                def connector(fd,*saved):
                    events.append("restore depth" if saved else "set depth")
                    if not saved:
                        self.assertEqual(events[-2],"stage 709")
                    state("BT.709","BT.709")
                def policy(on=True, *, gamut=2):
                    if on and gamut==1:
                        events.append("stage 709")
                        return
                    events.append("signal" if on else "restore policy")
                    state("BT.2020" if on else "BT.709","BT.2020" if on and fail!="stale-avi" else "BT.709")
                @contextmanager
                def route():
                    with output.connector_signal(3,(1,10,0),connector,policy):
                        def verified():
                            events.append("check flip")
                            self.assertTrue(output.check_signal()[0])
                        yield verified
                class Queue:
                    def ready(self,slot):
                        events.append("submit")
                    def wait(self,fd,timeout):
                        events.append("wait")
                        if fail=="flip":
                            raise TimeoutError()
                with patch.object(output,"TX",path), patch.object(output.time,"monotonic",side_effect=[0,4]):
                    def run():
                        with ExitStack() as stack:
                            output.first_carrier_flip(stack,route(),Queue(),3,0)
                    if fail:
                        with self.assertRaises(TimeoutError if fail=="flip" else RuntimeError):
                            run()
                    else:
                        run()
                middle=[] if fail=="stale-avi" else ["submit","wait"]
                if not fail:
                    middle+=["check flip"]
                self.assertEqual(events,["stage 709","set depth","signal"]+middle+["restore depth","restore policy"])


if __name__=="__main__":
    unittest.main()
