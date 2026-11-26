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
        settings.update(api_key="test-key", stt_model="test/stt", summary_model="test/llm")
        return self.client.put("/api/settings", json=settings).json()

    def upload(self, content, format="mp4"):
        return self.client.post("/api/meetings", params={"format": format}, content=content,
                                headers={"Content-Type": "application/octet-stream"})

    def test_home_configuration_and_restart(self):
        self.assertIn("Новая встреча", self.client.get("/").text)
        self.assertEqual(self.client.get("/api/meetings").json(), [])
        self.assertEqual(self.upload(b"x").status_code, 409)
        settings = self.set_key()
        self.assertTrue(settings["has_api_key"])
        self.assertNotIn("api_key", settings)
        settings.pop("has_api_key")
        bad = self.client.put("/api/settings", json={**settings, "api_key": "secret" * 400})
        self.assertEqual(bad.status_code, 422)
        self.assertNotIn("secret", bad.text)
        self.assertTrue(self.client.put("/api/settings", json=settings).json()["has_api_key"])
        prompts = {"summary_prompt": "Сделай конспект.", "review_prompt": "Найди ошибки."}
        self.assertEqual(self.client.put("/api/prompts", json=prompts).status_code, 200)
        with TestClient(create_app(self.directory)) as restarted:
            self.assertEqual(restarted.get("/api/prompts").json(), prompts)
            self.assertEqual(restarted.get("/api/settings").json()["stt_model"], "test/stt")

    @unittest.skipUnless(
        all(shutil.which(os.environ.get(tool.upper(), tool)) for tool in ("ffmpeg", "ffprobe")),
        "FFmpeg and ffprobe required",
    )
    def test_real_media_and_mock_provider(self):
        self.set_key()
        calls = []
        summary = SUMMARY

        def polza(request):
            calls.append(request.url.path)
            self.assertEqual(request.headers["authorization"], "Bearer test-key")
            if request.url.path.endswith("/audio/transcriptions"):
                self.assertIn(b"test/stt", request.read())
                self.assertIn(b"meeting.mp3", request.content)
                return httpx.Response(200, json={"text": TRANSCRIPT})
            self.assertTrue(request.url.path.endswith("/chat/completions"))
            self.assertIn(b"test/llm", request.read())
            return httpx.Response(200, json={"choices": [{"message": {
                "content": json.dumps(summary)
            }}]})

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
                self.assertTrue((self.directory / "media" / (identifier + ".mp3")).is_file())
                self.assertFalse((self.directory / "media" / (identifier + "." + extension)).exists())

            for content in (b"not video", sample("mp4", 1), webm):
                bad = self.upload(content).json()["id"]
                result = self.client.get(f"/api/meetings/{bad}").json()
                self.assertEqual(result["status"], "error")
                self.assertIsNone(result["summary"])
            self.assertEqual(len(calls), 4)

            summary = {**SUMMARY, "tasks": "invalid"}
            bad = self.upload(mp4).json()["id"]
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
            self.assertEqual(restarted.delete(route).status_code, 204)
            self.assertEqual(restarted.get(route).status_code, 404)
            self.assertEqual(restarted.get(f"/api/meetings/{second}").status_code, 200)
        self.assertFalse((self.directory / "media" / (first + ".mp3")).exists())
        self.assertTrue((self.directory / "media" / (second + ".mp3")).exists())
        self.assertEqual(len(calls), 6)
