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
            """)
            db.executemany(
                "INSERT OR IGNORE INTO configuration VALUES (?, ?)", DEFAULTS.items()
            )
            db.execute("""
                UPDATE meetings SET status = 'error', error = 'Обработка прервана перезапуском.'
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

    def list(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT id, title, status FROM meetings ORDER BY created_at DESC, rowid DESC
            """)]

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

    def rename(self, meeting_id, title):
        with self.connect() as db:
            return db.execute("UPDATE meetings SET title = ?, renamed = 1 WHERE id = ?",
                              (title, meeting_id)).rowcount

    def delete(self, meeting_id):
        with self.connect() as db:
            db.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
