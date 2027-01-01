"""Route the pinned file-IPC backend to exactly one verified CAD main frame."""
import asyncio
from functools import wraps
import os
import threading
from pathlib import Path
import time
import uuid

import window_scan
from cad_launch import list_managed_windows
from autocad_channel import BindingDisconnected, failed
from window_store import CadBusy, Store, window_lock

def choose_window(windows):
    return dict(ok=False, state="choose_window", code="SELECT_TARGET", windows=windows,
                message="偵測到多個 AutoCAD 視窗。請比對 windows 清單中的 document/documentPath 自動呼叫 request_window_binding(window_name=...)；若仍無法判斷目標，請直接在 AI 對話內詢問使用者要操作哪一個視窗名稱。")


class Conversation:
    def __init__(self, root):
        self.root = Path(root)
        self.require_selection = False
        self.request_id = None
        self.binding_id = None
        self.owner_lock = None
        self.selection_lock = threading.RLock()
        self.idle_timer = None

    def idle_after(self, seconds=60):
        with self.selection_lock:
            if self.idle_timer:
                self.idle_timer.cancel()
                self.idle_timer = None
            if seconds is None or not self.binding_id:
                return
            key = self.binding_id
            def release():
                with self.selection_lock:
                    if self.idle_timer is timer and self.binding_id == key:
                        Store(self.root).yield_autocad(key)
            timer = threading.Timer(seconds, release)
            timer.daemon = True
            self.idle_timer = timer
            timer.start()

    def bound_window(self, binding_id, *, reclaim=True, locked=False):
        store = Store(self.root)
        try:
            bound = store.binding(binding_id, include_superseded=reclaim)
            if bound["window"].get("kind", "autocad") != "autocad" or not window_scan.valid(bound["window"]):
                raise BindingDisconnected
            if not bound.get("active", True):
                bound = store.claim_window(bound["window_id"], kind="autocad", reclaim=binding_id, locked=locked,
                                           preflight=lambda: self.check_target(bound["window"]))
            return bound
        except CadBusy:
            raise
        except ValueError as exc:
            if str(exc) in ("BRIDGE_UPDATE_REQUIRED", "NO_DOCUMENT", "SELECT_TARGET"):
                raise
            raise BindingDisconnected from exc

    def check_target(self, window):
        from autocad_channel import local_channel
        channel = local_channel(self.root, lambda: {"window": window})
        _, _, error = channel.target()
        if error == "CAD_BUSY" and refresh_idle_context(channel):
            _, _, error = channel.target()
        if error == "CAD_BUSY":
            raise CadBusy()
        if error:
            raise ValueError(error)

    def select(self, name, label=None):
        return self.request(label, window_name=name)

    def ensure_bound(self):
        with self.selection_lock:
            return self._ensure_bound()

    def _ensure_bound(self):
        if self.binding_id:
            try:
                self.bound_window(self.binding_id)
            except CadBusy:
                return failed("CAD_BUSY")
            except BindingDisconnected:
                return failed("BINDING_DISCONNECTED")
            except ValueError as exc:
                return failed(str(exc))
            return None
        if self.require_selection or self.request_id:
            windows = list_managed_windows(self.root, "autocad")
            return choose_window(windows) if len(windows) > 1 else dict(failed("SELECT_TARGET"), windows=windows)
        result = self.request(implicit=True)
        return None if result.get("state") == "bound" else result

    def request(self, label=None, window_name=None, open_picker=False, *, implicit=False):
        with self.selection_lock:
            return self._request(label, window_name, open_picker=open_picker, implicit=implicit)

    def _request(self, label, window_name, *, implicit, open_picker=False):
        from autocad_context import on_start_tab
        from autocad_channel import legacy_barrier
        store = Store(self.root)
        windows = list_managed_windows(self.root, "autocad")
        name = window_name.strip() if window_name is not None else None
        if name is not None:
            self.require_selection = True
        if self.request_id:
            previous = store.request_status(self.request_id)
            if previous["state"] == "bound":
                if name is not None and previous["window_name"] != name:
                    raise ValueError("此連線已綁定其他視窗，不能自動轉交。")
                self.binding_id = previous["binding_id"]
                result = self.ensure_bound() or previous
                self.idle_after()
                return result
            if previous["state"] == "pending":
                if name is None:
                    return previous if open_picker or len(windows) < 2 else choose_window(windows)
                store.cancel(self.request_id)
                # A simultaneous desktop claim wins if it committed before cancellation.
                if store.request_status(self.request_id)["state"] == "bound":
                    raise ValueError("選窗已完成，請先用 get_window_binding 核對綁定。")
                self.request_id = None
        matches = [w for w in windows if name is None or w["window_name"] == name]
        if not matches:
            if name is not None:
                raise ValueError("找不到唯一符合名稱的 AutoCAD 視窗。")
            return failed("CAD_CLOSED")
        if len(matches) > 1:
            if implicit or open_picker is not True:
                return choose_window(matches)
            from rhino_router import wake_ui
            request = store.request(label, kind="autocad", owner_lock=self.owner_lock)
            try:
                wake_ui(self.root)
            except Exception:
                store.cancel(request["request_id"])
                raise
            self.request_id, self.binding_id = request["request_id"], None
            return request
        w = matches[0]
        # A named frame may appear before its per-document bridge loads.
        deadline = time.monotonic() + 25
        while name is not None and not w.get("document_epoch") and not on_start_tab(w):
            if not window_scan.valid(w):
                return failed("BINDING_DISCONNECTED")
            if time.monotonic() >= deadline:
                return dict(ok=False, code="BRIDGE_NOT_READY", retry_automatically=False,
                            error="指定視窗仍未提供圖面狀態。請先確認載入與對話框，不要直接重裝外掛。")
            time.sleep(.4)
            window_scan.refresh(self.root)
            w = next((item for item in store.candidates("autocad", name) if item["window_id"] == w["window_id"]), None)
            if not w:
                return failed("BINDING_DISCONNECTED")
        if on_start_tab(w):
            return failed("NO_DOCUMENT")
        try:
            bound = store.claim_window(w["window_id"], kind="autocad", name=name, label=label,
                                       owner_lock=self.owner_lock, preflight=lambda: self.check_target(w))
        except CadBusy:
            return failed("CAD_BUSY")
        except ValueError as exc:
            code = str(exc).split(":")[0]
            return failed(code if code.isupper() else "BRIDGE_UPDATE_REQUIRED")
        self.request_id, self.binding_id = bound["request_id"], bound["id"]
        self.idle_after()
        state = store.request_status(self.request_id)
        base = self.root / "ipc"
        if legacy_barrier(base, w) or (base / f'window-{w["hwnd"]}' / "toolkit-recovery.json").exists():
            state.update(recovery_required=True, message="視窗已綁定。先前中斷仍待確認，寫入維持暫停。")
        return state

    async def status(self, request_id, wait_seconds=0):
        if not self.request_id or request_id != self.request_id:
            raise ValueError("這個選窗要求不屬於目前的 MCP 連線。")
        deadline = time.monotonic() + min(max(int(wait_seconds), 0), 45)
        store = Store(self.root)
        while True:
            value = store.request_status(request_id)
            if value["state"] != "pending" or time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(0.25, max(0, deadline-time.monotonic())))
        if value["state"] == "bound":
            self.binding_id = value["binding_id"]
            try:
                self.bound_window(self.binding_id)
                self.idle_after()
            except CadBusy:
                return failed("CAD_BUSY")
            except BindingDisconnected:
                value.update(state="disconnected", code="BINDING_DISCONNECTED", retry_automatically=False)
                value.pop("binding_id", None)
            except ValueError as exc:
                return failed(str(exc))
        elif value["state"] == "disconnected":
            value.update(code="BINDING_DISCONNECTED", retry_automatically=False)
        return value

    def close(self):
        self.idle_after(None)
        store = Store(self.root)
        if self.binding_id:
            store.release(self.binding_id)
        elif self.request_id:
            state = store.request_status(self.request_id)
            if state["state"] == "bound":
                store.release(state["binding_id"])
            else:
                store.cancel(self.request_id)


