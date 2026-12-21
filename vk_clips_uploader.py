"""Опциональная загрузка вертикального MP4 в VK Клипы через VK API shortVideo.create."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

import httpx

logger = logging.getLogger("yanmarket_bot.vk_clips_uploader")

VK_SHORT_VIDEO_CREATE_URL = "https://api.vk.com/method/shortVideo.create"
VK_API_VERSION = "5.199"


def is_vk_clips_configured(token: str = "") -> bool:
    return bool((token or os.getenv("VK_CLIPS_TOKEN", "")).strip())


def build_vk_clip_description(
    title: str = "",
    channel_mention: str = "@lovec_ym",
) -> str:
    mention = (channel_mention or "@lovec_ym").strip()
    username = mention.lstrip("@") if mention.startswith("@") else ""
    link_part = f"https://t.me/{username} ({mention})" if username else mention
    header = (title or "Топ подарков с Яндекс Маркета").strip()
    return f"{header}\nВсе скидки и ссылки в Telegram: {link_part}\n#яндексмаркет #подарки #скидки"


def _default_client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=120.0)


async def upload_vk_clip(
    video_path: Path | str,
    *,
    title: str = "",
    description: str = "",
    channel_mention: str = "@lovec_ym",
    token: str = "",
    group_id: str = "",
    wallpost: int = 1,
    dry_run: bool = False,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, Any]:
    """Создаёт VK Клип (shortVideo.create) и загружает MP4 на выданный upload_url."""
    path = Path(video_path)
    vk_token = (token or os.getenv("VK_CLIPS_TOKEN", "")).strip()
    raw_group = (group_id or os.getenv("VK_GROUP_ID", "")).strip()
    desc = description or build_vk_clip_description(title, channel_mention)

    file_size = path.stat().st_size if path.is_file() else 0
    params: dict[str, str] = {
        "v": VK_API_VERSION,
        "file_size": str(file_size),
        "wallpost": str(int(wallpost)),
        "description": desc,
    }
    if raw_group:
        try:
            params["group_id"] = str(abs(int(raw_group)))
        except ValueError:
            logger.warning("Игнорирую некорректный VK_GROUP_ID: %r", raw_group)

    if dry_run:
        return {
            "status": "dry_run",
            "platform": "vk_clips",
            "video_path": str(path),
            "configured": bool(vk_token),
            "params": params,
        }

    if not vk_token:
        logger.debug("VK Clips uploader skipped: VK_CLIPS_TOKEN is not set")
        return {
            "status": "skipped",
            "platform": "vk_clips",
            "reason": "missing_credentials",
        }

    if not path.is_file() or file_size == 0:
        raise FileNotFoundError(f"Видеофайл не найден или пустой: {path}")

    api_data = dict(params)
    api_data["access_token"] = vk_token
    api_data["file_size"] = str(file_size)
    video_bytes = path.read_bytes()
    factory = client_factory or _default_client_factory

    async with factory() as client:
        # 1. Получаем upload_url через shortVideo.create
        create_resp = await client.post(VK_SHORT_VIDEO_CREATE_URL, data=api_data)
        create_resp.raise_for_status()
        create_payload = create_resp.json()
        if "error" in create_payload:
            raise RuntimeError(f"VK API error: {create_payload['error']}")
        response = create_payload.get("response") or {}
        upload_url = str(response.get("upload_url") or "").strip()
        if not upload_url:
            raise RuntimeError(f"VK API shortVideo.create не вернул upload_url: {create_payload}")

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
                raise RuntimeError(f"VK upload error: {upload_payload['error']}")
            video_id = video_id or upload_payload.get("video_id")
            owner_id = owner_id or upload_payload.get("owner_id")
        except ValueError:
            pass

    ext_id = f"{owner_id}_{video_id}" if (owner_id is not None and video_id is not None) else str(video_id or "")
    clip_url = f"https://vk.com/clip{owner_id}_{video_id}" if (owner_id is not None and video_id is not None) else ""
    return {
        "status": "uploaded",
        "platform": "vk_clips",
        "id": ext_id,
        "url": clip_url,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Загрузка вертикального MP4 в VK Клипы")
    parser.add_argument("--video", required=True, help="Путь к .mp4 файлу")
    parser.add_argument("--title", default="Топ подарков с Яндекс Маркета", help="Заголовок/первая строка описания")
    parser.add_argument("--description", default="", help="Произвольное описание клипа")
    parser.add_argument("--channel", default="@lovec_ym", help="Упоминание Telegram-канала в описании")
    parser.add_argument("--group-id", default="", help="ID сообщества VK (опционально)")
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
            dry_run=args.dry_run,
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
