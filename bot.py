import asyncio
import base64
import ipaddress
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import zipfile
from urllib.parse import unquote, urljoin, urlparse

import requests
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command
from aiogram.types import FSInputFile, Message
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("cotenok")

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise ValueError("Не найден BOT_TOKEN в файле .env")

# --- Настройки -------------------------------------------------------------
MAX_MB = 45  # лимит Bot API 50 МБ, оставляем запас
MAX_SIZE = MAX_MB * 1024 * 1024
MAX_PARALLEL = 3  # сколько загрузок одновременно
USER_COOLDOWN = 10  # секунд между запросами от одного юзера
YTDLP_TIMEOUT = 300
GALLERY_TIMEOUT = 300
DIRECT_TIMEOUT = 180
MAX_REDIRECTS = 6

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".ogg", ".wav", ".flac"}
SKIP_SUFFIXES = (".part", ".ytdl", ".json", ".tmp", ".txt")

# Лесенка качества: пробуем от лучшего к худшему, пока не влезем в лимит
HEIGHT_LADDER = (720, 480, 360, 240)
# Необязательные переменные окружения:
#   COOKIES_B64 - cookies.txt в base64 (для YouTube и сайтов с входом)
#   PROXY_URL   - прокси вида http://user:pass@host:port
PROXY_URL = os.getenv("PROXY_URL")
URL_RE = re.compile(r"https?://\S+")

bot = Bot(token=TOKEN, session=AiohttpSession(timeout=300))
dp = Dispatcher()

semaphore = asyncio.Semaphore(MAX_PARALLEL)
last_request = {}


class UserError(Exception):
    """Ошибка, текст которой можно показать пользователю."""


# --- Безопасность ------------------------------------------------------------
def validate_url(url):
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UserError("Неправильная ссылка")

    try:
        addresses = socket.getaddrinfo(
            parsed.hostname, None, type=socket.SOCK_STREAM
        )
    except socket.gaierror:
        raise UserError("Не удалось найти такой сайт")

    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if not ip.is_global:
            raise UserError("Доступ к локальным адресам запрещён")


# --- Утилиты -----------------------------------------------------------------
def find_files(folder):
    result = []

    for root, _, files in os.walk(folder):
        for name in files:
            if name.lower().endswith(SKIP_SUFFIXES):
                continue

            path = os.path.join(root, name)
            if os.path.isfile(path):
                result.append(path)

    result.sort(key=os.path.getsize, reverse=True)
    return result


def safe_name(name):
    name = unquote(name or "")
    name = re.sub(r"[^\w.\-]", "_", name, flags=re.UNICODE)
    name = name.strip("._")[:100]
    return name if name and "." in name else "downloaded_file"


def load_cookies():
    data = os.getenv("COOKIES_B64")
    if not data:
        return None

    path = os.path.join(tempfile.gettempdir(), "cookies_master.txt")
    with open(path, "wb") as file:
        file.write(base64.b64decode(data))

    log.info("Cookies загружены")
    return path


COOKIES_PATH = load_cookies()


# --- Загрузчики --------------------------------------------------------------
def download_with_ytdlp(url, folder):
    template = os.path.join(folder, "%(title).80s.%(ext)s")
    cookies = None

    if COOKIES_PATH:
        # копия на каждый запуск, чтобы параллельные загрузки не дрались
        cookies = os.path.join(folder, "cookies.txt")
        shutil.copy(COOKIES_PATH, cookies)

    last_problem = "yt-dlp не получил файл"

    for height in HEIGHT_LADDER:
        for old in find_files(folder):
            os.remove(old)

        command = [
            "yt-dlp",
            "--no-config",
            "--force-ipv4",
            "--no-playlist",
            "--socket-timeout", "30",
            "--retries", "3",
            "--max-filesize", f"{MAX_MB}M",
            "-f", f"bv*[height<=?{height}]+ba/b[height<=?{height}]",
            "-S", "vcodec:h264,acodec:aac",
            "--merge-output-format", "mp4",
            "-o", template,
            "--quiet",
            "--no-warnings",
            "--print", "after_move:%(title)s|||%(filepath)s",
        ]

        if cookies:
            command += ["--cookies", cookies]
        if PROXY_URL:
            command += ["--proxy", PROXY_URL]

        command += ["--", url]

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=YTDLP_TIMEOUT,
        )

        if result.returncode != 0:
            # настоящая ошибка (блок, вход, не поддерживается) - дальше нет смысла
            raise RuntimeError(result.stderr[-800:])

        title, path = "Загрузка", None

        for line in reversed(result.stdout.splitlines()):
            if "|||" in line:
                title, path = line.split("|||", 1)
                break

        if not path or not os.path.isfile(path):
            files = find_files(folder)
            path = files[0] if files else None

        if not path:
            last_problem = f"не влезло в {MAX_MB} МБ на {height}p"
            continue

        if os.path.getsize(path) > MAX_SIZE:
            last_problem = f"после склейки больше {MAX_MB} МБ на {height}p"
            continue

        return path, title.strip() or "Загрузка"

    raise RuntimeError(last_problem)


def download_with_gallery(url, folder):
    command = shutil.which("gallery-dl")
    if not command:
        raise RuntimeError("gallery-dl не найден")

    result = subprocess.run(
        [
            command,
            "-D", folder,
            "--no-input",
            "--quiet",
            "--filesize-max", f"{MAX_MB}M",
            "--",
            url,
        ],
        capture_output=True,
        text=True,
        timeout=GALLERY_TIMEOUT,
    )

    files = find_files(folder)

    if result.returncode != 0 or not files:
        raise RuntimeError("gallery-dl не смог обработать ссылку")

    return files


