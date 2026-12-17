import curses
import io
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import terminal_format as fmt
import tui
from session_store import SessionStore


class FakeScreen:
    def __init__(self, height=12, width=60):
        self.height = height
        self.width = width
        self.rows = {}

    def erase(self):
        self.rows = {}

    def getmaxyx(self):
        return self.height, self.width

    def addstr(self, row, column, text, attr):
        self.rows.setdefault(row, []).append((column, text, attr))

    def move(self, row, column):
        self.cursor = (row, column)

    def refresh(self):
        pass

    def redrawwin(self):
        self.redrawn = True

    def row(self, number):
        return "".join(text for _, text, _ in self.rows.get(number, []))


class PasteTests(unittest.TestCase):
    def test_terminal_paste_mode_is_restored_on_error(self):
        output = io.StringIO()
        with patch("tui.sys.stdout", output), patch.object(output, "isatty", return_value=True), \
             patch.dict("os.environ", {"TERM": "xterm-256color"}):
            with self.assertRaises(RuntimeError):
                with tui.bracketed_paste():
                    raise RuntimeError("interrupción")
        self.assertEqual(output.getvalue(), "\033[?2004h\033[?2004l")

    def test_bracketed_paste_is_one_event_and_escape_still_works(self):
        decoder = tui.PasteDecoder()
        events = []
        for char in tui.PASTE_START + "uno\n/salir\n2" + tui.PASTE_END:
            events.extend(decoder.feed(char))
        self.assertEqual(events, [("paste", "uno\n/salir\n2")])
        self.assertEqual(decoder.feed("\x1b"), [])
        self.assertEqual(decoder.flush_prefix(), [("key", "\x1b")])

    def test_oversized_and_incomplete_paste_are_rejected(self):
        decoder = tui.PasteDecoder()
        with patch.object(tui, "MAX_PASTE_CHARS", 3):
            events = []
            for char in tui.PASTE_START + "abcd" + tui.PASTE_END:
                events.extend(decoder.feed(char))
            self.assertEqual(events[0][0], "error")
        for char in tui.PASTE_START + "partial":
            decoder.feed(char)
        with patch("tui.time.monotonic", return_value=decoder.last_input + 4):
            self.assertEqual(decoder.expire()[0][0], "error")
        self.assertEqual(decoder.feed("1"), [])
        self.assertEqual(decoder.feed("\x07"), [("error", "Paste cancelled.")])
        self.assertEqual(decoder.feed("a"), [("key", "a")])


class ScrollTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = SessionStore(Path(directory.name) / "state.sqlite3")
        self.addCleanup(store.close)
        self.app = tui.App(store)
        with patch.dict("os.environ", {"NO_COLOR": "1"}):
            self.app.theme = tui.make_theme()
        self.app.session["transcript"] = [
            {"role": "assistant", "content": "\n".join(f"línea {i}" for i in range(60))}
        ]
        self.screen = FakeScreen()
        self.app.draw(self.screen)

    def test_scrolling_is_clamped_and_down_works_after_reaching_top(self):
        sid = self.app.session["id"]
        for _ in range(100):
            self.app.key(curses.KEY_PPAGE)
            self.app.draw(self.screen)
        length, height, _ = self.app.metrics[sid]
        self.assertEqual(self.app.scroll[sid], length - height)
        self.app.key(curses.KEY_NPAGE)
        self.app.draw(self.screen)
        self.assertLess(self.app.scroll[sid], length - height)

    def test_scrollbar_tracks_chat_position_and_hides_when_not_needed(self):
        sid = self.app.session["id"]

        def scrollbar():
            return [(row, text) for row, parts in sorted(self.screen.rows.items())
                    for column, text, _ in parts if column == self.screen.width - 2]

        length, height, _ = self.app.metrics[sid]
        self.assertEqual(len(scrollbar()), height)
        self.assertEqual(scrollbar()[-1][1], "┃")
        self.app.scroll[sid] = length - height
        self.app.draw(self.screen)
        self.assertEqual(scrollbar()[0][1], "┃")
        self.app.scroll[sid] = (length - height) // 2
        self.app.draw(self.screen)
        markers = [i for i, (_, text) in enumerate(scrollbar()) if text == "┃"]
        self.assertGreater(markers[0], 0)
        self.assertLess(markers[-1], height - 1)
        self.app.session["transcript"] = [{"role": "assistant", "content": "Short"}]
        self.app.line_cache.pop(sid, None)
        self.app.draw(self.screen)
        self.assertEqual(scrollbar(), [])

    def test_scrollbar_fits_narrow_terminal_without_overwriting_chat(self):
        self.screen = FakeScreen(height=12, width=24)
        self.app.session["transcript"] = [{"role": "assistant", "content": "x" * 300}]
        self.app.draw(self.screen)
        bar_column = self.screen.width - 2
        for parts in self.screen.rows.values():
            if any(column == bar_column and text in ("│", "┃") for column, text, _ in parts):
                for column, text, _ in parts:
                    if column != bar_column:
                        self.assertLessEqual(column + fmt.cells(text), bar_column)

    def test_mouse_wheel_scrolls_both_directions_without_losing_draft(self):
        sid = self.app.session["id"]
        self.app.drafts[sid] = "mensaje"
        self.app.cursors[sid] = len("mensaje")
        self.app.session["input_history"] = ["previous"]
        self.app.key(curses.KEY_UP)
        self.assertEqual(self.app.drafts[sid], "previous")
        with patch("tui.curses.getmouse", return_value=(0, 0, 0, 0, curses.BUTTON4_PRESSED)):
            self.app.key(curses.KEY_MOUSE)
        self.assertEqual(self.app.scroll[sid], 3)
        with patch("tui.curses.getmouse", return_value=(0, 0, 0, 0, curses.BUTTON5_PRESSED)):
            self.app.key(curses.KEY_MOUSE)
        self.assertEqual(self.app.scroll[sid], 0)
        self.assertEqual(self.app.drafts[sid], "previous")
        self.app.key(curses.KEY_DOWN)
        self.assertEqual(self.app.drafts[sid], "mensaje")

    def test_new_response_does_not_jump_when_reading_history(self):
        sid = self.app.session["id"]
        for _ in range(3):
            self.app.key(curses.KEY_PPAGE)
            self.app.draw(self.screen)
        first_visible = [(column, text) for column, text, _ in self.screen.rows.get(3, [])
                         if column != self.screen.width - 2]
        old_scroll = self.app.scroll[sid]
        self.app.events.put(("complete", sid, (
            self.app.session["messages"], "Una respuesta nueva\ncon varias líneas", [],
        )))
        self.app.process_events()
        self.app.draw(self.screen)
        self.assertEqual([(column, text) for column, text, _ in self.screen.rows.get(3, [])
                          if column != self.screen.width - 2], first_visible)
        self.assertGreater(self.app.scroll[sid], old_scroll)

    def test_header_footer_and_prompt_remain_visible_when_scrolling(self):
        self.app.key(curses.KEY_UP)
        self.app.draw(self.screen)
        self.assertIn("Cur", self.screen.row(0))
        self.assertIn("❯", self.screen.row(8))
        self.assertIn("Tab: tabs", self.screen.row(11))
        self.assertEqual(self.screen.row(10), "")


