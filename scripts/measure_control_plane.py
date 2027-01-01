"""Read-only local inventory and reproducible cold/warm scan benchmark.

Never attaches COM, renames windows, changes Toolkit state or calls CAD tools.
Logical file sizes are not allocated disk usage; hardlinks are not deduplicated.
"""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
from status_worker import Worker


def inventory(root):
    totals, errors = {}, 0
    if not root.is_dir():
        return {"exists": False, "categories": {}, "errors": 0}
    for directory, folders, files in os.walk(root, followlinks=False):
        folders[:] = [n for n in folders if not (Path(directory) / n).is_symlink()
                      and not (os.name == "nt" and (Path(directory) / n).is_junction())]
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            parts = path.relative_to(root).parts
            category = parts[0] if len(parts) > 1 else "root_files"
            if parts[0] == "versions" and len(parts) > 2:
                category = "/".join(parts[:2])
            try:
                row = totals.setdefault(category, {"logical_bytes": 0, "files": 0})
                row["logical_bytes"] += path.stat().st_size
                row["files"] += 1
            except OSError:
                errors += 1
    return {"exists": True, "categories": totals, "errors": errors}


def benchmark(rounds):
    command = [sys.executable, "-c", "import window_scan; window_scan.scan()"]
    env = {**os.environ, "PYTHONPATH": str(ROOT / "engine")}
    cold, warm = [], []
    with tempfile.TemporaryDirectory(prefix="toolkit-measure-") as directory:
        config = Path(directory) / "config.toml"; config.write_text("")
        worker = Worker([sys.executable, str(ROOT / "engine/runtime.py"), "worker",
                         "--root", directory, "--config", str(config)])
        try:
            worker.request({"action": "scan"})  # Warm-up excluded.
            pid = worker.process.pid
            for _ in range(rounds):
                start = time.perf_counter()
                subprocess.run(command, env=env, check=True, capture_output=True, timeout=20)
                cold.append((time.perf_counter() - start) * 1000)
                start = time.perf_counter()
                worker.request({"action": "scan"})
                warm.append((time.perf_counter() - start) * 1000)
                assert worker.process.pid == pid
        finally:
            worker.close()
    return {"scope": "Read-only native window scan only; not full CAD health or desktop CPU",
            "rounds": rounds, "cold_python_starts": rounds, "warm_python_starts_after_warmup": 0,
            "cold_median_ms": statistics.median(cold), "warm_median_ms": statistics.median(warm),
            "cold_ms": cold, "warm_ms": warm}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(os.environ.get("LOCALAPPDATA", ".")) / "McpToolkit"))
    parser.add_argument("--output", required=True)
    parser.add_argument("--rounds", type=int, default=10)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("rounds must be positive")
    report = {"schema": 1, "python": sys.version.split()[0], "inventory": inventory(Path(args.root)),
              "legacy_schedule": {"windows_seconds": 2, "snapshot_seconds": 10,
                                  "scheduled_outer_starts_per_minute": 36,
                                  "note": "Source-derived upper cadence; excludes skipped overlapping checks and nested processes"},
              "benchmark": benchmark(args.rounds)}
    try:
        state = json.loads((Path(args.root) / "state.json").read_text(encoding="utf-8"))
        targets = {str(Path(p).resolve()) for p in state.get("active", {}).values()}
        report["active_version_breakdown"] = [
            {"version_directory": Path(target).name,
             "envs": inventory(Path(target) / "envs"),
             "payload": inventory(Path(target) / "payload")} for target in sorted(targets)]
    except (OSError, ValueError):
        report["active_version_breakdown"] = []
    output = Path(args.output); output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
