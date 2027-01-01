import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
from autocad_session import Conversation, find_managed_window
from window_store import Store


class AutoBinding(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root)
        self.frames = [dict(kind="autocad", pid=i, hwnd=i, processStart=1.0, guard_protocol=4,
                            document_epoch=10, document_serial=2, document_busy=False) for i in (1, 2)]
        self.store.sync(self.frames)
        self.c = Conversation(self.root)
        self.enterContext(patch("window_scan.refresh", side_effect=lambda root: self.store.panel()))
        self.wake = self.enterContext(patch("rhino_router.wake_ui"))
        self.enterContext(patch("window_scan.valid", return_value=True))
        self.channel = self.enterContext(patch("autocad_channel.local_channel")).return_value
        self.channel.target.return_value = (None, None, None)
        self.channel.ipc = self.root / "ipc"

    def test_title_before_document(self):
        self.store.sync([self.frames[0],dict(self.frames[1],document_epoch=None)])
        with patch("autocad_session.time.sleep",side_effect=lambda _:self.store.sync(self.frames)):
            result = self.c.select("AutoCAD 02")
        self.assertEqual(result["window_name"],"AutoCAD 02")
        self.channel.target.assert_called_once()
        self.c.close()

    def test_never_follow_replacement_during_startup(self):
        self.store.sync([self.frames[0],dict(self.frames[1],document_epoch=None)])
        with patch("autocad_session.time.sleep",side_effect=lambda _:self.store.sync([self.frames[0],dict(self.frames[1],pid=55)])):
            self.assertEqual(self.c.select("AutoCAD 02")["code"],"BINDING_DISCONNECTED")
        self.channel.target.assert_not_called()

    def test_bridge_timeout_is_not_an_upgrade_diagnosis(self):
        self.store.sync([self.frames[0],dict(self.frames[1],document_epoch=None)])
        with patch("autocad_session.time") as clock:
            clock.monotonic.side_effect = [1,27]
            self.assertEqual(self.c.select("AutoCAD 02")["code"],"BRIDGE_NOT_READY")
        self.channel.target.assert_not_called()

    def test_exact_owner(self):
        result = self.c.select("AutoCAD 02")
        self.assertEqual(result["state"], "bound")
        self.assertEqual(self.c.bound_window(self.c.binding_id)["window"]["pid"], 2)
        self.assertEqual(self.c.select("AutoCAD 02"), result)
        self.assertEqual(asyncio.run(self.c.status(result["request_id"])), result)
        self.wake.assert_not_called()
        with self.assertRaises(ValueError):
            self.c.select("AutoCAD 01")
        self.assertFalse(self.store.panel()["requests"])
        self.c.close()
        self.assertFalse(any(w["binding"] for w in self.store.windows()))

    def test_no_substitution(self):
        with self.assertRaises(ValueError):
            self.c.select("02")
        with patch("window_scan.scan", return_value=self.frames[:1]):
            self.assertIsNone(find_managed_window(self.c))
        self.channel.target.return_value = (None, None, "CAD_BUSY")
        self.assertEqual(self.c.select("AutoCAD 02")["code"], "CAD_BUSY")
        self.frames[1]["title"] = "[Start]"
        self.store.sync(self.frames)
        self.assertEqual(self.c.select("AutoCAD 02")["code"], "NO_DOCUMENT")
        self.assertFalse(self.store.panel()["requests"])

    def test_discovery_and_implicit_selection_do_not_open_picker(self):
        self.store.sync([dict(w, document=f'{w["pid"]}.dwg', documentPath=f'D:/{w["pid"]}.dwg')
                         for w in self.frames])
        for result in (self.c.request(), self.c.ensure_bound()):
            self.assertEqual(result["state"], "choose_window")
            self.assertEqual(result["code"], "SELECT_TARGET")
            self.assertEqual([(w["window_name"], w["documentPath"]) for w in result["windows"]],
                             [("AutoCAD 01", "D:/1.dwg"), ("AutoCAD 02", "D:/2.dwg")])
        self.wake.assert_not_called()
        self.assertFalse(self.store.panel()["requests"])
        self.assertEqual(self.c.select("AutoCAD 01")["state"], "bound")

    def test_picker_preserved_and_named_override(self):
        pending = self.c.request(open_picker=True)
        self.assertEqual(pending["state"], "pending")
        self.assertEqual(len(self.c.ensure_bound()["windows"]), 2)
        self.assertEqual(self.c.request(open_picker=True)["request_id"], pending["request_id"])
        self.assertEqual(self.c.select("AutoCAD 02")["window_name"], "AutoCAD 02")
        self.assertEqual(self.store.request_status(pending["request_id"])["state"], "cancelled")
        self.assertFalse(self.store.panel()["requests"])
        self.wake.assert_called_once()

    def test_tab_change_during_binding_does_not_require_confirmation(self):
        self.channel.target.side_effect = lambda: (self.store.sync([dict(f, document_epoch=22) for f in self.frames]), None, None)
        result = self.c.select("AutoCAD 02")
        self.assertEqual(self.store.binding(result["binding_id"])["document_epoch"], 22)
        self.assertFalse(self.store.panel()["confirmations"])

    def test_auto_and_named_idle_reclaim_keep_original_handles(self):
        self.store.sync(self.frames[:1])
        self.assertIsNone(self.c.ensure_bound())
        original = self.c.binding_id
        self.assertEqual(self.store.binding(original)["target_mode"], "auto")
        other = Conversation(self.root)
        new = other.request(window_name="AutoCAD 01")
        self.assertEqual(new["state"], "bound")
        self.assertEqual(self.store.binding(original, include_superseded=True)["superseded_by"], new["binding_id"])
        self.assertIsNone(self.c.ensure_bound())
        self.assertEqual(self.store.binding(original)["active"], 1)
        self.assertIsNone(other.ensure_bound())
        self.assertEqual(self.store.binding(new["binding_id"])["target_mode"], "named")
        self.store.sync(self.frames[1:])
        self.assertEqual(self.c.ensure_bound()["code"], "BINDING_DISCONNECTED")
        self.wake.assert_not_called()

    def test_lock_and_window_mail_block_takeover(self):
        from window_store import window_lock
        first = self.c.select("AutoCAD 02")
        with window_lock(self.root, first["window_id"]):
            self.assertEqual(Conversation(self.root).select("AutoCAD 02")["code"], "CAD_BUSY")
        directory = self.root / "ipc/window-2"
        directory.mkdir(parents=True)
        (directory / "autocad_mcp_cmd_other.json").write_text("{}")
        self.assertEqual(Conversation(self.root).select("AutoCAD 02")["code"], "CAD_BUSY")
        self.assertEqual(self.store.binding(self.c.binding_id)["active"], 1)

    def test_dead_connection_can_be_reclaimed(self):
        from window_store import window_lock
        self.c.owner_lock = "mcpTestOwner"
        newcomer = Conversation(self.root)
        with window_lock(self.root, self.c.owner_lock):
            old = self.c.select("AutoCAD 02")
            self.assertEqual(newcomer.select("AutoCAD 02")["state"], "bound")
        new = newcomer.select("AutoCAD 02")
        self.assertEqual(new["state"],"bound")
        self.assertNotEqual(old["binding_id"],new["binding_id"])
        self.c.close()
        self.assertEqual(self.store.binding(new["binding_id"])["id"],new["binding_id"])
        newcomer.close()

    def test_recovery_allows_transfer_but_retains_write_barrier(self):
        self.c.select("AutoCAD 02")
        self.channel.ipc.mkdir()
        pending = self.channel.ipc / "pcad-pending.json"
        pending.write_text("{}")
        newcomer = Conversation(self.root)
        self.assertEqual(newcomer.select("AutoCAD 02")["code"], "CAD_BUSY")
        recovery = self.channel.ipc / "toolkit-recovery.json"
        recovery.write_text('{"stage":"unknown"}')
        result = newcomer.select("AutoCAD 02")
        self.assertEqual(result["state"], "bound")
        self.assertTrue(result["recovery_required"])
        self.assertEqual(recovery.read_text(), '{"stage":"unknown"}')
        self.assertTrue(pending.exists())
        self.c.close()
        newcomer.close()

    def test_verified_open_supersedes_older_tab_observation(self):
        selected = self.c.select("AutoCAD 02")
        owner = self.store.binding(selected["binding_id"])
        key = owner["id"]
        self.store.observe(key, dict(kind="autocad", document_serial=6, document_epoch=21))
        self.store.observe(key, dict(kind="autocad", document_serial=7, document_epoch=22))
        self.store.observe(key, dict(kind="autocad", document_serial=6, document_epoch=21))
        self.assertFalse(self.store.panel()["confirmations"])
        self.assertEqual(self.store.binding(key)["document_epoch"], 22)
        self.store.observe(key, dict(kind="autocad", document_serial=8, document_epoch=23))
        self.assertFalse(self.store.panel()["confirmations"])

    def test_managed_open_updates_metadata_and_next_packet_uses_new_document(self):
        from types import SimpleNamespace
        from autocad_channel import Channel, atomic
        from autocad_session import guarded_backend
        from manager import mcp_env

        self.c.select("AutoCAD 02")
        frame = self.frames[1]
        destination = self.root / "target.dwg"
        destination.touch()
        context = dict(guard_protocol=4, window_ipc=1, verified_drawing_open=1,
                       window_execute_lisp=1, document=dict(id="first", switch_serial=2, busy=False))
        channel = Channel(self.root, lambda:[frame], lambda f:dict(context)).route()
        backend = guarded_backend(object, SimpleNamespace, self.c)()
        backend._ipc_dir = self.root / "ipc"
        backend._channel = lambda binding: channel
        backend._attach = lambda frame: None
        packets = []
        def notify(text):
            from autocad_channel import read
            request = read(channel.pending)
            key = request["request_id"]
            packets.append((request["command"], request["toolkit_document"]))
            if request["command"] == "drawing-open":
                context["document"] = dict(id="second", path=str(destination), switch_serial=3, busy=False)
                atomic(channel.ipc / f"toolkit-opened-{key}.json",
                       dict(request_id=key, document_id="first", phase="opened_document"))
            else:
                atomic(channel.ipc / f"autocad_mcp_result_{key}.json", dict(request_id=key, ok=True))
        backend._post_text = notify
        with patch.object(channel, "dispatch", wraps=channel.dispatch) as send, patch.dict("os.environ", mcp_env(self.root)):
            self.assertTrue(asyncio.run(backend._dispatch("drawing-open", {"path":str(destination)})).ok)
            self.assertEqual(send.call_args.kwargs, {"timeout":45, "open_timeout":300})
            self.assertEqual(self.store.binding(self.c.binding_id)["document_serial"], 3)
            self.assertFalse(self.store.panel()["confirmations"])
            self.assertTrue(asyncio.run(backend.execute_lisp("(princ)")).ok)
            self.assertEqual(send.call_args.kwargs["timeout"], 300)
        self.assertEqual(packets, [("drawing-open","first"), ("execute-lisp","second")])

    def test_lock_routes(self):
        native = (ROOT/"native/autocad-input-lock/AutoCadInputLock.cs").read_text(encoding="utf8")
        guard = (ROOT/"engine/autocad_guard.lsp").read_text(encoding="utf8")
        for command in ("create-line", "create-circle", "create-rectangle", "entity-erase", "create-arc"):
            self.assertIn('"'+command+'"', native.split("public static object Begin")[1].split("return Acquire")[0])
            self.assertIn('"'+command+'"', guard.split("defun mcp-toolkit-dispatch-with-input-lock")[1].split("mcp-toolkit-input-lock-begin")[0])
