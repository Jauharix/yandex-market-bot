"""Органический контур @lovec_ym: атрибуция chat_member, invite-ссылки и синхронизация с AdROI Tracker."""

from __future__ import annotations

from datetime import datetime
import hashlib
import html
import json
import logging
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

from config import Config
from db import Database
from vk_clips_uploader import fetch_vk_clips_stats
from youtube_uploader import fetch_youtube_channel_stats

logger = logging.getLogger("yanmarket_bot.adroi_organic")

YT_CAMPAIGN_SLUG = "lovec-ym-organic-yt-shorts"
VK_CAMPAIGN_SLUG = "lovec-ym-organic-vk-clips"
YT_INVITE_NAME = "yt_shorts_organic"
VK_INVITE_NAME = "vk_clips_organic"
PRODUCT_NAME = "lovec_ym — находки Яндекс Маркета"
YT_CHANNEL_LABEL = "Organic: YouTube Shorts → @lovec_ym"
VK_CHANNEL_LABEL = "Organic: VK Clips → @lovec_ym"
INVITE_NOTIFIED_KEY = "organic_invite_links_notified"

_MEMBER_STATUSES = frozenset({"member", "administrator", "creator", "restricted"})
_OUT_STATUSES = frozenset({"left", "kicked"})


def hash_user_id(user_id: int) -> str:
    """Хеширует Telegram user_id (SHA-256[:16]) без хранения персонального ID в SQLite."""
    return hashlib.sha256(str(int(user_id)).encode("utf-8")).hexdigest()[:16]


def classify_invite_source(invite_name: str) -> str:
    """Маппит имя инвайт-ссылки на источник органики."""
    low = (invite_name or "").strip().lower()
    if low == YT_INVITE_NAME:
        return "youtube"
    if low == VK_INVITE_NAME:
        return "vk"
    return "other"


def _matches_channel(chat: Any, target_channel: str) -> bool:
    if chat is None or not target_channel:
        return False
    target = target_channel.strip().lower()
    chat_id = str(getattr(chat, "id", "") or "").strip().lower()
    username = str(getattr(chat, "username", "") or "").strip().lower()
    if target.startswith("@"):
        return username == target[1:]
    return chat_id == target or (username and username == target)


def _status_str(member_obj: Any) -> str:
    raw = getattr(member_obj, "status", "")
    return str(getattr(raw, "value", raw) or "").strip().lower()


def handle_chat_member_update(
    event: Any,
    db: Database,
    channel_id: str,
    *,
    update_id: int | None = None,
) -> str | None:
    """Фильтрует chat_member по каналу @lovec_ym и записывает join/leave в organic_events."""
    chat = getattr(event, "chat", None)
    if not _matches_channel(chat, channel_id):
        return None

    old_status = _status_str(getattr(event, "old_chat_member", None))
    new_status = _status_str(getattr(event, "new_chat_member", None))
    user = getattr(getattr(event, "new_chat_member", None), "user", None) or getattr(
        getattr(event, "old_chat_member", None), "user", None
    )
    user_id = getattr(user, "id", None)
    if user_id is None:
        return None
    user_hash = hash_user_id(int(user_id))

    if old_status in _OUT_STATUSES and new_status in _MEMBER_STATUSES:
        event_type = "join"
        invite_obj = getattr(event, "invite_link", None)
        invite_name = str(getattr(invite_obj, "name", "") or "").strip()
        source = classify_invite_source(invite_name)
    elif old_status in _MEMBER_STATUSES and new_status in _OUT_STATUSES:
        event_type = "leave"
        invite_name = ""
        source = db.get_last_organic_join_source(user_hash) or "other"
    else:
        return None

    recorded = db.record_organic_event(
        event_type=event_type,
        source=source,
        invite_link_name=invite_name,
        user_id_hash=user_hash,
        update_id=update_id,
    )
    if not recorded:
        return "duplicate"
    logger.info("Organic event recorded: type=%s source=%s invite=%s", event_type, source, invite_name or "-")
    return f"{event_type}:{source}"


