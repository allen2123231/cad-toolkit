"""Toolkit-only native maintenance. Never executes caller-supplied drawing code."""
import argparse,asyncio,json,os,time,queue,threading
from pathlib import Path
from autocad_channel import recovery_by_id, recovery_channels, identity, lease, read, failed, BindingDisconnected
from common import sha256
from autocad_session import guarded_backend, refresh_idle_context
import window_scan


def notifier(frame):
    sender=guarded_backend(object,None)();sender._toolkit_frame=frame;sender._hwnd=frame['hwnd']
    u,_=window_scan.api();sender._command_hwnd=u.FindWindowExW(frame['hwnd'],None,'MDIClient',None)
    def post(request):
        sender._post_text('(c:mcp-recover)')
    return sender,post


async def upgrade_loaded_bridge(root,channel):
    # One-time protocol upgrade for this local installation: the old native
    # recovery barrier stays in place throughout loading. Only the exact owned,
    # installed, hash-verified bundle can be loaded, never an arbitrary path.
    with lease(channel.ipc):
        record=read(channel.recovery)
        frame,context,error=channel.recovery_target(record)
        if error:return failed(error)
        if context.get('guard_protocol')==4:return dict(ok=True)
        if context.get('guard_protocol')!=3 or not record or record.get('frame')!=identity(frame) or record.get('document',{}).get('id')!=context['document']['id']:
            return failed('BRIDGE_UPDATE_REQUIRED')
        target=Path(read(Path(root)/'state.json')['active']['autocad']).resolve()
        if not target.is_relative_to((Path(root)/'versions').resolve()):return failed('BRIDGE_UPDATE_REQUIRED')
        receipt=read(target/'autocad-plugin.json',{})
        from autocad_setup import protected_bundle, legacy_bundle, inspect_owned
        protected = receipt.get('method') == 'ProtectedApplicationPlugins'
        package = protected_bundle() if protected else legacy_bundle()
        if not inspect_owned(package, preserve_foreign=True) or Path(receipt.get('bundle', '')) != package:
            return failed('BRIDGE_UPDATE_REQUIRED')
        bundle = package / 'Contents/mcp_dispatch.lsp'
        source = target / ('payload/cad/autocad-protected/mcp_dispatch.lsp' if protected else 'autocad/mcp_dispatch.lsp')
        if not bundle.is_file() or sha256(bundle)!=receipt.get('dispatcher_sha256') or sha256(source)!=sha256(bundle):
            return failed('BRIDGE_UPDATE_REQUIRED')
        sender,_=notifier(frame)
        # This fixed installation maintenance action is not exposed as an MCP
        # code executor and never clears/acknowledges the recovery barrier.
        done=queue.Queue()
        def load_owned():
            try:sender._post_text('(load "'+bundle.as_posix()+'" nil)');done.put(None)
            except Exception as exc:done.put(exc)
        threading.Thread(target=load_owned,daemon=True).start()
        deadline=time.monotonic()+8
        while done.empty() and time.monotonic()<deadline:await asyncio.sleep(.05)
        if done.empty() or done.get() is not None:return failed('BRIDGE_UPDATE_REQUIRED')
        settle=time.monotonic()+2
        while True:
            current,new_context,error=channel.recovery_target(record)
            if (not error and (new_context or {}).get('guard_protocol')==4) or time.monotonic()>=settle:break
            await asyncio.sleep(.05)
        if error or identity(current)!=identity(frame) or new_context.get('guard_protocol')!=4 or new_context['document']['id']!=context['document']['id']:
            return failed('BRIDGE_UPDATE_REQUIRED')
        return dict(ok=True)


async def prepare(root,request_id,target_token, *, channel=None):
    if channel is None:
        channel=recovery_by_id(root,request_id)
    if not channel:return failed("RECOVERY_TARGET_CHANGED")
    state=channel.state()
    if not state.get('recovery') or state['recovery']['request_id']!=request_id or state.get('target_token')!=target_token:
        return failed('RECOVERY_TARGET_CHANGED')
    if state.get("can_confirm"):
        return dict(ok=True)
    upgrade=await upgrade_loaded_bridge(root,channel)
    if not upgrade.get('ok'):return upgrade
    frame,context,error=channel.recovery_target(state['recovery'])
    if error:return failed(error)
    # Passive context.json can capture CMDACTIVE=1 during CommandEnded/Cancelled
    # before AutoCAD pops the command stack. Live COM preflight and c:mcp-recover
    # verify the real CMDACTIVE=0 before fencing.
    _,post=notifier(frame)
    # The upgrade may add a switch serial; require the current verified token.
    return await channel.prepare_recovery(request_id,channel._token(frame,context),post)


def _busy():
    return dict(ok=False, code="CAD_BUSY", replayed=False,
                error="AutoCAD 目前仍有進行中的指令或對話框，無法自動隔離。請完成或取消 AutoCAD 內的提示後再試。")


