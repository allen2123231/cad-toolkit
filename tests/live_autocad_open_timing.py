"""Run the C01 open-order regression against two already-open local CAD test windows."""
import argparse
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, perf_counter_ns, sleep

import pywintypes
import win32con
import win32gui

REPO = Path(__file__).resolve().parents[1]
VERSION = json.loads((REPO / "sources.json").read_text(encoding="utf-8"))["version"]
REPORT = REPO / "test-results" / f"v{VERSION}-dual-cad"
FIXTURE = REPO / "test-results/lt2027-beta-passive-20261130/LT-AB-C01.dwg"
ROOT = Path(os.environ["LOCALAPPDATA"]) / "McpToolkit"
ENGINE = ROOT / "desktop" / VERSION / "engine"
sys.path.insert(0, str(ENGINE))
from probe import Client

PRODUCTS = ("AutoCAD", "AutoCAD LT")
STARTUP_FILES = {
    "C01-Full-v072.dwg", "C01-LT-v072.dwg", "C01-Full-Open-Check.dwg",
    "C01-Full-Return-Check.dwg", "C01-LT-Open-Check.dwg", "C01-Full-switch-v072.dwg",
}
POLL_SECONDS = .003


def ensure(condition, message):
    if not condition:
        raise RuntimeError(message)


def canonical(path):
    return os.path.normcase(os.path.abspath(path)) if path else ""


def sha256(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest().upper()


def cli(action, *args):
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(ENGINE / "runtime.py"), action, "--root", str(ROOT), *map(str, args)],
        capture_output=True, text=True, encoding="utf8", timeout=30, check=True,
    )
    return json.loads(proc.stdout)


class StampedQueue(Queue):
    def put(self, item, *args, **kwargs):
        super().put({**item, "observed_ns": perf_counter_ns()}, *args, **kwargs)


class TimedClient(Client):
    def __init__(self, spec):
        super().__init__([spec["command"], *spec.get("args", [])],
                         env={**os.environ, **spec.get("env", {})}, cwd=spec.get("cwd"), timeout=25)
        self.messages = StampedQueue()

    def open_drawing(self, path):
        self.counter += 1
        rpc_id = self.counter
        request = {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
                   "params": {"name": "drawing", "arguments": {"operation": "open", "data": {"path": str(path)}}}}
        send_start = perf_counter_ns()
        self.send(request)
        sent = perf_counter_ns()  # The JSON-RPC line is flushed to the actual relay pipe.
        reply = self.messages.get(timeout=self.timeout)
        ensure(reply.get("id") == rpc_id, f"Expected response {rpc_id}, got {reply}")
        return {"rpc_id": rpc_id, "send_started_ns": send_start, "sent_ns": sent,
                "reply_received_ns": reply["observed_ns"], "reply": reply}


