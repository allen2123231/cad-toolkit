"""Deploy the managed AutoCAD bridge without changing Autodesk security settings."""
import ctypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid
import xml.etree.ElementTree as ET

from common import atomic_json, atomic_text, read_json, sha256

PRODUCT = "{DAF198E8-24CA-49A9-8931-5F292A0A3D31}"
BUNDLE_NAME = "McpToolkit.bundle"
LOCATOR_NAME = "McpToolkit.AutoCAD.ipc.txt"


def owned_package(package):
    return package.get("UpgradeCode") == PRODUCT or package.get("ProductCode") == PRODUCT


def protected_bundle():
    return Path(os.environ["ProgramFiles"]) / "Autodesk/ApplicationPlugins" / BUNDLE_NAME


def build_protected_dispatcher(source, engine, destination):
    text = Path(source).read_text(encoding="utf-8")
    start = text.index("\n(defun mcp-cmd-execute-lisp ")
    end = text.index("\n;; --- Drawing create implementation ---", start)
    evaluator = r"""
(defun mcp-cmd-execute-lisp (params / source form reversed result)
  (setq source (mcp-json-get-string params "toolkit_lisp_source"))
  (cond
    ((or (not source) (= source "") (> (strlen source) 262144))
      (cons nil "INVALID_LISP_SOURCE"))
    (T
      (setq form (vl-catch-all-apply 'read
        (list (strcat "(progn\n" source "\nMCP-TOOLKIT-END-OF-SOURCE)"))))
      (if (and (not (vl-catch-all-error-p form)) (listp form) (eq (car form) 'PROGN)
               (setq reversed (reverse form)) (eq (car reversed) 'MCP-TOOLKIT-END-OF-SOURCE))
        (progn
          (setq result (vl-catch-all-apply 'eval (list (reverse (cdr reversed)))))
          (if (vl-catch-all-error-p result)
            (cons nil (strcat "LISP error: " (vl-catch-all-error-message result)))
            (cons T (strcat "\"" (mcp-escape-string (vl-princ-to-string result)) "\""))))
        (cons nil "INVALID_LISP_SOURCE")))))
"""
    text = text[:start] + evaluator + text[end:]
    ipc = """(defun mcp-toolkit-ipc-directory (/ file value parent)
  (setq parent (getenv "LOCALAPPDATA"))
  (if (and parent (setq file (open (strcat parent "/McpToolkit.AutoCAD.ipc.txt") "r")))
    (progn
      (setq value (read-line file))
      (close file)))
  (if (and value (> (strlen value) 0))
    (strcat (vl-string-translate "\\\\" "/" value) "/")))"""
    text, count = re.subn(r'^\(setq \*mcp-ipc-dir\* "C:/temp/"\)$', lambda _: '(setq *mcp-ipc-dir* (mcp-toolkit-ipc-directory))', text, flags=re.M)
    if count != 1:
        raise ValueError("Unrecognized AutoCAD dispatcher")
    # Scope the managed definitions and reactors to Windows profiles with Toolkit configured.
    text = ipc + "\n(if (mcp-toolkit-ipc-directory)\n(progn\n" + text
    status = (Path(engine) / "autocad_context.lsp").read_text(encoding="utf-8")
    marker = r'\"guard_protocol\":4,'
    if status.count(marker) != 1:
        raise ValueError("Unrecognized AutoCAD context protocol")
    text += "\n" + status.replace(marker, marker + r'\"deployment\":\"program_files\",')
    text += "\n" + (Path(engine) / "autocad_guard.lsp").read_text(encoding="utf-8") + "\n))\n(princ)\n"
    if re.search(r'\(setvar\s+"(?:SECURELOAD|TRUSTEDPATHS|APPAUTOLOAD)"', text, re.IGNORECASE):
        raise ValueError("The protected bridge must preserve AutoCAD security settings")
    atomic_text(destination, text)


