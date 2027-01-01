"""Visible CAD launch/recovery shared by the UI and all managed MCP services.

Readiness is a visible main frame, never merely a live process. No AutoCAD COM creation,
shell scripts, CAD commands or automatic duplicate instances are used here.
"""
import json
import os
from pathlib import Path
import subprocess
import time

import window_scan
from rhino_instances import process_start
from window_store import Store, active_mail, window_lock
from cad_products import EXECUTABLES,default_candidates

AUTOCAD_PRODUCTS = {"AutoCAD": "acad.exe", "AutoCAD LT": "acadlt.exe"}

def executable_names(kind, product):
    if product is None: return EXECUTABLES[kind]
    if kind != "autocad" or product not in AUTOCAD_PRODUCTS: raise ValueError("無效的 CAD 產品。")
    return (AUTOCAD_PRODUCTS[product],)

NAMES = {"rhino": "Rhino", "autocad": "AutoCAD", "inventor": "Inventor"}
EXES = {"rhino": "Rhino.exe", "autocad": "acad.exe", "inventor": "Inventor.exe"}


def processes(kind, product=None):
    from cad_products import running_executables
    return [pid for _, pid in running_executables(executable_names(kind, product))]


def load(path):
    try: return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError): return {}


def executable(root, kind, product=None):
    state = load(Path(root) / "ui-state.json")
    names = executable_names(kind, product)
    paths = state.get("Paths", {})
    custom = paths.get(product, paths.get(kind)) if product else paths.get(kind)
    if custom and Path(custom).is_file() and Path(custom).name.casefold() in {n.casefold() for n in names}: return Path(custom)
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for exe in names:
            for view in (winreg.KEY_WOW64_64KEY,winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(hive,r"Software\Microsoft\Windows\CurrentVersion\App Paths"+"\\"+exe,0,winreg.KEY_READ|view) as key:
                        value=Path(winreg.QueryValue(key,None).strip('"'))
                        if value.is_file() and value.name.casefold()==exe.casefold():return value
                except OSError:pass
    program = Path(os.environ.get("ProgramW6432", os.environ.get("PROGRAMFILES", "C:/Program Files")))
    candidates = default_candidates(program,kind)
    return next((p for p in candidates if p.name in names and p.is_file()), None)


def list_managed_windows(root, kind, product=None):
    """Describe visible frames without exposing another conversation's binding handle."""
    from autocad_channel import identity, read
    from autocad_context import on_start_tab
    executable_names(kind, product)
    panel = window_scan.refresh(root)
    base = Path(root) / "ipc"
    windows = []
    for frame in panel["windows"]:
        if frame["kind"] != kind or not frame.get("visible", True) or not frame.get("live", True):
            continue
        if product and frame.get("product") != product:
            continue
        w = dict(frame)
        owner = w.pop("binding", None)
        busy = bool((owner or {}).get("busy") or w.get("document_busy"))
        start = kind == "autocad" and on_start_tab(w)
        recovery = False
        if kind == "autocad":
            local = base / f'window-{w["hwnd"]}'
            for directory in (local, base):
                if not directory.is_dir():
                    continue
                barrier = directory / "toolkit-recovery.json"
                try:
                    busy = busy or active_mail(directory)
                    record = read(barrier)
                    if record and (not record.get("frame") or identity(record["frame"]) == identity(w)):
                        recovery = True
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    # Keep discovery available even if evidence cannot be parsed.
                    # The write and confirmation paths still reject malformed mail.
                    busy = True
                    recovery = recovery or barrier.exists()
        eligible = Store.eligible(w)
        w.update(window_name=w["display_name"], product=w.get("product") or NAMES[kind],
                 visible=True, document=None if start else w.get("document"),
                 documentPath=None if start else w.get("documentPath"), on_start_tab=start,
                 eligible=eligible, busy=busy, quarantined=bool(w.get("quarantined")),
                 bound=bool(owner), binding_label=(owner or {}).get("label"),
                 transferable_idle=eligible and not busy, recovery_pending=recovery)
        windows.append(w)
    if kind == "inventor" and windows:
        _inventor_document(windows)
    return windows


def _inventor_document(windows):
    """GetActiveObject can expose only one instance. Match its main frame before reading."""
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        return
    try:
        pythoncom.CoInitialize()
        try:
            app = win32com.client.GetActiveObject("Inventor.Application")
            hwnd = int(app.MainFrameHWND)
            match = next((w for w in windows if w["hwnd"] == hwnd), None)
            if match and window_scan.valid(match):
                doc = app.ActiveDocument
                if doc is not None:
                    match.update(document=doc.DisplayName, documentPath=doc.FullFileName or None)
        finally:
            pythoncom.CoUninitialize()
    except (pythoncom.com_error, AttributeError, OSError, ValueError):
        pass  # No running automation object, or a modal dialog rejected the read.


def application_state(root, kind, product=None):
    visible = list_managed_windows(root, kind, product)
    if visible:
        pids = processes(kind, product) if product else processes(kind)
        return {"state":"window_open", "message":NAMES[kind]+" 視窗已開啟，正在確認 MCP 連線。", "windows":visible, "pids":pids}
    return background_state(kind, product)


def background_state(kind, product=None):
    """Also used inside refresh for an outstanding picker with no visible frames."""
    frames = [w for w in window_scan.scan(include_hidden=True) if w["kind"] == kind
              and not w.get("visible", True) and (not product or w.get("product") == product)]
    pids = processes(kind, product) if product else processes(kind)
    if frames:
        return {"state":"hidden", "message":NAMES[kind]+" 目前只有背景視窗。", "windows":frames, "pids":pids}
    if pids:
        starts = [process_start(pid) for pid in pids]
        starting = any(v is not None and time.time()-v < 120 for v in starts)
        return {"state":"starting" if starting else "needs_attention", "message":NAMES[kind]+(" 正在啟動，請等待視窗與授權畫面。" if starting else " 的背景程序尚未提供主視窗，請檢查登入或授權畫面。"), "windows":[], "pids":pids}
    return {"state":"stopped", "message":NAMES[kind]+" 尚未開啟。", "windows":[], "pids":[]}


def _desktop_environment():
    """Use the signed-in Windows user's environment, without MCP runtime overrides."""
    import ctypes as c
    from ctypes import wintypes as wt
    kernel = c.WinDLL("kernel32", use_last_error=True)
    advapi = c.WinDLL("advapi32", use_last_error=True)
    userenv = c.WinDLL("userenv", use_last_error=True)
    token = wt.HANDLE()
    block = c.c_void_p()
    kernel.GetCurrentProcess.restype = wt.HANDLE
    advapi.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, c.POINTER(wt.HANDLE)]
    userenv.CreateEnvironmentBlock.argtypes = [c.POINTER(c.c_void_p), wt.HANDLE, wt.BOOL]
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x000A, c.byref(token)):
        raise c.WinError(c.get_last_error())
    try:
        if not userenv.CreateEnvironmentBlock(c.byref(block), token, False):
            raise c.WinError(c.get_last_error())
        env = {}
        pos = block.value
        while (entry := c.wstring_at(pos)):
            key, _, value = entry.partition("=")
            if key:
                env[key] = value
            pos += len(entry.encode("utf-16-le", "surrogatepass")) + 2
        return env
    finally:
        if block.value:
            userenv.DestroyEnvironmentBlock(block)
        kernel.CloseHandle(token)