async def ensure_organic_invite_links(
    bot: Any,
    db: Database,
    config: Config,
) -> dict[str, str]:
    """Идемпотентно создаёт инвайт-ссылки yt_shorts_organic и vk_clips_organic и один раз шлёт админу."""
    links: dict[str, str] = {}
    created_any = False

    for name in (YT_INVITE_NAME, VK_INVITE_NAME):
        setting_key = f"invite_link:{name}"
        existing_url = db.get_setting(setting_key, "").strip()
        if existing_url:
            links[name] = existing_url
            continue
        if bot is None:
            continue
        res = await bot.create_chat_invite_link(chat_id=config.channel_id, name=name)
        url = str(getattr(res, "invite_link", "") or "").strip()
        if url:
            db.set_setting(setting_key, url)
            links[name] = url
            created_any = True

    if bot is not None and links and (created_any or db.get_setting(INVITE_NOTIFIED_KEY, "") != "1"):
        yt_url = links.get(YT_INVITE_NAME, "не создана")
        vk_url = links.get(VK_INVITE_NAME, "не создана")
        msg = (
            "🔗 <b>Ссылки для шапок профилей YouTube и VK</b>\n\n"
            f"• <b>YouTube Shorts</b> (<code>{YT_INVITE_NAME}</code>):\n<code>{html.escape(yt_url)}</code>\n\n"
            f"• <b>VK Клипы</b> (<code>{VK_INVITE_NAME}</code>):\n<code>{html.escape(vk_url)}</code>\n\n"
            "⚠️ Вставлять СТРОГО в описание/шапку профиля канала YouTube и сообщества VK — "
            "НЕ в описания роликов!"
        )
        try:
            await bot.send_message(
                chat_id=config.admin_telegram_id,
                text=msg,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            db.set_setting(INVITE_NOTIFIED_KEY, "1")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось отправить инвайт-ссылки админу: %s", type(exc).__name__)

    return links


def _default_client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=20.0)


def _calc_pct(num: int, den: int | None) -> float | None:
    if den is None or den <= 0:
        return None
    return round(num / den * 100.0, 2)


def _format_campaign_note(
    *,
    platform_label: str,
    ts_msk: str,
    joins: int,
    leaves: int,
    net: int,
    clicks: int,
    member_count: int | None,
    uploaded_videos: int,
    platform_views: int | None,
    platform_videos_total: int | None,
    invite_name: str,
    extra_ref: str = "",
) -> str:
    view_to_join = _calc_pct(joins, platform_views)
    join_to_click = _calc_pct(clicks, joins)
    v2j_txt = f"{view_to_join:.2f}%" if view_to_join is not None else "н/д"
    j2c_txt = f"{join_to_click:.2f}%" if join_to_click is not None else "н/д"
    lines = [
        f"Organic sync ({ts_msk} МСК) · {platform_label}",
        f"Инвайт-ссылка (для шапки профиля, НЕ в роликах): {invite_name}",
        f"Подписчики по инвайту: вступили={joins}, вышли={leaves}, осталось={net}",
        f"Клики (AdROI): {clicks}",
        f"Конверсии: просмотр→вступление={v2j_txt}, вступление→клик={j2c_txt}",
        f"Всего подписчиков @lovec_ym: {member_count if member_count is not None else 'н/д'}",
        f"Опубликовано роликов (бот): {uploaded_videos}",
    ]
    if platform_views is not None:
        lines.append(
            f"Просмотры площадки: {platform_views} (всего видео на канале: {platform_videos_total if platform_videos_total is not None else 'н/д'})"
        )
    else:
        lines.append("Просмотры площадки: н/д")
    if extra_ref:
        lines.append(extra_ref)
    return "\n".join(lines)


