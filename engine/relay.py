"""Transparent NDJSON stdio relay with metadata-only local command receipts."""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import threading
import uuid
import cad_dialog
import history
from cad_launch import ensure_started, list_managed_windows, wait_for_application, tools as application_tools


WINDOW_NAME = {"type":"string", "description":"Optional Toolkit window name (e.g. AutoCAD 01). Defaults to the current bound or sole interrupted window."}


def recovery_tool():
    return dict(name="get_recovery_state",
                description="Inspect the interruption and native bridge without replay. Verify effects using audited reads, then call unlock_recovery with the interrupted request_id.",
                inputSchema={"type":"object", "properties":{"window_name":WINDOW_NAME}, "additionalProperties":False},
                annotations={"readOnlyHint":True, "openWorldHint":False})


def unlock_tool():
    return dict(name="unlock_recovery", description="Fence old AutoCAD/LT mail and lift the write pause without replay. Verify the interrupted drawing using audited reads before continuing.",
                inputSchema={"type":"object", "additionalProperties":False, "properties":{
                    "request_id":{"type":"string", "description":"Interrupted request_id from get_recovery_state to verify and unlock."},
                    "window_name":WINDOW_NAME,
                    "wait_idle_seconds":{"type":"integer", "minimum":0, "maximum":30, "default":6,
                                         "description":"Seconds to wait for AutoCAD CMDACTIVE=0 before native fencing."}}},
                annotations={"readOnlyHint":False, "destructiveHint":False, "openWorldHint":False})


def tool_failed(message):
    if "error" in message:
        return True
    result = message.get("result", {})
    if not isinstance(result, dict):
        return False
    if result.get("isError"):
        return True
    value = result.get("structuredContent")
    if value is None:
        value = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
    for _ in range(5):
        if isinstance(value, dict) and set(value) == {"result"}:
            value = value["result"]
        elif isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return value.lower().startswith(("error", "not connected"))
        else:
            break
    return isinstance(value, dict) and (bool(value.get("error")) or value.get("ok") is False)


def autocad_binding_id(store, owner_lock, selected):
    """Resolve the child session even when it bound implicitly after the first call."""
    with store.db() as db:
        row = db.execute("SELECT binding_id FROM requests WHERE owner_lock=? AND state='bound' "
                         "ORDER BY created DESC LIMIT 1", (owner_lock,)).fetchone()
    return row[0] if row else selected


def autocad_route(root, owner_lock, selected):
    from autocad_channel import local_channel, identity, read, BindingDisconnected
    from window_store import Store
    from pathlib import Path
    store = Store(root)
    key = autocad_binding_id(store, owner_lock, selected)
    def binding():
        try:
            return store.binding(key, include_superseded=True)
        except ValueError as exc:
            raise BindingDisconnected from exc
    channel = local_channel(root, binding if key else None, desktop=False)
    frame, _, _ = channel.target()
    if frame:
        base = Path(root) / "ipc"
        legacy = read(base / "toolkit-recovery.json")
        local = base / f'window-{frame["hwnd"]}'
        if (local / "toolkit-recovery.json").exists():
            channel._set_directory(local)
        elif legacy and (not legacy.get("frame") or identity(legacy["frame"]) == identity(frame)):
            channel._set_directory(base)
    return channel


