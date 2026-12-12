"""Публикация поста: только монетизированный пост уходит в канал."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from monetization import BLOCKED_STATUS
from publishing import publish_post
from tests.conftest import ESCAPED_PARTNER_URL, MARKET_URL, PARTNER_URL, FakeBot, RecordingNotifier, make_config, make_post


class Sender:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    async def __call__(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("channel refused")
        return SimpleNamespace(message_id=555)


async def test_publish_post_blocks_bare_link_without_sending(
    db, fake_bot: FakeBot, notifier: RecordingNotifier
) -> None:
    cfg = make_config()
    post = make_post(affiliate_url=MARKET_URL)
    post_id = db.create_post(
        {
            "original_url": post["original_url"],
            "normalized_key": post["normalized_key"],
            "affiliate_url": post["affiliate_url"],
            "erid": post["erid"],
            "post_text": post["post_text"],
            "status": "draft",
        }
    )
    stored = db.get_post(post_id)
    sender = Sender()
    result = await publish_post(fake_bot, db, cfg, stored, sender, notify=notifier)
    assert result == BLOCKED_STATUS
    assert sender.calls == []
    assert db.get_post(post_id)["status"] == BLOCKED_STATUS
    assert any("заблокирована" in text for text in notifier.texts)


async def test_publish_post_publishes_monitized_link(
    db, fake_bot: FakeBot, notifier: RecordingNotifier
) -> None:
    cfg = make_config()
    post = make_post()
    post_id = db.create_post(
        {
            "original_url": post["original_url"],
            "normalized_key": post["normalized_key"],
            "affiliate_url": post["affiliate_url"],
            "erid": post["erid"],
            "post_text": post["post_text"],
            "status": "draft",
        }
    )
    sender = Sender()
    result = await publish_post(fake_bot, db, cfg, db.get_post(post_id), sender, notify=notifier)
    assert result == "published"
    assert len(sender.calls) == 1
    assert sender.calls[0]["chat_id"] == cfg.channel_id
    assert ESCAPED_PARTNER_URL in sender.calls[0]["text"]
    updated = db.get_post(post_id)
    assert updated["status"] == "published"
    assert updated["channel_message_id"] == 555
    assert updated["published_at"]
    assert any("опубликован" in text for text in notifier.texts)


async def test_publish_post_channel_failure_alerts_and_marks_failed(
    db, fake_bot: FakeBot, notifier: RecordingNotifier
) -> None:
    cfg = make_config()
    post = make_post()
    post_id = db.create_post(
        {
            "original_url": post["original_url"],
            "normalized_key": post["normalized_key"],
            "affiliate_url": post["affiliate_url"],
            "erid": post["erid"],
            "post_text": post["post_text"],
            "status": "draft",
        }
    )
    result = await publish_post(
        fake_bot, db, cfg, db.get_post(post_id), Sender(fail=True), notify=notifier
    )
    assert result == "failed"
    assert db.get_post(post_id)["status"] == "failed"
    assert any("отказ канала" in text for text in notifier.texts)
