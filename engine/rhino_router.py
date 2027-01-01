"""Rhino MCP gateway: explicit handles, per-window workers, native execution guards.

The outer MCP transport can serve any number of conversations. It never carries
an implicit selection and it never treats a transport/process ID as a chat ID.
"""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import cad_dialog
import history
from probe import Client
from window_store import CadBusy, Store, window_lock
import window_scan
from cad_launch import ensure_started, list_managed_windows, wait_for_application, tools as application_tools

LOCAL = {"get_modeling_guidance", "get_rhinoscript_docs", "search_rhinoscript_functions", "list_rhinoscript_modules", "get_module_functions"}
INSTRUCTIONS = """Rhino connects automatically when a single visible window is open.
Use open_application if needed. For an assigned window use request_window_binding(window_name="Rhino 01").
Never ask the user to open Toolkit to choose a window. With multiple windows inspect list_windows
or windows from SELECT_TARGET / request_window_binding(). Match document/documentPath and bind
by window_name. Only if ambiguous, ask directly in AI chat with each window_name and document.
Use open_picker=true only for explicitly requested manual selection. Pass the returned binding_id to target that
specific window, especially on shared transports. Never borrow another conversation's handle.
A binding follows the active document in its window without confirmation. Recheck document
and object identities after switching tabs. Never replay interrupted work or substitute a
different window. Use Toolkit repair if the bridge is unavailable. Never launch hidden CAD.
Only on the AutoCAD service in a mixed workflow, handle RECOVERY_REQUIRED via get_recovery_state,
verify with drawing.info, entity.list, layer.list or block.list, then call unlock_recovery(request_id=...)
without replay or Toolkit clicks. Recheck before continuing and report the verification result.
Never use AutoCAD recovery tools for a Rhino timeout.
For Rhino dialogs pass the same binding_id or exact window_name. Import options require approval.
""" + cad_dialog.INSTRUCTIONS


def tool(name, description, properties, required=()):
    return {"name": name, "description": description, "annotations":{"readOnlyHint":name=="get_window_binding","destructiveHint":False,"openWorldHint":False}, "inputSchema": {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}}