def cad_state(frame):
    hwnd = frame["hwnd"]
    mdi = win32gui.FindWindowEx(hwnd, 0, "MDIClient", None)
    _, child = win32gui.SendMessageTimeout(mdi, win32con.WM_MDIGETACTIVE, 0, 0,
                                          win32con.SMTO_ABORTIFHUNG, 25)
    caption = win32gui.GetWindowText(child)
    stamp = perf_counter_ns()
    try:
        context = json.loads((ROOT / "ipc" / f"toolkit-context-{hwnd}.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        # The native bridge replaces this file during a document switch.
        context = {}
    return {"ns": stamp, "path_observed_ns": perf_counter_ns(), "hwnd": hwnd, "child": child, "caption": caption,
            "document": context.get("document"), "verified_open": context.get("verified_drawing_open")}


def document_matches(sample, target):
    return (
        sample["caption"].casefold() == target.name.casefold()
        and canonical((sample["document"] or {}).get("path")) == canonical(target)
    )


class Observer:
    def __init__(self, frame, other, target):
        self.frame, self.other, self.target = frame, other, target
        self.stop = Event()
        self.samples = {key: [] for key in ("target", "other")}
        self.initial = {"target": self.baseline(frame), "other": self.baseline(other)}
        self.native_active = None
        self.full_path_proof = None
        self.error = None
        self.timeouts = {"target": 0, "other": 0}

    @staticmethod
    def baseline(frame):
        deadline = monotonic() + 2
        while True:
            try:
                sample = cad_state(frame)
                if sample["document"] is not None:
                    return sample
            except pywintypes.error as exc:
                if exc.winerror != 1460 or monotonic() >= deadline:
                    raise
            if monotonic() >= deadline:
                raise TimeoutError("No native document context before the timing test")
            sleep(.04)

    def __enter__(self):
        self.threads = [
            Thread(target=self.watch, args=(role, frame), daemon=True)
            for role, frame in (("target", self.frame), ("other", self.other))
        ]
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=1)
        ensure(not any(thread.is_alive() for thread in self.threads), "CAD observer failed to stop")

    def watch(self, role, frame):
        try:
            while not self.stop.is_set():
                try:
                    sample = cad_state(frame)
                except pywintypes.error as exc:
                    if exc.winerror != 1460:
                        raise
                    self.timeouts[role] += 1
                    continue
                self.samples[role].append(sample)
                if role == "target" and sample["caption"].casefold() == self.target.name.casefold():
                    if self.native_active is None or sample["child"] != self.native_active["child"]:
                        self.native_active = sample
                    if self.full_path_proof is None and document_matches(sample, self.target):
                        self.full_path_proof = sample
                self.stop.wait(POLL_SECONDS)
        except Exception as exc:
            self.error = repr(exc)


def ordering(sent, active, response):
    return sent < active < response


class DesktopBusy(RuntimeError):
    """An explicit rejection before CAD could receive the open request."""


def value(reply):
    response = reply.get("result", {})
    if response.get("isError"):
        for item in response.get("content", []):
            try:
                error = json.loads(item.get("text", ""))
            except ValueError:
                continue
            if isinstance(error, dict) and error.get("code") == "DESKTOP_BUSY_OTHER_CLIENT":
                raise DesktopBusy(error["code"])
    ensure(not reply.get("error") and not response.get("isError"), f"MCP open failed: {reply}")
    data = response.get("structuredContent")
    if data is None:
        data = "\n".join(x["text"] for x in response.get("content", []) if x.get("type") == "text")
    try:
        return Client.decode(data)
    except RuntimeError as exc:
        if "DESKTOP_BUSY_OTHER_CLIENT:" in str(exc):
            raise DesktopBusy("DESKTOP_BUSY_OTHER_CLIENT") from exc
        raise


def status(client, frame):
    deadline = monotonic() + 3
    while True:
        try:
            result = client.call("system", {"operation": "status"})
        except RuntimeError as exc:
            if "DESKTOP_BUSY_OTHER_CLIENT" not in str(exc) or monotonic() >= deadline:
                raise
        else:
            info = result.get("payload", result)
            if info["recovery"]["code"] != "DESKTOP_BUSY_OTHER_CLIENT" or monotonic() >= deadline:
                break
        sleep(.05)
    ensure(info["backend"] == "file_ipc" and info["hwnd"] == frame["hwnd"], f"Wrong MCP route: {info}")
    return info


def observe_open(client, frame, binding, other_frame, other_client, target, run):
    before = status(client, frame)
    other_before = status(other_client, other_frame)
    ensure(before["ready"] and other_before["ready"], "Both bindings must be READY")
    observer = Observer(frame, other_frame, target)
    ensure(observer.initial["target"]["verified_open"] == 1, "Installed native verified-open bridge required")
    ensure(not document_matches(observer.initial["target"], target), f"Target {target.name} is already active")
    try:
        with observer:
            run.update(client.open_drawing(target))
            receipt = value(run["reply"])
            ensure(canonical(receipt["payload"].removeprefix("opened: ")) == canonical(target),
                   f"Unexpected open receipt: {receipt}")
            after = status(client, frame)
            other_after = status(other_client, other_frame)
    finally:
        run["watch"] = {"initial": observer.initial, "target_active": observer.native_active,
                        "target_full_path_proof": observer.full_path_proof, "error": observer.error,
                        "sample_timeouts": observer.timeouts,
                        "sample_counts": {k: len(v) for k, v in observer.samples.items()}}
        run["watch"]["other_transitions"] = [
            sample for sample in observer.samples["other"]
            if (sample["child"], sample["caption"]) != (observer.initial["other"]["child"], observer.initial["other"]["caption"])
        ]
        times = [sample["ns"] for sample in observer.samples["other"]]
        run["watch"]["other_max_sampling_gap_ms"] = round(max((b-a for a, b in zip(times, times[1:])), default=0) / 1e6, 3)
    active = observer.native_active
    path_proof = observer.full_path_proof
    ensure(not observer.error and active and path_proof and active["child"] == path_proof["child"],
           f"Missing independent Windows/bridge evidence for {target}")
    ensure(ordering(run["sent_ns"], path_proof["path_observed_ns"], run["reply_received_ns"])
           and ordering(run["sent_ns"], active["ns"], run["reply_received_ns"]),
           f"Target not observed before success: {run}")
    ensure(not run["watch"]["other_transitions"] and run["watch"]["sample_counts"]["other"] > 1,
           f"Other window did not stay on its original MDI child: {run}")
    document = after["recovery"]["current_document"]
    ensure(canonical(document["path"]) == canonical(target) and document["id"] == path_proof["document"]["id"],
           f"Wrong bound document after opening: {document}")
    ensure(after["recovery"]["code"] == "READY", f"Unexpected binding after switch: {after}")
    ensure(other_before["recovery"]["current_document"] == other_after["recovery"]["current_document"],
           f"Other MCP route changed: {other_after}")
    ensure(not cli("windows")["confirmations"], "Unexpected confirmation after opening")
    ensure(status(client, frame)["ready"], "Binding did not follow the active document")
    run["verified_path"] = document["path"]
    run["verified_doc_id"] = document["id"]
    run["passed"] = True


def test_window(frame):
    doc = frame["document"]
    path = Path(doc["path"]) if doc.get("path") else None
    if path:
        approved = path.name in STARTUP_FILES or path.name.startswith("C01-Timing-")
        return approved and path.is_relative_to(REPORT) and not doc["dirty"]
    return doc["name"].casefold() == "drawing1.dwg" and not doc["dirty"]


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--self-test", action="store_true", help="Validate chronological assertions without using CAD.")
    args.add_argument("--manifest", type=Path, default=REPORT / "full-open-recheck/package-manifest.json",
                      help="Manifest of the installed candidate to verify.")
    window_selection = args.add_mutually_exclusive_group()
    window_selection.add_argument("--two-full", action="store_true", help="Verify two separate AutoCAD full windows.")
    window_selection.add_argument("--full-window-id",
                                 help="Use one explicit full AutoCAD test window with LT; exclude other full windows.")
    args.add_argument("--fresh-only", action="store_true", help="Open three fresh C01 copies in each window.")
    options = args.parse_args()
    if options.self_test:
        ensure(ordering(1, 2, 3), "Valid ordering rejected")
        for invalid in ((1, 3, 2), (1, 2, 2), (2, 1, 3)):
            ensure(not ordering(*invalid), f"Invalid ordering accepted: {invalid}")
        print("Ordering assertions passed (including premature-success rejection).")
        return
    anchor = {"monotonic_ns": perf_counter_ns(), "utc": datetime.now(timezone.utc).isoformat()}
    folder = REPORT / "open-timing" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    folder.mkdir(parents=True)
    log = {"clock_anchor": anchor, "exe_sha256": sha256(ROOT / "McpToolkit.exe"), "source_sha256": sha256(FIXTURE),
           "source": str(FIXTURE), "cases": []}
    print(folder, flush=True)
    try:
        expected = json.loads(options.manifest.read_text(encoding="utf-8-sig"))
        ensure(expected["version"] == VERSION and expected["setup"]["sha256"].upper() == log["exe_sha256"],
               "Installed candidate differs from the recorded build")
        groups = {g["product"]: g["windows"] for g in cli("windows")["autocad_products"]}
        if options.two_full:
            rows = sorted(groups.get("AutoCAD", []), key=lambda frame: frame["pid"])
            ensure(len(rows) == 2, "Open two independent full AutoCAD test windows first")
            frames = dict(zip(("AutoCAD A", "AutoCAD B"), rows))
        else:
            if options.full_window_id:
                groups["AutoCAD"] = [
                    frame for frame in groups.get("AutoCAD", [])
                    if frame["window_id"] == options.full_window_id
                ]
            ensure(all(len(groups.get(p, ())) == 1 for p in PRODUCTS), "Select one full CAD and one LT test window")
            frames = {product: groups[product][0] for product in PRODUCTS}
        products = tuple(frames)
        schedule = (0, 1, 2) if options.fresh_only else (0, 1, 0)
        log["schedule"] = schedule
        ensure(all(w["code"] == "READY" and test_window(w) and not w.get("binding") for w in frames.values()),
               "Both CAD windows must be READY with an unbound, clean C01 test copy or blank Drawing1")
        ensure(len({w["pid"] for w in frames.values()}) == 2, "Products must run in distinct processes")
        log["windows"] = frames
        spec = json.loads((ROOT / "marketplace/plugins/cad-toolkit/.mcp.json").read_text(encoding="utf8"))["mcpServers"]["autocad"]
        log["managed_mcp"] = spec["command"]
        with contextlib.ExitStack() as stack:
            clients, bindings, fixtures = {}, {}, {}
            for product, frame in frames.items():
                client = stack.enter_context(TimedClient(spec))
                client.initialize()
                clients[product] = client
                req = client.call("request_window_binding", {"label": "C01 open timing " + product,
                                                              "window_name": frame["display_name"]})
                ensure(req["state"] == "bound" and req["window_id"] == frame["window_id"], "Wrong window")
                bindings[product] = client.call("get_window_binding", {"request_id": req["request_id"]})
                suffix = {"AutoCAD": "Full", "AutoCAD LT": "LT", "AutoCAD A": "FullA", "AutoCAD B": "FullB"}[product]
                fixtures[product] = [folder / f"C01-Timing-{suffix}-{number}-{folder.name[-7:-1]}.dwg" for number in range(1, len(set(schedule))+1)]
                for path in fixtures[product]:
                    shutil.copyfile(FIXTURE, path)
                    ensure(sha256(path) == log["source_sha256"], f"C01 copy differs: {path}")
            for index in schedule:
                for product, other in (products, products[::-1]):
                    target = fixtures[product][index]
                    run = {"product": product, "target": str(target), "passed": False}
                    log["cases"].append(run)
                    observe_open(clients[product], frames[product], bindings[product],
                                 frames[other], clients[other], target, run)
                    print(f"{product} {target.name}: PASS", flush=True)
        ensure(sha256(FIXTURE) == log["source_sha256"], "Original C01 changed")
        log["passed"] = True
    except DesktopBusy as exc:
        log["passed"] = False
        log["blocked"] = str(exc)
        print(f"BLOCKED: {exc}; open request was not queued or resent.", file=sys.stderr)
        raise SystemExit(2) from exc
    except Exception as exc:
        log["passed"] = False
        log["failure"] = str(exc)
        raise
    finally:
        (folder / "timing-results.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
