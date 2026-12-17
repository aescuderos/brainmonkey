import copy
import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import context_compaction as compact
import qwen_cli as cli
import tui
from session_store import SessionStore
from test_helpers import search_response


class CompactionTests(unittest.TestCase):
    def test_compacts_old_turns_and_preserves_current_question(self):
        messages = [
            {"role": "system", "content": "Reglas"},
            {"role": "user", "content": "Primera consulta " + "x" * 4500},
            {"role": "assistant", "content": "Respuesta " + "y" * 4500},
            {"role": "user", "content": "Pregunta actual"},
        ]
        original = copy.deepcopy(messages)
        seen = []
        result, removed = compact.compact(messages, lambda previous, part: "Resumen de hechos", lambda n, t: seen.append((n, t)))
        self.assertEqual(messages, original)
        self.assertEqual(removed, original[1:2])
        self.assertEqual(result[-2], original[-2])
        self.assertEqual(result[-1], original[-1])
        self.assertIn("Resumen de hechos", result[1]["content"])
        self.assertGreaterEqual(len(seen), 2)

    def test_compacts_tool_call_and_its_results_together(self):
        messages = [
            {"role": "system", "content": "Reglas"},
            {"role": "user", "content": "Investiga"},
            {"role": "assistant", "tool_calls": [{"function": {"name": "leer_pagina"}}]},
            {"role": "tool", "content": "Contenido de fuente " + "x" * 9500},
        ]
        result, removed = compact.compact(messages, lambda previous, part: "Fuente consultada", lambda *_: None)
        self.assertEqual([item["role"] for item in removed], ["assistant", "tool"])
        self.assertEqual(result[1]["content"], "Investiga")
        self.assertIn("Fuente consultada", result[2]["content"])

    def test_oversized_current_question_and_summary_failure_do_not_mutate_history(self):
        messages = [{"role": "system", "content": "Reglas"}, {"role": "user", "content": "x" * 10000}]
        original = copy.deepcopy(messages)
        with self.assertRaisesRegex(ValueError, "exceed the available context"):
            compact.compact(messages, lambda *_: "", lambda *_: None)
        self.assertEqual(messages, original)
        messages.insert(1, {"role": "assistant", "content": "x" * 9000})
        original = copy.deepcopy(messages)
        with self.assertRaises(ValueError):
            compact.compact(messages, lambda *_: "", lambda *_: None)
        self.assertEqual(messages, original)

    def test_worker_archives_compacted_messages_atomically_with_session(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory) / "sessions.sqlite3")
            self.addCleanup(store.close)
            app = tui.App(store)
            session = app.session
            session["messages"] = [
                {"role": "system", "content": cli.SYSTEM},
                {"role": "user", "content": "Anterior " + "x" * 9000},
                {"role": "assistant", "content": "Respuesta anterior"},
            ]
            events = queue.Queue()

            def chat(messages, tools=None, **kwargs):
                if kwargs.get("think") is False:
                    return {"role": "assistant", "content": "Resumen anterior"}
                return {"role": "assistant", "content": "Nueva respuesta"}

            with patch("tui.cli.chat", side_effect=chat):
                tui.run_worker(session["id"], session["messages"], "Consulta nueva", events, threading.Event())
            app.events = events
            app.process_events()
            archived = store.db.execute("SELECT messages FROM context_archive WHERE session_id=?", (session["id"],)).fetchall()
            self.assertTrue(archived)
            self.assertIn("Anterior", json.loads(archived[0][0])[0]["content"])
            loaded = store.load_sessions()[0]
            self.assertTrue(any("Resumen anterior" in item.get("content", "") for item in loaded["messages"]))
            self.assertEqual(loaded["transcript"][-1]["content"], "Nueva respuesta")

    def test_compaction_retries_generation_limit_without_losing_history(self):
        messages = [
            {"role": "system", "content": "Reglas"},
            {"role": "user", "content": "Anterior " + "x" * 9000},
            {"role": "assistant", "content": "Respuesta anterior"},
        ]
        events = queue.Queue()
        limits = []

        def chat(history, tools=None, **kwargs):
            if kwargs.get("think") is False:
                limits.append(kwargs["num_predict"])
                if len(limits) == 1:
                    raise cli.GenerationLimitError("limit")
                return {"role": "assistant", "content": "Resumen anterior"}
            return {"role": "assistant", "content": "Nueva respuesta"}

        with patch("tui.cli.chat", side_effect=chat):
            tui.run_worker("session", messages, "Consulta nueva", events, threading.Event())
        self.assertEqual(limits[:2], [512, 1024])
        complete = next(item[2] for item in events.queue if item[0] == "complete")
        self.assertTrue(complete[3])
        self.assertEqual(complete[1], "Nueva respuesta")
        self.assertTrue(any("retrying" in item[2] for item in events.queue if item[0] == "status"))

    def test_subagent_recovers_from_compaction_generation_limit(self):
        class Events:
            def __init__(self):
                self.items = []

            def put(self, event):
                self.items.append(event)
                if event[0] == "permission":
                    event[2][2].put(True)

        calls = iter([
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "investigar_subtarea", "arguments": {"tarea": "Investiga"}}}
            ]},
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "buscar_web", "arguments": {"consulta": "fuentes"}}}
            ]},
            {"role": "assistant", "content": "Informe del subagente"},
            {"role": "assistant", "content": "Respuesta final"},
        ])
        summary_limits = []

        def chat(history, tools=None, **kwargs):
            self.assertEqual(kwargs["model"], "qwen3:14b")
            if kwargs.get("think") is False:
                summary_limits.append(kwargs["num_predict"])
                if len(summary_limits) == 1:
                    raise cli.GenerationLimitError("limit")
                return {"role": "assistant", "content": "Resumen de fuentes"}
            return next(calls)

        def read(url, authorize):
            self.assertTrue(authorize(url.split("/")[2], url))
            return {"url": url, "content": "x" * 5000, "truncated": False}

        events = Events()
        results = [{"url": "https://one.example/"}, {"url": "https://two.example/"}]
        with patch("tui.cli.chat", side_effect=chat), \
             patch("tui.cli.fetch_raw_http", return_value=search_response(results)), \
             patch("tui.web_reader.read_page", side_effect=read):
            tui.run_worker("session", [], "Consulta", events, threading.Event(), model="qwen3:14b")
        self.assertEqual(summary_limits[:2], [512, 1024])
        complete = next(item[2] for item in events.items if item[0] == "complete")
        self.assertEqual(complete[1], "Respuesta final")
        self.assertTrue(any("Subagent 1 finished" in item[2] for item in events.items if item[0] == "activity"))

    def test_archive_failure_rolls_back_session_update(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory) / "sessions.sqlite3")
            self.addCleanup(store.close)
            session = store.create_session(cli.SYSTEM)
            session["title"] = "No debe guardarse"
            with self.assertRaises(TypeError):
                store.save_session(session, archives=[{1}])
            self.assertEqual(store.load_sessions()[0]["title"], "#" + session["id"][:8])
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM context_archive").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
