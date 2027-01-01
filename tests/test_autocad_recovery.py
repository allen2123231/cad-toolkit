import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'engine'))
from autocad_channel import Channel, atomic, lease, read


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.frame = dict(kind='autocad', pid=123, hwnd=42, processStart=time.time()-60)
        self.frames = [self.frame]
        self.doc = dict(id='document-one', name='未命名.dwg', path='', busy=False)
        self.posts = []
        self.channel = Channel(self.root, lambda: self.frames, lambda f: dict(document=dict(self.doc), guard_protocol=3))

    async def asyncTearDown(self):
        self.temp.cleanup()

    def post(self, request):
        self.posts.append(request)

    async def test_two_sessions_keep_exact_windows_and_follow_document_switch(self):
        from autocad_context import binding_document

        other = {**self.frame, 'hwnd': 43, 'pid': 124}
        self.frames.append(other)
        documents = {42: self.doc, 43: {**self.doc, 'id': 'document-two'}}
        self.channel.context = lambda frame: {
            'document': documents[frame['hwnd']], 'guard_protocol': 4,
        }
        targets = [
            {'window': frame, **binding_document(self.channel.context(frame))}
            for frame in self.frames
        ]
        self.assertEqual(self.channel.target()[2], 'SELECT_TARGET')
        for target in targets:
            channel = Channel(self.root, lambda: self.frames, self.channel.context,
                              binding=lambda: target)
            self.assertEqual(channel.target()[0], target['window'])
            self.assertIsNone(channel.target()[2])
        documents[43] = {**documents[43], 'switch_serial': 1}
        self.assertIsNone(channel.target()[2])
        documents[43].update(id="new", switch_serial=2)
        def reply(request):
            self.posts.append(request)
            atomic(channel.ipc / f"autocad_mcp_result_{request['request_id']}.json",
                   dict(request_id=request["request_id"], ok=True))
        for command in ("create-line", "drawing-info"):
            self.assertTrue((await channel.dispatch(command, {}, reply, timeout=1))["ok"])
            self.assertEqual(self.posts[-1]["toolkit_document"], "new")
        self.frames.remove(other)
        self.assertEqual(channel.target()[2], 'BINDING_DISCONNECTED')

    async def test_recovery_chooses_original_only_while_both_products_are_open(self):
        from autocad_channel import identity

        self.frames.append({**self.frame, 'hwnd': 43, 'pid': 124})
        record = {'frame': identity(self.frame)}
        self.assertEqual(self.channel.target()[2], 'SELECT_TARGET')
        self.assertEqual(self.channel.recovery_target(record)[0], self.frame)

    async def test_full_open_rejects_a_success_receipt_without_the_drawing(self):
        self.frame['product'] = 'AutoCAD'
        self.channel.context = lambda f: dict(document=dict(self.doc), guard_protocol=4, verified_drawing_open=1)
        destination = self.root / 'specified.dwg'
        destination.touch()

        def post(request):
            key = request['request_id']
            atomic(self.channel.ipc / f'autocad_mcp_result_{key}.json',
                   dict(request_id=key, ok=True, payload='opened'))

        result = await self.channel.dispatch('drawing-open', {'path': str(destination)}, post, timeout=.02)

        self.assertFalse(result['ok'])
        self.assertEqual(result['code'], 'RECOVERY_REQUIRED')

    async def test_lt_open_rejects_a_success_receipt_without_the_drawing(self):
        self.frame['product'] = 'AutoCAD LT'
        self.channel.context = lambda f: dict(document=dict(self.doc), guard_protocol=4, lt_file_operations=1)
        destination = self.root / 'open-me.dwg'
        destination.touch()

        def post(request):
            self.post(request)
            key = request['request_id']
            atomic(self.channel.ipc / f'autocad_mcp_result_{key}.json',
                   dict(request_id=key, ok=True, payload='opened'))

        result = await self.channel.dispatch('drawing-open', {'path': str(destination)}, post, timeout=.02)
        self.assertFalse(result['ok'])
        self.assertEqual(result['code'], 'RECOVERY_REQUIRED')

    async def test_slow_open_extends_only_matching_load_and_never_reposts(self):
        self.frame['product'] = 'AutoCAD'
        self.channel.context = lambda f: dict(document=dict(self.doc), guard_protocol=4,
                                              verified_drawing_open=1, phase='idle')
        destination = self.root / 'slow.dwg'
        destination.touch()
        def post(request):
            self.post(request)
            key = request['request_id']
            receipt = dict(request_id=key, document_id=self.doc['id'])
            atomic(self.channel.ipc / f'toolkit-receipt-{key}.json', dict(receipt, phase='opening_document'))
            time.sleep(.45)
            self.doc.update(id='target', path=str(destination))
            atomic(self.channel.ipc / f'toolkit-opened-{key}.json', dict(receipt, phase='opened_document', native_activation=True))
        task = asyncio.create_task(self.channel.dispatch('drawing-open', {'path':str(destination)}, post,
                                                         timeout=.35, open_timeout=2))
        await asyncio.sleep(.4)
        self.assertGreater(read(self.channel.pending)['toolkit_open_deadline'], time.time())
        self.assertTrue((await task)['ok'])
        self.assertEqual(len(self.posts), 1)

    async def test_unrelated_open_receipt_does_not_extend_deadline(self):
        self.frame['product'] = 'AutoCAD'
        self.channel.context = lambda f: dict(document=dict(self.doc), guard_protocol=4,
                                              verified_drawing_open=1, phase='idle')
        destination = self.root / 'slow.dwg'
        destination.touch()
        def post(request):
            self.post(request)
            key = request['request_id']
            atomic(self.channel.ipc / f'toolkit-receipt-{key}.json',
                   dict(request_id=key, document_id='other', phase='opening_document'))
        result = await asyncio.wait_for(self.channel.dispatch('drawing-open', {'path':str(destination)}, post,
                                                              timeout=.25, open_timeout=4), 2)
        self.assertEqual(result['code'], 'RECOVERY_REQUIRED')
        self.assertEqual(read(self.channel.pending)['toolkit_open_deadline'], 0)
        self.assertEqual(len(self.posts), 1)

    async def test_full_open_waits_when_first_activation_observation_is_early(self):
        self.frame['product'] = 'AutoCAD'
        self.channel.context = lambda f: {
            'document': dict(self.doc), 'guard_protocol': 4, 'verified_drawing_open': 1, 'phase': 'idle',
        }
        destination = self.root / 'delayed-c01.dwg'
        destination.touch()

        def post(request):
            self.post(request)
            key = request['request_id']
            atomic(self.channel.ipc / f'toolkit-receipt-{key}.json',
                   dict(request_id=key, phase='opened_document', document_id=self.doc['id'], document_hwnd=84))

        activation_calls = []
        def activate(frame, handle, path):
            activation_calls.append((frame, handle, path))
            # AutoCAD will settle on its own after the first attempted observation.
            asyncio.get_running_loop().call_later(.03, self.doc.update, {'id':'new-c01','path':str(destination)})
            return False

        self.channel.activate_document = activate
        result = await self.channel.dispatch('drawing-open', {'path': str(destination)}, post, timeout=.4)
        self.assertTrue(result['ok'])
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(activation_calls, [(self.frame, 84, destination)])
        self.assertEqual(result["opened_document"]["path"], str(destination))
        self.assertEqual(result["opened_document"]["document"]["id"], "new-c01")
        self.assertFalse(self.channel.pending.exists())

    async def test_full_existing_open_waits_for_managed_activation_without_win32_fallback(self):
        self.frame['product'] = 'AutoCAD'
        self.channel.context = lambda f: {
            'document': dict(self.doc), 'guard_protocol': 4, 'verified_drawing_open': 1, 'phase': 'idle',
        }
        destination = self.root / 'existing-c01.dwg'
        destination.touch()
        activated = threading.Event()
        self.channel.activate_document = lambda *_: activated.set()

        def post(request):
            self.post(request)
            key = request['request_id']
            atomic(self.channel.ipc / f'toolkit-receipt-{key}.json', {
                'request_id': key, 'phase': 'opened_document', 'document_id': self.doc['id'],
                'document_hwnd': 84, 'native_activation': True,
            })
            time.sleep(.14)
            self.doc.update(id='existing-c01', path=str(destination))

        result = await self.channel.dispatch('drawing-open', {'path': str(destination)}, post, timeout=.6)
        self.assertTrue(result['ok'])
        self.assertFalse(activated.is_set())
        self.assertEqual(len(self.posts), 1)
        self.assertGreater(self.posts[0]['toolkit_open_deadline'], self.posts[0]['ts'])

    async def test_open_ack_does_not_require_replacing_phase_receipt(self):
        self.frame["product"] = "AutoCAD"
        self.channel.context = lambda f: dict(document=dict(self.doc), guard_protocol=4,
                                              verified_drawing_open=1, phase="idle")
        destination = self.root / "R6.dwg"
        destination.touch()

        def post(request):
            key = request["request_id"]
            common = dict(request_id=key, document_id=self.doc["id"])
            atomic(self.channel.ipc / f"toolkit-receipt-{key}.json", dict(common, phase="opening_document"))
            atomic(self.channel.ipc / f"toolkit-opened-{key}.json",
                   dict(common, phase="opened_document", document_hwnd=84, native_activation=True))
            time.sleep(.16)
            self.doc.update(id="r6", path=str(destination))

        result = await self.channel.dispatch("drawing-open", {"path":str(destination)}, post, timeout=1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["opened_document"]["document"]["id"], "r6")

    async def test_full_open_never_accepts_same_filename_in_another_directory(self):
        self.frame['product'] = 'AutoCAD'
        self.channel.context = lambda f: {
            'document': dict(self.doc), 'guard_protocol': 4, 'verified_drawing_open': 1, 'phase': 'idle',
        }
        destination = self.root / 'c01.dwg'
        destination.touch()
        other_path = self.root / 'another-folder' / destination.name
        self.channel.activate_document = lambda *_: self.fail("Must not move the user from another document")

        def post(request):
            self.post(request)
            key = request['request_id']
            atomic(self.channel.ipc / f'toolkit-receipt-{key}.json',
                   dict(request_id=key, phase='opened_document', document_id=self.doc['id'], document_hwnd=84))
            self.doc.update(id='other-c01', path=str(other_path))

        result = await self.channel.dispatch('drawing-open', {'path': str(destination)}, post, timeout=.15)
        self.assertFalse(result['ok'])
        self.assertEqual(result['code'], 'RECOVERY_REQUIRED')
        self.assertEqual(len(self.posts), 1)

    async def test_start_tab_ignores_previous_document_and_does_not_dispatch(self):
        for tab in ("開始", "开始", "Start"):
            self.frame["title"] = f"[MCP Toolkit: AutoCAD 01] Autodesk AutoCAD - [{tab}]"
            state = self.channel.snapshot()
            self.assertEqual(state["code"], "NO_DOCUMENT")
            self.assertIsNone(state["current_document"])
            self.assertFalse(state["write_available"])
            result = await self.channel.dispatch("drawing-info", {}, self.post)
            self.assertEqual(result["code"], "NO_DOCUMENT")
        self.assertEqual(self.posts, [])

    async def test_lt_open_completes_after_native_document_activation(self):
        self.doc.update(cmdactive=1, command="")
        self.frame['product'] = 'AutoCAD LT'
        self.channel.context = lambda f: dict(document=dict(self.doc), guard_protocol=4,
                                              lt_file_operations=1, phase='idle')
        destination = self.root / 'open-me.dwg'
        destination.touch()

        def post(request):
            self.post(request)
            key = request['request_id']
            atomic(self.channel.ipc / f'toolkit-receipt-{key}.json',
                   dict(request_id=key, phase='opened_document', document_id=self.doc['id'], document_hwnd=84))

        def activate(frame, handle, path):
            self.assertEqual((frame, handle, path), (self.frame, 84, destination))
            self.doc.update(id='document-two', path=str(destination))
            return True

        self.channel.activate_document = activate
        result = await self.channel.dispatch('drawing-open', {'path': str(destination)}, post, timeout=.4)
        self.assertTrue(result['ok'])
        self.assertIn(str(destination), result['payload'])
        self.assertFalse(self.channel.pending.exists())

    async def test_closed_cad_interrupts_and_does_not_replay_after_reopen(self):
        marker = self.channel.ipc / 'toolkit-input-lock.json'
        def close(request):
            self.post(request)
            atomic(marker, dict(request_id=request['request_id'], pid=self.frame['pid'], hwnd=self.frame['hwnd']))
            self.frames = []
        result = await self.channel.dispatch('create-line', {}, close, timeout=.1)
        self.assertEqual(result['code'], 'RECOVERY_REQUIRED')
        self.assertFalse(list((self.root/'ipc').glob('autocad_mcp_cmd_*.json')))
        self.assertFalse(marker.exists())
        self.frames = [{**self.frame, 'pid': 124, 'processStart': time.time()+1}]
        self.doc['id'] = 'document-two'
        result = await self.channel.dispatch('create-circle', {}, self.post, timeout=.1)
        self.assertEqual(result['code'], 'RECOVERY_REQUIRED')
        self.assertEqual(len(self.posts), 1)
        state = self.channel.state()
        self.assertTrue(state['can_confirm'])
        self.channel.confirm(state['recovery']['request_id'], state['target_token'])
        self.assertEqual(len(self.posts), 1, 'confirmation must never replay')
        def finish(request):
            self.post(request)
            atomic(self.root/'ipc'/f"autocad_mcp_result_{request['request_id']}.json", {'request_id':request['request_id'],'ok':True,'payload':{'count':1}})
        self.assertTrue((await self.channel.dispatch('create-circle', {}, finish, timeout=.1))['ok'])
        self.assertEqual(len(self.posts), 2)

    async def test_timeout_in_live_process_requires_reopen_not_just_confirmation(self):
        result = await self.channel.dispatch('create-circle', {}, self.post, timeout=.01)
        self.assertEqual(result['code'], 'RECOVERY_REQUIRED')
        state = Channel(self.root, lambda: self.frames, self.channel.context).state()
        self.assertFalse(state['can_confirm'])
        with self.assertRaises(ValueError):
            self.channel.confirm(state['recovery']['request_id'], state['target_token'])
        self.assertEqual(len(self.posts), 1)

    async def test_confirmation_fences_document_switch_and_busy(self):
        await self.channel.dispatch('create-circle', {}, self.post, timeout=.01)
        self.frames = [{**self.frame, 'processStart': time.time()+1}]
        old = self.channel.state()
        self.doc['id'] = 'changed'
        with self.assertRaises(ValueError): self.channel.confirm(old['recovery']['request_id'], old['target_token'])
        now = self.channel.state()
        self.doc['busy'] = True
        with self.assertRaises(ValueError): self.channel.confirm(now['recovery']['request_id'], now['target_token'])

    async def test_matching_late_receipt_retained_but_does_not_auto_clear_recovery(self):
        await self.channel.dispatch('create-circle', {}, self.post, timeout=.01)
        request = self.posts[0]
        atomic(self.root/'ipc'/f"autocad_mcp_result_{request['request_id']}.json", {'request_id':request['request_id'],'ok':True})
        state = self.channel.state()
        self.assertTrue(state['recovery']['completion_received'])
        self.assertEqual((await self.channel.dispatch('create-circle', {}, self.post, timeout=.01))['code'], 'RECOVERY_REQUIRED')

    async def test_unknown_legacy_mutation_is_never_auto_cleared(self):
        atomic(self.root/'ipc/pcad-pending.json', {'request_id':'legacy','command':'execute-lisp','params':{},'ts':50})
        self.assertEqual((await self.channel.dispatch('create-circle', {}, self.post, timeout=.01))['code'], 'RECOVERY_REQUIRED')
        self.assertEqual(self.posts, [])

    async def test_dead_readonly_ping_can_be_archived_without_replay(self):
        atomic(self.root/'ipc/pcad-pending.json', {'request_id':'legacy','command':'ping','params':{},'ts':50})
        state = self.channel.state()
        self.assertIsNone(state['recovery'])
        self.assertFalse((self.root/'ipc/pcad-pending.json').exists())
        self.assertEqual(self.posts, [])

    async def test_passive_snapshot_never_acquires_the_desktop_lease(self):
        with patch('autocad_channel.lease', side_effect=AssertionError('passive snapshot tried to acquire the lease')):
            self.assertEqual(self.channel.snapshot()['code'], 'READY')
            atomic(self.channel.pending, {'request_id': 'test', 'command': 'drawing-open'})
            snapshot = self.channel.snapshot()
            self.assertEqual(snapshot['code'], 'DESKTOP_BUSY_OTHER_CLIENT')
            self.assertFalse(snapshot['write_available'])
            self.assertFalse(self.channel.recovery.exists())

    async def test_atomic_replace_waits_for_transient_windows_sharing_conflict(self):
        path = self.root / 'journal.json'
        replace = os.replace
        attempts = []

        def busy_once(source, destination):
            attempts.append((source, destination))
            if len(attempts) == 1:
                error = PermissionError('Windows sharing conflict')
                error.winerror = 5
                raise error
            replace(source, destination)

        with patch('autocad_channel.os.replace', side_effect=busy_once):
            atomic(path, {'stage': 'notifying'})
        self.assertEqual(json.loads(path.read_text())['stage'], 'notifying')
        self.assertEqual(len(attempts), 2)

    @unittest.skipUnless(os.name == 'nt', 'Windows sharing failure')
    async def test_native_receipt_read_tolerates_a_transient_sharing_error(self):
        path = self.root / 'native-receipt.json'
        atomic(path, {'request_id': 'c01', 'ok': True})
        real_read_text = Path.read_text
        attempts = []

        def briefly_locked(target, *args, **kwargs):
            attempts.append(target)
            if len(attempts) == 1:
                raise PermissionError(13, 'Permission denied', str(target))
            return real_read_text(target, *args, **kwargs)

        with patch.object(Path, 'read_text', briefly_locked):
            self.assertEqual(read(path), {'request_id': 'c01', 'ok': True})
        self.assertEqual(attempts, [path, path])

    async def test_live_lease_and_wrong_native_protocol_fail_closed(self):
        with lease(self.root/'ipc'):
            self.assertEqual((await self.channel.dispatch('ping', {}, self.post, timeout=.01))['code'], 'DESKTOP_BUSY_OTHER_CLIENT')
        self.channel.context = lambda f: dict(guard_protocol=1, document=self.doc)
        self.assertEqual((await self.channel.dispatch('create-circle', {}, self.post, timeout=.01))['code'], 'BRIDGE_UPDATE_REQUIRED')
        self.assertEqual(self.posts, [])

    async def test_missing_full_native_receiver_is_not_ready_and_never_posts(self):
        self.channel.context = lambda f: {
            'guard_protocol': 4, 'document': self.doc, 'native_receiver_missing': True,
        }
        self.assertEqual(self.channel.snapshot()['code'], 'BRIDGE_UPDATE_REQUIRED')
        result = await self.channel.dispatch('drawing-info', {}, self.post)
        self.assertEqual(result['code'], 'BRIDGE_UPDATE_REQUIRED')
        self.assertEqual(self.posts, [])

    async def test_no_context_and_ambiguous_target_do_not_post(self):
        self.frames += [{**self.frame, 'pid': 124}]
        self.assertEqual((await self.channel.dispatch('create-circle', {}, self.post, timeout=.01))['code'], 'SELECT_TARGET')
        self.frames=[]
        self.assertEqual((await self.channel.dispatch('create-circle', {}, self.post, timeout=.01))['code'], 'CAD_CLOSED')
        self.assertEqual(self.posts, [])

    async def test_blocked_notification_does_not_block_timeout_or_next_request(self):
        release=threading.Event()
        def wedged(request):
            self.post(request)
            release.wait(3)
        try:
            started=time.monotonic()
            result=await self.channel.dispatch('create-circle',{},wedged,timeout=.02)
            self.assertEqual(result['code'],'RECOVERY_REQUIRED')
            self.assertLess(time.monotonic()-started,1)
            self.assertEqual((await self.channel.dispatch('create-circle',{},self.post,.02))['code'],'RECOVERY_REQUIRED')
            self.assertEqual(len(self.posts),1)
        finally:release.set()

    async def test_rejection_after_timeout_retires_only_its_own_mail(self):
        from autocad_channel import NotSent
        release = threading.Event()
        def blocked(request):
            release.wait(3)
            raise NotSent("CAD_BUSY", "preflight rejected")
        try:
            result = await self.channel.dispatch("create-circle", {}, blocked, timeout=.01)
            self.assertEqual(result["code"], "RECOVERY_REQUIRED")
            self.assertTrue(self.channel.recovery.exists())
        finally:
            release.set()
        deadline = time.monotonic() + 3
        while self.channel.recovery.exists() and time.monotonic() < deadline:
            await asyncio.sleep(.02)
        self.assertFalse(self.channel.recovery.exists())
        self.assertFalse(self.channel.pending.exists())
        self.assertFalse(list(self.channel.ipc.glob("autocad_mcp_cmd_*.json")))

    async def test_notification_failure_preserves_uncertainty(self):
        def denied(request):raise OSError('PostMessage denied')
        with self.assertRaises(OSError):await self.channel.dispatch('create-circle',{},denied,.2)
        self.assertEqual(self.channel.state()['recovery']['stage'],'unknown')
        self.assertFalse(self.channel.state()['can_confirm'])

    async def test_native_reply_failure_preserves_recovery_without_full_timeout(self):
        def post(request):
            key = request["request_id"]
            atomic(self.channel.ipc / f"toolkit-receipt-{key}.json",
                   dict(request_id=key, phase="result_write_failed"))
        started = time.monotonic()
        value = await self.channel.dispatch("create-line", {}, post, timeout=5)
        self.assertEqual(value["code"], "NATIVE_RESULT_WRITE_FAILED")
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(self.channel.state()["recovery"]["reason"], "native_result_write_failed")

    async def test_native_unfinished_prompt_is_unknown_not_completed(self):
        def prompt(request):
            atomic(self.root/'ipc'/f"toolkit-receipt-{request['request_id']}.json",dict(request_id=request['request_id'],phase='waiting_input'))
        started=time.monotonic()
        result=await self.channel.dispatch('create-line',{},prompt,timeout=5)
        self.assertEqual(result['code'],'RECOVERY_REQUIRED')
        self.assertLess(time.monotonic()-started,1)
        self.assertEqual(self.channel.state()['recovery']['reason'],'native_waiting_for_input')

    async def test_native_rejection_is_completed_and_does_not_create_recovery(self):
        def reject(request):
            atomic(self.root/'ipc'/f"autocad_mcp_result_{request['request_id']}.json",dict(request_id=request['request_id'],ok=False,error='TARGET_DOCUMENT_CHANGED_NOT_EXECUTED'))
        result=await self.channel.dispatch('create-circle',{},reject,.3)
        self.assertFalse(result['ok'])
        self.assertIsNone(self.channel.state()['recovery'])
        self.assertFalse(self.channel.pending.exists())

    async def test_busy_and_modal_context_never_get_notification(self):
        self.doc['busy']=True
        self.assertEqual((await self.channel.dispatch('create-circle',{},self.post,.01))['code'],'CAD_BUSY')
        self.doc['busy']=False
        self.channel.context=lambda f:dict(guard_protocol=3,document=self.doc,modal=True)
        self.assertEqual((await self.channel.dispatch('create-circle',{},self.post,.01))['code'],'CAD_BUSY')
        self.assertEqual(self.posts,[])

    async def test_orphan_runnable_mail_is_not_executed_with_new_batch(self):
        atomic(self.root/'ipc/autocad_mcp_cmd_orphan.json',dict(request_id='orphan',command='create-circle',params={},ts=50))
        self.assertEqual((await self.channel.dispatch('create-circle',{},self.post,.01))['code'],'RECOVERY_REQUIRED')
        self.assertEqual(self.posts,[])

    async def test_malformed_evidence_fails_closed(self):
        self.channel.ipc.mkdir();self.channel.pending.write_text('{broken')
        with self.assertRaises(ValueError):await self.channel.dispatch('create-circle',{},self.post,.01)
        self.assertEqual(self.posts,[])
        self.assertEqual(self.channel.pending.read_text(),'{broken')

    async def test_native_phase_visible_while_other_client_owns_lease(self):
        started=threading.Event();release=threading.Event()
        def post(request):
            self.post(request)
            atomic(self.root/'ipc'/f"toolkit-receipt-{request['request_id']}.json",dict(request_id=request['request_id'],phase='executing'))
            started.set();release.wait(2)
        work=asyncio.create_task(self.channel.dispatch('create-circle',{},post,.5))
        try:
            while not started.is_set():await asyncio.sleep(.01)
            def read_busy_evidence(path, default=None):
                if Path(path).parent.name == 'toolkit-journal':
                    raise AssertionError('A losing client must not open the active writer journal')
                return read(path, default)

            with patch('autocad_channel.read', side_effect=read_busy_evidence):
                state=self.channel.state()
            self.assertEqual(state['active']['native_phase'],'executing')
            other=await self.channel.dispatch('create-circle',{},self.post,.01)
            self.assertEqual(other['code'],'DESKTOP_BUSY_OTHER_CLIENT')
            self.assertEqual(len(self.posts),1)
            await work
        finally:release.set()

    async def test_killed_mcp_process_releases_os_lock_but_keeps_recovery(self):
        script=self.root/'worker.py'
        script.write_text('''import sys,asyncio,time,json
sys.path.insert(0,sys.argv[1])
from autocad_channel import Channel
frame=json.loads(sys.argv[3])
channel=Channel(sys.argv[2],lambda:[frame],lambda f:dict(guard_protocol=3,document=dict(id="doc",busy=False)))
asyncio.run(channel.dispatch("create-circle",{},lambda r:time.sleep(60),60))
''')
        child=subprocess.Popen([sys._base_executable,str(script),str(Path(__file__).resolve().parents[1]/'engine'),str(self.root),json.dumps(self.frame)],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        try:
            deadline=time.monotonic()+5
            while not self.channel.pending.exists() and time.monotonic()<deadline:await asyncio.sleep(.02)
            self.assertTrue(self.channel.pending.exists())
            child.terminate();child.wait(5)
            state=self.channel.state()
            self.assertEqual(state['recovery']['command'],'create-circle')
            self.assertFalse(state['can_confirm'])
            self.frames=[{**self.frame,'processStart':time.time()+1}]
            self.assertTrue(self.channel.state()['can_confirm'])
        finally:
            if child.poll() is None:child.kill();child.wait()
            child.stderr.close()

    async def test_existing_other_cad_cannot_pose_as_reopened_target(self):
        await self.channel.dispatch('create-circle',{},self.post,timeout=.01)
        self.frames=[{**self.frame,'pid':124,'processStart':time.time()-30}]
        state=self.channel.state()
        self.assertTrue(state['recovery']['closed_observed'])
        self.assertTrue(state['can_confirm'])
        self.assertIsNone(state['current_frame'])
        self.assertEqual(state['recovery_mode'], 'closed')

    @unittest.skipUnless(os.name=='nt','Windows process object regression')
    async def test_terminated_cad_identity_is_dead_even_while_popen_retains_handle(self):
        from autocad_channel import local_channel
        from rhino_instances import process_start
        child=subprocess.Popen([sys._base_executable,'-c','import time;time.sleep(30)'])
        try:
            frame=dict(pid=child.pid,hwnd=42,processStart=process_start(child.pid))
            channel=local_channel(self.root)
            self.assertTrue(channel.alive(frame))
            child.terminate();child.wait(5)
            self.assertFalse(channel.alive(frame))
        finally:
            if child.poll() is None:child.kill();child.wait()


if __name__ == '__main__': unittest.main()