def _shortcut_options(path, target, arguments, directory):
    """Only accept standard AutoCAD arguments, never a script or drawing."""
    import re
    match = re.fullmatch(r'\s*/product\s+ACAD\s+/language\s+"?([a-z]{2,3}-[a-z]{2,4})"?\s*',
                         arguments, re.IGNORECASE)
    cache = path.parent / "UserDataCache"
    if (match and Path(target) == path and Path(directory) == cache and cache.is_dir()
            and (path.parent / match[1]).is_dir()):
        return ["/product", "ACAD", "/language", match[1]], cache
    return None


def _autocad_options(path, env):
    if path.name.lower() != "acad.exe" or not path.is_file():
        return [], path.parent
    public = next((v for k, v in env.items() if k.upper() == "PUBLIC"), None)
    if not public:
        return [], path.parent
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        return [], path.parent
    shell = shortcut = None
    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("WScript.Shell")
        options = []
        for link in (Path(public) / "Desktop").glob("AutoCAD*.lnk"):
            shortcut = shell.CreateShortcut(str(link))
            value = _shortcut_options(path, shortcut.TargetPath, shortcut.Arguments, shortcut.WorkingDirectory)
            if value and value not in options:
                options.append(value)
        if len(options) == 1:
            return options[0]
    except (OSError, pythoncom.com_error, AttributeError):
        pass
    finally:
        shortcut = shell = None
        pythoncom.CoUninitialize()
    return [], path.parent


