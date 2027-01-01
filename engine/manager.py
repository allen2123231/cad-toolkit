"""CAD Toolkit lifecycle manager. GUI and automation share this implementation."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import traceback
import copy

sys.path.insert(0, str(Path(__file__).parent / "vendor"))
from common import COMPONENTS, SKILLS, atomic_json, atomic_text, extract_zip, install_lock, read_json, run, sha256, within
from ai_clients import locations, synchronize
from probe import Client
from experience import Cancelled, friendly_error, outcome
from component_state import prepared_targets,component_ready

def emit(message, **values):
    # ASCII JSON transport works even on Windows consoles configured for CP1252.
    # The GUI decodes Unicode escapes before displaying Traditional Chinese.
    print(json.dumps({"schema": 2, "step": "operation", "component": None, "outcome": "progress",
                      "progress": None, "error_code": None, "next_action": None,
                      "message": message, **values}, ensure_ascii=True), flush=True)

def utc(): return dt.datetime.now(dt.timezone.utc).isoformat()

def codex_home():
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))

def find_codex():
    supplied = os.environ.get('MCP_TOOLKIT_CODEX')
    if supplied and Path(supplied).is_file(): return supplied
    found = shutil.which("codex.exe") or shutil.which("codex")
    if found: return found
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI/Codex/bin"
    candidates = sorted(base.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
    if candidates: return str(candidates[0])
    raise RuntimeError("找不到 Codex CLI。請先安裝或更新 Codex，再重新執行。")

def processes(name):
    if os.name != "nt": return []
    from cad_products import running_executables
    names=('acad.exe','acadlt.exe') if name.casefold()=='acad.exe' else (name,)
    return [{"name": exe, "pid": str(pid)} for exe, pid in running_executables(names)]

def mcp_command(version_dir, component):
    version_dir = Path(version_dir)
    scripts = version_dir / "envs" / component / "Scripts"
    if component == "rhino": return [str(scripts / "rhinomcp.exe")]
    if component == "autocad":
        bootstrap=version_dir/'payload/engine/autocad_session.py'
        if bootstrap.exists():return [str(scripts/'python.exe'),'-X','utf8',str(bootstrap)]
    if component == "inventor":
        bootstrap = version_dir / "payload/engine/inventor_session.py"
        if bootstrap.exists(): return [str(scripts / "python.exe"), "-X", "utf8", str(bootstrap)]
    return [str(scripts / "python.exe"), "-X", "utf8", "-m",
            "autocad_mcp" if component == "autocad" else "src.server"]

def mcp_env(root):
    env = os.environ.copy()
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", AUTOCAD_MCP_BACKEND="file_ipc",
               AUTOCAD_MCP_IPC_DIR=str(Path(root) / "ipc"), AUTOCAD_MCP_IPC_TIMEOUT="45",
               AUTOCAD_MCP_IPC_LONG_TIMEOUT="300")
    return env

def plugin_files(destination, template, commands, version, env, history_root=None):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    metadata = read_json(Path(template) / "plugin.json")
    metadata["version"] = version
    atomic_json(destination / "plugin.json", metadata)
    legacy = dict(metadata)
    legacy.pop("$schema", None)
    legacy["interface"] = legacy.pop("extensions")["com.openai"]["interface"]
    legacy.update(skills="./skills/", mcpServers="./.mcp.json")
    atomic_json(destination / ".codex-plugin/plugin.json", legacy)
    portable, compatible = {}, {}
    for name, cmd in commands.items():
        if history_root:
            tools_dir = destination / "tools"
            tools_dir.mkdir(exist_ok=True)
            for helper in ("relay.py", "history.py", "rhino_instances.py", "rhino_router.py",
                           "window_store.py", "window_scan.py", "probe.py", "cad_launch.py", "cad_dialog.py", "autocad_snapshot.py",
                           "cad_products.py", "autocad_channel.py", "autocad_context.py",
                           "autocad_access.py", "autocad_session.py", "autocad_recover.py",
                           "autocad_setup.py", "autocad_review.py", "common.py"):
                shutil.copy2(Path(__file__).with_name(helper), tools_dir / helper)
            python = Path(cmd[0]).with_name("python.exe")
            cmd = [str(python), "-X", "utf8", str(tools_dir / "relay.py"), "--root", str(history_root), "--component", name, "--", *cmd]
        value = {"command": cmd[0], "args": cmd[1:], "env": {key: env[key] for key in (
            "PYTHONUTF8", "PYTHONIOENCODING", "AUTOCAD_MCP_BACKEND", "AUTOCAD_MCP_IPC_DIR", "AUTOCAD_MCP_IPC_TIMEOUT", "AUTOCAD_MCP_IPC_LONG_TIMEOUT")}}
        compatible[name] = value
        portable[name] = {"type": "stdio", **value}
    atomic_json(destination / "mcp.json", {"$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json", "mcpServers": portable})
    atomic_json(destination / ".mcp.json", {"mcpServers": compatible})
    skill_root = destination / "skills"
    if skill_root.exists(): shutil.rmtree(skill_root)
    skill_root.mkdir()
    for skill, requirements in SKILLS.items():
        if all(r in commands for r in requirements):
            shutil.copytree(Path(template) / "skills" / skill, skill_root / skill)

class ConfigEditor:
    """Edit individual TOML enabled keys; keep unrelated content and restore only owned changes."""
    def __init__(self, home, backups):
        import tomlkit
        self.tomlkit = tomlkit
        self.path = Path(home) / "config.toml"
        self.backups = Path(backups)

    def load(self):
        return self.tomlkit.parse(self.path.read_text(encoding="utf-8") if self.path.exists() else "")

    def save(self, doc):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.backups.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            shutil.copy2(self.path, self.backups / (dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".toml"))
        atomic_text(self.path,self.tomlkit.dumps(doc))

    def conflicts(self, doc, component):
        result = []
        for name, config in doc.get("mcp_servers", {}).items():
            text = json.dumps({"name": name, "command": config.get("command"), "args": config.get("args"), "cwd": config.get("cwd")}).lower()
            if component in text and config.get("enabled", True): result.append(name)
        return result

    def set_policy(self, enabled, originals, *, plugin_enabled=None):
        doc = self.load()
        for component in enabled:
            for name in self.conflicts(doc, component):
                originals.setdefault(name, {"present": "enabled" in doc["mcp_servers"][name],
                                           "value": doc["mcp_servers"][name].get("enabled", True),
                                           "identity": {k: v for k, v in doc["mcp_servers"][name].items() if k != "enabled"}})
                doc["mcp_servers"][name]["enabled"] = False
        plugin = doc.setdefault("plugins", {}).setdefault("cad-toolkit@cad-toolkit-local", {})
        if plugin_enabled is not None:
            plugin["enabled"] = plugin_enabled
        elif enabled:
            plugin["enabled"] = True
        policy = plugin.setdefault("mcp_servers", {})
        for c in COMPONENTS: policy.setdefault(c, {})["enabled"] = c in enabled
        self.save(doc)

    def restore_originals(self, originals):
        doc = self.load()
        for name, prior in originals.items():
            server = doc.get("mcp_servers", {}).get(name)
            if (server is not None and server.get("enabled") is False
                    and {k: v for k, v in server.items() if k != "enabled"} == prior.get("identity")):
                if prior["present"]: server["enabled"] = prior["value"]
                else: del server["enabled"]
        self.save(doc)

class Manager:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.state_path = self.root / "state.json"
        self.state = read_json(self.state_path) if self.state_path.exists() else {
            "schema": 1, "active": {}, "candidate": None, "previous": None, "originals": {}}
        self.config = ConfigEditor(codex_home(), self.root / "backups")
        self.cancel_file = None

    def checkpoint(self):
        if self.cancel_file and self.cancel_file.exists(): raise Cancelled()

    def save(self): atomic_json(self.state_path, self.state)

    def prepared(self):return prepared_targets(self.root,self.state)

    @property
    def clients(self):
        return getattr(self, "requested_clients", set(self.state.get("ai_clients", ["codex"])))

    def select_clients(self, selection):
        clients = {c.strip() for c in selection.split(",") if c.strip()}
        if not clients.issubset({"codex", *locations()}):
            raise ValueError("請選擇有效的 AI 平台")
        if "codex" in clients and not self.state.get("plugin_registered"):
            find_codex()
        self.requested_clients = clients

    def enabled_components(self,components):
        if "codex" not in self.clients:
            return set(components)
        if "codex" not in self.state.get("ai_clients", ["codex"]):
            return set(components).intersection(self.state.get("codex_components", components))
        policy=self.config.load().get('plugins',{}).get('cad-toolkit@cad-toolkit-local',{}).get('mcp_servers',{})
        return {c for c in components if policy.get(c,{}).get('enabled',True)}

    def record_prepared(self,component,target):
        self.state['removed_components']=[c for c in self.state.get('removed_components',[]) if c!=component]
        self.state.get('component_removals',{}).pop(component,None)
        prepared=self.prepared();prepared[component]=str(target);self.state['prepared']=prepared;self.save()

    def prepare_autocad(self,target):
        target=Path(target);lisp=target/'payload/cad/autocad/mcp_dispatch.lsp';cad_dir=target/'autocad'
        shutil.copytree(lisp.parent,cad_dir,dirs_exist_ok=True)
        (self.root/'ipc').mkdir(parents=True,exist_ok=True)
        ipc=(self.root/'ipc').as_posix()+'/'
        text=lisp.read_text(encoding='utf-8').replace('(setq *mcp-ipc-dir* "C:/temp/")','(setq *mcp-ipc-dir* '+json.dumps(ipc,ensure_ascii=False)+')')
        context=Path(__file__).with_name('autocad_context.lsp')
        if context.is_file():
            text+='\n'+context.read_text(encoding='utf-8')
        guard=Path(__file__).with_name('autocad_guard.lsp')
        if not guard.is_file():raise RuntimeError('AutoCAD 安裝來源缺少身分檢查外掛。')
        text+='\n'+guard.read_text(encoding='utf-8')
        (cad_dir/'mcp_dispatch.lsp').write_text(text,encoding='utf-8')
        shutil.copytree(cad_dir,target/'envs/autocad/Lib/lisp-code',dirs_exist_ok=True)

    def preflight(self):
        cad = {c: processes(n) for c, n in zip(COMPONENTS, ("acad.exe", "Inventor.exe", "Rhino.exe"))}
        try: cli = find_codex()
        except RuntimeError as e: cli = str(e)
        doc = self.config.load()
        result = {"cad": cad, "codex": cli, "conflicts": {c: self.config.conflicts(doc, c) for c in COMPONENTS},
                  "active": self.state["active"], "candidate": self.state["candidate"]}
        emit("環境檢查完成；現有設定尚未切換", result=result)
        return result

    def install(self, payload, selected, setup=None, defer_plugin=False):
        payload = Path(payload).resolve()
        manifest = read_json(payload / "bundle.json")
        version = manifest["version"]
        if not re.fullmatch(r"[0-9A-Za-z.+-]+", version): raise ValueError("版本格式錯誤")
        for relative, expected in manifest["files"].items():
            self.checkpoint()
            if sha256(within(payload, relative)) != expected: raise ValueError(f"安裝來源損毀：{relative}")
        self.state['prepared']=self.prepared()
        self.root.joinpath('ipc').mkdir(parents=True,exist_ok=True)
        # Environments use their final absolute paths; relocating a venv breaks console launchers.
        key = version + "-" + "-".join(sorted(selected)) + "-" + sha256(payload / "bundle.json")[:12]
        target = within(self.root, "versions/" + key)
        self.install_target=str(target)
        if target.exists() and not (target / "ready.json").exists() and str(target) in self.state["active"].values():
            raise RuntimeError("不能覆寫正在使用的版本")
        if not (target / "ready.json").exists():
            target.mkdir(parents=True, exist_ok=True)
            emit("正在準備固定版本檔案；完成後可安全停止。", step="prepare")
            shutil.copytree(payload, target / "payload", dirs_exist_ok=True)
            self.checkpoint()
            runtime = target / "payload/runtime/python.exe"
            uv = target / "payload/uv.exe"
            env = os.environ.copy()
            env.update(UV_NO_MANAGED_PYTHON="1", UV_PYTHON_DOWNLOADS="never", PYTHONUTF8="1")
            for index, c in enumerate(selected):
                self.checkpoint()
                marker = target / (c + ".complete.json")
                if marker.exists() and (target / "envs" / c / "Scripts/python.exe").exists():
                    if c=='autocad':self.prepare_autocad(target)
                    self.record_prepared(c,target)
                    emit(f"{c} 已完成，接續下一項。", step="install", component=c, outcome="completed", progress=100*(index+1)/len(selected))
                    continue
                emit(f"正在安裝 {c}；請稍候。", step="install", component=c, progress=100*index/len(selected))
                venv = target / "envs" / c
                run([uv, "venv", "--clear", "--python", runtime, venv], env=env)
                self.checkpoint()
                run([uv, "pip", "install", "--python", venv / "Scripts/python.exe", "--offline", "--no-index",
                     "--find-links", target / "payload/wheels" / c, "--require-hashes", "-r",
                     target / "payload/locks" / (c + ".txt")], env=env)
                wheels = list((target / "payload/wheels" / c).glob(manifest["components"][c]["wheel"]))
                if len(wheels) != 1: raise ValueError("找不到唯一的 MCP 套件")
                run([uv, "pip", "install", "--python", venv / "Scripts/python.exe", "--no-deps", "--offline", wheels[0]], env=env)
                # AutoCAD handshake must work even before AutoCAD starts. Offline only for this smoke check.
                probe_env = mcp_env(self.root)
                if c == "autocad": probe_env["AUTOCAD_MCP_BACKEND"] = "ezdxf"
                with Client(mcp_command(target, c), probe_env) as client:
                    client.initialize()
                    count = len(client.request("tools/list").get("tools", []))
                    if not count: raise RuntimeError(f"{c} 沒有提供工具")
                if c=='autocad':self.prepare_autocad(target)
                atomic_json(marker, {"tools": count, "at": utc()})
                self.record_prepared(c,target)
                emit(f"{c} 安裝完成，接下來需要在 CAD 內設定。", step="install", component=c, outcome="completed", progress=100*(index+1)/len(selected))
            atomic_json(target / "ready.json", {"version": version, "selected": selected, "installed_at": utc()})
        self.checkpoint()
        self.root.joinpath("ipc").mkdir(exist_ok=True)
        lisp = target / "payload/cad/autocad/mcp_dispatch.lsp"
        if "autocad" in selected:
            self.prepare_autocad(target)
        for c in selected:self.record_prepared(c,target)
        self.state["candidate"] = {"path": str(target), "selected": selected, "version": version}
        self.save()
        # Cancellation is deferred during the configuration transaction.
        emit("正在完成元件設定，請稍候。", step="configure", cancellable=False)
        if setup: self.register_windows(Path(setup))
        # Install the Plugin with new servers disabled; existing CAD MCPs keep running.
        if not defer_plugin:
            self.register_plugin(self.state["active"], str(target), set(self.state["active"]))
        emit("元件安裝完成。正在準備 CAD 連線與 AI 平台設定。", candidate=self.state["candidate"],
             autocad_lisp=str(target / "autocad/mcp_dispatch.lsp"), rhino_plugin=str(target / "payload/cad/rhino/rhinomcp.rhp"))

    def configure_plugin(self, active=None):
        candidate = self.state.get('candidate')
        prepared=self.prepared()
        template=(candidate or {}).get('path') or next(iter(prepared.values()),None)
        if not template:
            raise RuntimeError('請先完成連線工具安裝。')
        self.checkpoint()
        emit('正在設定 AI 平台，完成前請勿關閉。', step='configure', cancellable=False)
        if active is None:
            active = self.state['active']
        self.register_plugin(active, template, self.enabled_components(active))
        emit('AI 平台已設定。新元件通過連線檢查後就會啟用。', step='plugin', outcome='completed')

    def setup(self, payload, selected, setup=None):
        failure=None
        try:self.install(payload, selected, setup, defer_plugin=True)
        except Cancelled:raise
        except Exception as exc:
            target=getattr(self,'install_target',None)
            prepared=self.prepared()
            completed=[c for c in selected if prepared.get(c)==target and component_ready(target,c)] if target else []
            if not completed:raise
            selected=completed;failure=exc
            if setup:self.register_windows(Path(setup),read_json(Path(payload)/'bundle.json')['version'])
        pending = set(self.state.get('auto_enable_pending', []))
        active = dict(self.state['active'])
        prepared = self.prepared()
        for component in selected:
            # A reinstall replaces the existing launch path even if the CAD
            # application is open and its native bridge needs a later restart.
            if component in active:
                active[component] = prepared[component]
                pending.discard(component)
            try:
                if component == 'autocad': self.configure_autocad()
                elif component == 'rhino': self.configure_rhino()
                if component not in active:
                    pending.add(component)
            except Exception as exc:
                pending.discard(component)
                emit(f'{component} 元件已安裝，連線設定需要處理。', step='setup', component=component,
                     outcome='needs_action', next_action=getattr(exc,'user_message',str(exc)),details=str(exc))
        self.configure_plugin(active)
        self.state['active'] = active
        self.state['auto_enable_pending'] = sorted(pending)
        self.save()
        if failure is not None:
            emit('部分元件安裝失敗；已完成的 MCP 與原有安裝均已保留，可只重試失敗的元件。',step='setup',outcome='needs_action')
            raise failure
        if all(c in active for c in selected):
            message = '已更新啟用中的元件。請重新啟動 AI 平台以套用新版。'
        elif 'autocad' in pending:
            message = '安裝完成。開啟 AutoCAD 並載入圖面後，請在 MCP 狀態按「重新檢查」完成啟用。'
        else:
            message = '安裝完成。開啟軟體後會自動檢查並啟用連線。'
        emit(message, step='setup', outcome='completed')

    def configure_rhino(self):
        from rhino_setup import install_plugin
        target=self.prepared().get('rhino')
        if not target or not component_ready(target,'rhino'):
            raise RuntimeError('請先完成 Rhino 連線工具安裝。')
        self.checkpoint()
        emit('正在安裝 Rhino 自動連線外掛，完成前請勿關閉。', step='configure_rhino', component='rhino', cancellable=False)
        result = install_plugin(target, getattr(self, 'rhino_exe', None))
        if result.get('toolkit_managed'):
            from rhino_setup import write_manager_locator
            write_manager_locator(self.root)
        opened=processes('Rhino.exe')
        restart=bool(opened) and not result.get('already_installed',False)
        if opened and result.get('already_installed'):
            from rhino_instances import collect
            loaded=collect([int(p['pid']) for p in opened])
            restart=len(loaded)!=len(opened) or any(v.get('guard_protocol')!=1 or v.get('version','').split('+')[0]!=result['version'] for v in loaded)
        result.update(restart_required=restart,installed_at=utc())
        atomic_json(Path(target) / 'rhino-plugin.json', result)
        message = ('外掛已安裝。請自行儲存工作並重新開啟 Rhino，新版會自動連線。'
                   if result['restart_required'] else '外掛已安裝。現在開啟 Rhino，文件準備好後會自動連線。')
        emit(message, step='configure_rhino', component='rhino', outcome='completed', result=result)

    def update(self, payload, selected, setup=None, live_autocad=False):
        """Upgrade the installed set while preserving user policy and root data."""
        installed = set(self.prepared())
        if set(selected) != installed or not installed:
            raise RuntimeError('更新必須沿用目前已安裝的 MCP 清單。')
        opened={c:processes({'rhino':'Rhino.exe','autocad':'acad.exe','inventor':'Inventor.exe'}[c]) for c in selected}
        if any(opened.values()):
            if not live_autocad or any(v for c,v in opened.items() if c!='autocad'):
                raise RuntimeError('請先儲存並關閉 CAD 軟體，再重新按更新。')
            # Explicit development-only runtime maintenance. Never live-upgrade
            # a CAD SDK, package, dependency lock or native Rhino binary.
            manifest=read_json(Path(payload)/'bundle.json')
            for previous in set(self.prepared().values()):
                old=read_json(Path(previous)/'payload/bundle.json')
                if any(old.get(k)!=manifest.get(k) for k in ('components','python','uv')):
                    raise RuntimeError('此更新包含 MCP／原生套件變更，不能在 CAD 開啟時安裝。')
                if any(sha256(Path(previous)/'payload/locks'/f'{c}.txt')!=sha256(Path(payload)/'locks'/f'{c}.txt') for c in selected):
                    raise RuntimeError('此更新包含相依套件變更，請關閉 CAD。')
            from autocad_channel import local_channel,identity
            channel=local_channel(self.root);frame,context,error=channel.target();recovery=channel.state().get('recovery')
            if error or not recovery or recovery.get('frame')!=identity(frame) or recovery.get('document',{}).get('id')!=(context or {}).get('document',{}).get('id'):
                raise RuntimeError('保留原視窗更新需要唯一且閒置的 AutoCAD，以及對應目前圖面的中斷紀錄。')
        before = copy.deepcopy(self.state)
        policy = copy.deepcopy(self.config.load().get('plugins', {}).get('cad-toolkit@cad-toolkit-local', {})) if "codex" in self.clients else {}
        backup = self.root / 'backups' / ('update-' + dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
        backup.mkdir(parents=True)
        atomic_json(backup / 'state.json', before)
        for name in ('ui-state.json', 'updates.json', 'McpToolkit.exe', 'CadToolkitSetup.exe'):
            path = self.root / name
            if path.is_file(): shutil.copy2(path, backup / name)
        if (self.root / 'windows.sqlite3').exists():
            import sqlite3
            with sqlite3.connect(self.root / 'windows.sqlite3') as src, sqlite3.connect(backup / 'windows.sqlite3') as dst: src.backup(dst)
        enabled = {c for c in selected if policy.get('mcp_servers', {}).get(c, {}).get('enabled', c in before['active'])}
        def restore_policy():
            if "codex" not in self.clients: return
            doc = self.config.load()
            doc.setdefault('plugins', {})['cad-toolkit@cad-toolkit-local'] = copy.deepcopy(policy)
            self.config.save(doc)
        try:
            self.install(payload, selected, defer_plugin=True)
            if 'rhino' in selected: self.configure_rhino()
            target = self.state['candidate']['path']
            desired = {c: target for c in before['active']}
            self.register_plugin(desired, target, enabled)
            restore_policy()
            self.state['previous'] = before['active']
            self.state['active'] = desired
            self.state['auto_enable_pending'] = before.get('auto_enable_pending', [])
            self.save()
            if setup: self.register_windows(Path(setup))
            # Complete the protected deployment last. A declined elevation leaves the
            # previous bundle and per-user locator intact for the restored version.
            if 'autocad' in selected:
                self.configure_autocad()
        except Exception:
            # Roll back external launch paths using the just-written ownership record.
            written_entries = self.state.get("ai_entries")
            self.state = copy.deepcopy(before)
            if written_entries:
                self.state["ai_entries"] = written_entries
            self.save()
            try:
                old = (before.get('candidate') or {}).get('path') or next(iter(before['active'].values()), None)
                if old:
                    self.register_plugin(before['active'], old, enabled)
                    if 'rhino' in selected:
                        from rhino_setup import install_plugin
                        install_plugin(before['active'].get('rhino', old))
                for name in ('McpToolkit.exe', 'CadToolkitSetup.exe'):
                    if (backup / name).exists(): shutil.copy2(backup / name, self.root / name)
            finally:
                restore_policy()
                self.state = before
                self.save()
            raise
        emit('更新完成。原安裝位置、啟用設定、視窗名稱與指令紀錄已保留，請重新啟動 AI 平台。', step='update', outcome='completed', backup=str(backup))

    def autocad_setup_exe(self):
        return Path(os.environ.get("MCP_TOOLKIT_SETUP_EXE", str(self.root / "McpToolkit.exe")))

    def configure_autocad(self):
        from autocad_setup import install_bundle
        target = self.prepared().get('autocad')
        if not target:
            raise RuntimeError('請先完成 AutoCAD 連線工具安裝。')
        if processes('acad.exe'):
            raise RuntimeError('請先儲存並關閉 AutoCAD 和 AutoCAD LT，再設定自動連線。')
        self.checkpoint()
        emit('請在 Windows 授權安裝 AutoCAD 自動連線外掛。', step='configure_autocad',
             component='autocad', cancellable=False)
        self.prepare_autocad(target)
        result = install_bundle(target, self.autocad_setup_exe(), self.root)
        emit('AutoCAD 與 LT 自動連線已設定。開啟圖面後即可檢查 MCP 連線。',
             step='configure_autocad', component='autocad', outcome='completed', result=result)

    def register_windows(self, setup, version=None):
        if os.name != "nt": return
        import winreg
        app = self.root / "CadToolkitSetup.exe"
        if setup.resolve() != app.resolve(): shutil.copy2(setup, app)
        desktop_app = self.root / "McpToolkit.exe"
        if setup.resolve() != desktop_app.resolve(): shutil.copy2(setup, desktop_app)
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\CadToolkit"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            for name, value in {"DisplayName": "MCP Toolkit", "DisplayVersion": version or self.state["candidate"]["version"],
                                "Publisher": "allen2123231", "InstallLocation": str(self.root),
                                "UninstallString": f'"{app}" --uninstall'}.items():
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        shortcut = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/MCP Toolkit.lnk"
        run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
             Path(__file__).with_name("create_shortcut.ps1"), "-Target", desktop_app, "-LinkPath", shortcut,
             "-Arguments", f'"--root={self.root}"'], timeout=30)

    def diagnose(self, selected, active=False):
        candidate = self.state.get("candidate")
        prepared=self.prepared()
        result = {}
        for c in selected:
            target = self.state["active"].get(c) if active else prepared.get(c)
            status = {"installed": False, "mcp": False, "cad": False, "bridge": False, "document": None}
            result[c] = status
            if not target or not (Path(target) / "envs" / c).exists():
                status["message"] = "尚未安裝"
                status.update(outcome(c, status))
                emit(f"{c}：尚未安裝", step="diagnose", component=c, result=status, outcome="needs_action", error_code=status['code'], next_action=status['next_action'])
                continue
            status["installed"] = True
            proc = processes({"autocad": "acad.exe", "inventor": "Inventor.exe", "rhino": "Rhino.exe"}[c])
            status["cad"] = bool(proc)
            status["processes"] = proc
            try:
                # Always distinguish successful MCP startup from successful CAD communication.
                env = mcp_env(self.root)
                if c == 'rhino':
                    from rhino_instances import collect
                    instances = [v for v in collect([int(p['pid']) for p in proc]) if v.get('guard_protocol') == 1]
                    instance = instances[0] if instances else None  # Read-only health check, never a conversation target.
                    if instance:
                        env['RHINO_MCP_PORT'] = str(instance['port'])
                        proc = [p for p in proc if int(p['pid']) == instance['pid']]
                        status['processes'] = proc
                if c == "autocad" and len(proc) != 1: env["AUTOCAD_MCP_BACKEND"] = "ezdxf"
                with Client(mcp_command(target, c), env) as client:
                    client.initialize(); tools = client.request("tools/list")
                    status["mcp"] = bool(tools.get("tools"))
                    if len(proc) != 1:
                        status["message"] = "CAD 尚未啟動" if not proc else "多個 CAD 程序：請先確認唯一目標後重試"
                        continue
                    if c == "autocad":
                        helper = Path(__file__).with_name("autocad_readonly.py")
                        python = Path(target) / "envs/autocad/Scripts/python.exe"
                        before = json.loads(run([python, helper,'--root',self.root], timeout=20))
                        if before.get('document_missing'):
                            status['document_missing'] = True
                            status['message'] = 'AutoCAD 尚未開啟圖面'
                            continue
                        if before["cmdactive"] != 0: raise RuntimeError("AutoCAD 有進行中的指令，請完成後再診斷")
                        info = client.call("system", {"operation": "status"})
                        status["backend_status"] = info
                        if not isinstance(info, dict) or info.get("payload", info).get("backend") != "file_ipc":
                            raise RuntimeError("尚未連接 file_ipc")
                        document = client.call("drawing", {"operation": "info"})
                        if isinstance(document, dict) and document.get("ok") is False: raise RuntimeError(str(document))
                        after = json.loads(run([python, helper,'--root',self.root], timeout=20))
                        if before != after: raise RuntimeError("AutoCAD 文件狀態在診斷期間改變，請重新確認目標")
                        status["document"] = {"identity": after, "drawing_info": document}
                    elif c == "rhino":
                        caps = client.call("describe_capabilities")
                        if not isinstance(caps, dict) or caps.get("plugin_matches_server") is not True:
                            raise RuntimeError("Rhino 外掛與 MCP 版本未確認一致：" + str(caps))
                        if caps.get("toolkit_guard_protocol") != 1:
                            raise RuntimeError("請更新配對的 Rhino MCP 外掛並重新開啟 Rhino，以啟用視窗綁定。")
                        status["capabilities"] = caps
                        status["document"] = client.call("get_document_summary")
                    else:
                        # The upstream connect() may launch Inventor. Bind GetActiveObject directly
                        # in a read-only helper instead, so diagnostics can never launch a new instance.
                        helper = Path(__file__).with_name("inventor_readonly.py")
                        text = run([Path(target) / "envs/inventor/Scripts/python.exe", helper], timeout=30)
                        status["document"] = json.loads(text)
                    status["bridge"] = True
                    status["message"] = "連線成功（唯讀檢查）"
            except Exception as e: status["message"] = str(e)
            finally:
                enabled = self.state['active'].get(c) == target and self.state.get('plugin_registered', False)
                policy = self.config.load().get('plugins', {}).get('cad-toolkit@cad-toolkit-local', {}) if "codex" in self.clients else {}
                enabled = enabled and policy.get('enabled', True) and policy.get('mcp_servers', {}).get(c, {}).get('enabled', False)
                if self.state.get("ai_entries") and self.state["active"].get(c) == target:
                    enabled = True
                status.update(outcome(c, status, enabled))
                emit(f"{c}：{status.get('message', '檢查完成')}", step="diagnose", component=c, result=status,
                     outcome="completed" if status['ready'] else "needs_action", error_code=None if status['ready'] else status['code'], next_action=status['next_action'])
        report = {"at": utc(), "candidate": candidate, "results": result}
        atomic_json(self.root / "diagnostics.json", report)
        return result

    def register_plugin(self, mapping, template_target, enabled):
        marketplace = self.root / "marketplace"
        candidate = self.state.get("candidate")
        mapping_active = set(mapping)
        mapping={**self.prepared(),**mapping}
        commands = {c: mcp_command(path, c) for c, path in mapping.items()}
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S%f")
        version = read_json(Path(template_target) / ("ready.json" if (Path(template_target)/'ready.json').exists() else "payload/bundle.json"))["version"] + "+codex." + stamp
        plugin_files(marketplace / "plugins/cad-toolkit", Path(template_target) / "payload/plugins/cad-toolkit",
                     commands, version, mcp_env(self.root), history_root=self.root)
        atomic_json(marketplace / ".agents/plugins/marketplace.json", {"name": "cad-toolkit-local",
            "interface": {"displayName": "MCP Toolkit"}, "plugins": [{"name": "cad-toolkit",
                "source": {"source": "local", "path": "./plugins/cad-toolkit"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}, "category": "Productivity"}]})
        inline = self.state.get("plugin_registered") and hasattr(self, "requested_clients")
        if "codex" in self.clients and not inline:
            self.register_codex(marketplace, enabled)
        if self.clients - {"codex"} or self.state.get("ai_entries"):
            definitions = read_json(marketplace / "plugins/cad-toolkit/.mcp.json")["mcpServers"]
            synchronize(self.state, self.clients, definitions, mapping_active)
        if inline:
            checked = "codex" in self.clients
            if not checked and "codex" in self.state.get("ai_clients", ["codex"]):
                policy = self.config.load().get("plugins", {}).get("cad-toolkit@cad-toolkit-local", {})
                servers = policy.get("mcp_servers", {})
                self.state["codex_components"] = sorted(
                    c for c in mapping_active if servers.get(c, {}).get("enabled", True))
            self.config.set_policy(enabled if checked else set(), self.state["originals"], plugin_enabled=checked)
        self.state["ai_clients"] = sorted(self.clients)
        self.state["plugin_candidate_path"] = candidate['path'] if candidate else template_target
        self.save()

    def register_codex(self, marketplace, enabled):
        self.config.set_policy(enabled, self.state["originals"])
        self.save()  # Persist restoration data before any external command.
        cli = find_codex()
        run([cli, "plugin", "marketplace", "add", str(marketplace)], timeout=60)
        run([cli, "plugin", "add", "cad-toolkit@cad-toolkit-local"], timeout=90)
        self.state["plugin_registered"] = True
        self.save()

    def activate(self, selected):
        candidate = self.state.get("candidate")
        prepared=self.prepared()
        if not set(selected).issubset(prepared): raise RuntimeError("請先安裝所選元件")
        checks = self.diagnose(selected)
        failed = [c for c in selected if not checks[c]["bridge"]]
        failed += [c for c in selected if checks[c].get('code') == 'NO_DOCUMENT' and c not in failed]
        if failed: raise RuntimeError("以下元件尚未通過 CAD 連線驗證，保留現有設定：" + ", ".join(failed))
        self.checkpoint()
        previous = dict(self.state["active"])
        desired = {**previous, **{c: prepared[c] for c in selected}}
        self.state["previous"] = previous
        self.save()
        try:
            emit("正在切換這套工具的設定；完成前請勿關閉。", step="configure", cancellable=False)
            self.register_plugin(desired, prepared[selected[0]], self.enabled_components(previous)|set(selected))
            self.state["active"] = desired
            self.state['auto_enable_pending'] = [c for c in self.state.get('auto_enable_pending', []) if c not in selected]
            self.save()
        except Exception:
            if "codex" in self.clients:
                self.config.restore_originals(self.state["originals"])
                self.config.set_policy(set(previous), self.state["originals"])
            if previous: self.register_plugin(previous, next(iter(previous.values())), set(previous))
            raise
        emit("設定已切換。請在 AI 平台開啟新對話驗證工具；目前對話不會熱更新。", active=desired)

    def rollback(self):
        previous = self.state.get("previous")
        if previous is None: raise RuntimeError("沒有可還原的切換紀錄")
        # Rhino registrations are external; never switch a loaded plugin silently.
        if self.state["active"].get("rhino") != previous.get("rhino") and processes("Rhino.exe"):
            raise RuntimeError("請先自行儲存工作並關閉 Rhino，再還原及重新註冊對應外掛")
        if self.state["active"].get("autocad") != previous.get("autocad") and previous.get("autocad"):
            from autocad_setup import install_bundle
            if processes("acad.exe"):
                raise RuntimeError("請先儲存並關閉 AutoCAD 和 AutoCAD LT，再還原橋接。")
            previous_bridge = Path(previous["autocad"]) / "payload/cad/autocad-protected/mcp_dispatch.lsp"
            if not previous_bridge.is_file():
                raise RuntimeError("前一版使用舊的 AutoCAD 部署方式。請使用前一版安裝程式還原。")
            install_bundle(previous["autocad"], self.autocad_setup_exe(), self.root)
        self.checkpoint()
        emit("正在還原設定，請等候完成。", step="configure", cancellable=False)
        if self.state.get("originals"):
            self.config.restore_originals(self.state["originals"])
            self.config.set_policy(set(previous), self.state["originals"])
        if previous: self.register_plugin(previous, next(iter(previous.values())), set(previous))
        if not previous and self.state.get("ai_entries"):
            self.register_plugin({}, next(iter(self.prepared().values())), set())
        self.state["previous"], self.state["active"] = self.state["active"], previous
        self.state['auto_enable_pending'] = []
        self.save()
        emit("已還原上一組 MCP 設定；請在 AI 平台開啟新對話。", active=previous)

    def remove_component(self, selected):
        if len(selected)!=1 or selected[0] not in COMPONENTS:
            raise ValueError('請一次選擇一套 MCP 解除安裝')
        component=selected[0]
        names={'rhino':('Rhino.exe',),'autocad':('acad.exe','acadlt.exe'),'inventor':('Inventor.exe',)}[component]
        if any(processes(name) for name in names):
            raise RuntimeError('請先自行儲存並關閉對應的 CAD，再解除安裝這套 MCP')
        prepared=self.prepared()
        if component not in prepared and component in self.state.get('component_removals',{}):
            prepared[component]=self.state['component_removals'][component]
        if component not in prepared:
            emit('這套 MCP 已解除安裝。', outcome='completed');return
        backup=Path(os.environ.get('LOCALAPPDATA',self.root.parent))/'McpToolkitBackups'/('component-'+component+'-'+dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
        backup.mkdir(parents=True)
        atomic_json(backup/'state.json',self.state)
        if self.config.path.is_file():shutil.copy2(self.config.path,backup/'config-before.toml')
        enabled=self.enabled_components(self.state.get('active',{}))-{component}
        targets=set(prepared.values())|set((self.state.get('previous') or {}).values())
        versions=self.root/'versions'
        if versions.is_dir() and not versions.is_symlink() and not versions.is_junction():
            targets.update(str(p) for p in versions.iterdir() if p.is_dir() and not p.is_symlink() and not p.is_junction())
        self.checkpoint()
        emit('正在停用這套 MCP 並移除自動連線外掛…',cancellable=False)
        # Persist exclusion first: failed cleanup cannot re-enable an old cached build.
        self.state.setdefault('component_removals',{})[component]=prepared[component]
        self.state['removed_components']=sorted(set(self.state.get('removed_components',[]))|{component})
        for key in ('active','prepared','previous'):
            if isinstance(self.state.get(key),dict):self.state[key].pop(component,None)
        if self.state.get('candidate'):
            self.state['candidate']['selected']=[c for c in self.state['candidate'].get('selected',[]) if c!=component]
        self.state['auto_enable_pending']=[c for c in self.state.get('auto_enable_pending',[]) if c!=component]
        if "codex" in self.clients:
            self.config.set_policy(enabled,self.state["originals"])
        self.save()
        self.register_plugin(self.state.get('active',{}),prepared[component],enabled)
        native={'removed':[],'preserved':[]}
        if component=='autocad':
            from autocad_setup import remove_bundle
            remove_bundle(prepared[component], self.autocad_setup_exe(), self.root)
        elif component=='rhino':
            from uninstall_cleanup import remove_rhino
            native=remove_rhino(targets,backup)
        atomic_json(backup/'native-removal.json',native)
        if not native['preserved']:
            self.state['component_removals'].pop(component,None);self.save()
        # Immutable version caches may be shared by other MCPs or an existing
        # Codex process. Full Toolkit uninstall owns their eventual deletion.
        emit('這套 MCP 已解除安裝；其他 MCP、Toolkit 與工作文件已保留。請重新啟動 AI 平台，讓既有對話卸載舊工具。',
             outcome='needs_action' if native['preserved'] else 'completed',backup=str(backup),preserved=native['preserved'])

    def uninstall(self):
        if any(processes(name) for name in ('Rhino.exe','acad.exe','Inventor.exe')):
            raise RuntimeError("請先自行儲存工作並關閉 CAD，再解除安裝")
        targets = set(self.prepared().values()) | set((self.state.get('previous') or {}).values())
        if self.state.get('candidate'): targets.add(self.state['candidate']['path'])
        versions = self.root / 'versions'
        if versions.is_dir():
            targets.update(str(p.resolve()) for p in versions.iterdir() if p.is_dir() and not p.is_symlink() and not p.is_junction() and (p / 'ready.json').is_file())
        backup = Path(os.environ.get('LOCALAPPDATA', self.root.parent)) / 'McpToolkitBackups' / ('uninstall-' + dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
        backup.mkdir(parents=True)
        atomic_json(backup / 'state.json', self.state)
        for name in ('ui-state.json','updates.json','windows.sqlite3','windows.sqlite3-wal','windows.sqlite3-shm','history.sqlite3'):
            if (self.root / name).is_file(): shutil.copy2(self.root / name, backup / name)
        if self.config.path.is_file(): shutil.copy2(self.config.path, backup / 'config-before.toml')
        self.checkpoint()
        emit("正在移除 Toolkit 設定並還原舊設定，請等候完成。", step="configure", cancellable=False)
        target = self.prepared().get("autocad") or self.state.get("component_removals", {}).get("autocad")
        if target:
            from autocad_setup import remove_bundle
            remove_bundle(target, self.autocad_setup_exe(), self.root)
        if self.state.get("ai_entries"):
            synchronize(self.state, set(), {}, set())
            self.save()
        if "codex" in self.clients:
            self.config.set_policy(set(), self.state["originals"])
        if self.state.get("plugin_registered"):
            cli = find_codex()
            run([cli, "plugin", "remove", "cad-toolkit@cad-toolkit-local"], timeout=60)
            run([cli, "plugin", "marketplace", "remove", "cad-toolkit-local"], timeout=60)
            self.state["plugin_registered"] = False
        if self.state.get("originals"):
            self.config.restore_originals(self.state["originals"])
        from uninstall_cleanup import remove_rhino
        native = remove_rhino(targets, backup)
        atomic_json(backup / 'native-removal.json', native)
        self.state["active"] = {}; self.state['auto_enable_pending'] = []; self.state["uninstalled_at"] = utc(); self.save()
        if os.name == "nt":
            import winreg
            for product in ('CadToolkit','McpToolkit'):
                key_path = r'Software\Microsoft\Windows\CurrentVersion\Uninstall' + '\\' + product
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                        location = winreg.QueryValueEx(key, 'InstallLocation')[0]
                    if Path(location).resolve() == self.root: winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
                except FileNotFoundError: pass
            if native['removed']:
                def remove_key(path):
                    try:
                        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,path) as key:
                            children=[winreg.EnumKey(key,i) for i in range(winreg.QueryInfoKey(key)[0])]
                        for name in children: remove_key(path+'\\'+name)
                        winreg.DeleteKey(winreg.HKEY_CURRENT_USER,path)
                    except FileNotFoundError: pass
                remove_key(r'Software\McNeel\Rhinoceros\8.0\Plug-ins\f0b5b632-cc3c-43e7-bc88-da29c47b98bc')
            shortcut = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/CAD Toolkit.lnk"
            shortcut.unlink(missing_ok=True)
            (shortcut.parent / "MCP Toolkit.lnk").unlink(missing_ok=True)
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
                try:
                    command = winreg.QueryValueEx(key, "McpToolkit")[0]
                    if str(self.root).lower() in command.lower():
                        winreg.DeleteValue(key, "McpToolkit")
                except FileNotFoundError:
                    pass
        emit("MCP 與 Plugin 已解除安裝，設定已備份；接著清除 Toolkit 安裝資料夾。", outcome='needs_action' if native['preserved'] else 'completed', backup=str(backup), preserved=native['preserved'])

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["preflight", "setup", "update", "install", "configure_plugin", "configure_rhino", "configure_autocad", "diagnose", "activate", "rollback", "uninstall", "remove_component"])
    parser.add_argument("--root", default=str(Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "McpToolkit"))
    parser.add_argument("--components", default="autocad,inventor,rhino")
    parser.add_argument("--payload")
    parser.add_argument("--setup")
    parser.add_argument("--rhino-exe")
    parser.add_argument("--defer-plugin", action="store_true", help="Prepare components; register Plugin in a separate step")
    parser.add_argument("--active", action="store_true")
    parser.add_argument("--live-autocad",action="store_true",help="Development: runtime-only maintenance of a fenced, idle AutoCAD instance")
    parser.add_argument("--cancel-file")
    parser.add_argument("--clients")
    args = parser.parse_args()
    selected = list(dict.fromkeys(args.components.split(",")))
    if not selected or not set(selected).issubset(COMPONENTS): parser.error("請選擇有效的 CAD 元件")
    try:
        with install_lock(args.root):
            manager = Manager(args.root)
            manager.rhino_exe = args.rhino_exe
            if args.clients is not None and args.action in ("setup", "configure_plugin"):
                manager.select_clients(args.clients)
            if args.cancel_file:
                marker = Path(args.cancel_file).resolve()
                if marker.parent != manager.root: raise ValueError('取消標記必須位於安裝目錄')
                manager.cancel_file = marker
            if args.action == "remove_component": manager.remove_component(selected)
            elif args.action == "install": manager.install(args.payload, selected, args.setup, args.defer_plugin)
            elif args.action == "setup": manager.setup(args.payload, selected, args.setup)
            elif args.action == "update": manager.update(args.payload, selected, args.setup,args.live_autocad)
            elif args.action == "diagnose": manager.diagnose(selected, args.active)
            elif args.action == "activate": manager.activate(selected)
            else: getattr(manager, args.action)()
    except Exception as e:
        code, message = friendly_error(e)
        emit(message, error=True, outcome="cancelled" if code == 'CANCELLED' else "failed", error_code=code, details=str(e))
        return 1
    return 0

if __name__ == "__main__": sys.exit(main())
