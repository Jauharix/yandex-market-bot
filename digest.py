"""Ежедневный дайджест: сколько постов, сколько с партнёрской ссылкой, блокировки, ссылки."""

from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from typing import Any

from config import Config


def build_digest_text(db: Any, config: Config, since_utc_iso: str | None = None) -> str:
    cutoff = since_utc_iso or (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    stats = db.get_digest_stats(cutoff)
    lines = [
        "📈 <b>Дайджест воронки Яндекс Маркета</b>",
        f"С {html.escape(cutoff)} (UTC)",
        f"Всего постов: <b>{stats['total']}</b>",
        f"Опубликовано: <b>{stats['published']}</b>",
        f"С партнёрской ссылкой: <b>{stats['with_affiliate']}</b>",
        f"Заблокировано без партнёрки: <b>{stats['blocked_no_affiliate']}</b>",
        f"В очереди: <b>{stats['queued']}</b>, ошибок: <b>{stats['failed']}</b>",
    ]
    if stats["affiliate_urls"]:
        lines.append("\n<b>Партнёрские ссылки опубликованных постов:</b>")
        for url in stats["affiliate_urls"][:20]:
            lines.append(f"• <code>{html.escape(str(url))}</code>")
    else:
        lines.append("\nПартнёрских ссылок за период нет.")
    return "\n".join(lines)


async def send_daily_digest(bot: Any, db: Any, config: Config, *, notify: Any = None) -> str:
    from alerts import notify_admin

    text = build_digest_text(db, config)
    await (notify or notify_admin)(bot, config, text)
    return text
