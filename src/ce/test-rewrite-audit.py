"""Replay T7 evidence from the previous run, including deliberate evidence loss."""
import re
from pathlib import Path
from runpy import run_path
import tarfile
import unittest


HERE = Path(__file__).resolve().parent
verify = run_path(str(HERE / "verify-rewrite-windows.py"))["verify_records"]


class RewriteAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tarfile.open(HERE / "rewrite-audit-yWGdgQ.tar.gz") as archive:
            cls.data = {m.name: archive.extractfile(m).read() for m in archive if m.isfile()}

    def replay(self, **changes):
        return verify({**self.data, **changes}.__getitem__, 2160, reference=False)

    def test_adjacent_slot_is_attributed_to_its_own_irq(self):
        result = self.replay()
        self.assertEqual(result["corroborated"], 2160)
        self.assertEqual(result["legacy_counts"], {"missing": 13, "wrong_irq": 13})
        self.assertIn({"old": 1210, "slot": 1, "published": 1220, "raw": 1219},
                      result["legacy_discrepancies"])

    def test_current_producer(self):
        history = re.sub(rb";[A-Za-z0-9]+_(?=(?:burst|stream|queue)_)", b";nac_", self.data["history"])
        self.assertEqual(self.replay(history=history)["corroborated"], 2160)

    def test_mixed_producers(self):
        history = re.sub(rb";[A-Za-z0-9]+_", b";other_", self.data["history"], count=1)
        with self.assertRaisesRegex(ValueError, "mixed history producer"):
            self.replay(history=history)

    def test_missing_irq(self):
        # Remove the event itself, keeping the trace header internally consistent.
        trace = self.data["slot-trace.txt"]
        irq = list(re.finditer(rb"^.*: irq_handler_entry: .*\n", trace, re.M))[500]
        trace = trace[:irq.start()] + trace[irq.end():]
        trace = re.sub(rb"(entries-written: )(\d+)/(\d+)",
                       lambda m: m[1] + b"/".join(str(int(x)-1).encode() for x in m.groups()[1:]),
                       trace, count=1)
        with self.assertRaisesRegex(ValueError, "IRQ"):
            self.replay(**{"slot-trace.txt": trace})

    def test_missing_gpu_release(self):
        history = re.sub(rb"^.*;[A-Za-z0-9]+_queue_gpu .*\n", b"", self.data["history"], count=1, flags=re.M)
        with self.assertRaisesRegex(ValueError, "Invalid lease"):
            self.replay(history=history)

    def test_unread_tail_needs_qualified_completion(self):
        history = re.sub(rb"^.*;[A-Za-z0-9]+_stream_rewrite .* old=2204 .*\n", b"",
                         self.data["history"], count=1, flags=re.M)
        with self.assertRaisesRegex(ValueError, "No status-qualified witness"):
            self.replay(history=history)


if __name__ == "__main__":
    unittest.main()
