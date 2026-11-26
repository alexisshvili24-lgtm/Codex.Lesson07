import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


DEFAULTS = {
    "provider": "polza",
    "api_key": "",
    "stt_model": "ai-sage/gigaam-v3",
    "review_model": "deepseek/deepseek-v4.1-flash-1017",
    "summary_model": "deepseek/deepseek-v4.1-flash-1017",
    "google_folder_url": "",
    "yandex_folder_url": "",
    "summary_prompt": "Кратко изложи содержание встречи, выдели решения, задачи и открытые вопросы. Не выдумывай факты.",
    "review_prompt": "Найди вероятные ошибки распознавания и предложи точечные исправления с обоснованием.",
}


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS configuration (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS request_costs (
                    meeting_id TEXT,
                    amount_units INTEGER,
                    operation TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meetings (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'upload',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    status TEXT NOT NULL,
                    error TEXT,
                    audio TEXT,
                    transcript TEXT,
                    summary TEXT,
                    renamed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS meeting_external_files (
                    meeting_id TEXT PRIMARY KEY NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    provider TEXT NOT NULL CHECK (provider IN ('google', 'yandex')),
                    file_id TEXT NOT NULL CHECK (file_id <> ''),
                    source_url TEXT NOT NULL,
                    UNIQUE (provider, file_id)
                );
            """)
            db.executemany(
                "INSERT OR IGNORE INTO configuration VALUES (?, ?)", DEFAULTS.items()
            )
            db.execute("""
                UPDATE meetings SET status = CASE WHEN summary IS NOT NULL THEN 'ready' ELSE 'error' END, error = 'Обработка прервана перезапуском.'
                WHERE status NOT IN ('ready', 'error')
            """)

    def config(self):
        with self.connect() as db:
            return dict(db.execute("SELECT key, value FROM configuration").fetchall())

    def save_config(self, values):
        with self.connect() as db:
            db.executemany("UPDATE configuration SET value = ? WHERE key = ?",
                           [(value, key) for key, value in values.items()])

    def create(self, meeting_id):
        with self.connect() as db:
            db.execute("INSERT INTO meetings (id, title, status) VALUES (?, ?, ?)",
                       (meeting_id, "Новая встреча", "upload"))

    def create_external(self, meeting_id, provider, file_id, source_url):
        with self.connect() as db:
            db.execute("INSERT INTO meetings (id, title, status) VALUES (?, ?, ?)",
                       (meeting_id, "Новая встреча", "upload"))
            db.execute("INSERT INTO meeting_external_files VALUES (?, ?, ?, ?)",
                       (meeting_id, provider, file_id, source_url))

    def list(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT id, title, status FROM meetings ORDER BY created_at DESC, rowid DESC
            """)]

    def used_external_files(self):
        with self.connect() as db:
            return {tuple(row) for row in db.execute("SELECT provider, file_id FROM meeting_external_files")}

    def get(self, meeting_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["summary"] = json.loads(result["summary"]) if result["summary"] else None
        return result

    def stage(self, meeting_id, status, error=None):
        with self.connect() as db:
            db.execute("UPDATE meetings SET status = ?, error = ? WHERE id = ?",
                       (status, error, meeting_id))

    def set_audio(self, meeting_id, name):
        with self.connect() as db:
            db.execute("UPDATE meetings SET audio = ? WHERE id = ?", (name, meeting_id))

    def set_transcript(self, meeting_id, transcript):
        with self.connect() as db:
            db.execute("UPDATE meetings SET transcript = ? WHERE id = ?", (transcript, meeting_id))

    def finish(self, meeting_id, summary):
        with self.connect() as db:
            db.execute("""
                UPDATE meetings SET summary = ?, status = 'ready',
                    title = CASE WHEN renamed = 0 THEN ? ELSE title END
                WHERE id = ?
            """, (json.dumps(summary, ensure_ascii=False), summary["title"], meeting_id))

    def begin_replacement(self, meeting_id):
        with self.connect() as db:
            return db.execute(
                "UPDATE meetings SET status = 'upload', error = NULL WHERE id = ? AND status = 'ready'",
                (meeting_id,),
            ).rowcount

    def finish_replacement(self, meeting_id, audio, transcript, summary):
        with self.connect() as db:
            db.execute("""
                UPDATE meetings SET audio = ?, transcript = ?, summary = ?, status = 'ready', error = NULL
                WHERE id = ?
            """, (audio, transcript, json.dumps(summary, ensure_ascii=False), meeting_id))

    def begin_edit(self, meeting_id, original):
        with self.connect() as db:
            return db.execute(
                "UPDATE meetings SET status = 'summary', error = NULL WHERE id = ? AND status = 'ready' AND transcript = ?",
                (meeting_id, original)).rowcount

    def complete_edit(self, meeting_id, transcript, summary):
        with self.connect() as db:
            db.execute("UPDATE meetings SET transcript = ?, summary = ?, status = 'ready', error = NULL WHERE id = ?",
                       (transcript, json.dumps(summary, ensure_ascii=False), meeting_id))

    def record_cost(self, meeting_id, operation, units):
        with self.connect() as db:
            db.execute("INSERT INTO request_costs (meeting_id, amount_units, operation) VALUES (?, ?, ?)",
                       (meeting_id, units, operation))

    def costs(self, meeting_id=None):
        with self.connect() as db:
            sql = "SELECT COALESCE(SUM(amount_units), 0), COUNT(*) - COUNT(amount_units) FROM request_costs"
            params = ()
            if meeting_id is not None:
                sql += " WHERE meeting_id = ?"
                params = (meeting_id,)
            units, unknown = db.execute(sql, params).fetchone()
        return {"units": str(units), "unknown": unknown}

    def rename(self, meeting_id, title):
        with self.connect() as db:
            return db.execute("UPDATE meetings SET title = ?, renamed = 1 WHERE id = ?",
                              (title, meeting_id)).rowcount

    def delete(self, meeting_id):
        with self.connect() as db:
            db.execute("UPDATE request_costs SET meeting_id = NULL WHERE meeting_id = ?", (meeting_id,))
            db.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
