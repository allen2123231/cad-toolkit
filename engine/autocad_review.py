"""Open a saved result for review without changing the drafting connection."""
from contextlib import ExitStack
from pathlib import Path
import time
import uuid

import window_scan
from autocad_channel import atomic, failed, lease, local_channel, read
from window_store import Store, window_lock


def refuse(code):
    return dict(ok=False, code=code, retry_automatically=False)


def review(conversation, path, window_name, timeout=30):
    dwg = Path(path)
    if not dwg.is_absolute() or dwg.suffix.lower() != ".dwg":
        return failed("DRAWING_PATH_INVALID")
    if not dwg.is_file():
        return failed("DRAWING_FILE_NOT_FOUND")
    binding = conversation.binding_id
    if not binding:
        return failed("SELECT_TARGET")
    root = conversation.root
    store = Store(root)
    window_scan.refresh(root)
    source = conversation.bound_window(binding)
    targets = [w for w in store.windows() if w["kind"] == "autocad" and w["display_name"] == window_name]
    if len(targets) != 1 or targets[0]["window_id"] == source["window_id"]:
        return refuse("REVIEW_TARGET_INVALID")
    target = targets[0]
    if target.get("product") != "AutoCAD":
        return refuse("REVIEW_REQUIRES_FULL_AUTOCAD")
    channel = local_channel(root, lambda: conversation.bound_window(binding, reclaim=False))
    with ExitStack() as stack:
        for key in sorted((source["window_id"], target["window_id"])):
            stack.enter_context(window_lock(root, key, timeout=1))
        stack.enter_context(lease(channel.ipc))
        if channel._reconcile():
            return failed("RECOVERY_REQUIRED")
        _, context, error = channel.target()
        if error:
            return failed(error)
        doc = context["document"]
        if doc["dirty"] or not channel._same_drawing_path(doc["path"], dwg):
            return refuse("SAVE_AND_VERIFY_ACTIVE_DRAWING")
        current = next((w for w in store.windows() if w["window_id"] == target["window_id"]), None)
        if (not current or current["display_name"] != window_name or current["binding"]
                or current["quarantined"] or not window_scan.valid(target)):
            return refuse("REVIEW_TARGET_UNAVAILABLE")
        review_dir = root / "ipc" / ("window-" + str(int(target["hwnd"])))
        if review_dir.exists():
            stack.enter_context(lease(review_dir))
            if ((review_dir / "toolkit-recovery.json").exists() or
                    (review_dir / "pcad-pending.json").exists() or
                    next(review_dir.glob("autocad_mcp_cmd_*.json"), None)):
                return failed("RECOVERY_REQUIRED")
        return deliver(root / "ipc", target, dwg, timeout)


def deliver(ipc, target, dwg, timeout):
    hwnd = target["hwnd"]
    key = uuid.uuid4().hex
    inbox = ipc / f"review-{hwnd}.json"
    result = ipc / f"review-{key}.result"
    if inbox.exists():
        return refuse("REVIEW_PENDING")
    end = time.monotonic() + timeout
    atomic(inbox, dict(request_id=key, pid=target["pid"], hwnd=hwnd, path=str(dwg),
                       deadline=time.time() + min(timeout, 5)))
    try:
        while time.monotonic() < end:
            response = read(result)
            if response:
                if (response.get("request_id") == key and response.get("hwnd") == hwnd
                        and response.get("status") == "OPENED" and window_scan.valid(target)):
                    return dict(ok=True, path=str(dwg), window_name=target["display_name"],
                                read_only=True, source_closed=False)
                if response.get("request_id") != key or response.get("hwnd") != hwnd:
                    return refuse("REVIEW_UNVERIFIED")
                return refuse("REVIEW_" + response.get("status", "UNVERIFIED"))
            time.sleep(.15)
        return refuse("REVIEW_UNVERIFIED")
    finally:
        if read(inbox, {}).get("request_id") == key:
            inbox.unlink(missing_ok=True)
        result.unlink(missing_ok=True)
