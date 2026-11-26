import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .pipeline import process
from .store import Store


logger = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
MAX_UPLOAD = 256 * 1024 * 1024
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


class Prompts(Form):
    summary_prompt: str = Field(min_length=1, max_length=16000)
    review_prompt: str = Field(min_length=1, max_length=16000)


class Title(Form):
    title: str = Field(min_length=1, max_length=200)


def create_app(data_dir: Path):
    media = data_dir / "media"
    store = Store(data_dir / "meetings.sqlite3")

    @asynccontextmanager
    async def lifespan(app):
        media.mkdir(parents=True, exist_ok=True)
        store.initialize()
        for pattern in ("*.mp4", "*.webm"):
            for video in media.glob(pattern):
                video.unlink()
        for audio in media.glob("*.mp3"):
            meeting = store.get(audio.stem)
            if not meeting or meeting["audio"] != audio.name:
                audio.unlink()
        yield

    app = FastAPI(lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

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
        return {**values, "has_api_key": bool(config["api_key"])}

    @app.put("/api/settings")
    def save_settings(payload: Settings):
        store.save_config(payload.model_dump(exclude_none=True))
        return settings()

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
    async def upload(request: Request, tasks: BackgroundTasks, format: Literal["mp4", "webm"]):
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "Ожидается видеофайл MP4 или WebM.")
        config = await run_in_threadpool(store.config)
        if not config["api_key"]:
            raise HTTPException(409, "Укажите API-ключ Polza.ai в настройках.")
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > MAX_UPLOAD:
            raise HTTPException(413, "Размер видео превышает 256 МиБ.")
        meeting_id = str(uuid4())
        video = media / f"{meeting_id}.{format}"
        await run_in_threadpool(store.create, meeting_id)
        try:
            size = 0
            with video.open("xb") as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, "Размер видео превышает 256 МиБ.")
                    if chunk:
                        await run_in_threadpool(stream.write, chunk)
            if not size:
                raise HTTPException(400, "Видеофайл пуст.")
        except Exception as error:
            message = error.detail if isinstance(error, HTTPException) else "Загрузка видео прервана."
            logger.warning("meeting=%s stage=upload error=%s", meeting_id, type(error).__name__)
            try:
                video.unlink(missing_ok=True)
            finally:
                await run_in_threadpool(store.stage, meeting_id, "error", message)
            if isinstance(error, HTTPException):
                raise
            raise HTTPException(400, message) from error
        tasks.add_task(process, store, meeting_id, video, config)
        return {"id": meeting_id}

    @app.get("/api/meetings/{meeting_id}")
    def meeting(meeting_id: UUID):
        result = find(str(meeting_id))
        return {key: result[key] for key in ("id", "title", "status", "error", "transcript", "summary")}

    @app.patch("/api/meetings/{meeting_id}")
    def rename(meeting_id: UUID, payload: Title):
        if not store.rename(str(meeting_id), payload.title):
            raise HTTPException(404, "Встреча не найдена.")
        return {"title": payload.title}

    @app.delete("/api/meetings/{meeting_id}", status_code=204)
    def delete(meeting_id: UUID):
        key = str(meeting_id)
        result = find(key)
        if result["status"] not in ("ready", "error"):
            raise HTTPException(409, "Дождитесь окончания обработки встречи.")
        try:
            for suffix in ("mp4", "webm", "mp3"):
                (media / f"{key}.{suffix}").unlink(missing_ok=True)
        except OSError as error:
            logger.exception("meeting=%s operation=delete_media", key)
            raise HTTPException(500, "Не удалось удалить файлы встречи.") from error
        store.delete(key)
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
