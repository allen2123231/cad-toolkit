"""Route the pinned file-IPC backend to exactly one verified CAD main frame."""
import asyncio
from functools import wraps
import os
from pathlib import Path
import time

import window_scan
from autocad_channel import BindingDisconnected, failed
from window_store import Store, window_lock

class Conversation:
    def __init__(self, root):
        self.root = Path(root)
        self.request_id = None
        self.binding_id = None

    def bound_window(self, binding_id):
        try:
            bound = Store(self.root).binding(binding_id)
        except ValueError as exc:
            raise BindingDisconnected from exc
        if not window_scan.valid(bound["window"]):
            raise BindingDisconnected
        return bound

    def request(self, label=None):
        store = Store(self.root)
        window_scan.refresh(self.root)
        if self.request_id:
            state = store.request_status(self.request_id)
            if state["state"] in ("pending", "bound"):
                return state
        result = store.request(label, kind="autocad")
        self.request_id = result["request_id"]
        self.binding_id = None
        return result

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
            except BindingDisconnected:
                value.update(state="disconnected", code="BINDING_DISCONNECTED", retry_automatically=False)
                value.pop("binding_id", None)
        elif value["state"] == "disconnected":
            value.update(code="BINDING_DISCONNECTED", retry_automatically=False)
        return value

    def close(self):
        if self.request_id:
            store = Store(self.root)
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
                if conversation.binding_id:
                    try:
                        conversation.bound_window(conversation.binding_id)
                    except BindingDisconnected:
                        return encode(failed("BINDING_DISCONNECTED"))
                return await delegated(*args, **kwargs)

            return checked
        return wrap
    return decorator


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
                bound = store.binding(conversation.binding_id)
            except ValueError:
                return None
            frames = [frame for frame in frames if identity(frame) == identity(bound["window"])]
        elif conversation.request_id or any(w.get("binding") for w in store.windows() if w["kind"] == "autocad"):
            return None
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
                store = Store(root)
                if binding_id:
                    return conversation.bound_window(binding_id)
                if conversation.request_id or any(w.get("binding") for w in store.windows() if w["kind"]=="autocad"):
                    raise ValueError("請先完成選窗。")
                return None
            return local_channel(root, binding)

        async def status(self):
            channel=self._channel(conversation.binding_id if conversation else None)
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

        async def _dispatch(self,command,params,timeout=None):
            import os
            from autocad_channel import identity
            from contextlib import nullcontext
            binding_id=conversation.binding_id if conversation else None
            channel=self._channel(binding_id)
            def post(request):
                from autocad_channel import NotSent
                frame,context,error=channel.target()
                if error or identity(frame)!=request['toolkit_frame'] or context['document']['id']!=request['toolkit_document']:
                    raise NotSent(error or 'DOCUMENT_CONFIRMATION_REQUIRED','送出前視窗或文件已變更。')
                try:self._attach(frame)
                except Exception as exc:raise NotSent('CAD_BUSY','通知前附加失敗：'+str(exc)) from exc
                self._post_text('(c:mcp-read)' if request.get('access')=='read' else '(c:mcp-dispatch)')
            try:
                owner=conversation.bound_window(binding_id) if binding_id else None
                # Keep binding transfers and document confirmation serialized with dispatch.
                with window_lock(self._ipc_dir.parent, owner["window_id"], timeout=1) if owner else nullcontext():
                    value=await channel.dispatch(command,params,post,timeout=timeout if timeout is not None else float(os.environ.get('AUTOCAD_MCP_IPC_TIMEOUT','8')))
                return CommandResult(ok=value.get('ok',False),payload=value.get('payload'),error=value.get('error'))
            except BindingDisconnected:
                return CommandResult(ok=False,error=failed('BINDING_DISCONNECTED')['error'])
            except Exception as exc:
                return CommandResult(ok=False,error='此次指令已停止；請查看 Toolkit 中斷恢復狀態。'+str(exc))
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
    def request_window_binding(label: str = "") -> dict:
        """Request one explicit AutoCAD/LT selection in the Toolkit window picker."""
        return conversation.request(label)

    @mcp.tool()
    async def get_window_binding(request_id: str, wait_seconds: int = 0) -> dict:
        """Check only this connection's selection, then direct CAD tools to the chosen window and document."""
        return await conversation.status(request_id, wait_seconds)

    try: run()
    finally: conversation.close()

if __name__=='__main__':main()
