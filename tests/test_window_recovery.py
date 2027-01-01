"""Exercise the desktop CLI with real mailboxes and isolated native-frame fixtures."""
import asyncio
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import runtime
import autocad_recover
from autocad_channel import Channel, atomic, identity, read
from relay import autocad_route
from window_store import Store


class RecoveryPanelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = self.root / "ipc"
        self.frames = [dict(kind="autocad", hwnd=i, pid=10*i, processStart=time.time()-60,
                            guard_protocol=4, document_serial=1, document_epoch=i) for i in (1, 2)]
        self.docs = {i:dict(id=str(i), busy=False, switch_serial=1, cmdactive=0) for i in (1, 2)}
        self.store = Store(self.root)
        self.store.sync(self.frames)
        self.enterContext(patch("window_scan.valid", return_value=True))
        self.enterContext(patch("window_scan.refresh", side_effect=lambda *a, **k: self.store.panel()))
        self.enterContext(patch("cad_launch.product_status", return_value={}))
        self.enterContext(patch("autocad_channel.local_channel", side_effect=self.channel))
        self.enterContext(patch("runtime.discover", return_value={"autocad":{"managed":True}}))
        self.notifications = []

    def channel(self, root, binding=None, **kwargs):
        return Channel(root, lambda:self.frames, lambda f:dict(guard_protocol=4, window_ipc=1,
                       document=self.docs[f["hwnd"]]), binding=binding).route()

    def interrupt(self, hwnd, root=False):
        path = self.base if root else self.base / f"window-{hwnd}"
        frame = next(f for f in self.frames if f["hwnd"] == hwnd)
        key = f"key{hwnd}"
        record = dict(request_id=key, command="create-circle", reason="completion_timeout",
                      document=dict(self.docs[hwnd]), frame=identity(frame), ts=time.time())
        atomic(path / "toolkit-recovery.json", record)
        atomic(path / "pcad-pending.json", dict(request_id=key, command=record["command"]))
        return path

    def cli(self, action="windows", *args):
        return runtime.main([action, "--root", str(self.root), *args])

    def prepare(self, root, source, key, token):
        def notify(frame):
            def post(packet):
                self.notifications.append((frame["hwnd"], packet["access"], packet["command"]))
                probe = packet["request_id"]
                directory = self.base / f'window-{frame["hwnd"]}'
                atomic(directory / f"toolkit-revoked-{key}.json", dict(request_id=key, probe_id=probe))
                atomic(directory / f"autocad_mcp_result_{probe}.json",
                       dict(request_id=probe, ok=True, payload=dict(fenced_request_id=key,
                            document_id=packet["toolkit_document"], probe_id=probe)))
            return None, post
        with patch("autocad_recover.notifier", side_effect=notify):
            return asyncio.run(autocad_recover.prepare(root, key, token))

    def unlock(self, owner="mcp", **args):
        route = autocad_route(self.root, owner, None)
        return asyncio.run(autocad_recover.unlock_recovery(self.root, route, **args))

    def test_mcp_unlock_never_substitutes_another_window(self):
        first, second = self.interrupt(1), self.interrupt(2)
        self.assertEqual(self.unlock()["code"], "SELECT_TARGET")
        self.assertEqual(self.unlock(window_name="unknown")["code"], "RECOVERY_TARGET_CHANGED")
        w = self.store.windows()[0]
        self.store.claim_window(w["window_id"], name="AutoCAD 01", kind="autocad", owner_lock="mcp")
        self.assertEqual(self.unlock(request_id="key2")["code"], "RECOVERY_REQUEST_MISMATCH")
        self.assertEqual(self.unlock(window_name="AutoCAD 02", request_id="key1")["code"], "RECOVERY_REQUEST_MISMATCH")
        self.assertTrue((first/"toolkit-recovery.json").exists())
        self.assertTrue((second/"toolkit-recovery.json").exists())
        self.prepare(self.root, None, "key1", self.cli()["windows"][0]["recovery"]["target_token"])
        with patch("autocad_recover.notifier") as notify:
            self.assertEqual(self.unlock()["unlocked_request_id"], "key1")
            self.assertTrue(self.unlock()["already_unlocked"])
            self.assertTrue((second/"toolkit-recovery.json").exists())
            notify.assert_not_called()

    def test_mcp_idle_wait_and_latched_busy(self):
        path = self.interrupt(2)
        doc = self.docs[2]
        doc.update(cmdactive=1, busy=True)
        with patch("autocad_recover.notifier") as notify:
            self.assertEqual(self.unlock(wait_idle_seconds=0)["code"], "CAD_BUSY")
            self.assertEqual(self.unlock(wait_idle_seconds=31)["code"], "INVALID_ARGUMENT")
            notify.assert_not_called()
        # A stale cmdactive=1 left by vlr-commandCancelled (busy=False, command="")
        # must not permanently block recovery; live preflight/c:mcp-recover verifies real CMDACTIVE.
        doc.update(cmdactive=1, busy=False, command="")
        with patch("autocad_recover.prepare", return_value={"ok":False, "code":"RECOVERY_PROOF_INVALID"}) as fence:
            self.assertEqual(self.unlock(wait_idle_seconds=0)["code"], "RECOVERY_PROOF_INVALID")
            fence.assert_awaited_once()
        doc.update(cmdactive=1, busy=True)
        def idle(channel, recovery_id):
            self.assertEqual(recovery_id, "key2")
            doc.update(busy=False)
            return True
        async def tick(seconds):
            doc.update(busy=True, cmdactive=0)
        with (patch("autocad_recover.asyncio.sleep", side_effect=tick),
              patch("autocad_recover.refresh_idle_context", side_effect=idle) as refresh,
              patch("autocad_recover.prepare", return_value={"ok":False, "code":"RECOVERY_PROOF_INVALID"}) as fence):
            result = self.unlock(wait_idle_seconds=1)
            self.assertEqual(result["code"], "RECOVERY_PROOF_INVALID")
            refresh.assert_called_once()
            fence.assert_awaited_once()
        self.assertTrue((path/"toolkit-recovery.json").exists())
        self.assertTrue((path/"pcad-pending.json").exists())

    def test_mcp_native_busy_after_preflight_is_not_an_unlock(self):
        path = self.interrupt(2)
        with patch("autocad_recover.prepare", return_value={"ok":False, "error":"CAD_BUSY_NOT_EXECUTED"}):
            result = self.unlock(wait_idle_seconds=0)
            self.assertEqual(result["code"], "CAD_BUSY")
            self.assertFalse(result["replayed"])
            self.assertTrue((path/"toolkit-recovery.json").exists())

    def test_mcp_modal_dialog_and_changed_request_preserve_barrier(self):
        path = self.interrupt(2)
        with patch.object(Channel, "target", return_value=(self.frames[1], dict(guard_protocol=4,
                    document=self.docs[2], modal=True), "CAD_BUSY")), patch("autocad_recover.notifier") as notify:
            self.assertEqual(self.unlock(wait_idle_seconds=0)["code"], "CAD_BUSY")
            notify.assert_not_called()
        self.docs[2].update(cmdactive=1, busy=True)
        async def replace(seconds):
            record = read(path/"toolkit-recovery.json")
            atomic(path/"toolkit-recovery.json", dict(record, request_id="new"))
        with patch("autocad_recover.asyncio.sleep", side_effect=replace):
            self.assertEqual(self.unlock(wait_idle_seconds=1)["code"], "RECOVERY_TARGET_CHANGED")
        self.assertEqual(read(path/"toolkit-recovery.json")["request_id"], "new")

    def test_mcp_dead_owner_confirm_without_notifying_another_frame(self):
        path = self.interrupt(2)
        self.frames.pop()
        with patch("autocad_recover.notifier") as notify:
            result = self.unlock(request_id="key2")
            self.assertEqual(result["recovery_mode"], "closed")
            self.assertFalse(result["replayed"])
            self.assertIsNone(result["current_document"])
            notify.assert_not_called()
        self.assertFalse((path/"toolkit-recovery.json").exists())

    def test_window_state_and_one_click_isolation(self):
        first, second = self.interrupt(1), self.interrupt(2)
        panel = self.cli()
        self.assertEqual(len(panel["autocad_recoveries"]), 2)
        self.assertEqual(panel["autocad_recovery"]["recovery"]["request_id"], "key1")
        a, b = panel["windows"]
        self.assertEqual(a["recovery"]["request_id"], "key1")
        self.assertEqual(b["recovery"]["interrupted_document"], self.docs[2])
        self.assertEqual(set(a["recovery"]), set("request_id command reason error can_confirm recovery_mode target_token interrupted_document current_document read_available write_available code".split()))
        with patch("runtime.prepare_recovery", side_effect=self.prepare):
            result = self.cli("unlock-autocad-recovery", "--window-id", b["window_id"],
                              "--request-id", "key2", "--target-token", b["recovery"]["target_token"])
        self.assertEqual(result, {"ok": True, "message": "已解除寫入暫停。舊指令已隔離，不會自動重送。"})
        self.assertTrue((first / "toolkit-recovery.json").exists())
        self.assertFalse((second / "toolkit-recovery.json").exists())
        self.assertEqual(self.notifications, [(2, "recover", "toolkit-recover")])
        self.assertTrue(self.cli("unlock-autocad-recovery", "--request-id", "key2")["already_unlocked"])
        self.assertIsNone(self.cli()["windows"][1]["recovery"])

    def test_dead_owner_can_clear_with_other_window_open_or_all_closed(self):
        for hwnd in (2, 1):
            path = self.interrupt(hwnd)
            self.frames.pop()
            self.store.sync(self.frames)
            panel = self.cli()
            self.assertTrue(all(w["recovery"] is None for w in panel["windows"]))
            item = panel["autocad_recoveries"][0]
            self.assertIsNone(item["window_id"])
            self.assertTrue(item["can_confirm"])
            self.assertEqual(item["recovery_mode"], "closed")
            self.assertEqual(item["target_token"], "")
            self.assertTrue(self.cli("unlock-autocad-recovery", "--request-id", item["request_id"])["ok"])
            self.assertFalse((path / "toolkit-recovery.json").exists())
            self.assertFalse((path / "pcad-pending.json").exists())

    def test_auto_fence_deduplicates_and_never_unlocks(self):
        path = self.interrupt(2)
        done = threading.Event()
        def prepare(*args):
            try:
                return self.prepare(*args)
            finally:
                done.set()
        with patch("runtime.prepare_recovery", side_effect=prepare) as call:
            self.docs[2].update(cmdactive=1, busy=True)
            runtime.auto_fence(self.root, {"managed":True})
            call.assert_not_called()
            self.docs[2].update(cmdactive=0, busy=False)
            with patch("runtime.running_processes", return_value={"autocad":[10,20]}):
                for _ in range(3):
                    runtime.single_status(self.root, "", {}, "autocad", True)
            self.assertTrue(done.wait(3))
            call.assert_called_once()
        self.assertTrue(self.cli()["windows"][1]["recovery"]["can_confirm"])
        self.assertEqual(self.notifications, [(2, "recover", "toolkit-recover")])
        self.assertTrue((path / "toolkit-recovery.json").exists())
        self.assertTrue(self.cli("unlock-autocad-recovery")["ok"])

    def test_window_closes_between_panel_and_click(self):
        path = self.interrupt(2)
        item = self.cli()["windows"][1]
        self.frames.pop()
        self.store.sync(self.frames)
        result = self.cli("unlock-autocad-recovery", "--window-id", item["window_id"],
                          "--request-id", "key2", "--target-token", item["recovery"]["target_token"])
        self.assertTrue(result["ok"])
        self.assertFalse((path / "toolkit-recovery.json").exists())

    def test_click_during_background_fence_consumes_only_same_proof(self):
        path = self.interrupt(2)
        token = self.cli()["windows"][1]["recovery"]["target_token"]
        def race(root, source, key, target):
            self.prepare(root, source, key, target)
            raise ValueError("DESKTOP_BUSY_OTHER_CLIENT")
        with patch("runtime.prepare_recovery", side_effect=race) as probe:
            result = self.cli("unlock-autocad-recovery", "--request-id", "key2", "--target-token", token)
        self.assertTrue(result["ok"])
        probe.assert_called_once()
        self.assertEqual(self.notifications, [(2, "recover", "toolkit-recover")])
        for _ in range(3):
            self.assertIsNone(self.cli()["windows"][1]["recovery"])
        self.assertFalse((path / "toolkit-recovery.json").exists())

    def test_click_waits_for_in_progress_fence_without_probing_twice(self):
        from autocad_channel import lease
        path = self.interrupt(2)
        token = self.cli()["windows"][1]["recovery"]["target_token"]
        self.prepare(self.root, None, "key2", token)
        held = threading.Event()
        release = threading.Event()
        def hold():
            with lease(path):
                held.set()
                release.wait(3)
        worker = threading.Thread(target=hold)
        worker.start()
        try:
            self.assertTrue(held.wait(2))
            with patch("runtime.time.sleep", side_effect=lambda _: (release.set(), worker.join(2))) as wait, \
                    patch("runtime.prepare_recovery") as probe:
                result = self.cli("unlock-autocad-recovery", "--request-id", "key2", "--target-token", token)
            wait.assert_called()
            probe.assert_not_called()
            self.assertTrue(result["ok"])
            self.assertFalse((path / "toolkit-recovery.json").exists())
        finally:
            release.set()
            worker.join(3)

    def test_poll_collision_at_confirm_rechecks_without_another_probe(self):
        self.interrupt(2)
        confirm = Channel.confirm
        calls = []
        def collide(channel, key, token):
            calls.append((key, token))
            if len(calls) == 1:
                raise RuntimeError("DESKTOP_BUSY_OTHER_CLIENT")
            return confirm(channel, key, token)
        with patch.object(Channel, "confirm", collide), patch("runtime.prepare_recovery", side_effect=self.prepare):
            self.assertTrue(self.cli("unlock-autocad-recovery", "--request-id", "key2")["ok"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(self.notifications, [(2, "recover", "toolkit-recover")])

    def test_failed_probe_cannot_clear_replacement_request(self):
        path = self.interrupt(2)
        def replace(*args):
            record = read(path / "toolkit-recovery.json")
            atomic(path / "toolkit-recovery.json", dict(record, request_id="replacement"))
            raise ValueError("DESKTOP_BUSY_OTHER_CLIENT")
        with patch("runtime.prepare_recovery", side_effect=replace), self.assertRaisesRegex(ValueError, "已變更"):
            self.cli("unlock-autocad-recovery", "--request-id", "key2")
        self.assertEqual(read(path / "toolkit-recovery.json")["request_id"], "replacement")

    def test_busy_and_stale_selection_never_unlock(self):
        path = self.interrupt(1)
        with self.assertRaises(ValueError):
            self.cli("unlock-autocad-recovery", "--target-token", "wrong")
        self.docs[1]["busy"] = True
        with self.assertRaisesRegex(ValueError, "忙碌"):
            self.cli("unlock-autocad-recovery")
        self.assertTrue((path / "toolkit-recovery.json").exists())
        self.assertEqual(self.cli("confirm-document"), {"ok":True})

    def test_legacy_root_belongs_only_to_its_original_frame(self):
        self.interrupt(2, root=True)
        a, b = self.cli()["windows"]
        self.assertIsNone(a["recovery"])
        self.assertEqual(b["recovery"]["request_id"], "key2")
        def reply(packet):
            key = packet["request_id"]
            atomic(self.base / "window-1" / f"autocad_mcp_result_{key}.json", dict(request_id=key, ok=True))
        channel = self.channel(self.root, lambda: {"window": a})
        self.assertTrue(asyncio.run(channel.dispatch("create-line", {}, reply, timeout=1))["ok"])

    def test_relay_follows_implicit_and_superseded_explicit_handles(self):
        other = self.frames.pop()
        window = self.store.sync(self.frames)[0]
        first = self.store.claim_window(window["window_id"], kind="autocad", owner_lock="mcp1")
        self.frames.append(other)
        self.store.sync(self.frames)
        self.store.claim_window(window["window_id"], kind="autocad", name="AutoCAD 01")
        self.interrupt(2)
        self.assertEqual(autocad_route(self.root, "mcp1", None).ipc, self.base / "window-1")
        self.assertEqual(autocad_route(self.root, "mcp2", first["id"]).ipc, self.base / "window-1")