def _desktop_launch(arguments, *, cwd, previous):
    """Launch from the interactive desktop, outside the short-lived MCP host."""
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        # Only the standalone desktop manager ships without pywin32.
        # The MCP host must not fall back to spawning a child in its job.
        import sys
        if Path(sys.argv[0]).name.lower() != 'runtime.py':
            raise RuntimeError('AutoCAD desktop broker unavailable')
        return subprocess.Popen(arguments, close_fds=True, cwd=cwd, env=_desktop_environment()).pid
    desktop = broker = None
    pythoncom.CoInitialize()
    try:
        desktop = win32com.client.Dispatch("Shell.Application").Windows().FindWindowSW(0, None, 8, 0, 1)
        if Path(desktop.FullName).name.lower() != "explorer.exe":
            raise RuntimeError("Windows desktop is unavailable")
        broker = desktop.Document.Application
        broker.ShellExecute(arguments[0], subprocess.list2cmdline(arguments[1:]), cwd, "open", 1)
    finally:
        broker = desktop = None
        pythoncom.CoUninitialize()
    # ShellExecute does not return a PID. Never relaunch on ambiguous startup.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        new = set(processes("autocad", "AutoCAD")) - set(previous)
        if new:
            return next(iter(new)) if len(new) == 1 else None
        time.sleep(.2)
    return None