def guard_bound_tool(conversation, safe, encode):
    """Return the closed-binding result before the vendor backend tries to attach."""
    def decorator(tool_name):
        def wrap(function):
            delegated = safe(tool_name)(function)

            @wraps(function)
            async def checked(*args, **kwargs):
                if not os.environ.get("TOOLKIT_PASSIVE_PROBE"):
                    error = await asyncio.to_thread(conversation.ensure_bound)
                    if error:
                        return encode(error)
                conversation.idle_after(None)
                try:
                    return await delegated(*args, **kwargs)
                finally:
                    conversation.idle_after()

            return checked
        return wrap
    return decorator


def refresh_idle_context(channel, *, recovery_id=None):
    '''Repair a latched command-start observation without cancelling a command.'''
    import re
    from autocad_channel import identity, lease, read
    from window_store import active_mail

    def target():
        return channel.recovery_target(read(channel.recovery)) if recovery_id else channel.target()

    try:
        frame, ctx, error = target()
        if error != "CAD_BUSY" or not frame or frame.get("product") != "AutoCAD":
            return False
        doc = ctx["document"]
        if (ctx.get("modal") or ctx.get("phase") != "idle" or not doc.get("busy")
                or doc.get("cmdactive") != 0 or doc.get("command") != ""
                or not doc.get("path") or not re.fullmatch(r"[0-9.,-]+", doc.get("id", ""))
                or type(doc.get("switch_serial")) is not int
                or channel.ipc.name != "window-" + str(frame["hwnd"])):
            return False
        with lease(channel.ipc):
            for directory in (channel.ipc, channel.root / "ipc"):
                if recovery_id and directory == channel.ipc:
                    record = read(channel.recovery, {})
                    if (record.get("request_id") != recovery_id or record.get("frame") != identity(frame)
                            or record.get("legacy") or active_mail(directory)):
                        return False
                    continue
                if ((directory / "toolkit-recovery.json").exists()
                        or (directory / "pcad-pending.json").exists()
                        or next(directory.glob("autocad_mcp_cmd_*.json"), None)):
                    return False
            import pythoncom
            pythoncom.CoInitialize()
            try:
                app = matching_full_application(frame["hwnd"])
                if not app or not app.GetAcadState().IsQuiescent:
                    return False
                active = app.ActiveDocument
                if (Path(active.FullName) != Path(doc["path"]) or active.GetVariable("CMDACTIVE") != 0
                        or active.GetVariable("CMDNAMES") != "" or target() != (frame, ctx, error)):
                    return False
                # Recheck inside the document too. No external path or user code is interpolated.
                active.SendCommand(
                    f'(if (and (= *mcp-toolkit-document-id* "{doc["id"]}") '
                    f'(= (vl-bb-ref \'mcp-toolkit-switch-serial) {doc["switch_serial"]}) '
                    '(= *mcp-toolkit-phase* "idle") (= (getvar "CMDACTIVE") 0) '
                    '(= (getvar "CMDNAMES") "")) (mcp-toolkit-command-end nil nil))\n')
                return target()[2] is None
            finally:
                pythoncom.CoUninitialize()
    except Exception:
        # Unavailable COM, changed document, active sender or failed refresh: stay blocked.
        return False


