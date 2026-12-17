import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import audio_output
import qwen_cli as cli


class SpeechTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = str(self.root) + os.pathsep + os.environ.get("PATH", "")
        self.player = self.root / "paplay"
        self.audio = self.root / "captured.pcm"

    def fake_player(self, code):
        self.player.write_text("#!/usr/bin/python3\n" + code, encoding="utf-8")
        self.player.chmod(0o700)

    def capture_player(self):
        self.fake_player(
            "import os, sys\n"
            "with open(os.environ['AUDIO'], 'wb') as output:\n"
            "    output.write(sys.stdin.buffer.read())\n"
        )

    def test_piper_synthesizes_spanish_and_english_without_external_models(self):
        self.capture_player()
        cases = [
            "Hola, hemos buscado varias fuentes para responder a vuestra consulta.",
            "Hello, we have searched several sources to answer your question.",
        ]
        with patch.dict(os.environ, {"PATH": self.path, "AUDIO": str(self.audio)}):
            for text in cases:
                with self.subTest(text=text):
                    self.assertIsNone(cli.speak_response(text))
                    self.assertGreater(self.audio.stat().st_size, 1000)

    def test_fallback_language_and_engine_are_packaged(self):
        self.capture_player()
        with patch.dict(os.environ, {"PATH": self.path, "AUDIO": str(self.audio)}), \
                patch("qwen_cli.locale.getlocale", return_value=("fr_FR", "UTF-8")):
            result = cli.speak_response("Oui")
        self.assertIn("used system language fr", result)
        self.assertIn("bundled eSpeak NG", result)
        self.assertGreater(self.audio.stat().st_size, 1000)

    def test_playback_errors_and_limits_are_explicit(self):
        self.fake_player("import sys\nprint('audio unavailable', file=sys.stderr)\nsys.exit(1)\n")
        with patch.dict(os.environ, {"PATH": self.path}), \
                patch("qwen_cli.locale.getlocale", return_value=("fr_FR", "UTF-8")):
            with self.assertRaisesRegex(RuntimeError, "audio unavailable"):
                cli.speak_response("Oui")
        with self.assertRaisesRegex(ValueError, "speech limit"):
            cli.speak_response("x" * 12001)

    def test_timeout_and_cancellation_stop_playback(self):
        self.fake_player("import time\ntime.sleep(10)\n")
        with patch.dict(os.environ, {"PATH": self.path}), \
                patch("qwen_cli.locale.getlocale", return_value=("fr_FR", "UTF-8")), \
                patch("audio_output.MAX_SECONDS", 0.1):
            with self.assertRaisesRegex(TimeoutError, "maximum playback time"):
                cli.speak_response("Oui")
        stop = threading.Event()
        stop.set()
        with patch("audio_output.subprocess.Popen") as popen:
            self.assertIsNone(cli.speak_response("Hello world", stop))
        popen.assert_not_called()

    def test_audio_broker_rejects_repeated_start(self):
        self.fake_player("import sys\nsys.stdin.buffer.read()\n")
        with patch.dict(os.environ, {"PATH": self.path}):
            output = audio_output.AudioOutput()
            try:
                output.start({"rate": 22050})
                with self.assertRaisesRegex(ValueError, "repeated"):
                    output.start({"rate": 22050})
            finally:
                output.close()

    def test_cancellation_stops_an_active_player(self):
        pid_file = self.root / "player.pid"
        self.fake_player(
            "import os, time\n"
            "open(os.environ['PLAYER_PID'], 'w').write(str(os.getpid()))\n"
            "time.sleep(20)\n"
        )
        stop = threading.Event()

        def cancel_when_started():
            deadline = time.monotonic() + 15
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            stop.set()

        thread = threading.Thread(target=cancel_when_started)
        with patch.dict(os.environ, {"PATH": self.path, "PLAYER_PID": str(pid_file)}), \
                patch("qwen_cli.locale.getlocale", return_value=("fr_FR", "UTF-8")):
            thread.start()
            try:
                self.assertIsNone(cli.speak_response("Oui", stop))
            finally:
                thread.join(timeout=16)
        self.assertTrue(pid_file.exists(), "player did not start")
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)


if __name__ == "__main__":
    unittest.main()
