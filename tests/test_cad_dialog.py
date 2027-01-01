"""Exercise dialog policy, owner routing and packaged NDJSON without a live CAD desktop."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ENGINE = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE))
import cad_dialog as cad
import history
import rhino_router
from autocad_channel import Channel, atomic, read
from probe import Client


FRAME = dict(kind="autocad", pid=431, processStart=150.125, hwnd=781, window_name="AutoCAD 01")


def modal(title="Proxy Information", buttons=("OK",), token="current", **kwargs):
    return dict(ok=True, found=True, dialog=dict(title=title, dialog_token=token, buttons=list(buttons), **kwargs))


class PolicyTests(unittest.TestCase):
    def test_protected_and_confirmation_tiers_override_low_risk_signals(self):
        for category, tier, message in [
            ("unsaved_changes", 3, "Save changes to path.shx?"),
            ("unsaved_changes", 3, "是否儲存變更？"),
            ("unsaved_changes", 3, "是否保存对 A 的修改？"),
            ("licensing_or_signin", 3, "Autodesk 帳號 登入"),
            ("licensing_or_signin", 3, "SIGN IN to check license"),
            ("security_plugin_load", 2, "未签名的外掛"),
            ("file_overwrite", 2, "檔案已存在，是否覆寫？"),
            ("drawing_recovery", 2, "圖面復原"),
            ("readonly_in_use", 2, "Currently in use"),
            ("rhino_import_options", 2, "导入选项 Units and tolerance"),
        ]:
            with self.subTest(category=category, message=message):
                buttons = ["Yes", "No", "Cancel", "Ignore SHX"]
                if tier == 3:
                    buttons.append("Load Once")
                policy = cad.classify_dialog(dict(title="Foreign DWG", messages=[message], buttons=buttons))
                self.assertEqual((policy["category"], policy["risk_tier"]), (category, tier))
                self.assertEqual(policy["requires_user_confirmation"], tier == 2)
                self.assertEqual(policy["blocked"], tier == 3)
                self.assertFalse(policy["auto_dismiss_allowed"])
                self.assertIsNone(policy["recommended_action"])

    def test_button_only_security_and_unknown(self):
        for button in ("永遠載入", "加载一次", "Always Load"):
            policy = cad.classify_dialog(dict(title="Missing SHX", buttons=["Ignore", button]))
            self.assertEqual(policy["category"], "security_plugin_load")
        policy = cad.classify_dialog(dict(title="Notice", buttons=["OK"]))
        self.assertEqual(policy["category"], "unknown_dialog")
        self.assertEqual(policy["risk_tier"], 2)
        self.assertTrue(policy["requires_user_confirmation"])
        self.assertFalse(policy["auto_dismiss_allowed"])

    def test_recommend_exact_visible_labels_only(self):
        for category, title, button in [
            ("foreign_dwg", "外來 DWG", "繼續開啟 DWG(&C)"),
            ("foreign_dwg", "Not created by an Autodesk application", "Continue opening DWG"),
            ("foreign_dwg", "外部 DWG", "继续打开"),
            ("unresolved_xref", "找不到參考檔", "忽略未解析的參考"),
            ("unresolved_xref", "Unresolved reference", "Ignore unresolved references"),
            ("proxy_information", "代理信息", "确定"),
            ("rhino_missing_texture", "遺失貼圖", "略過"),
            ("rhino_missing_texture", "Missing Image", "Continue"),
            ("missing_shx", "遺失的 SHX", "忽略遺失的 SHX 檔案"),
            ("missing_shx", "Missing SHX", "Ignore the missing SHX files"),
        ]:
            with self.subTest(title=title):
                policy = cad.classify_dialog(dict(title=title, buttons=["Cancel", button]))
                self.assertEqual((policy["risk_tier"], policy["category"]), (1, category))
                self.assertTrue(policy["auto_dismiss_allowed"])
                self.assertFalse(policy["requires_user_confirmation"])
                self.assertFalse(policy["blocked"])
                self.assertEqual(policy["recommended_action"], dict(button=button, selection=None))
                self.assertIsNone(cad.classify_dialog(dict(title=title, buttons=["Cancel"]))["recommended_action"])

    def test_shx_list_and_task_dialog(self):
        self.assertIsNone(cad.classify_dialog(dict(title="Foreign DWG",
                          buttons=["Do not continue opening DWG"]))["recommended_action"])
        for item in ("chineset.shx", r"C:\Fonts\CHINESET.SHX", "ChineseT.shx (Traditional)"):
            dialog = dict(title="指定字型", list_items=["other.shx", item], buttons=["忽略", "確定(&O)"])
            self.assertEqual(cad.classify_dialog(dialog)["recommended_action"], dict(button="確定(&O)", selection=item))
        for items, buttons in [
            (["chineset.shx.bak"], ["Ignore", "OK"]),
            (["chineset.shx"], ["Ignore", "Cancel"]),
            ([], ["Specify a replacement for each SHX"]),
        ]:
            self.assertIsNone(cad.classify_dialog(dict(list_items=items, buttons=buttons, title="Missing SHX"))["recommended_action"])
        policy = cad.classify_dialog(dict(buttons=["為每個 SHX 檔指定替代", "忽略遺失的 SHX 檔案"], list_items=[]))
        self.assertEqual(policy["recommended_action"]["button"], "忽略遺失的 SHX 檔案")
        self.assertIn("忽略", policy["reason"])


class DialogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "ui-state.json"

    def respond(self, runner, **kwargs):
        return cad.respond_dialog(self.root, FRAME, dialog_token="current", button="OK", runner=runner, **kwargs)

    def test_settings_and_opt_out_before_inspection(self):
        for data in ("", "{bad", "null", '["unused"]'):
            self.state.write_text(data)
            self.assertEqual(cad.dialog_settings(self.root),
                             dict(auto_dismiss_low_risk=True, default_shx_font="chineset.shx"))
        self.state.write_text('{"AutoDismissLowRiskDialogs":false}', encoding="utf-8-sig")
        runner = Mock()
        self.assertIsNone(cad.auto_dismiss_if_allowed(self.root, FRAME, runner))
        runner.assert_not_called()

    def test_cli_contract_and_configured_font(self):
        atomic(self.state, dict(DefaultShxFont="other.shx"))
        live = modal("Select Font", list_items=["chineset.shx", "Other.SHX"])
        runner = Mock(side_effect=[json.dumps(live), live, dict(ok=True, method="uia_invoke")])
        inspection = cad.inspect_dialog(self.root, FRAME, runner)
        self.assertEqual(inspection["settings"]["default_shx_font"], "other.shx")
        self.assertEqual(inspection["window_name"], "AutoCAD 01")
        self.assertEqual(inspection["classification"]["recommended_action"]["selection"], "Other.SHX")
        answer = self.respond(runner, selection="Other.SHX", checkboxes={"選項 A": True, "B": False})
        self.assertEqual(answer["dialog_title"], "Select Font")
        self.assertEqual(answer["classification"]["category"], "missing_shx")
        prefix = [str(self.root / "McpToolkit.exe"), "--cad-dialog"]
        target = ["--pid", "431", "--process-start", "150.125", "--owner-hwnd", "781"]
        self.assertEqual([c.args[0] for c in runner.call_args_list], [
            prefix + ["inspect"] + target, prefix + ["inspect"] + target,
            prefix + ["respond"] + target + ["--dialog-token", "current", "--button", "OK",
                                            "--selection", "Other.SHX", "--checkbox", "選項 A=true", "--checkbox", "B=false"]])

    def test_live_token_and_policy_gates(self):
        for live, code in [
            (dict(ok=True, found=False, dialog=None), "DIALOG_CHANGED"),
            (modal(token="new"), "DIALOG_CHANGED"),
            (modal("尚未儲存"), "DIALOG_AUTOMATION_BLOCKED"),
            (modal("Autodesk Account"), "DIALOG_AUTOMATION_BLOCKED"),
            (dict(ok=False, code="TARGET_PROCESS_MISMATCH", error="gone"), "TARGET_PROCESS_MISMATCH"),
        ]:
            runner = Mock(return_value=live)
            self.assertEqual(self.respond(runner, confirmed_by_user=True)["code"], code)
            self.assertEqual(runner.call_count, 1)
        for title in ("Unsigned file", "Unknown"):
            for confirmed in (False, 1, "true", "false"):
                runner = Mock(return_value=modal(title))
                value = self.respond(runner, confirmed_by_user=confirmed)
                self.assertEqual(value["code"], "DIALOG_CONFIRMATION_REQUIRED_IN_CHAT")
                self.assertEqual(value["dialog"]["title"], title)
                self.assertEqual(value["classification"]["risk_tier"], 2)
                self.assertEqual(runner.call_count, 1)
            runner = Mock(side_effect=[modal(title), dict(ok=True, method="uia_invoke")])
            self.assertTrue(self.respond(runner, confirmed_by_user=True)["ok"])
            self.assertEqual(runner.call_count, 2)

    def test_native_failures_do_not_claim_success(self):
        with patch("cad_dialog.subprocess.run", return_value=subprocess.CompletedProcess(
                [], 1, b'{"ok":false,"code":"TARGET_PROCESS_MISMATCH","error":"gone"}')):
            self.assertEqual(cad.inspect_dialog(self.root, FRAME)["code"], "TARGET_PROCESS_MISMATCH")
        for runner in (Mock(return_value=b"bad json"), Mock(return_value=modal(messages=[None])),
                       Mock(return_value=modal("Missing SHX", ["Ignore"], list_items="wrong format")),
                       Mock(return_value=dict(ok=True, found="false")), Mock(side_effect=FileNotFoundError()),
                       Mock(side_effect=subprocess.TimeoutExpired("inspect", 8))):
            self.assertIsNone(cad.auto_dismiss_if_allowed(self.root, FRAME, runner))

    def test_automatic_dismissal_reinspects_and_reports_only_success(self):
        live = modal("Select font", list_items=["chineset.shx"])
        for follow_up in (modal(token="changed"), modal("Security"), modal("Sign in")):
            runner = Mock(side_effect=[live, follow_up])
            self.assertIsNone(cad.auto_dismiss_if_allowed(self.root, FRAME, runner))
            self.assertEqual(runner.call_count, 2)
        for first in (modal("Unknown"), modal("License"), modal("Select font"), dict(ok=True, found=False)):
            runner = Mock(return_value=first)
            self.assertIsNone(cad.auto_dismiss_if_allowed(self.root, FRAME, runner))
            self.assertEqual(runner.call_count, 1)
        runner = Mock(side_effect=[live, live, dict(ok=False, code="CONTROL_NOT_FOUND")])
        self.assertIsNone(cad.auto_dismiss_if_allowed(self.root, FRAME, runner))
        runner = Mock(side_effect=[live, live, dict(ok=True)])
        self.assertEqual(cad.auto_dismiss_if_allowed(self.root, FRAME, runner),
                         dict(title="Select font", category="missing_shx", action=dict(button="OK", selection="chineset.shx")))
        self.assertEqual(runner.call_args.args[0][-2:], ["--selection", "chineset.shx"])


class OpenTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_observes_only_disabled_owner_with_throttle_cap_and_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            destination = root / "A.dwg"
            destination.touch()
            doc = dict(id="original", path="", busy=False)
            channel = Channel(root, lambda: [FRAME], lambda f: dict(
                document=dict(doc), guard_protocol=4, verified_drawing_open=1))
            clock = Mock()
            clock.time.return_value = 123.0
            ticks = 0
            clock.monotonic.side_effect = lambda: ticks / 10
            checks = []
            summary = dict(category="proxy_information", title="代理資訊", action=dict(button="確定"))

            def dismiss(root_arg, frame):
                self.assertEqual((root_arg, frame), (root, FRAME))
                checks.append(ticks)
                return summary if len(checks) in (1, 3) else None

            async def tick(seconds):
                nonlocal ticks
                ticks += 1
                if ticks == 140:
                    key = read(channel.pending)["request_id"]
                    doc.update(id="opened", path=str(destination))
                    atomic(channel.ipc / f"toolkit-opened-{key}.json",
                           dict(request_id=key, document_id="original", phase="opened_document"))

            with patch("autocad_channel.time", clock), patch("autocad_channel.asyncio.sleep", tick), \
                    patch("autocad_channel.window_enabled", side_effect=lambda frame: ticks < 5 or ticks >= 140), \
                    patch.object(cad, "auto_dismiss_if_allowed", side_effect=dismiss):
                result = await channel.dispatch("drawing-open", {"path": str(destination)}, lambda request: None, timeout=20)
            self.assertTrue(result["ok"])
            self.assertEqual(len(checks), 12)
            self.assertEqual(checks[0], 5)
            self.assertTrue(all(b - a >= 8 for a, b in zip(checks, checks[1:])))
            self.assertEqual(result["dismissed_dialogs"], [summary, summary])
            self.assertEqual(result["payload"]["dismissed_dialogs"], [summary, summary])
            self.assertEqual(read(channel.ipc / "pcad-receipts" / (result["request_id"] + ".json")), result)

    async def test_native_write_failure_never_clicks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            destination = root / "test.dwg"
            destination.touch()
            channel = Channel(root, lambda: [FRAME], lambda f: dict(
                document=dict(id="A", busy=False), guard_protocol=4, verified_drawing_open=1))

            def read_mail(path, default=None):
                if path.name.startswith("toolkit-receipt-"):
                    return dict(request_id=read(channel.pending)["request_id"], phase="result_write_failed")
                return read(path, default)

            with patch("autocad_channel.read", read_mail), patch("autocad_channel.window_enabled", return_value=False), \
                    patch.object(cad, "auto_dismiss_if_allowed") as dismiss:
                result = await channel.dispatch("drawing-open", {"path": str(destination)}, lambda request: None, timeout=1)
            self.assertEqual(result["code"], "NATIVE_RESULT_WRITE_FAILED")
            dismiss.assert_not_called()


class RoutingTests(unittest.TestCase):
    def test_bound_target_never_falls_through_to_another_or_recycled_window(self):
        from relay import autocad_binding_id
        from window_store import Store
        with tempfile.TemporaryDirectory() as temp, patch.object(cad, "inspect_dialog", return_value=dict(ok=True)) as inspect:
            store = Store(temp)
            with store.db() as db:
                db.execute("INSERT INTO requests(id, state, created, binding_id, owner_lock) "
                           "VALUES ('req', 'bound', 1, 'active', 'mine'), ('req2', 'bound', 2, 'other', 'theirs')")
            self.assertEqual(autocad_binding_id(store, "mine", None), "active")
            self.assertEqual(autocad_binding_id(store, "new", "selected"), "selected")
            original = dict(FRAME, window_id="a")
            other = dict(FRAME, window_id="b", hwnd=99, window_name="AutoCAD 02")
            binding = dict(window_id="a", window=original)
            for frames in ([other], [dict(original, processStart=999)], [dict(original, pid=17)]):
                answer = cad.call_tool(temp, "inspect_cad_dialog", {}, frames, binding=binding)
                self.assertEqual(answer["code"], "BINDING_DISCONNECTED")
            inspect.assert_not_called()
            cad.call_tool(temp, "inspect_cad_dialog", {}, [other, original], binding=binding)
            inspect.assert_called_once_with(temp, original)

    def test_packaged_relay_intercepts_during_recovery_for_autocad_and_inventor(self):
        from manager import mcp_env, plugin_files
        child = """import json,sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request: continue
    assert request["method"] in ("initialize", "tools/list"), "unexpected forwarding"
    answer = {"tools":[]} if request["method"] == "tools/list" else {"serverInfo":{}}
    print(json.dumps(dict(id=request["id"],jsonrpc="2.0",result=answer)),flush=True)