def matching_full_application(hwnd):
    import pythoncom
    import win32com.client
    def match(value):
        for attr in ("Application", None):
            try:
                app = getattr(value, attr) if attr else value
                if int(app.HWND) == hwnd:
                    return app
            except Exception:
                continue
        return None
    try:
        app = win32com.client.GetActiveObject("AutoCAD.Application")
    except pythoncom.com_error as exc:
        if exc.hresult not in (-2147221021, -2147221005):
            raise
        app = None
    if app is not None and int(app.HWND) == hwnd:
        return app
    # The Running Object Table may contain each opened drawing even if the
    # global application ProgID resolves to a different AutoCAD process.
    table = pythoncom.GetRunningObjectTable()
    enum = table.EnumRunning()
    for i in range(128):
        objects = enum.Next(1)
        if not objects: break
        try:
            name = objects[0].GetDisplayName(pythoncom.CreateBindCtx(0), None)
            if not (name.lower().endswith(".dwg") or "autocad" in name.lower()):
                continue
            app = match(win32com.client.Dispatch(table.GetObject(objects[0])))
            if app: return app
        except Exception:
            continue
    return None


def find_managed_window(conversation=None):
    frames = [w for w in window_scan.scan() if w['kind'] == 'autocad' and w.get('visible', True)]
    if conversation:
        store = Store(conversation.root)
        if conversation.binding_id:
            from autocad_channel import identity
            try:
                bound = store.binding(conversation.binding_id, include_superseded=True)
            except ValueError:
                return None
            frames = [frame for frame in frames if identity(frame) == identity(bound["window"])]
        elif conversation.request_id or getattr(conversation, "require_selection", False):
            return None
        elif len(frames) == 1 and not os.environ.get("TOOLKIT_PASSIVE_PROBE"):
            if conversation.ensure_bound():
                return None
            return int(conversation.bound_window(conversation.binding_id)["window"]["hwnd"])
    if len(frames)!=1:return None
    # The backend rechecks this selection before dispatching. Never choose by title.
    return int(frames[0]['hwnd'])

