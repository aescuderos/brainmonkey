"""Bounded PCM playback for user-enabled plugins."""

import base64
import os
import select
import subprocess
import tempfile
import time


MAX_SECONDS = 600
MAX_BYTES = 60_000_000


class AudioOutput:
    def __init__(self, stop=None):
        self.stop = stop
        self.process = None
        self.errors = None
        self.deadline = time.monotonic() + MAX_SECONDS
        self.total = 0
        self.finished = False

    def check(self):
        if self.stop is not None and self.stop.is_set():
            raise InterruptedError("Audio playback interrupted.")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("Audio exceeded the maximum playback time.")

    def start(self, arguments):
        rate = arguments.get("rate")
        if self.process is not None or type(rate) is not int or not 8000 <= rate <= 48000:
            raise ValueError("Invalid or repeated audio playback request.")
        self.errors = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(
                ["paplay", "--raw", f"--rate={rate}", "--channels=1", "--format=s16le",
                 "--client-name=BrainMonkey"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.errors,
            )
        except OSError:
            self.errors.close()
            self.errors = None
            raise
        os.set_blocking(self.process.stdin.fileno(), False)
        return {"ready": True}

    def write(self, arguments):
        if self.process is None or self.finished:
            raise ValueError("No audio playback is open.")
        encoded = arguments.get("data")
        if not isinstance(encoded, str) or len(encoded) > 80_000:
            raise ValueError("Invalid audio chunk.")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise ValueError("Invalid audio encoding.") from exc
        if not data or len(data) % 2 or self.total + len(data) > MAX_BYTES:
            raise ValueError("Invalid or excessive audio data.")
        self.total += len(data)
        remaining = memoryview(data)
        while remaining:
            self.check()
            if self.process.poll() is not None:
                self._error()
            if select.select([], [self.process.stdin], [], 0.2)[1]:
                try:
                    remaining = remaining[os.write(self.process.stdin.fileno(), remaining):]
                except BrokenPipeError:
                    self._error()
        return {"written": len(data)}

    def _error(self):
        self.errors.seek(0)
        error = self.errors.read(1000).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Audio playback failed: {error or 'player exited unexpectedly'}")

    def finish(self):
        if self.process is None or self.finished or not self.total:
            raise ValueError("Audio playback is incomplete.")
        self.process.stdin.close()
        self.process.stdin = None
        while self.process.poll() is None:
            self.check()
            time.sleep(0.1)
        self.finished = True
        if self.process.returncode:
            self._error()
        return {"played": True}

    def close(self):
        if self.process is None:
            return
        if self.process.stdin is not None:
            self.process.stdin.close()
            self.process.stdin = None
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
        self.errors.close()
