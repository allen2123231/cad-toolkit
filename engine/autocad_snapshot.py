"""Window-only AutoCAD diagnostics. No desktop fallback, keystrokes, or CAD commands."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid


def tool():
    return dict(name="capture_cad_window",
                description="Inspect the AutoCAD window and command line even while a tool is waiting. "
                            "No CAD commands. Use window_name when more than one window is open.",
                inputSchema=dict(type="object", additionalProperties=False,
                                 properties={"window_name": {"type": "string"}}))


def select_frame(windows, args, binding=None):
    if not isinstance(args, dict) or set(args) - {"window_name"}:
        raise ValueError("INVALID_ARGUMENT")
    matches = [w for w in windows if w.get("kind") == "autocad" and w.get("live", True)
               and w.get("visible", True) and w.get("window_name")
               and w["window_name"] == args.get("window_name", w["window_name"])]
    if binding:
        matches = [w for w in matches if all(w[k] == binding["window"][k]
                   for k in ("hwnd", "pid", "processStart"))]
    if len(matches) != 1:
        raise ValueError("SELECT_TARGET")
    return matches[0]


def image_path(root, key):
    if not re.fullmatch("[0-9a-f]{32}", key):
        raise ValueError("Invalid diagnostic id")
    return Path(root) / "diagnostics" / "autocad" / (key + ".png")


def capture(root, frame, key=None, *, inline=False):
    import window_scan
    if os.name != "nt" or frame.get("kind") != "autocad" or not window_scan.valid(frame):
        raise ValueError("BINDING_DISCONNECTED")
    token = {k: frame[k] for k in ("pid", "hwnd", "processStart")}
    child = subprocess.run([sys.executable, "-X", "utf8", str(Path(__file__).resolve()), json.dumps(token)],
                           capture_output=True, stdin=subprocess.DEVNULL, creationflags=0x08000000, timeout=5)
    if child.returncode or not child.stdout.startswith(b"\x89PNG\r\n\x1a\n") or not window_scan.valid(frame):
        raise RuntimeError("CAD_CAPTURE_UNAVAILABLE")
    path = image_path(root, key or uuid.uuid4().hex)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_bytes(child.stdout)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    try:
        files = [p for p in path.parent.glob("*.png") if re.fullmatch("[0-9a-f]{32}", p.stem)]
        for old in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[10:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass
    result = dict(ok=True, path=str(path), frame=token, captured_at=time.time())
    if inline:
        result["image"] = base64.b64encode(child.stdout).decode("ascii")
    return result


def attempt(root, frame, key):
    try:
        capture(root, frame, key)
    except Exception:
        # Diagnostics are best effort, independent of the execution lease.
        return


def render(token):
    import ctypes
    import win32gui
    import win32process
    ctypes.windll.user32.SetProcessDPIAware()
    hwnd = token["hwnd"]
    image, (x, y) = pixels(token)
    overlays = []
    def collect(h, _):
        if (win32gui.IsWindowVisible(h) and win32gui.GetWindow(h, 4) == hwnd
                and win32process.GetWindowThreadProcessId(h)[1] == token["pid"]
                and win32gui.GetClassName(h).startswith("HwndWrapper[")
                and not win32gui.GetWindowText(h)):
            overlays.append(h)
    win32gui.EnumWindows(collect, None)
    for h in reversed(overlays[:4]):
        try:
            overlay, (left, top) = pixels(dict(token, hwnd=h))
            if win32gui.GetWindow(h, 4) == hwnd:
                image.paste(overlay, (left-x, top-y))
        except Exception:
            pass
    image.thumbnail((2048, 1536))
    image.save(sys.stdout.buffer, "PNG", compress_level=2)


def pixels(token):
    import ctypes
    import win32gui
    import win32ui
    from PIL import Image
    import window_scan
    u = ctypes.WinDLL("user32")
    u.SetProcessDPIAware()
    hwnd = token["hwnd"]
    if (not window_scan.valid(token) or not win32gui.IsWindowVisible(hwnd)
            or win32gui.IsIconic(hwnd)):
        raise ValueError("Window unavailable")
    x, y, right, bottom = win32gui.GetWindowRect(hwnd)
    width, height = right - x, bottom - y
    if min(width, height) < 64 or width * height > 40_000_000:
        raise ValueError("Invalid size")
    # Only the child can block in PrintWindow. Never copy pixels from the screen DC.
    dc = win32gui.GetWindowDC(hwnd)
    source = win32ui.CreateDCFromHandle(dc)
    memory = source.CreateCompatibleDC()
    bitmap = win32ui.CreateBitmap()
    try:
        bitmap.CreateCompatibleBitmap(source, width, height)
        memory.SelectObject(bitmap)
        if not u.PrintWindow(ctypes.c_void_p(hwnd), ctypes.c_void_p(memory.GetSafeHdc()), 2):
            raise RuntimeError("PrintWindow failed")
        if not window_scan.valid(token):
            raise ValueError("Window changed")
        image = Image.frombytes("RGB", (width, height), bitmap.GetBitmapBits(True), "raw", "BGRX")
        if all(lo == hi for lo, hi in image.getextrema()):
            raise ValueError("Blank capture")
        return image, (x,y)
    finally:
        memory.DeleteDC()
        source.DeleteDC()
        win32gui.ReleaseDC(hwnd, dc)
        win32gui.DeleteObject(bitmap.GetHandle())


if __name__ == "__main__":
    render(json.loads(sys.argv[1]))
