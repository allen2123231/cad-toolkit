"""Live desktop status and bounded bridge checks, independent of the installer UI."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import threading
import tomllib
import contextlib
import history
from rhino_instances import collect
from window_store import Store, window_lock
import window_scan
from common import read_json, atomic_json
from probe import Client
from component_state import prepared_targets
from cad_products import EXECUTABLES

NAMES = {"rhino": "Rhino", "autocad": "AutoCAD", "inventor": "Inventor"}
PROCESSES = {"rhino": "Rhino.exe", "autocad": "acad.exe", "inventor": "Inventor.exe"}
PACKAGES = {"rhino": "rhinomcp", "autocad": "autocad-mcp", "inventor": "inventor-mcp-server"}
_workers = None
_versions = {}
_clients = {}


def close_workers():
    for worker in list((_workers or {}).values()):
        worker.close()
    for client in list(_clients.values()):
        client.close()
    _clients.clear()


def diagnostic_worker(key, command, env=None, cwd=None):
    from status_worker import Worker
    signature = json.dumps([command, env, cwd], sort_keys=True)
    previous = _workers.get(key)
    # Source/environment changes invalidate both the process and its caches.
    if previous is not None and getattr(previous, "signature", None) != signature:
        previous.close()
        previous = None
    if previous is None:
        previous = Worker(command, env, cwd)
        previous.signature = signature
        _workers[key] = previous
    return previous


def load(path, default=None):
    try:
        return read_json(path)
    except (OSError, ValueError):
        return {} if default is None else default


def running_processes():
    if os.name == "nt":
        from cad_products import running_executables, kind_for_executable
        result = {kind: [] for kind in NAMES}
        for name, pid in running_executables(exe for names in EXECUTABLES.values() for exe in names):
            result[kind_for_executable(name)].append(pid)
        return result
    import csv
    flags = 0x08000000 if os.name == "nt" else 0
    result = subprocess.run(["tasklist.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", creationflags=flags, timeout=8)
    return {kind: [int(row[1]) for row in csv.reader(result.stdout.splitlines())
                   if len(row) > 1 and row[0].casefold() in {n.casefold() for n in EXECUTABLES[kind]}] for kind in PROCESSES}


def discover(root, config):
    state = load(Path(root) / "state.json")
    try:
        config_data = tomllib.loads(Path(config).read_text(encoding="utf-8"))
        settings = config_data.get("mcp_servers", {})
    except (OSError, ValueError):
        settings = {}
        config_data = {}
    sources = {}
    prepared=prepared_targets(root,state)
    for kind in NAMES:
        target = state.get("active", {}).get(kind)
        pending = kind in state.get('auto_enable_pending', [])
        if pending:
            target = prepared.get(kind)
        if not target:target=prepared.get(kind)
        if target:
            policy = config_data.get("plugins", {}).get("cad-toolkit@cad-toolkit-local", {})
            enabled = kind in state.get('active',{}) and policy.get("enabled", True) and policy.get("mcp_servers", {}).get(kind, {}).get("enabled", False)
            if state.get("ai_entries") and kind in state.get("active", {}):
                enabled = True
            scripts = Path(target) / "envs" / kind / "Scripts"
            command = [str(scripts / "rhinomcp.exe")] if kind == "rhino" else [str(scripts / "python.exe"), "-X", "utf8", "-m", "autocad_mcp" if kind == "autocad" else "src.server"]
            bootstrap=Path(target)/'payload/engine/autocad_session.py'
            if kind=='autocad' and bootstrap.is_file():command=[str(scripts/'python.exe'),'-X','utf8',str(bootstrap)]
            sources[kind] = {"command": command, "python": str(scripts / "python.exe"), "target": target,
                             "managed": True, "enabled": enabled and not pending, "pending": pending, "env": {"AUTOCAD_MCP_IPC_DIR": str(Path(root) / "ipc")}}
            continue
        matches = [(key, value) for key, value in settings.items() if value.get("enabled", True)
                   and kind in json.dumps({"name": key, **{k: value.get(k) for k in ("command", "args", "cwd")}}).lower()
                   and not value.get("env", {}).get("INVENTOR_MCP_ISOLATED")]
        if len(matches) == 1:
            key, value = matches[0]
            executable = Path(value.get("command", ""))
            python = executable if executable.name.lower() in ("python.exe", "pythonw.exe") else executable.with_name("python.exe")
            sources[kind] = {"command": [str(executable), *value.get("args", [])], "python": str(python),
                             "cwd": value.get("cwd"), "env": value.get("env", {}), "managed": False, "enabled": True}
    return sources


def version(source, kind):
    # Query distribution metadata, not MCP SDK serverInfo.version.
    env = {**os.environ, **source.get("env", {}), "PYTHONUTF8": "1"}
    executable = Path(source["python"])
    # venv packages are immutable per Toolkit version. A changed executable or
    # site-packages directory invalidates metadata, never live CAD health.
    site = executable.parent.parent / "Lib/site-packages"
    stamp = (executable.stat().st_mtime_ns, site.stat().st_mtime_ns if site.exists() else 0)
    key = (str(executable), kind, stamp)
    if _workers is not None and key in _versions:
        return _versions[key]
    value = subprocess.run([source["python"], "-c", "import importlib.metadata as m; print(m.version(" + repr(PACKAGES[kind]) + "))"],
                           cwd=source.get("cwd"), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=0x08000000 if os.name == "nt" else 0, timeout=6)
    result = value.stdout.strip() if value.returncode == 0 else None
    if _workers is not None and result:
        if len(_versions) > 30:
            _versions.clear()
        _versions[key] = result
    return result


@contextlib.contextmanager
def health_client(source, kind, env):
    key = json.dumps([source["command"], source.get("cwd"), env], sort_keys=True)
    client = _clients.get(kind) if _workers is not None else None
    if client is not None and getattr(client, "status_key", None) != key:
        client.close(); client = None; _clients.pop(kind, None)
    try:
        if client is None:
            client = Client(source["command"], env, cwd=source.get("cwd"), timeout=3)
            client.status_key = key
            client.initialize()
            if _workers is not None:
                _clients[kind] = client
        yield client
    except Exception:
        if client is not None:
            client.close()
        _clients.pop(kind, None)
        raise
    finally:
        if _workers is None and client is not None:
            client.close()


def probe(source, kind, root, port=None):
    env = {**os.environ, **source.get("env", {}), "PYTHONUTF8": "1", "AUTOCAD_MCP_BACKEND": "file_ipc",
           "AUTOCAD_MCP_AUTOLOAD": "1" if source.get("managed") else "0", "AUTOCAD_MCP_IPC_TIMEOUT": "6", "TOOLKIT_PASSIVE_PROBE": "1"}
    if port:
        env["RHINO_MCP_PORT"] = str(port)
    with health_client(source, kind, env) as client:
        if kind == "rhino":
            caps = client.call("describe_capabilities")
            if caps.get("plugin_matches_server") is not True:
                return {"code": "VERSION_MISMATCH", "plugin_version": caps.get("version"), "message": "服務與 Rhino 外掛版本不同，請安裝配對版本。"}
            try:
                doc = client.call("get_context")
            except RuntimeError as exc:
                if "Object reference not set" in str(exc) or "No active document" in str(exc):
                    return {"code": "NO_DOCUMENT", "plugin_version": caps["version"], "message": "橋接已連線，請在 Rhino 開啟或新增文件。"}
                raise
            return {"code": "READY", "plugin_version": caps["version"], "document": {"name": doc.get("document_name"), "path": doc.get("document_path"), "units": doc.get("units")}}
        status = client.call("system", {"operation": "status"})
        if status.get("payload", status).get("backend") != "file_ipc":
            raise RuntimeError("AutoCAD 未連接實機橋接")
        client.call("drawing", {"operation": "info"})
        return {"code": "READY","bridge_hwnd":status.get('payload',status).get('hwnd')}


def native(source, kind):
    env = {**os.environ, **source.get("env", {}), "PYTHONUTF8": "1"}
    if _workers is not None:
        command = [source["python"], str(Path(__file__).with_name("native_status.py")), kind, "--worker"]
        return diagnostic_worker("native:" + kind, command, env).request({}, timeout=7)
    value = subprocess.run([source["python"], str(Path(__file__).with_name("native_status.py")), kind],
                           env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=7,
                           creationflags=0x08000000 if os.name == "nt" else 0)
    if value.returncode:
        raise RuntimeError(value.stderr[-700:])
    return json.loads(value.stdout)


def licensing_error(root, kind):
    if kind != 'inventor':
        return False
    launch = load(Path(root) / 'launches.json').get(kind)
    try:
        since = dt.datetime.fromisoformat(launch).timestamp()
        if time.time() - since > 300:
            return False
    except (TypeError, ValueError):
        return False
    folder = Path(os.environ.get('LOCALAPPDATA', '')) / 'Autodesk'
    files = [p for p in folder.glob('Inventor */Logs/*License*.log') if p.stat().st_mtime >= since]
    if not files:
        return False
    file = max(files, key=lambda p: p.stat().st_mtime)
    with file.open('rb') as stream:
        stream.seek(max(0, file.stat().st_size - 32000))
        raw = stream.read()
    text = raw.decode('utf-8', errors='replace').replace('\x00', '')
    return text.rfind('Unable to connect with a Licensing component') > max(text.rfind('IsAuthorized = true'), text.rfind('IsAuthorized=true'), text.rfind('code = 0'))


def window_identity(window):
    return {k:window.get(k) for k in ("pid","hwnd","processStart","instance_id")}


def visible_status(info, frames, pids):
    """Fail closed when a successful probe no longer has its verified frame."""
    if info.get("code") not in ("READY", "BRIDGE_OBSERVED"): return info
    current = [window_identity(w) for w in frames if w["kind"]==info["id"] and w["pid"] in pids and w.get("visible",True)]
    if not any(w in current for w in info.get("verified_windows",[])):
        info.update(code="BACKGROUND_ONLY" if pids else "CAD_NOT_RUNNING",document=None,verified_windows=[])
    return info


def row(kind, source, pids, root, manifest, choices, frames=None, background=False):
    info = {"id": kind, "name": NAMES[kind], "code": "NOT_INSTALLED", "installed": False,
            "managed": source.get("managed", False), "enabled": source.get("enabled", False), "pending": source.get("pending", False), "pids": pids,
            "document": None, "endpoint": "TCP · 等待 Rhino" if kind == "rhino" else "檔案 IPC · 無網路端口" if kind == "autocad" else "COM · 無網路端口",
            "version": None, "expected_version": None, "update": "unknown", "instances": [], "verified_windows": []}
    spec = manifest.get("components", {}).get(kind, {})
    info["expected_version"] = spec.get("package_version") or (spec.get("plugin_asset") or {}).get("version")
    if not source or not Path(source.get("python", "")).is_file():
        return info
    info["installed"] = True
    try:
        info["version"] = version(source, kind)
        if info["version"] and info["expected_version"]:
            from_version = tuple(int(x) for x in info["version"].split(".") if x.isdigit())
            to_version = tuple(int(x) for x in info["expected_version"].split(".") if x.isdigit())
            info["update"] = "compatible" if info["version"] == info["expected_version"] else "available" if from_version < to_version else "different"
        if kind=='autocad':
            from autocad_channel import local_channel
            channel=local_channel(root)
            recovery=channel.snapshot()
            if recovery.get('recovery'):
                info.update(code='RECOVERY_REQUIRED',recovery=recovery,
                            read_available=recovery.get('read_available',False),write_available=False,
                            message='修改暫停；'+('可透過 MCP 唯讀查圖。' if recovery.get('read_available') else '唯讀查詢目前尚未就緒。')+'請檢查並確認圖面；不會自動補送。')
                return info
            if recovery.get("code") == "NO_DOCUMENT":
                info.update(code="NO_DOCUMENT", message="請在 AutoCAD／LT 開啟或新增圖面，再重新檢查連線。")
                return info
            if recovery.get('code')=='DESKTOP_BUSY_OTHER_CLIENT':
                info.update(code='BUSY',message='另一個要求正在使用通道；背景檢查不會插入繪圖指令。')
                return info
        if not pids:
            if kind=='autocad':
                from cad_launch import executable
                from cad_products import product_for_executable
                path=executable(root,kind)
                if path:info['product']=product_for_executable(path);info['name']=info['product'] or info['name']
            info["code"] = "LICENSING_ERROR" if licensing_error(root, kind) else "CAD_NOT_RUNNING"
            return info
        frames = window_scan.scan() if frames is None else frames
        visible = [w for w in frames if w["kind"]==kind and w["pid"] in pids and w.get("visible",True)]
        if kind=='autocad' and len(visible)==1 and visible[0].get('product'):info['product']=visible[0]['product'];info['name']=info['product']
        if not visible:
            info["code"] = "BACKGROUND_ONLY"
            info["message"] = "只有背景程序，尚無可見的主視窗；按「開啟 "+NAMES[kind]+"」可顯示視窗。"
            return info
        if kind == "rhino":
            instances = collect([w["pid"] for w in visible])
            info["instances"] = instances
            supported = [i for i in instances if i.get("guard_protocol") == 1 and any(w["pid"]==i["pid"] and w["hwnd"]==i.get("hwnd") for w in visible)]
            if not supported:
                info["code"] = "VERSION_MISMATCH" if instances else "STARTING" if any(time.time()-float(w.get("processStart",0))<120 for w in visible) else "BRIDGE_NOT_CONNECTED"
                if instances: info["message"] = "請更新 Rhino MCP 外掛並重新開啟 Rhino，以啟用獨立視窗綁定。"
                return info
            instance = supported[0]  # Health probe only; never selects a tool target.
            info["verified_windows"] = [window_identity(w) for w in visible if w["pid"]==instance["pid"] and w["hwnd"]==instance["hwnd"]]
            info.update(endpoint="各視窗獨立 TCP 端口", plugin_version=(instance.get("version") or "").split("+")[0])
            if "command" not in source:
                info["code"] = "NOT_ENABLED"
                return info
            info.update(probe(source, kind, root, instance["port"]))
        else:
            if len(pids) != 1:
                info["code"] = "SELECT_TARGET"
                return info
            if kind == "autocad" and background:
                # Scheduled checks never submit CAD commands, even for older bridges.
                frame, app, error = channel.target()
                if error not in (None, "CAD_BUSY") or not frame or not app:
                    info.update(code="BRIDGE_NOT_CONNECTED",
                                message="尚無可驗證的原生橋接狀態。可按「重新檢查」驗證連線。")
                    return info
                matched = [w for w in visible if window_identity(w) == window_identity(frame)]
                if not matched:
                    info.update(code="TARGET_MISMATCH")
                    return info
                info.update(verified_windows=[window_identity(w) for w in matched],
                            cad_version=app.get("version"), hwnd=app["hwnd"],
                            code="BUSY" if error else "NOT_ENABLED" if not source.get("enabled") else "BRIDGE_OBSERVED",
                            message="請按「重新檢查」來驗證 AutoCAD 並完成啟用。" if source.get("pending")
                            else "由 AutoCAD 原生事件回報橋接狀態。可按「重新檢查」驗證 MCP 連線。")
                return info
            if kind=='autocad' and visible[0].get('product')=='AutoCAD LT':
                from autocad_context import read_context
                app=read_context(root,visible[0])
                info['name']='AutoCAD LT';info['product']='AutoCAD LT'
            else:app = native(source, kind)
            matched = [w for w in visible if w["hwnd"]==app.get("hwnd")]
            if not matched:
                info["code"]="TARGET_MISMATCH"
                info["message"]="MCP 尚未附加到可見的軟體視窗，請重新檢查連線。"
                return info
            info["verified_windows"] = [window_identity(w) for w in matched]
            info.update(document=app.get("document"), cad_version=app.get("version"), hwnd=app.get("hwnd"))
            if kind == "inventor":
                info["code"] = "READY" if app.get("ready") else "LICENSING_ERROR" if licensing_error(root, kind) else "STARTING"
            elif not app.get("document"):
                info["code"] = "NO_DOCUMENT"
            elif app["document"].get("busy"):
                info["code"] = "BUSY"
            elif "command" not in source:
                info["code"] = "NOT_ENABLED"
            else:
                info.update(probe(source, kind, root))
                if app.get('product')=='AutoCAD LT' and info.get('code')=='READY' and info.get('bridge_hwnd')!=app['hwnd']:
                    info['code']='TARGET_MISMATCH';info['message']='AutoCAD LT 橋接視窗身分不符，已停止連線。'
        if not source.get("enabled") and info["code"] == "READY":
            info["code"] = "NOT_ENABLED"
    except Exception as exc:
        info["code"] = "VERSION_MISMATCH" if kind=='autocad' and 'BRIDGE_UPDATE_REQUIRED' in str(exc) else "LICENSING_ERROR" if licensing_error(root, kind) else "BRIDGE_NOT_CONNECTED"
        info["message"] = str(exc)[-800:]
    return info


def recovery_items(root, windows):
    """Identify interrupted work by the original process and frame, never by a reused title."""
    from autocad_channel import identity, recovery_channels
    for channel in recovery_channels(root):
        state = channel.state()
        record = state.get("recovery")
        if not record:
            continue
        original = record.get("frame")
        window = next((w for w in windows if w["kind"] == "autocad" and not record.get("closed_observed")
                       and original and identity(w) == identity(original)
                       and channel.ipc.name in ("ipc", f'window-{w["hwnd"]}')), None)
        item = {**state, "window_id": window["window_id"] if window else None,
                "request_id": record["request_id"], "command": record.get("command"),
                "reason": record.get("reason"), "error": record.get("error"),
                "interrupted_document": record.get("document")}
        for key, default in (("current_document", None), ("read_available", False), ("write_available", False),
                             ("recovery_mode", "unverified")):
            item.setdefault(key, default)
        yield channel, item


def attach_recoveries(root, panel):
    from autocad_channel import local_channel
    by_id = {w["window_id"]: w for w in panel["windows"] if w["kind"] == "autocad"}
    for w in by_id.values():
        w["recovery"] = None
    items = [item for _, item in recovery_items(root, panel["windows"])]
    items.sort(key=lambda item: item["window_id"] is None)
    for item in items:
        window = by_id.get(item["window_id"])
        if window and window["recovery"] is None:
            window["recovery"] = {key: item[key] for key in (
                "request_id", "command", "reason", "error", "can_confirm", "recovery_mode",
                "target_token", "interrupted_document", "current_document", "read_available",
                "write_available", "code")}
    panel["autocad_recoveries"] = items
    panel["autocad_recovery"] = items[0] if items else local_channel(root, desktop=False).snapshot()


def prepare_recovery(root, source, request_id, token):
    # Run inside the managed CAD environment, which owns the notification dependencies.
    if not source or not source.get("managed"):
        raise ValueError("請先完成 Toolkit 的 AutoCAD 安裝。")
    result = subprocess.run([source["python"], "-X", "utf8", str(Path(__file__).with_name("autocad_recover.py")),
                             "--root", str(root), "--request-id", request_id, "--target-token", token],
                            capture_output=True, text=True, encoding="utf8", timeout=20,
                            creationflags=0x08000000 if os.name == "nt" else 0)
    if result.returncode:
        raise ValueError("恢復檢查未完成。" + result.stderr[-800:])
    value = json.loads(result.stdout)
    if not value.get("ok"):
        raise ValueError(value.get("error", "恢復檢查未完成，修改仍暫停。"))
    return value


_fence_lock = threading.Lock()
_fences = {}


def auto_fence(root, source):
    """Schedule only native maintenance. Repeated status polls never resubmit drawing work."""
    if not source.get("managed"):
        return
    from autocad_channel import recovery_channels, identity
    for channel in recovery_channels(root):
        if not channel.recovery.exists():
            continue
        state = channel.snapshot()
        record = state.get("recovery")
        if not record or state["can_confirm"] or state["code"] != "RECOVERY_REQUIRED":
            continue
        frame, context, error = channel.recovery_target(record)
        if (error or not frame or record.get("frame") != identity(frame) or not state["target_token"]
                or context.get("modal") or context["document"].get("busy")):
            continue
        key = (str(root), frame["hwnd"], record["request_id"], state["target_token"])
        with _fence_lock:
            if key in _fences:
                continue
            if len(_fences) >= 128:
                finished = next((k for k, done in _fences.items() if done), None)
                if finished is None:
                    continue
                del _fences[finished]
            _fences[key] = False

        def fence(key=key):
            try:
                prepare_recovery(root, source, key[2], key[3])
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # Keep the barrier. Explicit unlock reports the reason and can try again.
            finally:
                with _fence_lock:
                    _fences[key] = True
        threading.Thread(target=fence, daemon=True, name="AutoCAD-recovery").start()


def _settled_recovery(channel, key, deadline):
    # A status worker may be proving isolation for this exact request. Wait
    # only for its lease, never for a CAD command and never resubmit a probe.
    while True:
        state = channel.state()
        record = state.get("recovery")
        if record and record["request_id"] != key:
            raise ValueError("中斷紀錄已變更，請重新檢查。")
        if state["code"] != "DESKTOP_BUSY_OTHER_CLIENT":
            return state
        if time.monotonic() >= deadline:
            raise ValueError("AutoCAD 通道仍在忙碌，請稍後再試。")
        time.sleep(.1)


def unlock_recovery(args):
    from autocad_channel import identity
    windows = window_scan.refresh(args.root)["windows"] if args.window_id else []
    target = None
    if args.window_id:
        store = Store(args.root)
        with store.db() as db:
            row = db.execute("SELECT * FROM windows WHERE kind='autocad' AND id=?", (args.window_id,)).fetchone()
            if row:
                target = identity(store.window(row))
    candidates = []
    for channel, item in recovery_items(args.root, windows):
        if args.window_id and item["window_id"] != args.window_id:
            # The frame can close after the panel was shown but before the click.
            original = item["recovery"].get("frame")
            if not target or not original or target != identity(original):
                if args.request_id and item["request_id"] == args.request_id:
                    raise ValueError("中斷紀錄與指定的視窗不符，請重新檢查。")
                continue
        if not args.request_id or item["request_id"] == args.request_id:
            candidates.append((channel, item))
    if not candidates:
        return {"ok": True, "already_unlocked": True}
    if len(candidates) > 1:
        raise ValueError("有多筆中斷紀錄，請指定視窗或要求識別。")
    channel, item = candidates[0]
    key = item["request_id"]
    deadline = time.monotonic() + 7
    if item["code"] == "DESKTOP_BUSY_OTHER_CLIENT":
        item = _settled_recovery(channel, key, deadline)
        if not item.get("recovery"):
            return {"ok": True, "already_unlocked": True}
    token = item["target_token"]
    if args.target_token is not None and args.target_token != token and item["recovery_mode"] != "closed":
        raise ValueError("目前圖面已改變，請重新檢查視窗。")
    if not item["can_confirm"]:
        if item["code"] != "RECOVERY_REQUIRED" or not token:
            raise ValueError("AutoCAD 仍在忙碌或橋接尚未就緒，請完成目前指令後再解除寫入暫停。")
        failure = None
        try:
            prepare_recovery(args.root, discover(args.root, args.config).get("autocad"), key, token)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            failure = exc
        state = _settled_recovery(channel, key, deadline)
        if not state.get("recovery"):
            return {"ok": True, "already_unlocked": True}
        if failure and (not state["can_confirm"] or state["target_token"] != token):
            raise ValueError("尚未確認舊指令已隔離，寫入仍暫停。" + str(failure)) from failure
        if not state["can_confirm"] or state["recovery"]["request_id"] != key:
            raise ValueError("AutoCAD 尚未完成隔離，請等待目前指令結束後再試。")
        token = state["target_token"]
    while True:
        try:
            channel.confirm(key, token)
            break
        except RuntimeError as exc:
            if str(exc) != "DESKTOP_BUSY_OTHER_CLIENT" or time.monotonic() >= deadline:
                raise ValueError("AutoCAD 通道仍在忙碌，請稍後再試。") from exc
            # The nonblocking lease was taken by a poll before confirm ran.
            # Revalidate the original request and token under lock on retry.
            time.sleep(.1)
    return {"ok": True, "message": "已解除寫入暫停。舊指令已隔離，不會自動重送。"}


def single_status(root, config, manifest, kind, background):
    sources = discover(root, config)
    pids = running_processes()
    if kind == "autocad":
        try:
            auto_fence(root, sources.get(kind, {}))
        except (OSError, ValueError):
            pass  # The status row below reports unreadable evidence without sending work.
    result = row(kind, sources.get(kind, {}), pids[kind], root, manifest, {}, background=background)
    if result["code"] in ("READY", "BRIDGE_OBSERVED"):
        result = visible_status(result, window_scan.scan(), running_processes()[kind])
    return result


def snapshot(root, config, manifest):
    sources = discover(root, config)
    pids = running_processes()
    choices = {}
    # Isolate COM and MCP waits from UI; calls are bounded by their child process.
    def get(kind):
        try:
            command = [sys.executable, str(Path(__file__).resolve()), "row", "--root", str(root), "--kind", kind]
            data = {"source": sources.get(kind, {}), "pids": pids[kind], "manifest": manifest, "choices": choices}
            if _workers is not None:
                command = [sys.executable, str(Path(__file__).resolve()), "row-worker", "--root", str(root), "--kind", kind]
                return diagnostic_worker("row:" + kind, command).request(data, timeout=22)
            child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, encoding="utf-8", creationflags=0x08000000 if os.name == "nt" else 0)
            try:
                output, error = child.communicate(json.dumps(data), timeout=22)
            except subprocess.TimeoutExpired:
                if child.poll() is None:
                    if os.name == "nt":
                        subprocess.run(["taskkill.exe", "/PID", str(child.pid), "/T", "/F"], capture_output=True,
                                       creationflags=0x08000000, timeout=5)
                    else:
                        child.kill()
                child.communicate(timeout=5)
                raise
            if child.returncode:
                raise RuntimeError(error[-500:])
            return json.loads(output)
        except Exception:
            return {"id": kind, "name": NAMES[kind], "code": "CHECK_TIMEOUT", "installed": bool(sources.get(kind)),
                    "managed": sources.get(kind, {}).get("managed", False), "pids": pids[kind], "update": "unknown", "instances": [],
                    "message": "軟體未在時間內回應；不會另外啟動或關閉 CAD。"}
    with ThreadPoolExecutor(max_workers=3) as pool:
        rows = list(pool.map(get, NAMES))
    # A window can close while its bridge check is in flight.
    current_frames = window_scan.scan()
    current_pids = running_processes()
    rows = [visible_status(r,current_frames,current_pids[r["id"]]) for r in rows]
    return {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "rows": rows, "history": history.recent(root)}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["worker", "row-worker", "snapshot", "row", "clear-history", "windows", "rename-window", "locate-window", "bind-window", "cancel-binding", "release-binding", "confirm-document", "clear-window-titles", "open-cad", "application-state", "autocad-recovery-state", "prepare-autocad-recovery", "confirm-autocad-recovery", "unlock-autocad-recovery"])
    parser.add_argument("--root", required=True)
    parser.add_argument("--config", default=str(Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"))
    parser.add_argument("--manifest")
    parser.add_argument("--kind", choices=list(NAMES))
    parser.add_argument("--product", choices=["AutoCAD", "AutoCAD LT"])
    parser.add_argument("--pid", type=int)
    parser.add_argument("--window-id")
    parser.add_argument("--request-id")
    parser.add_argument("--binding-id")
    parser.add_argument("--name")
    parser.add_argument("--serial", type=int)
    parser.add_argument("--epoch", type=int)
    parser.add_argument("--target-token")
    parser.add_argument("--wait-seconds",type=int,default=0)
    args = parser.parse_args(argv)
    if args.action in ("worker", "row-worker"):
        global _workers
        from status_worker import serve
        _workers = {}
        def handle(request):
            if args.action == "row-worker":
                return row(args.kind, request["source"], request["pids"], args.root, request["manifest"], request["choices"])
            action = request.get("action")
            arguments = request.get("arguments", [])
            if action == "status" and isinstance(arguments, list) and len(arguments) == 2:
                kind, mode = arguments
                if isinstance(kind, str) and kind in NAMES and mode in ("background", "manual"):
                    return single_status(args.root, args.config, load(args.manifest) if args.manifest else {},
                                         kind, mode == "background")
            if action not in ("snapshot", "windows", "scan", "history") or arguments:
                raise ValueError("常駐檢查程序僅接受唯讀監控要求。")
            if action == "scan":
                return window_scan.scan()
            if action == "history":
                return history.recent(args.root)
            return main([action, "--root", args.root, "--config", args.config] + (["--manifest", args.manifest] if args.manifest else []))
        try:
            serve(handle)
        finally:
            close_workers()
        return None
    if args.action == "row":
        data = json.load(sys.stdin)
        value = row(args.kind, data["source"], data["pids"], args.root, data["manifest"], data["choices"])
    elif args.action == "snapshot":
        value = snapshot(args.root, args.config, load(args.manifest) if args.manifest else {})
    elif args.action == "clear-history":
        history.clear(args.root)
        value = {"ok": True}
    elif args.action == "confirm-document":
        value = {"ok": True}
    elif args.action == "unlock-autocad-recovery":
        value = unlock_recovery(args)
    elif args.action == "windows":
        value = window_scan.refresh(args.root, names=True)
        attach_recoveries(args.root, value)
        from cad_launch import product_status
        value['autocad_products']=product_status(args.root,value['windows'])
    elif args.action == 'autocad-recovery-state':
        from autocad_channel import local_channel
        value=local_channel(args.root).state()
    elif args.action == 'confirm-autocad-recovery':
        from autocad_channel import local_channel
        value=local_channel(args.root).confirm(args.request_id,args.target_token)
    elif args.action == 'prepare-autocad-recovery':
        value = prepare_recovery(args.root, discover(args.root, args.config).get("autocad"),
                                 args.request_id, args.target_token)
    elif args.action in ("open-cad","application-state"):
        from cad_launch import ensure_started, wait_for_application
        if not args.kind: raise ValueError("請指定要開啟的軟體。")
        value = ensure_started(args.root,args.kind,args.product) if args.action=="open-cad" else wait_for_application(args.root,args.kind,args.wait_seconds,args.product)
    else:
        store = Store(args.root)
        panel = window_scan.refresh(args.root)
        window = next((w for w in panel["windows"] if w["window_id"] == args.window_id), None)
        if args.action == "clear-window-titles":
            window_scan.apply_names(args.root, panel["windows"], clear=True)
        elif args.action == "cancel-binding":
            store.cancel(args.request_id)
        elif args.action == "release-binding":
            b = store.binding(args.binding_id)
            with window_lock(args.root, b["window_id"], timeout=25):
                store.release(args.binding_id)
        else:
            if not window: raise ValueError("視窗已關閉，請重新選取。")
            if args.action == "rename-window":
                store.rename(args.window_id, args.name or "")
                window_scan.apply_names(args.root, store.windows())
            elif args.action == "locate-window": window_scan.locate(window)
            elif args.action == "bind-window":
                store.bind(args.request_id, args.window_id, args.binding_id)
        value = {"ok": True}
    return value


if __name__ == "__main__":
    try:
        result = main()
        if result is not None:
            print(json.dumps(result, ensure_ascii=True))
    except (ValueError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=True))
        sys.exit(2)
    except Exception:
        import traceback
        traceback.print_exc(file=sys.stderr)
        print(json.dumps({"error": "無法完成這次要求，請重新檢查視窗或到「MCP 管理」修復元件。"}, ensure_ascii=True))
        sys.exit(1)
