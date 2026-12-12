"""Единая точка уведомлений администратора (ошибки, публикации, блокировки, дайджест)."""

from __future__ import annotations

import logging
from typing import Any

from config import Config

logger = logging.getLogger("yanmarket_bot.alerts")


def notification_targets(config: Config) -> list[int | str]:
    targets: list[int | str] = [config.admin_telegram_id]
    extra = (config.alerts_chat_id or "").strip()
    if extra and extra != str(config.admin_telegram_id):
        targets.append(extra)
    return targets


async def notify_admin(
    bot: Any,
    config: Config,
    text: str,
    *,
    alert: bool = False,
    reply_markup: Any = None,
) -> None:
    """Отправляет сообщение админу и (при заданном ALERTS_CHAT_ID) в отдельный чат алертов.

    Никогда не роняет обработчик: сбой уведомления логируется, но не прерывает воронку.
    """
    payload = ("⚠️ " + text) if alert else text
    for target in notification_targets(config):
        try:
            await bot.send_message(
                chat_id=target,
                text=payload,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except Exception as exc:  # noqa: BLE001 — уведомление не должно ломать публикацию
            logger.warning("Не удалось отправить уведомление в %s: %s", target, exc)
