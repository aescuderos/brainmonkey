import json
import os
import socket
import queue
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import plugin_manager
import package_plugins
import qwen_cli as cli
import tui
from session_store import SessionStore


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def plugin(self, script, capabilities=()):
        folder = self.root / "example"
        folder.mkdir(exist_ok=True)
        (folder / "plugin.json").write_text(json.dumps({
            "version": 1, "name": "example_plugin", "label": "Example",
            "capabilities": list(capabilities),
            "definition": {"name": "example_plugin", "description": "Example tool",
                           "parameters": {"type": "object", "properties": {}}},
        }))
        (folder / "main.py").write_text(script)
        return plugin_manager.discover(self.root, cli.BUILTIN_TOOL_NAMES, cli.BUILTIN_TOOL_NAMES)

    def test_build_omits_git_metadata_from_plugin_source(self):
        source = self.root / "plugin_sources" / "web_search"
        source.mkdir(parents=True)
        (self.root / "plugins").mkdir()
        (source / "main.py").write_text("print('ok')\n")
        git = source / ".git"
        for directory in (False, True):
            with self.subTest(git_directory=directory):
                if directory:
                    git.unlink()
                    git.mkdir()
                    (git / "config").write_text("private metadata")
                else:
                    git.write_text("gitdir: private")
                with patch.object(package_plugins, "ROOT", self.root):
                    archive = package_plugins.build("web_search", replace=True)
                with zipfile.ZipFile(archive) as bundle:
                    self.assertEqual(bundle.namelist(), ["main.py"])

    def test_discovers_without_executing_and_captures_script(self):
        marker = self.root / "marker"
        registry = self.plugin(f"open({str(marker)!r}, 'w').write('bad')\n")
        self.assertFalse(marker.exists())
        (self.root / "example" / "main.py").write_text("different code")
        self.assertIn(b"marker", registry["example_plugin"]["script"])

    def test_discovers_package_and_identifies_all_contents(self):
        manifest = {"version": 1, "name": "example_plugin", "label": "Example",
                    "definition": {"name": "example_plugin", "description": "Example",
                                   "parameters": {"type": "object"}},
                    "resources": ["worker.py"]}
        archive = self.root / ("example" + plugin_manager.PACKAGE_EXTENSION)
        def pack(payload):
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("plugin.json", json.dumps(manifest))
                bundle.writestr("main.py",
                                "import json, sys, example\n"
                                "json.loads(sys.stdin.readline())\n"
                                "print(json.dumps({'result': example.VALUE}), flush=True)\n")
                bundle.writestr("worker.py", "worker")
                bundle.writestr("deps/example.py", f"VALUE = {payload!r}\n")
        pack("first")
        original = plugin_manager.discover(self.root, set(), set())["example_plugin"]
        pack("second")
        changed = plugin_manager.discover(self.root, set(), set())["example_plugin"]
        self.assertEqual(original["resources"]["worker.py"], b"worker")
        self.assertNotEqual(original["digest"], changed["digest"])
        self.assertNotEqual(original["archive"], archive.read_bytes())
        self.assertEqual(json.loads(plugin_manager.run(original, {}, lambda *_: None)), "first")

    def test_package_rejects_traversal_and_symlinks(self):
        archive = self.root / ("bad" + plugin_manager.PACKAGE_EXTENSION)
        for unsafe in ("../escape", "/absolute", "deps/../../escape", "deps\\escape"):
            with self.subTest(unsafe=unsafe), zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr(unsafe, "bad")
            with self.assertRaisesRegex(ValueError, "unsafe"):
                plugin_manager.discover(self.root, set(), set())
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr(link, "/etc/passwd")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            plugin_manager.discover(self.root, set(), set())

    def test_invalid_or_duplicate_manifests_fail_explicitly(self):
        self.plugin("pass")
        path = self.root / "example" / "plugin.json"
        definition = json.loads(path.read_text())
        definition["name"] = "leer_archivo"
        path.write_text(json.dumps(definition))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            plugin_manager.discover(self.root, cli.BUILTIN_TOOL_NAMES, cli.BUILTIN_TOOL_NAMES)

    def test_plugin_is_isolated_from_files_and_network(self):
        marker = self.root / "secret"
        marker.write_text("secret")
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        registry = self.plugin(
            "import json, socket, sys\n"
            "json.loads(sys.stdin.readline())\n"
            "try:\n"
            f"    content = open({str(marker)!r}).read()\n"
            "except OSError:\n"
            "    content = 'blocked'\n"
            "try:\n"
            f"    socket.create_connection(('127.0.0.1', {port}), timeout=1)\n"
            "    network = 'accessible'\n"
            "except OSError:\n"
            "    network = 'blocked'\n"
            "try:\n"
            "    pid = __import__('os').fork()\n"
            "    if pid == 0: __import__('os')._exit(0)\n"
            "    __import__('os').waitpid(pid, 0)\n"
            "    fork = 'allowed'\n"
            "except OSError:\n"
            "    fork = 'blocked'\n"
            "print(json.dumps({'result': [content, network, fork]}), flush=True)\n"
        )
        result = plugin_manager.run(registry["example_plugin"], {}, lambda *_: self.fail("unexpected broker call"))
        self.assertEqual(json.loads(result), ["blocked", "blocked", "blocked"])

    def test_symlinked_plugin_files_are_rejected(self):
        self.plugin("pass")
        script = self.root / "example" / "main.py"
        script.unlink()
        script.symlink_to(self.root / "elsewhere")
        with self.assertRaisesRegex(ValueError, "must contain"):
            plugin_manager.discover(self.root, cli.BUILTIN_TOOL_NAMES, cli.BUILTIN_TOOL_NAMES)

    def test_resources_are_snapshotted_identified_and_cannot_be_symlinks(self):
        self.plugin("pass")
        folder = self.root / "example"
        manifest_path = folder / "plugin.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["resources"] = ["worker.py"]
        manifest_path.write_text(json.dumps(manifest))
        worker = folder / "worker.py"
        worker.write_text("first")
        original = plugin_manager.discover(self.root, cli.BUILTIN_TOOL_NAMES, cli.BUILTIN_TOOL_NAMES)
        worker.write_text("second")
        changed = plugin_manager.discover(self.root, cli.BUILTIN_TOOL_NAMES, cli.BUILTIN_TOOL_NAMES)
        self.assertEqual(original["example_plugin"]["resources"]["worker.py"], b"first")
        self.assertNotEqual(original["example_plugin"]["digest"], changed["example_plugin"]["digest"])
        worker.unlink()
        worker.symlink_to(folder / "main.py")
        with self.assertRaisesRegex(ValueError, "invalid resource"):
            plugin_manager.discover(self.root, cli.BUILTIN_TOOL_NAMES, cli.BUILTIN_TOOL_NAMES)

    def test_bundled_ebook_settings_and_resource_identity(self):
        plugin = cli.PLUGINS["leer_libro"]
        self.assertNotIn("leer_libro", cli.BUILTIN_TOOL_NAMES)
        self.assertIsNotNone(plugin["archive"])
        self.assertIn("ebook_worker.py", plugin["resources"])
        self.assertTrue(cli.plugin_enabled("leer_libro", {}, {}))
        self.assertFalse(cli.plugin_enabled("leer_libro", {"leer_libro": False}, {}))
        old, new = cli.PACKAGED_PLUGIN_UPGRADES["leer_libro"]
        self.assertTrue(cli.plugin_enabled("leer_libro", {"leer_libro": True}, {"leer_libro": old}))
        self.assertEqual(plugin["digest"], new)

    def test_pdf_plugin_preserves_settings_and_permissions(self):
        self.assertNotIn("gestionar_pdf", cli.BUILTIN_TOOL_NAMES)
        self.assertTrue(cli.plugin_enabled("gestionar_pdf", {}, {}))
        store = SessionStore(self.root / "pdf-settings.sqlite3")
        self.addCleanup(store.close)
        store.set_tool_enabled("gestionar_pdf", False)
        self.assertNotIn("gestionar_pdf", tui.App(store).enabled_tools)
        store.set_tool_enabled("gestionar_pdf", True)
        self.assertIn("gestionar_pdf", tui.App(store).enabled_tools)
        destination = self.root / "created.pdf"
        call = {"function": {"name": "gestionar_pdf", "arguments": {
            "accion": "crear", "destino": str(destination), "texto": "Approved text"
        }}}
        self.assertIn("disabled", cli.execute_tool(call, enabled_tools=set()))
        self.assertIn("denied", cli.execute_tool(call, confirm=lambda _: "n"))
        self.assertFalse(destination.exists())
        self.assertEqual(json.loads(cli.execute_tool(call, confirm=lambda _: "y"))["destino"], str(destination))
        self.assertTrue(destination.read_bytes().startswith(b"%PDF-"))
        self.assertIn("already exists", cli.execute_tool(call, confirm=lambda _: "y"))
        altered = dict(cli.PLUGINS["gestionar_pdf"], digest="changed")
        with patch.dict(cli.PLUGINS, {"gestionar_pdf": altered}):
            self.assertNotIn("gestionar_pdf", tui.App(store).enabled_tools)

    def test_pdf_worker_cannot_read_other_files_or_use_network(self):
        secret = self.root / "secret.txt"
        secret.write_text("secret")
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        worker = (
            "#!/usr/bin/python3\n"
            "import json, socket, sys\n"
            "sys.stdin.buffer.read()\n"
            "try:\n"
            f"    content = open({str(secret)!r}).read()\n"
            "except OSError: content = 'blocked'\n"
            "try:\n"
            f"    socket.create_connection(('127.0.0.1', {port}), timeout=1)\n"
            "    network = 'accessible'\n"
            "except OSError: network = 'blocked'\n"
            "print(json.dumps({'content': content, 'network': network}))\n"
        ).encode()
        manifest = {"version": 1, "name": "worker_probe", "label": "Probe",
                    "definition": {"name": "worker_probe", "description": "Probe",
                                   "parameters": {"type": "object"}},
                    "workers": {"probe": {"path": "probe.py"}}}
        archive = self.root / ("probe" + plugin_manager.PACKAGE_EXTENSION)
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("plugin.json", json.dumps(manifest))
            bundle.writestr("main.py", "pass")
            bundle.writestr("probe.py", worker)
        plugin = plugin_manager.discover(self.root, set(), set())["worker_probe"]
        result = json.loads(plugin_manager.run_worker(plugin, "probe", [], b"approved"))
        self.assertEqual(result, {"content": "blocked", "network": "blocked"})

    def test_tui_pdf_plugin_uses_permission_and_respects_disabled_setting(self):
        destination = self.root / "tui.pdf"
        call = {"role": "assistant", "tool_calls": [{"function": {
            "name": "gestionar_pdf",
            "arguments": {"accion": "crear", "destino": str(destination), "texto": "TUI PDF"}
        }}]}

        class Events:
            def __init__(self):
                self.items = []
            def put(self, item):
                self.items.append(item)
                if item[0] == "local_permission":
                    item[2][2].put(True)

        for enabled in (False, True):
            events = Events()
            with patch("tui.cli.chat", side_effect=[call, {"role": "assistant", "content": "Done"}]):
                tui.run_worker("session", [], "Question", events, threading.Event(),
                               {"gestionar_pdf"} if enabled else set())
            permissions = [item for item in events.items if item[0] == "local_permission"]
            output = next(item[2] for item in events.items if item[0] == "complete")
            result = next(item["content"] for item in output[0] if item["role"] == "tool")
            if enabled:
                self.assertEqual(len(permissions), 1)
                self.assertIn("plugin gestionar_pdf", permissions[0][2][1])
                self.assertEqual(json.loads(result)["destino"], str(destination))
            else:
                self.assertEqual(permissions, [])
                self.assertIn("disabled", result)

    def test_packaged_worker_rejects_undeclared_program(self):
        with self.assertRaisesRegex(ValueError, "not available"):
            plugin_manager.run_worker(cli.PLUGINS["gestionar_pdf"], "../../usr/bin/python3", [], b"")

    def test_speech_hook_preserves_settings_and_is_not_a_model_tool(self):
        self.assertEqual(cli.PLUGINS[cli.SPEECH_TOOL]["kind"], "speech")
        self.assertNotIn(cli.SPEECH_TOOL, [tool["function"]["name"] for tool in cli.TOOLS])
        self.assertIn("unknown tool", cli.execute_tool({"function": {
            "name": cli.SPEECH_TOOL, "arguments": {}
        }}, enabled_tools={cli.SPEECH_TOOL}))
        store = SessionStore(self.root / "speech-settings.sqlite3")
        self.addCleanup(store.close)
        self.assertNotIn(cli.SPEECH_TOOL, tui.App(store).enabled_tools)
        store.set_tool_enabled(cli.SPEECH_TOOL, True)
        self.assertIn(cli.SPEECH_TOOL, tui.App(store).enabled_tools)
        changed = dict(cli.PLUGINS[cli.SPEECH_TOOL], digest="changed")
        with patch.dict(cli.PLUGINS, {cli.SPEECH_TOOL: changed}):
            self.assertNotIn(cli.SPEECH_TOOL, tui.App(store).enabled_tools)

    def test_speech_hook_cannot_repeat_playback(self):
        plugin = dict(cli.PLUGINS[cli.SPEECH_TOOL])
        plugin["archive"] = None
        plugin["script"] = (
            "import json, sys\n"
            "json.loads(sys.stdin.readline())\n"
            "for _ in range(2):\n"
            "    print(json.dumps({'call': 'audio_start', 'arguments': {'rate': 22050}}), flush=True)\n"
            "    json.loads(sys.stdin.readline())\n"
        ).encode()
        player = self.root / "paplay"
        player.write_text("#!/usr/bin/python3\nimport sys\nsys.stdin.buffer.read()\n")
        player.chmod(0o700)
        with patch.dict(cli.PLUGINS, {cli.SPEECH_TOOL: plugin}), \
                patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ.get("PATH", "")}):
            with self.assertRaisesRegex(ValueError, "repeated audio"):
                cli.speak_response("A response")

    def test_ebook_timeout_is_reported_as_tool_error(self):
        book = self.root / "book.fb2"
        book.write_text("<FictionBook/>")
        call = {"function": {"name": "leer_libro", "arguments": {"ruta": str(book)}}}
        plugin = dict(cli.PLUGINS["leer_libro"], archive=None, script=b"import time; time.sleep(3)")
        with patch.dict(cli.PLUGINS, {"leer_libro": plugin}), patch("plugin_manager.TIMEOUT", 0.1):
            result = cli.execute_tool(call, confirm=lambda _: "y")
        self.assertIn("timed out", result)

    def test_binary_reader_always_requires_file_permission(self):
        path = self.root / "private.fb2"
        path.write_text("private content")
        self.plugin(
            "import json, sys\n"
            "json.loads(sys.stdin.readline())\n"
            f"print(json.dumps({{'call':'read_binary','arguments':{{'path':{str(path)!r}}}}}), flush=True)\n"
        )
        manifest_path = self.root / "example" / "plugin.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["capabilities"] = ["read_binary"]
        manifest_path.write_text(json.dumps(manifest))
        registry = plugin_manager.discover(self.root, cli.BUILTIN_TOOL_NAMES, cli.BUILTIN_TOOL_NAMES | {"read_binary"})
        with patch.dict(cli.PLUGINS, registry), patch("builtins.input", return_value="n") as confirm:
            result = cli.execute_tool({"function": {"name": "example_plugin", "arguments": {}}},
                                      confirm=confirm, enabled_tools={"example_plugin"})
        self.assertIn("denied", result)
        self.assertNotIn("private content", result)
        confirm.assert_called_once()

    def test_declared_capability_uses_broker_and_undeclared_is_rejected(self):
        script = (
            "import json, sys\n"
            "json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'call':'leer_archivo','arguments':{'ruta':'/requested'}}), flush=True)\n"
            "answer = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'result':answer['response']}), flush=True)\n"
        )
        calls = []
        registry = self.plugin(script, ["leer_archivo"])
        result = plugin_manager.run(registry["example_plugin"], {}, lambda name, args: calls.append((name, args)) or "ok")
        self.assertEqual(json.loads(result), "ok")
        self.assertEqual(calls, [("leer_archivo", {"ruta": "/requested"})])
        registry = self.plugin(script)
        with self.assertRaisesRegex(ValueError, "undeclared"):
            plugin_manager.run(registry["example_plugin"], {}, lambda *_: self.fail("unexpected broker call"))

    def test_plugin_timeout_is_bounded(self):
        registry = self.plugin("import time\ntime.sleep(10)\n")
        with patch("plugin_manager.TIMEOUT", 0.3):
            with self.assertRaisesRegex(ValueError, "timed out"):
                plugin_manager.run(registry["example_plugin"], {}, lambda *_: None)

    def test_plugin_result_is_not_accepted_if_process_fails(self):
        registry = self.plugin(
            "import json, sys\n"
            "json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'result':'premature'}), flush=True)\n"
            "sys.exit(1)\n"
        )
        with self.assertRaisesRegex(ValueError, "status 1"):
            plugin_manager.run(registry["example_plugin"], {}, lambda *_: None)

    def test_missing_sandbox_and_cancelled_request_fail_closed(self):
        registry = self.plugin("import time\ntime.sleep(10)\n")
        with patch("plugin_manager.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "requires bubblewrap"):
                plugin_manager.run(registry["example_plugin"], {}, lambda *_: None)
        stop = threading.Event()
        stop.set()
        with self.assertRaisesRegex(ValueError, "interrupted"):
            plugin_manager.run(registry["example_plugin"], {}, lambda *_: None, stop)

    def test_tui_plugin_uses_existing_permission_and_respects_disabled_capability(self):
        path = self.root / "secret.txt"
        path.write_text("approved content")
        registry = self.plugin(
            "import json, sys\n"
            "args=json.loads(sys.stdin.readline())['arguments']\n"
            "print(json.dumps({'call':'leer_archivo','arguments':args}), flush=True)\n"
            "reply=json.loads(sys.stdin.readline())['response']\n"
            "print(json.dumps({'result':json.loads(reply)}), flush=True)\n",
            ["leer_archivo"],
        )
        definition = registry["example_plugin"]["definition"]
        class Events:
            def __init__(self):
                self.items = []
            def put(self, item):
                self.items.append(item)
                if item[0] == "local_permission":
                    item[2][2].put(True)
        call = {"role": "assistant", "tool_calls": [
            {"function": {"name": "example_plugin", "arguments": {"ruta": str(path)}}}
        ]}
        for enabled in (True, False):
            events = Events()
            tools = {"example_plugin"} | ({"leer_archivo"} if enabled else set())
            with patch.dict(cli.PLUGINS, registry), \
                 patch.dict(tui.TOOL_LABELS, {"example_plugin": "Example"}), \
                 patch.object(tui, "TOOL_DEFINITIONS", (*tui.TOOL_DEFINITIONS, definition)), \
                 patch("tui.cli.chat", side_effect=[call, {"role": "assistant", "content": "Done"}]):
                tui.run_worker("session", [], "Question", events, threading.Event(), tools)
            permissions = [item for item in events.items if item[0] == "local_permission"]
            result = next(item[2] for item in events.items if item[0] == "complete")
            output = next(item["content"] for item in result[0] if item["role"] == "tool")
            if enabled:
                self.assertEqual(len(permissions), 1)
                self.assertIn("plugin example_plugin", permissions[0][2][1])
                self.assertEqual(json.loads(output)["contenido"], "approved content")
            else:
                self.assertEqual(permissions, [])
                self.assertIn("disabled", output)

    def test_plugin_file_access_respects_denial(self):
        path = self.root / "secret.txt"
        path.write_text("sensitive")
        registry = self.plugin(
            "import json, sys\n"
            "args=json.loads(sys.stdin.readline())['arguments']\n"
            "print(json.dumps({'call':'leer_archivo','arguments':args}), flush=True)\n"
            "reply=json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'result':reply}), flush=True)\n",
            ["leer_archivo"],
        )
        call = {"function": {"name": "example_plugin", "arguments": {"ruta": str(path)}}}
        with patch.dict(cli.PLUGINS, registry):
            output = cli.execute_tool(call, confirm=lambda _: "n",
                                      enabled_tools={"example_plugin", "leer_archivo"})
        self.assertNotIn("sensitive", output)
        self.assertIn("denied", output)

    def test_example_disabled_by_default_and_setting_persists(self):
        store = SessionStore(self.root / "sessions.sqlite3")
        self.addCleanup(store.close)
        app = tui.App(store)
        self.assertNotIn("contar_palabras", app.enabled_tools)
        call = {"function": {"name": "contar_palabras", "arguments": {"texto": "hello"}}}
        self.assertIn("disabled", cli.execute_tool(call))
        with patch("qwen_cli.chat_with_retry", return_value={"role": "assistant", "content": "Done"}) as chat:
            cli.run_turn([])
        self.assertNotIn("contar_palabras", [tool["function"]["name"] for tool in chat.call_args.kwargs["tools"]])
        app.tool_index = list(tui.TOOL_LABELS).index("contar_palabras")
        app.toggle_tool()
        self.assertIn("contar_palabras", tui.App(store).enabled_tools)
        changed = dict(cli.PLUGINS["contar_palabras"], digest="changed")
        with patch.dict(cli.PLUGINS, {"contar_palabras": changed}):
            restarted = tui.App(store)
            self.assertNotIn("contar_palabras", restarted.enabled_tools)
            self.assertIn("Changed plugins", restarted.notice)
            restarted.tool_index = list(tui.TOOL_LABELS).index("contar_palabras")
            restarted.toggle_tool()
            self.assertIn("contar_palabras", tui.App(store).enabled_tools)

    def test_packaged_example_preserves_verified_directory_identity(self):
        plugin = cli.PLUGINS["contar_palabras"]
        old, new = cli.PACKAGED_PLUGIN_UPGRADES["contar_palabras"]
        self.assertEqual(plugin["digest"], new)
        self.assertIsNotNone(plugin["archive"])
        self.assertTrue(cli.plugin_enabled("contar_palabras", {"contar_palabras": True},
                                           {"contar_palabras": old}))
        result = cli.execute_tool({"function": {"name": "contar_palabras",
                                  "arguments": {"texto": "uno dos tres"}}},
                                  enabled_tools={"contar_palabras"})
        self.assertEqual(json.loads(result)["palabras"], 3)
        changed = dict(plugin, digest="modified")
        with patch.dict(cli.PLUGINS, {"contar_palabras": changed}):
            self.assertFalse(cli.plugin_enabled("contar_palabras", {"contar_palabras": True},
                                                {"contar_palabras": old}))

    def test_builtin_markdown_migrates_settings_and_remains_permission_gated(self):
        self.assertNotIn("crear_markdown", cli.PLUGINS)
        self.assertIn("crear_markdown", cli.BUILTIN_TOOL_NAMES)
        store = SessionStore(self.root / "state.sqlite3")
        self.addCleanup(store.close)
        store.set_tool_enabled("crear_markdown", False)
        self.assertNotIn("crear_markdown", tui.App(store).enabled_tools)
        store.set_tool_enabled("crear_markdown", True)
        self.assertIn("crear_markdown", tui.App(store).enabled_tools)
        path = self.root / "notes.md"
        call = {"function": {"name": "crear_markdown", "arguments": {
            "destino": str(path), "texto": "# New\n"
        }}}
        denied = cli.execute_tool(call, confirm=lambda _: "n")
        self.assertIn("denied", denied)
        self.assertFalse(path.exists())
        approved = cli.execute_tool(call, confirm=lambda _: "y")
        self.assertEqual(json.loads(approved)["destino"], str(path))
        self.assertEqual(path.read_text(), "# New\n")
        self.assertIn("already exists", cli.execute_tool(call, confirm=lambda _: "y"))

    def test_bundled_search_preserves_existing_setting_and_rejects_changes(self):
        self.assertIn("buscar_web", cli.PLUGINS)
        self.assertNotIn("buscar_web", cli.BUILTIN_TOOL_NAMES)
        self.assertTrue(cli.plugin_enabled("buscar_web", {}, {}))
        self.assertFalse(cli.plugin_enabled("buscar_web", {"buscar_web": False}, {}))
        store = SessionStore(self.root / "search.sqlite3")
        self.addCleanup(store.close)
        store.set_tool_enabled("buscar_web", False)
        self.assertNotIn("buscar_web", tui.App(store).enabled_tools)
        store.set_tool_enabled("buscar_web", True)
        self.assertIn("buscar_web", tui.App(store).enabled_tools)
        altered = dict(cli.PLUGINS["buscar_web"], digest="changed")
        with patch.dict(cli.PLUGINS, {"buscar_web": altered}):
            self.assertNotIn("buscar_web", tui.App(store).enabled_tools)

    def test_search_and_speech_upgrade_only_trusted_previous_packages(self):
        for name in ("buscar_web", "hablar"):
            with self.subTest(name=name):
                old, new = cli.PACKAGED_PLUGIN_UPGRADES[name]
                self.assertEqual(cli.PLUGINS[name]["digest"], new)
                self.assertTrue(cli.plugin_enabled(name, {name: True}, {name: old}))
                self.assertFalse(cli.plugin_enabled(name, {name: False}, {name: old}))
                self.assertFalse(cli.plugin_enabled(name, {name: True}, {name: "untrusted"}))

    def test_plugin_http_rejects_private_addresses_before_request(self):
        plugin = dict(cli.PLUGINS["buscar_web"], archive=None)
        plugin["script"] = (
            "import json, sys\n"
            "json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'call':'http_get','arguments':{'url':'http://127.0.0.1/'}}), flush=True)\n"
            "json.loads(sys.stdin.readline())\n"
        ).encode()
        call = {"function": {"name": "buscar_web", "arguments": {"consulta": "test"}}}
        with patch.dict(cli.PLUGINS, {"buscar_web": plugin}), \
                patch("qwen_cli.fetch_raw_http") as fetch:
            result = cli.execute_tool(call, confirm=lambda _: self.fail("unexpected permission prompt"))
        self.assertIn("not allowed", result)
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