async def ensure_adroi_organic_campaigns(
    api_url: str,
    *,
    yt_invite_url: str = "",
    vk_invite_url: str = "",
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, dict[str, Any]]:
    """Идемпотентно создаёт (или возвращает) 2 органические кампании с spend=0 в AdROI."""
    base = api_url.rstrip("/")
    factory = client_factory or _default_client_factory
    specs = {
        "youtube": {
            "product": PRODUCT_NAME,
            "channel": YT_CHANNEL_LABEL,
            "status": "active",
            "targetUrl": yt_invite_url or "https://t.me/lovec_ym",
            "utmSource": "youtube_shorts",
            "utmMedium": "organic",
            "utmCampaign": YT_CAMPAIGN_SLUG,
            "spend": 0,
            "note": "Канал UCZbzqvBgfGTYvTHkhVlv-oA. Ссылка только в шапке канала.",
        },
        "vk": {
            "product": PRODUCT_NAME,
            "channel": VK_CHANNEL_LABEL,
            "status": "active",
            "targetUrl": vk_invite_url or "https://t.me/lovec_ym",
            "utmSource": "vk_clips",
            "utmMedium": "organic",
            "utmCampaign": VK_CAMPAIGN_SLUG,
            "spend": 0,
            "note": "Органический трафик VK Клипы → @lovec_ym. Ссылка только в шапке сообщества.",
        },
    }

    result: dict[str, dict[str, Any]] = {}
    async with factory() as client:
        resp = await client.get(f"{base}/api/campaigns")
        resp.raise_for_status()
        campaigns = resp.json().get("campaigns") or []
        by_slug = {str(c.get("utmCampaign") or ""): c for c in campaigns}

        for key, spec in specs.items():
            existing = by_slug.get(spec["utmCampaign"])
            if existing:
                if spec["targetUrl"] != "https://t.me/lovec_ym" and existing.get("targetUrl") != spec["targetUrl"]:
                    patch_resp = await client.patch(
                        f"{base}/api/campaigns/{existing['id']}",
                        json={"targetUrl": spec["targetUrl"]},
                    )
                    patch_resp.raise_for_status()
                    existing = patch_resp.json().get("campaign") or existing
                result[key] = existing
            else:
                create_resp = await client.post(f"{base}/api/campaigns", json=spec)
                create_resp.raise_for_status()
                result[key] = create_resp.json()["campaign"]
    return result


