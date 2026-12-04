"""Refresh application content without rebuilding locked third-party binaries."""
from pathlib import Path
import shutil
import sys
import os
import zipfile
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
from common import atomic_json, read_json, sha256
from release_policy import asset_url
from build_payload import build_autocad_input_lock
from autocad_setup import build_protected_dispatcher
payload = ROOT / ".build/payload"
for folder in ("engine", "plugins", "docs"):
    shutil.copytree(ROOT / folder, payload / folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
manifest = read_json(payload / "bundle.json")
sources = read_json(ROOT / "sources.json")
assert all(manifest['components'][c]['commit'] == spec['commit'] for c, spec in sources['components'].items()), 'Changed MCP sources require build_payload.py'
assert all(manifest['components'][c].get('plugin_asset') == spec.get('plugin_asset') for c, spec in sources['components'].items() if not spec.get('build_plugin')), 'Changed native plugin requires build_payload.py'
assert all(manifest['components'][c].get('patch_sha256') == spec.get('patch_sha256') and (not spec.get('patch') or sha256(ROOT/spec['patch']) == spec['patch_sha256']) for c,spec in sources['components'].items()), 'Changed source patch requires build_payload.py'
assert all(sha256(ROOT/'locks'/f'{c}.txt') == sha256(payload/'locks'/f'{c}.txt') for c in sources['components']), 'Changed dependency locks require build_payload.py'
assert manifest['python'] == sources['python'] and manifest['uv'] == sources['uv'], 'Changed runtime requires build_payload.py'
manifest['version'] = sources['version']
for component, spec in sources['components'].items():
    manifest['components'][component]['package_version'] = spec.get('package_version')
build_autocad_input_lock(os.environ.get('MCP_TOOLKIT_DOTNET', 'dotnet'), payload / 'cad/autocad')
build_protected_dispatcher(payload / "cad/autocad/mcp_dispatch.lsp", ROOT / "engine",
                           payload / "cad/autocad-protected/mcp_dispatch.lsp")
manifest["files"] = {p.relative_to(payload).as_posix(): sha256(p) for p in sorted(payload.rglob("*"))
                     if p.is_file() and p.name != "bundle.json" and "__pycache__" not in p.parts}
atomic_json(payload / "bundle.json", manifest)
archive = ROOT / "dist/cad-toolkit-payload.zip"
with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for p in sorted(payload.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts: z.write(p, p.relative_to(payload))
release = read_json(ROOT / "installer/release.json")
release['version'] = sources['version']
release['payload']['url'] = asset_url(sources['version'], 'cad-toolkit-payload.zip')
release["payload"].update(sha256=sha256(archive), size=archive.stat().st_size)
atomic_json(ROOT / "installer/release.json", release)
print("Repacked " + str(archive))
