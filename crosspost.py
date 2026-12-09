#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Кросспостинг: канал Дзена -> стена сообщества ВКонтакте.

Без сторонних зависимостей: только стандартная библиотека Python 3.9+.

Что делает:
  1. Читает ленту канала Дзена через публичный JSON-эндпоинт.
  2. Сравнивает с state.json и берёт только новые посты.
  3. Скачивает обложку, загружает её в ВК и публикует запись от имени сообщества.

Запуск:
  python crosspost.py --dry-run     # показать, что будет опубликовано
  python crosspost.py               # реальная публикация (нужен VK_TOKEN)
"""

from __future__ import annotations

import argparse
import html
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DZEN_API = "https://dzen.ru/api/v3/launcher/export"
VK_API = "https://api.vk.com/method"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
MAX_STATE_ENTRIES = 2000


# --------------------------------------------------------------------------
# Конфигурация и состояние
# --------------------------------------------------------------------------

def load_json(path: Path, default):
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Ошибка в {path}: {exc}") from exc


def load_config(path: Path) -> dict:
    cfg = load_json(path, {})
    defaults = {
        "dzen_channel_id": "5ed0b8462240165e89010d76",
        "vk_group_id": 244108484,
        "vk_api_version": "5.199",
        "message_template": "{title}\n\n{excerpt}\n\nЧитать на Дзене: {link}{hashtags}",
        "max_excerpt": 700,
        "hashtags": "",
        "initial_backfill": 1,
        "max_posts_per_run": 3,
        "attach_images": True,
        "dry_run": False,
    }
    defaults.update(cfg or {})
    return defaults


def load_state(path: Path) -> dict:
    state = load_json(path, {})
    if not isinstance(state, dict):
        state = {}
    state.setdefault("version", 1)
    state.setdefault("seen", {})
    state.setdefault("last_run", None)
    if not isinstance(state["seen"], dict):
        state["seen"] = {}
    return state


def save_state(path: Path, state: dict) -> None:
    seen = state.get("seen", {})
    if len(seen) > MAX_STATE_ENTRIES:
        ordered = sorted(
            seen.items(),
            key=lambda kv: str(kv[1].get("at") or ""),
            reverse=True,
        )[:MAX_STATE_ENTRIES]
        state["seen"] = dict(ordered)
    state["last_run"] = utc_now()
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    tmp.replace(path)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {message}", flush=True)


# --------------------------------------------------------------------------
# Дзен
# --------------------------------------------------------------------------

def http_json(url: str, *, headers: dict | None = None, timeout: int = 30,
              retries: int = 3) -> dict:
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        request = urllib.request.Request(url, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            return json.loads(raw.decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Не удалось получить {url}: {last_error}")


def http_bytes(url: str, *, timeout: int = 60) -> tuple[bytes, str]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/avif,image/webp,image/jpeg,image/png,*/*",
            "Referer": "https://dzen.ru/",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        content_type = response.headers.get("Content-Type", "")
        return response.read(), content_type


def fetch_channel_items(channel_id: str, pages: int = 3) -> list[dict]:
    """Возвращает посты канала, от новых к старым (лента Дзена)."""
    url = (
        f"{DZEN_API}?channel_id={urllib.parse.quote(channel_id)}"
        f"&limit=20&lang=ru&country_code=ru"
    )
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Language": "ru",
        "Referer": f"https://dzen.ru/id/{channel_id}",
    }
    items: list[dict] = []
    seen_urls: set[str] = set()

    for page in range(max(1, pages)):
        if url in seen_urls:
            break
        seen_urls.add(url)

        data = http_json(url, headers=headers)
        if isinstance(data.get("error"), (str, dict)):
            raise RuntimeError(f"Дзен вернул ошибку: {data.get('errtext') or data['error']}")

        page_items = data.get("items") or []
        items.extend(page_items)
        log(f"Дзен: страница {page + 1}, постов: {len(page_items)}")

        more = data.get("more")
        next_url = more if isinstance(more, str) else (more or {}).get("link")
        if not page_items or not next_url:
            break
        url = next_url

    # Дедупликация на случай пересечения страниц.
    unique: list[dict] = []
    keys: set[str] = set()
    for item in items:
        key = item_key(item)
        if key and key not in keys:
            keys.add(key)
            unique.append(item)
    return unique


def item_key(item: dict) -> str:
    return str(
        item.get("publication_id")
        or item.get("publication_object_id")
        or item.get("share_link")
        or item.get("id")
        or ""
    )


def item_timestamp(item: dict) -> int:
    for field in ("publication_date", "date"):
        value = item.get(field)
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def item_link(item: dict) -> str:
    return str(item.get("share_link") or item.get("link") or "").strip()


def item_image(item: dict) -> str:
    return str(item.get("image") or "").strip()


def clean_text(value: str) -> str:
    value = html.unescape(str(value or ""))
    value = re.sub(r"<[^>]+>", " ", value)
    value = value.replace("\u00a0", " ")
    value = re.sub(r"[ \t\r\f\v]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def trim_text(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > int(limit * 0.6):
        cut = cut[:space]
    cut = cut.rstrip(" ,.;:—–-")
    return cut + "…"


def build_message(item: dict, cfg: dict) -> str:
    title = clean_text(item.get("title") or "")
    excerpt = trim_text(clean_text(item.get("text") or ""), int(cfg["max_excerpt"]))
    link = item_link(item)
    hashtags = str(cfg.get("hashtags") or "").strip()
    if hashtags and not hashtags.startswith("#"):
        hashtags = " ".join("#" + word for word in hashtags.split())

    message = str(cfg["message_template"]).format(
        title=title,
        excerpt=excerpt,
        link=link,
        hashtags=("\n\n" + hashtags) if hashtags else "",
    )
    message = re.sub(r"[ \t]+\n", "\n", message)
    message = re.sub(r"\n{3,}", "\n\n", message).strip()

    if len(message) > 16000:
        message = message[:15950].rsplit(" ", 1)[0].rstrip(" ,.;:—–-") + "…"
    return message


# --------------------------------------------------------------------------
# ВКонтакте
# --------------------------------------------------------------------------

class VKError(RuntimeError):
    def __init__(self, code: int, message: str):
        super().__init__(f"VK API {code}: {message}")
        self.code = code
        self.api_message = message

    def hint(self) -> str:
        hints = {
            5: "токен неверный или отозван — создайте новый ключ доступа сообщества",
            15: "нет доступа к сообществу — проверьте VK_GROUP_ID и права токена",
            100: "неверные параметры запроса",
            214: "токену не хватает права wall (или публикация запрещена)",
            219: "ссылка/контент заблокированы ВК",
        }
        return hints.get(self.code, "")


class VK:
    def __init__(self, token: str, version: str = "5.199", photo_token: str | None = None):
        self.token = token
        self.version = version
        self.photo_token = (photo_token or "").strip() or None

    @property
    def has_photo_token(self) -> bool:
        return bool(self.photo_token)

    def _call(self, token: str, method: str, **params):
        params.update({"access_token": token, "v": self.version})
        body = urllib.parse.urlencode(params).encode("utf-8")
        request = urllib.request.Request(
            f"{VK_API}/{method}",
            data=body,
            headers={
                "User-Agent": "dzen-vk-crossposter/1.0",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"VK HTTP {exc.code} при вызове {method}") from exc

        if "error" in payload:
            error = payload["error"]
            raise VKError(int(error.get("error_code", 0)), str(error.get("error_msg", "")))
        return payload.get("response")

    def call(self, method: str, **params):
        return self._call(self.token, method, **params)

    def _upload_file(self, upload_url: str, image: bytes, filename: str, mime: str) -> dict:
        boundary = "----crossposter" + uuid.uuid4().hex
        body = bytearray()
        body += f"--{boundary}\r\n".encode()
        body += (
            f'Content-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode()
        body += image
        body += f"\r\n--{boundary}--\r\n".encode()

        request = urllib.request.Request(
            upload_url,
            data=bytes(body),
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; dzen-vk-crossposter/1.0)",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        with urllib.request.urlopen(request, timeout=120) as response:
            uploaded = json.loads(response.read().decode("utf-8"))
        if not uploaded.get("photo"):
            raise RuntimeError("сервер ВК не принял файл изображения")
        return uploaded

    def upload_wall_photo(self, group_id: int, image: bytes, filename: str,
                          mime: str | None = None, attempts: int = 6) -> str:
        # Загрузка обложки на стену требует пользовательского ключа:
        # с ключом сообщества photos.getWallUploadServer возвращает error 27.
        if not self.photo_token:
            raise RuntimeError("не задан VK_USER_TOKEN — загрузка обложек недоступна")

        part_mime = mime or mimetypes.guess_type(filename)[0] or "image/jpeg"
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                upload = self._call(
                    self.photo_token, "photos.getWallUploadServer", group_id=group_id
                )
                uploaded = self._upload_file(upload["upload_url"], image, filename, part_mime)
                saved = self._call(
                    self.photo_token,
                    "photos.saveWallPhoto",
                    group_id=group_id,
                    server=uploaded["server"],
                    photo=uploaded["photo"],
                    hash=uploaded["hash"],
                )
                photo = saved[0]
                attachment = f"photo{photo['owner_id']}_{photo['id']}"
                if photo.get("access_key"):
                    attachment += f"_{photo['access_key']}"
                return attachment
            except VKError as exc:
                last_error = exc
                if exc.code in (5, 15, 27):
                    break
                if attempt < attempts:
                    time.sleep(4 * attempt)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < attempts:
                    time.sleep(4 * attempt)
        raise RuntimeError(f"не удалось загрузить обложку: {last_error}")

    def wall_post(self, group_id: int, message: str, attachment: str | None) -> int:
        params = {
            "owner_id": -abs(int(group_id)),
            "from_group": 1,
            "message": message,
        }
        if attachment:
            params["attachments"] = attachment
        result = self.call("wall.post", **params)
        return int(result["post_id"])


# --------------------------------------------------------------------------
# Основной сценарий
# --------------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Кросспостинг Дзен -> ВКонтакте")
    parser.add_argument("--config", default=str(ROOT / "config.json"))
    parser.add_argument("--state", default=os.environ.get("STATE_FILE", str(ROOT / "state.json")))
    parser.add_argument("--dry-run", action="store_true", help="ничего не публиковать")
    parser.add_argument("--pages", type=int, default=3, help="сколько страниц ленты читать")
    parser.add_argument("--max-posts", type=int, default=None, help="лимит постов за запуск")
    parser.add_argument("--backfill", type=int, default=None, help="сколько последних постов взять при первом запуске")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    args = parse_args(argv)
    cfg = load_config(Path(args.config))
    state_path = Path(args.state)
    state = load_state(state_path)

    channel_id = str(cfg["dzen_channel_id"]).strip()
    group_id = int(re.sub(r"\D", "", str(cfg["vk_group_id"])))
    max_posts = args.max_posts if args.max_posts is not None else int(cfg["max_posts_per_run"])
    token = os.environ.get("VK_TOKEN", "").strip()
    photo_token = os.environ.get("VK_USER_TOKEN", "").strip()
    dry_run = bool(args.dry_run or cfg.get("dry_run") or os.environ.get("DRY_RUN") == "1")

    log(f"Канал Дзена: {channel_id}")
    log(f"Сообщество ВК: {group_id} (owner_id={-group_id})")
    log(f"Режим: {'DRY-RUN (без публикации)' if dry_run else 'ПУБЛИКАЦИЯ'}")
    if not dry_run and not token:
        log("ОШИБКА: не задан VK_TOKEN. Добавьте секрет VK_TOKEN или запустите с --dry-run.")
        return 2
    if not dry_run and cfg.get("attach_images") and not photo_token:
        log("ВНИМАНИЕ: не задан VK_USER_TOKEN — обложки прикрепляться не будут.")

    try:
        items = fetch_channel_items(channel_id, pages=max(1, args.pages))
    except Exception as exc:  # noqa: BLE001 - верхний уровень, показываем причину
        log(f"ОШИБКА чтения Дзена: {exc}")
        return 2

    if not items:
        log("В ленте нет постов — выходим.")
        if dirty and not dry_run:
            state["last_run"] = utc_now()
            save_state(state_path, state)
        return 0

    seen = state["seen"]
    dirty = False
    postable = [
        item for item in items
        if item_key(item) not in seen and (item.get("title") or item.get("text"))
    ]
    not_postable = [item for item in items if item_key(item) not in seen and not (item.get("title") or item.get("text"))]

    for item in not_postable:
        seen[item_key(item)] = {
            "status": "skipped",
            "reason": "пустой пост (нет заголовка и текста)",
            "at": utc_now(),
        }
        dirty = True

    first_run = not any(entry.get("status") == "posted" for entry in seen.values())
    if first_run:
        backfill = args.backfill if args.backfill is not None else int(cfg.get("initial_backfill", 1))
        selected = postable[:max(0, backfill)]
        selected_keys = {item_key(item) for item in selected}

        # Старое не публикуем и не копим в очереди: помечаем как пропущенное,
        # иначе следующие запуски выложили бы весь архив канала.
        for item in items:
            key = item_key(item)
            if key and key not in selected_keys and key not in seen:
                seen[key] = {
                    "status": "skipped",
                    "reason": "стартовый бэкфилл",
                    "at": utc_now(),
                }
                dirty = True

        postable = selected
        log(f"Первый запуск: берём последние {max(0, backfill)} пост(ов), остальные помечаем пропущенными.")

    # Публикуем от старых к новым, чтобы стена шла в хронологическом порядке.
    postable.sort(key=lambda item: item_timestamp(item))
    if max_posts > 0:
        postable = postable[:max_posts]

    if not postable:
        log("Новых постов нет.")
        if dirty and not dry_run:
            state["last_run"] = utc_now()
            save_state(state_path, state)
        return 0

    vk = VK(token, str(cfg.get("vk_api_version", "5.199")), photo_token) if not dry_run else None
    posted_count = 0
    failed = False

    for item in postable:
        key = item_key(item)
        title = clean_text(item.get("title") or "")[:80]
        log(f"Пост: {title or '(без заголовка)'} — {item_link(item)}")

        message = build_message(item, cfg)
        if dry_run:
            print("\n----- ТЕКСТ ПОСТА -----")
            print(message)
            print("-----------------------\n")
            log(f"[dry-run] пост не опубликован, state не изменён: {key}")
            continue

        attachment = None
        image_url = item_image(item)
        if cfg.get("attach_images") and image_url:
            if not vk.has_photo_token:
                log("ПРЕДУПРЕЖДЕНИЕ: нет VK_USER_TOKEN — публикуем без обложки.")
            else:
                try:
                    image, content_type = http_bytes(image_url)
                    if not content_type.lower().startswith("image/"):
                        raise RuntimeError(f"неожиданный Content-Type: {content_type}")
                    clean_type = content_type.split(";")[0].strip()
                    ext = mimetypes.guess_extension(clean_type) or ".jpg"
                    if ext == ".jpe":
                        ext = ".jpg"
                    attachment = vk.upload_wall_photo(group_id, image, "cover" + ext, clean_type)
                    log(f"Обложка загружена: {attachment}")
                except VKError as exc:
                    if exc.code in (5, 15, 27):
                        log(f"ПРЕДУПРЕЖДЕНИЕ: VK_USER_TOKEN не может загружать обложки ({exc}). "
                            "Дальше публикуем без обложек — обновите токен.")
                        cfg["attach_images"] = False
                    else:
                        log(f"ПРЕДУПРЕЖДЕНИЕ: не удалось приложить обложку ({exc}). "
                            "Пропускаем пост до следующего запуска, чтобы не публиковать без фото.")
                        continue
                except Exception as exc:  # noqa: BLE001
                    log(f"ПРЕДУПРЕЖДЕНИЕ: не удалось приложить обложку ({exc}). "
                        "Пропускаем пост до следующего запуска, чтобы не публиковать без фото.")
                    continue

        try:
            post_id = vk.wall_post(group_id, message, attachment)
        except VKError as exc:
            log(f"ОШИБКА публикации: {exc}")
            if exc.hint():
                log(f"Подсказка: {exc.hint()}")
            failed = True
            break
        except Exception as exc:  # noqa: BLE001
            log(f"ОШИБКА публикации: {exc}")
            failed = True
            break

        seen[key] = {
            "status": "posted",
            "vk_post_id": post_id,
            "vk_url": f"https://vk.ru/wall-{group_id}_{post_id}",
            "title": title,
            "at": utc_now(),
        }
        dirty = True
        posted_count += 1
        log(f"Опубликовано: https://vk.ru/wall-{group_id}_{post_id}")
        if not dry_run:
            state["last_run"] = utc_now()
            save_state(state_path, state)
        time.sleep(4)

    if dirty and not dry_run:
        state["last_run"] = utc_now()
        save_state(state_path, state)
    log(f"Готово. Опубликовано постов: {posted_count}.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