TOOLS = application_tools() + cad_dialog.tools(rhino=True) + [
    tool("request_window_binding", "Bind the named or sole Rhino window immediately. With multiple windows return candidates for selection by document/documentPath.",
         {"open_picker": {"type": "boolean", "default": False, "description": "Explicitly request the manual desktop picker."},
          "label": {"type": "string", "default": ""}, "window_name": {"type": "string", "description": "Exact Toolkit window name, e.g. Rhino 01."}}),
    tool("get_window_binding", "Wait for an existing window selection request. Returns pending, bound (with binding_id), cancelled, expired, or disconnected. Use a bounded wait so selection can resume the conversation automatically; do not create duplicate requests.", {"request_id": {"type": "string"}, "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 45, "default": 30}}, ["request_id"]),
    tool("release_window_binding", "Release this conversation's binding only when requested by the user. Waits for running commands. Never closes Rhino or a document.", {"binding_id": {"type": "string"}}, ["binding_id"]),
]


def result(data, error=False):
    return {"isError": error, "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}


def choose_window(windows, error=False):
    return result(dict(state="choose_window", code="SELECT_TARGET", windows=windows,
                       message="偵測到多個 Rhino 視窗。請依 document/documentPath 自動呼叫 request_window_binding(window_name=...)，或在 AI 對話內詢問使用者要使用的視窗名稱。"), error)


def wake_ui(root):
    # Start the installed manager in background mode; its pending-request watcher
    # opens only the requested picker. No visible command window is created.
    app = Path(root) / "McpToolkit.exe"
    if not app.is_file():
        raise ValueError("請開啟已安裝的 MCP Toolkit，再重新要求選窗。")
    subprocess.Popen([str(app), "--background", "--root="+str(root)], creationflags=0x08000000, close_fds=True)


class Router:
    def __init__(self, root, command, cwd=None, env=None):
        self.root, self.command, self.cwd = Path(root), command, cwd
        self.env = {**os.environ, **(env or {})}
        self.store = Store(root)
        self.clients = {}
        self.implicit = {}
        self.clients_lock = threading.Lock()
        self.catalog_lock = threading.Lock()
        # The catalog never connects to a CAD instance. All document operations
        # must go through a bound worker and its native guard.
        self.catalog = Client(command, {**self.env, "RHINO_MCP_PORT": "1"}, cwd=cwd, timeout=20)
        self.catalog.initialize()

    def worker(self, binding):
        w = binding["window"]
        key = (binding["id"], w["port"])
        with self.clients_lock:
            client = self.clients.get(key)
            if client is None or client.p.poll() is not None:
                env = {**self.env, "RHINO_MCP_PORT": str(w["port"]), "RHINO_MCP_HOST": "127.0.0.1", "RHINO_MCP_GUARD_FILE": str(self.guard_file(binding["id"]))}
                env["RHINO_MCP_TIMEOUT"] = "120"
                client = Client(self.command, env, cwd=self.cwd, timeout=180)
                client.initialize()
                self.clients[key] = client
            return client

    def guard_file(self, binding_id):
        return self.root / "guards" / (binding_id+".json")

    def validate(self, binding):
        w = binding["window"]
        # Refresh native status, not the UI selection. No file/port-only match.
        candidates = window_scan.scan()
        matches = [v for v in candidates if (v["pid"], v["processStart"], v["hwnd"], v.get("instance_id")) == (w["pid"], w["processStart"], w["hwnd"], w.get("instance_id"))]
        if len(matches) != 1 or matches[0].get("guard_protocol") != 1:
            self.store.release(binding["id"])
            raise ValueError("BINDING_DISCONNECTED: 原本的 Rhino 已離線或外掛需要更新；請重新選窗，此次工具未執行。")
        # The verified instance can change port without changing window identity.
        w.update(matches[0])
        return binding

    def call(self, name, args):
        if name in cad_dialog.TOOL_NAMES:
            # A modal may be blocking the worker while it holds window_lock.
            identity = uuid.uuid4().hex
            binding_id = args.get("binding_id")
            history.started(self.root, identity, "rhino", name, binding_id, None, args.get("window_name"))
            outcome = "blocked"
            try:
                binding = self.store.binding(binding_id) if "binding_id" in args else None
                if binding and binding["window"]["kind"] != "rhino":
                    raise ValueError("無效的 Rhino binding_id。")
                windows = list_managed_windows(self.root, "rhino")
                value = cad_dialog.call_tool(self.root, name, args, windows, binding=binding)
                outcome = "succeeded" if value["ok"] else "failed"
                return result(value, not value["ok"])
            finally:
                history.finished(self.root, identity, outcome)
        if name == "open_application":
            value = ensure_started(self.root, "rhino")
            return result(value, value["state"] in ("not_installed", "needs_attention"))
        if name == "list_windows":
            return result({"windows": list_managed_windows(self.root, "rhino")})
        if name == "get_application_state":
            return result(wait_for_application(self.root,"rhino",args.get("wait_seconds",30)))
        if name == "request_window_binding":
            requested = args.get("window_name")
            windows = [w for w in list_managed_windows(self.root, "rhino")
                       if requested is None or w["window_name"] == requested]
            if not windows:
                if requested is not None:
                    raise ValueError("找不到指定的 Rhino 視窗。")
                application = ensure_started(self.root, "rhino")
                if application["state"] != "window_open":
                    return result(application, application["state"] in ("not_installed", "needs_attention"))
                windows = list_managed_windows(self.root, "rhino")
                if not windows:
                    return result(application)
            if len(windows) == 1:
                b = self.store.claim_window(windows[0]["window_id"], kind="rhino",
                                            name=requested, label=args.get("label"))
                return result(self.store.request_status(b["request_id"]))
            if args.get("open_picker") is not True:
                return choose_window(windows)
            request = self.store.request(args.get("label"))
            try:
                wake_ui(self.root)
            except Exception:
                self.store.cancel(request["request_id"])
                raise
            return result(request)
        if name == "get_window_binding":
            deadline = time.monotonic()+min(max(int(args.get("wait_seconds", 30)), 0), 45)
            while True:
                status = self.store.request_status(args["request_id"])
                if status["state"] != "pending" or time.monotonic() >= deadline:
                    return result(status)
                time.sleep(min(.3, max(0, deadline-time.monotonic())))
        if name == "release_window_binding":
            b = self.store.binding(args["binding_id"], include_superseded=True)
            if b["window"]["kind"] != "rhino":
                raise ValueError("無效的 Rhino binding_id。")
            with window_lock(self.root, b["window_id"]):
                self.store.release(b["id"])
            return result({"state": "released"})
        if name in LOCAL:
            with self.catalog_lock:
                return self.catalog.request("tools/call", {"name": name, "arguments": args})
        binding_id = args.get("binding_id")
        if "binding_id" in args:
            if not isinstance(binding_id, str) or not binding_id:
                raise ValueError("無效的 binding_id。")
            b = self.store.binding(binding_id, include_superseded=True)
            if b["window"]["kind"] != "rhino":
                raise ValueError("無效的 Rhino binding_id。")
        else:
            windows = list_managed_windows(self.root, "rhino")
            if len(windows) > 1:
                return choose_window(windows, error=True)
            if not windows:
                raise ValueError("請用 request_window_binding(window_name=...) 指定唯一的 Rhino 視窗。")
            window_id = windows[0]["window_id"]
            # Cache only a handle for this verified sole frame. Never inherit a named selection.
            binding_id = self.implicit.get(window_id)
            if binding_id:
                try:
                    b = self.store.binding(binding_id, include_superseded=True)
                except ValueError:
                    binding_id = None
            if not binding_id:
                b = self.store.claim_window(window_id, kind="rhino")
                binding_id = self.implicit[window_id] = b["id"]
        identity = uuid.uuid4().hex
        history.started(self.root, identity, "rhino", name, binding_id, b["window_id"], b["window"]["display_name"], b["label"])
        outcome = "blocked"
        try:
            with window_lock(self.root, b["window_id"], timeout=.5):
                b = self.validate(self.store.binding(binding_id, include_superseded=True))
                if not b["active"] or b["busy"]:
                    self.store.claim_window(b["window_id"], kind="rhino", reclaim=binding_id, locked=True)
                # Publish a frozen guard before creating/using the child worker.
                guard = {"protocol": 1, "instance_id": b["window"]["instance_id"], "hwnd": b["window"]["hwnd"], "document_serial": b["document_serial"], "document_epoch": b["document_epoch"]}
                path = self.guard_file(binding_id); path.parent.mkdir(exist_ok=True)
                temp = path.with_suffix(".tmp"); temp.write_text(json.dumps(guard), encoding="utf-8"); temp.replace(path)
                observed = Path(str(path)+".observed")
                observed.unlink(missing_ok=True)
                uncertain = Path(str(path)+".uncertain")
                uncertain.unlink(missing_ok=True)
                with self.store.db() as db:
                    db.execute("UPDATE bindings SET busy=? WHERE id=?", (os.getpid(), binding_id))
                try:
                    client = self.worker(b)
                    forwarded = {k: v for k, v in args.items() if k != "binding_id"}
                    answer = client.request("tools/call", {"name": name, "arguments": forwarded})
                    from relay import tool_failed
                    outcome = "failed" if tool_failed({"result": answer}) else "succeeded"
                    if uncertain.exists():
                        answer = result({"error": "Rhino 的指令結果尚未確認。請檢查並儲存文件，再重新開啟 Rhino；Toolkit 不會重播這次指令。"}, True)
                    elif outcome == "failed" and "mcpstart" in json.dumps(answer).lower():
                        answer = result({"error": "Rhino 連線已中斷。請在 MCP Toolkit 檢查連線或修復外掛；已載入外掛的 Rhino 請先儲存再重新開啟。"}, True)
                    return answer
                except BaseException as exc:
                    # A timeout has an unknown CAD outcome. Never retry it; retire
                    # the worker so a late response cannot satisfy the next call.
                    outcome = "interrupted"
                    with self.store.db() as db:
                        db.execute("UPDATE bindings SET busy=-1 WHERE id=?", (binding_id,))
                    with self.clients_lock:
                        worker = self.clients.pop((binding_id, b["window"]["port"]), None)
                    if worker: worker.close()
                    if isinstance(exc, TimeoutError):
                        raise RuntimeError("Rhino 指令逾時，結果未確認。請先檢查文件，不會重送。") from exc
                    raise
                finally:
                    if uncertain.exists():
                        outcome = "interrupted"
                        with self.store.db() as db:
                            db.execute("UPDATE bindings SET busy=-1 WHERE id=?", (binding_id,))
                    if observed.exists():
                        context = json.loads(observed.read_text(encoding="utf-8"))
                        if context.get("instance_id") != b["window"]["instance_id"] or context.get("hwnd") != b["window"]["hwnd"]:
                            self.store.release(binding_id)
                        else:
                            self.store.observe(binding_id, context)
                    with self.store.db() as db:
                        db.execute("UPDATE bindings SET busy=0 WHERE id=? AND busy!=-1", (binding_id,))
        finally:
            history.finished(self.root, identity, outcome)

    def request(self, method, params):
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion", "2025-03-26"), "capabilities": {"tools": {}, "resources": {}}, "serverInfo": {"name": "MCP Toolkit Rhino", "version": "0.6.1-beta.1"}, "instructions": INSTRUCTIONS}
        if method == "tools/call":
            try:
                return self.call(params["name"], params.get("arguments") or {})
            except (CadBusy, TimeoutError) as exc:
                return result({"code": "CAD_BUSY", "error": str(exc)}, True)
            except Exception as exc:
                error = {"error": str(exc)}
                if str(exc).startswith("BINDING_DISCONNECTED"):
                    error["code"] = "BINDING_DISCONNECTED"
                return result(error, True)
        with self.catalog_lock:
            answer = self.catalog.request(method, params)
        if method == "tools/list":
            answer = copy.deepcopy(answer)
            for t in answer.get("tools", []):
                if t["name"] not in LOCAL:
                    schema = t["inputSchema"]
                    schema.setdefault("properties", {})["binding_id"] = {"type": "string", "description": "This conversation's binding_id returned by get_window_binding. Never use a different conversation's handle."}
                    required = schema.setdefault("required", [])
                    if "binding_id" in required: required.remove("binding_id")
            answer["tools"].extend(TOOLS)
        return answer

    def close(self):
        for client in [self.catalog, *self.clients.values()]:
            client.close()


def run(root, command, cwd=None, env=None):
    router = Router(root, command, cwd, env)
    output = threading.Lock()
    def handle(message):
        try:
            answer = {"jsonrpc": "2.0", "id": message["id"], "result": router.request(message["method"], message.get("params") or {})}
        except Exception as exc:
            answer = {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32603, "message": str(exc)}}
        with output:
            sys.stdout.write(json.dumps(answer, ensure_ascii=True)+"\n"); sys.stdout.flush()
    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            for line in sys.stdin:
                try:
                    message = json.loads(line)
                    if "id" in message: pool.submit(handle, message)
                except ValueError:
                    continue
    finally:
        router.close()
    return 0
