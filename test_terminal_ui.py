import fcntl
import json
import os
import pty
import select
import sqlite3
import struct
import subprocess
import tempfile
import termios
import time
import unittest


class TerminalTests(unittest.TestCase):
    def test_welcome_is_responsive_without_graphics(self):
        with tempfile.TemporaryDirectory() as state:
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor", XDG_STATE_HOME=state)
            env.pop("NO_COLOR", None)
            env.pop("KITTY_WINDOW_ID", None)
            env.pop("TERM_PROGRAM", None)
            process = subprocess.Popen(
                ["python3", "-u", "-c", "import tui; tui.main()"],
                stdin=slave, stdout=slave, stderr=slave, env=env,
            )
            os.close(slave)
            output = bytearray()

            def read_until(deadline, condition):
                while time.monotonic() < deadline and not condition():
                    if select.select([master], [], [], 0.1)[0]:
                        try:
                            output.extend(os.read(master, 65536))
                        except OSError:
                            break

            try:
                read_until(time.monotonic() + 8, lambda: b"Tab: tabs" in output)
                self.assertIn(b"BrainMonkey", output)
                self.assertIn(b"Tab: tabs", output)
                read_until(time.monotonic() + 0.4, lambda: False)
                self.assertNotIn("▀".encode(), output)
                self.assertNotIn(b"\x1b_G", output)
                os.write(master, b"/quit\n")
                read_until(time.monotonic() + 8, lambda: process.poll() is not None)
                self.assertEqual(process.wait(timeout=2), 0)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                os.close(master)

    def test_local_file_and_pdf_permissions_in_terminal(self):
        stub = """
import os, qwen_cli, tui
def chat(messages, tools=None, **kwargs):
    if messages[-1]['role'] == 'user':
        return {'role': 'assistant', 'tool_calls': [
            {'function': {'name': 'leer_archivo', 'arguments': {'ruta': os.environ['SOURCE']}}}
        ]}
    if messages[-1].get('tool_name') == 'leer_archivo':
        return {'role': 'assistant', 'tool_calls': [
            {'function': {'name': 'gestionar_pdf', 'arguments': {
                'accion': 'crear', 'destino': os.environ['DESTINATION'], 'texto': 'Hello PDF'}}}
        ]}
    return {'role': 'assistant', 'content': 'Created successfully'}
qwen_cli.chat = chat
tui.main()
"""
        with tempfile.TemporaryDirectory() as state:
            source = os.path.join(state, "source.txt")
            destination = os.path.join(state, "created.pdf")
            with open(source, "w", encoding="utf-8") as file:
                file.write("local contents")
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
            env = dict(os.environ, TERM="xterm-256color", XDG_STATE_HOME=state,
                       SOURCE=source, DESTINATION=destination)
            process = subprocess.Popen(
                ["python3", "-u", "-c", stub], stdin=slave, stdout=slave, stderr=slave, env=env,
            )
            os.close(slave)
            output = bytearray()

            def wait_for(needle):
                deadline = time.monotonic() + 8
                while needle not in output and time.monotonic() < deadline:
                    if select.select([master], [], [], 0.2)[0]:
                        try:
                            output.extend(os.read(master, 16384))
                        except OSError:
                            break
                self.assertIn(needle, output, output[-1500:].decode(errors="replace"))

            try:
                wait_for(b"Tab: tabs")
                os.write(master, b"Create a PDF\n")
                wait_for(source.encode())
                wait_for(b"Local file [y/n]")
                self.assertFalse(os.path.exists(destination))
                os.write(master, b"y")
                wait_for(destination.encode())
                self.assertFalse(os.path.exists(destination))
                os.write(master, b"y")
                wait_for(b"Created successfully")
                self.assertTrue(os.path.isfile(destination))
                os.write(master, b"/quit\n")
                process.wait(timeout=8)
                self.assertEqual(process.returncode, 0)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                os.close(master)

    def test_bracketed_paste_and_hyperlink_in_terminal(self):
        stub = """
import curses, json, os, queue, tui
from session_store import SessionStore
store = SessionStore()
app = tui.App(store)
original = app.paste
answers = queue.Queue()
calls = 0
def paste(text):
    global calls
    original(text)
    calls += 1
    sid = app.session['id']
    os.write(int(os.environ['REPORT_FD']), (json.dumps({
        'draft': app.drafts.get(sid, ''), 'pending_empty': answers.empty(), 'notice': app.notice
    }) + '\\n').encode())
    if calls == 1:
        app.pending[sid] = ('example.org', 'https://example.org', answers)
app.paste = paste
curses.wrapper(app.run)
store.close()
"""
        with tempfile.TemporaryDirectory() as state:
            master, slave = pty.openpty()
            read_fd, write_fd = os.pipe()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
            env = dict(os.environ, TERM="xterm-256color", XDG_STATE_HOME=state, REPORT_FD=str(write_fd))
            process = subprocess.Popen(
                ["python3", "-u", "-c", stub], stdin=slave, stdout=slave, stderr=slave,
                env=env, pass_fds=(write_fd,),
            )
            os.close(slave)
            os.close(write_fd)
            output = bytearray()

            def wait_for(needle):
                deadline = time.monotonic() + 5
                while needle not in output and time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        output.extend(os.read(master, 16384))
                self.assertIn(needle, output)

            def paste_and_read(content):
                os.write(master, b"\x1b[200~" + content + b"\x1b[201~")
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    ready = select.select([read_fd, master], [], [], 0.1)[0]
                    if master in ready:
                        output.extend(os.read(master, 16384))
                    if read_fd in ready:
                        return json.loads(os.read(read_fd, 4096))
                self.fail("No se procesó el pegado")

            try:
                wait_for(b"\x1b[?2004h")
                wait_for(b"\x1b]8;;https://aescuderos.rocks\x1b\\")
                result = paste_and_read(b"hello\n/exit\n")
                self.assertEqual(result["draft"], "hello /exit ")
                result = paste_and_read(b"3\n")
                self.assertTrue(result["pending_empty"])
                self.assertIn("Cannot paste", result["notice"])
                os.write(master, b"n" + b"\x7f" * len("hello /exit ") + b"/quit\n")
                process.wait(timeout=5)
                while select.select([master], [], [], 0.1)[0]:
                    try:
                        output.extend(os.read(master, 16384))
                    except OSError:
                        break
                self.assertEqual(process.returncode, 0)
                self.assertIn(b"\x1b[?2004l", output)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                os.close(master)
                os.close(read_fd)

    def test_sessions_permission_and_thinking_in_terminal(self):
        stub = """
import json, qwen_cli, tui, web_reader
qwen_cli.installed_models = lambda: ['qwen3:8b', 'qwen3:14b', 'qwen3:32b']
def chat(messages, tools=None, **kwargs):
    if messages[-1]['role'] == 'user':
        return {'role': 'assistant', 'tool_calls': [
            {'function': {'name': 'preguntar_usuario', 'arguments': {'pregunta': 'Which country?'}}}
        ]}
    if messages[-1].get('tool_name') == 'preguntar_usuario':
        assert json.loads(messages[-1]['content'])['respuesta'] == 'Spain'
        return {'role': 'assistant', 'tool_calls': [
            {'function': {'name': 'leer_pagina', 'arguments': {'url': 'https://example.org/page'}}}
        ]}
    return {'role': 'assistant', 'content': 'Respuesta verificada', 'thinking': 'Leí la página.'}
def read_page(url, authorize):
    if not authorize('example.org', url):
        raise PermissionError('denegado')
    return {'url': url, 'content': 'Contenido de prueba', 'truncated': False}
qwen_cli.chat = chat
web_reader.read_page = read_page
tui.main()
"""
        with tempfile.TemporaryDirectory() as state:
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
            env = dict(os.environ, TERM="xterm-256color", XDG_STATE_HOME=state)
            process = subprocess.Popen(
                ["python3", "-u", "-c", stub],
                stdin=slave, stdout=slave, stderr=slave, env=env,
            )
            os.close(slave)
            output = bytearray()

            def wait_for(needle):
                deadline = time.monotonic() + 8
                while needle not in output and time.monotonic() < deadline:
                    if select.select([master], [], [], 0.2)[0]:
                        try:
                            output.extend(os.read(master, 16384))
                        except OSError:
                            break
                self.assertIn(needle, output, output[-1500:].decode(errors="replace"))

            try:
                wait_for(b"\x1b]2;BrainMonkey\x1b\\")
                wait_for(b"Getting started")
                wait_for(b"Tab: tabs")
                os.write(master, "lee una página\n".encode())
                wait_for(b"Which country?")
                wait_for(b"Esc: skip")
                os.write(master, b"Spain\n")
                wait_for(b"Permission required")
                os.write(master, b"2")
                wait_for(b"Respuesta verificada")
                os.write(master, b"\x14\n")
                wait_for("Leí la página.".encode())
                os.write(master, b"/new\n")
                wait_for(b"New session created.")
                os.write(master, b"\t")
                wait_for(b"Enter: open")
                os.write(master, b"\x1bOA\n")
                wait_for(b"Tab: tabs")
                os.write(master, b"\t\t")
                wait_for("example.org · session".encode())
                os.write(master, b"ry\t")
                wait_for(b"Read web pages")
                os.write(master, b" \t")
                wait_for(b"qwen3:14b")
                os.write(master, b"\x1bOB\n")
                wait_for(b"qwen3:14b selected")
                os.write(master, b"\t")
                os.write(master, b"/rename investigacion\n")
                wait_for(b"investigacion")
                os.write(master, b"\t\x1bOBdy\t\t\t\t/quit\n")
                process.wait(timeout=8)
                while select.select([master], [], [], 0.2)[0]:
                    try:
                        output.extend(os.read(master, 16384))
                    except OSError:
                        break
                self.assertEqual(process.returncode, 0)
                self.assertIn(b"\x1b[23;0t", output)
                with sqlite3.connect(os.path.join(state, "qwen-cli", "sessions.sqlite3")) as db:
                    rows = db.execute("SELECT id, transcript, title FROM sessions ORDER BY rowid").fetchall()
                    self.assertEqual(len(rows), 1)
                    permissions = db.execute("SELECT scope, domain FROM permissions").fetchall()
                    tool_settings = db.execute("SELECT enabled FROM tool_settings WHERE name='buscar_web'").fetchone()
                    model = db.execute("SELECT value FROM app_settings WHERE name='model'").fetchone()
                self.assertEqual(permissions, [])
                self.assertEqual(tool_settings, (0,))
                self.assertEqual(model, ("qwen3:14b",))
                self.assertEqual(rows[0][2], "investigacion")
                self.assertTrue(any(
                    entry["content"] == "Respuesta verificada" for entry in json.loads(rows[0][1])
                ))
                self.assertIn({"role": "user", "content": "Spain"}, json.loads(rows[0][1]))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                os.close(master)

    def test_terminal_mouse_and_page_scroll_after_reaching_top(self):
        stub = """
import curses, os, tui
from session_store import SessionStore
store = SessionStore()
app = tui.App(store)
app.session['transcript'] = [{'role': 'assistant', 'content': '\\n'.join('line %s' % i for i in range(60))}]
original = app.key
def key(value):
    result = original(value)
    os.write(int(os.environ['REPORT_FD']), ('%d\\n' % app.scroll.get(app.session['id'], 0)).encode())
    return result
app.key = key
curses.wrapper(app.run)
store.close()
"""
        with tempfile.TemporaryDirectory() as state:
            master, slave = pty.openpty()
            read_fd, write_fd = os.pipe()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
            env = dict(os.environ, TERM="xterm-256color", XDG_STATE_HOME=state, REPORT_FD=str(write_fd))
            process = subprocess.Popen(
                ["python3", "-u", "-c", stub], stdin=slave, stdout=slave, stderr=slave,
                env=env, pass_fds=(write_fd,),
            )
            os.close(slave)
            os.close(write_fd)

            def send_and_read(sequence):
                os.write(master, sequence)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    ready = select.select([read_fd, master], [], [], 0.2)[0]
                    if master in ready:
                        os.read(master, 16384)
                    if read_fd in ready:
                        return int(os.read(read_fd, 100).strip())
                self.fail("No se recibió el evento de terminal")

            try:
                output = bytearray()
                deadline = time.monotonic() + 5
                while b"[ Current ]" not in output and time.monotonic() < deadline:
                    if select.select([master], [], [], 0.2)[0]:
                        output.extend(os.read(master, 16384))
                self.assertIn(b"[ Current ]", output)
                self.assertIn(b"\x1b[?1006;1000h", output)
                self.assertEqual(send_and_read(b"\x1b[<64;10;10M"), 3)
                self.assertEqual(send_and_read(b"\x1b[<65;10;10M"), 0)
                self.assertEqual(send_and_read(b"\x1bOA"), 0)
                self.assertEqual(send_and_read(b"\x1bOB"), 0)
                self.assertEqual(send_and_read(b"\x07"), 0)
                self.assertEqual(send_and_read(b"\x07"), 0)
                self.assertEqual(send_and_read(b"\x1b[<64;10;10M"), 3)
                self.assertEqual(send_and_read(b"\x1b[<65;10;10M"), 0)
                offsets = [send_and_read(b"\x1b[5~") for _ in range(16)]
                self.assertEqual(offsets[-1], offsets[-2])
                self.assertLess(send_and_read(b"\x1b[6~"), offsets[-1])
                os.write(master, b"/quit\n")
                process.wait(timeout=5)
                self.assertEqual(process.returncode, 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                os.close(master)
                os.close(read_fd)


if __name__ == "__main__":
    unittest.main()
