"""Опциональная загрузка вертикального MP4 в YouTube Shorts через YouTube Data API v3."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Callable

import httpx

logger = logging.getLogger("yanmarket_bot.youtube_uploader")

YOUTUBE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_UPLOAD_URL = (
    "https://www.googleapis.com/upload/youtube/v3/videos"
    "?uploadType=resumable&part=snippet,status"
)
YOUTUBE_STATS_URL = "https://www.googleapis.com/youtube/v3/channels"
YOUTUBE_CATEGORY_ID = "22"
YOUTUBE_PRIVACY_STATUS = "public"
MAX_SHORTS_TITLE_LEN = 95


def is_youtube_configured(
    client_id: str = "",
    client_secret: str = "",
    refresh_token: str = "",
) -> bool:
    cid = (client_id or os.getenv("YOUTUBE_CLIENT_ID", "")).strip()
    csec = (client_secret or os.getenv("YOUTUBE_CLIENT_SECRET", "")).strip()
    rtok = (refresh_token or os.getenv("YOUTUBE_REFRESH_TOKEN", "")).strip()
    return bool(cid and csec and rtok)


def build_shorts_title(raw_title: str, max_len: int = MAX_SHORTS_TITLE_LEN) -> str:
    """Формирует короткий кликабельный заголовок до 90 символов с тегом #shorts и без URL."""
    clean = _strip_urls(re.sub(r"\s+", " ", (raw_title or "").strip()))
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        clean = "Топ находок с Яндекс Маркета"
    if "#shorts" in clean.lower():
        if len(clean) <= max_len:
            return clean
        clean = re.sub(r"\s*#shorts\b", "", clean, flags=re.IGNORECASE).strip()

    suffix = " #shorts"
    budget = max(10, max_len - len(suffix))
    if len(clean) > budget:
        words = clean.split()
        kept: list[str] = []
        for word in words:
            cand = " ".join((*kept, word))
            if len(cand) <= budget or not kept:
                kept.append(word)
            else:
                break
        clean = " ".join(kept).rstrip(" ,;:-–—")
        if len(clean) > budget:
            clean = clean[:budget].rstrip(" ,;:-–—")
    return f"{clean}{suffix}"


_URL_STRIP_RE = re.compile(
    r"(?:"
    r"https?://\S+"
    r"|www\.\S+"
    r"|(?:t\.me|vk\.me|vk\.com|market\.yandex\.ru|ya\.cc|clck\.ru)(?:/\S*)?"
    r"|(?<!@)\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.(?:ru|com|org|net|me|cc|io|tv|gg|su|rf|рф)(?:/\S*)?"
    r")",
    re.IGNORECASE,
)


def _strip_urls(text: str) -> str:
    """Удаляет любые URL, короткие ссылки и голые домены из заголовков/описаний видео."""
    cleaned = _URL_STRIP_RE.sub("", text or "")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def build_shorts_description(
    channel_mention: str = "@lovec_ym",
    extra_lines: list[str] | None = None,
    *,
    is_new_year: bool = False,
) -> str:
    _ = channel_mention
    if is_new_year:
        lead = "Топ выгодных подарков и скидок с Яндекс Маркета."
        tags = "#яндексмаркет #скидки #находки #подарки #shorts"
    else:
        lead = "Топ выгодных находок и скидок с Яндекс Маркета."
        tags = "#яндексмаркет #скидки #находки #выгодно #shorts"
    lines = [
        lead,
        "👇 Все прямые ссылки на товары из видео и ежедневные скидки — в описании канала (переходи в профиль)!",
    ]
    if extra_lines:
        for line in extra_lines:
            cleaned = _strip_urls(line)
            if cleaned:
                lines.append(cleaned)
    lines.append(tags)
    return _strip_urls("\n".join(lines))


def build_youtube_metadata(title: str, description: str) -> dict[str, Any]:
    return {
        "snippet": {
            "title": build_shorts_title(title),
            "description": _strip_urls(description),
            "categoryId": YOUTUBE_CATEGORY_ID,
        },
        "status": {
            "privacyStatus": YOUTUBE_PRIVACY_STATUS,
            "selfDeclaredMadeForKids": False,
        },
    }


def _default_client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=120.0)


