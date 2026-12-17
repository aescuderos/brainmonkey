import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import qwen_cli as cli
from session_store import SessionStore
from test_helpers import search_response


class InterfaceTests(unittest.TestCase):
    def test_installed_models_queries_ollama_and_validates_response(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            {"models": [{"name": "qwen:14b"}, {"name": "other:latest"},
                        {"name": "qwen:8b"}, {"name": "qwen:8b"}]}).encode()
        with patch("qwen_cli.build_opener") as opener:
            opener.return_value.open.return_value = response
            self.assertEqual(cli.installed_models(), ["other:latest", "qwen:8b", "qwen:14b"])
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 2)
            response.__enter__.return_value.read.return_value = b'{"models": [{}]}'
            with self.assertRaisesRegex(RuntimeError, "invalid model name"):
                cli.installed_models()
            opener.return_value.open.side_effect = OSError("offline")
            with self.assertRaisesRegex(RuntimeError, "offline"):
                cli.installed_models()

    @patch("qwen_cli.speak_response", return_value=None)
    @patch("qwen_cli.chat_with_retry", return_value={"role": "assistant", "content": "Answer"})
    def test_noninteractive_speech_only_when_enabled(self, chat, speak):
        with patch("sys.stdout", new=io.StringIO()):
            cli.run_turn([], enabled_tools=set())
            speak.assert_not_called()
            cli.run_turn([], enabled_tools={cli.SPEECH_TOOL})
        speak.assert_called_once_with("Answer")

    def test_question_tool_returns_reply_and_can_be_skipped(self):
        call = {"function": {"name": "preguntar_usuario", "arguments": {"pregunta": "Which country?"}}}
        output = io.StringIO()
        with patch("sys.stdout", new=output):
            reply = cli.execute_tool(call, confirm=lambda _: "Spain")
            skipped = cli.execute_tool(call, confirm=lambda _: "")
        self.assertEqual(json.loads(reply), {"pregunta": "Which country?", "respuesta": "Spain"})
        self.assertIn("skipped", skipped)
        self.assertIn("Monkeys need your input", output.getvalue())

    def test_question_tool_validates_arguments_and_respects_disabled_setting(self):
        for question in (None, "", " ", "x" * 1001, 123):
            with self.subTest(question=question):
                call = {"function": {"name": "preguntar_usuario", "arguments": {"pregunta": question}}}
                confirm = unittest.mock.Mock()
                self.assertIn("Error", cli.execute_tool(call, confirm=confirm))
                confirm.assert_not_called()
        call["function"]["arguments"]["pregunta"] = "Which country?"
        self.assertIn("disabled", cli.execute_tool(call, confirm=confirm, enabled_tools=set()))
        confirm.assert_not_called()

    def test_noninteractive_help_and_exit_use_english_commands(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as state:
            with patch.dict("os.environ", {"XDG_STATE_HOME": state}), \
                 patch("sys.stdout", new=output), patch("builtins.input", side_effect=["/help", "/quit"]):
                cli.main()
        self.assertIn("/thought: show thinking", output.getvalue())
        self.assertIn("/new: reset conversation", output.getvalue())
        self.assertIn("/quit: quit", output.getvalue())

    def test_noninteractive_chat_uses_saved_tool_settings(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as state, patch.dict("os.environ", {"XDG_STATE_HOME": state}):
            store = SessionStore()
            store.set_tool_enabled("buscar_web", False)
            store.set_selected_model("qwen3:14b")
            store.close()
            with patch("sys.stdout", new=output), patch("builtins.input", side_effect=["hola", "/quit"]), \
                 patch("qwen_cli.chat", return_value={"role": "assistant", "content": "Hola"}) as chat:
                cli.main()
            self.assertNotIn("buscar_web", [tool["function"]["name"] for tool in chat.call_args.kwargs["tools"]])
            self.assertIn("leer_pagina", [tool["function"]["name"] for tool in chat.call_args.kwargs["tools"]])
            self.assertEqual(chat.call_args.kwargs["model"], "qwen3:14b")
            self.assertIn("qwen3:14b", output.getvalue())

    @patch.dict("os.environ", {"TERM": "xterm", "NO_COLOR": "1"})
    def test_no_color_disables_escape_sequences(self):
        with patch("sys.stdout") as output:
            output.isatty.return_value = True
            self.assertEqual(cli.style("Qwen", "1;36"), "Qwen")

    @patch.dict("os.environ", {"TERM": "xterm"}, clear=True)
    def test_non_interactive_output_has_no_color(self):
        with patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(cli.style("Qwen", "1;36"), "Qwen")

    def test_model_output_does_not_execute_terminal_controls(self):
        output = io.StringIO()
        with patch("sys.stdout", new=output):
            cli.show_answer("Hola\x1b[2J\nmundo")
        self.assertNotIn("\x1b", output.getvalue())
        self.assertIn("mundo", output.getvalue())
        self.assertIn("● Monkeys", output.getvalue())

    @patch.dict("os.environ", {"TERM": "xterm"}, clear=True)
    def test_activity_clears_after_error(self):
        output = io.StringIO()
        output.isatty = lambda: True
        with patch("sys.stdout", new=output):
            with self.assertRaises(RuntimeError):
                with cli.activity("Pensando..."):
                    raise RuntimeError("error")
        self.assertTrue(output.getvalue().endswith("\r\033[2K"))

    def test_thinking_in_noninteractive_mode(self):
        output = io.StringIO()
        with patch("sys.stdout", new=output):
            cli.show_thinking(["Paso uno.", "Paso dos."])
        self.assertIn("Monkeys' thinking:", output.getvalue())
        self.assertIn("Round 1:\nPaso uno.", output.getvalue())
        self.assertIn("Round 2:\nPaso dos.", output.getvalue())

    def test_thinking_view_closes_without_printing_into_chat(self):
        output = io.StringIO()
        output.isatty = lambda: True
        fake_input = io.StringIO()
        fake_input.isatty = lambda: True
        with patch("sys.stdout", new=output), patch("sys.stdin", new=fake_input):
            with patch.dict("os.environ", {"TERM": "xterm"}):
                with patch("qwen_cli.curses.wrapper") as wrapper:
                    cli.show_thinking(["Detalle privado"])
        wrapper.assert_called_once()
        self.assertNotIn("Detalle privado", output.getvalue())


class SearchTests(unittest.TestCase):
    def search(self, markup):
        call = {"function": {"name": "buscar_web", "arguments": {"consulta": "test"}}}
        with patch("qwen_cli.fetch_raw_http", return_value=(markup.encode(), "utf-8")):
            return cli.execute_tool(call, confirm=lambda _: "y")

    def test_extracts_result_and_decodes_duckduckgo_redirect(self):
        result = self.search(
            '<a class="result-link" href="//duckduckgo.com/l/?uddg='
            'https%3A%2F%2Fexample.org%2Fpage&amp;rut=abc">'
            'Example <strong>title</strong></a>'
            '<td class="result-snippet">A <b>useful</b> snippet.</td>'
        )
        self.assertEqual(json.loads(result), [{
            "title": "Example title",
            "url": "https://example.org/page",
            "snippet": "A useful snippet.",
        }])

    def test_ignores_invalid_links(self):
        result = self.search('<a class="result-link" href="javascript:alert(1)">Bad</a>')
        self.assertIn("no recognizable results", result)

    @patch("qwen_cli.web_reader.request_page", side_effect=ValueError("HTTP 202"))
    def test_duckduckgo_challenge_is_reported(self, request_page):
        call = {"function": {"name": "buscar_web", "arguments": {"consulta": "test"}}}
        self.assertIn("HTTP 202", cli.execute_tool(call, confirm=lambda _: "y"))

    @patch("qwen_cli.fetch_raw_http")
    def test_search_requires_explicit_confirmation(self, search):
        call = {"function": {"name": "buscar_web", "arguments": {"consulta": "test"}}}
        self.assertIn("denied", cli.execute_tool(call, confirm=lambda _: ""))
        search.assert_not_called()
        search.return_value = search_response([{"title": "Test", "url": "https://example.org", "snippet": ""}])
        self.assertIn("example.org", cli.execute_tool(call, confirm=lambda _: "y"))
        search.assert_called_once_with("https://lite.duckduckgo.com/lite/?q=test")

    @patch("qwen_cli.fetch_raw_http", side_effect=ValueError("bloqueado"))
    def test_search_errors_are_reported(self, search):
        call = {"function": {"name": "buscar_web", "arguments": {"consulta": "test"}}}
        self.assertIn("bloqueado", cli.execute_tool(call, confirm=lambda _: "s"))

    @patch("qwen_cli.fetch_raw_http")
    def test_invalid_queries_are_not_sent(self, search):
        call = {"function": {"name": "buscar_web", "arguments": {"consulta": " "}}}
        self.assertIn("Error", cli.execute_tool(call))
        search.assert_not_called()


class ChatTests(unittest.TestCase):
    @patch("qwen_cli.build_opener")
    def test_current_language_and_style_override_old_saved_prompt(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.return_value = [b'{"message":{"content":"hello"},"done":true}\n']
        messages = [{"role": "system", "content": "Eres un asistente en español. Responde en español."},
                    {"role": "user", "content": "Please answer in English."}]
        cli.chat(messages)
        request = json.loads(build_opener.return_value.open.call_args.args[0].data)
        prompt = request["messages"][0]["content"]
        self.assertGreater(prompt.index(cli.RESPONSE_STYLE), prompt.index("Responde en español"))
        self.assertIn("mismo idioma", prompt)
        self.assertIn("primera persona del plural", prompt)
        self.assertEqual(messages[0]["content"], "Eres un asistente en español. Responde en español.")

    @patch("qwen_cli.build_opener")
    @patch("qwen_cli.datetime")
    def test_chat_refreshes_local_date_without_changing_saved_history(self, clock, build_opener):
        zone = timezone(timedelta(hours=1))
        clock.now.return_value.astimezone.side_effect = [
            datetime(2026, 12, 31, 23, 59, tzinfo=zone),
            datetime(2027, 1, 1, 0, 1, tzinfo=zone),
        ]
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.return_value = [b'{"message":{"role":"assistant","content":"hola"},"done":true}\n']
        messages = [
            {"role": "system", "content": "Instrucciones guardadas"},
            {"role": "user", "content": "¿Qué día es hoy?"},
        ]
        cli.chat(messages)
        cli.chat(messages)
        requests = [json.loads(call.args[0].data) for call in build_opener.return_value.open.call_args_list]
        self.assertIn("2026-12-31T23:59:00+01:00", requests[0]["messages"][0]["content"])
        self.assertIn("2027-01-01T00:01:00+01:00", requests[1]["messages"][0]["content"])
        self.assertNotIn("2026-12-31", requests[1]["messages"][0]["content"])
        self.assertEqual(messages[0]["content"], "Instrucciones guardadas")
        self.assertEqual(requests[1]["messages"][1], messages[1])

    @patch("qwen_cli.build_opener")
    def test_chat_adds_date_when_there_is_no_system_message(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.return_value = [b'{"message":{"role":"assistant","content":"hola"},"done":true}\n']
        cli.chat([{"role": "user", "content": "hola"}])
        request = json.loads(build_opener.return_value.open.call_args.args[0].data)
        self.assertEqual(request["messages"][0]["role"], "system")
        self.assertIn("Fecha y hora locales", request["messages"][0]["content"])
        self.assertEqual(request["messages"][1]["content"], "hola")

    @patch("qwen_cli.build_opener")
    def test_chat_states_when_search_cannot_read_pages(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.return_value = [b'{"message":{"content":"hola"},"done":true}\n']
        cli.chat([{"role": "user", "content": "hola"}], tools=[cli.TOOLS[0]])
        request = json.loads(build_opener.return_value.open.call_args.args[0].data)
        self.assertIn("no lee páginas automáticamente", request["messages"][0]["content"])

    @patch("qwen_cli.build_opener")
    def test_chat_enables_model_thinking(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.return_value = [b'{"message":{"role":"assistant","content":"hola","thinking":"pienso"},"done":true}\n']
        answer = cli.chat([{"role": "user", "content": "hola"}])
        request = build_opener.return_value.open.call_args.args[0]
        self.assertTrue(json.loads(request.data)["think"])
        self.assertEqual(answer["thinking"], "pienso")

    @patch("qwen_cli.build_opener")
    def test_chat_sends_selected_model_without_changing_default(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.return_value = [b'{"message":{"content":"hola"},"done":true}\n']
        cli.chat([], model="qwen3:14b")
        request = json.loads(build_opener.return_value.open.call_args.args[0].data)
        self.assertEqual(request["model"], "qwen3:14b")
        self.assertEqual(cli.MODEL, "qwen3:8b")

    @patch("qwen_cli.build_opener")
    def test_chat_assembles_stream_and_preserves_tool_calls(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.return_value = [
            b'{"message":{"thinking":"pienso"},"done":false}\n',
            b'{"message":{"content":"ho"},"done":false}\n',
            b'{"message":{"content":"la","tool_calls":[{"function":{"name":"buscar_web"}}]},"done":true}\n',
        ]
        progress = []
        result = cli.chat([{"role": "user", "content": "hola"}], on_progress=lambda: progress.append(True))
        request = json.loads(build_opener.return_value.open.call_args.args[0].data)
        self.assertTrue(request["stream"])
        self.assertEqual(result["thinking"], "pienso")
        self.assertEqual(result["content"], "hola")
        self.assertEqual(result["tool_calls"][0]["function"]["name"], "buscar_web")
        self.assertEqual(len(progress), 3)

    @patch("qwen_cli.build_opener")
    def test_chat_rejects_incomplete_or_length_limited_stream(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.return_value = [b'{"message":{"content":"parcial"},"done":false}\n']
        with self.assertRaisesRegex(RuntimeError, "before completion"):
            cli.chat([])
        response.__iter__.return_value = [b'{"done":true,"done_reason":"length"}\n']
        with self.assertRaisesRegex(RuntimeError, "generation limit"):
            cli.chat([])

    @patch("qwen_cli.chat")
    def test_generation_limit_retries_once_without_thinking(self, chat):
        messages = [{"role": "user", "content": "Question"}]
        chat.side_effect = [cli.GenerationLimitError("limit"), {"role": "assistant", "content": "Done"}]
        retries = []
        result = cli.chat_with_retry(messages, tools=[], model="qwen3:14b", on_retry=lambda: retries.append(True))
        self.assertEqual(result["content"], "Done")
        self.assertEqual(retries, [True])
        self.assertEqual(chat.call_count, 2)
        self.assertIs(chat.call_args.args[0], messages)
        self.assertFalse(chat.call_args.kwargs["think"])
        self.assertTrue(all(call.kwargs["model"] == "qwen3:14b" for call in chat.call_args_list))
        self.assertLessEqual(chat.call_args.kwargs["total_timeout"], cli.OLLAMA_TOTAL_TIMEOUT)

    @patch("qwen_cli.chat", side_effect=cli.GenerationLimitError("limit"))
    def test_generation_limit_does_not_retry_indefinitely(self, chat):
        with self.assertRaises(cli.GenerationLimitError):
            cli.chat_with_retry([])
        self.assertEqual(chat.call_count, 2)

    @patch("qwen_cli.build_opener")
    def test_chat_reports_idle_timeout_and_limits_total_duration(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.__iter__.side_effect = TimeoutError("timed out")
        with self.assertRaisesRegex(TimeoutError, "did not respond"):
            cli.chat([], total_timeout=30)
        self.assertEqual(build_opener.return_value.open.call_args.kwargs["timeout"], 30)
        response.__iter__.side_effect = None
        response.__iter__.return_value = iter([b'{"message":{"content":"algo"},"done":false}\n'])
        with patch("qwen_cli.time.monotonic", side_effect=[0, 31]):
            with self.assertRaisesRegex(TimeoutError, "maximum response time"):
                cli.chat([], total_timeout=30)

    @patch("qwen_cli.execute_tool", return_value="resultado")
    @patch("qwen_cli.chat")
    def test_tool_result_is_returned_to_model(self, chat, execute):
        chat.side_effect = [
            {"role": "assistant", "content": "", "thinking": "Busco fuentes.", "tool_calls": [
                {"function": {"name": "buscar_web", "arguments": {"consulta": "test"}}}
            ]},
            {"role": "assistant", "content": "Respuesta", "thinking": "Reviso resultados."},
        ]
        messages = [{"role": "user", "content": "busca"}]
        thoughts = cli.run_turn(messages)
        self.assertEqual(thoughts, ["Busco fuentes.", "Reviso resultados."])
        self.assertEqual(messages[2]["role"], "tool")
        self.assertEqual(messages[2]["content"], "resultado")
        self.assertEqual(messages[3]["content"], "Respuesta")
        execute.assert_called_once()

    @patch("qwen_cli.execute_tool", return_value="resultado")
    @patch("qwen_cli.chat")
    def test_tool_rounds_are_bounded(self, chat, execute):
        chat.return_value = {"role": "assistant", "tool_calls": [
            {"function": {"name": "buscar_web", "arguments": {"consulta": "test"}}}
        ]}
        cli.run_turn([])
        self.assertEqual(chat.call_count, cli.MAX_TOOL_ROUNDS)
        self.assertEqual(execute.call_count, cli.MAX_TOOL_ROUNDS)


if __name__ == "__main__":
    unittest.main()