def download_direct(url, folder):
    session = requests.Session()
    deadline = time.monotonic() + DIRECT_TIMEOUT

    for _ in range(MAX_REDIRECTS):
        validate_url(url)  # проверяем каждый переход

        response = session.get(
            url,
            stream=True,
            allow_redirects=False,
            timeout=(15, 30),
            headers={"User-Agent": "Mozilla/5.0"},
        )

        try:
            if response.is_redirect:
                location = response.headers.get("Location")
                if not location:
                    raise RuntimeError("Некорректное перенаправление")
                url = urljoin(url, location)
                continue

            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "").lower()
            if "text/html" in content_type:
                raise RuntimeError("Это веб-страница, а не файл")

            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > MAX_SIZE:
                raise UserError("Файл превышает лимит размера")

            name = None
            disposition = response.headers.get("Content-Disposition", "")
            match = re.search(
                r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", disposition
            )
            if match:
                name = match.group(1)
            if not name:
                name = os.path.basename(urlparse(url).path)

            filepath = os.path.join(folder, safe_name(name))
            total = 0

            with open(filepath, "wb") as file:
                for chunk in response.iter_content(64 * 1024):
                    if not chunk:
                        continue

                    total += len(chunk)

                    if total > MAX_SIZE:
                        raise UserError("Файл слишком большой")
                    if time.monotonic() > deadline:
                        raise RuntimeError("Загрузка идёт слишком долго")

                    file.write(chunk)

            if total == 0:
                raise RuntimeError("Получен пустой файл")

            return filepath
        finally:
            response.close()

    raise RuntimeError("Слишком много перенаправлений")


def pack_gallery(files, folder):
    total = sum(os.path.getsize(p) for p in files)
    if total > MAX_SIZE:
        raise RuntimeError("Галерея слишком большая для отправки")

    archive = os.path.join(folder, "gallery.zip")

    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, path in enumerate(files, 1):
            zf.write(path, f"{i:03d}_{os.path.basename(path)}")

    if os.path.getsize(archive) > MAX_SIZE:
        raise RuntimeError("Архив слишком большой")

    return archive


def download_any(url, folder):
    validate_url(url)

    # 1. yt-dlp (видео, аудио, большинство сайтов)
    try:
        target = os.path.join(folder, "ytdlp")
        os.makedirs(target)
        return download_with_ytdlp(url, target)
    except Exception as error:
        log.warning("yt-dlp: %s", error)

    # 2. gallery-dl (фото и галереи)
    try:
        target = os.path.join(folder, "gallery")
        os.makedirs(target)
        files = download_with_gallery(url, target)

        if len(files) == 1:
            return files[0], "Файл из галереи"

        return pack_gallery(files, target), "Фотогалерея"
    except Exception as error:
        log.warning("gallery-dl: %s", error)

    # 3. Прямая ссылка на файл
    try:
        target = os.path.join(folder, "direct")
        os.makedirs(target)
        filepath = download_direct(url, target)
        return filepath, os.path.basename(filepath)
    except UserError:
        raise
    except Exception as error:
        log.warning("direct: %s", error)

    raise RuntimeError("Все способы загрузки не сработали")


# --- Хендлеры ----------------------------------------------------------------
@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "🐈‍⬛ Привет! Я dowlaund from cotenok!\n\n"
        "Отправь ссылку — попробую скачать видео, "
        "аудио, фотографии или файл.\n\n"
        "Я автоматически проверяю несколько способов загрузки."
    )


@dp.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        "📥 dowlaund from cotenok\n\n"
        "Просто отправь общедоступную ссылку.\n"
        "Поддерживаются видео, аудио, галереи и прямые файлы.\n"
        f"Лимит размера: {MAX_MB} МБ.\n"
        "Приватный и защищённый контент недоступен."
    )


@dp.message()
async def handle_link(message: Message):
    match = URL_RE.search(message.text or "")

    if not match:
        await message.answer("🐾 Отправь мне ссылку.")
        return

    url = match.group(0)

    user_id = message.from_user.id if message.from_user else message.chat.id
    now = time.monotonic()
    wait = USER_COOLDOWN - (now - last_request.get(user_id, 0))

    if wait > 0:
        await message.answer(f"⏱ Подожди ещё {int(wait) + 1} сек.")
        return

    last_request[user_id] = now

    status = await message.answer("⏳ Котёнок проверяет способы загрузки...")

    try:
        async with semaphore:
            with tempfile.TemporaryDirectory() as folder:
                filepath, title = await asyncio.to_thread(
                    download_any, url, folder
                )

                if os.path.getsize(filepath) > MAX_SIZE:
                    raise UserError("Файл слишком большой")

                file = FSInputFile(filepath)
                caption = f"🐈‍⬛ {title[:900]}"
                extension = os.path.splitext(filepath)[1].lower()

                if extension in VIDEO_EXTENSIONS:
                    await message.answer_video(
                        file, caption=caption, supports_streaming=True
                    )
                elif extension in AUDIO_EXTENSIONS:
                    await message.answer_audio(file, caption=caption)
                else:
                    await message.answer_document(file, caption=caption)

        await status.delete()

    except UserError as error:
        await status.edit_text(f"❌ {error}")

    except Exception:
        log.exception("Download error")
        await status.edit_text(
            "❌ Не удалось скачать материал.\n\n"
            "Возможно, сайт не поддерживается, "
            "ссылка недоступна или файл слишком большой."
        )


async def main():
    log.info("🐈‍⬛ dowlaund from cotenok запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
