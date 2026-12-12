"""Ретраи очереди публикаций и защита комиссии в process_scheduled_queue (Y2 + Y3)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import bot as bot_module
from monetization import BLOCKED_STATUS
from tests.conftest import ESCAPED_PARTNER_URL, MARKET_URL, PARTNER_URL, FakeBot, RecordingNotifier, make_config, make_post


def _past(minutes: int = 5) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _queue_post(db, **overrides) -> int:
    post = make_post()
    payload = {
        "original_url": post["original_url"],
        "normalized_key": post["normalized_key"],
        "affiliate_url": post["affiliate_url"],
        "erid": post["erid"],
        "post_text": post["post_text"],
        "status": "queued",
        "scheduled_at": _past(),
    }
    payload.update(overrides)
    return db.create_post(payload)


class FakeSender:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    async def __call__(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("канал отказал")
        return SimpleNamespace(message_id=777)


async def test_queue_guard_blocks_bare_link(
    db, fake_bot: FakeBot, notifier: RecordingNotifier, monkeypatch
) -> None:
    sender = FakeSender()
    monkeypatch.setattr(bot_module, "send_post_content", sender)
    cfg = make_config()
    post_id = _queue_post(db, affiliate_url=MARKET_URL)

    await bot_module.process_scheduled_queue(fake_bot, db, cfg, notify=notifier)

    assert sender.calls == []
    assert db.get_post(post_id)["status"] == BLOCKED_STATUS
    assert db.get_post(post_id)["blocked_reason"]
    assert any("заблокирована" in text for text in notifier.texts)
    assert all(alert is True for _, alert in notifier.calls)


async def test_queue_retries_three_times_then_failed(
    db, fake_bot: FakeBot, notifier: RecordingNotifier, monkeypatch
) -> None:
    sender = FakeSender(fail=True)
    monkeypatch.setattr(bot_module, "send_post_content", sender)
    cfg = make_config(queue_retry_delays_minutes=(0, 0, 0))
    post_id = _queue_post(db)

    for expected_retry in (1, 2, 3):
        await bot_module.process_scheduled_queue(fake_bot, db, cfg, notify=notifier)
        post = db.get_post(post_id)
        assert post["status"] == "queued"
        assert post["retry_count"] == expected_retry
        assert post["next_attempt_at"]

    await bot_module.process_scheduled_queue(fake_bot, db, cfg, notify=notifier)
    post = db.get_post(post_id)
    assert post["status"] == "failed"
    assert "исчерпаны ретраи" in post["blocked_reason"]
    assert len(sender.calls) == 4
    assert any("ретрай 1/3" in text for text in notifier.texts)
    assert any("ретрай 3/3" in text for text in notifier.texts)
    assert any("failed" in text for text in notifier.texts)


async def test_queue_publishes_and_notifies(
    db, fake_bot: FakeBot, notifier: RecordingNotifier, monkeypatch
) -> None:
    sender = FakeSender()
    monkeypatch.setattr(bot_module, "send_post_content", sender)
    cfg = make_config()
    post_id = _queue_post(db)

    await bot_module.process_scheduled_queue(fake_bot, db, cfg, notify=notifier)

    assert len(sender.calls) == 1
    assert sender.calls[0]["chat_id"] == cfg.channel_id
    assert ESCAPED_PARTNER_URL in sender.calls[0]["text"]
    post = db.get_post(post_id)
    assert post["status"] == "published"
    assert post["channel_message_id"] == 777
    assert post["published_at"]
    assert any("опубликован" in text for text in notifier.texts)
