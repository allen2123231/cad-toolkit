import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
from ai_clients import locations, synchronize
from common import atomic_json, read_json
from manager import Manager


class ClientRegistrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch("pathlib.Path.home", return_value=self.root))
        self.enterContext(patch.dict(os.environ, {"T3CODE_HOME": str(self.root / ".t3"),
                                                 "CODEX_HOME": str(self.root / ".codex")}))
        self.state = {}
        self.definition = {"autocad": {"command": "python.exe", "args": ["relay.py"], "env": {"A": "1"}}}
        self.name = "cad-toolkit-autocad"

    def test_pending_activation_repair_and_removal(self):
        clients = {"t3-dev", "antigravity"}
        original = {"mcpServers": {"other": {"command": "keep"}}, "other": True}
        for client in clients:
            atomic_json(locations()[client], original)
        synchronize(self.state, clients, self.definition, set())
        dev = locations()["t3-dev"]
        ag = locations()["antigravity"]
        self.assertFalse(locations()["t3"].exists())
        self.assertFalse(read_json(dev)["mcpServers"][self.name]["enabled"])
        self.assertTrue(read_json(ag)["mcpServers"][self.name]["disabled"])
        for _ in range(2):
            synchronize(self.state, clients, self.definition, {"autocad"})
        self.assertTrue(read_json(dev)["mcpServers"][self.name]["enabled"])
        self.assertFalse(read_json(ag)["mcpServers"][self.name]["disabled"])
        synchronize(self.state, {"t3-dev"}, self.definition, {"autocad"})
        self.assertEqual(read_json(ag), original)
        synchronize(self.state, set(), {}, set())
        self.assertEqual(read_json(dev), original)

    def test_foreign_settings_and_invalid_json_are_preserved(self):
        for data in ["{", "[]", '{"mcpServers":{"cad-toolkit-autocad":{"command":"custom"}}}']:
            path = locations()["t3"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data)
            with self.assertRaises(ValueError):
                synchronize(self.state, {"antigravity", "t3"}, self.definition, set())
            self.assertFalse(locations()["antigravity"].exists())
            self.assertEqual(path.read_text(), data)

    def test_install_without_codex_and_preserve_changed_entry_on_removal(self):
        manager = Manager(self.root / "toolkit")
        manager.select_clients("t3")
        target = self.root / "version"
        atomic_json(target / "ready.json", {"version": "0.7.2"})
        manager.state["active"] = {"autocad": str(target)}
        with patch("manager.plugin_files") as generate:
            generate.side_effect = lambda dest, *args, **kw: atomic_json(
                dest / ".mcp.json", {"mcpServers": self.definition})
            manager.configure_plugin()
        self.assertFalse(manager.config.path.exists())
        self.assertEqual(Manager(manager.root).clients, {"t3"})
        path = locations()["t3"]
        data = read_json(path)
        data["mcpServers"][self.name]["command"] = "user-edited"
        atomic_json(path, data)
        synchronize(manager.state, set(), {}, set())
        self.assertEqual(read_json(path), data)

    def test_inline_toggle_all_clients_including_empty_selection(self):
        manager = Manager(self.root / "toolkit")
        target = self.root / "version"
        atomic_json(target / "ready.json", {"version": "0.7.2"})
        manager.state.update(active={"autocad": str(target), "rhino": str(target)},
                             plugin_registered=True, ai_clients=["codex"])
        manager.config.set_policy({"autocad"}, manager.state["originals"])
        all_clients = {"codex", "antigravity", "t3", "t3-dev"}
        with patch("manager.plugin_files") as generate, patch("manager.find_codex") as cli:
            generate.side_effect = lambda dest, *args, **kw: atomic_json(
                dest / ".mcp.json", {"mcpServers": self.definition})
            for selected in (all_clients, {"antigravity", "t3-dev"}, set(), {"codex"}, all_clients):
                manager.select_clients(",".join(sorted(selected)))
                manager.configure_plugin()
                manager = Manager(manager.root)
                self.assertEqual(manager.clients, selected)
                policy = manager.config.load()["plugins"]["cad-toolkit@cad-toolkit-local"]
                self.assertEqual(policy["enabled"], "codex" in selected)
                self.assertEqual(policy["mcp_servers"]["autocad"]["enabled"], "codex" in selected)
                self.assertFalse(policy["mcp_servers"]["rhino"]["enabled"])
                for client, path in locations().items():
                    self.assertEqual(self.name in read_json(path)["mcpServers"], client in selected)
            cli.assert_not_called()
