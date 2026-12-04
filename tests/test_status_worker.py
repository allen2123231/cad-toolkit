import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
from status_worker import Worker
import runtime

ENGINE = Path(__file__).resolve().parents[1] / "engine"


class StatusWorkerTests(unittest.TestCase):
    def test_mcp_health_connection_is_reused_but_changed_source_is_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "mcp.py"
            fixture.write_text("import json,sys,os\nfor line in sys.stdin:\n r=json.loads(line)\n if 'id' not in r: continue\n value={'backend':'file_ipc','hwnd':os.getpid()} if r.get('params',{}).get('name')=='system' else {}\n print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':{'structuredContent':value}}),flush=True)\n")
            previous = runtime._workers
            runtime._workers = {}
            try:
                source = {"command": [sys.executable, str(fixture)]}
                first = runtime.probe(source, "autocad", directory)
                second = runtime.probe(source, "autocad", directory)
                self.assertEqual(first, second)
                source["command"].append("changed-source")
                third = runtime.probe(source, "autocad", directory)
                self.assertNotEqual(first["bridge_hwnd"], third["bridge_hwnd"])
                self.assertEqual(third["code"], "READY")
            finally:
                runtime.close_workers()
                runtime._workers = previous

    def test_reuses_process_and_rejects_actions_without_creating_state(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"; config.write_text("")
            worker = Worker([sys.executable, str(ENGINE / "runtime.py"), "worker",
                             "--root", directory, "--config", str(config)])
            try:
                worker.request({"action": "scan"})
                pid = worker.process.pid
                worker.request({"action": "scan"})
                self.assertEqual(worker.process.pid, pid)
                result = worker.request({"action": "status", "arguments": ["autocad", "background"]})
                self.assertEqual((result["id"], result["code"]), ("autocad", "NOT_INSTALLED"))
                self.assertEqual(worker.request({"action": "history"}), [])
                with self.assertRaisesRegex(RuntimeError, "唯讀"):
                    worker.request({"action": "status", "arguments": ["autocad", "open-cad"]})
                with self.assertRaisesRegex(RuntimeError, "唯讀"):
                    worker.request({"action": "open-cad", "arguments": ["--kind", "rhino"]})
                self.assertIsNone(worker.process)
                self.assertFalse((Path(directory) / "launches.json").exists())
            finally:
                worker.close()

    def test_autocad_background_never_uses_com_or_mcp_probe(self):
        source = {"python": sys.executable, "managed": True, "enabled": True, "command": ["fixture"]}
        for product in ("AutoCAD", "AutoCAD LT"):
            frame = {"kind": "autocad", "product": product, "pid": 42, "hwnd": 19, "processStart": 123}
            context = {"hwnd": 19, "version": "26", "document": {"name": "Fixture.dwg"}}
            with (patch("autocad_channel.local_channel") as channel,
                  patch.object(runtime, "version", return_value="3.2.0"),
                  patch.object(runtime, "native", side_effect=AssertionError("unexpected COM call")) as native,
                  patch.object(runtime, "probe", side_effect=AssertionError("unexpected CAD command")) as probe):
                monitor = channel.return_value
                monitor.snapshot.return_value = {}
                for error, code in ((None, "BRIDGE_OBSERVED"), ("CAD_BUSY", "BUSY"),
                                    ("BRIDGE_UPDATE_REQUIRED", "BRIDGE_NOT_CONNECTED")):
                    monitor.target.return_value = (frame, context, error)
                    result = runtime.row("autocad", source, [42], ".", {}, {}, [frame], background=True)
                    self.assertEqual(result["code"], code)
                    self.assertIsNone(result["document"])
                self.assertEqual(runtime.visible_status(
                    {"id": "autocad", "code": "BRIDGE_OBSERVED", "verified_windows": [runtime.window_identity(frame)]},
                    [], []
                )["code"], "CAD_NOT_RUNNING")
                monitor.snapshot.return_value = {"recovery": {"request_id": "fixture"}}
                self.assertEqual(runtime.row("autocad", source, [42], ".", {}, {}, [frame], background=True)["code"],
                                 "RECOVERY_REQUIRED")
                monitor.state.assert_not_called()
                native.assert_not_called()
                probe.assert_not_called()

    def test_timeout_and_dead_process_are_not_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "fixture.py"
            fixture.write_text("import json,sys,time,os\nfor line in sys.stdin:\n r=json.loads(line)\n if r['params']=='hang': time.sleep(60)\n print(json.dumps({'id':r['id'],'result':os.getpid()}),flush=True)\n")
            worker = Worker([sys.executable, str(fixture)])
            try:
                first = worker.request("ping")
                with self.assertRaises(TimeoutError):
                    worker.request("hang", timeout=.1)
                self.assertIsNone(worker.process)
                second = worker.request("ping")
                self.assertNotEqual(first, second)
                worker.process.kill(); worker.process.wait()
                self.assertNotEqual(second, worker.request("ping"))
            finally:
                worker.close()

    def test_snapshot_reuses_row_workers_and_eof_closes_children(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"; config.write_text("")
            worker = Worker([sys.executable, str(ENGINE / "runtime.py"), "worker",
                             "--root", directory, "--config", str(config)])
            try:
                for _ in range(2):
                    result = worker.request({"action": "snapshot"})
                    self.assertEqual({r["code"] for r in result["rows"]}, {"NOT_INSTALLED"})
                    self.assertEqual(len(result["rows"]), 3)
                process = worker.process
                # Graceful stdin EOF must release nested workers without taskkill.
                process.stdin.close(); process.wait(timeout=10)
                self.assertEqual(process.returncode, 0)
            finally:
                worker.close()

    def test_timed_out_cad_row_recovers_without_replacing_siblings(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "status_fixture.py"
            fixture.write_text(
                "import json,os,sys,time\n"
                "kind=sys.argv[1]\n"
                "for line in sys.stdin:\n"
                " r=json.loads(line)\n"
                " if r['params']['source'].get('hang'): time.sleep(60)\n"
                " print(json.dumps({'id':r['id'],'result':{'id':kind,"
                "'code':'CAD_NOT_RUNNING','worker_pid':os.getpid()}}),flush=True)\n",
                encoding="utf-8")
            workers = {kind: Worker([sys.executable, str(fixture), kind]) for kind in runtime.NAMES}
            sources = {kind: {"managed": True} for kind in runtime.NAMES}

            class ShortDeadline:
                def __init__(self, worker):
                    self.worker = worker

                def request(self, data, timeout):
                    return self.worker.request(data, timeout=0.3 if data["source"].get("hang") else 10)

            def check_snapshot():
                return {row["id"]: row for row in runtime.snapshot(directory, None, {})["rows"]}

            try:
                with (patch.object(runtime, "_workers", {}),
                      patch.object(runtime, "diagnostic_worker",
                                   side_effect=lambda key, cmd: ShortDeadline(workers[key.split(":")[1]])),
                      patch.object(runtime, "discover", return_value=sources),
                      patch.object(runtime, "running_processes", return_value={k: [] for k in runtime.NAMES}),
                      patch.object(runtime.window_scan, "scan", return_value=[])):
                    before = check_snapshot()
                    sources["autocad"]["hang"] = True
                    fault = check_snapshot()
                    self.assertEqual(fault["autocad"]["code"], "CHECK_TIMEOUT")
                    del sources["autocad"]["hang"]
                    after = check_snapshot()
                    self.assertEqual(after["autocad"]["code"], "CAD_NOT_RUNNING")
                    self.assertNotEqual(after["autocad"]["worker_pid"], before["autocad"]["worker_pid"])
                    for kind in ("rhino", "inventor"):
                        self.assertEqual(before[kind], fault[kind])
                        self.assertEqual(before[kind], after[kind])
            finally:
                for worker in workers.values():
                    worker.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows Toolhelp")
    def test_native_process_scan_is_live_without_tasklist(self):
        from unittest.mock import patch
        with patch("runtime.subprocess.run", side_effect=AssertionError("No child process expected")):
            result = runtime.running_processes()
        self.assertEqual(set(result), set(runtime.NAMES))
        self.assertTrue(all(isinstance(pid, int) for values in result.values() for pid in values))
