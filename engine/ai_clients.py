"""Merge Toolkit-owned stdio entries into local AI client settings."""
import json
import os
from pathlib import Path

from common import atomic_json, atomic_text, COMPONENTS


def locations():
    base = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
    return {
        "antigravity": Path.home() / ".gemini/config/mcp_config.json",
        "t3": base / "userdata/settings.json",
        "t3-dev": base / "dev/settings.json",
    }


def read_settings(path):
    raw = path.read_bytes() if path.exists() else None
    try:
        data = json.loads(raw.decode("utf-8-sig")) if raw is not None else {}
        if isinstance(data, dict) and isinstance(data.get("mcpServers", {}), dict):
            return raw, data
    except ValueError:
        pass
    raise ValueError(f"請先修正 AI 設定檔的 JSON 格式：{path}")


def launch_fields(entry):
    if not isinstance(entry, dict):
        return None
    config = entry.get("transport", entry)
    if not isinstance(config, dict):
        return None
    env = config.get("env", {})
    if isinstance(env, list):
        env = {v["name"]: v["value"] for v in env if isinstance(v, dict) and "name" in v and "value" in v}
    return config.get("command"), config.get("args"), env


def synchronize(state, clients, definitions, active):
    # Compare only launch fields. Clients may normalize the JSON or add tool filters.
    owned = state.get("ai_entries", {})
    paths = locations()
    changes = []
    updated = {}
    for client in sorted((set(clients) | set(owned)) - {"codex"}):
        path = paths[client]
        prior = owned.get(client, {})
        if prior:
            path = Path(prior["path"])
        raw, data = read_settings(path)
        servers = data.setdefault("mcpServers", {})
        previous = prior.get("servers", {})
        desired = definitions if client in clients else {}
        entries = {}
        dirty = False
        for component in COMPONENTS:
            name = "cad-toolkit-" + component
            old = previous.get(name)
            current = servers.get(name)
            if old is None and component not in desired:
                continue
            if name in servers and (old is None or launch_fields(current) != launch_fields(old)):
                if component in desired:
                    raise ValueError(f"{name} 已有其他啟動設定，請先檢查 {path}")
                continue
            if component not in desired:
                if name in servers:
                    del servers[name]
                    dirty = True
                continue
            definition = desired[component]
            entry = dict(current or {})
            if "transport" in entry:
                entry["transport"] = {"type": "stdio", **definition,
                    "env": [{"name": k, "value": v} for k, v in definition["env"].items()]}
            else:
                entry.update(definition)
            pending = component not in active
            if pending or current is None or component in prior.get("pending", []):
                if client == "antigravity":
                    entry["disabled"] = pending
                else:
                    entry["enabled"] = not pending
            entries[name] = definition
            if entry != current:
                servers[name] = entry
                dirty = True
        if entries:
            updated[client] = {"path": str(path), "servers": entries, "pending": sorted(set(desired) - set(active))}
        if dirty:
            changes.append((path, raw, data))

    written = []
    try:
        for path, raw, data in changes:
            if (path.read_bytes() if path.exists() else None) != raw:
                raise RuntimeError(f"設定剛被修改，請重試：{path}")
            atomic_json(path, data)
            written.append((path, raw, path.read_bytes()))
    except Exception:
        for path, raw, saved in reversed(written):
            if path.read_bytes() == saved:
                if raw is None:
                    path.unlink()
                else:
                    atomic_text(path, raw.decode("utf-8"))
        raise
    state["ai_entries"] = updated
