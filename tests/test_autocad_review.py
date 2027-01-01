from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import autocad_review as review
from autocad_channel import atomic, read, Channel
from window_store import Store


class TestReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "saved.dwg"
        self.path.touch()
        self.store = Store(self.root)
        self.windows = self.store.sync([dict(kind="autocad", pid=i, hwnd=i, product="AutoCAD",
            processStart=1.0, document_serial=1, document_epoch=1, guard_protocol=4,
            title="drawing" if i == 1 else "[Start]") for i in (1, 2)])
        self.c = Mock(root=self.root, binding_id="owner")
        self.c.bound_window.return_value = self.windows[0]
        self.enterContext(patch("window_scan.refresh"))
        self.enterContext(patch("window_scan.valid", return_value=True))
        self.ch = self.enterContext(patch("autocad_review.local_channel")).return_value
        self.ch.ipc = self.root / "ipc"
        self.ch._reconcile.return_value = None
        self.doc = dict(dirty=False, path=str(self.path))
        self.ch.target.return_value = (None, dict(document=self.doc), None)
        self.ch._same_drawing_path = Channel._same_drawing_path

    def send(self, name="AutoCAD 02", timeout=1):
        return review.review(self.c, str(self.path), name, timeout)

    def reply(self, hwnd):
        inbox = self.ch.ipc / "review-2.json"
        r = read(inbox)
        self.assertEqual(r["path"], str(self.path))
        self.assertEqual(r["pid"], 2)
        inbox.unlink()
        atomic(self.ch.ipc / ("review-"+r["request_id"]+".result"),
               dict(request_id=r["request_id"], hwnd=hwnd, status="OPENED"))

    def test_review_from_start(self):
        with patch("autocad_review.time.sleep", lambda _: self.reply(2)):
            result = self.send()
        self.assertTrue(result["read_only"])
        self.assertFalse(result["source_closed"])
        self.assertEqual(self.c.binding_id, "owner")
        self.assertEqual(list(self.root.glob("*.dwg")), [self.path])

    def test_wrong_ack(self):
        with patch("autocad_review.time.sleep", lambda _: self.reply(1)):
            self.assertFalse(self.send()["ok"])

    def test_no_retry(self):
        self.assertFalse(self.send(timeout=0)["ok"])
        self.assertFalse(list(self.ch.ipc.glob("review-*")))

    def test_fail_closed(self):
        self.assertFalse(self.send("AutoCAD 01")["ok"])
        self.assertFalse(self.send("AutoCAD 03")["ok"])
        self.doc["dirty"] = True
        self.assertEqual(self.send()["code"], "SAVE_AND_VERIFY_ACTIVE_DRAWING")
        self.doc.update(dirty=False, path="other.dwg")
        self.assertFalse(self.send()["ok"])
        self.ch._reconcile.return_value = {"command":"unknown"}
        self.assertEqual(self.send()["code"], "RECOVERY_REQUIRED")

    def test_busy_target(self):
        req = self.store.request(kind="autocad")
        self.store.bind(req["request_id"], self.windows[1]["window_id"])
        self.assertEqual(self.send()["code"], "REVIEW_TARGET_UNAVAILABLE")