class NavigationTests(unittest.TestCase):
    def setUp(self):
        models = patch("tui.cli.installed_models", return_value=["qwen3:8b", "qwen3:14b", "qwen3:32b"])
        models.start()
        self.addCleanup(models.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SessionStore(Path(directory.name) / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.app = tui.App(self.store)
        with patch.dict("os.environ", {"NO_COLOR": "1"}):
            self.app.theme = tui.make_theme()
        self.screen = FakeScreen(height=24, width=100)

    def test_model_discovery_refresh_and_failure_keep_saved_choice(self):
        with patch("tui.cli.installed_models", side_effect=[
                ["llama:7b", "other:latest"], RuntimeError("Ollama offline"), ["other:latest"]]):
            self.app.switch_view("model")
            self.app.draw(self.screen)
            self.assertTrue(any("Saved model qwen3:8b is not installed" in self.screen.row(row) for row in range(24)))
            self.app.key("\n")
            self.assertEqual(self.app.model, "llama:7b")
            self.app.key("r")
            self.app.draw(self.screen)
            self.assertTrue(any("Ollama offline" in self.screen.row(row) for row in range(24)))
            self.app.key("\n")
            self.assertEqual(self.app.model, "llama:7b")
            self.app.key("r")
            self.assertEqual(self.app.models, ["other:latest"])

    def test_model_list_scrolls_for_many_installed_models(self):
        with patch("tui.cli.installed_models", return_value=[f"model:{i}" for i in range(40)]):
            self.app.switch_view("model")
            for _ in range(35):
                self.app.key(curses.KEY_DOWN)
            self.app.draw(self.screen)
            self.assertIn(35, self.app.model_rows.values())
            self.app.key("\n")
            self.assertEqual(self.app.model, "model:35")

    def type_text(self, text):
        for char in text:
            self.app.key(char)

    @patch("tui.threading.Thread")
    def test_input_history_preserves_edits_and_unsent_draft(self, thread):
        sid = self.app.session["id"]
        self.type_text("First message")
        self.app.key("\n")
        self.app.busy.discard(sid)
        self.type_text("/rename Example")
        self.app.key("\n")
        self.type_text("draft")
        self.app.key(curses.KEY_LEFT)
        self.app.key(curses.KEY_UP)
        self.assertEqual(self.app.drafts[sid], "/rename Example")
        self.assertEqual(self.app.completions(sid), [])
        self.app.key(curses.KEY_UP)
        self.assertEqual(self.app.drafts[sid], "First message")
        self.app.key(curses.KEY_UP)
        self.assertEqual(self.app.drafts[sid], "First message")
        self.app.key(curses.KEY_END)
        self.type_text(" edited")
        self.app.key(curses.KEY_DOWN)
        self.app.key(curses.KEY_UP)
        self.assertEqual(self.app.drafts[sid], "First message edited")
        self.app.key(curses.KEY_DOWN)
        self.app.key(curses.KEY_DOWN)
        self.assertEqual(self.app.drafts[sid], "draft")
        self.assertEqual(self.app.cursors[sid], 4)
        self.assertEqual(self.app.session["input_history"], ["First message", "/rename Example"])

    def test_completion_navigation_takes_priority_over_history(self):
        sid = self.app.session["id"]
        self.app.session["input_history"] = ["previous"]
        self.type_text("/")
        self.app.key(curses.KEY_DOWN)
        self.assertEqual(self.app.drafts[sid], "/")
        self.assertEqual(self.app.completion_index, 1)

    @patch("tui.threading.Thread")
    def test_input_history_is_scoped_and_persists_across_restart(self, thread):
        first = self.app.session["id"]
        self.type_text("Old session message")
        self.app.key("\n")
        self.app.new_session()
        second = self.app.session["id"]
        self.type_text("/help")
        self.app.key("\n")
        self.app.key(curses.KEY_UP)
        self.assertEqual(self.app.drafts[second], "/help")
        self.app.index = 0
        self.app.key(curses.KEY_UP)
        self.assertEqual(self.app.drafts[first], "Old session message")
        reopened = SessionStore(self.store.path)
        try:
            restored = tui.App(reopened)
            restored.index = next(i for i, session in enumerate(restored.sessions) if session["id"] == first)
            restored.key(curses.KEY_UP)
            self.assertEqual(restored.drafts[first], "Old session message")
            restored.index = next(i for i, session in enumerate(restored.sessions) if session["id"] == second)
            restored.key(curses.KEY_UP)
            self.assertEqual(restored.drafts[second], "/help")
        finally:
            reopened.close()

    def test_input_history_is_not_used_for_clarification_or_permission(self):
        sid = self.app.session["id"]
        self.app.session["input_history"] = ["private previous input"]
        self.app.events.put(("question", sid, ("Monkeys", "Which country?", queue.Queue())))
        self.app.process_events()
        self.app.key(curses.KEY_UP)
        self.assertEqual(self.app.drafts[sid], "")
        self.type_text("Spain")
        self.app.key("\n")
        self.assertEqual(self.app.session["input_history"], ["private previous input"])

    def test_paste_is_inserted_without_submitting_or_approving_permission(self):
        sid = self.app.session["id"]
        self.app.drafts[sid] = "ab"
        self.app.cursors[sid] = 1
        with patch.object(self.app, "submit") as submit:
            self.app.paste("uno\r\ndos\t3\x1b")
            self.assertEqual(self.app.drafts[sid], "auno dos 3b")
            submit.assert_not_called()
        answer = queue.Queue()
        self.app.pending[sid] = ("example.org", "https://example.org", answer)
        self.app.paste("3\n")
        self.assertTrue(answer.empty())
        self.assertEqual(self.app.drafts[sid], "auno dos 3b")
        self.assertIn("Cannot paste", self.app.notice)

    def test_local_file_permission_is_once_only_and_cannot_be_pasted(self):
        sid = self.app.session["id"]
        response = queue.Queue()
        self.app.drafts[sid] = "/exit"
        self.app.events.put(("local_permission", sid, ("write", "/tmp/new.pdf\nOperation: create", response)))
        self.app.process_events()
        self.app.draw(self.screen)
        self.assertIn("Local file [y/n]", self.screen.row(self.app.input_row))
        self.assertTrue(any("write" in self.screen.row(row).lower() for row in range(24)))
        self.app.paste("y")
        self.app.key("3")
        self.assertTrue(response.empty())
        self.assertFalse(self.store.permissions(sid))
        self.assertTrue(self.app.key("n"))
        self.assertFalse(response.get_nowait())
        self.assertEqual(self.app.drafts[sid], "/exit")
        self.assertFalse(self.store.permissions(sid))

    def test_local_permission_waits_in_its_own_session(self):
        sid = self.app.session["id"]
        response = queue.Queue()
        self.app.events.put(("local_permission", sid, ("read", "/tmp/example.txt", response)))
        self.app.process_events()
        self.app.new_session()
        self.app.switch_view("sessions")
        self.app.draw(self.screen)
        self.assertTrue(any("local permission pending" in self.screen.row(row) for row in range(24)))
        self.app.index = 0
        self.app.switch_view("actual")
        self.app.key("y")
        self.assertTrue(response.get_nowait())
        self.assertFalse(self.store.permissions(sid))

    def test_question_reply_resumes_worker_and_restores_existing_draft(self):
        sid = self.app.session["id"]
        response = queue.Queue()
        self.app.drafts[sid] = "Unsent draft"
        self.app.cursors[sid] = 3
        self.app.events.put(("question", sid, ("Monkeys", "Which country?", response)))
        self.app.process_events()
        self.app.draw(self.screen)
        self.assertIn("Esc: skip", self.screen.row(23))
        self.assertTrue(any("Which country?" in self.screen.row(row) for row in range(24)))
        self.assertEqual(self.app.drafts[sid], "")
        self.app.paste("Spain\n")
        self.assertTrue(response.empty())
        with patch.object(self.app, "submit") as submit:
            self.app.key("\n")
        submit.assert_not_called()
        self.assertEqual(response.get_nowait(), "Spain")
        self.assertNotIn(sid, self.app.questions)
        self.assertEqual(self.app.drafts[sid], "Unsent draft")
        self.assertEqual(self.app.cursors[sid], 3)
        self.assertEqual(self.store.load_sessions()[0]["transcript"][-1], {"role": "user", "content": "Spain"})

    def test_pending_question_survives_session_switch_and_accepts_literal_commands(self):
        sid = self.app.session["id"]
        response = queue.Queue()
        self.app.events.put(("question", sid, ("Subagent 1", "Which command?", response)))
        self.app.process_events()
        self.app.new_session()
        self.type_text("Other draft")
        self.assertTrue(response.empty())
        self.app.index = 0
        self.type_text("/quit")
        self.assertEqual(self.app.completions(sid), [])
        self.assertTrue(self.app.key("\n"))
        self.assertEqual(response.get_nowait(), "/quit")
        self.assertEqual(self.app.drafts[self.app.sessions[1]["id"]], "Other draft")

    def test_question_rejects_empty_and_oversized_replies_and_can_be_skipped(self):
        sid = self.app.session["id"]
        response = queue.Queue()
        self.app.events.put(("question", sid, ("Monkeys", "Which format?", response)))
        self.app.process_events()
        self.app.key("\n")
        self.assertTrue(response.empty())
        self.app.paste("x" * (tui.cli.MAX_USER_REPLY + 1))
        self.app.key("\n")
        self.assertTrue(response.empty())
        self.assertIn("Esc to skip", self.app.notice)
        self.app.key("\x1b")
        self.assertIsNone(response.get_nowait())
        self.assertEqual(self.app.session["transcript"][-1]["content"], "Question skipped.")

    def test_worker_error_clears_question_and_restores_draft(self):
        sid = self.app.session["id"]
        self.app.drafts[sid] = "Draft"
        self.app.events.put(("question", sid, ("Monkeys", "Which format?", queue.Queue())))
        self.app.events.put(("error", sid, "Operation interrupted."))
        self.app.process_events()
        self.assertNotIn(sid, self.app.questions)
        self.assertEqual(self.app.drafts[sid], "Draft")

    def test_card_credit_has_link_and_fits_narrow_width(self):
        for width in (21, 28, 60, 90):
            lines = tui.welcome_lines(width)
            self.assertTrue(all(fmt.cells("".join(text for text, _ in line)) <= width for line in lines))
            self.assertEqual("".join(text for line in lines for text, style in line if style == "website"), tui.WEBSITE)
            credit = "".join(text for line in lines for text, _ in line)
            self.assertIn("Adrián", credit)
            self.assertIn("Escudero", credit)
            self.assertIn("BrainMonkey", "".join(text for text, _ in lines[1]))
            rows = ["".join(text for text, _ in line) for line in lines]
            self.assertTrue(any("/help" in row for row in rows))
            credit_row = next(i for i, row in enumerate(rows) if "Developed" in row)
            link_row = max(i for i, line in enumerate(lines) if any(style == "website" for _, style in line))
            self.assertTrue(rows[credit_row].startswith("│ Developed"))
            self.assertTrue(rows[credit_row - 1].startswith("├"))
            self.assertTrue(rows[credit_row - 1].endswith("┤"))
            self.assertTrue(rows[link_row + 1].startswith("└"))
            if width >= 48:
                self.assertIn("┴", rows[credit_row - 1])

    def test_welcome_disclaimer_wraps_without_clipping(self):
        for width in (70, 90):
            with self.subTest(width=width):
                rows = ["".join(text for text, _ in line) for line in tui.welcome_lines(width)]
                info = " ".join(row.split("│")[1].strip() for row in rows if row.startswith("│"))
                self.assertIn("Just monkeys with typewriters. Check responses.", info)
                self.assertTrue(all(fmt.cells(row) <= width for row in rows))

    def test_welcome_sections_are_side_by_side_when_space_allows(self):
        for width in (48, 70, 90):
            with self.subTest(width=width):
                rows = ["".join(text for text, _ in line)
                        for line in tui.welcome_lines(width, "modelo-宽" * 6)]
                self.assertIn("Getting started", rows[1])
                self.assertIn("BrainMonkey", rows[1])
                self.assertTrue(any("│ /help  Commands" in row for row in rows))
                self.assertTrue(any("│ Tab    Sessions" in row for row in rows))
                self.assertTrue(any("│ /new   New session" in row for row in rows))
                self.assertTrue(all(fmt.cells(row) <= width for row in rows))
        rows = ["".join(text for text, _ in line) for line in tui.welcome_lines(40)]
        self.assertNotIn("Getting started", rows[1])
        self.assertTrue(any("Getting started" in row for row in rows))

    def test_assistant_transcript_uses_monkeys_label(self):
        self.app.session["transcript"] = [{"role": "assistant", "content": "Hello"}]
        self.app.draw(self.screen)
        self.assertTrue(any("● Monkeys" in self.screen.row(row) for row in range(24)))

    def test_title_is_right_aligned_without_overlapping_tabs(self):
        self.app.session["title"] = "Long 名称"
        self.app.draw(self.screen)
        row = self.screen.rows[0]
        column, text, _ = next(item for item in row if item[1] == "Long 名称")
        self.assertEqual(column + fmt.cells(text), self.screen.width - 1)
        self.assertGreaterEqual(column, self.app.tab_hits["model"][1] + 1)
        self.app.session["title"] = "a" * 100
        self.app.draw(self.screen)
        column, text, _ = next(item for item in self.screen.rows[0] if item[1].startswith("aaaa"))
        self.assertGreaterEqual(column, self.app.tab_hits["model"][1] + 1)
        self.assertEqual(column + fmt.cells(text), self.screen.width - 1)

    def test_welcome_is_hidden_when_history_grows_and_scrolls(self):
        self.app.session["transcript"] = [
            {"role": "assistant", "content": "\n".join(f"line {i}" for i in range(80))}
        ]
        self.app.draw(self.screen)
        self.assertFalse(any("Developed by" in self.screen.row(row) for row in range(2, 19)))
        self.assertTrue(any("line 79" in self.screen.row(row) for row in range(2, 19)))
        self.app.key(curses.KEY_PPAGE)
        self.app.draw(self.screen)
        self.assertFalse(any("Developed by" in self.screen.row(row) for row in range(2, 19)))

    @patch("tui.threading.Thread")
    def test_welcome_disappears_on_first_message_and_stays_hidden_when_reopened(self, thread):
        self.app.draw(self.screen)
        self.assertTrue(any("Developed by" in self.screen.row(row) for row in range(24)))
        sid = self.app.session["id"]
        self.app.submit("Hello")
        self.app.draw(self.screen)
        self.assertTrue(any("Hello" in self.screen.row(row) for row in range(24)))
        self.assertFalse(any("Developed by" in self.screen.row(row) for row in range(24)))
        restored = tui.App(self.store)
        restored.theme = self.app.theme
        restored.index = next(i for i, session in enumerate(restored.sessions) if session["id"] == sid)
        restored.draw(self.screen)
        self.assertFalse(any("Developed by" in self.screen.row(row) for row in range(24)))
        restored.new_session()
        restored.draw(self.screen)
        self.assertTrue(any("Developed by" in self.screen.row(row) for row in range(24)))

    def test_tool_tab_defaults_to_enabled_and_persists_changes(self):
        self.app.key("\t")
        self.app.key("\t")
        self.app.key("\t")
        self.assertEqual(self.app.view, "tools")
        self.app.draw(self.screen)
        self.assertIn("[on] Web search", self.screen.row(2))
        self.assertIn("[on] Read web pages", self.screen.row(3))
        self.assertIn("[on] Research subagent", self.screen.row(4))
        self.app.key(" ")
        self.assertNotIn("buscar_web", self.app.enabled_tools)
        self.assertIn("new requests", self.app.notice)
        restored = tui.App(self.store)
        self.assertNotIn("buscar_web", restored.enabled_tools)
        self.assertIn("leer_pagina", restored.enabled_tools)
        self.app.key("\n")
        self.assertIn("buscar_web", tui.App(self.store).enabled_tools)

    def test_speech_is_off_by_default_and_selection_persists(self):
        self.assertNotIn(tui.cli.SPEECH_TOOL, self.app.enabled_tools)
        self.app.switch_view("tools")
        self.app.tool_index = list(tui.TOOL_LABELS).index(tui.cli.SPEECH_TOOL)
        self.app.draw(self.screen)
        self.assertTrue(any("[off] Read responses aloud" in self.screen.row(row) for row in range(24)))
        self.app.key("\n")
        self.assertIn(tui.cli.SPEECH_TOOL, self.app.enabled_tools)
        self.assertIn(tui.cli.SPEECH_TOOL, tui.App(self.store).enabled_tools)

    def test_only_responses_with_speech_snapshot_are_enqueued(self):
        sid = self.app.session["id"]
        with patch.object(self.app, "queue_speech") as queue_speech:
            self.app.events.put(("complete", sid, (self.app.session["messages"], "Silent", [], [], False)))
            self.app.process_events()
            queue_speech.assert_not_called()
            self.app.events.put(("complete", sid, (self.app.session["messages"], "Spoken", [], [], True)))
            self.app.process_events()
        queue_speech.assert_called_once_with(sid, "Spoken")

    def test_speech_failure_is_shown_and_saved_without_losing_answer(self):
        sid = self.app.session["id"]
        self.app.events.put(("complete", sid, (self.app.session["messages"], "Answer", [], [], False)))
        self.app.events.put(("speech_error", sid, "Speech failed: audio unavailable"))
        self.app.process_events()
        transcript = self.store.load_sessions()[0]["transcript"]
        self.assertEqual(transcript[-2]["content"], "Answer")
        self.assertIn("audio unavailable", transcript[-1]["content"])

    def test_completed_response_is_read_in_background_when_enabled(self):
        sid = self.app.session["id"]
        played = threading.Event()
        calls = []

        def fake_speak(text, stop):
            calls.append(text)
            played.set()

        with patch("tui.cli.speak_response", side_effect=fake_speak):
            self.app.events.put(("complete", sid, (self.app.session["messages"], "Spoken", [], [], True)))
            self.app.process_events()
            try:
                self.assertTrue(played.wait(timeout=2))
                self.assertEqual(calls, ["Spoken"])
            finally:
                self.app.stop.set()
                self.app.speech_thread.join(timeout=2)

    @patch("tui.threading.Thread")
    def test_tool_settings_are_snapshotted_for_each_submitted_turn(self, thread):
        self.app.enabled_tools.remove("buscar_web")
        self.app.submit("Hello")
        args = thread.call_args.kwargs["args"]
        self.app.enabled_tools.add("buscar_web")
        self.assertNotIn("buscar_web", args[-2])

    @patch("tui.threading.Thread")
    def test_model_selection_persists_and_running_turn_keeps_its_model(self, thread):
        self.app.submit("Hello")
        self.assertEqual(thread.call_args.kwargs["args"][-1], "qwen3:8b")
        self.app.switch_view("model")
        self.app.key(curses.KEY_DOWN)
        self.app.key("\n")
        self.assertEqual(self.app.model, "qwen3:14b")
        self.assertEqual(thread.call_args.kwargs["args"][-1], "qwen3:8b")
        other = SessionStore(self.store.path)
        self.addCleanup(other.close)
        restored = tui.App(other)
        self.assertEqual(restored.model, "qwen3:14b")
        self.app.new_session()
        self.app.submit("Next question")
        self.assertEqual(thread.call_args.kwargs["args"][-1], "qwen3:14b")
        restored.theme = self.app.theme
        restored.draw(self.screen)
        self.assertTrue(any("qwen3:14b" in self.screen.row(row) for row in range(24)))

    def test_model_tab_can_select_with_mouse(self):
        self.app.switch_view("model")
        self.app.draw(self.screen)
        row = next(row for row, index in self.app.model_rows.items() if index == 1)
        with patch("tui.curses.getmouse", return_value=(0, 3, row, 0, curses.BUTTON1_CLICKED)):
            self.app.key(curses.KEY_MOUSE)
        self.assertEqual(self.app.model, "qwen3:14b")
        self.app.draw(self.screen)
        self.assertIn("[x] qwen3:14b", self.screen.row(row))

    @patch("tui.threading.Thread")
    def test_32b_can_be_selected_and_used_for_new_requests(self, thread):
        self.app.switch_view("model")
        self.app.key(curses.KEY_NPAGE)
        self.app.key(curses.KEY_DOWN)
        self.app.key(" ")
        self.app.draw(self.screen)
        self.assertTrue(any("[x] qwen3:32b" in self.screen.row(row) for row in range(24)))
        self.assertEqual(self.store.selected_model(tui.cli.MODEL), "qwen3:32b")
        self.app.key("\t")
        self.app.submit("Hello")
        self.assertEqual(thread.call_args.kwargs["args"][-1], "qwen3:32b")

    def test_link_is_not_rewritten_on_each_frame_but_returns_after_switching_tabs(self):
        with patch("tui.draw_links") as draw_links:
            self.app.draw(self.screen)
            self.app.draw(self.screen)
            self.assertEqual(draw_links.call_count, 1)
            self.app.key("\t")
            self.app.draw(self.screen)
            self.app.key("\t")
            self.app.draw(self.screen)
            self.app.key("\t")
            self.app.draw(self.screen)
            self.app.key("\t")
            self.app.draw(self.screen)
            self.app.key("\t")
            self.app.draw(self.screen)
            self.assertEqual(draw_links.call_count, 2)

    def test_mouse_mode_is_enabled_by_default_and_can_be_toggled(self):
        self.assertTrue(self.app.mouse_capture)
        self.app.key("\x07")
        self.assertFalse(self.app.mouse_capture)
        self.app.key("\x07")
        self.assertTrue(self.app.mouse_capture)

    def test_unavailable_mouse_falls_back_to_keyboard(self):
        with patch("tui.curses.mousemask", return_value=(0, 0)):
            self.app.configure_mouse()
        self.assertFalse(self.app.mouse_capture)
        self.assertIn("Page Up/Page Down", self.app.notice)

    def test_new_start_keeps_saved_sessions_and_opens_new_one(self):
        existing = self.app.session["id"]
        self.app.submit("/rename Investigación")
        restarted = tui.App(self.store)
        self.assertNotEqual(restarted.session["id"], existing)
        self.assertEqual(next(s for s in restarted.sessions if s["id"] == existing)["title"], "Investigación")
        restarted.key("\t")
        restarted.key(curses.KEY_UP)
        restarted.key("\n")
        self.assertEqual(restarted.session["id"], existing)

    def test_rename_and_help_persist_without_sending_to_model(self):
        self.app.submit("/rename Fuentes de Python")
        self.app.submit("/help")
        self.assertEqual(self.app.session["title"], "Fuentes de Python")
        self.assertIn("/rename", self.app.session["transcript"][-1]["content"])
        self.assertEqual(len(self.app.session["messages"]), 1)
        loaded = self.store.load_sessions()[0]
        self.assertEqual(loaded["title"], "Fuentes de Python")
        self.app.submit("/rename")
        self.assertIn("followed by", self.app.notice)

    def test_english_permission_commands_and_legacy_alias(self):
        sid = self.app.session["id"]
        self.store.grant(sid, "example.org", permanent=True)
        self.app.submit("/permissions")
        self.assertEqual(self.app.view, "permissions")
        self.app.draw(self.screen)
        self.assertIn("example.org · permanent", self.screen.row(2))
        self.app.switch_view("actual")
        self.app.submit("/revoke example.org")
        self.assertFalse(self.store.has_permission(sid, "example.org"))
        self.app.submit("/revocar")
        self.assertIn("/revoke example.org", self.app.notice)
        self.app.submit("/new")
        self.assertNotEqual(self.app.session["id"], sid)
        self.assertEqual(self.app.session["title"], "#" + self.app.session["id"][:8])
        self.type_text("/quit")
        self.assertFalse(self.app.key("\n"))

    def test_quit_command_replaces_exit_and_supports_completion(self):
        sid = self.app.session["id"]
        self.app.drafts[sid] = "/q"
        self.app.cursors[sid] = 2
        self.assertIn("/quit", self.app.completions(sid))
        self.app.submit("/exit")
        self.assertIn("Unknown command", self.app.notice)
        self.app.drafts[sid] = "quit"
        self.assertFalse(self.app.key("\n"))

    def test_existing_session_title_is_preserved(self):
        self.app.session["title"] = "Nueva sesión"
        self.app.draw(self.screen)
        self.assertIn("Nueva sesión", self.screen.row(0))

    def test_tab_navigation_and_mouse_permissions_tab(self):
        self.app.draw(self.screen)
        self.assertIn("Permissions", self.screen.row(0))
        self.app.key("\t")
        self.assertEqual(self.app.view, "sessions")
        self.app.key("\t")
        self.assertEqual(self.app.view, "permissions")
        self.app.key(curses.KEY_BTAB)
        self.assertEqual(self.app.view, "sessions")
        self.app.draw(self.screen)
        start, _ = self.app.tab_hits["permissions"]
        with patch("tui.curses.getmouse", return_value=(0, start, 0, 0, curses.BUTTON1_CLICKED)):
            self.app.key(curses.KEY_MOUSE)
        self.assertEqual(self.app.view, "permissions")
        self.app.draw(self.screen)
        self.assertIn("No saved permissions", self.screen.row(2))
        self.app.key("\t")
        self.assertEqual(self.app.view, "tools")
        self.app.key("\t")
        self.assertEqual(self.app.view, "model")
        self.app.key("\t")
        self.assertEqual(self.app.view, "actual")
        self.screen.width = 24
        self.app.draw(self.screen)
        self.assertIn(" P ", self.screen.row(0))

    def test_permission_revocation_is_confirmed_and_scoped(self):
        sid = self.app.session["id"]
        self.store.grant(sid, "example.org", permanent=True)
        self.store.grant(sid, "example.org")
        self.app.submit("/permissions")
        self.app.draw(self.screen)
        self.assertIn("permanent", self.screen.row(2))
        self.assertIn("session", self.screen.row(3))
        self.app.key("r")
        self.app.paste("y")
        self.assertEqual(len(self.store.permissions(sid)), 2)
        self.app.key("n")
        self.assertEqual(len(self.store.permissions(sid)), 2)
        self.app.key("r")
        self.app.key("y")
        self.assertEqual(self.store.permissions(sid), [("example.org", sid)])
        self.assertTrue(self.store.has_permission(sid, "example.org"))
        other = self.store.create_session("system")
        self.assertFalse(self.store.has_permission(other["id"], "example.org"))
        self.app.key("r")
        self.app.key("y")
        self.assertFalse(self.store.has_permission(sid, "example.org"))

    def test_delete_last_session_removes_history_and_session_permissions_only(self):
        sid = self.app.session["id"]
        self.app.session["transcript"].append({"role": "user", "content": "private history"})
        self.store.save_session(self.app.session, archives=[[{"role": "user", "content": "old context"}]])
        self.store.grant(sid, "session.example")
        self.store.grant(sid, "global.example", permanent=True)
        self.app.key("\t")
        self.app.key("d")
        self.app.paste("y")
        self.assertEqual(len(self.store.load_sessions()), 1)
        self.app.key("y")
        self.assertNotEqual(self.app.session["id"], sid)
        self.assertEqual([s["id"] for s in self.store.load_sessions()], [self.app.session["id"]])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM context_archive WHERE session_id=?", (sid,)).fetchone()[0], 0)
        self.assertFalse(self.store.has_permission(self.app.session["id"], "session.example"))
        self.assertTrue(self.store.has_permission(self.app.session["id"], "global.example"))
        reopened = SessionStore(self.store.path)
        try:
            self.assertEqual([s["id"] for s in reopened.load_sessions()], [self.app.session["id"]])
            self.assertEqual(reopened.db.execute("SELECT COUNT(*) FROM context_archive WHERE session_id=?", (sid,)).fetchone()[0], 0)
            self.assertTrue(reopened.has_permission(self.app.session["id"], "global.example"))
        finally:
            reopened.close()

    def test_delete_other_session_can_be_cancelled_and_busy_session_is_protected(self):
        first = self.app.session["id"]
        self.app.new_session()
        second = self.app.session["id"]
        self.app.key("\t")
        self.app.key(curses.KEY_UP)
        self.app.busy.add(first)
        self.app.key("d")
        self.assertIsNone(self.app.confirmation)
        self.assertIn("processing", self.app.notice)
        self.app.busy.remove(first)
        self.app.key("d")
        self.app.key("\t")
        self.assertEqual(self.app.view, "sessions")
        self.app.key("n")
        self.assertEqual(len(self.store.load_sessions()), 2)
        self.app.key("d")
        self.app.key("y")
        self.assertEqual(self.app.session["id"], second)
        self.assertEqual([s["id"] for s in self.store.load_sessions()], [second])

    def test_autocomplete_displays_choices_and_completes_selected_command(self):
        sid = self.app.session["id"]
        self.type_text("/")
        self.app.draw(self.screen)
        self.assertIn("/help", self.screen.row(18))
        self.app.key(curses.KEY_DOWN)
        self.app.key("\t")
        self.assertEqual(self.app.drafts[sid], "/new")
        self.app.key("\n")
        self.assertNotEqual(self.app.session["id"], sid)

    def test_completion_hint_is_on_input_line_and_not_inserted_as_text(self):
        sid = self.app.session["id"]
        self.type_text("/ren")
        self.app.draw(self.screen)
        self.assertIn("ame <name>", self.screen.row(20))
        self.assertEqual(self.app.drafts[sid], "/ren")
        self.app.key("\t")
        self.assertEqual(self.app.drafts[sid], "/rename ")
        self.app.draw(self.screen)
        self.assertIn("<name>", self.screen.row(20))

    def test_revoke_autocomplete_shows_domain_hint(self):
        sid = self.app.session["id"]
        self.type_text("/rev")
        self.app.key("\t")
        self.assertEqual(self.app.drafts[sid], "/revoke ")
        self.app.draw(self.screen)
        self.assertIn("<domain>", self.screen.row(20))

    def test_long_session_names_wrap_in_list_without_clipping(self):
        name = "Un nombre de sesión bastante más largo que veinticinco caracteres"
        self.app.submit("/rename " + name)
        self.app.key("\t")
        self.screen.width = 40
        self.app.draw(self.screen)
        lines = [self.screen.row(row) for row in sorted(self.app.list_rows)]
        text = "".join(lines)
        self.assertIn(name, text)

    @patch("tui.threading.Thread")
    def test_automatic_title_is_not_limited_to_25_characters(self, thread):
        question = "Una consulta cuyo título debe ser mucho más largo de veinticinco caracteres"
        self.app.submit(question)
        self.assertEqual(self.app.session["title"], question)
        self.assertEqual(self.store.load_sessions()[0]["title"], question)

    def test_chat_has_lateral_padding(self):
        self.app.session["transcript"] = [{"role": "assistant", "content": "Respuesta"}]
        self.app.draw(self.screen)
        row = next(i for i in range(3, 21) if "Respuesta" in self.screen.row(i))
        self.assertEqual(self.screen.rows[row][0][0], 2)

    def test_thoughts_open_in_place_and_are_independent(self):
        sid = self.app.session["id"]
        self.app.session["transcript"] = [
            {"role": "assistant", "content": "Primera respuesta", "thoughts": ["Primer pensamiento"]},
            {"role": "assistant", "content": "Segunda respuesta", "thoughts": ["Segundo pensamiento"]},
        ]
        self.app.draw(self.screen)
        self.app.key("\x14")
        self.app.key("\n")
        self.app.draw(self.screen)
        text = "\n".join(self.screen.row(i) for i in range(24))
        self.assertIn("Segundo pensamiento", text)
        self.assertLess(text.index("Segundo pensamiento"), text.index("Segunda respuesta"))
        self.assertNotIn("Primer pensamiento", text)
        self.app.key("\x14")
        self.app.key("\n")
        self.assertIn((sid, 0), self.app.expanded)
        self.assertIn((sid, 1), self.app.expanded)
        self.app.key("\n")
        self.assertNotIn((sid, 0), self.app.expanded)
        self.type_text("hola")
        self.assertNotIn(sid, self.app.thought_focus)
        self.assertEqual(self.app.drafts[sid], "hola")

    def test_mouse_expands_thought_line_and_switches_tabs(self):
        self.app.session["transcript"] = [{"role": "assistant", "content": "Fin", "thoughts": ["Detalle"]}]
        self.app.draw(self.screen)
        row = next(iter(self.app.thought_rows))
        with patch("tui.curses.getmouse", return_value=(0, 0, row, 0, curses.BUTTON1_CLICKED)):
            self.app.key(curses.KEY_MOUSE)
        self.app.draw(self.screen)
        self.assertTrue(any("Detalle" in self.screen.row(i) for i in range(24)))
        with patch("tui.curses.getmouse", return_value=(0, 12, 0, 0, curses.BUTTON1_CLICKED)):
            self.app.key(curses.KEY_MOUSE)
        self.assertEqual(self.app.view, "sessions")

    def test_welcome_card_is_static_and_disappears_with_content(self):
        self.app.draw(self.screen)
        first = "\n".join(self.screen.row(row) for row in range(24))
        self.assertIn("BrainMonkey", first)
        self.assertIn("qwen3:8b", first)
        self.app.draw(self.screen)
        self.assertEqual(first, "\n".join(self.screen.row(row) for row in range(24)))
        self.app.session["transcript"].append({"role": "user", "content": "Hola"})
        self.app.draw(self.screen)
        text = "\n".join(self.screen.row(row) for row in range(24))
        self.assertNotIn("BrainMonkey", text)
        self.assertIn("Hola", text)

    def test_welcome_keeps_input_accessible_at_different_sizes(self):
        for width, height in ((80, 24), (80, 18), (40, 15), (24, 7)):
            with self.subTest(width=width, height=height):
                self.screen.width, self.screen.height = width, height
                self.app.draw(self.screen)
                text = "\n".join(self.screen.row(row) for row in range(height))
                self.assertIn("BrainMonkey", text)
                self.assertIn("❯", text)

    def test_input_has_padding_and_margin_above_footer(self):
        self.app.draw(self.screen)
        input_style = self.app.theme["input"]
        for row in (19, 20, 21):
            self.assertEqual(self.screen.rows[row][0][2], input_style)
        self.assertIn("❯", self.screen.row(20))
        self.assertEqual(self.screen.row(22), "")
        self.assertIn("Tab: tabs", self.screen.row(23))
        self.assertEqual(self.screen.cursor[0], 20)

    def test_compact_terminal_keeps_input_and_footer_usable(self):
        self.screen.height = 7
        self.screen.width = 24
        self.app.draw(self.screen)
        self.assertIn("[C]", self.screen.row(0))
        self.assertIn("❯", self.screen.row(5))
        self.assertIn("Tab:", self.screen.row(6))
        self.assertIn("qwen3:8b", "\n".join(self.screen.row(row) for row in range(2, 5)))

    def test_legacy_thoughts_migrate_to_last_response(self):
        session = self.app.session
        session["transcript"] = [{"role": "assistant", "content": "Respuesta anterior"}]
        session["thoughts"] = ["Razonamiento anterior"]
        self.store.save_session(session)
        restarted = tui.App(self.store)
        restored = next(item for item in restarted.sessions if item["id"] == session["id"])
        self.assertEqual(restored["transcript"][-1]["thoughts"], ["Razonamiento anterior"])
        self.assertEqual(self.store.load_sessions()[0]["transcript"][-1]["thoughts"], ["Razonamiento anterior"])


class FormattingTests(unittest.TestCase):
    @patch.dict("os.environ", {"TERM": "xterm"})
    def test_window_title_is_restored_even_on_error(self):
        output = io.StringIO()
        output.isatty = lambda: True
        with patch("sys.stdout", new=output), self.assertRaises(RuntimeError):
            with tui.window_title():
                raise RuntimeError("error")
        self.assertIn("\033]2;BrainMonkey\033\\", output.getvalue())
        self.assertTrue(output.getvalue().endswith("\033[23;0t"))

    def test_markdown_preserves_links_and_formats_bold_code_and_headings(self):
        lines = fmt.markdown(
            "# Título\n- **Importante**: `valor` y [fuente](https://example.org/a)\n"
            "```python\n  x = 1\n```",
            100,
        )
        text = "\n".join("".join(part for part, _ in line) for line in lines)
        self.assertIn("Título", text)
        self.assertIn("• Importante: valor y fuente (https://example.org/a)", text)
        self.assertIn("    x = 1", text)
        self.assertNotIn("**", text)
        self.assertIn(("Importante", "bold"), lines[1])
        self.assertTrue(any(kind == "link" for line in lines for _, kind in line))

    def test_wide_characters_wrap_without_exceeding_terminal_width(self):
        lines = fmt.plain("ab你好c", 4)
        self.assertEqual(["".join(text for text, _ in line) for line in lines], ["ab你", "好c"])
        self.assertTrue(all(fmt.cells("".join(text for text, _ in line)) <= 4 for line in lines))

    @patch.dict("os.environ", {"NO_COLOR": "1"})
    @patch("tui.curses.start_color")
    def test_no_color_disables_color_initialization(self, start_color):
        theme = tui.make_theme()
        start_color.assert_not_called()
        self.assertTrue(theme["heading"] & curses.A_BOLD)

    @patch.dict("os.environ", {}, clear=True)
    @patch("tui.curses.color_pair", side_effect=lambda i: i << 10)
    @patch("tui.curses.init_pair")
    @patch("tui.curses.start_color")
    @patch("tui.curses.has_colors", return_value=True)
    def test_theme_uses_dark_background_and_distinguishes_roles(self, has_colors, start, init, pair):
        with patch.object(curses, "COLORS", 256, create=True):
            theme = tui.make_theme()
        self.assertIn(((216, 233)), [(call.args[1], call.args[2]) for call in init.call_args_list])
        self.assertIn(((216, 234)), [(call.args[1], call.args[2]) for call in init.call_args_list])
        self.assertNotEqual(theme["body"], theme["input"])


if __name__ == "__main__":
    unittest.main()
