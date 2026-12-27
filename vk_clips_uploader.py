"""Опциональная загрузка вертикального MP4 в VK Клипы через VK API shortVideo.create."""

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

from youtube_uploader import _strip_urls

logger = logging.getLogger("yanmarket_bot.vk_clips_uploader")

VK_SHORT_VIDEO_CREATE_URL = "https://api.vk.com/method/shortVideo.create"
VK_VIDEO_GET_URL = "https://api.vk.com/method/video.get"
VK_API_VERSION = "5.199"
_ACCESS_TOKEN_RE = re.compile(r"access_token=[^&\s]+", re.IGNORECASE)


def parse_positive_vk_group_id(raw_group: str | int | None) -> int | None:
    """Принимает строго положительный числовой ID сообщества VK (не пусто, не 0, не отрицательный)."""
    text = str(raw_group if raw_group is not None else "").strip()
    if not text or not text.isdigit():
        return None
    val = int(text)
    return val if val > 0 else None


def is_vk_clips_configured(token: str = "", group_id: str | int = "") -> bool:
    vk_token = (token or os.getenv("VK_CLIPS_TOKEN", "")).strip()
    raw_group = str(group_id if str(group_id).strip() else os.getenv("VK_GROUP_ID", "")).strip()
    return bool(vk_token and parse_positive_vk_group_id(raw_group) is not None)


def sanitize_vk_error(err: Any, *, token: str = "") -> str:
    """Возвращает безопасную краткую строку ошибки VK API без токенов и сырых дампов."""
    if isinstance(err, dict):
        code = err.get("error_code")
        msg = str(err.get("error_msg") or "unknown error").strip()
        prefix = f"VK error {code}" if code is not None else "VK error"
        if str(code) == "5":
            text = f"{prefix} [auth/IP issue]: {msg}"
        else:
            text = f"{prefix}: {msg}"
    else:
        text = str(err or "unknown error").strip()

    if token:
        text = text.replace(token, "[REDACTED]")
    text = _ACCESS_TOKEN_RE.sub("access_token=[REDACTED]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:240]


def build_vk_clip_description(
    title: str = "",
    channel_mention: str = "@lovec_ym",
) -> str:
    """Формирует описание VK Клипа СТРОГО без URL/доменов (только призыв в описание сообщества)."""
    _ = channel_mention
    raw_header = re.sub(r"\s*#shorts\b", "", (title or ""), flags=re.IGNORECASE).strip()
    header = _strip_urls(raw_header or "Топ находок · Яндекс Маркет") or "Топ находок · Яндекс Маркет"
    lines = [
        header,
        "👇 Все прямые ссылки на товары из видео и ежедневные скидки — в описании сообщества/профиля!",
        "#яндексмаркет #скидки #находки #выгодно",
    ]
    return _strip_urls("\n".join(lines))


def _default_client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=120.0)


