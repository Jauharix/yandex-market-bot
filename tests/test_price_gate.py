"""Гейт проверки цены в пайплайне публикации и очереди."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import bot as bot_module
from llm import strip_html_tags
from market_research import PRICE_CHECK_BLOCKED, PRICE_CHECK_VERIFIED
from publishing import publish_post
from tests.conftest import ESCAPED_PARTNER_URL, MARKET_URL, PARTNER_URL, FakeBot, RecordingNotifier, make_config, make_post


class Sender:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(message_id=777)


def _verified_post(**overrides):
    post = make_post()
    post.update(
        {
            "price_check_status": PRICE_CHECK_VERIFIED,
            "verified_discount_pct": 42.9,
            "rating": 4.8,
            "reviews_count": 1240,
            "wb_price": "1 190 ₽",
            "ozon_price": "1 050 ₽",
        }
    )
    post.update(overrides)
    return post


def _create(db, post) -> int:
    allowed = (
        "original_url", "normalized_key", "affiliate_url", "erid", "post_text", "status",
        "price_check_status", "verified_discount_pct", "rating", "reviews_count",
        "wb_price", "ozon_price", "scheduled_at",
    )
    return db.create_post({k: v for k, v in post.items() if k in allowed})


async def test_publish_blocks_unverified_price(db, fake_bot: FakeBot, notifier: RecordingNotifier) -> None:
    cfg = make_config(require_price_check=True)
    post_id = _create(db, _verified_post(price_check_status=""))
    sender = Sender()
    result = await publish_post(fake_bot, db, cfg, db.get_post(post_id), sender, notify=notifier)
    assert result == PRICE_CHECK_BLOCKED
    assert sender.calls == []
    assert db.get_post(post_id)["status"] == PRICE_CHECK_BLOCKED
    assert any("не проверена" in text for text in notifier.texts)


async def test_publish_allows_verified_discount(db, fake_bot: FakeBot, notifier: RecordingNotifier) -> None:
    cfg = make_config(require_price_check=True)
    post_id = _create(db, _verified_post())
    sender = Sender()
    result = await publish_post(fake_bot, db, cfg, db.get_post(post_id), sender, notify=notifier)
    assert result == "published"
    assert len(sender.calls) == 1
    assert ESCAPED_PARTNER_URL in sender.calls[0]["text"]


async def test_queue_blocks_unverified_price(db, fake_bot: FakeBot, notifier: RecordingNotifier, monkeypatch) -> None:
    sender = Sender()
    monkeypatch.setattr(bot_module, "send_post_content", sender)
    cfg = make_config(require_price_check=True)
    from datetime import datetime, timedelta, timezone

    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
    post_id = _create(db, _verified_post(status="queued", scheduled_at=past, price_check_status=""))
    await bot_module.process_scheduled_queue(fake_bot, db, cfg, notify=notifier)
    assert sender.calls == []
    assert db.get_post(post_id)["status"] == PRICE_CHECK_BLOCKED


async def test_queue_publishes_verified_deal(db, fake_bot: FakeBot, notifier: RecordingNotifier, monkeypatch) -> None:
    sender = Sender()
    monkeypatch.setattr(bot_module, "send_post_content", sender)
    cfg = make_config(require_price_check=True)
    from datetime import datetime, timedelta, timezone

    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
    post_id = _create(db, _verified_post(status="queued", scheduled_at=past))
    await bot_module.process_scheduled_queue(fake_bot, db, cfg, notify=notifier)
    assert len(sender.calls) == 1
    assert db.get_post(post_id)["status"] == "published"


def test_gate_disabled_allows_manual_flow(db, fake_bot: FakeBot, notifier: RecordingNotifier) -> None:
    cfg = make_config(require_price_check=False)
    post = _verified_post(price_check_status="")
    from market_research import evaluate_price_gate

    assert evaluate_price_gate(post, cfg)[0] is True