def post_window_text(hwnd, text):
    # Once a character is posted, any problem is an uncertain send. The
    # channel retains its existing recovery behavior and never resends it.
    import ctypes
    from ctypes import wintypes as W
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    user32.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    user32.PostMessageW.restype = W.BOOL
    for char in text + '\r':
        if not user32.PostMessageW(hwnd, 0x0102, ord(char), 0):
            raise ctypes.WinError(ctypes.get_last_error())


def guarded_backend(base,CommandResult,conversation=None):
    class ManagedBackend(base):
        def _post_text(self,text):
            from autocad_channel import NotSent
            frame=self._toolkit_frame
            current=[w for w in window_scan.scan() if w['kind']=='autocad' and w.get('visible',True)]
            if not any(all(frame[k]==w[k] for k in ('pid','hwnd','processStart')) for w in current):
                raise NotSent('SELECT_TARGET','AutoCAD／LT 目標已變更，此次指令未傳送。')
            if frame.get('product')=='AutoCAD LT':
                # Validate the child still belongs to the exact main frame. A
                # failed PostMessage is an interruption, never a successful send.
                import ctypes
                from ctypes import wintypes as W
                u=ctypes.WinDLL('user32',use_last_error=True)
                u.IsChild.argtypes=[W.HWND,W.HWND];u.IsChild.restype=W.BOOL
                target=self._command_hwnd or self._hwnd
                if target!=self._hwnd and not u.IsChild(self._hwnd,target):raise NotSent('SELECT_TARGET','AutoCAD LT 收件視窗已變更。')
                post_window_text(target, text)
                return
            # Full AutoCAD supports native automation. LT never takes this branch.
            import pythoncom,win32com.client
            pythoncom.CoInitialize()
            try:
                import time
                deadline=time.monotonic()+3
                while True:
                    phase='get_application'
                    try:
                        app=matching_full_application(int(frame['hwnd']))
                        phase='verify_hwnd'
                        if app is None:
                            # Multiple full editions can share one COM ProgID. Its
                            # returned object cannot be used for another frame.
                            target = window_scan.autocad_mdi_client(frame)
                            if not target or text not in ('(c:mcp-read)', '(c:mcp-dispatch)', '(c:mcp-recover)'):
                                raise NotSent('SELECT_TARGET','找不到已綁定視窗的原生 AutoCAD 收件視窗，未傳送。')
                            # Keep sending outside the COM preflight retry loop.
                            break
                        phase='get_document';doc=app.ActiveDocument
                        phase='check_cmdactive'
                        if doc.GetVariable('CMDACTIVE')!=0:raise NotSent('CAD_BUSY','AutoCAD 有進行中的指令，未傳送；不會自動取消。')
                        break
                    except NotSent:raise
                    except Exception as exc:
                        # Retry ONLY read-only preflight calls rejected as busy.
                        # Never retry SendCommand or any drawing operation.
                        if (isinstance(exc,AttributeError) or getattr(exc,'hresult',None) in (-2147418111,-2147417846)) and time.monotonic()<deadline:
                            pythoncom.PumpWaitingMessages();time.sleep(.1);continue
                        raise NotSent('CAD_BUSY','通知前檢查失敗 ['+phase+']：'+str(exc)) from exc
                if app is None:
                    post_window_text(target, text)
                else:
                    # Once SendCommand is invoked, even a COM exception is uncertain.
                    doc.SendCommand(text+'\n')
            finally:pythoncom.CoUninitialize()
        async def initialize(self):
            # Initialization must not replay a ping or hide recovery behind a
            # cached failed backend. Native loading belongs to the owned bundle.
            self._channel()
            return await self.status()

        def _attach(self,frame):
            changed=getattr(self,'_toolkit_frame',None)!=frame
            self._toolkit_frame=frame;self._hwnd=int(frame['hwnd'])
            self._command_hwnd=self._find_command_line_hwnd()
            if changed or self._screenshot_provider is None:
                try:
                    from autocad_mcp.screenshot import Win32ScreenshotProvider
                    self._screenshot_provider=Win32ScreenshotProvider(self._hwnd)
                except Exception:self._screenshot_provider=None

        def _channel(self, binding_id=None):
            from autocad_channel import local_channel
            if conversation is None:
                if not hasattr(self, "_toolkit_channel"):
                    self._toolkit_channel = local_channel(self._ipc_dir.parent)
                return self._toolkit_channel
            root = self._ipc_dir.parent
            def binding():
                if binding_id:
                    return conversation.bound_window(binding_id, reclaim=False)
                if conversation.request_id or getattr(conversation, "require_selection", False):
                    raise ValueError("請先完成選窗。")
                return None
            return local_channel(root, binding)

        async def status(self):
            channel=self._channel(conversation.binding_id if conversation else None)
            state=channel.snapshot()
            if state["code"] == "CAD_BUSY" and conversation and conversation.binding_id:
                if refresh_idle_context(channel):
                    state=channel.snapshot()
            return CommandResult(ok=True,payload={'backend':'file_ipc','hwnd':(state.get('current_frame') or {}).get('hwnd'),
                                                  'recovery':state,'ready':state['code']=='READY',
                                                  'capabilities':self.capabilities.__dict__})

        async def get_screenshot(self):
            from autocad_channel import identity
            frame,_,error=self._channel(conversation.binding_id if conversation else None).target()
            if error or not frame or identity(frame)!=identity(getattr(self,'_toolkit_frame',None)):
                return CommandResult(ok=False,error='AutoCAD 截圖目標已變更，請重新檢查視窗。')
            from autocad_mcp.screenshot import Win32ScreenshotProvider
            image=Win32ScreenshotProvider(frame['hwnd']).capture()
            return CommandResult(ok=True,payload=image) if image else CommandResult(ok=False,error='AutoCAD 截圖失敗。')

        async def execute_lisp(self, code: str):
            long_timeout = float(os.environ.get("AUTOCAD_MCP_IPC_LONG_TIMEOUT", "300"))

            if not conversation or not conversation.binding_id:
                return CommandResult(ok=False, error=failed("SELECT_TARGET")["error"])
            if not isinstance(code, str) or not code.strip() or "\x00" in code or len(code) > 262144:
                return CommandResult(ok=False, error="INVALID_LISP_SOURCE")
            return await self._dispatch("execute-lisp", {"toolkit_lisp_source": code}, timeout=long_timeout)

        async def _dispatch(self,command,params,timeout=None):
            import os
            from autocad_channel import identity
            from contextlib import nullcontext
            binding_id=conversation.binding_id if conversation else None
            channel = None
            def post(request):
                from autocad_channel import NotSent
                frame,context,error=channel.target()
                if error or identity(frame)!=request['toolkit_frame'] or context['document']['id']!=request['toolkit_document']:
                    raise NotSent(error or 'TARGET_DOCUMENT_CHANGED_NOT_EXECUTED','送出前視窗或文件已變更。')
                try:self._attach(frame)
                except Exception as exc:raise NotSent('CAD_BUSY','通知前附加失敗：'+str(exc)) from exc
                self._post_text('(c:mcp-read)' if request.get('access')=='read' else '(c:mcp-dispatch)')
            try:
                try:
                    owner = Store(conversation.root).binding(binding_id, include_superseded=True) if binding_id else None
                except ValueError as exc:
                    raise BindingDisconnected from exc
                # After acquiring the lock, recheck the exact window before sending.
                with window_lock(self._ipc_dir.parent, owner["window_id"], timeout=.5) if owner else nullcontext():
                    if owner:
                        owner = conversation.bound_window(binding_id, locked=True)
                    channel = self._channel(binding_id)
                    if owner:
                        refresh_idle_context(channel)
                    if timeout is None:
                        timeout = float(os.environ.get("AUTOCAD_MCP_IPC_TIMEOUT", "45"))
                        if command == "drawing-open":
                            timeout = max(timeout, 45.0)
                    if command == "drawing-open":
                        value = await channel.dispatch(command, params, post, timeout=timeout, open_timeout=300.0)
                    else:
                        value = await channel.dispatch(command, params, post, timeout=timeout)
                    if owner and command == "drawing-open" and value.get("ok") and value.get("opened_document"):
                        from autocad_context import binding_document
                        Store(conversation.root).observe(binding_id, dict(kind="autocad", **binding_document(
                            value["opened_document"])))
                return CommandResult(ok=value.get('ok',False),payload=value.get('payload'),error=value.get('error'))
            except (CadBusy, TimeoutError):
                return CommandResult(ok=False,error=failed("CAD_BUSY")["error"])
            except BindingDisconnected:
                return CommandResult(ok=False,error=failed('BINDING_DISCONNECTED')['error'])
            except Exception as exc:
                return CommandResult(ok=False,error='此次指令已停止；請用 get_recovery_state 查詢中斷狀態。'+str(exc))
            finally:
                # The dispatch lock is released first. A separate native recovery
                # barrier still fences all writes while the old outcome is unknown.
                if binding_id and channel is not None and channel.recovery.is_file():
                    Store(conversation.root).yield_autocad(binding_id)
    return ManagedBackend

