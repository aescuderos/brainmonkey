"""Persistent local conversations and domain permissions."""

import json
import os
import sqlite3
import uuid
from pathlib import Path


DEFAULT_TITLE = "New session"


def session_code(session_id):
    return "#" + session_id[:8]


class SessionStore:
    def __init__(self, path=None):
        if path is None:
            root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
            directory = root / "qwen-cli"
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = directory / "sessions.sqlite3"
        self.path = Path(path)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                messages TEXT NOT NULL,
                transcript TEXT NOT NULL,
                thoughts TEXT NOT NULL,
                in_progress INTEGER NOT NULL DEFAULT 0,
                input_history TEXT
            );
            CREATE TABLE IF NOT EXISTS permissions (
                scope TEXT NOT NULL,
                domain TEXT NOT NULL,
                PRIMARY KEY (scope, domain)
            );
            CREATE TABLE IF NOT EXISTS context_archive (
                id INTEGER PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                messages TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tool_settings (
                name TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
            );
            CREATE TABLE IF NOT EXISTS app_settings (
                name TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(sessions)")}
        if "in_progress" not in columns:
            self.db.execute("ALTER TABLE sessions ADD COLUMN in_progress INTEGER NOT NULL DEFAULT 0")
        if "input_history" not in columns:
            self.db.execute("ALTER TABLE sessions ADD COLUMN input_history TEXT")
        self.db.commit()

    def close(self):
        self.db.close()

    def create_session(self, system):
        session = self._new_session(system)
        with self.db:
            self._insert_session(session)
        return session

    def _new_session(self, system):
        for _ in range(16):
            session_id = uuid.uuid4().hex
            if not self.db.execute("SELECT 1 FROM sessions WHERE substr(id, 1, 8)=?", (session_id[:8],)).fetchone():
                return {
                    "id": session_id,
                    "title": session_code(session_id),
                    "messages": [{"role": "system", "content": system}],
                    "transcript": [],
                    "thoughts": [],
                    "in_progress": False,
                    "input_history": [],
                }
        raise RuntimeError("Could not generate a unique session code.")

    def _insert_session(self, session):
        self.db.execute(
            "INSERT INTO sessions (id, title, messages, transcript, thoughts, in_progress, input_history) VALUES (?, ?, ?, ?, ?, ?, ?)",
            self._values(session),
        )

    def delete_session(self, session_id, *, replacement_system=None):
        if not session_id:
            raise ValueError("A session ID is required.")
        replacement = self._new_session(replacement_system) if replacement_system is not None else None
        with self.db:
            if replacement:
                self._insert_session(replacement)
            self.db.execute("DELETE FROM context_archive WHERE session_id=?", (session_id,))
            self.db.execute("DELETE FROM permissions WHERE scope=?", (session_id,))
            deleted = self.db.execute("DELETE FROM sessions WHERE id=?", (session_id,))
            if deleted.rowcount != 1:
                raise ValueError("Session not found.")
        return replacement

    @staticmethod
    def _values(session):
        return (
            session["id"], session["title"],
            json.dumps(session["messages"], ensure_ascii=False),
            json.dumps(session["transcript"], ensure_ascii=False),
            json.dumps(session["thoughts"], ensure_ascii=False),
            int(session["in_progress"]),
            json.dumps(session["input_history"], ensure_ascii=False),
        )

    def save_session(self, session, archives=()):
        with self.db:
            self.db.execute(
                "UPDATE sessions SET title=?, messages=?, transcript=?, thoughts=?, in_progress=?, input_history=? WHERE id=?",
                (*self._values(session)[1:], session["id"]),
            )
            for messages in archives:
                self.db.execute(
                    "INSERT INTO context_archive (session_id, messages) VALUES (?, ?)",
                    (session["id"], json.dumps(messages, ensure_ascii=False)),
                )

    def load_sessions(self):
        rows = self.db.execute(
            "SELECT id, title, messages, transcript, thoughts, in_progress, input_history FROM sessions ORDER BY rowid"
        )
        return [{
            "id": row[0],
            "title": row[1],
            "messages": json.loads(row[2]),
            "transcript": json.loads(row[3]),
            "thoughts": json.loads(row[4]),
            "in_progress": bool(row[5]),
            "input_history": (json.loads(row[6]) if row[6] is not None else
                              [item["content"] for item in json.loads(row[3])
                               if item.get("role") == "user" and isinstance(item.get("content"), str)]),
        } for row in rows]

    def has_permission(self, session_id, domain):
        return self.db.execute(
            "SELECT 1 FROM permissions WHERE domain=? AND scope IN (?, '') LIMIT 1",
            (domain, session_id),
        ).fetchone() is not None

    def grant(self, session_id, domain, permanent=False):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO permissions (scope, domain) VALUES (?, ?)",
                ("" if permanent else session_id, domain),
            )

    def revoke(self, session_id, domain):
        with self.db:
            self.db.execute(
                "DELETE FROM permissions WHERE domain=? AND scope IN (?, '')",
                (domain, session_id),
            )

    def revoke_scope(self, scope, domain):
        with self.db:
            self.db.execute("DELETE FROM permissions WHERE domain=? AND scope=?", (domain, scope))

    def permissions(self, session_id):
        return self.db.execute(
            "SELECT domain, scope FROM permissions WHERE scope IN (?, '') ORDER BY domain, scope",
            (session_id,),
        ).fetchall()

    def tool_settings(self):
        return {name: bool(enabled) for name, enabled in self.db.execute("SELECT name, enabled FROM tool_settings")}

    def set_tool_enabled(self, name, enabled):
        with self.db:
            self.db.execute(
                "INSERT INTO tool_settings (name, enabled) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled",
                (name, int(enabled)),
            )

    def plugin_digests(self):
        prefix = "plugin_digest:"
        return {name[len(prefix):]: value for name, value in self.db.execute(
            "SELECT name, value FROM app_settings WHERE name LIKE 'plugin_digest:%'"
        )}

    def set_plugin_enabled(self, name, enabled, digest):
        with self.db:
            self.db.execute(
                "INSERT INTO tool_settings (name, enabled) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled",
                (name, int(enabled)),
            )
            self.db.execute(
                "INSERT INTO app_settings (name, value) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                ("plugin_digest:" + name, digest),
            )

    def selected_model(self, default):
        row = self.db.execute("SELECT value FROM app_settings WHERE name='model'").fetchone()
        return row[0] if row else default

    def set_selected_model(self, model):
        with self.db:
            self.db.execute(
                "INSERT INTO app_settings (name, value) VALUES ('model', ?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (model,),
            )
