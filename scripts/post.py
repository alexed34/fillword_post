#!/usr/bin/env python3
"""Publish the next image from images/ to Telegram with a random caption."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageOps, UnidentifiedImageError

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
IMAGES_DIR = ROOT / "images"
TEXTS_DIR = ROOT / "texts"
STATE_PATH = ROOT / "state" / "posted.json"

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
CAPTION_LIMIT = 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024
PHOTO_SIZE_TARGET = 9 * 1024 * 1024
MAX_DIMENSION_SUM = 10_000
MAX_ASPECT_RATIO = 20
MAX_RESIZE_SIDE = 2560


class PostingError(RuntimeError):
    """A user-facing error that should stop the workflow."""


def report_error(message: str) -> None:
    print(f"::error::{message}")
    print(message, file=sys.stderr)


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def caption_hash(caption: str) -> str:
    return hashlib.sha256(caption.encode("utf-8")).hexdigest()


def natural_key(path: Path) -> tuple[Any, ...]:
    parts = re.split(r"(\d+)", path.name.lower())
    return tuple(int(part) if part.isdigit() else part for part in parts)


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {
            "version": 2,
            "posted": [],
            "last_caption": {},
            "caption_usage": {"post_1": [], "post_2": []},
        }

    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PostingError(f"Не удалось прочитать {STATE_PATH}: {exc}") from exc

    if not isinstance(data, dict):
        raise PostingError(f"Некорректный JSON в {STATE_PATH}: ожидается объект")

    posted = data.get("posted", [])
    if not isinstance(posted, list):
        raise PostingError(f"В {STATE_PATH} поле 'posted' должно быть списком")

    last_caption = data.get("last_caption", {})
    if not isinstance(last_caption, dict):
        raise PostingError(f"В {STATE_PATH} поле 'last_caption' должно быть объектом")

    caption_usage = data.get("caption_usage")
    if caption_usage is None:
        caption_usage = {"post_1": [], "post_2": []}
    if not isinstance(caption_usage, dict):
        raise PostingError(f"В {STATE_PATH} поле 'caption_usage' должно быть объектом")

    for slot in ("post_1", "post_2"):
        used = caption_usage.get(slot, [])
        if not isinstance(used, list):
            raise PostingError(
                f"В {STATE_PATH} поле 'caption_usage.{slot}' должно быть списком"
            )
        caption_usage[slot] = [str(item) for item in used]

    data["posted"] = posted
    data["last_caption"] = last_caption
    data["caption_usage"] = caption_usage
    data["version"] = 2
    return data


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = STATE_PATH.with_suffix(".json.tmp")
    temp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(STATE_PATH)


def find_next_image(posted: set[str]) -> tuple[Path | None, bool]:
    if not IMAGES_DIR.is_dir():
        return None, False

    images = [
        path
        for path in IMAGES_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    images.sort(key=lambda path: (natural_key(path), path.name.lower()))
    if not images:
        return None, False

    for image in images:
        if image.name not in posted:
            return image, False

    # Все изображения уже отправлены — начинаем новый круг.
    return images[0], True


def find_text_file(slot: str) -> Path:
    candidates = [ROOT / f"{slot}.txt", TEXTS_DIR / f"{slot}.txt"]
    for path in candidates:
        if path.is_file():
            return path
    paths = " или ".join(str(path) for path in candidates)
    raise PostingError(f"Не найден файл с текстами: {paths}")


def choose_caption(
    slot: str,
    last_caption: dict[str, Any],
    caption_usage: dict[str, Any],
) -> tuple[str, str, list[str]]:
    text_path = find_text_file(slot)

    try:
        lines = text_path.read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError as exc:
        raise PostingError(f"Файл {text_path} должен быть в кодировке UTF-8") from exc
    except OSError as exc:
        raise PostingError(f"Не удалось прочитать {text_path}: {exc}") from exc

    variants: list[str] = []
    seen_hashes: set[str] = set()
    for line in lines:
        caption = line.strip()
        if not caption:
            continue
        digest = caption_hash(caption)
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        variants.append(caption)

    if not variants:
        raise PostingError(f"В файле {text_path} нет непустых строк с текстом")

    all_hashes = {caption_hash(line) for line in variants}
    used_hashes = {
        str(item)
        for item in caption_usage.get(slot, [])
        if isinstance(item, str)
    }
    used_hashes &= all_hashes
    available = [
        line for line in variants if caption_hash(line) not in used_hashes
    ]

    if not available:
        print(f"Все фразы для слота {slot} использованы. Начинаю новый круг.")
        used_hashes = set()
        available = variants

    last = last_caption.get(slot)
    if isinstance(last, str) and len(available) > 1:
        without_last = [
            line for line in available if caption_hash(line) != last
        ]
        if without_last:
            available = without_last

    caption = secrets.choice(available)
    if len(caption) > CAPTION_LIMIT:
        raise PostingError(
            f"Текст для слота {slot} длиннее {CAPTION_LIMIT} символов "
            f"({len(caption)}). Telegram не примет такую подпись."
        )

    chosen_hash = caption_hash(caption)
    used_hashes.add(chosen_hash)
    return caption, chosen_hash, sorted(used_hashes)


def prepare_photo(image_path: Path, temp_dir: Path) -> Path:
    """Return a Telegram-friendly photo, converting it when necessary."""

    try:
        with Image.open(image_path) as raw:
            orientation = raw.getexif().get(274, 1)
            source = ImageOps.exif_transpose(raw)
            width, height = source.size
            ratio = max(width / height, height / width)
            needs_conversion = (
                image_path.suffix.lower() not in {".jpg", ".jpeg", ".png"}
                or image_path.stat().st_size > PHOTO_SIZE_TARGET
                or width + height > MAX_DIMENSION_SUM
                or ratio > MAX_ASPECT_RATIO
                or orientation not in (None, 1)
            )
            if not needs_conversion:
                return image_path

            if source.mode in {"RGBA", "LA"} or (
                source.mode == "P" and "transparency" in source.info
            ):
                rgba = source.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.getchannel("A"))
                converted = background
            else:
                converted = source.convert("RGB")

            converted.thumbnail(
                (MAX_RESIZE_SIDE, MAX_RESIZE_SIDE),
                Image.Resampling.LANCZOS,
            )
            output_path = temp_dir / f"{image_path.stem}.jpg"
            quality = 90
            while quality >= 60:
                converted.save(output_path, "JPEG", quality=quality, optimize=True)
                if output_path.stat().st_size <= PHOTO_SIZE_TARGET:
                    break
                quality -= 10

            output_width, output_height = converted.size
            output_ratio = max(
                output_width / output_height,
                output_height / output_width,
            )
            if output_path.stat().st_size > MAX_PHOTO_BYTES:
                raise PostingError(f"Не удалось уменьшить {image_path.name} до 10 МБ")
            if (
                output_width + output_height > MAX_DIMENSION_SUM
                or output_ratio > MAX_ASPECT_RATIO
            ):
                raise PostingError(
                    f"Изображение {image_path.name} имеет неподходящие пропорции "
                    f"для Telegram"
                )

            print(
                f"Изображение подготовлено: {image_path.name} -> "
                f"{output_path.name} ({output_path.stat().st_size} байт)"
            )
            return output_path
    except UnidentifiedImageError as exc:
        raise PostingError(f"Не удалось открыть изображение: {image_path}") from exc
    except OSError as exc:
        raise PostingError(f"Ошибка чтения изображения {image_path}: {exc}") from exc


def send_photo(token: str, channel_id: str, image_path: Path, caption: str) -> int | None:
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    mime_type = mimetypes.guess_type(image_path.name)[0] or "image/jpeg"

    with image_path.open("rb") as photo:
        try:
            response = requests.post(
                url,
                data={"chat_id": channel_id, "caption": caption},
                files={"photo": (image_path.name, photo, mime_type)},
                timeout=90,
            )
        except requests.RequestException as exc:
            raise PostingError(f"Сетевая ошибка при обращении к Telegram: {exc}") from exc

    try:
        payload = response.json()
    except ValueError:
        payload = {}

    if not response.ok or not payload.get("ok"):
        description = payload.get("description") or response.text[:500] or "без описания"
        raise PostingError(
            f"Telegram API вернул ошибку {response.status_code}: {description}"
        )

    result = payload.get("result")
    if isinstance(result, dict):
        message_id = result.get("message_id")
        return message_id if isinstance(message_id, int) else None
    return None


def main() -> int:
    slot = os.getenv("POST_SLOT", "").strip()
    if slot not in {"post_1", "post_2"}:
        report_error("POST_SLOT должен быть 'post_1' или 'post_2'")
        return 2

    dry_run = env_bool("DRY_RUN")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    channel_id = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
    if not dry_run and (not token or not channel_id):
        report_error(
            "Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHANNEL_ID. "
            "Добавьте оба значения в Settings -> Secrets and variables -> "
            "Actions -> Secrets."
        )
        return 2

    state = load_state()
    posted = {str(name) for name in state["posted"]}
    image, restart_images = find_next_image(posted)
    if image is None:
        print("В папке images/ нет изображений.")
        return 0

    if restart_images:
        print("Все изображения опубликованы. Начинаю новый круг.")
        state["posted"] = []

    caption, caption_digest, used_captions = choose_caption(
        slot,
        state["last_caption"],
        state["caption_usage"],
    )
    print(f"Слот: {slot}")
    print(f"Изображение: {image.name}")
    print(f"Текст: {caption}")

    with tempfile.TemporaryDirectory(prefix="telegram-photo-") as temp_dir:
        prepared_image = prepare_photo(image, Path(temp_dir))
        if dry_run:
            print("DRY_RUN=true: публикация пропущена, состояние не изменено.")
            return 0
        message_id = send_photo(
            token=token,
            channel_id=channel_id,
            image_path=prepared_image,
            caption=caption,
        )

    state["posted"].append(image.name)
    state["last_caption"][slot] = caption_digest
    state["caption_usage"][slot] = used_captions
    save_state(state)
    print(f"Опубликовано. message_id={message_id}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PostingError as exc:
        report_error(f"Ошибка: {exc}")
        raise SystemExit(1)
