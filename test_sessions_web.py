import email.message
import json
import os
import queue
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import qwen_cli as cli
import tui
import web_reader
from session_store import SessionStore
from test_helpers import search_response


def headers(content_type="text/html", location=None):
    result = email.message.Message()
    result["Content-Type"] = content_type
    if location:
        result["Location"] = location
    return result


class PageTests(unittest.TestCase):
    @patch("web_reader.socket.create_connection")
    @patch("web_reader.http.client.HTTPConnection")
    @patch("web_reader.public_addresses", return_value=["8.8.8.8"])
    def test_http_403_preserves_status_and_host(self, addresses, connection, socket):
        connection.return_value.getresponse.return_value = Mock(status=403, headers=headers())
        parsed, host, port = web_reader.parse_public_url("http://example.org/")
        with self.assertRaises(web_reader.HttpStatusError) as error:
            web_reader.request_page(parsed, host, port)
        self.assertEqual((error.exception.status, error.exception.host), (403, "example.org"))

    @patch("web_reader.request_page")
    def test_incomplete_search_response_is_not_parsed_as_complete(self, request_page):
        with patch.object(web_reader, "MAX_BYTES", 10):
            request_page.return_value = (200, headers(), b"x" * 11)
            with self.assertRaisesRegex(ValueError, "HTTP response exceeds"):
                cli.fetch_raw_http("https://example.org/")

    @patch("web_reader.socket.create_connection")
    @patch("web_reader.http.client.HTTPConnection")
    @patch("web_reader.public_addresses", return_value=["8.8.8.8"])
    def test_large_declared_content_length_is_read_with_bounded_size(self, addresses, connection, socket):
        response = Mock(status=200, headers=headers("text/plain"))
        response.headers["Content-Length"] = "90000000"
        response.read.return_value = b"contenido"
        connection.return_value.getresponse.return_value = response
        parsed, host, port = web_reader.parse_public_url("http://example.org/")
        _, _, body = web_reader.request_page(parsed, host, port)
        self.assertEqual(body, b"contenido")
        response.read.assert_called_once_with(web_reader.MAX_BYTES + 1)

    @patch("web_reader.request_page")
    def test_byte_and_text_limits_are_reported(self, request_page):
        with patch.object(web_reader, "MAX_BYTES", 10), patch.object(web_reader, "MAX_TEXT", 5):
            request_page.return_value = (200, headers("text/plain"), b"0123456789X")
            result = web_reader.read_page("https://example.org/", lambda *_: True)
            self.assertEqual(result["content"], "01234")
            self.assertTrue(result["truncated"])
            self.assertTrue(result["byte_limit_reached"])
            request_page.return_value = (200, headers("text/plain"), b"0123456789")
            result = web_reader.read_page("https://example.org/", lambda *_: True)
            self.assertTrue(result["truncated"])
            self.assertFalse(result["byte_limit_reached"])
            request_page.return_value = (200, headers(), b"<script>xyz")
            with self.assertRaisesRegex(ValueError, "within the read limit"):
                web_reader.read_page("https://example.org/", lambda *_: True)

    def test_rejects_nonpublic_or_unsafe_urls(self):
        for url in (
            "http://127.0.0.1/", "http://[::1]/", "http://localhost/",
            "http://example.local/", "file:///etc/passwd",
            "https://user:pass@example.org/", "http://example.org:8080/",
            "https://example.org/\r\nbad",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                web_reader.parse_public_url(url)

    @patch("web_reader.socket.getaddrinfo")
    def test_rejects_dns_answers_containing_private_addresses(self, resolver):
        resolver.return_value = [
            (2, 1, 6, "", ("8.8.8.8", 443)),
            (2, 1, 6, "", ("127.0.0.1", 443)),
        ]
        with self.assertRaisesRegex(ValueError, "private"):
            web_reader.public_addresses("example.org", 443)

    @patch("web_reader.request_page")
    def test_redirect_requires_permission_for_new_domain(self, request_page):
        request_page.side_effect = [
            (302, headers(location="https://other.example/article"), b""),
            (200, headers(), b"<article><h1>Title</h1><p>Useful <b>text</b></p><script>hidden</script></article>"),
        ]
        approved = []
        result = web_reader.read_page(
            "https://first.example/page",
            lambda domain, url: approved.append((domain, url)) or True,
        )
        self.assertEqual([item[0] for item in approved], ["first.example", "other.example"])
        self.assertEqual(result["url"], "https://other.example/article")
        self.assertIn("Useful text", result["content"])
        self.assertNotIn("hidden", result["content"])

    @patch("web_reader.request_page")
    def test_denied_redirect_is_never_fetched(self, request_page):
        request_page.return_value = (302, headers(location="http://other.example/"), b"")
        with self.assertRaises(PermissionError):
            web_reader.read_page("https://first.example/", lambda domain, url: domain == "first.example")
        self.assertEqual(request_page.call_count, 1)

    @patch("web_reader.request_page")
    def test_private_redirect_is_never_fetched_or_approved(self, request_page):
        request_page.return_value = (302, headers(location="http://127.0.0.1/secret"), b"")
        approvals = []
        with self.assertRaises(ValueError):
            web_reader.read_page("https://first.example/", lambda domain, url: approvals.append(domain) or True)
        self.assertEqual(approvals, ["first.example"])
        self.assertEqual(request_page.call_count, 1)

    @patch("web_reader.request_page")
    def test_same_domain_redirect_uses_one_approval(self, request_page):
        request_page.side_effect = [
            (301, headers(location="/new"), b""),
            (200, headers("text/plain"), b"Readable content"),
        ]
        approvals = []
        result = web_reader.read_page("https://example.org/old", lambda host, url: approvals.append(host) or True)
        self.assertEqual(approvals, ["example.org"])
        self.assertEqual(result["content"], "Readable content")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.sqlite3"
        self.store = SessionStore(self.path)
        self.addCleanup(self.store.close)

    def test_existing_session_history_is_recovered_from_transcript(self):
        session = self.store.create_session(cli.SYSTEM)
        session["transcript"] = [
            {"role": "user", "content": "Old question"},
            {"role": "assistant", "content": "Answer"},
        ]
        self.store.save_session(session)
        self.store.db.execute("UPDATE sessions SET input_history=NULL WHERE id=?", (session["id"],))
        self.store.db.commit()
        restored = self.store.load_sessions()[0]
        self.assertEqual(restored["input_history"], ["Old question"])
        restored["input_history"].append("/help")
        self.store.save_session(restored)
        self.assertEqual(self.store.load_sessions()[0]["input_history"], ["Old question", "/help"])

    def test_old_schema_migrates_and_deleting_session_removes_input_history(self):
        path = Path(self.directory.name) / "old.sqlite3"
        with sqlite3.connect(path) as old:
            old.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL, messages TEXT NOT NULL, "
                        "transcript TEXT NOT NULL, thoughts TEXT NOT NULL)")
            old.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?)", (
                "old-id", "Old", "[]",
                json.dumps([{"role": "user", "content": "Previous request"}]), "[]",
            ))
        migrated = SessionStore(path)
        try:
            restored = migrated.load_sessions()[0]
            self.assertEqual(restored["input_history"], ["Previous request"])
            migrated.save_session(restored)
            migrated.delete_session("old-id")
            self.assertEqual(migrated.load_sessions(), [])
            self.assertEqual(migrated.db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        finally:
            migrated.close()

    def test_sessions_and_scoped_permissions_survive_reopening(self):
        first = self.store.create_session(cli.SYSTEM)
        second = self.store.create_session(cli.SYSTEM)
        first["transcript"].append({"role": "user", "content": "Hola"})
        self.store.save_session(first)
        self.store.grant(first["id"], "one.example")
        self.store.grant(first["id"], "all.example", permanent=True)
        other = SessionStore(self.path)
        try:
            self.assertEqual(other.load_sessions()[0]["transcript"][0]["content"], "Hola")
            self.assertTrue(other.has_permission(first["id"], "one.example"))
            self.assertFalse(other.has_permission(second["id"], "one.example"))
            self.assertTrue(other.has_permission(second["id"], "all.example"))
            other.revoke(first["id"], "all.example")
            self.assertFalse(other.has_permission(second["id"], "all.example"))
        finally:
            other.close()
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_session_codes_are_unique_and_persisted(self):
        ids = ["12345678" + "0" * 24, "12345678" + "1" * 24, "87654321" + "0" * 24]
        with patch("session_store.uuid.uuid4", side_effect=[SimpleNamespace(hex=value) for value in ids]):
            first = self.store.create_session(cli.SYSTEM)
            second = self.store.create_session(cli.SYSTEM)
        self.assertEqual(first["title"], "#12345678")
        self.assertEqual(second["title"], "#87654321")
        self.assertEqual([s["title"] for s in self.store.load_sessions()], [first["title"], second["title"]])

    def test_app_switches_sessions_and_keeps_permission_scoped(self):
        app = tui.App(self.store)
        first = app.session["id"]
        app.new_session()
        second = app.session["id"]
        response = queue.Queue()
        app.events.put(("permission", second, ("example.org", "https://example.org", response)))
        app.process_events()
        self.assertTrue(app.decide("2"))
        self.assertTrue(response.get_nowait())
        self.assertTrue(self.store.has_permission(second, "example.org"))
        self.assertFalse(self.store.has_permission(first, "example.org"))
        app.key("\t")
        self.assertEqual(app.view, "sessions")
        app.key(__import__("curses").KEY_UP)
        app.key("\n")
        self.assertEqual(app.session["id"], first)

    def test_interrupted_tool_activity_is_reported_on_restart(self):
        session = self.store.create_session(cli.SYSTEM)
        session["transcript"] = [
            {"role": "user", "content": "Busca"},
            {"role": "activity", "content": "Buscando"},
            {"role": "system", "content": "Permisos: ninguno"},
        ]
        session["in_progress"] = True
        self.store.save_session(session)
        app = tui.App(self.store)
        restored = next(item for item in app.sessions if item["id"] == session["id"])
        self.assertIn("interrupted", restored["transcript"][-1]["content"])

    def test_only_one_terminal_instance_can_modify_sessions(self):
        lock = tui.acquire_lock(self.path)
        try:
            with self.assertRaisesRegex(RuntimeError, "Another BrainMonkey instance"):
                tui.acquire_lock(self.path)
        finally:
            os.close(lock)
        lock = tui.acquire_lock(self.path)
        os.close(lock)

    def test_deleting_missing_session_rolls_back_replacement(self):
        session = self.store.create_session(cli.SYSTEM)
        with self.assertRaisesRegex(ValueError, "not found"):
            self.store.delete_session("missing", replacement_system=cli.SYSTEM)
        self.assertEqual([item["id"] for item in self.store.load_sessions()], [session["id"]])
        with self.assertRaises(ValueError):
            self.store.delete_session("")


class WorkerTests(unittest.TestCase):
    def test_worker_snapshots_speech_setting_for_the_final_response(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                events = queue.Queue()
                tools = {cli.SPEECH_TOOL} if enabled else set()
                with patch("tui.cli.chat", return_value={"role": "assistant", "content": "Done"}) as chat:
                    tui.run_worker("session", [], "Question", events, threading.Event(), tools)
                result = next(item[2] for item in events.queue if item[0] == "complete")
                self.assertEqual(result[-1], enabled)
                self.assertNotIn(cli.SPEECH_TOOL, [tool["function"]["name"] for tool in chat.call_args.kwargs["tools"]])

    def test_main_worker_uses_plural_monkeys_status(self):
        events = queue.Queue()
        with patch("tui.cli.chat", return_value={"role": "assistant", "content": "Done"}):
            tui.run_worker("session", [], "Question", events, threading.Event())
        self.assertIn(("status", "session", "Monkeys are thinking..."), list(events.queue))

    def test_disabled_tools_are_not_advertised_or_executed(self):
        cases = [
            ("buscar_web", {"consulta": "query"}),
            ("leer_pagina", {"url": "https://example.org/"}),
            ("investigar_subtarea", {"tarea": "task"}),
            ("preguntar_usuario", {"pregunta": "Which country?"}),
            ("leer_archivo", {"ruta": "/nonexistent"}),
            ("crear_markdown", {"destino": "/nonexistent.md", "texto": "hello"}),
            ("leer_libro", {"ruta": "/nonexistent.epub"}),
            ("gestionar_pdf", {"accion": "crear", "destino": "/nonexistent.pdf", "texto": "hello"}),
        ]
        for disabled, arguments in cases:
            with self.subTest(disabled=disabled):
                events = queue.Queue()
                calls = [
                    {"role": "assistant", "tool_calls": [
                        {"function": {"name": disabled, "arguments": arguments}}
                    ]},
                    {"role": "assistant", "content": "Done"},
                ]
                with patch("tui.cli.chat", side_effect=calls) as chat, \
                     patch("tui.cli.fetch_raw_http") as search, \
                     patch("tui.web_reader.read_page") as read:
                    enabled = set(tui.TOOL_LABELS) - {disabled}
                    tui.run_worker("session", [], "Question", events, threading.Event(), enabled)
                self.assertNotIn(disabled, [tool["function"]["name"] for tool in chat.call_args_list[0].kwargs["tools"]])
                search.assert_not_called()
                read.assert_not_called()
                items = list(events.queue)
                self.assertFalse(any(item[0] == "permission" for item in items))
                self.assertFalse(any(item[0] == "question" for item in items))
                self.assertFalse(any(item[0] == "local_permission" for item in items))
                complete = next(item[2] for item in items if item[0] == "complete")
                self.assertIn("disabled", next(m["content"] for m in complete[0] if m["role"] == "tool"))

    def test_subagent_asks_user_and_receives_reply_or_skip(self):
        for reply in ("Spain", None):
            with self.subTest(reply=reply):
                class Events:
                    def __init__(self):
                        self.items = []

                    def put(self, event):
                        self.items.append(event)
                        if event[0] == "question":
                            event[2][2].put(reply)

                calls = iter([
                    {"role": "assistant", "tool_calls": [
                        {"function": {"name": "investigar_subtarea", "arguments": {"tarea": "Investiga"}}}
                    ]},
                    {"role": "assistant", "tool_calls": [
                        {"function": {"name": "preguntar_usuario", "arguments": {"pregunta": "Which country?"}}}
                    ]},
                    {"role": "assistant", "content": "Child report"},
                    {"role": "assistant", "content": "Done"},
                ])
                received = []

                def chat(history, **kwargs):
                    if history and history[-1].get("tool_name") == "preguntar_usuario":
                        received.append(history[-1]["content"])
                    return next(calls)

                events = Events()
                with patch("tui.cli.chat", side_effect=chat):
                    tui.run_worker("session", [], "Question", events, threading.Event())
                question = next(item[2] for item in events.items if item[0] == "question")
                self.assertEqual(question[:2], ("Subagent 1", "Which country?"))
                if reply is None:
                    self.assertIn("skipped", received[0])
                else:
                    self.assertEqual(json.loads(received[0])["respuesta"], reply)
                self.assertTrue(any(item[0] == "complete" for item in events.items))

    def test_stop_interrupts_waiting_question(self):
        stop = threading.Event()

        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "question":
                    stop.set()

        events = Events()
        answer = {"role": "assistant", "tool_calls": [
            {"function": {"name": "preguntar_usuario", "arguments": {"pregunta": "Which country?"}}}
        ]}
        with patch("tui.cli.chat", return_value=answer):
            tui.run_worker("session", [], "Question", events, stop)
        self.assertTrue(any(item[0] == "error" and "interrupted" in item[2] for item in events.items))

    def test_questions_are_limited_per_turn(self):
        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "question":
                    event[2][2].put("Reply")

        question = {"role": "assistant", "tool_calls": [
            {"function": {"name": "preguntar_usuario", "arguments": {"pregunta": "Which country?"}}}
        ]}
        events = Events()
        with patch("tui.cli.chat", side_effect=[question] * 4 + [{"role": "assistant", "content": "Done"}]):
            tui.run_worker("session", [], "Question", events, threading.Event())
        self.assertEqual(sum(item[0] == "question" for item in events.items), 3)
        complete = next(item[2] for item in events.items if item[0] == "complete")
        self.assertIn("Question limit", complete[0][-2]["content"])

    def test_search_does_not_read_pages_when_read_tool_is_disabled(self):
        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "permission":
                    event[2][2].put(True)

        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "buscar_web", "arguments": {"consulta": "docs"}}}
            ]},
            {"role": "assistant", "content": "Done"},
        ]
        events = Events()
        with patch("tui.cli.chat", side_effect=calls), \
             patch("tui.cli.fetch_raw_http", return_value=search_response([{"url": "https://example.org/"}])), \
             patch("tui.web_reader.read_page") as read:
            tui.run_worker("session", [], "Question", events, threading.Event(), {"buscar_web"})
        read.assert_not_called()
        result = next(item[2] for item in events.items if item[0] == "complete")
        payload = json.loads(next(m["content"] for m in result[0] if m["role"] == "tool"))
        self.assertEqual(payload["paginas"], [])
        self.assertIn("disabled", payload["errores"][0])

    def test_subagent_cannot_use_disabled_web_tool(self):
        events = queue.Queue()
        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "investigar_subtarea", "arguments": {"tarea": "Research"}}}
            ]},
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "leer_pagina", "arguments": {"url": "https://example.org/"}}}
            ]},
            {"role": "assistant", "content": "No page read"},
            {"role": "assistant", "content": "Done"},
        ]
        with patch("tui.cli.chat", side_effect=calls) as chat, patch("tui.web_reader.read_page") as read:
            tui.run_worker("session", [], "Question", events, threading.Event(),
                           {"buscar_web", "investigar_subtarea"})
        read.assert_not_called()
        self.assertNotIn("leer_pagina", [tool["function"]["name"] for tool in chat.call_args_list[1].kwargs["tools"]])
        self.assertIn("disabled", next(m["content"] for m in chat.call_args_list[2].args[0] if m["role"] == "tool"))
        self.assertFalse(any(item[0] == "permission" for item in events.queue))

    def test_denied_search_does_not_contact_search_or_pages(self):
        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "permission":
                    event[2][2].put(False)

        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "buscar_web", "arguments": {"consulta": "consulta"}}}
            ]},
            {"role": "assistant", "content": "No puedo buscar."},
        ]
        events = Events()
        with patch("tui.cli.chat", side_effect=calls), \
             patch("tui.cli.fetch_raw_http") as search, \
             patch("tui.web_reader.read_page") as read:
            tui.run_worker("session", [], "Busca", events, threading.Event())
        search.assert_not_called()
        read.assert_not_called()
        complete = next(item[2] for item in events.items if item[0] == "complete")
        self.assertIn("denied", next(m["content"] for m in complete[0] if m["role"] == "tool"))

    def test_automatic_search_reads_results_and_returns_failures(self):
        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "permission":
                    event[2][2].put(event[2][0] != "denied.example")

        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "buscar_web", "arguments": {"consulta": "fuentes"}}}
            ]},
            {"role": "assistant", "content": "Respuesta"},
        ]
        results = [{"url": "https://allowed.example/"}, {"url": "https://denied.example/"}]
        visited = []

        def fake_read(url, authorize):
            domain = url.split("/")[2]
            if not authorize(domain, url):
                raise PermissionError("denegado")
            visited.append(url)
            return {"url": url, "content": "Contenido completo", "truncated": False}

        events = Events()
        with patch("tui.cli.chat", side_effect=calls), \
             patch("tui.cli.fetch_raw_http", return_value=search_response(results)), \
             patch("tui.web_reader.read_page", side_effect=fake_read):
            tui.run_worker("session", [], "Busca", events, threading.Event())
        complete = next(item[2] for item in events.items if item[0] == "complete")
        tool = next(m for m in complete[0] if m["role"] == "tool")
        payload = json.loads(tool["content"])
        self.assertEqual(visited, ["https://allowed.example/"])
        self.assertEqual(payload["paginas"][0]["content"], "Contenido completo")
        self.assertIn("denegado", payload["errores"][0])

    def test_403_skips_same_domain_and_tries_later_search_results(self):
        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "permission":
                    event[2][2].put(True)

        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "buscar_web", "arguments": {"consulta": "fuentes"}}}
            ]},
            {"role": "assistant", "content": "Respuesta"},
        ]
        urls = [
            "https://blocked.example/first", "https://blocked.example/second",
            "https://one.example/", "https://two.example/",
        ]
        visited = []

        def fake_read(url, authorize):
            host = url.split("/")[2]
            self.assertTrue(authorize(host, url))
            visited.append(url)
            if host == "blocked.example":
                raise web_reader.HttpStatusError(403, host)
            return {"url": url, "content": "Fuente", "truncated": False}

        events = Events()
        with patch("tui.cli.chat", side_effect=calls), \
             patch("tui.cli.fetch_raw_http", return_value=search_response([{"url": url} for url in urls])), \
             patch("tui.web_reader.read_page", side_effect=fake_read):
            tui.run_worker("session", [], "Busca", events, threading.Event())
        self.assertEqual(visited, [urls[0], urls[2], urls[3]])
        complete = next(item[2] for item in events.items if item[0] == "complete")
        payload = json.loads(next(m["content"] for m in complete[0] if m["role"] == "tool"))
        self.assertEqual([page["url"] for page in payload["paginas"]], urls[2:])
        self.assertIn("not retried", payload["errores"][1])
        self.assertEqual(
            sum(item[0] == "permission" and item[2][0] == "blocked.example" for item in events.items), 1
        )

    def test_subagent_uses_same_authorization_and_cannot_spawn_children(self):
        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "permission":
                    event[2][2].put(True)

        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "investigar_subtarea", "arguments": {"tarea": "Consulta fuente"}}}
            ]},
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "leer_pagina", "arguments": {"url": "https://example.org/"}}}
            ]},
            {"role": "assistant", "content": "Hallazgo https://example.org/"},
            {"role": "assistant", "content": "Informe final"},
        ]
        events = Events()
        def fake_read(url, authorize):
            self.assertTrue(authorize("example.org", url))
            return {"url": url, "content": "Fuente", "truncated": False}

        with patch("tui.cli.chat", side_effect=calls) as chat, \
             patch("tui.web_reader.read_page", side_effect=fake_read):
            tui.run_worker("session", [], "Investiga", events, threading.Event())
        self.assertIn("investigar_subtarea", [tool["function"]["name"] for tool in chat.call_args_list[0].kwargs["tools"]])
        self.assertNotIn("investigar_subtarea", [tool["function"]["name"] for tool in chat.call_args_list[1].kwargs["tools"]])
        permission = next(item for item in events.items if item[0] == "permission")
        self.assertEqual(permission[1], "session")
        self.assertIn("Subagent 1", permission[2][1])
        complete = next(item[2] for item in events.items if item[0] == "complete")
        tool = next(m for m in complete[0] if m["role"] == "tool")
        self.assertIn("Hallazgo", tool["content"])
        self.assertTrue(any("Subagent 1 finished" in item[2] for item in events.items if item[0] == "activity"))

    def test_subagents_and_parent_share_page_budget(self):
        events = queue.Queue()
        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "investigar_subtarea", "arguments": {"tarea": "Lee la fuente"}}}
            ]},
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "leer_pagina", "arguments": {"url": "https://first.example/"}}}
            ]},
            {"role": "assistant", "content": "Fuente consultada"},
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "leer_pagina", "arguments": {"url": "https://second.example/"}}}
            ]},
            {"role": "assistant", "content": "Respuesta limitada"},
        ]
        with patch("tui.cli.chat", side_effect=calls), \
             patch("tui.MAX_PAGES_PER_TURN", 1), \
             patch("tui.web_reader.read_page", return_value={"url": "https://first.example/", "content": "texto"}) as read:
            tui.run_worker("session", [], "Investiga", events, threading.Event())
        items = list(events.queue)
        complete = next(item[2] for item in items if item[0] == "complete")
        errors = [m["content"] for m in complete[0] if m["role"] == "tool"]
        self.assertIn("Page limit", errors[-1])
        read.assert_called_once()

    def test_model_can_search_then_read_page_with_separate_permissions(self):
        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "permission":
                    event[2][2].put(True)

        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "buscar_web", "arguments": {"consulta": "docs"}}}
            ]},
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "leer_pagina", "arguments": {"url": "https://example.org/"}}}
            ]},
            {"role": "assistant", "content": "Resumen", "thinking": "He revisado la página."},
        ]
        events = Events()

        def fake_read(url, authorize):
            self.assertTrue(authorize("example.org", url))
            return {"url": url, "content": "Contenido leído", "truncated": False}

        with patch("tui.cli.chat", side_effect=calls), \
             patch("tui.cli.fetch_raw_http", return_value=search_response([{"url": "https://example.org/"}])), \
             patch("tui.web_reader.read_page", side_effect=fake_read):
            tui.run_worker("session", [{"role": "system", "content": "system"}], "Busca", events, threading.Event())
        domains = [item[2][0] for item in events.items if item[0] == "permission"]
        self.assertEqual(domains, ["lite.duckduckgo.com", "example.org"])
        complete = next(item[2] for item in events.items if item[0] == "complete")
        self.assertEqual(complete[1], "Resumen")
        tool_messages = [msg for msg in complete[0] if msg["role"] == "tool"]
        self.assertEqual(json.loads(tool_messages[-1]["content"])["content"], "Contenido leído")

    def test_unexpected_worker_error_is_visible(self):
        events = queue.Queue()
        with patch("tui.cli.chat", side_effect=TypeError("respuesta inválida")):
            tui.run_worker("session", [], "Hola", events, threading.Event())
        self.assertEqual(events.get()[0], "status")
        self.assertIn("TypeError", events.get()[2])


if __name__ == "__main__":
    unittest.main()
