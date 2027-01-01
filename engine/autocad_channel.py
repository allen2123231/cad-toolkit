"""One fenced CAD mailbox; interruption is evidence, never a retry instruction.

The OS lease is shared with older servers. Recovery confirmation only releases
the barrier: no request arguments or executable work are queued for replay.
"""
import asyncio
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import queue
import threading
import time
import uuid
import cad_dialog
from autocad_access import READ_COMMANDS
from autocad_context import on_start_tab


def window_enabled(frame):
    """Check the owner directly while the native document context may be stale."""
    if os.name != "nt":
        return True
    import window_scan
    user, _ = window_scan.api()
    hwnd = int(frame["hwnd"])
    return not user.IsWindow(hwnd) or bool(user.IsWindowEnabled(hwnd))


class BindingDisconnected(ValueError):
    """A previously bound CAD window can no longer receive requests."""


class NotSent(RuntimeError):
    """Only raised before ANY native notification call/character was attempted."""
    def __init__(self,code,message):
        super().__init__(message);self.code=code


def error_details(exc):
    # Only the exception, never request parameters or executable LISP.
    return dict(error_type=type(exc).__name__,error=str(exc)[:1600])


def access_ipc_file(operation, *args, **kwargs):
    """Allow short-lived Windows readers and writers to release IPC files."""
    deadline = time.monotonic() + .2
    while True:
        try:
            return operation(*args, **kwargs)
        except OSError as exc:
            sharing = getattr(exc, 'winerror', None) in (5, 32, 33)
            # Python file open uses the C runtime, which can omit winerror.
            sharing |= os.name == 'nt' and exc.errno == errno.EACCES
            if not sharing or time.monotonic() >= deadline:
                raise
            time.sleep(.01)


