from pathlib import Path
import asyncio
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"engine"))
from autocad_channel import Channel, atomic, read, lease, recovery_directory
from autocad_context import binding_document


class ParallelChannelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.frames = [dict(kind="autocad", pid=i, hwnd=10*i, processStart=time.time()-60) for i in (1,2)]
        self.contexts = {f["hwnd"]:dict(guard_protocol=4,window_ipc=1,window_execute_lisp=1,
                         document=dict(id=str(f["pid"]),busy=False)) for f in self.frames}

    def channel(self, i):
        f = self.frames[i]
        bound = dict(window=f, **binding_document(self.contexts[f["hwnd"]]))
        return Channel(self.root, lambda:self.frames, lambda frame:self.contexts[frame["hwnd"]],
                       binding=lambda:bound).route()

    def test_closed_r6_not_reported_on_live_r7(self):
        old, live = self.frames
        self.frames = [live]
        self.contexts[20]["document"]["path"] = str(self.root / "R7.dwg")
        c = Channel(self.root, lambda:self.frames, lambda f:self.contexts[f["hwnd"]])
        path = self.root / "ipc/window-10/toolkit-recovery.json"
        record = dict(request_id="old", frame=old, document=dict(path=str(self.root / "R6.dwg")))
        atomic(path,record)
        self.assertIsNone(recovery_directory(self.root,c))
        self.assertEqual(read(path),record)
        self.contexts[20]["document"]["path"] = str(self.root / "R6.dwg")
        self.assertEqual(recovery_directory(self.root,c),path.parent)
        self.contexts[20]["document"]["path"] = ""
        self.assertEqual(recovery_directory(self.root,c),path.parent)
        live_path = self.root / "ipc/window-20/pcad-pending.json"
        atomic(live_path,dict(request_id="new",toolkit_frame=live))
        self.assertEqual(recovery_directory(self.root,c),live_path.parent)

    def test_desktop_prefers_live_recovery_even_when_old_sorts_first(self):
        old, live = self.frames
        self.frames = [live]
        c = Channel(self.root, lambda:self.frames, lambda f:self.contexts[f["hwnd"]])
        for f in (old,live):
            atomic(self.root / f"ipc/window-{f['hwnd']}/toolkit-recovery.json",
                   dict(request_id=str(f["pid"]),frame=f))
        self.assertEqual(recovery_directory(self.root,c),self.root / "ipc/window-20")

    def test_other_live_recovery_and_unknown_mail_are_not_dismissed(self):
        old, live = self.frames
        self.contexts[20]["document"]["path"] = str(self.root / "R7.dwg")
        c = Channel(self.root, lambda:self.frames, lambda f:self.contexts[f["hwnd"]])
        path = self.root / "ipc/window-10/toolkit-recovery.json"
        atomic(path,dict(request_id="old",frame=old,document=dict(path=str(self.root/"R6.dwg"))))
        self.assertEqual(recovery_directory(self.root,c),path.parent)
        self.frames = [live]
        atomic(path.parent/"pcad-pending.json",dict(request_id="another"))
        self.assertEqual(recovery_directory(self.root,c),path.parent)
        atomic(self.root/"ipc/toolkit-recovery.json",dict(request_id="legacy"))
        self.assertEqual(recovery_directory(self.root,c),self.root/"ipc")

    async def test_overlap(self):
        for command in ("drawing-info","create-line"):
            channels = [self.channel(i) for i in range(2)]
            barrier = threading.Barrier(2,timeout=2)
            def responder(c):
                def post(req):
                    key = req["request_id"]
                    name = "read" if command=="drawing-info" else "cmd"
                    mail = c.ipc / f"autocad_mcp_{name}_{key}.json"
                    barrier.wait()
                    assert mail.exists() and read(mail)["toolkit_hwnd"] == req["toolkit_hwnd"]
                    assert len(list(c.ipc.glob(f"autocad_mcp_{name}_*.json"))) == 1
                    atomic(c.ipc/f"autocad_mcp_result_{key}.json",
                           dict(request_id=key,ok=True,payload=req["toolkit_hwnd"]))
                return post
            replies = await asyncio.gather(*(c.dispatch(command,{},responder(c),timeout=3) for c in channels))
            self.assertEqual([r.get("payload") for r in replies],[10,20],replies)

    async def test_busy_and_recovery_are_local(self):
        a,b = self.channel(0),self.channel(1)
        with lease(a.ipc):
            with lease(b.ipc):
                value = await self.channel(0).dispatch("create-line",{},None)
                self.assertIn("DESKTOP_BUSY_OTHER_CLIENT",value["error"])
        atomic(a.recovery,dict(request_id="a"*32,command="create-line",frame=self.frames[0]))
        self.assertEqual(recovery_directory(self.root),a.ipc)
        self.assertFalse(a.snapshot()["write_available"])
        self.assertTrue(b.snapshot()["write_available"])
        def post(req):
            key=req["request_id"]
            atomic(b.ipc/f"autocad_mcp_result_{key}.json",dict(request_id=key,ok=True))
        self.assertTrue((await b.dispatch("create-line",{},post))["ok"])
        self.assertTrue(a.recovery.exists())

    async def test_legacy_and_protocol_transition(self):
        c=self.channel(0)
        self.contexts[10].pop("window_ipc")
        self.assertEqual(self.channel(0).ipc,self.root/"ipc")
        self.assertEqual((await c.dispatch("drawing-info",{},None))["code"],"BRIDGE_UPDATE_REQUIRED")
        atomic(self.root/"ipc"/"toolkit-recovery.json",dict(request_id="b"*32))
        self.assertEqual((await self.channel(1).dispatch("create-line",{},None))["code"],"RECOVERY_REQUIRED")

    async def test_independent_processes(self):
        import subprocess
        code = """
from autocad_channel import Channel, atomic, read
from autocad_context import binding_document
from pathlib import Path
import sys, asyncio, time
root=Path(sys.argv[1])
i=int(sys.argv[2])
f=dict(kind="autocad",pid=i,processStart=1,hwnd=i)
ctx=dict(guard_protocol=4,window_ipc=1,window_execute_lisp=1,document=dict(id=str(i),busy=False))
c=Channel(root,lambda:[f],lambda frame:ctx,binding=lambda:dict(window=f,**binding_document(ctx))).route()
def post(req):
    key=req['request_id']
    (root/str(i)).touch()
    deadline=time.monotonic()+5
    while not (root/str(3-i)).exists():
        if time.monotonic()>deadline: raise TimeoutError()
        time.sleep(.02)
    assert read(c.pending)['request_id']==key
    atomic(c.ipc/f'autocad_mcp_result_{key}.json',dict(request_id=key,ok=True,payload=i))
result=asyncio.run(c.dispatch('execute-lisp',{'toolkit_lisp_source':'(princ)'},post,timeout=6))
assert result.get('payload')==i,result
"""
        children = [subprocess.Popen([sys.executable,"-c",code,str(self.root),str(i)],
                    cwd=Path(__file__).resolve().parents[1]/"engine",stderr=subprocess.PIPE) for i in (1,2)]
        results = await asyncio.gather(*(asyncio.to_thread(c.communicate, timeout=12) for c in children))
        self.assertEqual([c.returncode for c in children],[0,0],results)

    async def test_no_lisp_delivery_without_window_capability(self):
        self.contexts[10].pop("window_execute_lisp")
        c = self.channel(0)
        result = await c.dispatch("execute-lisp", {"toolkit_lisp_source":"(+ 1 2)"}, None)
        self.assertEqual(result["code"], "BRIDGE_UPDATE_REQUIRED")
        self.assertFalse(c.pending.exists())
