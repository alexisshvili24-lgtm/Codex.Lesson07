import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import unquote

import httpx
from fastapi.testclient import TestClient

from app.main import create_app
from app.pipeline import Polza


TRANSCRIPT = "Обсудили запуск проекта."
SUMMARY = {
    "title": "План встречи", "content": "Обсудили запуск проекта.",
    "decisions": ["Начать Lite"], "tasks": [], "open_questions": [],
}


class LiteTests(unittest.TestCase):
    def setUp(self):
        temp_root = Path(".test-data")
        temp_root.mkdir(exist_ok=True)
        self.directory = Path(self.enterContext(TemporaryDirectory(dir=temp_root))).resolve()
        self.app = create_app(self.directory)
        self.client = self.enterContext(TestClient(self.app))

    def set_key(self):
        settings = self.client.get("/api/settings").json()
        settings.pop("has_api_key")
        settings.pop("cost")
        settings.update(api_key="test-key", stt_model="test/stt", summary_model="test/llm")
        return self.client.put("/api/settings", json=settings).json()

    def upload(self, content, format="mp4"):
        return self.client.post("/api/meetings", params={"format": format}, content=content,
                                headers={"Content-Type": "application/octet-stream"})

    def test_duplicate_upload_and_retry_after_failure(self):
        self.set_key()
        with patch("app.main.process") as processing:
            first = self.upload(b"same bytes", "mp3")
            self.assertEqual(first.status_code, 202)
            duplicate = self.upload(b"same bytes", "wav")
            self.assertEqual(duplicate.status_code, 200)
            self.assertEqual(duplicate.json()["id"], first.json()["id"])
            self.assertTrue(duplicate.json()["duplicate"])
            self.assertEqual(processing.call_count, 1)
            from app.store import Store
            store = Store(self.directory / "meetings.sqlite3")
            store.stage(first.json()["id"], "error", "failed")
            retry = self.upload(b"same bytes", "mp3")
            self.assertEqual(retry.status_code, 202)
            self.assertEqual(processing.call_count, 2)

    def test_atomic_duplicate_and_replacement_digest(self):
        from concurrent.futures import ThreadPoolExecutor
        from uuid import uuid4
        from app.store import Store
        store = Store(self.directory / "meetings.sqlite3")
        digest = "a" * 64
        ids = [str(uuid4()), str(uuid4())]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda key: store.create_or_find(key, digest), ids))
        self.assertEqual(sum(result is None for result in results), 1)
        existing = next(result["id"] for result in results if result is not None)
        store.finish(existing, SUMMARY)
        self.assertTrue(store.begin_replacement(existing))
        store.set_digest(existing, "b" * 64, True)
        store.stage(existing, "ready", "failed")
        self.assertEqual(store.get(existing)["source_sha256"], digest)
        self.assertIsNone(store.get(existing)["pending_source_sha256"])
        self.assertTrue(store.begin_replacement(existing))
        store.set_digest(existing, "b" * 64, True)
        store.finish_replacement(existing, "replacement.mp3", TRANSCRIPT, SUMMARY)
        self.assertEqual(store.get(existing)["source_sha256"], "b" * 64)

    def test_ready_duplicate_delete_and_edit_preserve_digest(self):
        from app.store import Store
        self.set_key()
        store = Store(self.directory / "meetings.sqlite3")
        with patch("app.main.process") as processing:
            first = self.upload(b"unique test audio", "mp3")
            identifier = first.json()["id"]
            store.set_transcript(identifier, TRANSCRIPT)
            store.finish(identifier, SUMMARY)
            digest = store.get(identifier)["source_sha256"]
            duplicate = self.upload(b"unique test audio", "wav")
            self.assertEqual(duplicate.status_code, 200)
            self.assertEqual(duplicate.json()["id"], identifier)
            self.assertTrue(duplicate.json()["has_result"])
            self.assertEqual(processing.call_count, 1)
            with patch.object(Polza, "summarize", return_value=SUMMARY):
                edited = self.client.post(f"/api/meetings/{identifier}/transcript",
                                          json={"original": TRANSCRIPT, "transcript": "исправлено"})
            self.assertEqual(edited.status_code, 200)
            self.assertEqual(store.get(identifier)["source_sha256"], digest)
            self.assertEqual(self.client.delete(f"/api/meetings/{identifier}").status_code, 204)
            self.assertEqual(self.upload(b"unique test audio", "mp3").status_code, 202)
            self.assertEqual(processing.call_count, 2)

    def test_concurrent_http_uploads_create_only_one_meeting(self):
        from concurrent.futures import ThreadPoolExecutor
        self.set_key()
        headers = {"Content-Type": "application/octet-stream"}
        with patch("app.main.process") as processing:
            def upload_one(_):
                return self.client.post("/api/meetings?format=mp3", content=b"concurrent",
                                        headers=headers)
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(upload_one, range(2)))
            self.assertEqual(sorted(response.status_code for response in responses), [200, 202])
            self.assertEqual(responses[0].json()["id"], responses[1].json()["id"])
            self.assertEqual(processing.call_count, 1)
            self.assertEqual(len(self.client.get("/api/meetings").json()), 1)

    def test_dashboard_fields_and_stage_changes(self):
        from uuid import uuid4
        from app.store import Store
        store = Store(self.directory / "meetings.sqlite3")
        identifier = str(uuid4())
        store.create(identifier)
        for status in ("upload", "extract", "transcribe", "summary"):
            store.stage(identifier, status)
            response = self.client.get("/api/meetings")
            self.assertEqual(response.headers["cache-control"], "no-store")
            row = next(row for row in response.json() if row["id"] == identifier)
            self.assertEqual(row["status"], status)
            self.assertEqual(row["source"], "upload")
            self.assertTrue(row["created_at"].endswith("Z"))
            self.assertIsNone(row["summary_excerpt"])
        store.finish(identifier, SUMMARY)
        row = next(row for row in self.client.get("/api/meetings").json() if row["id"] == identifier)
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["summary_excerpt"], SUMMARY["content"])

    def test_legacy_migration_preserves_results_and_recovers_known_audio(self):
        import hashlib
        import sqlite3
        from uuid import uuid4
        from app.store import Store
        directory = self.directory / "legacy"
        directory.mkdir()
        media = directory / "media"
        media.mkdir()
        audio_id, mp3_id, interrupted_id = (str(uuid4()) for _ in range(3))
        (media / "saved.wav").write_bytes(b"original audio")
        (media / "ambiguous.mp3").write_bytes(b"audio")
        db_path = directory / "meetings.sqlite3"
        with sqlite3.connect(db_path) as db:
            db.executescript("""
                CREATE TABLE meetings (id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'upload', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    status TEXT NOT NULL, error TEXT, audio TEXT, transcript TEXT, summary TEXT,
                    renamed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE meeting_external_files (meeting_id TEXT PRIMARY KEY REFERENCES meetings(id) ON DELETE CASCADE,
                    provider TEXT NOT NULL, file_id TEXT NOT NULL, source_url TEXT NOT NULL,
                    UNIQUE(provider, file_id));
            """)
            db.executemany("INSERT INTO meetings(id,title,status,audio,summary) VALUES(?,?,?,?,?)", [
                (audio_id, "Audio", "ready", "saved.wav", json.dumps(SUMMARY)),
                (mp3_id, "MP3", "ready", "ambiguous.mp3", json.dumps(SUMMARY)),
                (interrupted_id, "Cloud", "upload", None, None),
            ])
            db.execute("INSERT INTO meeting_external_files VALUES(?,?,?,?)",
                       (interrupted_id, "yandex", "id", "url"))
        db.close()
        store = Store(db_path)
        store.initialize()
        store.initialize()
        self.assertEqual(store.get(audio_id)["source_sha256"], hashlib.sha256(b"original audio").hexdigest())
        self.assertIsNone(store.get(mp3_id)["source_sha256"])
        self.assertEqual(store.get(interrupted_id)["source"], "cloud")
        self.assertEqual(store.get(interrupted_id)["status"], "error")
        self.assertEqual(store.used_external_files(), set())
        self.assertEqual(store.get(audio_id)["summary"], SUMMARY)

    def test_home_configuration_and_restart(self):
        self.assertIn("Новая встреча", self.client.get("/").text)
        self.assertEqual(self.client.get("/api/meetings").json(), [])
        self.assertEqual(self.upload(b"x").status_code, 409)
        settings = self.set_key()
        self.assertTrue(settings["has_api_key"])
        self.assertNotIn("api_key", settings)
        settings.pop("has_api_key")
        settings.pop("cost")
        bad = self.client.put("/api/settings", json={**settings, "api_key": "secret" * 400})
        self.assertEqual(bad.status_code, 422)
        self.assertNotIn("secret", bad.text)
        self.assertTrue(self.client.put("/api/settings", json=settings).json()["has_api_key"])
        prompts = {"summary_prompt": "Сделай конспект.", "review_prompt": "Найди ошибки."}
        self.assertEqual(self.client.put("/api/prompts", json=prompts).status_code, 200)
        with TestClient(create_app(self.directory)) as restarted:
            self.assertEqual(restarted.get("/api/prompts").json(), prompts)
            self.assertEqual(restarted.get("/api/settings").json()["stt_model"], "test/stt")

    def test_connection_and_logs(self):
        self.assertEqual(self.client.post("/api/settings/check", json={}).status_code, 400)
        with patch("app.main.httpx.get", return_value=httpx.Response(200)) as request:
            response = self.client.post("/api/settings/check", json={"api_key": "temporary-key"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer temporary-key")
        self.assertFalse(self.client.get("/api/settings").json()["has_api_key"])
        with patch("app.main.httpx.get", return_value=httpx.Response(401)):
            self.assertEqual(self.client.post("/api/settings/check", json={"api_key": "wrong"}).status_code, 400)
        logs = self.client.get("/api/logs").json()["text"]
        self.assertIn("подключение успешно", logs)
        self.assertIn("ключ отклонён", logs)
        self.assertNotIn("temporary-key", logs)
        self.assertNotIn("wrong", logs)

    def test_stt_history_matching(self):
        from datetime import datetime, timezone
        from app.store import Store

        store = Store(self.directory / "cost-test.sqlite3")
        store.initialize()
        audio = self.directory / "test.mp3"
        audio.write_bytes(b"test")
        events = []
        mode = "unique"

        def transport(request):
            if request.method == "POST":
                events.append("post")
                return httpx.Response(200, json={"text": "Текст"})
            items = []
            if events:
                items = [{"id": "gen1", "model": "test/stt", "requestType": "stt",
                          "status": "completed", "cost": "1.88285953",
                          "createdAt": datetime.now(timezone.utc).isoformat()}]
                if mode == "ambiguous":
                    items.append({**items[0], "id": "gen2"})
            return httpx.Response(200, json={"items": items, "meta": {"total": len(items)}})

        provider = Polza({"api_key": "test", "stt_model": "test/stt"})
        provider.client.close()
        provider.client = httpx.Client(base_url="https://polza.ai/api/v1/", transport=httpx.MockTransport(transport))
        provider.record_cost = lambda operation, units: store.record_cost("meeting", operation, units)
        with provider.client:
            self.assertEqual(provider.transcribe(audio), "Текст")
            self.assertEqual(store.costs("meeting"), {"units": "188285953", "unknown": 0})
            events.clear()
            mode = "ambiguous"
            self.assertEqual(provider.transcribe(audio), "Текст")
            self.assertEqual(store.costs("meeting"), {"units": "188285953", "unknown": 1})

    def test_transcript_actions_preserve_data(self):
        from app.store import Store
        store = Store(self.directory / "meetings.sqlite3")
        self.set_key()
        store.create("12345678-1234-4234-8234-123456789012")
        key = "12345678-1234-4234-8234-123456789012"
        store.set_transcript(key, "тест тест")
        store.finish(key, SUMMARY)
        audio = self.directory / "media" / (key + ".mp3")
        audio.write_bytes(b"audio")
        store.set_audio(key, audio.name)
        route = "/api/meetings/" + key

        def transport(request):
            body = json.loads(request.content)
            if body["model"] == "test/llm":
                result = SUMMARY
            else:
                result = {"suggestions": [{"original": "тест", "corrected": "текст", "reason": "ошибка"}]}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}],
                                             "usage": {"cost_rub": 0.01}})

        def provider(config):
            instance = Polza(config)
            instance.client.close()
            instance.client = httpx.Client(base_url="https://polza.ai/api/v1/",
                                           transport=httpx.MockTransport(transport))
            return instance

        with patch("app.main.Polza", side_effect=provider):
            result = self.client.post(route + "/review", json={"transcript": "исправленный текст"})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["original"], "исправленный текст")
            stale = self.client.post(route + "/transcript", json={"original": "устарело", "transcript": "новый"})
            self.assertEqual(stale.status_code, 409)
            saved = self.client.post(route + "/transcript", json={"original": "тест тест", "transcript": "текст тест"})
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(self.client.get(route).json()["transcript"], "текст тест")
            with patch.object(Polza, "summarize", side_effect=RuntimeError("failure")):
                failure = self.client.post(route + "/transcript", json={"original": "текст тест", "transcript": "другое"})
                self.assertEqual(failure.status_code, 502)
            meeting = self.client.get(route).json()
            self.assertEqual(meeting["transcript"], "текст тест")
            self.assertEqual(meeting["summary"], SUMMARY)
            self.assertEqual(audio.read_bytes(), b"audio")

    @unittest.skipUnless(
        all(shutil.which(os.environ.get(tool.upper(), tool)) for tool in ("ffmpeg", "ffprobe")),
        "FFmpeg and ffprobe required",
    )
    def test_audio_upload_and_replacement(self):
        self.set_key()
        received = []

        def provider_request(request):
            if request.method == "GET":
                return httpx.Response(200, json={"items": [], "meta": {"total": 0}})
            if request.url.path.endswith("/audio/transcriptions"):
                received.append(request.read())
                return httpx.Response(200, json={"text": TRANSCRIPT, "usage": {"cost_rub": 0}})
            return httpx.Response(200, json={"choices": [{"message": {
                "content": json.dumps(SUMMARY)
            }}], "usage": {"cost_rub": 0}})

        def provider(config):
            instance = Polza(config)
            instance.client.close()
            instance.client = httpx.Client(base_url="https://polza.ai/api/v1/",
                transport=httpx.MockTransport(provider_request))
            return instance

        def make_audio(extension):
            file = self.directory / ("sample." + extension)
            subprocess.run([os.environ.get("FFMPEG", "ffmpeg"), "-y", "-v", "error",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                            str(file)], check=True, capture_output=True)
            return file.read_bytes()

        with patch("app.pipeline.Polza", side_effect=provider):
            for extension in ("mp3", "wav", "m4a", "flac", "ogg", "webm"):
                content = make_audio(extension)
                identifier = self.upload(content, extension).json()["id"]
                meeting = self.client.get(f"/api/meetings/{identifier}").json()
                self.assertEqual(meeting["status"], "ready", meeting)
                self.assertEqual(self.client.get(f"/api/meetings/{identifier}/audio").content, content)
                self.assertIn(content, received[-1])
                self.assertIn(("meeting." + extension).encode(), received[-1])
            route = f"/api/meetings/{identifier}"
            before = self.client.get(route).json()
            bad = self.client.post(route + "/video", params={"format": "mp3"}, content=b"invalid",
                                   headers={"Content-Type": "application/octet-stream"})
            self.assertEqual(bad.status_code, 202)
            after = self.client.get(route).json()
            self.assertEqual(after["audio_version"], before["audio_version"])
            self.assertEqual(after["summary"], before["summary"])
            replacement = make_audio("wav")
            self.client.post(route + "/video", params={"format": "wav"}, content=replacement,
                             headers={"Content-Type": "application/octet-stream"})
            self.assertEqual(self.client.get(route + "/audio").content, replacement)
            with TestClient(create_app(self.directory)) as restarted:
                self.assertEqual(restarted.get(route + "/audio").content, replacement)

    @unittest.skipUnless(
        all(shutil.which(os.environ.get(tool.upper(), tool)) for tool in ("ffmpeg", "ffprobe")),
        "FFmpeg and ffprobe required",
    )
    def test_real_media_and_mock_provider(self):
        self.set_key()
        calls = []
        summary = SUMMARY

        def polza(request):
            self.assertEqual(request.headers["authorization"], "Bearer test-key")
            if request.method == "GET":
                return httpx.Response(200, json={"items": [], "meta": {"total": 0}})
            calls.append(request.url.path)
            if request.url.path.endswith("/audio/transcriptions"):
                self.assertIn(b"test/stt", request.read())
                self.assertIn(b"meeting.mp3", request.content)
                return httpx.Response(200, json={"text": TRANSCRIPT, "usage": {"cost_rub": 0.00123456}})
            self.assertTrue(request.url.path.endswith("/chat/completions"))
            self.assertIn(b"test/llm", request.read())
            return httpx.Response(200, json={"choices": [{"message": {
                "content": json.dumps(summary)
            }}], "usage": {"cost_rub": 0.00234567}})

        def provider(config):
            instance = Polza(config)
            instance.client.close()
            instance.client = httpx.Client(
                base_url="https://polza.ai/api/v1/",
                headers={"Authorization": "Bearer " + config["api_key"]},
                transport=httpx.MockTransport(polza),
            )
            return instance

        def sample(extension, duration):
            file = self.directory / f"{duration}.{extension}"
            subprocess.run([
                os.environ.get("FFMPEG", "ffmpeg"), "-v", "error", "-f", "lavfi", "-i",
                "color=s=32x32:r=2", "-f", "lavfi", "-i", "sine=frequency=400",
                "-t", str(duration), str(file),
            ], check=True, capture_output=True)
            return file.read_bytes()

        with patch("app.pipeline.Polza", side_effect=provider):
            mp4 = sample("mp4", 121)
            webm = sample("webm", 121)
            ready_ids = []
            for extension, content in (("mp4", mp4), ("webm", webm)):
                response = self.upload(content, extension)
                self.assertEqual(response.status_code, 202)
                identifier = response.json()["id"]
                ready_ids.append(identifier)
                result = self.client.get(f"/api/meetings/{identifier}").json()
                self.assertEqual(result["status"], "ready", result)
                self.assertEqual(result["summary"], SUMMARY)
                self.assertEqual(result["title"], SUMMARY["title"])
                self.assertEqual(result["transcript"], TRANSCRIPT)
                response_files = list((self.directory / "provider-responses" / identifier).glob("*.json"))
                self.assertEqual(len(response_files), 3)
                self.assertTrue(any("history-generations" in path.name for path in response_files))
                stt = next(path for path in response_files if "audio-transcriptions" in path.name)
                self.assertEqual(json.loads(stt.read_bytes())["text"], TRANSCRIPT)
                audio_response = self.client.get(f"/api/meetings/{identifier}/audio")
                self.assertEqual(audio_response.status_code, 200)
                self.assertEqual(audio_response.headers["content-type"], "audio/mpeg")
                part = self.client.get(f"/api/meetings/{identifier}/audio", headers={"Range": "bytes=0-9"})
                self.assertEqual(part.status_code, 206)
                self.assertEqual(len(part.content), 10)
                self.assertTrue((self.directory / "media" / (identifier + ".mp3")).is_file())
                self.assertFalse((self.directory / "media" / (identifier + "." + extension)).exists())

            for duration in (1, 301):
                identifier = self.upload(sample("mp4", duration)).json()["id"]
                self.assertEqual(self.client.get(f"/api/meetings/{identifier}").json()["status"], "ready")
            for content in (b"not video", webm + b"new"):
                bad = self.upload(content).json()["id"]
                result = self.client.get(f"/api/meetings/{bad}").json()
                self.assertEqual(result["status"], "error")
                self.assertIsNone(result["summary"])
            self.assertEqual(len(calls), 8)

            original = self.client.get(f"/api/meetings/{ready_ids[0]}").json()
            self.assertEqual(original["cost"], {"units": "358023", "unknown": 0})
            route = f"/api/meetings/{ready_ids[0]}/video"
            summary = {**SUMMARY, "tasks": "invalid"}
            failed = self.client.post(route, params={"format": "mp4"}, content=mp4,
                                      headers={"Content-Type": "application/octet-stream"})
            self.assertEqual(failed.status_code, 202)
            unchanged = self.client.get(f"/api/meetings/{ready_ids[0]}").json()
            self.assertEqual(unchanged["status"], "ready")
            self.assertEqual(unchanged["summary"], original["summary"])
            self.assertEqual(unchanged["cost"]["units"], "716046")
            self.assertEqual(unchanged["transcript"], original["transcript"])
            summary = {**SUMMARY, "content": "Обновлённый конспект."}
            self.client.post(route, params={"format": "mp4"}, content=mp4,
                             headers={"Content-Type": "application/octet-stream"})
            updated = self.client.get(f"/api/meetings/{ready_ids[0]}").json()
            self.assertEqual(updated["summary"]["content"], "Обновлённый конспект.")
            self.assertEqual(updated["title"], original["title"])
            self.assertNotEqual(updated["audio_version"], original["audio_version"])
            self.assertEqual(self.client.get(f"/api/meetings/{ready_ids[0]}/audio").status_code, 200)
            self.assertEqual(updated["cost"]["units"], "1074069")
            self.assertFalse((self.directory / "media" / (ready_ids[0] + ".mp3")).exists())
            self.assertEqual(len(list((self.directory / "media").glob(ready_ids[0] + "_*.mp3"))), 1)
            summary = {**SUMMARY, "tasks": "invalid"}
            bad = self.upload(mp4 + b"new").json()["id"]
            result = self.client.get(f"/api/meetings/{bad}").json()
            self.assertEqual(result["status"], "error")
            self.assertIsNone(result["summary"])

        first, second = ready_ids
        route = f"/api/meetings/{first}"
        self.assertEqual(self.client.patch(route, json={"title": "Новый / план"}).status_code, 200)
        with TestClient(create_app(self.directory)) as restarted:
            self.assertEqual(restarted.get(route).json()["title"], "Новый / план")
            self.assertEqual(restarted.get(route + "/export/txt").text, TRANSCRIPT)
            markdown = restarted.get(route + "/export/md")
            self.assertTrue(markdown.text.startswith("# Новый / план\n"))
            self.assertIn("## Открытые вопросы", markdown.text)
            self.assertNotIn("/", unquote(markdown.headers["content-disposition"]))
            total_before = restarted.get("/api/settings").json()["cost"]
            self.assertEqual(restarted.delete(route).status_code, 204)
            self.assertEqual(restarted.get("/api/settings").json()["cost"], total_before)
            self.assertEqual(restarted.get(route).status_code, 404)
            self.assertEqual(restarted.get(route + "/audio").status_code, 404)
            self.assertEqual(restarted.get(f"/api/meetings/{second}").status_code, 200)
        self.assertFalse(list((self.directory / "media").glob(first + "*.mp3")))
        self.assertTrue((self.directory / "media" / (second + ".mp3")).exists())
        self.assertEqual(len(calls), 14)
