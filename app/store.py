import json
import sqlite3
import hashlib
import logging
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)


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
            columns = {row["name"] for row in db.execute("PRAGMA table_info(meetings)")}
            for name in ("source_sha256", "pending_source_sha256"):
                if name not in columns:
                    db.execute(f"ALTER TABLE meetings ADD COLUMN {name} TEXT")
                db.execute(f"CREATE INDEX IF NOT EXISTS idx_meetings_{name} ON meetings({name})")
            db.execute("UPDATE meetings SET source = 'cloud' WHERE id IN (SELECT meeting_id FROM meeting_external_files)")
            db.execute("""
                DELETE FROM meeting_external_files WHERE meeting_id IN
                (SELECT id FROM meetings WHERE summary IS NULL AND status NOT IN ('ready', 'error'))
            """)
            db.execute("UPDATE meetings SET pending_source_sha256 = NULL")
            db.executemany(
                "INSERT OR IGNORE INTO configuration VALUES (?, ?)", DEFAULTS.items()
            )
            db.execute("""
                UPDATE meetings SET status = CASE WHEN summary IS NOT NULL THEN 'ready' ELSE 'error' END, error = 'Обработка прервана перезапуском.'
                WHERE status NOT IN ('ready', 'error')
            """)
        self.restore_old_hashes()

    def restore_old_hashes(self):
        with self.connect() as db:
            rows = db.execute("""
                SELECT id, audio FROM meetings WHERE status = 'ready'
                AND source_sha256 IS NULL AND audio IS NOT NULL
            """).fetchall()
        media = (self.path.parent / "media").resolve()
        for row in rows:
            path = media / row["audio"]
            if path.suffix.lower() not in (".wav", ".m4a", ".flac", ".ogg", ".webm"):
                continue
            if path.resolve().parent != media:
                continue
            try:
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                with self.connect() as db:
                    db.execute("UPDATE meetings SET source_sha256 = ? WHERE id = ? AND source_sha256 IS NULL",
                               (digest.hexdigest(), row["id"]))
            except OSError:
                logger.warning("meeting=%s unable to recover original hash", row["id"], exc_info=True)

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
            db.execute("INSERT INTO meetings (id, title, status, source) VALUES (?, ?, ?, 'cloud')",
                       (meeting_id, "Новая встреча", "upload"))
            db.execute("INSERT INTO meeting_external_files VALUES (?, ?, ?, ?)",
                       (meeting_id, provider, file_id, source_url))

    def list(self):
        with self.connect() as db:
            rows = db.execute("""
                SELECT id, title, status, source, created_at, summary FROM meetings
                ORDER BY created_at DESC, rowid DESC
            """).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            raw_summary = item.pop("summary")
            summary = json.loads(raw_summary) if raw_summary else None
            content = " ".join(summary.get("content", "").split()) if summary else ""
            item["summary_excerpt"] = content[:160] + ("…" if len(content) > 160 else "") if content else None
            item["created_at"] = item["created_at"].replace(" ", "T") + "Z"
            result.append(item)
        return result

    def create_or_find(self, meeting_id, digest):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT id, title, status, source_sha256, summary FROM meetings
                WHERE status != 'error' AND (source_sha256 = ? OR pending_source_sha256 = ?)
                ORDER BY CASE WHEN source_sha256 = ? AND summary IS NOT NULL THEN 0 ELSE 1 END,
                         created_at DESC, rowid DESC LIMIT 1
            """, (digest, digest, digest)).fetchone()
            if row:
                return {"id": row["id"], "title": row["title"], "status": row["status"],
                        "duplicate": True, "has_result": row["source_sha256"] == digest and row["summary"] is not None}
            db.execute("INSERT INTO meetings (id, title, status, source_sha256) VALUES (?, ?, 'upload', ?)",
                       (meeting_id, "Новая встреча", digest))
            return None

    def set_digest(self, meeting_id, digest, replacement=False):
        field = "pending_source_sha256" if replacement else "source_sha256"
        with self.connect() as db:
            db.execute(f"UPDATE meetings SET {field} = ? WHERE id = ?", (digest, meeting_id))

    def fail_external(self, meeting_id, message):
        with self.connect() as db:
            db.execute("UPDATE meetings SET status = 'error', error = ? WHERE id = ?", (message, meeting_id))
            db.execute("DELETE FROM meeting_external_files WHERE meeting_id = ?", (meeting_id,))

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
            if status == "error":
                db.execute("DELETE FROM meeting_external_files WHERE meeting_id = ?", (meeting_id,))
            if error:
                db.execute("UPDATE meetings SET pending_source_sha256 = NULL WHERE id = ?", (meeting_id,))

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
                UPDATE meetings SET audio = ?, transcript = ?, summary = ?, status = 'ready', error = NULL,
                    source_sha256 = pending_source_sha256, pending_source_sha256 = NULL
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
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT audio, status FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if row is None:
                return None
            if row["status"] not in ("ready", "error"):
                return False
            db.execute("UPDATE request_costs SET meeting_id = NULL WHERE meeting_id = ?", (meeting_id,))
            db.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
            return dict(row)
