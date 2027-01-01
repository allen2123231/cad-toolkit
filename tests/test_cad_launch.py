from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'engine'))
import cad_launch


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='MCP 啟動 ');self.root=Path(self.temp.name)
    def tearDown(self):self.temp.cleanup()
    def test_discovery_visible_metadata_and_idle_owner(self):
        from autocad_channel import atomic, identity
        from window_store import Store
        frames = [dict(kind="autocad", pid=i, hwnd=i, processStart=1.0,
                       product="AutoCAD LT" if i == 2 else "AutoCAD", visible=i != 4)
                  for i in range(1, 5)]
        frames[2]["title"] = "Autodesk AutoCAD - [Start]"
        base = self.root/"ipc"
        for i in range(1, 4):
            doc = dict(id=str(i), name=f"{i}.dwg", path=f"D:/{i}.dwg", busy=False, dirty=False)
            atomic(base/f"toolkit-context-{i}.json", dict(schema=1, hwnd=i, guard_protocol=4,
                   product="acadlt" if i == 2 else "acad", document=doc))
        with (patch("window_scan.scan", side_effect=lambda: [dict(w) for w in frames]),
              patch("window_scan.valid", return_value=True), patch("cad_launch.processes", return_value=[1,2,3])):
            def discover():
                return cad_launch.list_managed_windows(self.root, "autocad")
            a, b, start = discover()
            self.assertEqual((a["window_name"], a["display_name"], a["document"], a["documentPath"]),
                             ("AutoCAD 01", "AutoCAD 01", "1.dwg", "D:/1.dwg"))
            self.assertFalse(a["bound"])
            self.assertIsNone(a["binding_label"])
            self.assertTrue(start["on_start_tab"])
            self.assertFalse(start["eligible"])
            self.assertIsNone(start["documentPath"])
            self.assertEqual(cad_launch.application_state(self.root, "autocad", "AutoCAD LT")["windows"], [b])
            store = Store(self.root)
            store.claim_window(a["window_id"], kind="autocad", name="AutoCAD 01", label="Draft")
            atomic(base/"window-1/toolkit-recovery.json", dict(request_id="old", frame=identity(a)))
            atomic(base/"window-1/pcad-pending.json", dict(request_id="old"))
            atomic(base/"window-2/autocad_mcp_cmd_live.json", {})
            a, b, _ = discover()
            self.assertTrue(a["bound"] and a["eligible"] and a["transferable_idle"] and a["recovery_pending"])
            self.assertFalse(a["busy"])
            self.assertNotIn("binding", a)
            self.assertEqual(a["binding_label"], "Draft")
            self.assertTrue(b["busy"])
            self.assertFalse(b["transferable_idle"] or b["recovery_pending"])
            with store.db() as db:
                db.execute("UPDATE bindings SET busy=1 WHERE active=1")
            self.assertTrue(discover()[0]["busy"])
            self.assertFalse(discover()[0]["transferable_idle"])
            atomic(base/"toolkit-recovery.json", dict(request_id="legacy", frame=identity(b)))
            self.assertTrue(discover()[1]["recovery_pending"])
            atomic(base/"window-1/toolkit-recovery.json", dict(request_id="old", frame=dict(identity(a), pid=99)))
            self.assertFalse(discover()[0]["recovery_pending"])

    def test_inventor_existing_automation_object_matches_only_its_frame(self):
        com, client = Mock(), Mock()
        frames = [dict(kind="inventor", pid=i, hwnd=i, processStart=1.0) for i in (1, 2)]
        app = client.GetActiveObject.return_value
        app.MainFrameHWND = 2
        app.ActiveDocument.DisplayName = "P.ipt"
        app.ActiveDocument.FullFileName = "D:/P.ipt"
        with (patch.dict(sys.modules, {"pythoncom":com, "win32com":Mock(client=client), "win32com.client":client}),
              patch("window_scan.valid", return_value=True), patch("window_scan.scan", return_value=frames)):
            first, second = cad_launch.list_managed_windows(self.root, "inventor")
            self.assertIsNone(first["document"])
            self.assertEqual((second["window_name"], second["document"], second["documentPath"]),
                             ("Inventor 02", "P.ipt", "D:/P.ipt"))
            client.Dispatch.assert_not_called()
            com.CoUninitialize.assert_called_once()

    def test_discovery_flags_bad_evidence_without_hiding_other_drawings(self):
        frames = [dict(kind="autocad", pid=i, hwnd=i, processStart=1.0) for i in (1, 2)]
        path = self.root / "ipc/window-1/toolkit-recovery.json"
        path.parent.mkdir(parents=True)
        path.write_text("{")
        with patch("window_scan.scan", return_value=frames):
            first, second = cad_launch.list_managed_windows(self.root, "autocad")
        self.assertTrue(first["busy"] and first["recovery_pending"])
        self.assertFalse(second["busy"] or second["recovery_pending"])
        self.assertEqual(path.read_text(), "{")

    def test_pending_rhino_with_no_visible_frames_does_not_recurse(self):
        from window_store import Store
        Store(self.root).request(kind="rhino")
        with patch("window_scan.scan", return_value=[]), patch("cad_launch.processes", return_value=[]):
            self.assertEqual(cad_launch.application_state(self.root, "rhino")["state"], "stopped")

    def test_only_use_matching_standard_autocad_shortcut(self):
        path = self.root / "acad.exe"
        cache = self.root / "UserDataCache"
        cache.mkdir()
        (self.root / "zh-TW").mkdir()
        args = ' /product ACAD /language "zh-TW"'
        self.assertEqual(cad_launch._shortcut_options(path, str(path), args, str(cache)),
                         (["/product", "ACAD", "/language", "zh-TW"], cache))
        for target, switches, cwd in [(path, args+" /b extra.scr", cache),
                                      (path, args, self.root), (self.root/"other.exe", args, cache)]:
            self.assertIsNone(cad_launch._shortcut_options(path, str(target), switches, str(cwd)))

    def test_explorer_broker_does_not_create_an_mcp_child(self):
        com,client,desktop = Mock(),Mock(),Mock()
        client.Dispatch.return_value.Windows.return_value.FindWindowSW.return_value = desktop
        desktop.FullName = 'C:/Windows/explorer.exe'
        with (patch.dict(sys.modules,{"pythoncom":com,"win32com":Mock(client=client),"win32com.client":client}),
              patch("cad_launch.processes",side_effect=[[10],[10,20]]),
              patch("cad_launch.time.sleep"), patch("cad_launch.subprocess.Popen") as child):
            pid = cad_launch._desktop_launch(["acad.exe","D:/test file.dwg"],cwd="D:/",previous=[10])
            self.assertEqual(pid,20)
            desktop.Document.Application.ShellExecute.assert_called_once_with(
                "acad.exe", '"D:/test file.dwg"', "D:/", "open", 1)
            child.assert_not_called()
            com.CoUninitialize.assert_called_once()

    def test_first_dwg_does_not_replace_live_document(self):
        path = self.root/"native.dwg"
        path.touch()
        with (patch("cad_launch.application_state",return_value=dict(state="window_open",windows=[{}],pids=[10])),
              patch("cad_launch._desktop_launch") as launch):
            result=cad_launch.ensure_started(self.root,"autocad","AutoCAD",drawing_path=str(path))
            self.assertEqual(result["state"],"needs_attention")
            launch.assert_not_called()

    def test_ai_uses_desktop_launch_settings(self):
        path = self.root / "acad.exe"
        env = {"SystemRoot": "C:/Windows"}
        switches = ["/product", "ACAD", "/language", "zh-TW"]
        directory = self.root / "UserDataCache"
        with (patch("cad_launch.application_state",return_value=dict(state="stopped",windows=[],pids=[])),
              patch("cad_launch.executable",return_value=path),
              patch("cad_launch._desktop_environment",return_value=env),
              patch("cad_launch._autocad_options",return_value=(switches,directory)),
              patch("cad_launch._desktop_launch",return_value=456) as spawn):
            cad_launch.ensure_started(self.root, "autocad", "AutoCAD")
            self.assertEqual(spawn.call_args.args[0], [str(path), *switches])
            self.assertEqual(spawn.call_args.kwargs["cwd"], str(directory))
            self.assertEqual(spawn.call_args.kwargs["previous"], [])
            self.assertFalse({"stdin", "stdout", "stderr"} & spawn.call_args.kwargs.keys())

    def test_second_instance_guard_and_drawing(self):
        exe = self.root / "acad.exe"
        dwg = self.root / "review copy.dwg"
        dwg.touch()
        first = dict(pid=10, processStart=1, hwnd=12, executable=str(exe))
        state = dict(state="window_open",windows=[first],pids=[10])
        with (patch("cad_launch.application_state",return_value=state),
              patch("cad_launch.executable",return_value=exe),
              patch("cad_launch.processes",return_value=[10]),
              patch("window_scan.valid",return_value=True), patch("window_scan.api"),
              patch("cad_launch._desktop_environment",return_value={"TEST":"clean"}),
              patch("cad_launch._desktop_launch",return_value=20) as spawn):
            def start():
                return cad_launch.ensure_started(self.root,"autocad",second_instance=True,drawing_path=str(dwg))
            self.assertEqual(start()["pid"],20)
            self.assertEqual(spawn.call_args.args[0],[str(exe),str(dwg)])
            self.assertEqual(spawn.call_args.kwargs["previous"],[10])
            self.assertEqual(start()["state"],"starting")
            state["pids"].append(20)
            self.assertEqual(start()["state"],"starting")
            state["windows"].append(dict(pid=20))
            self.assertEqual(start()["state"],"needs_attention")
            self.assertEqual(cad_launch.ensure_started(self.root,"autocad",second_instance=True),state)
            spawn.assert_called_once()

    def test_second_rejects_lt_missing_first_and_script(self):
        with patch("cad_launch.subprocess.Popen") as spawn:
            with self.assertRaises(ValueError):
                cad_launch.ensure_started(self.root,"autocad","AutoCAD LT",second_instance=True)
            with self.assertRaises(ValueError):
                cad_launch.ensure_started(self.root,"autocad",second_instance=True,drawing_path="a.scr")
            with patch("cad_launch.application_state",return_value=dict(state="stopped",windows=[],pids=[])):
                self.assertEqual(cad_launch.ensure_started(self.root,"autocad",second_instance=True)["state"],"needs_attention")
            spawn.assert_not_called()

    def test_first_start_explicitly_shows_interactive_cad_and_does_not_spawn_twice(self):
        state={'state':'stopped','pids':[],'windows':[]}
        with patch('cad_launch.application_state',return_value=state),patch('cad_launch.executable',return_value=Path('C:/CAD/Rhino.exe')),patch('cad_launch.subprocess.Popen',return_value=Mock(pid=123)) as spawn:
            first=cad_launch.ensure_started(self.root,'rhino');second=cad_launch.ensure_started(self.root,'rhino')
        self.assertEqual(first['state'],'starting');self.assertEqual(second['state'],'starting')
        self.assertEqual(spawn.call_count,1)
        self.assertEqual(spawn.call_args.kwargs['startupinfo'].wShowWindow,1)
        self.assertNotIn('creationflags',spawn.call_args.kwargs)
    def test_hidden_main_frame_is_restored_without_another_process(self):
        frame={'hwnd':100,'pid':10}
        with patch('cad_launch.application_state',return_value={'state':'hidden','windows':[frame],'pids':[10]}),patch('window_scan.locate') as show,patch('cad_launch.subprocess.Popen') as spawn:
            value=cad_launch.ensure_started(self.root,'autocad')
        show.assert_called_once_with(frame);spawn.assert_not_called();self.assertEqual(value['state'],'starting')
    def test_existing_startup_or_license_wait_never_creates_a_duplicate(self):
        for state in ('starting','needs_attention'):
            with self.subTest(state=state),patch('cad_launch.application_state',return_value={'state':state,'windows':[],'pids':[10]}),patch('cad_launch.subprocess.Popen') as spawn:
                self.assertEqual(cad_launch.ensure_started(self.root,'inventor')['state'],state);spawn.assert_not_called()
    def test_wait_observes_visible_frame_instead_of_process_only(self):
        with patch('cad_launch.application_state',side_effect=[{'state':'starting'},{'state':'window_open'}]),patch('cad_launch.time.sleep'):
            self.assertEqual(cad_launch.wait_for_application(self.root,'rhino',5)['state'],'window_open')
    def test_missing_application_is_reported_without_creating_a_process(self):
        with patch('cad_launch.application_state',return_value={'state':'stopped','windows':[],'pids':[]}),patch('cad_launch.executable',return_value=None),patch('cad_launch.subprocess.Popen') as spawn:
            value=cad_launch.ensure_started(self.root,'inventor')
        self.assertEqual(value['state'],'not_installed');spawn.assert_not_called()


if __name__=='__main__':unittest.main()
