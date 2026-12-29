"""Публикация поста с обязательной проверкой комиссии (используется кнопкой
«Опубликовать сейчас»; очередь имеет собственную логику ретраев)."""

from __future__ import annotations

import asyncio
import html
import logging
from typing import Any, Awaitable, Callable

from config import Config
from db import utc_now_iso
from deal_metrics import mark_published, telegram_post_text
from market_research import PRICE_CHECK_BLOCKED, evaluate_price_gate
from monetization import BLOCKED_STATUS, block_unmonetized, check_monetization
from vk_group import crosspost_deal

logger = logging.getLogger("yanmarket_bot.publishing")

_SAFE_CONNECT_MARKERS = (
    "cannot connect to host",
    "connection reset by peer",
    "connection refused",
    "clientconnectorerror",
    "temporary failure in name resolution",
    "network is unreachable",
)

_AMBIGUOUS_DELIVERY_MARKERS = (
    "timed out",
    "read timeout",
    "timeout",
    "server disconnected",
)


def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    return chain


def is_ambiguous_delivery_error(exc: BaseException) -> bool:
    """True для таймаутов/обрывов ответа, когда статус доставки в Telegram неизвестен.

    При таких ошибках повторная отправка вслепую запрещена во избежание дублей.
    """
    for err in _iter_exception_chain(exc):
        name = type(err).__name__.lower()
        if isinstance(err, (TimeoutError, asyncio.TimeoutError)) or "timeout" in name:
            return True
        msg = str(err).lower()
        if any(marker in msg for marker in ("read timeout", "timed out", "server disconnected")):
            return True
    return False


def is_safe_retryable_network_error(exc: BaseException) -> bool:
    """True ТОЛЬКО для явных сбоев до установки соединения/отправки тела запроса."""
    if is_ambiguous_delivery_error(exc):
        return False
    for err in _iter_exception_chain(exc):
        name = type(err).__name__.lower()
        if isinstance(err, (ConnectionRefusedError, ConnectionResetError)):
            return True
        if name in ("clientconnectorerror", "clientoserror"):
            return True
        if name == "telegramnetworkerror" or isinstance(err, OSError):
            msg = str(err).lower()
            if any(marker in msg for marker in _SAFE_CONNECT_MARKERS):
                return True
    return False


def _is_already_published(post: dict[str, Any] | None) -> bool:
    if not post:
        return False
    if str(post.get("status") or "") == "published":
        return True
    msg_id = post.get("channel_message_id")
    return msg_id is not None and str(msg_id).strip() != ""


async def publish_post(
    bot: Any,
    db: Any,
    config: Config,
    post: dict[str, Any],
    sender: Callable[..., Awaitable[Any]],
    *,
    notify: Any = None,
    reply_markup: Any = None,
    max_network_retries: int = 2,
    retry_delays: tuple[float, ...] = (2.0, 5.0),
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

    attempts_allowed = max(1, 1 + max(0, int(max_network_retries)))
    sent: Any = None
    last_exc: Exception | None = None

    for attempt in range(attempts_allowed):
        current = db.get_post(post_id) if hasattr(db, "get_post") else post
        if _is_already_published(current):
            logger.info("Пост #%s уже опубликован (channel_message_id=%s) — повтор пропущен", post_id, current.get("channel_message_id") if current else None)
            return "published"

        try:
            sent = await sender(
                bot=bot,
                chat_id=config.channel_id,
                text=telegram_post_text(db, config, post),
                photo_ref=post.get("photo_ref") or "",
            )
            last_exc = None
            break
        except Exception as exc:  # noqa: BLE001 — отказ канала должен стать алертом, не падением хендлера
            last_exc = exc
            if is_ambiguous_delivery_error(exc):
                logger.error(
                    "Неопределённый результат доставки поста #%s (%s) — повтор отключён во избежание дубля",
                    post_id, type(exc).__name__,
                )
                db.update_post(
                    post_id,
                    status="failed",
                    blocked_reason=f"неопределённый результат доставки (повтор отключён во избежание дубля): {exc}",
                )
                await send(
                    bot,
                    config,
                    f"⚠️ Пост #{post_id}: неопределённый результат доставки в Telegram "
                    f"(повтор отключён во избежание дубля): "
                    f"<code>{html.escape(str(exc))}</code>",
                    alert=True,
                )
                return "failed"

            if is_safe_retryable_network_error(exc) and attempt + 1 < attempts_allowed:
                delay = retry_delays[min(attempt, len(retry_delays) - 1)] if retry_delays else 0.0
                logger.warning(
                    "Сетевой сбой до отправки поста #%s (попытка %s/%s): %s — retry через %.1fс",
                    post_id, attempt + 1, attempts_allowed, exc, delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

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

    if last_exc is not None:
        db.update_post(post_id, status="failed", blocked_reason=f"отказ канала: {last_exc}")
        return "failed"

    db.update_post(
        post_id,
        status="published",
        published_at=utc_now_iso(),
        channel_message_id=getattr(sent, "message_id", None),
        blocked_reason="",
    )
    await after_telegram_publish(db, config, post)
    await send(bot, config, f"✅ Пост #{post_id} опубликован в канал (ссылка партнёрская)")
    return "published"


async def after_telegram_publish(db: Any, config: Config, post: dict[str, Any]) -> None:
    mark_published(db, post, "telegram")
    if not config.vk_group_crosspost_enabled:
        return
    try:
        await crosspost_deal(db, config, post)
    except Exception:
        logger.exception("Сбой кросспостинга VK после публикации Telegram #%s", post["id"])
