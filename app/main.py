import logging
import hashlib
from logging.handlers import RotatingFileHandler

import httpx
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from pathlib import PurePosixPath
from typing import Literal, get_args
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .pipeline import process, save_provider_response, Polza, ProcessingError
from .external_folders import FolderError, download_file, normalize_folder_url, scan_folders
from .store import Store


logger = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
MediaFormat = Literal["mp4", "webm", "mp3", "wav", "m4a", "flac", "ogg"]
MEDIA_FORMATS = frozenset(get_args(MediaFormat))


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


SUMMARY_SECTIONS = {
    "content": "Содержание встречи",
    "decisions": "Принятые решения",
    "tasks": "Задачи",
    "open_questions": "Открытые вопросы",
}


class Form(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class Settings(Form):
    provider: Literal["polza"]
    api_key: str | None = Field(default=None, max_length=1024)
    stt_model: str = Field(min_length=1, max_length=200)
    review_model: str = Field(min_length=1, max_length=200)
    summary_model: str = Field(min_length=1, max_length=200)
    google_folder_url: str | None = Field(default=None, max_length=2048)
    yandex_folder_url: str | None = Field(default=None, max_length=2048)


class ConnectionCheck(Form):
    api_key: str | None = Field(default=None, max_length=1024)


class Prompts(Form):
    summary_prompt: str = Field(min_length=1, max_length=16000)
    review_prompt: str = Field(min_length=1, max_length=16000)


class ReviewText(BaseModel):
    transcript: str = Field(min_length=1)


class TranscriptEdit(BaseModel):
    transcript: str = Field(min_length=1)
    original: str


class Title(Form):
    title: str = Field(min_length=1, max_length=200)


def create_app(data_dir: Path):
    media = data_dir / "media"
    store = Store(data_dir / "meetings.sqlite3")

    @asynccontextmanager
    async def lifespan(app):
        media.mkdir(parents=True, exist_ok=True)
        store.initialize()
        log_path = data_dir / "application.log"
        handler = RotatingFileHandler(log_path, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        app_logger = logging.getLogger("app")
        app_logger.addHandler(handler)
        app_logger.setLevel(logging.INFO)
        logger.info("Приложение запущено")
        for suffix in ("mp4", "webm", "mp3", "wav", "m4a", "flac", "ogg"):
            for file in media.glob("*." + suffix):
                meeting = store.get(file.stem.split("_")[0])
                if not meeting or meeting["audio"] != file.name:
                    file.unlink()
        try:
            yield
        finally:
            logger.info("Приложение остановлено")
            app_logger.removeHandler(handler)
            handler.close()

    app = FastAPI(lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def no_cache_meetings(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/meetings"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError):
        # Validation payloads can include the submitted API key.
        logger.info("validation failed method=%s endpoint=%s", request.method, request.scope["route"].path)
        return JSONResponse({"detail": "Проверьте формат и длину введённых данных."}, status_code=422)

    def find(meeting_id):
        meeting = store.get(meeting_id)
        if meeting is None:
            raise HTTPException(404, "Встреча не найдена.")
        return meeting

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/settings")
    def settings():
        config = store.config()
        values = {key: config[key] for key in Settings.model_fields if key != "api_key"}
        return {**values, "has_api_key": bool(config["api_key"]), "cost": store.costs()}

    @app.put("/api/settings")
    def save_settings(payload: Settings):
        values = payload.model_dump(exclude_none=True)
        for provider, label in (("google", "Google Drive"), ("yandex", "Яндекс.Диска")):
            field = provider + "_folder_url"
            if field in values:
                try:
                    values[field] = normalize_folder_url(provider, values[field])
                except ValueError:
                    raise HTTPException(422, f"Укажите корректную публичную ссылку на папку {label}.") from None
        store.save_config(values)
        return settings()

    @app.get("/api/external-files")
    async def external_files(response: Response):
        response.headers["Cache-Control"] = "no-store"
        config = await run_in_threadpool(store.config)
        files, errors, sources = await scan_folders(config, MEDIA_FORMATS)
        used = await run_in_threadpool(store.used_external_files)
        available = [file for file in files if (file["provider"], file["id"]) not in used]
        return {"files": sorted(available, key=lambda file: (file["provider"], file["path"].casefold())),
                "errors": errors, "sources": sources}

    @app.post("/api/external-files/{provider}/{file_id}", status_code=202)
    async def import_external(provider: Literal["google", "yandex"], file_id: str, tasks: BackgroundTasks):
        if not re.fullmatch(r"[A-Za-z0-9_:-]{1,200}", file_id):
            raise HTTPException(400, "Некорректный идентификатор файла.")
        config = await run_in_threadpool(store.config)
        folder_url = config[provider + "_folder_url"]
        if not folder_url:
            raise HTTPException(409, "Сначала сохраните ссылку на эту папку в настройках.")
        files, errors, _ = await scan_folders(config, MEDIA_FORMATS)
        if provider in errors:
            raise HTTPException(502, errors[provider])
        selected = next((item for item in files if item["provider"] == provider and item["id"] == file_id), None)
        if not selected:
            raise HTTPException(404, "Файл больше не найден в папке или уже использован.")
        if not config["api_key"]:
            raise HTTPException(409, "Укажите API-ключ Polza.ai в настройках.")

        extension = PurePosixPath(selected["name"]).suffix.lower().lstrip(".")
        if extension not in MEDIA_FORMATS:
            raise HTTPException(415, "Формат файла не поддерживается.")
        meeting_id = str(uuid4())
        source_url = folder_url if provider == "yandex" else f"https://drive.google.com/file/d/{file_id}/view"
        try:
            await run_in_threadpool(store.create_external, meeting_id, provider, file_id, source_url)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Этот файл уже использован во встрече.") from None

        file_path = media / f"{meeting_id}.{extension}"
        async def download_and_process():
            try:
                async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
                    await download_file(client, provider, folder_url, selected, file_path)
                digest = await run_in_threadpool(file_digest, file_path)
                await run_in_threadpool(store.set_digest, meeting_id, digest)
                await run_in_threadpool(process, store, meeting_id, file_path, config)
            except Exception:
                logger.exception("meeting=%s external import failed", meeting_id)
                file_path.unlink(missing_ok=True)
                await run_in_threadpool(store.fail_external, meeting_id, "Не удалось скачать файл из внешней папки.")
        tasks.add_task(download_and_process)
        return {"id": meeting_id}

    @app.post("/api/settings/check")
    def check_connection(payload: ConnectionCheck):
        key = payload.api_key or store.config()["api_key"]
        if not key:
            raise HTTPException(400, "Укажите API-ключ.")
        try:
            response = httpx.get("https://polza.ai/api/v2/balance",
                                 headers={"Authorization": "Bearer " + key}, timeout=15)
        except httpx.RequestError:
            logger.warning("Проверка Polza.ai: соединение не установлено")
            raise HTTPException(502, "Не удалось подключиться к Polza.ai.")
        try:
            save_provider_response(data_dir, "settings", "balance", response, key)
        except OSError:
            logger.exception("operation=balance не удалось сохранить ответ провайдера")
        if response.status_code in (401, 403):
            logger.warning("Проверка Polza.ai: ключ отклонён, HTTP %s", response.status_code)
            raise HTTPException(400, "Polza.ai отклонил ключ или доступ к балансу.")
        if response.status_code != 200:
            logger.warning("Проверка Polza.ai: HTTP %s", response.status_code)
            raise HTTPException(502, f"Polza.ai вернул HTTP {response.status_code}.")
        logger.info("Проверка Polza.ai: подключение успешно")
        return {"message": "Подключение к Polza.ai успешно."}

    @app.get("/api/logs")
    def logs():
        path = data_dir / "application.log"
        if not path.exists():
            return {"text": ""}
        with path.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 100000))
            return {"text": stream.read().decode("utf-8", errors="replace")}

    @app.get("/api/prompts")
    def prompts():
        config = store.config()
        return {key: config[key] for key in Prompts.model_fields}

    @app.put("/api/prompts")
    def save_prompts(payload: Prompts):
        store.save_config(payload.model_dump())
        return prompts()

    @app.get("/api/meetings")
    def meetings():
        return store.list()

    @app.post("/api/meetings", status_code=202)
    @app.post("/api/meetings/{meeting_id}/video", status_code=202)
    async def upload(request: Request, tasks: BackgroundTasks, format: MediaFormat,
                     meeting_id: UUID | None = None):
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "Ожидается аудио- или видеофайл.")
        config = await run_in_threadpool(store.config)
        if not config["api_key"]:
            raise HTTPException(409, "Укажите API-ключ Polza.ai в настройках.")
        replacement = meeting_id is not None
        meeting_id = str(meeting_id or uuid4())
        video = media / (f"{meeting_id}_{uuid4()}.{format}" if replacement else f"{meeting_id}.{format}")
        if replacement:
            find(meeting_id)
            if not await run_in_threadpool(store.begin_replacement, meeting_id):
                raise HTTPException(409, "Заменить видео можно у готовой встречи.")
        try:
            size = 0
            digest = hashlib.sha256()
            with video.open("xb") as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if chunk:
                        digest.update(chunk)
                        await run_in_threadpool(stream.write, chunk)
            if not size:
                raise HTTPException(400, "Видеофайл пуст.")
            if replacement:
                await run_in_threadpool(store.set_digest, meeting_id, digest.hexdigest(), True)
            else:
                duplicate = await run_in_threadpool(store.create_or_find, meeting_id, digest.hexdigest())
                if duplicate:
                    video.unlink(missing_ok=True)
                    return JSONResponse(duplicate, status_code=200)
        except Exception as error:
            message = error.detail if isinstance(error, HTTPException) else "Загрузка видео прервана."
            logger.warning("meeting=%s stage=upload error=%s", meeting_id, type(error).__name__)
            try:
                video.unlink(missing_ok=True)
            finally:
                await run_in_threadpool(store.stage, meeting_id, "ready" if replacement else "error", message)
            if isinstance(error, HTTPException):
                raise
            raise HTTPException(400, message) from error
        tasks.add_task(process, store, meeting_id, video, config, replacement)
        return {"id": meeting_id}

    @app.get("/api/meetings/{meeting_id}")
    def meeting(meeting_id: UUID):
        result = find(str(meeting_id))
        return {**{key: result[key] for key in ("id", "title", "status", "error", "transcript", "summary", "source")},
                "created_at": result["created_at"].replace(" ", "T") + "Z",
                "audio_version": result["audio"], "cost": store.costs(str(meeting_id))}

    def meeting_provider(key):
        config = store.config()
        if not config["api_key"]:
            raise HTTPException(409, "Укажите API-ключ Polza.ai в настройках.")
        provider = Polza(config)
        provider.record_cost = lambda operation, units: store.record_cost(key, operation, units)
        provider.save_response = lambda operation, response: save_provider_response(
            store.path.parent, key, operation, response, config["api_key"])
        return provider

    @app.post("/api/meetings/{meeting_id}/review")
    def review(meeting_id: UUID, payload: ReviewText):
        key = str(meeting_id)
        meeting = find(key)
        if meeting["status"] != "ready" or not meeting["transcript"]:
            raise HTTPException(409, "Проверка доступна для готовой встречи.")
        provider = meeting_provider(key)
        try:
            with provider.client:
                result = provider.review(payload.transcript)
            return {**result, "original": payload.transcript}
        except ProcessingError as error:
            logger.warning("meeting=%s review error=%s", key, error)
            raise HTTPException(502, str(error)) from error

    @app.post("/api/meetings/{meeting_id}/transcript")
    def update_transcript(meeting_id: UUID, payload: TranscriptEdit):
        key = str(meeting_id)
        find(key)
        provider = meeting_provider(key)
        if not store.begin_edit(key, payload.original):
            provider.client.close()
            raise HTTPException(409, "Транскрипция изменилась или встреча обрабатывается. Откройте её заново.")
        try:
            with provider.client:
                summary = provider.summarize(payload.transcript)
            store.complete_edit(key, payload.transcript, summary)
            return {"ok": True}
        except Exception as error:
            logger.exception("meeting=%s обновление конспекта не удалось", key)
            store.stage(key, "ready", "Не удалось пересоздать конспект. Прежние данные сохранены.")
            raise HTTPException(502, "Не удалось пересоздать конспект. Прежние данные сохранены.") from error

    @app.get("/api/meetings/{meeting_id}/audio")
    def meeting_audio(meeting_id: UUID):
        result = find(str(meeting_id))
        filename = result["audio"]
        if not filename:
            raise HTTPException(404, "Аудиозапись встречи отсутствует.")
        path = media / Path(filename).name
        if not path.is_file():
            logger.warning("meeting=%s audio file missing", meeting_id)
            raise HTTPException(404, "Аудиозапись встречи отсутствует.")
        content_type = {
            ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
            ".flac": "audio/flac", ".ogg": "audio/ogg", ".webm": "audio/webm",
        }.get(path.suffix)
        if not content_type:
            raise HTTPException(404, "Аудиозапись встречи отсутствует.")
        return FileResponse(path, media_type=content_type, headers={"Cache-Control": "no-store"})

    @app.patch("/api/meetings/{meeting_id}")
    def rename(meeting_id: UUID, payload: Title):
        if not store.rename(str(meeting_id), payload.title):
            raise HTTPException(404, "Встреча не найдена.")
        return {"title": payload.title}

    @app.delete("/api/meetings/{meeting_id}", status_code=204)
    def delete(meeting_id: UUID):
        key = str(meeting_id)
        result = store.delete(key)
        if result is None:
            raise HTTPException(404, "Встреча не найдена.")
        if result is False:
            raise HTTPException(409, "Дождитесь окончания обработки встречи.")
        try:
            if result["audio"]:
                (media / result["audio"]).unlink(missing_ok=True)
            for suffix in ("mp4", "webm", "mp3"):
                (media / f"{key}.{suffix}").unlink(missing_ok=True)
        except OSError as error:
            logger.exception("meeting=%s operation=delete_media", key)
        return Response(status_code=204)

    @app.get("/api/meetings/{meeting_id}/export/{kind}")
    def export(meeting_id: UUID, kind: Literal["txt", "md"]):
        result = find(str(meeting_id))
        if result["status"] != "ready":
            raise HTTPException(409, "Экспорт доступен после обработки встречи.")
        title = result["title"]
        filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", title).strip(" .")[:120].rstrip(" .")
        if not filename or re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]", filename.split(".")[0], re.I):
            filename = "Встреча"
        content = result["transcript"]
        if kind == "md":
            lines = ["# " + " ".join(title.splitlines())]
            for field, label in SUMMARY_SECTIONS.items():
                value = result["summary"][field]
                lines.extend(("", "## " + label, ""))
                lines.extend([value] if isinstance(value, str) else ["- " + item for item in value])
            content = "\n".join(lines) + "\n"
        return Response(content, media_type="text/plain" if kind == "txt" else "text/markdown",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename + '.' + kind)}"})

    return app


app = create_app(Path(os.environ.get("MEETING_DATA_DIR", "data")).resolve())