async def sync_organic_to_adroi(
    bot: Any,
    db: Database,
    config: Config,
    *,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, Any]:
    """Собирает органические метрики @lovec_ym/YouTube/VK и синхронизирует 2 кампании в AdROI."""
    api_url = (getattr(config, "adroi_api_url", "") or "http://marketing_adroi:3000").rstrip("/")
    links = await ensure_organic_invite_links(bot, db, config)

    member_count: int | None = None
    if bot is not None:
        try:
            member_count = int(await bot.get_chat_member_count(config.channel_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось получить getChatMemberCount для %s: %s", config.channel_id, type(exc).__name__)

    organic = db.get_organic_stats()
    uploaded_counts = db.count_uploaded_videos_by_platform()

    yt_channel_id = getattr(config, "youtube_channel_id", "UCZbzqvBgfGTYvTHkhVlv-oA")
    yt_stats = await fetch_youtube_channel_stats(
        yt_channel_id,
        client_id=getattr(config, "youtube_client_id", ""),
        client_secret=getattr(config, "youtube_client_secret", ""),
        refresh_token=getattr(config, "youtube_refresh_token", ""),
        client_factory=client_factory,
    )
    vk_stats = await fetch_vk_clips_stats(
        token=getattr(config, "vk_clips_token", ""),
        group_id=getattr(config, "vk_group_id", ""),
        client_factory=client_factory,
    )

    campaigns = await ensure_adroi_organic_campaigns(
        api_url,
        yt_invite_url=links.get(YT_INVITE_NAME, ""),
        vk_invite_url=links.get(VK_INVITE_NAME, ""),
        client_factory=client_factory,
    )

    try:
        tz = ZoneInfo(config.timezone)
    except Exception:
        tz = ZoneInfo("Europe/Moscow")
    ts_msk = datetime.now(tz).strftime("%Y-%m-%d %H:%M")

    yt_bucket = organic["sources"].get("youtube", {"joins": 0, "leaves": 0, "net": 0})
    vk_bucket = organic["sources"].get("vk", {"joins": 0, "leaves": 0, "net": 0})
    yt_clicks = int(campaigns["youtube"].get("clicks") or 0)
    vk_clicks = int(campaigns["vk"].get("clicks") or 0)
    yt_views = yt_stats["views"] if yt_stats else None
    vk_views = vk_stats["views"] if vk_stats else None

    patches = {
        "youtube": {
            "spend": 0,
            "leads": yt_bucket["joins"],
            "note": _format_campaign_note(
                platform_label="YouTube Shorts",
                ts_msk=ts_msk,
                joins=yt_bucket["joins"],
                leaves=yt_bucket["leaves"],
                net=yt_bucket["net"],
                clicks=yt_clicks,
                member_count=member_count,
                uploaded_videos=uploaded_counts.get("youtube", 0),
                platform_views=yt_views,
                platform_videos_total=yt_stats["videos"] if yt_stats else None,
                invite_name=YT_INVITE_NAME,
                extra_ref=f"YouTube Channel ID: {yt_channel_id}",
            ),
        },
        "vk": {
            "spend": 0,
            "leads": vk_bucket["joins"],
            "note": _format_campaign_note(
                platform_label="VK Clips",
                ts_msk=ts_msk,
                joins=vk_bucket["joins"],
                leaves=vk_bucket["leaves"],
                net=vk_bucket["net"],
                clicks=vk_clicks,
                member_count=member_count,
                uploaded_videos=uploaded_counts.get("vk", 0),
                platform_views=vk_views,
                platform_videos_total=vk_stats["videos"] if vk_stats else None,
                invite_name=VK_INVITE_NAME,
            ),
        },
    }

    factory = client_factory or _default_client_factory
    updated: dict[str, dict[str, Any]] = {}
    async with factory() as client:
        for key, payload in patches.items():
            cid = campaigns[key]["id"]
            resp = await client.patch(f"{api_url}/api/campaigns/{cid}", json=payload)
            resp.raise_for_status()
            updated[key] = resp.json().get("campaign") or campaigns[key]

    funnel = {
        "youtube": {
            "videos": uploaded_counts.get("youtube", 0),
            "views": yt_views,
            "joins": yt_bucket["joins"],
            "clicks": int(updated["youtube"].get("clicks") or 0),
            "view_to_join_pct": _calc_pct(yt_bucket["joins"], yt_views),
            "join_to_click_pct": _calc_pct(int(updated["youtube"].get("clicks") or 0), yt_bucket["joins"]),
        },
        "vk": {
            "videos": uploaded_counts.get("vk", 0),
            "views": vk_views,
            "joins": vk_bucket["joins"],
            "clicks": int(updated["vk"].get("clicks") or 0),
            "view_to_join_pct": _calc_pct(vk_bucket["joins"], vk_views),
            "join_to_click_pct": _calc_pct(int(updated["vk"].get("clicks") or 0), vk_bucket["joins"]),
        },
    }

    summary = {
        "synced_at_msk": ts_msk,
        "member_count": member_count,
        "invite_links": links,
        "organic": organic,
        "uploaded_videos": uploaded_counts,
        "yt_stats": yt_stats,
        "vk_stats": vk_stats,
        "funnel": funnel,
        "campaigns": {
            "youtube": {
                "id": updated["youtube"]["id"],
                "clicks": updated["youtube"].get("clicks", 0),
                "leads": updated["youtube"].get("leads", 0),
                "spend": updated["youtube"].get("spend", 0),
            },
            "vk": {
                "id": updated["vk"]["id"],
                "clicks": updated["vk"].get("clicks", 0),
                "leads": updated["vk"].get("leads", 0),
                "spend": updated["vk"].get("spend", 0),
            },
        },
    }
    db.set_setting("last_organic_funnel_json", json.dumps(summary, ensure_ascii=False))
    logger.info(
        "AdROI organic sync OK: yt_id=%s vk_id=%s members=%s yt_views=%s yt_joins=%s yt_clicks=%s vk_views=%s",
        summary["campaigns"]["youtube"]["id"],
        summary["campaigns"]["vk"]["id"],
        member_count,
        yt_views,
        yt_bucket["joins"],
        funnel["youtube"]["clicks"],
        vk_views,
    )
    return summary