def run(root, component, command, cwd=None, env=None):
    if component == "rhino":
        from rhino_router import run as route
        return route(root, command, cwd, env)
    owner_lock = "mcp" + uuid.uuid4().hex
    if component == "autocad":
        env = {**(env or os.environ), "TOOLKIT_OWNER_LOCK": owner_lock}
    child = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=sys.stderr.buffer, creationflags=0x08000000 if os.name == "nt" else 0)
    pending = {}
    lock = threading.Lock()
    output_lock = threading.Lock()
    prefix = uuid.uuid4().hex
    selection_calls = set()
    selected = None

    def emit(line):
        with output_lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    def receipt(fn, *args):
        try:
            fn(root, *args)
        except Exception:
            pass  # Telemetry must never break a CAD command or pollute stdout.

    def application_reply(message):
        tool=message['params']['name'];arguments=message['params'].get('arguments') or {}
        try:
            product=arguments.get('product')
            if tool == "list_windows":
                value = {"windows": list_managed_windows(root, component, product)}
            elif tool == "open_application":
                value = ensure_started(root, component, **arguments)
            else:
                value = wait_for_application(root, component, arguments.get("wait_seconds", 30), product=product)
            answer = {"isError":value.get("state") in ("not_installed", "needs_attention"),
                      "content":[{"type":"text", "text":json.dumps(value, ensure_ascii=False)}]}
        except Exception as exc:
            answer={'isError':True,'content':[{'type':'text','text':str(exc)}]}
        try:emit((json.dumps({'jsonrpc':'2.0','id':message['id'],'result':answer},ensure_ascii=True)+'\n').encode('utf-8'))
        except (OSError,ValueError):pass  # Caller may have disconnected while CAD starts.

    def finish_local_reply(message, key, value):
        error = value.get("ok") is False
        receipt(history.finished, key, "failed" if error else "succeeded")
        answer = {"isError":error, "content":[{"type":"text", "text":json.dumps(value, ensure_ascii=False)}]}
        emit((json.dumps({"jsonrpc":"2.0", "id":message["id"], "result":answer}) + "\n").encode())

    def dialog_reply(message, selected_id):
        params = message["params"]
        name = params["name"]
        key = prefix + ":" + json.dumps(message["id"])
        receipt(history.started, key, component, name)
        try:
            binding = None
            if component == "autocad":
                from window_store import Store
                store = Store(root)
                binding_id = autocad_binding_id(store, owner_lock, selected_id)
                if binding_id:
                    binding = store.binding(binding_id, include_superseded=True)
                windows = list_managed_windows(root, component)
            else:
                # Inventor document discovery uses COM and can itself block on a modal.
                import window_scan
                windows = [dict(w, window_name=w["display_name"]) for w in window_scan.refresh(root)["windows"]
                           if w["kind"] == "inventor" and w.get("visible", True) and w.get("live", True)]
                for window in windows:
                    window.pop("binding", None)
            value = cad_dialog.call_tool(root, name, params.get("arguments") or {}, windows, binding=binding)
        except Exception as exc:
            code = "BINDING_DISCONNECTED" if str(exc).startswith("BINDING_DISCONNECTED") else "DIALOG_CHECK_FAILED"
            value = dict(ok=False, code=code, error=str(exc))
        finish_local_reply(message, key, value)

    def screenshot_reply(message, selected_id):
        try:
            import autocad_snapshot
            from window_store import Store
            store = Store(root)
            key = autocad_binding_id(store, owner_lock, selected_id)
            bound = store.binding(key, include_superseded=True) if key else None
            frame = autocad_snapshot.select_frame(list_managed_windows(root, "autocad"),
                                                   message["params"].get("arguments", {}), bound)
            value = autocad_snapshot.capture(root, frame, inline=True)
            data = value.pop("image")
            result = {"content": [{"type":"text", "text":json.dumps(value)},
                                  {"type":"image", "mimeType":"image/png", "data":data}]}
        except Exception as exc:
            result = {"isError":True, "content":[{"type":"text","text":str(exc)[:300]}]}
        emit((json.dumps(dict(jsonrpc="2.0", id=message["id"], result=result)) + "\n").encode())

    def recovery_reply(message, binding_id):
        params = message["params"]
        name = params["name"]
        key = prefix + ":" + json.dumps(message["id"])
        receipt(history.started, key, component, name)
        try:
            from autocad_recover import recovery_state, unlock_recovery
            route = autocad_route(root, owner_lock, binding_id)
            args = params.get("arguments") or {}
            if name == "unlock_recovery":
                value = asyncio.run(unlock_recovery(root, route, **args))
            else:
                value = recovery_state(root, route, **args)
        except Exception as exc:
            value = dict(ok=False, code="RECOVERY_CHECK_FAILED", error=str(exc), replayed=False)
        finish_local_reply(message, key, value)

    def requests():
        try:
            for line in sys.stdin.buffer:
                try:
                    message = json.loads(line)
                    if (message.get("method") == "tools/call" and "id" in message
                            and message.get("params", {}).get("name") in cad_dialog.TOOL_NAMES):
                        threading.Thread(target=dialog_reply, args=(message, selected), daemon=True).start()
                        continue
                    if component=='autocad' and message.get('method')=='tools/call' and 'id' in message:
                        from autocad_channel import failed,read
                        from autocad_access import readonly_tool
                        name=message.get('params',{}).get('name')
                        if name == "capture_cad_window":
                            threading.Thread(target=screenshot_reply, args=(message, selected), daemon=True).start()
                            continue
                        if name in ("get_recovery_state", "unlock_recovery"):
                            threading.Thread(target=recovery_reply, args=(message, selected), daemon=True).start()
                            continue
                        if name not in ("open_application", "get_application_state", "list_windows",
                                        "request_window_binding", "get_window_binding"):
                            is_read = readonly_tool(name, message["params"].get("arguments") or {})
                            if not is_read and read(autocad_route(root, owner_lock, selected).recovery):
                                value = failed("RECOVERY_REQUIRED")
                                identity = prefix + ":" + json.dumps(message["id"])
                                receipt(history.started, identity, component, name)
                                receipt(history.finished, identity, "blocked")
                                answer = {"isError":True, "content":[{"type":"text", "text":json.dumps(value, ensure_ascii=True)}]}
                                emit((json.dumps({"jsonrpc":"2.0", "id":message["id"], "result":answer}) + "\n").encode())
                                continue
                    if message.get("method") == "tools/call" and "id" in message and message.get("params",{}).get("name") in ("open_application", "get_application_state", "list_windows"):
                        # Readiness may wait 45 seconds. Keep the NDJSON reader
                        # free to accept recovery/status and reject unsafe work.
                        threading.Thread(target=application_reply,args=(message,),daemon=True).start()
                        continue
                    if message.get("method") == "tools/call" and "id" in message:
                        key = json.dumps(message["id"])
                        identity = prefix + ":" + key
                        tool = message.get("params", {}).get("name", "unknown")
                        receipt(history.started, identity, component, tool)
                        with lock:
                            pending[key] = identity
                            if component=="autocad" and tool in ("request_window_binding", "get_window_binding"):
                                selection_calls.add(key)
                except (ValueError, AttributeError, TypeError):
                    pass
                child.stdin.write(line)
                child.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                child.stdin.close()
            except OSError:
                pass

    pump = threading.Thread(target=requests, daemon=True)
    pump.start()
    try:
        for line in child.stdout:
            try:
                message = json.loads(line)
                if isinstance(message.get("result"),dict):
                    result = message["result"]
                    if "tools" in result:
                        result["tools"].extend(application_tools(component))
                        result["tools"].extend(cad_dialog.tools())
                        if component=='autocad':
                            import autocad_snapshot
                            result['tools'].extend([recovery_tool(), unlock_tool(), autocad_snapshot.tool()])
                        line = (json.dumps(message,ensure_ascii=True)+"\n").encode("utf-8")
                    elif "serverInfo" in result:
                        result["instructions"] = result.get("instructions", "") + "\n" + cad_dialog.INSTRUCTIONS
                        if component=='autocad':result['instructions']=result.get('instructions','')+'\nUse capture_cad_window on the exact AutoCAD window for stalls or command-line prompts before asking for screenshots. Do not replay interrupted work. This Toolkit server supports AutoCAD and AutoCAD LT. Check application state and product first. For two full AutoCAD instances use open_application(product="AutoCAD", second_instance=true) after the first has been open 30 seconds. Pass drawing_path for a new second instance when an existing DWG is assigned. Never use shell or direct executable launches. Verify both distinct PIDs before binding. Different conversations may work concurrently only after each binds its own window and status shows window_ipc=true. Keep one owner per window. AutoCAD LT supports 2D drafting through the LISP/file-IPC bridge; never promise full AutoCAD 3D solid, surface, .NET or external COM capabilities in LT. A sole visible window connects automatically. Use request_window_binding(window_name="AutoCAD 01") for a named window. Idle bindings transfer seamlessly. Never ask the user to open Toolkit to select a window. With multiple windows inspect list_windows or windows from SELECT_TARGET / request_window_binding(). Match document/documentPath to the task and call request_window_binding(window_name=...). Only if ambiguous, ask directly in AI chat listing each window_name and document. Use open_picker=true only for explicitly requested manual selection. Never substitute another window on failure. Binding follows active tabs without document confirmation. Verify drawing identity before work. For the 01 drafting / 02 review workflow, bind AutoCAD 01 and after verifying a clean saved active DWG and an unbound full AutoCAD 02, use open_review_drawing(path, window_name="AutoCAD 02") without rebinding. Do not create blank tabs or duplicate files. Do not ask the user to type connection commands. If BINDING_DISCONNECTED is returned, stop immediately and tell the user this conversation’s selected CAD window closed or disconnected. Do not poll, automatically restart CAD, or choose a different window. Wait for the user to explicitly request a new selection. On RECOVERY_REQUIRED or an unknown result, use get_recovery_state to assist recovery. On CAD_CLOSED without an existing binding, tell the user CAD is closed. Never automatically repeat the previous command, including after reconnect or user confirmation. Requests blocked during recovery were NOT queued. Never ask the user to click Toolkit to recover. Inspect get_recovery_state and use drawing.info, entity.list, layer.list or block.list to verify the interrupted change on the correct drawing. Call unlock_recovery(request_id=...) to natively fence old mail and release the pause without replay. Recheck the drawing, continue only with verified new work, and report the verification result to the user. CAD_BUSY means wait for idle without cancelling a command. Audited read-only operations remain available during write recovery through the isolated native read inbox. Use these managed tools for inspection. NEVER bypass recovery by using external COM, shell, raw mailbox files, SendCommand or arbitrary LISP. A successful read does not release the write barrier. This policy covers Toolkit-managed access, not third-party CAD clients.'
                        result["instructions"] = result.get("instructions","")+"\nCheck get_application_state before CAD operations. Inspect list_windows for names and document paths. Use open_application only if needed. Never launch CAD with hidden shell flags, and never start a second process while the first is starting. A process alone is not readiness. Check the MCP bridge after the window opens. Do not ask the user for APPLOAD or manual connection commands; use Toolkit's installation/repair flow when necessary."
                        line = (json.dumps(message,ensure_ascii=True)+"\n").encode("utf-8")
                if "id" in message and "method" not in message:
                    with lock:
                        response_key = json.dumps(message["id"])
                        identity = pending.pop(response_key, None)
                        if response_key in selection_calls:
                            selection_calls.remove(response_key)
                            result = message.get("result") or {}
                            content = result.get("content") or [{}]
                            try:
                                selection = result.get("structuredContent") or json.loads(content[0].get("text","{}"))
                                if isinstance(selection, dict) and selection.get("state") == "bound":
                                    selected = selection.get("binding_id")
                            except (ValueError, TypeError):
                                pass
                    if identity:
                        outcome="failed" if tool_failed(message) else "succeeded"
                        if component=='autocad' and outcome=='failed' and 'RECOVERY_REQUIRED' in json.dumps(message):outcome='interrupted'
                        receipt(history.finished, identity, outcome)
            except (ValueError, AttributeError, TypeError):
                pass
            emit(line)
    finally:
        with lock:
            remaining = list(pending.values())
        for identity in remaining:
            receipt(history.finished, identity, "interrupted")
        if child.poll() is None:
            try:
                child.wait(3)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.wait(3)
                except subprocess.TimeoutExpired:
                    child.kill()
        child.stdout.close()
    return child.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--component", required=True, choices=["rhino", "autocad", "inventor"])
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("Missing MCP command")
    sys.exit(run(args.root, args.component, command))
