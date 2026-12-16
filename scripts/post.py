#!/usr/bin/env python3
"""Publish the next image from images/ to Telegram and MAX with a random caption."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import secrets
import sys
import tempfile
import time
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

MAX_API_BASE = "https://platform-api2.max.ru"
MAX_UPLOAD_TIMEOUT = 120
MAX_ATTACHMENT_RETRY_DELAYS = (3, 10, 30)
PLATFORM_CHOICES = ("both", "telegram", "max")
PLATFORM_NAMES = {"telegram": "Telegram", "max": "MAX"}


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


def make_pending(
    image_name: str,
    slot: str,
    caption: str,
    digest: str,
    delivered: list[str],
) -> dict[str, Any]:
    return {
        "image": image_name,
        "slot": slot,
        "caption": caption,
        "caption_hash": digest,
        "delivered": sorted(delivered),
    }


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {
            "version": 3,
            "posted": [],
            "last_caption": {},
            "caption_usage": {"post_1": [], "post_2": []},
            "pending": None,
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

    pending = data.get("pending")
    if pending is not None:
        if not isinstance(pending, dict):
            raise PostingError(f"В {STATE_PATH} поле 'pending' должно быть объектом или null")
        image_name = pending.get("image")
        caption = pending.get("caption")
        pending_slot = pending.get("slot")
        delivered = pending.get("delivered", [])
        if not isinstance(image_name, str) or not image_name:
            raise PostingError(f"В {STATE_PATH} поле 'pending.image' должно быть строкой")
        if not isinstance(caption, str):
            raise PostingError(f"В {STATE_PATH} поле 'pending.caption' должно быть строкой")
        if pending_slot not in {"post_1", "post_2"}:
            raise PostingError(
                f"В {STATE_PATH} поле 'pending.slot' должно быть 'post_1' или 'post_2'"
            )
        if not isinstance(delivered, list):
            raise PostingError(f"В {STATE_PATH} поле 'pending.delivered' должно быть списком")
        delivered_names = [
            str(item) for item in delivered if str(item) in PLATFORM_NAMES
        ]
        pending = make_pending(
            image_name=image_name,
            slot=str(pending_slot),
            caption=caption,
            digest=caption_hash(caption),
            delivered=delivered_names,
        )

    data["posted"] = posted
    data["last_caption"] = last_caption
    data["caption_usage"] = caption_usage
    data["pending"] = pending
    data["version"] = 3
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
            f"({len(caption)}). Telegram и MAX не примут такую подпись."
        )

    chosen_hash = caption_hash(caption)
    used_hashes.add(chosen_hash)
    return caption, chosen_hash, sorted(used_hashes)


def prepare_photo(image_path: Path, temp_dir: Path) -> Path:
    """Return a Telegram/MAX-friendly photo, converting it when necessary."""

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
                    f"Изображение {image_path.name} имеет неподходящие пропорции"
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


def send_telegram(token: str, channel_id: str, image_path: Path, caption: str) -> int | None:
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
    if not isinstance(payload, dict):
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


class MaxAttachmentNotReady(PostingError):
    """MAX still processes the uploaded file; the send should be retried."""


def _max_json(response: requests.Response, action: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if not response.ok or payload.get("code"):
        detail = payload.get("message") or response.text[:500] or "без описания"
        error_text = (
            f"MAX API вернул ошибку {response.status_code} ({action}): {detail}"
        )
        if payload.get("code") == "attachment.not.ready":
            raise MaxAttachmentNotReady(error_text)
        raise PostingError(error_text)
    return payload


def send_max(token: str, chat_id: str, image_path: Path, caption: str) -> str | None:
    mime_type = mimetypes.guess_type(image_path.name)[0] or "image/jpeg"
    headers = {"Authorization": token}

    try:
        slot_response = requests.post(
            f"{MAX_API_BASE}/uploads",
            params={"type": "image"},
            headers=headers,
            timeout=60,
        )
    except requests.RequestException as exc:
        raise PostingError(f"Сетевая ошибка при обращении к MAX: {exc}") from exc

    slot_payload = _max_json(slot_response, "upload slot")
    upload_url = slot_payload.get("url")
    if not isinstance(upload_url, str) or not upload_url:
        raise PostingError("MAX API не вернул URL для загрузки изображения")

    with image_path.open("rb") as photo:
        try:
            upload_response = requests.post(
                upload_url,
                headers=headers,
                files={"data": (image_path.name, photo, mime_type)},
                timeout=MAX_UPLOAD_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise PostingError(f"Сетевая ошибка при загрузке изображения в MAX: {exc}") from exc

    upload_payload = _max_json(upload_response, "image upload")
    photo_token: str | None = None
    photos = upload_payload.get("photos")
    if isinstance(photos, dict):
        for info in photos.values():
            if isinstance(info, dict) and isinstance(info.get("token"), str):
                photo_token = info["token"]
                break
            if isinstance(info, str) and info:
                photo_token = info
                break
    if not photo_token and isinstance(upload_payload.get("token"), str):
        photo_token = upload_payload["token"]
    if not photo_token:
        raise PostingError("MAX API не вернул токен загруженного изображения")

    message_body = {
        "text": caption,
        "attachments": [
            {"type": "image", "payload": {"token": photo_token}}
        ],
        "notify": True,
    }
    message_payload: dict[str, Any] = {}
    delays: list[int | None] = [None, *MAX_ATTACHMENT_RETRY_DELAYS]
    for attempt, delay in enumerate(delays):
        if delay is not None:
            print(f"MAX ещё обрабатывает изображение, повтор через {delay} с...")
            time.sleep(delay)
        try:
            message_response = requests.post(
                f"{MAX_API_BASE}/messages",
                params={"chat_id": chat_id},
                headers=headers,
                json=message_body,
                timeout=90,
            )
        except requests.RequestException as exc:
            raise PostingError(
                f"Сетевая ошибка при отправке сообщения в MAX: {exc}"
            ) from exc
        try:
            message_payload = _max_json(message_response, "send message")
            break
        except MaxAttachmentNotReady:
            if attempt == len(delays) - 1:
                raise

    message = message_payload.get("message")
    if isinstance(message, dict):
        body = message.get("body")
        inner = body if isinstance(body, dict) else message
        mid = inner.get("mid")
        if isinstance(mid, str):
            return mid
    return None


def main() -> int:
    slot = os.getenv("POST_SLOT", "").strip()
    if slot not in {"post_1", "post_2"}:
        report_error("POST_SLOT должен быть 'post_1' или 'post_2'")
        return 2

    platforms = os.getenv("POST_PLATFORMS", "both").strip().lower() or "both"
    if platforms not in PLATFORM_CHOICES:
        report_error("POST_PLATFORMS должен быть 'both', 'telegram' или 'max'")
        return 2

    dry_run = env_bool("DRY_RUN")
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    channel_id = os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
    max_token = os.getenv("MAX_BOT_TOKEN", "").strip()
    max_chat_id = os.getenv("MAX_CHAT_ID", "").strip()
    tg_ready = bool(tg_token and channel_id)
    max_ready = bool(max_token and max_chat_id)

    targets: list[str] = []
    if platforms in {"both", "telegram"}:
        if not tg_ready and not dry_run:
            report_error(
                "Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHANNEL_ID. "
                "Добавьте оба значения в Settings -> Secrets and variables -> "
                "Actions -> Secrets."
            )
            return 2
        targets.append("telegram")

    if platforms in {"both", "max"}:
        if max_ready:
            targets.append("max")
        elif platforms == "max" and not dry_run:
            report_error(
                "Не заданы MAX_BOT_TOKEN и/или MAX_CHAT_ID. "
                "Добавьте оба значения в Settings -> Secrets and variables -> "
                "Actions -> Secrets."
            )
            return 2
        else:
            print(
                "MAX пропущен: не заданы MAX_BOT_TOKEN и/или MAX_CHAT_ID. "
                "Добавьте оба значения в Secrets, чтобы публиковать и в MAX."
            )

    state = load_state()
    pending = state.get("pending")

    if pending:
        image = IMAGES_DIR / pending["image"]
        if not image.is_file():
            raise PostingError(
                f"Незавершённая публикация ссылается на отсутствующий файл: {image}"
            )
        caption = pending["caption"]
        caption_digest = pending["caption_hash"]
        pending_slot = pending["slot"]
        used_captions = sorted(
            set(state["caption_usage"].get(pending_slot, [])) | {caption_digest}
        )
        delivered = set(pending["delivered"])
        restart_images = False
        print(
            "Найдена незавершённая публикация: "
            f"{image.name}, уже доставлено: {', '.join(sorted(delivered)) or 'никому'}."
        )
    else:
        posted = {str(name) for name in state["posted"]}
        image, restart_images = find_next_image(posted)
        if image is None:
            print("В папке images/ нет изображений.")
            return 0

        caption, caption_digest, used_captions = choose_caption(
            slot,
            state["last_caption"],
            state["caption_usage"],
        )
        pending_slot = slot
        delivered = set()

    remaining = [platform for platform in targets if platform not in delivered]
    print(f"Слот: {pending_slot}")
    print(f"Изображение: {image.name}")
    print(f"Текст: {caption}")
    print(f"Платформы: {', '.join(targets) or 'нет'}")
    if delivered:
        print(f"Уже доставлено: {', '.join(sorted(delivered))}")

    if dry_run:
        print("DRY_RUN=true: публикация пропущена, состояние не изменено.")
        return 0

    if not remaining:
        print("Все выбранные платформы уже получили этот пост.")

    with tempfile.TemporaryDirectory(prefix="post-photo-") as temp_dir:
        prepared_image = prepare_photo(image, Path(temp_dir))

        if restart_images:
            print("Все изображения опубликованы. Начинаю новый круг.")
            state["posted"] = []

        new_delivered = list(delivered)
        for platform in remaining:
            try:
                if platform == "telegram":
                    message_id = send_telegram(
                        token=tg_token,
                        channel_id=channel_id,
                        image_path=prepared_image,
                        caption=caption,
                    )
                else:
                    message_id = send_max(
                        token=max_token,
                        chat_id=max_chat_id,
                        image_path=prepared_image,
                        caption=caption,
                    )
            except PostingError as exc:
                if new_delivered != list(delivered) or pending is None and new_delivered:
                    state["pending"] = make_pending(
                        image_name=image.name,
                        slot=pending_slot,
                        caption=caption,
                        digest=caption_digest,
                        delivered=new_delivered,
                    )
                    save_state(state)
                done = ", ".join(PLATFORM_NAMES[name] for name in sorted(new_delivered)) or "ничего"
                raise PostingError(
                    f"{exc} (доставлено: {done}; повторный запуск дошлёт остальное без дублей)"
                ) from exc

            new_delivered.append(platform)
            print(f"{PLATFORM_NAMES[platform]}: опубликовано, id={message_id}")

            if len(remaining) > 1 or pending is not None:
                state["pending"] = make_pending(
                    image_name=image.name,
                    slot=pending_slot,
                    caption=caption,
                    digest=caption_digest,
                    delivered=new_delivered,
                )
                save_state(state)

    state["posted"].append(image.name)
    state["last_caption"][pending_slot] = caption_digest
    state["caption_usage"][pending_slot] = used_captions
    state["pending"] = None
    save_state(state)
    print("Публикация завершена.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PostingError as exc:
        report_error(f"Ошибка: {exc}")
        raise SystemExit(1)