def run_bundle_helper(setup, action):
    """Only the installer executable may publish its embedded bridge, after Windows UAC."""
    from ctypes import wintypes as w

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("size", w.DWORD), ("mask", w.ULONG), ("window", w.HWND),
            ("verb", w.LPCWSTR), ("file", w.LPCWSTR), ("parameters", w.LPCWSTR),
            ("directory", w.LPCWSTR), ("show", ctypes.c_int), ("instance", w.HINSTANCE),
            ("id_list", w.LPVOID), ("class_name", w.LPCWSTR), ("key", w.HKEY),
            ("hot_key", w.DWORD), ("icon", w.HANDLE), ("process", w.HANDLE),
        ]

    setup = Path(setup).resolve()
    if not setup.is_file():
        raise RuntimeError("找不到 Toolkit 安裝程式。請用安裝程式重新執行。")
    if action.startswith("install:"):
        verify = subprocess.run([str(setup), "--autocad-system-bundle=verify:" + action[8:]],
                                creationflags=0x08000000, timeout=15)
        if verify.returncode == 0:
            return
        if verify.returncode == 2:
            raise RuntimeError("請先儲存並關閉 AutoCAD 和 AutoCAD LT，再重試。")
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    shell.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
    shell.ShellExecuteExW.restype = w.BOOL
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel.WaitForSingleObject.restype = w.DWORD
    kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    info = ShellExecuteInfo()
    info.size, info.mask, info.show = ctypes.sizeof(info), 0x440, 0
    info.verb, info.file, info.parameters = "runas", str(setup), "--autocad-system-bundle=" + action
    if not shell.ShellExecuteExW(ctypes.byref(info)):
        if ctypes.get_last_error() == 1223:
            raise RuntimeError("已取消系統管理員授權，AutoCAD 橋接部署未完成。")
        raise ctypes.WinError(ctypes.get_last_error())
    code = w.DWORD()
    try:
        if kernel.WaitForSingleObject(info.process, 0xFFFFFFFF) != 0 or not kernel.GetExitCodeProcess(info.process, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(info.process)
    errors = {
        2: "請先儲存並關閉 AutoCAD 和 AutoCAD LT，再重試。",
        3: "受保護目錄有無法驗證的同名套件，請由管理員確認。",
        4: "安裝程式缺少已封裝的 AutoCAD 橋接檔案。",
        5: "無法更新受保護目錄中的 AutoCAD 橋接，請重試。",
    }
    if code.value != 0:
        raise RuntimeError(errors.get(code.value, "AutoCAD 橋接部署失敗。"))


def legacy_bundle():
    return Path(os.environ["APPDATA"]) / "Autodesk/ApplicationPlugins" / BUNDLE_NAME


def locator_path():
    return Path(os.environ["LOCALAPPDATA"]) / LOCATOR_NAME


def inspect_owned(bundle, *, preserve_foreign=False):
    if not bundle.exists():
        return False
    xml = bundle / "PackageContents.xml"
    if bundle.is_symlink() or bundle.is_junction() or xml.is_symlink() or not xml.is_file():
        if preserve_foreign:
            return False
        raise ValueError("無法驗證同名 AutoCAD 套件，已保留原檔。")
    try:
        owns = owned_package(ET.parse(xml).getroot())
    except ET.ParseError:
        owns = False
    if not owns and not preserve_foreign:
        raise ValueError("同名 AutoCAD 套件不屬於 Toolkit，已保留原檔。")
    return owns


def install_bundle(target, setup, root):
    target = Path(target).resolve()
    bridge = protected_bundle()
    legacy = legacy_bundle()
    locator = locator_path()
    receipt_path = target / "autocad-plugin.json"
    # Record the expected installed hash from the same build artifact embedded in setup.
    payload = target / "payload/cad/autocad-protected/mcp_dispatch.lsp"
    expected = sha256(payload)
    receipt = {"bundle": str(bridge), "target": str(target), "dispatcher_sha256": expected,
               "method": "ProtectedApplicationPlugins", "per_document": True}
    old_locator = locator.read_text(encoding="utf-8") if locator.exists() else None
    old_receipt = read_json(receipt_path) if receipt_path.exists() else None
    parked = legacy.with_name(f"McpToolkit.migrated-{uuid.uuid4().hex}")
    had_legacy = inspect_owned(legacy)
    try:
        if had_legacy:
            legacy.rename(parked)
        atomic_text(locator, str(Path(root).resolve() / "ipc") + "\n")
        atomic_json(receipt_path, receipt)
        run_bundle_helper(setup, "install:" + expected)
    except Exception:
        if old_locator is None:
            locator.unlink(missing_ok=True)
        else:
            atomic_text(locator, old_locator)
        if old_receipt is None:
            receipt_path.unlink(missing_ok=True)
        else:
            atomic_json(receipt_path, old_receipt)
        if parked.exists():
            parked.rename(legacy)
        raise
    # A parked legacy folder cannot be scanned by the AutoCAD autoloader.
    if parked.exists():
        shutil.rmtree(parked, ignore_errors=True)
    if not inspect_owned(bridge) or sha256(bridge / "Contents/mcp_dispatch.lsp") != expected:
        raise RuntimeError("AutoCAD 受保護套件與安裝內容不一致。")
    return receipt


def remove_bundle(target, setup, root):
    legacy = legacy_bundle()
    protected = protected_bundle()
    if protected.exists() or protected.with_name("McpToolkit.LtLocalValidation.bundle").exists():
        run_bundle_helper(setup, "remove")
    if inspect_owned(legacy, preserve_foreign=True):
        shutil.rmtree(legacy)
    locator = locator_path()
    if locator.is_file() and locator.read_text(encoding="utf-8").strip() == str(Path(root).resolve() / "ipc"):
        locator.unlink()
    (Path(target) / "autocad-plugin.json").unlink(missing_ok=True)