def _target(root, route, window_name):
    """Choose by verified frame identity, never by mailbox order or a recycled HWND."""
    from cad_launch import list_managed_windows
    target = None
    if window_name is not None:
        matches = [w for w in list_managed_windows(root, "autocad") if w["window_name"] == window_name]
        if len(matches) != 1:
            return None, failed("RECOVERY_TARGET_CHANGED")
        target = identity(matches[0])
    elif route.binding:
        try:
            target = identity(route.binding()["window"])
        except BindingDisconnected:
            return None, failed("BINDING_DISCONNECTED")
    candidates = []
    for channel in recovery_channels(root):
        record = read(channel.recovery)
        if not record:
            continue
        if target:
            if channel.ipc.name not in ("ipc", f'window-{target["hwnd"]}'):
                continue
            if record.get("frame") and identity(record["frame"]) != target:
                continue
        candidates.append((channel, record))
    if len(candidates) > 1:
        return None, dict(failed("SELECT_TARGET"), windows=list_managed_windows(root, "autocad"),
                          error="有多筆中斷紀錄，請以 window_name 指定要核對的視窗。")
    return (candidates[0] if candidates else None), None


def recovery_state(root, route, window_name=None):
    candidate, error = _target(root, route, window_name)
    if error:
        return error
    if candidate:
        channel, _ = candidate
        return channel.state()
    if window_name is not None:
        return dict(ok=True, recovery=None, code="NO_RECOVERY")
    state = route.state()
    if state["code"] == "SELECT_TARGET":
        from cad_launch import list_managed_windows
        state["windows"] = list_managed_windows(root, "autocad")
    return state


async def unlock_recovery(root, route, request_id=None, window_name=None, wait_idle_seconds=6):
    """Fence and confirm one interrupted write. Never submit or reconstruct the old operation."""
    if (type(wait_idle_seconds) is not int or not 0 <= wait_idle_seconds <= 30
            or (request_id is not None and not isinstance(request_id, str))
            or (window_name is not None and not isinstance(window_name, str))):
        return dict(ok=False, code="INVALID_ARGUMENT", replayed=False, error="請檢查視窗名稱、要求識別及等待秒數（0–30）。")
    candidate, error = _target(root, route, window_name)
    if error:
        return dict(error, replayed=False)
    unlocked = dict(ok=True, already_unlocked=True, replayed=False)
    if candidate is None:
        return unlocked
    channel, original = candidate
    key = original["request_id"]
    if request_id is not None and request_id != key:
        return dict(ok=False, code="RECOVERY_REQUEST_MISMATCH", request_id=key, replayed=False,
                    error="中斷識別不符，請重新讀取 get_recovery_state。")
    deadline = time.monotonic() + wait_idle_seconds
    refreshed = False
    prepared = False
    while True:
        item = channel.state()
        record = item.get("recovery")
        if not record:
            return unlocked
        if record["request_id"] != key or record.get("frame") != original.get("frame"):
            return dict(failed("RECOVERY_TARGET_CHANGED"), replayed=False)
        token = item["target_token"]
        doc = item.get("current_document") or {}
        if item["code"] in ("CAD_BUSY", "DESKTOP_BUSY_OTHER_CLIENT"):
            if not refreshed and doc.get("busy") and doc.get("cmdactive") == 0:
                refreshed = True
                if refresh_idle_context(channel, recovery_id=key):
                    continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _busy()
            await asyncio.sleep(min(.2, remaining))
            continue
        if item["can_confirm"]:
            break
        if item["code"] != "RECOVERY_REQUIRED" or not token or prepared:
            return dict(failed(item["code"] if not prepared else "RECOVERY_PROOF_INVALID"), replayed=False)
        result = await prepare(root, key, token, channel=channel)
        if not result.get("ok"):
            if result.get("code") == "CAD_BUSY" or result.get("error") == "CAD_BUSY_NOT_EXECUTED":
                return _busy()
            return dict(result, replayed=False)
        prepared = True
    try:
        channel.confirm(key, token)
    except ValueError:
        if not channel.recovery.exists():
            return unlocked
        return dict(failed("RECOVERY_TARGET_CHANGED"), replayed=False)
    except RuntimeError:
        return _busy()
    message = "已完成原生隔離並自動解除寫入暫停（舊指令未重送）。請用唯讀工具核對圖面狀態以確認上一筆逾時指令是否已生效，並在回覆中告知使用者核對結果。"
    if item["recovery_mode"] in ("closed", "reopened"):
        message = "原 AutoCAD 程序已結束，已隔離舊指令並解除寫入暫停，未重送。請在原圖面可用後唯讀核對並回報結果。"
    return dict(ok=True, unlocked_request_id=key, interrupted_command=record.get("command"),
                interrupted_document=record.get("document"), reason=record.get("reason"),
                current_document=item.get("current_document"), recovery_mode=item["recovery_mode"],
                replayed=False, message=message)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--root',required=True);parser.add_argument('--request-id',required=True);parser.add_argument('--target-token',required=True)
    args=parser.parse_args()
    try:value=asyncio.run(prepare(Path(args.root),args.request_id,args.target_token))
    except Exception as exc:value=dict(ok=False,error='恢復檢查未完成：'+str(exc))
    print(json.dumps(value,ensure_ascii=True))
