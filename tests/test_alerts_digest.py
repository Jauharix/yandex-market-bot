"""Единые уведомления админа и ежедневный дайджест (Y3)."""

from __future__ import annotations

from alerts import notification_targets, notify_admin
from digest import build_digest_text, send_daily_digest
from monetization import BLOCKED_STATUS
from tests.conftest import ESCAPED_PARTNER_URL, MARKET_URL, PARTNER_URL, FakeBot, RecordingNotifier, make_config


def test_notification_targets(config) -> None:
    assert notification_targets(config) == [config.admin_telegram_id]
    extra = make_config(alerts_chat_id="@alerts")
    assert notification_targets(extra) == [extra.admin_telegram_id, "@alerts"]


async def test_notify_admin_deduplicates_and_prefixes(config, fake_bot: FakeBot) -> None:
    cfg = make_config(alerts_chat_id="@alerts")
    await notify_admin(fake_bot, cfg, "Тестовое уведомление", alert=True)
    assert len(fake_bot.messages) == 2
    assert all(msg["text"].startswith("⚠️ ") for msg in fake_bot.messages)
    assert {msg["chat_id"] for msg in fake_bot.messages} == {cfg.admin_telegram_id, "@alerts"}


async def test_notify_admin_swallows_delivery_errors(config) -> None:
    class BrokenBot(FakeBot):
        async def send_message(self, **kwargs):
            raise RuntimeError("telegram down")

    await notify_admin(BrokenBot(), config, "не важно")  # не должно бросить


async def test_digest_text_from_records(db, notifier: RecordingNotifier, fake_bot: FakeBot) -> None:
    cfg = make_config()
    db.create_post(
        {"original_url": MARKET_URL, "normalized_key": "n1", "status": "published", "affiliate_url": PARTNER_URL}
    )
    db.create_post(
        {"original_url": MARKET_URL, "normalized_key": "n2", "status": BLOCKED_STATUS, "affiliate_url": MARKET_URL}
    )
    db.create_post(
        {"original_url": MARKET_URL, "normalized_key": "n3", "status": "queued", "affiliate_url": PARTNER_URL}
    )
    text = build_digest_text(db, cfg, "2000-01-01T00:00:00+00:00")
    assert "Всего постов: <b>3</b>" in text
    assert "Опубликовано: <b>1</b>" in text
    assert "С партнёрской ссылкой: <b>2</b>" in text
    assert "Заблокировано без партнёрки: <b>1</b>" in text
    assert ESCAPED_PARTNER_URL in text
    assert "Дайджест воронки" in text

    sent = await send_daily_digest(fake_bot, db, cfg, notify=notifier)
    # send_daily_digest сам выбирает окно «последние сутки», поэтому сравниваем тело без строки даты
    assert sent.splitlines()[2:] == text.splitlines()[2:]
    assert len(notifier.calls) == 1
