from pathlib import Path
import sys, time, tempfile, unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"engine"))
import autocad_snapshot as snap
from autocad_channel import Channel, atomic, read
from window_store import Store
from autocad_session import Conversation


class Diagnostics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.frame = dict(kind="autocad", pid=7, hwnd=9, processStart=10, product="AutoCAD",
                          guard_protocol=4, document_epoch=12, document_serial=3, document_busy=False)
        self.ctx = dict(guard_protocol=4, document=dict(id="A", busy=False, cmdactive=1, command=""))
        self.c = Channel(self.root,lambda:[self.frame], lambda f:self.ctx)

    def test_snapshot_never_switches_windows(self):
        a=dict(self.frame, window_name="AutoCAD 01")
        b=dict(a, hwnd=33, window_name="AutoCAD 02")
        self.assertEqual(snap.select_frame([a,b],{},dict(window=b)),b)
        for args in ({},{"window_name":"AutoCAD 01"},{"hwnd":33}):
            with self.assertRaises(ValueError):
                snap.select_frame([a,b], args, None if not args else dict(window=b))

    def test_real_busy_flags_block_recovery(self):
        self.assertFalse(self.c._recovery_busy(self.ctx))
        for flags in [dict(busy=True),dict(command="LINE"),dict(cmdactive=2),dict(cmdactive=5)]:
            with patch.dict(self.ctx["document"],flags):
                self.assertTrue(self.c._recovery_busy(self.ctx))

    async def test_stall_capture_does_not_release_write_barrier_or_replay(self):
        posted=[]
        def save(frame,key):
            self.assertEqual(frame,self.frame)
            p=snap.image_path(self.root,key)
            p.parent.mkdir(parents=True)
            p.write_bytes(b"fixture")
        with patch.object(self.c,"_capture_stall",side_effect=save) as capture:
            result=await self.c.dispatch("create-line",{},posted.append,timeout=.01)
        self.assertEqual(len(posted),1)
        self.assertEqual(result["code"],"RECOVERY_REQUIRED")
        capture.assert_called_once()
        state=self.c.snapshot()
        self.assertFalse(state["write_available"])
        self.assertEqual(Path(state["recovery"]["screenshot_path"]).stem,posted[0]["request_id"])

    def test_idle_yields_and_only_reclaims_original(self):
        self.enterContext(patch("window_scan.valid",return_value=True))
        store=Store(self.root)
        w=store.sync([self.frame])[0]
        bound=store.claim_window(w["window_id"],kind="autocad",name=w["display_name"])
        conv=Conversation(self.root)
        conv.binding_id=bound["id"]
        self.addCleanup(conv.close)
        pending=self.root/"ipc/window-9/pcad-pending.json"
        atomic(pending,dict(request_id="old"))
        self.assertFalse(store.yield_autocad(bound["id"]))
        atomic(pending.parent/"toolkit-recovery.json",dict(request_id="old"))
        conv.idle_after(.01)
        conv.idle_timer.join(2)
        self.assertFalse(store.windows()[0]["binding"])
        self.assertTrue(pending.exists())
        self.assertEqual(read(pending.parent/"toolkit-recovery.json")["request_id"],"old")
        with patch("window_scan.valid",return_value=True),patch.object(conv,"check_target"):
            self.assertEqual(conv.bound_window(bound["id"])["window"]["hwnd"],9)
        self.assertTrue(store.windows()[0]["binding"])