async def upload_youtube_short(
    video_path: Path | str,
    *,
    title: str = "",
    description: str = "",
    channel_mention: str = "@lovec_ym",
    is_new_year: bool = False,
    client_id: str = "",
    client_secret: str = "",
    refresh_token: str = "",
    dry_run: bool = False,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, Any]:
    """Загружает MP4 в YouTube Shorts (public, categoryId=22) по OAuth2 refresh_token."""
    path = Path(video_path)
    cid = (client_id or os.getenv("YOUTUBE_CLIENT_ID", "")).strip()
    csec = (client_secret or os.getenv("YOUTUBE_CLIENT_SECRET", "")).strip()
    rtok = (refresh_token or os.getenv("YOUTUBE_REFRESH_TOKEN", "")).strip()

    desc = description or build_shorts_description(channel_mention, is_new_year=is_new_year)
    metadata = build_youtube_metadata(title, desc)

    if dry_run:
        return {
            "status": "dry_run",
            "platform": "youtube",
            "video_path": str(path),
            "configured": bool(cid and csec and rtok),
            "metadata": metadata,
        }

    if not (cid and csec and rtok):
        logger.debug("YouTube uploader skipped: OAuth2 env vars are not set")
        return {
            "status": "skipped",
            "platform": "youtube",
            "reason": "missing_credentials",
        }

    if not path.is_file() or path.stat().st_size == 0:
        raise FileNotFoundError(f"Видеофайл не найден или пустой: {path}")

    video_bytes = path.read_bytes()
    factory = client_factory or _default_client_factory

    async with factory() as client:
        # 1. Получаем access_token по refresh_token
        token_resp = await client.post(
            YOUTUBE_TOKEN_URL,
            data={
                "client_id": cid,
                "client_secret": csec,
                "refresh_token": rtok,
                "grant_type": "refresh_token",
            },
        )
        token_resp.raise_for_status()
        access_token = str(token_resp.json().get("access_token") or "").strip()
        if not access_token:
            raise RuntimeError("YouTube OAuth2 не вернул access_token")

        # 2. Инициализируем resumable upload session
        init_resp = await client.post(
            YOUTUBE_UPLOAD_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(len(video_bytes)),
            },
            json=metadata,
        )
        init_resp.raise_for_status()
        upload_url = (init_resp.headers.get("Location") or init_resp.headers.get("location") or "").strip()
        if not upload_url:
            raise RuntimeError("YouTube API не вернул заголовок Location для загрузки MP4")

        # 3. Загружаем сам MP4
        put_resp = await client.put(
            upload_url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "video/mp4",
            },
            content=video_bytes,
        )
        put_resp.raise_for_status()
        payload = put_resp.json()
        video_id = str(payload.get("id") or "").strip()
        if not video_id:
            raise RuntimeError(f"YouTube API не вернул id загруженного видео: {payload}")

    return {
        "status": "uploaded",
        "platform": "youtube",
        "id": video_id,
        "url": f"https://youtube.com/shorts/{video_id}",
    }


async def fetch_youtube_channel_stats(
    channel_id: str = "UCZbzqvBgfGTYvTHkhVlv-oA",
    *,
    client_id: str = "",
    client_secret: str = "",
    refresh_token: str = "",
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, int] | None:
    """Читает статистику YouTube-канала (views/videos/subscribers, 1 единица квоты) через OAuth2."""
    cid = (client_id or os.getenv("YOUTUBE_CLIENT_ID", "")).strip()
    csec = (client_secret or os.getenv("YOUTUBE_CLIENT_SECRET", "")).strip()
    rtok = (refresh_token or os.getenv("YOUTUBE_REFRESH_TOKEN", "")).strip()
    ch = (channel_id or "").strip()
    if not (cid and csec and rtok and ch):
        return None

    factory = client_factory or _default_client_factory
    try:
        async with factory() as client:
            token_resp = await client.post(
                YOUTUBE_TOKEN_URL,
                data={
                    "client_id": cid,
                    "client_secret": csec,
                    "refresh_token": rtok,
                    "grant_type": "refresh_token",
                },
            )
            token_resp.raise_for_status()
            access_token = str(token_resp.json().get("access_token") or "").strip()
            if not access_token:
                return None

            stats_resp = await client.get(
                YOUTUBE_STATS_URL,
                params={"part": "statistics", "id": ch},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            stats_resp.raise_for_status()
            items = stats_resp.json().get("items") or []
            if not items:
                return None
            stats = items[0].get("statistics") or {}
            return {
                "views": int(stats.get("viewCount") or 0),
                "videos": int(stats.get("videoCount") or 0),
                "subscribers": int(stats.get("subscriberCount") or 0),
            }
    except Exception as exc:  # noqa: BLE001 — не роняем синхронизацию из-за внешней статистики
        logger.warning("Не удалось получить статистику YouTube-канала (%s): %s", ch, type(exc).__name__)
        return None


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Загрузка вертикального MP4 в YouTube Shorts")
    parser.add_argument("--video", required=True, help="Путь к .mp4 файлу")
    parser.add_argument("--title", default="Топ подарков с Яндекс Маркета", help="Заголовок ролика (до 90 символов)")
    parser.add_argument("--channel", default="@lovec_ym", help="Упоминание Telegram-канала в описании")
    parser.add_argument("--dry-run", action="store_true", help="Не отправлять HTTP-запросы, показать метаданные")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    result = asyncio.run(
        upload_youtube_short(
            args.video,
            title=args.title,
            channel_mention=args.channel,
            dry_run=args.dry_run,
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
