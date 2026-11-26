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
                 patch("app.main.process"):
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