def ensure_started(root, kind, product=None, *, second_instance=False, drawing_path=None):
    if drawing_path is not None:
        dwg = Path(drawing_path)
        if (kind != "autocad" or product not in (None, "AutoCAD") or not dwg.is_absolute() or dwg.suffix.lower() != ".dwg"
                or not dwg.is_file() or dwg.resolve().suffix.lower() != ".dwg"):
            raise ValueError("Provide an existing absolute DWG path for full AutoCAD")
        product = "AutoCAD"
    if second_instance:
        if kind != "autocad" or product not in (None, "AutoCAD") or second_instance is not True:
            raise ValueError("Second instance requires full AutoCAD")
        product = "AutoCAD"
    executable_names(kind, product)
    with window_lock(root, "launch"+kind, timeout=8):
        state = application_state(root, kind, product) if product else application_state(root, kind)
        if kind=='autocad' and product is None and state['state']=='window_open':
            custom=load(Path(root)/'ui-state.json').get('Paths',{}).get(kind)
            product='AutoCAD LT' if custom and Path(custom).name.casefold()=='acadlt.exe' else 'AutoCAD' if custom else None
            if len(state['windows'])!=1 or (product and state['windows'][0].get('product') not in (None,product)):
                return {**state,'state':'needs_attention','message':'請比對 windows 中的產品與圖檔，再用 request_window_binding(window_name=...) 指定視窗。'}
        if drawing_path is not None and not second_instance and state["state"] != "stopped":
            return {**state,"state":"needs_attention","message":"已有 AutoCAD 程序，未開啟指定圖面。"}
        second = False
        if second_instance:
            # A second frame is an explicit request, never an automatic retry.
            if state["state"] != "window_open":
                return {**state, "state":"needs_attention", "message":"請先確認第一個 AutoCAD 視窗已就緒。"}
            if len(state["windows"]) >= 2:
                if drawing_path is not None:
                    return {**state, "state":"needs_attention", "message":"第二個視窗已存在，未開檔。請核對既有視窗。"}
                return state
            first = state["windows"][0]
            if (set(state["pids"]) != {first["pid"]} or time.time()-first["processStart"] < 30):
                return {**state, "state":"starting", "message":"正在等待 AutoCAD 啟動完成，未新增程序。"}
            if not window_scan.valid(first) or not window_scan.api()[0].IsWindowEnabled(first["hwnd"]):
                return {**state, "state":"needs_attention", "message":"請先檢查第一個 AutoCAD 視窗的提示。"}
            second = True
        if not second and state["state"] == "window_open":
            if len(state["windows"])==1: window_scan.locate(state["windows"][0])
            return state
        if state["state"] == "hidden":
            for w in state["windows"]: window_scan.locate(w)
            return {**state, "state":"starting", "message":"正在顯示既有的 "+NAMES[kind]+" 視窗，不會另開重複程序。"}
        if state["pids"] and not second:
            return state  # Never turn a slow start into a second CAD process.
        marker = Path(root) / "application-launches" / ((kind+("-lt" if product=="AutoCAD LT" else "-full" if product else ""))+".json")
        if second:
            marker = marker.with_name("autocad-full-second.json")
        previous = load(marker)
        if time.time()-previous.get("at",0) < 15:
            return {**state, "state":"starting", "message":"剛才已要求開啟 "+NAMES[kind]+"，正在等待啟動結果。"}
        path = executable(root, kind, product) if product else executable(root, kind)
        if path is None:
            return {**state, "state":"not_installed", "message":"尚未找到 "+NAMES[kind]+("／AutoCAD LT" if kind=='autocad' else '')+" 主程式位置。若軟體已安裝，請在 Toolkit 按「選擇程式」指定 "+('acad.exe 或 acadlt.exe' if kind=='autocad' else EXES[kind])+"；MCP 元件不需要重新安裝。"}
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 1  # Requested interactive CAD must be visible.
        arguments = [str(path), *({"rhino":["/nosplash"], "autocad":[], "inventor":[]}[kind])]
        if kind == "autocad":
            # Desktop GUI and its licensing agent must not inherit relay stdio or cwd.
            env = _desktop_environment()
            switches, directory = _autocad_options(path, env)
            if second and (Path(first["executable"]) != path or not window_scan.valid(first)
                           or set(processes(kind, product)) != {first["pid"]}):
                return {**state, "state":"needs_attention", "message":"AutoCAD 程序已改變，未新增視窗。"}
            if drawing_path is not None:
                arguments.append(str(dwg))
            if path.name.lower() == "acad.exe":
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(json.dumps(dict(at=time.time(),executable=str(path),pid=None)),encoding="utf-8")
                pid = _desktop_launch(arguments + switches, cwd=str(directory), previous=state["pids"])
            else:
                pid = subprocess.Popen(arguments + switches, startupinfo=startup, close_fds=True,
                                       cwd=str(directory), env=env).pid
        else:
            child = subprocess.Popen(arguments, startupinfo=startup, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
            pid = child.pid
        marker.parent.mkdir(parents=True, exist_ok=True)
        temp = marker.with_suffix(".tmp");temp.write_text(json.dumps({"pid":pid,"at":time.time(),"executable":str(path)}),encoding="utf-8");temp.replace(marker)
        # Retain the licensing diagnostic's existing timestamp contract.
        import datetime as dt
        launches = Path(root) / "launches.json"; data = load(launches)
        data[kind] = dt.datetime.now(dt.timezone.utc).isoformat()
        temp = launches.with_suffix(".tmp");temp.write_text(json.dumps(data),encoding="utf-8");temp.replace(launches)
        return {"state":"starting", "message":"正在開啟 "+NAMES[kind]+"，請等待主視窗與 MCP 準備完成。", "pid":pid,"windows":[]}


def wait_for_application(root, kind, seconds=30, product=None):
    deadline = time.monotonic()+min(max(int(seconds),0),45)
    while True:
        state = application_state(root, kind, product) if product else application_state(root, kind)
        if state["state"] not in ("starting",) or time.monotonic()>=deadline: return state
        time.sleep(min(1, max(0,deadline-time.monotonic())))


def tools(kind=None):
    items = [
        {"name":"open_application", "description":"Open this CAD application visibly, or restore its hidden main window. Reuses existing instances; never starts a duplicate while startup is in progress. No CAD document is modified. Use this instead of shell commands or hidden startup.", "annotations":{"readOnlyHint":False,"destructiveHint":False,"openWorldHint":False,"idempotentHint":True}, "inputSchema":{"type":"object","properties":{},"additionalProperties":False}},
        {"name":"get_application_state", "description":"Wait for this application's visible main window. window_open means the window exists; subsequently check the CAD MCP bridge. Keep waiting on starting; do not launch another process.", "annotations":{"readOnlyHint":True,"destructiveHint":False,"openWorldHint":False,"idempotentHint":True}, "inputSchema":{"type":"object","properties":{"wait_seconds":{"type":"integer","minimum":0,"maximum":45,"default":30}},"additionalProperties":False}},
        {"name":"list_windows", "description":"List visible CAD windows with window_name, document, documentPath, binding, busy and recovery status. Does not open or select a window.",
         "annotations":{"readOnlyHint":True, "destructiveHint":False, "openWorldHint":False, "idempotentHint":True},
         "inputSchema":{"type":"object", "properties":{}, "additionalProperties":False}},
    ]
    if kind == "autocad":
        items[0]["inputSchema"]["properties"]["second_instance"] = {
            "type":"boolean", "default":False,
            "description":"Explicitly ensure a second full AutoCAD instance after the first is ready. Never start a third."}
        items[0]["inputSchema"]["properties"]["drawing_path"] = {
            "type":"string", "description":"Optional existing absolute DWG to open at startup of a new full AutoCAD instance. Verify the active file after binding."}
        items[0]["description"] += " For two independent full AutoCAD windows use second_instance=true once the first has been open 30 seconds. Verify both PIDs with get_application_state. Never launch via shell."
        for item in items:
            item["inputSchema"]["properties"]["product"] = {"type":"string","enum":list(AUTOCAD_PRODUCTS)}
    return items


def product_status(root, frames):
    from autocad_context import on_start_tab, read_context
    result = []
    for product in AUTOCAD_PRODUCTS:
        windows = []
        for frame in frames:
            if frame.get("product") != product:
                continue
            if on_start_tab(frame):
                windows.append({**frame, "code": "WAITING_FOR_DRAWING", "document": None})
                continue
            try:
                context = read_context(root, frame)
                doc = context["document"]
                code = "WAITING_FOR_DRAWING"
                if doc.get("id"):
                    code = "READY" if context.get("guard_protocol") in (3, 4) else "BRIDGE_NOT_CONNECTED"
                if code == "READY" and product == "AutoCAD" and not window_scan.autocad_mdi_client(frame):
                    code = "BRIDGE_NOT_CONNECTED"
                if code == "READY" and (doc.get("busy") or not window_scan.api()[0].IsWindowEnabled(frame["hwnd"])):
                    code = "BUSY"
            except (RuntimeError, OSError, ValueError):
                code = "BRIDGE_NOT_CONNECTED"
                doc = None
            windows.append({**frame, "code": code, "document": doc})
        path = executable(root, "autocad", product)
        result.append({"product": product, "executable": str(path) if path else None, "windows": windows})
    return result
