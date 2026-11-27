import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import Store


class ExternalFoldersTests(unittest.IsolatedAsyncioTestCase):
    async def test_response_precedes_cloud_download_completion(self):
        import asyncio
        import json
        with TemporaryDirectory(dir=".") as directory:
            data = Path(directory)
            (data / "media").mkdir()
            store = Store(data / "meetings.sqlite3")
            store.initialize()
            store.save_config({"api_key": "test-key", "yandex_folder_url": "https://disk.yandex.ru/d/share"})
            app = create_app(data)
            started, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
            messages = []
            async def download(_, __, ___, ____, path):
                started.set()
                await release.wait()
                path.write_bytes(b"audio")
            async def send(message):
                messages.append(message)
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    completed.set()
            async def receive():
                await asyncio.Future()
            scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                     "method": "POST", "scheme": "http", "path": "/api/external-files/yandex/rid:123",
                     "raw_path": b"/api/external-files/yandex/rid:123", "query_string": b"",
                     "headers": [], "server": ("test", 80), "client": ("test", 1234), "root_path": ""}
            with patch("app.main.scan_folders", new=AsyncMock(return_value=(
                    [{"provider": "yandex", "id": "rid:123", "name": "recording.mp3", "path": "recording.mp3"}],
                    {}, ["yandex"]))), patch("app.main.download_file", side_effect=download), patch("app.main.process"):
                task = asyncio.create_task(app(scope, receive, send))
                try:
                    await asyncio.wait_for(completed.wait(), 5)
                    await asyncio.wait_for(started.wait(), 5)
                    body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
                    meeting_id = json.loads(body)["id"]
                    self.assertEqual(store.get(meeting_id)["status"], "upload")
                    self.assertFalse(task.done())
                finally:
                    release.set()
                    await asyncio.wait_for(task, 5)

    def test_failed_download_keeps_meeting_and_releases_file(self):
        with TemporaryDirectory(dir=".") as directory:
            data = Path(directory)
            app = create_app(data)
            with patch("app.main.scan_folders", new=AsyncMock(return_value=(
                    [{"provider": "yandex", "id": "rid:123", "name": "recording.mp3", "path": "recording.mp3"}],
                    {}, ["yandex"]))), patch("app.main.download_file", new=AsyncMock(side_effect=OSError("failed"))):
                with TestClient(app) as client:
                    settings = client.get("/api/settings").json()
                    settings.pop("cost")
                    settings.pop("has_api_key")
                    settings.update(api_key="test-key", yandex_folder_url="https://disk.yandex.ru/d/share")
                    client.put("/api/settings", json=settings)
                    response = client.post("/api/external-files/yandex/rid:123")
                    self.assertEqual(response.status_code, 202)
                    meeting = client.get("/api/meetings/" + response.json()["id"]).json()
                    self.assertEqual(meeting["status"], "error")
                    self.assertEqual(meeting["source"], "cloud")
                    self.assertEqual(Store(data / "meetings.sqlite3").used_external_files(), set())

    def test_cloud_hash_matches_manual_upload(self):
        with TemporaryDirectory(dir=".") as directory:
            data = Path(directory)
            app = create_app(data)
            with patch("app.main.scan_folders", new=AsyncMock(return_value=(
                    [{"provider": "yandex", "id": "rid:123", "name": "recording.mp3", "path": "recording.mp3"}],
                    {}, ["yandex"]))), \
                 patch("app.main.download_file", new=AsyncMock(side_effect=lambda _, __, ___, ____, path: path.write_bytes(b"audio"))), \
                 patch("app.main.process") as processing:
                with TestClient(app) as client:
                    settings = client.get("/api/settings").json()
                    settings.pop("cost")
                    settings.pop("has_api_key")
                    settings.update(api_key="test-key", yandex_folder_url="https://disk.yandex.ru/d/share")
                    client.put("/api/settings", json=settings)
                    response = client.post("/api/external-files/yandex/rid:123")
                    meeting_id = response.json()["id"]
                    duplicate = client.post("/api/meetings?format=mp3", content=b"audio",
                                            headers={"Content-Type": "application/octet-stream"})
                    self.assertEqual(duplicate.status_code, 200)
                    self.assertEqual(duplicate.json()["id"], meeting_id)
                    self.assertEqual(processing.call_count, 1)
                    meeting = client.get("/api/meetings/" + meeting_id).json()
                    self.assertEqual(meeting["source"], "cloud")

    def test_cloud_processing_failure_releases_file_for_retry(self):
        with TemporaryDirectory(dir=".") as directory:
            data = Path(directory)
            app = create_app(data)
            files = [{"provider": "yandex", "id": "rid:123", "name": "recording.mp3", "path": "recording.mp3"}]
            def fail_processing(store, meeting_id, path, config):
                store.stage(meeting_id, "error", "Ошибка распознавания")
            with patch("app.main.scan_folders", new=AsyncMock(return_value=(files, {}, ["yandex"]))), \
                 patch("app.main.download_file", new=AsyncMock(side_effect=lambda _, __, ___, ____, path: path.write_bytes(b"audio"))), \
                 patch("app.main.process", side_effect=fail_processing):
                with TestClient(app) as client:
                    settings = client.get("/api/settings").json()
                    settings.pop("cost")
                    settings.pop("has_api_key")
                    settings.update(api_key="test-key", yandex_folder_url="https://disk.yandex.ru/d/share")
                    client.put("/api/settings", json=settings)
                    meeting_id = client.post("/api/external-files/yandex/rid:123").json()["id"]
                    meeting = client.get("/api/meetings/" + meeting_id).json()
                    self.assertEqual(meeting["status"], "error")
                    self.assertIn("Ошибка распознавания", meeting["error"])
                    self.assertEqual(client.get("/api/external-files").json()["files"], files)

    async def test_refresh_filters_used_ids_and_keeps_available_provider(self):
        with TemporaryDirectory(dir=".") as directory:
            data = Path(directory)
            store = Store(data / "meetings.sqlite3")
            store.initialize()
            app = create_app(data)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                self.assertEqual((await client.get("/api/external-files")).json()["sources"], [])
                settings = (await client.get("/api/settings")).json()
                settings.pop("cost")
                settings.pop("has_api_key")
                settings.update(google_folder_url="https://drive.google.com/drive/folders/root?usp=sharing",
                                yandex_folder_url="https://disk.yandex.ru/d/share")
                saved = await client.put("/api/settings", json=settings)
                self.assertEqual(saved.status_code, 200)
                self.assertEqual(saved.json()["google_folder_url"], "https://drive.google.com/drive/folders/root")
                bad = await client.put("/api/settings", json={**settings, "google_folder_url": "https://example.test"})
                self.assertEqual(bad.status_code, 422)

                unavailable = False

                async def provider_get(_, url, *, params):
                    request = httpx.Request("GET", url, params=params)
                    if request.url.host == "drive.google.com":
                        if unavailable:
                            return httpx.Response(403, request=request)
                        if params["id"] == "root":
                            return httpx.Response(200, request=request, text=(
                                '<div id="entry-child"><a href="https://drive.google.com/drive/folders/child">'
                                '<div class="flip-entry-title">Записи</div></a></div>'
                            ))
                        return httpx.Response(200, request=request, text=(
                            '<div id="entry-shared"><a href="https://drive.google.com/file/d/shared/view">'
                            '<div class="flip-entry-title">Встреча &amp; план.MP4</div></a></div>'
                        ))
                    if "path" not in params:
                        items = [{"type": "dir", "name": "Аудио", "path": "/Аудио"}]
                    else:
                        self.assertEqual(params["public_key"], "opaque-public-key")
                        items = [
                            {"type": "file", "resource_id": "shared", "name": "Запись.mp3", "path": "/Аудио/Запись.mp3"},
                            {"type": "file", "resource_id": "other", "name": "notes.txt", "path": "/Аудио/notes.txt"},
                        ]
                    return httpx.Response(200, request=request, json={
                        "type": "dir", "public_key": "opaque-public-key", "_embedded": {"items": items, "total": len(items)}
                    })

                client_get = httpx.AsyncClient.get

                async def dispatch(instance, url, **kwargs):
                    if url.startswith("/"):
                        return await client_get(instance, url, **kwargs)
                    return await provider_get(instance, url, **kwargs)

                meeting_id = str(uuid4())
                store.create(meeting_id)
                store.stage(meeting_id, "error")
                with store.connect() as db:
                    db.execute("INSERT INTO meeting_external_files VALUES (?, ?, ?, ?)",
                               (meeting_id, "google", "shared", "https://drive.google.com/file/d/shared/view"))

                with patch.object(httpx.AsyncClient, "get", dispatch):
                    filtered = (await client.get("/api/external-files")).json()
                    self.assertEqual([(f["provider"], f["path"]) for f in filtered["files"]],
                                     [("yandex", "Аудио/Запись.mp3")])
                    self.assertIn((await client.delete("/api/meetings/" + meeting_id)).status_code, (200, 204))
                    available = (await client.get("/api/external-files")).json()
                    self.assertEqual([f["path"] for f in available["files"]],
                                     ["Записи/Встреча & план.MP4", "Аудио/Запись.mp3"])
                    unavailable = True
                    partial = (await client.get("/api/external-files")).json()
                    self.assertIn("403", partial["errors"]["google"])
                    self.assertEqual([f["provider"] for f in partial["files"]], ["yandex"])

    def test_import_external_file_records_link_and_releases_it_on_delete(self):
        with TemporaryDirectory(dir=".") as directory:
            data = Path(directory)
            app = create_app(data)
            with patch("app.main.scan_folders", new=AsyncMock(return_value=(
                    [{"provider": "yandex", "id": "rid:123", "name": "recording.mp3", "path": "recording.mp3"}],
                    {}, ["yandex"]))) as scan, \
                 patch("app.main.download_file", new=AsyncMock(side_effect=lambda _, __, ___, ____, path: path.write_bytes(b"audio"))), \
                 patch("app.main.process", side_effect=lambda store, meeting_id, path, config: store.set_audio(meeting_id, path.name)):
                with TestClient(app) as client:
                    settings = client.get("/api/settings").json()
                    settings.pop("cost")
                    settings.pop("has_api_key")
                    settings.update(api_key="test-key", yandex_folder_url="https://disk.yandex.ru/d/share")
                    self.assertEqual(client.put("/api/settings", json=settings).status_code, 200)

                    response = client.post("/api/external-files/yandex/rid:123")
                    self.assertEqual(response.status_code, 202)
                    meeting_id = response.json()["id"]
                    store = Store(data / "meetings.sqlite3")
                    self.assertIn(("yandex", "rid:123"), store.used_external_files())
                    meeting = client.get("/api/meetings/" + meeting_id).json()
                    audio_path = data / "media" / meeting["audio_version"]
                    self.assertEqual(audio_path.read_bytes(), b"audio")
                    self.assertEqual(client.post("/api/external-files/yandex/rid:123").status_code, 409)

                    store.stage(meeting_id, "ready")
                    self.assertEqual(client.delete("/api/meetings/" + meeting_id).status_code, 204)
                    self.assertNotIn(("yandex", "rid:123"), store.used_external_files())
                    scan.return_value = (
                        [{"provider": "yandex", "id": "rid:123", "name": "recording.mp3", "path": "recording.mp3"}],
                        {}, ["yandex"])
                    self.assertEqual(client.post("/api/external-files/yandex/rid:123").status_code, 202)