async def upload_vk_clip(
    video_path: Path | str,
    *,
    title: str = "",
    description: str = "",
    channel_mention: str = "@lovec_ym",
    token: str = "",
    group_id: str | int = "",
    wallpost: int = 1,
    dry_run: bool = False,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, Any]:
    """Создаёт VK Клип (shortVideo.create) строго от имени сообщества и загружает MP4."""
    path = Path(video_path)
    vk_token = (token or os.getenv("VK_CLIPS_TOKEN", "")).strip()
    raw_group = str(group_id if str(group_id).strip() else os.getenv("VK_GROUP_ID", "")).strip()
    parsed_group_id = parse_positive_vk_group_id(raw_group)
    desc = _strip_urls(description) if description else build_vk_clip_description(title, channel_mention)
    if not desc:
        desc = build_vk_clip_description(title, channel_mention)

    file_size = path.stat().st_size if path.is_file() else 0
    params: dict[str, str] = {
        "v": VK_API_VERSION,
        "file_size": str(file_size),
        "wallpost": str(int(wallpost)),
        "description": desc,
    }
    if parsed_group_id is not None:
        params["group_id"] = str(parsed_group_id)

    if dry_run:
        return {
            "status": "dry_run",
            "platform": "vk",
            "video_path": str(path),
            "configured": bool(vk_token and parsed_group_id is not None),
            "params": params,
        }

    if not vk_token or parsed_group_id is None:
        logger.info("VK Clips disabled: missing token or group_id")
        return {
            "status": "skipped",
            "platform": "vk",
            "reason": "missing_token_or_group_id",
        }

    if not path.is_file() or file_size == 0:
        raise FileNotFoundError(f"Видеофайл не найден или пустой: {path}")

    api_data = dict(params)
    api_data["access_token"] = vk_token
    api_data["group_id"] = str(parsed_group_id)
    api_data["file_size"] = str(file_size)
    video_bytes = path.read_bytes()
    factory = client_factory or _default_client_factory

    async with factory() as client:
        # 1. Получаем upload_url через shortVideo.create
        create_resp = await client.post(VK_SHORT_VIDEO_CREATE_URL, data=api_data)
        create_resp.raise_for_status()
        create_payload = create_resp.json()
        if "error" in create_payload:
            raise RuntimeError(sanitize_vk_error(create_payload["error"], token=vk_token))
        response = create_payload.get("response") or {}
        upload_url = str(response.get("upload_url") or "").strip()
        if not upload_url:
            raise RuntimeError("VK API shortVideo.create не вернул upload_url")

        video_id = response.get("video_id")
        owner_id = response.get("owner_id")

        # 2. Загружаем MP4 на выданный upload_url
        upload_resp = await client.post(
            upload_url,
            files={"file": (path.name, video_bytes, "video/mp4")},
        )
        upload_resp.raise_for_status()
        try:
            upload_payload = upload_resp.json()
            if isinstance(upload_payload, dict) and "error" in upload_payload:
                raise RuntimeError(sanitize_vk_error(upload_payload["error"], token=vk_token))
            video_id = video_id or upload_payload.get("video_id")
            owner_id = owner_id or upload_payload.get("owner_id")
        except ValueError:
            pass

    ext_id = f"{owner_id}_{video_id}" if (owner_id is not None and video_id is not None) else str(video_id or "")
    clip_url = f"https://vk.com/clip{owner_id}_{video_id}" if (owner_id is not None and video_id is not None) else ""
    return {
        "status": "uploaded",
        "platform": "vk",
        "id": ext_id,
        "url": clip_url,
    }


async def fetch_vk_clips_stats(
    *,
    token: str = "",
    group_id: str | int = "",
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, int] | None:
    """Читает суммарные просмотры видео/клипов сообщества VK (если заданы оба ключа)."""
    vk_token = (token or os.getenv("VK_CLIPS_TOKEN", "")).strip()
    raw_group = str(group_id if str(group_id).strip() else os.getenv("VK_GROUP_ID", "")).strip()
    parsed_group_id = parse_positive_vk_group_id(raw_group)
    if not vk_token or parsed_group_id is None:
        return None

    factory = client_factory or _default_client_factory
    try:
        async with factory() as client:
            resp = await client.post(
                VK_VIDEO_GET_URL,
                data={
                    "owner_id": str(-parsed_group_id),
                    "count": "50",
                    "v": VK_API_VERSION,
                    "access_token": vk_token,
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            if "error" in payload:
                logger.warning("VK video.get failed: %s", sanitize_vk_error(payload["error"], token=vk_token))
                return None
            items = (payload.get("response") or {}).get("items") or []
            total_views = sum(int(item.get("views") or 0) for item in items if isinstance(item, dict))
            return {
                "views": total_views,
                "videos": int((payload.get("response") or {}).get("count") or len(items)),
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось получить статистику VK Клипов: %s", sanitize_vk_error(exc, token=vk_token))
        return None


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Загрузка вертикального MP4 в VK Клипы")
    parser.add_argument("--video", required=True, help="Путь к .mp4 файлу")
    parser.add_argument("--title", default="Топ находок · Яндекс Маркет", help="Заголовок/первая строка описания")
    parser.add_argument("--description", default="", help="Произвольное описание клипа (URL вырезаются)")
    parser.add_argument("--channel", default="@lovec_ym", help="Упоминание канала")
    parser.add_argument("--group-id", default="", help="Положительный числовой ID сообщества VK")
    parser.add_argument("--wallpost", type=int, default=1, help="Публиковать на стене сообщества (1/0)")
    parser.add_argument("--dry-run", action="store_true", help="Не отправлять HTTP-запросы, показать параметры")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    result = asyncio.run(
        upload_vk_clip(
            args.video,
            title=args.title,
            description=args.description,
            channel_mention=args.channel,
            group_id=args.group_id,
            wallpost=args.wallpost,
            dry_run=args.dry_run,
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