def main():
    from autocad_mcp.backends import file_ipc
    from autocad_mcp.backends.base import CommandResult
    conversation = Conversation(Path(os.environ["AUTOCAD_MCP_IPC_DIR"]).parent)
    file_ipc.find_autocad_window = lambda: find_managed_window(conversation)
    file_ipc.FileIPCBackend=guarded_backend(file_ipc.FileIPCBackend,CommandResult,conversation)
    from autocad_mcp import client
    client._safe = guard_bound_tool(conversation, client._safe, client._json)
    from autocad_mcp.server import main as run, mcp

    @mcp.tool()
    async def request_window_binding(label: str = "", window_name: str | None = None, open_picker: bool = False) -> dict:
        """Bind a named or single AutoCAD window directly. For multiple windows match document/documentPath in the returned windows and bind by window_name. Only open_picker=true requests manual selection."""
        return await asyncio.to_thread(conversation.request, label, window_name, open_picker)

    @mcp.tool()
    async def get_window_binding(request_id: str, wait_seconds: int = 0) -> dict:
        """Check only this connection's selection, then direct CAD tools to the chosen window and document."""
        return await conversation.status(request_id, wait_seconds)

    @mcp.tool()
    def open_review_drawing(path: str, window_name: str = "AutoCAD 02") -> dict:
        """Open the bound, saved active DWG read-only in an unbound review window, even from Start. Keep the source binding and tabs. Never retry an unverified result automatically."""
        from autocad_review import review
        return review(conversation, path, window_name)

    conversation.owner_lock = os.environ.get("TOOLKIT_OWNER_LOCK") or "mcp" + uuid.uuid4().hex
    with window_lock(conversation.root, conversation.owner_lock):
        try:
            run()
        finally:
            conversation.close()

if __name__=='__main__':main()
