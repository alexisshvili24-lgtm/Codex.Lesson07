import asyncio
import logging
import re
from collections import deque
from html import unescape
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlsplit

import httpx


logger = logging.getLogger(__name__)
GOOGLE = "https://drive.google.com/embeddedfolderview"
YANDEX = "https://cloud-api.yandex.net/v1/disk/public/resources"
GOOGLE_PATH = re.compile(r"/drive/(?:u/\d+/)?folders/([\w-]+)", re.ASCII)
GOOGLE_ENTRY = re.compile(
    r'id="entry-([\w-]+)"(?P<body>(?:(?!id="entry-").)*?'
    r'class="flip-entry-title"[^>]*>(?P<name>[^<]+)<)', re.S | re.ASCII
)
GOOGLE_EMPTY = re.compile(r'<div class="flip-entries">\s*</div>')
GOOGLE_CHILD = re.compile(r'href="https://drive\.google\.com(/drive/(?:u/\d+/)?folders/[\w-]+[^"]*)"')
PROVIDERS = ("google", "yandex")


def normalize_folder_url(provider, value):
    if not value:
        return ""
    url = urlsplit(value)
    path = url.path.rstrip("/")
    if url.scheme == "https" and provider == "google" and url.netloc == "drive.google.com":
        if GOOGLE_PATH.fullmatch(path):
            key = parse_qs(url.query).get("resourcekey", [""])[0]
            if not key or re.fullmatch(r"[A-Za-z0-9_-]+", key):
                return f"https://drive.google.com{path}" + (f"?resourcekey={key}" if key else "")
    if url.scheme == "https" and provider == "yandex":
        if url.netloc in {"disk.yandex.ru", "disk.360.yandex.ru", "disk.yandex.com", "yadi.sk"}:
            if re.fullmatch(r"/d/[A-Za-z0-9_-]+", path):
                return f"https://{url.netloc}{path}"
    raise ValueError("Некорректная ссылка на публичную папку.")


class FolderError(Exception):
    pass


def add_file(files, provider, file_id, name, path, formats):
    if PurePosixPath(name).suffix.lower().removeprefix(".") not in formats:
        return
    if not isinstance(file_id, str) or not file_id:
        raise FolderError("Внешний диск не вернул идентификатор файла.")
    files.setdefault(file_id, {"provider": provider, "id": file_id, "name": name, "path": path})


async def read_google(client, url, formats):
    queue = deque([(url, "")])
    seen = set()
    files = {}
    while queue:
        folder, prefix = queue.popleft()
        parsed = urlsplit(folder)
        folder_id = GOOGLE_PATH.fullmatch(parsed.path).group(1)
        if folder_id in seen:
            continue
        seen.add(folder_id)
        params = {"id": folder_id}
        key = parse_qs(parsed.query).get("resourcekey", [""])[0]
        if key:
            params["resourcekey"] = key
        response = await client.get(GOOGLE, params=params)
        response.raise_for_status()
        entries = list(GOOGLE_ENTRY.finditer(response.text))
        if (len(entries) != response.text.count('id="entry-')
                or not entries and not GOOGLE_EMPTY.search(response.text)):
            raise FolderError("Google Drive не вернул ожидаемый список. Проверьте доступ по ссылке.")
        for entry in entries:
            name = unescape(entry["name"]).strip()
            path = f"{prefix}{name}"
            child = GOOGLE_CHILD.search(entry["body"])
            if child:
                child_url = normalize_folder_url("google", "https://drive.google.com" + unescape(child.group(1)))
                queue.append((child_url, path + "/"))
            elif f"/file/d/{entry[1]}/" in entry["body"]:
                add_file(files, "google", entry[1], name, path, formats)
    return files.values()


async def read_yandex(client, url, formats):
    queue = deque([""])
    seen = {""}
    public_key = url
    files = {}
    while queue:
        folder = queue.popleft()
        offset = 0
        while True:
            params = {"public_key": public_key, "limit": 100, "offset": offset}
            if folder:
                params["path"] = folder
            response = await client.get(YANDEX, params=params)
            response.raise_for_status()
            data = response.json()
            if data["type"] != "dir":
                raise FolderError("Ссылка Яндекс.Диска должна вести на папку.")
            if not folder and offset == 0:
                public_key = data.get("public_key") or public_key
            embedded = data["_embedded"]
            items = embedded["items"]
            for item in items:
                path = item["path"]
                if item["type"] == "dir" and path not in seen:
                    seen.add(path)
                    queue.append(path)
                elif item["type"] == "file":
                    add_file(files, "yandex", item.get("resource_id"), item["name"], path.lstrip("/"), formats)
            offset += len(items)
            if offset >= embedded["total"]:
                break
            if not items:
                raise FolderError("Яндекс.Диск вернул неполный список.")
    return files.values()


async def scan_folders(config, formats):
    sources = [provider for provider in PROVIDERS if config[provider + "_folder_url"]]

    async def scan(client, provider):
        reader = read_google if provider == "google" else read_yandex
        try:
            files = await asyncio.wait_for(reader(client, config[provider + "_folder_url"], formats), timeout=25)
            return list(files), None
        except FolderError as error:
            message = str(error)
        except httpx.HTTPStatusError as error:
            message = f"Не удалось открыть папку (HTTP {error.response.status_code}). Проверьте публичный доступ."
        except (TimeoutError, httpx.TimeoutException):
            message = "Не удалось получить список за отведённое время."
        except (httpx.RequestError, ValueError, KeyError, TypeError, AttributeError) as error:
            logger.warning("external_folders provider=%s reason=%s", provider, type(error).__name__)
            message = "Не удалось прочитать список папки."
            return [], message
        logger.warning("external_folders provider=%s reason=%s", provider, message)
        return [], message

    async with httpx.AsyncClient(timeout=10, follow_redirects=False, headers={"Cache-Control": "no-cache"}) as client:
        results = await asyncio.gather(*(scan(client, provider) for provider in sources))
    files = [file for rows, _ in results for file in rows]
    errors = {provider: error for provider, (_, error) in zip(sources, results) if error}
    return files, errors, sources


async def download_file(client, provider, folder_url, file, destination):
    if provider == "yandex":
        response = await client.get(YANDEX + "/download",
                                    params={"public_key": folder_url, "path": "/" + file["path"]})
        response.raise_for_status()
        download_url = response.json()["href"]
    else:
        download_url = "https://drive.google.com/uc"
        params = {"export": "download", "id": file["id"]}

    async with client.stream("GET", download_url, params=params if provider == "google" else None) as response:
        response.raise_for_status()
        if "text/html" in response.headers.get("content-type", "").lower():
            raise FolderError("Диск вернул страницу подтверждения вместо файла.")
        with destination.open("xb") as output:
            async for chunk in response.aiter_bytes():
                await asyncio.to_thread(output.write, chunk)
    if destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        raise FolderError("Диск вернул пустой файл.")
