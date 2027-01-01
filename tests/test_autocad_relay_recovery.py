"""End-to-end NDJSON checks: recovery must not stall the MCP front door."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ENGINE=Path(__file__).resolve().parents[1]/'engine'
sys.path.insert(0,str(ENGINE))
from autocad_channel import atomic, read
from probe import Client


class RelayRecoveryTests(unittest.TestCase):
    def test_packaged_relay_read_fence_unlock_and_no_replay(self):
        import history
        from manager import mcp_env, plugin_files
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin = root / "marketplace/plugins/cad-toolkit"
            child = root / "child.py"
            child.write_text('''import sys, json
from pathlib import Path
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "initialize":
        result = {"serverInfo":{"name":"fixture","version":"1"}}
    elif m["method"] == "tools/list":
        result = {"tools":[]}
    else:
        p = m["params"]
        name = p["name"] + "." + p["arguments"]["operation"]
        with Path("forwarded").open("a") as log:
            print(name, file=log)
        result = {"structuredContent":{"name":name, "file":"A.dwg", "count":1}}
    print(json.dumps({"jsonrpc":"2.0","id":m["id"],"result":result}), flush=True)
''', encoding="utf8")
            cmd = [sys.executable, str(child)]
            plugin_files(plugin, ENGINE.parent/"plugins/cad-toolkit", {"autocad":cmd},
                         "test", mcp_env(root), history_root=root)
            tools = plugin / "tools"
            # Isolated mode prevents any checkout or PYTHONPATH fallback. Only the OS
            # window enumeration and AutoCAD's native acknowledgement are simulated.
            wrapper = root / "wrapper.py"
            wrapper.write_text('''import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import relay, autocad_recover, autocad_setup, autocad_review, autocad_session, window_scan
from autocad_channel import atomic, read
from unittest.mock import Mock
root = Path.cwd()
frame = dict(pid=42, hwnd=42, processStart=1.0, product="AutoCAD", kind="autocad")
window_scan.scan = lambda **kw: [dict(frame)]
window_scan.api = lambda: (Mock(), None)
window_scan.autocad_mdi_client = lambda frame: 43
import autocad_channel
original = autocad_channel.local_channel
def fake_channel(*args, **kw):
    channel = original(*args, **kw)
    channel.alive = lambda f: True
    return channel
autocad_channel.local_channel = fake_channel
def sender(base, result):
    class Native:
        def _post_text(self, text):
            assert text == "(c:mcp-recover)"
            directory = root/"ipc/window-42"
            packet, = [read(p) for p in directory.glob("autocad_mcp_recover_*.json")]
            assert packet["access"] == "recover" and packet["command"] == "toolkit-recover"
            key = packet["params"]["fence_request_id"]
            probe = packet["request_id"]
            with (root/"notices").open("a") as log:
                print(text, file=log)
            atomic(directory/f"toolkit-revoked-{key}.json", dict(request_id=key, probe_id=probe))
            atomic(directory/f"autocad_mcp_result_{probe}.json", dict(ok=True, request_id=probe,
                   payload=dict(fenced_request_id=key, document_id=packet["toolkit_document"], probe_id=probe)))
    return Native
autocad_recover.guarded_backend = sender
sys.exit(relay.run(root, "autocad", sys.argv[2:]))
''', encoding="utf8")
            ipc = root / "ipc/window-42"
            doc = dict(name="A.dwg", id="A", path="D:/A.dwg", busy=False, dirty=True, cmdactive=0)
            atomic(root/"ipc/toolkit-context-42.json", dict(schema=1, hwnd=42, product="acad",
                   guard_protocol=4, window_ipc=1, document=doc))
            record = dict(request_id="old", command="create-circle", document=doc,
                          frame=dict(pid=42, hwnd=42, processStart=1.0), reason="completion_timeout")
            atomic(ipc/"toolkit-recovery.json", record)
            atomic(ipc/"pcad-pending.json", record)
            atomic(ipc/"autocad_mcp_cmd_old.json", record)
            with Client([sys.executable, "-I", str(wrapper), str(tools), *cmd], cwd=root, timeout=10) as client:
                self.assertIn("unlock_recovery", client.initialize()["instructions"])
                schema = {t["name"]:t for t in client.request("tools/list")["tools"]}
                self.assertTrue(schema["list_windows"]["annotations"]["readOnlyHint"])
                wait = schema["unlock_recovery"]["inputSchema"]["properties"]["wait_idle_seconds"]
                self.assertEqual((wait["minimum"], wait["default"], wait["maximum"]), (0, 6, 30))
                window, = client.call("list_windows")["windows"]
                self.assertEqual(window["window_name"], "AutoCAD 01")
                self.assertTrue(window["recovery_pending"])
                self.assertEqual(window["documentPath"], doc["path"])
                self.assertFalse(window["busy"])
                self.assertEqual(client.call("get_recovery_state")["recovery"]["request_id"], "old")
                self.assertEqual(client.call("drawing", {"operation":"info"})["file"], "A.dwg")
                self.assertTrue((ipc/"toolkit-recovery.json").exists())
                mismatch = client.request("tools/call", {"name":"unlock_recovery", "arguments":{"request_id":"other"}})
                self.assertTrue(mismatch["isError"])
                self.assertIn("RECOVERY_REQUEST_MISMATCH", mismatch["content"][0]["text"])
                self.assertFalse((root/"notices").exists())
                result = client.call("unlock_recovery", {"window_name":"AutoCAD 01", "request_id":"old"})
                self.assertEqual(result["unlocked_request_id"], "old")
                self.assertEqual(result["interrupted_command"], "create-circle")
                self.assertEqual(result["reason"], record["reason"])
                self.assertEqual(result["interrupted_document"], doc)
                self.assertEqual(result["current_document"], doc)
                self.assertEqual(result["recovery_mode"], "in_place")
                self.assertFalse(result["replayed"])
                self.assertTrue(client.call("get_recovery_state")["write_available"])
                self.assertEqual(client.call("entity", {"operation":"list"})["count"], 1)
                self.assertEqual(client.call("unlock_recovery"), dict(ok=True, already_unlocked=True, replayed=False))
                self.assertFalse(client.call("list_windows")["windows"][0]["recovery_pending"])
            self.assertFalse((ipc/"toolkit-recovery.json").exists())
            self.assertTrue((ipc/"toolkit-revoked-old.json").exists())
            self.assertEqual(read(ipc/"toolkit-journal/old.json")["stage"], "confirmed_no_replay")
            for mail in ("pcad-pending.json", "autocad_mcp_cmd_old.json"):
                self.assertFalse((ipc/mail).exists())
                self.assertEqual(read(ipc/"toolkit-interrupted/old"/mail), record)
            self.assertEqual((root/"notices").read_text().splitlines(), ["(c:mcp-recover)"])
            self.assertEqual((root/"forwarded").read_text().splitlines(), ["drawing.info", "entity.list"])
            self.assertCountEqual([r["outcome"] for r in history.recent(root) if r["tool"] == "unlock_recovery"],
                                  ["failed", "succeeded", "succeeded"])

    def test_application_start_wait_does_not_block_recovery_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            child=root/'child.py';child.write_text('''import sys,json
for line in sys.stdin:
 m=json.loads(line)
 if "id" in m:print(json.dumps({"jsonrpc":"2.0","id":m["id"],"result":{"protocolVersion":"2025-03-26","capabilities":{},"serverInfo":{"name":"fixture","version":"1"}}}),flush=True)
''')
            wrapper=root/'wrapper.py';wrapper.write_text('''import sys,time
sys.path.insert(0,sys.argv[1])
import cad_launch
def delayed(*args, **kwargs):
 time.sleep(1)
 return {"state":"starting","message":"fixture waiting"}
cad_launch.wait_for_application=delayed
import relay
sys.exit(relay.run(sys.argv[2],"autocad",[sys._base_executable,sys.argv[3]]))
''')
            atomic(root/'ipc/toolkit-recovery.json',dict(request_id='interrupted',command='create-circle',frame=None,closed_observed=True,stage='unknown'))
            with Client([sys._base_executable,str(wrapper),str(ENGINE),str(root),str(child)],timeout=5) as client:
                client.initialize()
                client.send({'jsonrpc':'2.0','id':900,'method':'tools/call','params':{'name':'get_application_state','arguments':{'wait_seconds':42}}})
                client.send({'jsonrpc':'2.0','id':901,'method':'tools/call','params':{'name':'get_recovery_state','arguments':{}}})
                first=client.messages.get(timeout=3)
                self.assertEqual(first['id'],901,'A slow readiness poll must not monopolize the front door')
                self.assertIn('interrupted',first['result']['content'][0]['text'])
                self.assertIn("windows", client.call("list_windows"))
                self.assertEqual(client.messages.get(timeout=3)['id'],900)

    def test_recovery_accepts_status_and_new_requests_without_forwarding_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);child=root/'child.py';marker=root/'executed.txt'
            child.write_text('''import json,sys
from pathlib import Path
for line in sys.stdin:
 m=json.loads(line)
 if "id" not in m:continue
 method=m.get("method")
 if method=="initialize":result={"protocolVersion":"2025-03-26","capabilities":{"tools":{}},"serverInfo":{"name":"fixture","version":"1"}}
 elif method=="tools/list":result={"tools":[{"name":"entity","inputSchema":{"type":"object"}}]}
 else:
  Path(sys.argv[1]).write_text("unexpected execution")
  result={"content":[{"type":"text","text":"executed"}]}
 print(json.dumps({"jsonrpc":"2.0","id":m["id"],"result":result}),flush=True)
''',encoding='utf-8')
            atomic(root/'ipc/toolkit-recovery.json',dict(request_id='interrupted',command='create-circle',frame=None,closed_observed=True,stage='unknown'))
            command=[sys.executable,str(ENGINE/'relay.py'),'--root',str(root),'--component','autocad','--',sys._base_executable,str(child),str(marker)]
            with Client(command,env={**os.environ,'PYTHONUTF8':'1'},timeout=10) as client:
                init=client.initialize()
                self.assertIn('Never automatically repeat',init['instructions'])
                self.assertIn('NEVER bypass recovery',init['instructions'])
                names={tool['name'] for tool in client.request('tools/list')['tools']}
                self.assertTrue({'entity','get_recovery_state','open_application','get_application_state'}<=names)
                for i in range(3):
                    response=client.request('tools/call',{'name':'entity','arguments':{'operation':'create_circle'}})
                    self.assertTrue(response['isError'])
                    self.assertIn('RECOVERY_REQUIRED',response['content'][0]['text'])
                    state=client.call('get_recovery_state')
                    self.assertEqual(state['recovery']['request_id'],'interrupted')
                # Read-only application inspection bypasses the occupied mailbox.
                value=client.call('get_application_state',{'wait_seconds':0})
                self.assertIn('state',value)
                self.assertFalse(marker.exists(),'blocked batches must not reach the CAD service')
                read=client.request('tools/call',{'name':'entity','arguments':{'operation':'count'}})
                self.assertNotIn('isError',read)
                self.assertTrue(marker.exists(),'audited reads must reach the managed service during recovery')
            self.assertTrue((root/'ipc/toolkit-recovery.json').exists(),'relay restart must preserve evidence')
            import history
            self.assertEqual(sum(r['outcome']=='blocked' for r in history.recent(root)),3)


if __name__=='__main__':unittest.main()
