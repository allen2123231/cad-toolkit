"""Build-time release naming; updater trust stays embedded in the EXE."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def policy():
    value = json.loads((ROOT / "installer/update-policy.json").read_text(encoding="utf-8"))
    repo = value["Repository"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(p in (".", "..") for p in repo.split("/")):
        raise ValueError("Invalid release repository")
    if repo not in value["AssetRepositories"]:
        raise ValueError("Release repository is outside embedded asset trust")
    return value


def asset_url(version, name):
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?", version):
        raise ValueError("Invalid release version")
    return f"https://github.com/{policy()['Repository']}/releases/download/v{version}/{name}"


def channel(version):
    return "stable" if "-" not in version else "beta" if re.search(r"-beta\.\d+$", version) else "preview"
