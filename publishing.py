"""Публикация поста с обязательной проверкой комиссии (используется кнопкой
«Опубликовать сейчас»; очередь имеет собственную логику ретраев)."""

from __future__ import annotations

import html
import logging
from typing import Any, Awaitable, Callable

from config import Config
from db import utc_now_iso
from market_research import PRICE_CHECK_BLOCKED, evaluate_price_gate
from monetization import BLOCKED_STATUS, block_unmonetized, check_monetization

logger = logging.getLogger("yanmarket_bot.publishing")


async def publish_post(
    bot: Any,
    db: Any,
    config: Config,
    post: dict[str, Any],
    sender: Callable[..., Awaitable[Any]],
    *,
    notify: Any = None,
    reply_markup: Any = None,
) -> str:
    """Возвращает 'published' | 'blocked_no_affiliate' | 'blocked_no_price_check' | 'failed'.
    В канал уходит только монетизированный пост с подтверждённой выгодой цены."""
    from alerts import notify_admin

    send = notify or notify_admin
    post_id = int(post["id"])
    ok, reason = check_monetization(
        post, config.ad_label_template, config.ad_label_no_erid,
        require_ad_label=config.show_ad_footer,
    )
    if not ok:
        await block_unmonetized(bot, db, config, post, reason, notify=send, reply_markup=reply_markup)
        return BLOCKED_STATUS

    price_ok, price_reason = evaluate_price_gate(post, config)
    if not price_ok:
        await block_unmonetized(
            bot, db, config, post, price_reason,
            notify=send, reply_markup=reply_markup, status=PRICE_CHECK_BLOCKED,
        )
        return PRICE_CHECK_BLOCKED

    try:
        sent = await sender(
            bot=bot,
            chat_id=config.channel_id,
            text=post["post_text"],
            photo_ref=post.get("photo_ref") or "",
        )
    except Exception as exc:  # noqa: BLE001 — отказ канала должен стать алертом, не падением хендлера
        logger.exception("Ошибка публикации поста #%s в канал", post_id)
        db.update_post(post_id, status="failed", blocked_reason=f"отказ канала: {exc}")
        await send(
            bot,
            config,
            f"❌ Пост #{post_id} не опубликован: отказ канала "
            f"<code>{html.escape(str(exc))}</code>",
            alert=True,
        )
        return "failed"

    db.update_post(
        post_id,
        status="published",
        published_at=utc_now_iso(),
        channel_message_id=getattr(sent, "message_id", None),
        blocked_reason="",
    )
    await send(bot, config, f"✅ Пост #{post_id} опубликован в канал (ссылка партнёрская)")
    return "published"