"""
        wrapper = """import sys
sys.path.insert(0,sys.argv[1])
import cad_dialog, window_scan, relay
from pathlib import Path
kind = sys.argv[2]
window_scan.scan = lambda: [dict(kind=kind, pid=i, hwnd=i, processStart=123.) for i in [41,42]]
def native(root, frame, operation, runner, extra=()):
    assert frame["hwnd"] == 42
    if operation == "inspect":
        return dict(ok=True, found=True, dialog=dict(dialog_token="live", title="Unsigned", buttons=["Load Once"]))
    assert extra == ["--dialog-token","live","--button","Load Once"]
    return dict(ok=True,method="uia_invoke")
cad_dialog._invoke = native
sys.exit(relay.run(Path.cwd(), kind, [sys.executable, "-I", "-c",sys.argv[3]]))
"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            plugin = root / "marketplace/plugins/cad-toolkit"
            cmd = [sys.executable, "-c", child]
            plugin_files(plugin, ENGINE.parent / "plugins/cad-toolkit", {"autocad": cmd, "inventor": cmd},
                         "test", mcp_env(root), history_root=root)
            tools = plugin / "tools"
            self.assertEqual((tools / "cad_dialog.py").read_bytes(), (ENGINE / "cad_dialog.py").read_bytes())
            barrier = root / "ipc/window-42/toolkit-recovery.json"
            atomic(barrier, dict(request_id="old"))
            atomic(root / "ipc/toolkit-context-42.json", dict(schema=1, hwnd=42, product="acad", guard_protocol=4,
                   document=dict(id="a", name="A.dwg", busy=True, dirty=False)))
            for component, target in (("autocad", "AutoCAD 02"), ("inventor", "Inventor 02")):
                with self.subTest(component=component), Client(
                        [sys.executable, "-I", "-c", wrapper, str(tools), component, child], cwd=root, timeout=6) as client:
                    instructions = client.initialize()["instructions"]
                    for word in (*cad.TOOL_NAMES, "Tier 1", "Tier 2", "Tier 3"):
                        self.assertIn(word, instructions)
                    listed = {tool["name"]: tool for tool in client.request("tools/list")["tools"]}
                    self.assertTrue(listed["inspect_cad_dialog"]["annotations"]["readOnlyHint"])
                    self.assertFalse(listed["respond_cad_dialog"]["annotations"]["readOnlyHint"])
                    self.assertEqual(listed["respond_cad_dialog"]["inputSchema"]["required"], ["dialog_token", "button"])
                    with self.assertRaisesRegex(RuntimeError, "SELECT_TARGET"):
                        client.call("inspect_cad_dialog")
                    live = client.call("inspect_cad_dialog", {"window_name": target})
                    self.assertEqual(live["window_name"], target)
                    args = dict(window_name=target, button="Load Once", dialog_token=live["dialog"]["dialog_token"])
                    with self.assertRaisesRegex(RuntimeError, "DIALOG_CONFIRMATION_REQUIRED_IN_CHAT"):
                        client.call("respond_cad_dialog", dict(args, risk_tier=1))
                    self.assertTrue(client.call("respond_cad_dialog", dict(args, confirmed_by_user=True))["ok"])
                self.assertEqual(read(barrier), dict(request_id="old"))
                receipts = [r for r in history.recent(root) if r["component"] == component]
                self.assertCountEqual([(r["tool"], r["outcome"]) for r in receipts],
                                      [(name, status) for name in cad.TOOL_NAMES for status in ("failed", "succeeded")])

    def test_rhino_named_bound_sole_and_ambiguous_without_worker_lock(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(rhino_router, "Client"), \
                patch.object(rhino_router, "list_managed_windows") as windows, \
                patch.object(rhino_router, "window_lock", side_effect=AssertionError("locked")), \
                patch.object(cad, "_invoke") as native:
            router = rhino_router.Router(temp, [])
            self.assertIn("respond_cad_dialog", rhino_router.INSTRUCTIONS)
            for tool in rhino_router.TOOLS:
                if tool["name"] in cad.TOOL_NAMES:
                    self.assertIn("binding_id", tool["inputSchema"]["properties"])
            first, second = [dict(FRAME, kind="rhino", window_name=f"Rhino 0{i}", window_id=str(i), hwnd=i)
                             for i in (1, 2)]
            windows.return_value = [first, second]
            native.return_value = modal()
            self.assertTrue(router.call("inspect_cad_dialog", {})["isError"])
            native.assert_not_called()
            self.assertFalse(router.call("inspect_cad_dialog", dict(window_name="Rhino 02"))["isError"])
            self.assertEqual(native.call_args.args[1], second)
            binding = dict(window_id="1", window=first, busy=999)
            with patch.object(router.store, "binding", return_value=binding):
                self.assertTrue(router.call("inspect_cad_dialog", dict(binding_id="a", window_name="Rhino 02"))["isError"])
                native.side_effect = [modal(), dict(ok=True)]
                response = router.call("respond_cad_dialog", dict(binding_id="a", dialog_token="current", button="OK"))
                self.assertFalse(response["isError"])
                self.assertEqual(native.call_args.args[1], first)
            windows.return_value = [second]
            native.side_effect = None
            self.assertFalse(router.call("inspect_cad_dialog", {})["isError"])
            self.assertEqual(native.call_args.args[1], second)
            self.assertFalse(router.clients)
            self.assertCountEqual([r["outcome"] for r in history.recent(temp)], ["failed"] * 2 + ["succeeded"] * 3)