def atomic(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=True), encoding='utf-8')
        access_ipc_file(os.replace, tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read(path, default=None):
    try: return json.loads(access_ipc_file(Path(path).read_text, encoding='utf-8-sig'), strict=False)
    except FileNotFoundError: return default
    # Malformed evidence must not silently become an empty mailbox.


@contextmanager
def lease(directory):
    path = Path(directory)/'pcad-desktop.lock'; path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        stream.seek(0, 2)
        if not stream.tell(): stream.write(b'0'); stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            acquire = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(stream, fcntl.LOCK_UN)
        try: acquire()
        except OSError as exc: raise RuntimeError('DESKTOP_BUSY_OTHER_CLIENT') from exc
        try: yield
        finally: stream.seek(0); release()


def identity(frame):
    return {key:frame[key] for key in ('pid','hwnd','processStart')} if frame else None


def failed(code):
    messages = {
        'RECOVERY_REQUIRED':'請用 get_recovery_state 和唯讀工具核對上一筆指令，再用 unlock_recovery(request_id=...) 隔離並解除暫停。此次要求未排入執行，勿重送舊指令。',
        'CAD_CLOSED':'AutoCAD／LT 已關閉。可使用 open_application 重新開啟；未傳送繪圖指令。',
        'BINDING_DISCONNECTED':'這個對話綁定的 AutoCAD／LT 視窗已關閉或解除連線。此次要求未執行。要繼續請明確要求重新選窗。',
        'SELECT_TARGET':'請比對 list_windows 的圖檔，再用 request_window_binding(window_name=...) 指定 AutoCAD／LT 視窗。',
        'TARGET_DOCUMENT_CHANGED_NOT_EXECUTED':'傳送期間圖面已切換，這次指令未執行。',
        'CAD_BUSY':'AutoCAD／LT 正忙碌或有對話框。此次操作未傳送，請完成後重新提出。',
        'NO_DOCUMENT':'請在 AutoCAD／LT 開啟或新增圖面，再重新檢查連線。',
        'BRIDGE_UPDATE_REQUIRED':'AutoCAD／LT 外掛需要更新。請在 Toolkit 修復並儲存、重新開啟軟體，不需要輸入載入指令。',
        'DESKTOP_BUSY_OTHER_CLIENT':'另一個要求正在使用 AutoCAD 通道。此次要求未排入執行，稍後請重新提出。',
        'NATIVE_RESULT_WRITE_FAILED':'AutoCAD 未能寫出完整回覆。請檢查目前圖面並確認恢復；指令不會重送。',
        'READ_FAILED':'唯讀查詢未完成，沒有解除修改暫停，也沒有重送操作。',
        'DRAWING_PATH_INVALID':'請指定完整的 DWG 檔案路徑。',
        'DRAWING_FILE_NOT_FOUND':'找不到要開啟的 DWG，未傳送指令。',
        'DRAWING_OPEN_NOT_VERIFIED':'無法確認目標 DWG 為目前圖面。請先查看對話綁定的 AutoCAD／LT 視窗。',
        'RECOVERY_TARGET_CHANGED':'視窗或圖面已變更，請回到中斷時的圖面後重新檢查；無法確認時請儲存並重開 CAD。',
        'RECOVERY_MAIL_CONFLICT':'有其他待確認要求，已停止恢復；請保留紀錄供檢查，不會執行或重送。',
        'RECOVERY_PROOF_INVALID':'外掛未能確認舊指令已隔離，修改仍暫停。請稍後重新檢查，或儲存並重開 CAD。',
        'RECOVERY_DOCUMENT_BUSY_OR_UNVERIFIED':'其他圖面仍有指令，或外掛無法確認所有圖面均已閒置。請完成其他分頁的指令，或切回中斷時圖面再恢復；舊指令不會重送。',
        'RECOVERY_CROSS_DOCUMENT_UPDATE_REQUIRED':'目前外掛尚不支援跨圖面恢復。請先切回中斷時圖面再恢復，或更新外掛；舊指令不會重送。',
    }
    return dict(ok=False, code=code, error=code+': '+messages.get(code, code), retry_automatically=False)


def legacy_barrier(base, frame):
    """Unknown legacy mail blocks writes. Identified interrupted mail belongs to its own frame."""
    record = read(base / "toolkit-recovery.json")
    pending = read(base / "pcad-pending.json")
    if pending is not None and (not record or pending.get("request_id") != record.get("request_id")):
        return True
    return bool(record and (not record.get("frame") or identity(record["frame"]) == identity(frame)))


class Channel:
    def __init__(self, root, frames, context, alive=None, activate_document=None, binding=None):
        self.root=Path(root); self.ipc=self.root/'ipc'; self.frames=frames; self.context=context
        self.alive=alive or (lambda frame:any(identity(w)==frame for w in self.frames()))
        self.activate_document=activate_document
        self._set_directory(self.ipc)
        self.binding=binding

    def _set_directory(self, directory):
        self.ipc = directory
        self.pending=self.ipc/'pcad-pending.json'; self.recovery=self.ipc/'toolkit-recovery.json'

    def route(self):
        """Pin the directory before acquiring a lease. Never migrate in-flight mail."""
        frame, context, _ = self.target()
        if frame and (context or {}).get("window_ipc") == 1:
            self._set_directory(self.root / "ipc" / ("window-" + str(int(frame["hwnd"]))))
        return self

    def target(self, recovery_frame=None):
        frames=[w for w in self.frames() if w.get('kind')=='autocad' and w.get('visible',True)]
        bound = None
        if self.binding:
            try: bound = self.binding()
            except BindingDisconnected: return None, None, 'BINDING_DISCONNECTED'
            except ValueError: return None, None, 'SELECT_TARGET'
            if bound: frames = [f for f in frames if identity(f)==identity(bound["window"])]
        if recovery_frame:
            frames = [frame for frame in frames if identity(frame) == recovery_frame]
        if not frames: return None, None, 'BINDING_DISCONNECTED' if bound else 'CAD_CLOSED'
        if len(frames)!=1: return None, None, 'SELECT_TARGET'
        frame=frames[0]
        if on_start_tab(frame):
            return frame, None, 'NO_DOCUMENT'
        try: context=self.context(frame)
        except (RuntimeError, ValueError, OSError): return frame, None, 'BRIDGE_UPDATE_REQUIRED'
        if (context.get('guard_protocol') not in (2,3,4) or not context.get('document',{}).get('id')
            or context.get('native_receiver_missing')):
            return frame, context, 'BRIDGE_UPDATE_REQUIRED'
        if context['document'].get('busy') or context.get('modal'):
            return frame, context, 'CAD_BUSY'
        return frame, context, None

    def recovery_target(self, record):
        original = (record or {}).get("frame")
        if self.binding or not original:
            return self.target()
        original = identity(original)
        if self.alive(original):
            return self.target(recovery_frame=original)
        frame, context, error = self.target()
        # Never describe an unrelated live frame as the current drawing of the dead owner.
        if frame and frame["hwnd"] != original["hwnd"]:
            return None, None, "CAD_CLOSED"
        return frame, context, error

    def _token(self, frame, context):
        if not frame or not context: return ''
        value=[identity(frame),context.get('document',{}).get('id'),context.get('document',{}).get('switch_serial',0)]
        return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()

    def _id(self, value):
        key=value.get('request_id')
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',key):
            raise ValueError('中斷紀錄識別無效，已保留原檔，請檢查安裝。')
        return key

    def _journal(self, record):
        atomic(self.ipc/'toolkit-journal'/(self._id(record)+'.json'),record)

    def _unknown(self, pending, reason):
        record=read(self.ipc/'toolkit-journal'/(self._id(pending)+'.json'), {})
        record.update(request_id=pending['request_id'], command=pending.get('command','unknown'),
                      stage='unknown', reason=reason, interrupted_at=time.time())
        record.setdefault('ts',pending.get('ts',record['interrupted_at']))
        # Legacy metadata lacks a trustworthy target; require a subsequent restart.
        if 'frame' not in record:
            frames=[w for w in self.frames() if w.get('kind')=='autocad']
            record['frame']=pending.get('toolkit_frame') or (identity(frames[0]) if len(frames)==1 else None)
            record['legacy']=True
            record['closed_observed']=not frames and not record['frame']
        if pending.get('toolkit_open_deadline') and read(self.pending, {}).get('request_id') == pending['request_id']:
            atomic(self.pending, dict(pending, toolkit_open_deadline=0))
        atomic(self.recovery, record); self._journal(record)
        return record

    def _quarantine(self, record):
        key=self._id(record); folder=self.ipc/'toolkit-interrupted'/key
        folder.mkdir(parents=True,exist_ok=True)
        # Used only for OS-proven death, an audited query, or proven pre-send
        # failure. Keep evidence locally for diagnosis; never load it again.
        for path in (self.pending,self.ipc/f'autocad_mcp_cmd_{key}.json'):
            if path.exists(): access_ipc_file(os.replace, path, folder/path.name)

    def _retire_late_rejection(self, key, exc):
        """A slow preflight can prove NotSent after the caller has already timed out."""
        deadline = time.monotonic() + 3
        while True:
            try:
                with lease(self.ipc):
                    record = read(self.recovery)
                    if not record or record.get("request_id") != key:
                        return
                    if read(self.pending, {}).get("request_id", key) != key:
                        return
                    self._quarantine(record)
                    record.update(stage="not_sent", finished_at=time.time(), **error_details(exc))
                    self._journal(record)
                    access_ipc_file(self.recovery.unlink, missing_ok=True)
                    return
            except RuntimeError as busy:
                if str(busy) != "DESKTOP_BUSY_OTHER_CLIENT" or time.monotonic() >= deadline:
                    return
                time.sleep(.05)

    def _reconcile(self):
        record=read(self.recovery)
        pending=read(self.pending)
        # An audited query cannot partially modify geometry. Retire its old mail
        # without replay, even if its caller died. Never apply this to arbitrary LISP.
        if record and record.get('command') in READ_COMMANDS:
            key=self._id(record)
            if (not pending or (pending.get('request_id')==key and pending.get('command')==record['command'])):
                self._quarantine(record)
                record.update(stage='archived_readonly',archived_at=time.time())
                self._journal(record);access_ipc_file(self.recovery.unlink);record=None;pending=None
        if not pending and not record:
            orphans=sorted(self.ipc.glob('autocad_mcp_cmd_*.json'))
            if orphans:
                pending=read(orphans[0])
                atomic(self.pending,pending)
        if pending and not record:
            key=self._id(pending)
            frames=[w for w in self.frames() if w.get('kind')=='autocad']
            # This is the one provably harmless legacy exception: no runnable
            # command, empty ping, and the only CAD process postdates the ping.
            if (pending.get('command')=='ping' and pending.get('params')=={} and len(frames)==1
                and float(frames[0]['processStart'])>float(pending.get('ts',float('inf')))
                and not list(self.ipc.glob('autocad_mcp_cmd_*.json'))):
                atomic(self.ipc/'toolkit-journal'/(key+'.json'),dict(request_id=key,command='ping',stage='archived_readonly',ts=time.time()))
                self._quarantine(pending)
            else: record=self._unknown(pending,'previous_sender_interrupted')
        if record:
            key=self._id(record)
            result=read(self.ipc/f'autocad_mcp_result_{key}.json')
            record['completion_received']=bool(result and result.get('request_id')==key)
            if record.get('frame'):
                dead=not self.alive(identity(record['frame']))
            else:
                dead=not any(w.get('kind')=='autocad' for w in self.frames())
            if dead:
                record['closed_observed']=True
                lock_path=self.ipc/'toolkit-input-lock.json'
                lock=read(lock_path,{})
                if (lock.get('request_id')==key and record.get('frame')
                    and lock.get('pid')==record['frame']['pid'] and lock.get('hwnd')==record['frame']['hwnd']):
                    access_ipc_file(lock_path.unlink, missing_ok=True)
                # Do not move a different request if an obsolete client wrote it.
                if not pending or pending.get('request_id')==key: self._quarantine(record)
            if read(self.recovery) != record:
                atomic(self.recovery,record)
        return record

    @staticmethod
    def _recovery_busy(context):
        # The low bit alone may remain in CommandEnded's passive snapshot.
        # All other flags and named commands must still block the probe.
        doc = context["document"]
        return bool(doc.get("busy") or doc.get("command") or doc.get("cmdactive", 0) not in (0, 1))

    def _describe(self, record):
        frame,context,error=self.recovery_target(record)
        token=self._token(frame,context)
        if record and re.fullmatch('[0-9a-f]{32}', record.get('request_id', '')):
            from autocad_snapshot import image_path
            path = image_path(self.root, record['request_id'])
            if path.is_file():
                record = dict(record, screenshot_path=str(path))
        proof=(record or {}).get('in_place_verified',{})
        revoked=read(self.ipc/('toolkit-revoked-'+self._id(record)+'.json'),{}) if record and proof else {}
        same_verified=bool(record and not error and (context or {}).get('guard_protocol')==4
                           and not self._recovery_busy(context)
                           and proof.get('target_token')==token and revoked.get('request_id')==record['request_id']
                           and revoked.get('probe_id')==proof.get('probe_id'))
        reopened=bool(record and record.get('closed_observed') and not error and frame
                      and float(frame['processStart'])>float(record.get('ts',float('inf'))))
        closed = bool(record and record.get("closed_observed"))
        if closed and not reopened:
            frame, context, token, error = None, None, "", "CAD_CLOSED"
        return dict(window_ipc=self.ipc != self.root / "ipc",
                    recovery=record,current_frame=identity(frame),current_document=(context or {}).get('document'),
                    read_available=bool(not error and (context or {}).get('guard_protocol') in (3,4)),
                    write_available=bool(not error and not record),
                    recovery_mode='in_place' if same_verified else 'reopened' if reopened else 'closed' if closed else 'unverified',
                    access_scope='toolkit_managed_only',
                    target_token=token,code=error or ('RECOVERY_REQUIRED' if record else 'READY'),
                    can_confirm=closed or bool(same_verified and not self.pending.exists()
                                               and not list(self.ipc.glob('autocad_mcp_cmd_*.json'))))

    def snapshot(self):
        """Report passive state without taking the execution lease or reconciling orphan files."""
        record = read(self.recovery)
        state = self._describe(record)
        if not record and (self.pending.exists() or next(self.ipc.glob('autocad_mcp_cmd_*.json'), None)):
            state.update(code='DESKTOP_BUSY_OTHER_CLIENT', read_available=False,
                         write_available=False, target_token='')
        return state

    def _state(self):
        return self._describe(self._reconcile())

    def state(self):
        try:
            with lease(self.ipc): return self._state()
        except RuntimeError as exc:
            if str(exc)!='DESKTOP_BUSY_OTHER_CLIENT':raise
            pending=read(self.pending,{})
            active=None
            if pending:
                key=self._id(pending)
                active=dict(request_id=key, command=pending.get('command'),
                            frame=pending.get('toolkit_frame'), ts=pending.get('ts'))
                native=read(self.ipc/f'toolkit-receipt-{key}.json',{})
                if native.get('request_id')==key:active={**active,'native_phase':native.get('phase')}
                if re.fullmatch('[0-9a-f]{32}', key):
                    from autocad_snapshot import image_path
                    path = image_path(self.root, key)
                    if path.is_file():
                        active['screenshot_path'] = str(path)
            return dict(recovery=read(self.recovery),active=active,code=str(exc),can_confirm=False,target_token='')

    def confirm(self, request_id, target_token):
        with lease(self.ipc):
            state=self._state(); record=state['recovery']
            if not record or record['request_id']!=request_id or not state['can_confirm'] or state['target_token'] != (target_token or ''):
                raise ValueError('請先按「檢查並恢復連線」或重新開啟 CAD，再檢查目前圖面。視窗或文件再次變更時需重新檢查。')
            record.update(stage='confirmed_no_replay',confirmed_at=time.time(),confirmed_target=state['current_frame'],confirmed_document=state['current_document'])
            self._journal(record)
            access_ipc_file(self.recovery.unlink)
            return dict(ok=True,message='已確認目前圖面。請回對話重新提出後續操作；先前指令不會自動重送。')

    async def prepare_recovery(self,request_id,target_token,post,timeout=6):
        try:
            with lease(self.ipc):
                state=self._state();record=state.get('recovery')
                frame,context,error=self.recovery_target(record)
                if not record or record['request_id']!=request_id or error or state['target_token']!=target_token:
                    return failed(error or 'RECOVERY_TARGET_CHANGED')
                if context.get('guard_protocol')!=4:return failed('BRIDGE_UPDATE_REQUIRED')
                if self._recovery_busy(context):return failed('CAD_BUSY')
                if (record.get('frame')!=identity(frame) or record.get('legacy')
                    or not record.get('document',{}).get('id')):
                    return failed('RECOVERY_TARGET_CHANGED')
                switched=record.get('document',{}).get('id')!=context['document']['id']
                pending=read(self.pending)
                if pending and pending.get('request_id')!=request_id:return failed('RECOVERY_MAIL_CONFLICT')
                if any(p.name!=f'autocad_mcp_cmd_{request_id}.json' for p in self.ipc.glob('autocad_mcp_cmd_*.json')):
                    return failed('RECOVERY_MAIL_CONFLICT')
                # A native acknowledgement is mandatory: passive idle status
                # cannot prove a delayed notifier is fenced or old work ended.
                for stale in self.ipc.glob('autocad_mcp_recover_*.json'):
                    folder=self.ipc/'toolkit-interrupted-reads';folder.mkdir(exist_ok=True)
                    access_ipc_file(os.replace, stale, folder/(uuid.uuid4().hex+'-'+stale.name))
                result=await self._read_dispatch('toolkit-recover',{'fence_request_id':request_id,'require_application_idle':int(switched),'expected_switch_serial':context['document'].get('switch_serial',0)},post,timeout,frame,context,access='recover')
                payload=result.get('payload') or {}
                if result.get('error')=='RECOVERY_DOCUMENT_BUSY_OR_UNVERIFIED':
                    return failed('RECOVERY_DOCUMENT_BUSY_OR_UNVERIFIED')
                if not result.get('ok'):return result
                if result.get('ok') and switched and 'application_idle' not in payload:
                    return failed('RECOVERY_CROSS_DOCUMENT_UPDATE_REQUIRED')
                revoked=read(self.ipc/f'toolkit-revoked-{request_id}.json',{})
                now_frame,now_context,now_error=self.recovery_target(record)
                probe=payload.get('probe_id')
                verified_token=target_token
                if switched:
                    # COM inspection temporarily activates inactive documents.
                    # Only a native start/end serial proof can account for it.
                    serial=payload.get('verified_switch_serial')
                    if (payload.get('initial_switch_serial')!=context['document'].get('switch_serial',0)
                        or type(serial) is not int or serial<payload['initial_switch_serial']):
                        return failed('RECOVERY_PROOF_INVALID')
                    verified_context={**context,'document':{**context['document'],'switch_serial':serial}}
                    verified_token=self._token(frame,verified_context)
                if (not result.get('ok') or payload.get('fenced_request_id')!=request_id or not probe or probe!=result.get('request_id')
                    or payload.get('document_id')!=context['document']['id']
                    or revoked.get('request_id')!=request_id or revoked.get('probe_id')!=probe
                    or (switched and payload.get('application_idle') is not True)
                    or now_error or self._token(now_frame,now_context)!=verified_token):
                    return result if not result.get('ok') else failed('RECOVERY_PROOF_INVALID')
                self._quarantine(record)
                record.update(in_place_verified=dict(target_token=verified_token,probe_id=probe,at=time.time()))
                atomic(self.recovery,record);self._journal(record)
                return dict(ok=True,message='原視窗已重新連線，舊指令已隔離。請檢查圖面並勾選確認；尚未解除修改暫停。')
        except RuntimeError as exc:
            if str(exc)=='DESKTOP_BUSY_OTHER_CLIENT':return failed(str(exc))
            raise

    async def dispatch(self, command, params, post, timeout=None, *, open_timeout=None):
        if timeout is None:
            timeout = (float(os.environ.get("AUTOCAD_MCP_IPC_LONG_TIMEOUT", "300")) if command == "execute-lisp"
                       else float(os.environ.get("AUTOCAD_MCP_IPC_TIMEOUT", "45")))
            if command == "drawing-open":
                timeout = max(timeout, 45)
                open_timeout = open_timeout or 300
        try:
            with lease(self.ipc):
                recovery=self._reconcile()
                readonly=command in READ_COMMANDS
                if recovery and not readonly:return failed('RECOVERY_REQUIRED')
                frame,context,error=self.target()
                if error:return failed(error)
                expected = self.root / "ipc"
                if context.get("window_ipc") == 1:
                    expected /= "window-" + str(int(frame["hwnd"]))
                if self.ipc != expected:
                    return failed("BRIDGE_UPDATE_REQUIRED")
                if expected != self.root / "ipc" and not readonly:
                    legacy = self.root / "ipc"
                    if legacy_barrier(legacy, frame):
                        return failed("RECOVERY_REQUIRED")
                if command == "execute-lisp":
                    if not (context.get("window_ipc") == 1 and context.get("window_execute_lisp") == 1):
                        return failed("BRIDGE_UPDATE_REQUIRED")
                if readonly:
                    if context.get('guard_protocol') not in (3,4):return failed('BRIDGE_UPDATE_REQUIRED')
                    # An earlier reader can die without its finally block. The
                    # lease proves no managed request is still using these files.
                    # Late read notifications have no path into the write inbox.
                    for stale in self.ipc.glob('autocad_mcp_read_*.json'):
                        folder=self.ipc/'toolkit-interrupted-reads';folder.mkdir(exist_ok=True)
                        access_ipc_file(os.replace, stale, folder/(uuid.uuid4().hex+'-'+stale.name))
                    return await self._read_dispatch(command,params,post,timeout,frame,context)
                is_lt=frame.get('product')=='AutoCAD LT'
                verify_open=command=='drawing-open'
                lt_save_as=is_lt and command=='drawing-save' and bool(params.get('path'))
                if verify_open or lt_save_as:
                    capability='lt_file_operations' if is_lt else 'verified_drawing_open'
                    if context.get(capability)!=1:return failed('BRIDGE_UPDATE_REQUIRED')
                    path=params.get('path')
                    if not isinstance(path,str) or not Path(path).is_absolute() or Path(path).suffix.lower()!='.dwg':
                        return failed('DRAWING_PATH_INVALID')
                    destination=Path(os.path.abspath(path))
                    if verify_open and not destination.is_file():return failed('DRAWING_FILE_NOT_FOUND')
                    params={**params,'path':str(destination)}
                    if verify_open and self._same_drawing_path(context['document'].get('path'),destination):
                        return dict(ok=True,payload='opened: '+str(destination))
                key=uuid.uuid4().hex
                record=dict(request_id=key,command=command,frame=identity(frame),document=context['document'],stage='prepared',ts=time.time())
                self._journal(record)
                request=dict(request_id=key,command=command,toolkit_protocol=2,toolkit_hwnd=frame['hwnd'],
                             toolkit_document=context['document']['id'],toolkit_frame=identity(frame),
                             params={k:v for k,v in params.items() if v is not None},ts=record['ts'])
                if verify_open:
                    request['toolkit_open_deadline']=time.time()+timeout
                try:
                    atomic(self.pending,request)
                    atomic(self.ipc/f'autocad_mcp_cmd_{key}.json',request)
                except OSError:
                    self._quarantine(record)
                    raise
                done = threading.Event()
                try:
                    record['stage']='notifying';self._journal(record)
                    # COM SendCommand may itself block while CAD runs a command.
                    # A daemon notifier keeps MCP responsive and process exit
                    # independent of a wedged COM call. The mailbox is never resent.
                    notices=queue.Queue()
                    def notify():
                        try:
                            post(request)
                        except NotSent as exc:
                            notices.put(exc)
                            done.wait()
                            if self.recovery.exists():
                                self._retire_late_rejection(key, exc)
                        except BaseException as exc:
                            notices.put(exc)
                    threading.Thread(target=notify,daemon=True,name='cad-notify-'+key[:8]).start()
                    deadline=time.monotonic()+timeout
                    snapshot_at = time.monotonic() + 15
                    open_limit = deadline - timeout + max(timeout, open_timeout or timeout)
                    activation_requested=False
                    last_open_observation = None
                    dismissed_dialogs = []
                    dialog_checks = 0
                    next_dialog_check = 0
                    while True:
                        result_path=self.ipc/f'autocad_mcp_result_{key}.json'
                        result=read(result_path)
                        native=read(self.ipc/f'toolkit-receipt-{key}.json',{})
                        if verify_open and native.get('phase') != 'result_write_failed':
                            # Only extend a live, acknowledged load. Renew the native
                            # activation lease too, without reposting the command.
                            if (open_limit > deadline and native.get('request_id') == key
                                and native.get('phase') == 'opening_document'
                                and native.get('document_id') == request['toolkit_document']
                                and time.monotonic() < deadline
                                and time.time() < request['toolkit_open_deadline']):
                                pending = read(self.pending, {})
                                if pending == request:
                                    deadline = open_limit
                                    request = dict(request, toolkit_open_deadline=time.time() + deadline - time.monotonic())
                                    atomic(self.pending, request)
                            opened = read(self.ipc/f'toolkit-opened-{key}.json', {})
                            if opened.get('request_id') == key:
                                native = opened
                            if (dialog_checks < 12 and next_dialog_check <= time.monotonic() < deadline
                                    and not (result and result.get('request_id') == key and not result.get('ok'))
                                    and not window_enabled(frame)):
                                dialog_checks += 1
                                next_dialog_check = time.monotonic() + .8
                                dismissed = await asyncio.to_thread(cad_dialog.auto_dismiss_if_allowed, self.root, frame)
                                if dismissed:
                                    dismissed_dialogs.append(dismissed)
                        if verify_open and not (result and result.get('request_id')==key and not result.get('ok')):
                            # The native command can return to its originating document after Open.
                            # Wait for its native handle receipt before activating the
                            # new tab and observing the new active document context.
                            result=None
                            if (native.get('request_id')==key and native.get('phase')=='opened_document'
                                and native.get('document_id')==context['document']['id']):
                                live_frame,live_context,live_error=self.target()
                                if not live_error and identity(live_frame)==identity(frame):
                                    live_doc=live_context['document']
                                    if (live_doc['id']!=context['document']['id']
                                        and self._same_drawing_path(live_doc.get('path'),destination)):
                                        # Open can briefly activate the target, then deliver
                                        # additional document-switch events before settling.
                                        observation = (live_doc["id"], live_doc.get("switch_serial"))
                                        if observation == last_open_observation:
                                            result=dict(request_id=key,ok=True,payload='opened: '+str(destination),
                                                        opened_document=dict(frame=identity(live_frame), document=live_doc,
                                                                             path=str(destination)))
                                        last_open_observation = observation
                                    elif (not native.get('native_activation') and not activation_requested
                                          and live_context.get('phase')=='idle'
                                          and live_doc['id']==context['document']['id']
                                          and not live_doc.get('command')
                                          # CommandEnded can publish bit 1 before it clears.
                                          # target() already checked native busy and modal state.
                                          and live_doc.get('cmdactive', 0) in (0, 1)):
                                        last_open_observation = None
                                        handle=native.get('document_hwnd')
                                        if type(handle) is int and handle>0 and self.activate_document:
                                            # Activation can settle after this Windows call returns. Dispatch
                                            # it once and wait for the same frame to report the exact DWG.
                                            activation_requested=self.activate_document(frame,handle,destination)
                                    else:
                                        last_open_observation = None
                                else:
                                    last_open_observation = None
                        if ((result and result.get('request_id') == key
                             and result.get('error') == 'NATIVE_RESULT_SERIALIZATION_FAILED')
                                or (native.get('request_id') == key and native.get('phase') == 'result_write_failed')):
                            self._unknown(request, 'native_result_write_failed')
                            return failed('NATIVE_RESULT_WRITE_FAILED')
                        if result and result.get('request_id')==key:
                            if result.get("ok") and dismissed_dialogs:
                                # The session forwards only payload to CommandResult.
                                result["dismissed_dialogs"] = dismissed_dialogs
                                result["payload"] = dict(message=result["payload"], dismissed_dialogs=dismissed_dialogs)
                            record.update(stage='completed',finished_at=time.time(),ok=result.get('ok',False))
                            self._journal(record)
                            atomic(self.ipc/'pcad-receipts'/(key+'.json'),result)
                            access_ipc_file(self.pending.unlink, missing_ok=True)
                            access_ipc_file((self.ipc/f'autocad_mcp_cmd_{key}.json').unlink, missing_ok=True)
                            access_ipc_file(result_path.unlink, missing_ok=True)
                            return result
                        if not notices.empty():raise notices.get_nowait()
                        waiting = native.get('request_id') == key and native.get('phase') == 'waiting_input'
                        if snapshot_at is not None and (waiting or time.monotonic() >= min(snapshot_at, deadline)):
                            snapshot_at = None
                            self._capture_stall(frame, key)
                        if waiting:
                            self._unknown(request,'native_waiting_for_input')
                            return failed('RECOVERY_REQUIRED')
                        if not self.alive(identity(frame)):
                            self._unknown(request,'cad_process_closed');self._reconcile()
                            return failed('RECOVERY_REQUIRED')
                        if time.monotonic()>=deadline:
                            self._unknown(request,'completion_timeout')
                            return failed('RECOVERY_REQUIRED')
                        await asyncio.sleep(.1)
                except NotSent as exc:
                    record.update(stage='not_sent',finished_at=time.time(),**error_details(exc))
                    self._quarantine(record)
                    self._journal(record)
                    return failed(exc.code)
                except BaseException as exc:
                    # Includes cancellation/relay termination. OS death is handled
                    # from durable pending+journal by the next observer.
                    unknown=self._unknown(request,'sender_or_notification_interrupted')
                    unknown.update(**error_details(exc));atomic(self.recovery,unknown);self._journal(unknown)
                    self._reconcile()
                    raise
                finally:
                    done.set()
        except RuntimeError as exc:
            if str(exc)=='DESKTOP_BUSY_OTHER_CLIENT':return failed(str(exc))
            raise

    @staticmethod
    def _same_drawing_path(actual, expected):
        return bool(actual) and os.path.normcase(os.path.normpath(actual))==os.path.normcase(os.fspath(expected))

    def _capture_stall(self, frame, key):
        if os.name != 'nt' or frame.get('product') not in ('AutoCAD', 'AutoCAD LT'):
            return
        try:
            from autocad_snapshot import attempt
            threading.Thread(target=attempt, args=(self.root, frame, key),
                             daemon=True, name='cad-snapshot-' + key[:8]).start()
        except (ImportError, RuntimeError):
            pass  # A missing diagnostic must never interrupt a live CAD request.

    async def _read_dispatch(self,command,params,post,timeout,frame,context,access='read'):
        key=uuid.uuid4().hex
        request=dict(request_id=key,command=command,params=params,toolkit_protocol=4 if access=='recover' else 3,
                     toolkit_hwnd=frame['hwnd'],toolkit_frame=identity(frame),
                     toolkit_document=context['document']['id'],access=access,ts=time.time())
        mail=self.ipc/f'autocad_mcp_{access}_{key}.json'
        result_path=self.ipc/f'autocad_mcp_result_{key}.json'
        record=dict(request_id=key,command=command,access=access,frame=identity(frame),ts=request['ts'],stage='prepared')
        self._journal(record);atomic(mail,request)
        notices=queue.Queue()
        def notify():
            try:post(request)
            except BaseException as exc:notices.put(exc)
        threading.Thread(target=notify,daemon=True,name='cad-read-'+key[:8]).start()
        deadline=time.monotonic()+timeout
        snapshot_at = time.monotonic() + 15
        try:
            while True:
                result=read(result_path)
                if (not result and access == 'read' and time.monotonic() >= snapshot_at):
                    snapshot_at = float('inf')
                    self._capture_stall(frame, key)
                if result and result.get('request_id')==key:
                    record.update(stage='completed',ok=result.get('ok',False));return result
                if not notices.empty():raise notices.get_nowait()
                if not self.alive(identity(frame)):raise RuntimeError('CAD_CLOSED')
                if time.monotonic()>=deadline:raise TimeoutError('read completion timeout')
                await asyncio.sleep(.05)
        except Exception as exc:
            record.update(stage='read_failed',**error_details(exc))
            result=failed(exc.code if isinstance(exc,NotSent) else 'READ_FAILED')
            result.update(error_type=type(exc).__name__,error_detail=str(exc)[:1600]);return result
        finally:
            # A delayed c:mcp-read can only inspect the read inbox. It can NEVER
            # fall through to an abandoned write, even after recovery is cleared.
            access_ipc_file(mail.unlink, missing_ok=True);access_ipc_file(result_path.unlink, missing_ok=True)
            record['finished_at']=time.time();self._journal(record)


def recovery_channels(root):
    """Return each mailbox with outstanding evidence, including closed windows."""
    base = Path(root) / "ipc"
    directories = [d for d in sorted(base.glob("window-*")) if d.name[7:].isdigit() and d.is_dir()]
    for directory in [*directories, base]:
        if ((directory / "toolkit-recovery.json").exists() or (directory / "pcad-pending.json").exists()
                or next(directory.glob("autocad_mcp_cmd_*.json"), None)):
            channel = local_channel(root, desktop=False)
            channel._set_directory(directory)
            yield channel


def recovery_by_id(root, request_id):
    for channel in recovery_channels(root):
        if read(channel.recovery, {}).get("request_id") == request_id:
            return channel
    return None


def recovery_directory(root, channel=None):
    """Prefer the live mailbox. Never attach a closed window's unrelated DWG to it."""
    base = Path(root) / "ipc"
    if (base / "toolkit-recovery.json").exists() or (base / "pcad-pending.json").exists():
        return base
    entries = [entry for pattern in ("toolkit-recovery.json", "pcad-pending.json", "autocad_mcp_cmd_*.json")
               for entry in sorted(base.glob("window-*/" + pattern))
               if entry.parent.name[7:].isdigit() and entry.is_file()]
    if not entries or channel is None:
        return entries[0].parent if entries else None
    frames = [f for f in channel.frames() if f.get("kind") == "autocad" and f.get("visible", True)]
    live = {base / ("window-" + str(f["hwnd"])) for f in frames}
    for entry in entries:
        if entry.parent in live:
            return entry.parent
    if not frames:
        return entries[0].parent
    # Keep unknown/legacy records and the original file's reopening path protected.
    # Only filter the desktop view. No records are moved, confirmed or replayed.
    paths = []
    for frame in frames:
        try:
            path = channel.context(frame)["document"].get("path")
        except (KeyError, RuntimeError, ValueError, OSError):
            path = None
        if not path or not os.path.isabs(path):
            return entries[0].parent
        paths.append(os.path.normcase(os.path.normpath(path)))
    for entry in entries:
        record = read(entry, {})
        original = record.get("frame")
        path = (record.get("document") or {}).get("path")
        if (not original or not path or not os.path.isabs(path)
                or entry.parent.name != "window-" + str(original.get("hwnd"))
                or not all(k in original for k in ("pid","processStart"))
                or channel.alive(original)
                or os.path.normcase(os.path.normpath(path)) in paths):
            return entry.parent
    return None


def local_channel(root, binding=None, *, desktop=True):
    import window_scan
    from autocad_context import read_context
    from rhino_instances import process_start
    def alive(frame):
        # Creation time can remain readable after termination while ANY handle
        # references the process object. Check the OS signalled state first.
        import ctypes
        from ctypes import wintypes as W
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=[W.DWORD,W.BOOL,W.DWORD];kernel.OpenProcess.restype=W.HANDLE
        kernel.WaitForSingleObject.argtypes=[W.HANDLE,W.DWORD];kernel.CloseHandle.argtypes=[W.HANDLE]
        handle=kernel.OpenProcess(0x101000,False,int(frame['pid']))
        if not handle:return ctypes.get_last_error()!=87
        try:
            if kernel.WaitForSingleObject(handle,0)==0:return False
            start=process_start(frame['pid'])
            return start is None or abs(start-float(frame['processStart']))<.001
        finally:kernel.CloseHandle(handle)
    def context(frame):
        value=read_context(root,frame)
        u,_=window_scan.api();value['modal']=not bool(u.IsWindowEnabled(int(frame['hwnd'])))
        if frame.get('product')=='AutoCAD':
            value['native_receiver_missing']=not window_scan.autocad_mdi_client(frame)
        return value
    def activate_document(frame,handle,destination):
        import win32con
        import win32gui
        import win32process
        attempted=False
        try:
            hwnd=frame['hwnd']
            mdi=win32gui.FindWindowEx(hwnd,0,'MDIClient',None)
            if (not mdi or not win32gui.IsWindowEnabled(hwnd) or win32gui.GetParent(handle)!=mdi
                or win32process.GetWindowThreadProcessId(handle)[1]!=frame['pid']
                or win32gui.GetWindowText(handle).casefold()!=destination.name.casefold()):
                return False
            attempted=True
            win32gui.SendMessageTimeout(mdi,win32con.WM_MDIACTIVATE,handle,0,win32con.SMTO_ABORTIFHUNG,1000)
        except win32gui.error:
            pass
        # Once sent, even a timeout can be followed by a late switch.
        return attempted
    channel = Channel(root,lambda:window_scan.scan(include_hidden=True),context,alive,activate_document,binding)
    if binding is None and desktop:
        directory = recovery_directory(root, channel)
        if directory is not None:
            channel._set_directory(directory)
            return channel
    return channel.route()
