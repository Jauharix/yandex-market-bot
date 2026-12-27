"""Регрессионные тесты по задачам HANDOFF_TO_ANTIGRAVITY для yandex-market-bot."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from bot import process_scheduled_queue
from deal_finder import DealCandidate, enrich_with_competitors
from market_research import (
    PRICE_CHECK_BLOCKED,
    PRICE_SOURCE_FAILED,
    PRICE_SOURCE_NO_OFFERS,
    classify_compare_response,
    evaluate,
    parse_comparison,
)
from publishing import (
    is_ambiguous_delivery_error,
    is_safe_retryable_network_error,
    publish_post,
)
from tests.conftest import FakeBot, RecordingNotifier, make_config, make_post


class _FakeTelegramNetworkError(Exception):
    """Имитация aiogram.exceptions.TelegramNetworkError без зависимости от aiogram."""


_FakeTelegramNetworkError.__name__ = "TelegramNetworkError"


def _create_post(db, **overrides: Any) -> int:
    post = make_post(**overrides)
    return db.create_post(
        {
            "original_url": post["original_url"],
            "normalized_key": post["normalized_key"],
            "affiliate_url": post["affiliate_url"],
            "erid": post["erid"],
            "post_text": post["post_text"],
            "price_check_status": post.get("price_check_status", "verified"),
            "verified_discount_pct": post.get("verified_discount_pct", 30.0),
            "rating": post.get("rating", 4.8),
            "reviews_count": post.get("reviews_count", 150),
            "status": "draft",
        }
    )


def test_network_error_classifiers() -> None:
    reset_err = _FakeTelegramNetworkError(
        "HTTP Client says - ClientConnectorError: Cannot connect to host api.telegram.org:443 "
        "ssl:default [Connection reset by peer]"
    )
    assert is_safe_retryable_network_error(reset_err) is True
    assert is_ambiguous_delivery_error(reset_err) is False

    timeout_err = TimeoutError("Read timed out")
    assert is_ambiguous_delivery_error(timeout_err) is True
    assert is_safe_retryable_network_error(timeout_err) is False

    assert is_safe_retryable_network_error(RuntimeError("channel refused")) is False
    assert is_ambiguous_delivery_error(RuntimeError("channel refused")) is False


async def test_publish_post_retries_safe_connect_reset_and_succeeds(
    db, fake_bot: FakeBot, notifier: RecordingNotifier
) -> None:
    cfg = make_config()
    post_id = _create_post(db)
    calls = 0

    async def flaky_sender(**kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _FakeTelegramNetworkError(
                "ClientConnectorError: Cannot connect to host api.telegram.org:443 [Connection reset by peer]"
            )
        return SimpleNamespace(message_id=777)

    result = await publish_post(
        fake_bot,
        db,
        cfg,
        db.get_post(post_id),
        flaky_sender,
        notify=notifier,
        max_network_retries=2,
        retry_delays=(0.0, 0.0),
    )
    assert result == "published"
    assert calls == 2
    updated = db.get_post(post_id)
    assert updated["status"] == "published"
    assert updated["channel_message_id"] == 777


async def test_publish_post_skips_if_already_published_in_db(
    db, fake_bot: FakeBot, notifier: RecordingNotifier
) -> None:
    cfg = make_config()
    post_id = _create_post(db)
    stale = db.get_post(post_id)
    db.update_post(post_id, status="published", channel_message_id=999)
    calls = 0

    async def sender(**kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(message_id=1000)

    result = await publish_post(
        fake_bot,
        db,
        cfg,
        stale,
        sender,
        notify=notifier,
        retry_delays=(0.0, 0.0),
    )
    assert result == "published"
    assert calls == 0


async def test_publish_post_does_not_retry_ambiguous_timeout(
    db, fake_bot: FakeBot, notifier: RecordingNotifier
) -> None:
    cfg = make_config()
    post_id = _create_post(db)
    calls = 0

    async def timeout_sender(**kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        raise TimeoutError("Read timed out waiting for Telegram response")

    result = await publish_post(
        fake_bot,
        db,
        cfg,
        db.get_post(post_id),
        timeout_sender,
        notify=notifier,
        max_network_retries=2,
        retry_delays=(0.0, 0.0),
    )
    assert result == "failed"
    assert calls == 1
    updated = db.get_post(post_id)
    assert updated["status"] == "failed"
    assert "неопределённый результат" in (updated["blocked_reason"] or "")


async def test_scheduled_queue_does_not_requeue_ambiguous_timeout(
    db, fake_bot: FakeBot, notifier: RecordingNotifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_config()
    post_id = _create_post(db)
    db.update_post(post_id, status="queued", scheduled_at="2020-01-01T00:00:00+00:00")

    async def timeout_send(**kwargs: Any) -> None:
        raise TimeoutError("timed out")

    import bot as bot_module

    monkeypatch.setattr(bot_module, "send_post_content", timeout_send)
    await process_scheduled_queue(fake_bot, db, cfg, notify=notifier)
    updated = db.get_post(post_id)
    assert updated["status"] == "failed"
    assert "неопределённый результат" in (updated["blocked_reason"] or "")


def test_classify_price_source_failed_vs_no_offers() -> None:
    failed_resp = {
        "complete": False,
        "sources_ok": [],
        "source_outcomes": [{"source": "wildberries", "status": "error"}],
        "offers": [],
    }
    status_f, ok_f, bad_f = classify_compare_response(failed_resp)
    assert status_f == PRICE_SOURCE_FAILED
    assert ok_f == []
    assert bad_f == ["wildberries"]

    check_f = parse_comparison(failed_resp, "test query")
    ok, reason = evaluate(check_f, make_config())
    assert ok is False
    assert check_f.source_status == PRICE_SOURCE_FAILED
    assert "отказ источника цен" in reason
    assert check_f.as_post_fields()["price_check_status"] == PRICE_CHECK_BLOCKED

    empty_ok_resp = {
        "complete": True,
        "sources_ok": ["wildberries"],
        "source_outcomes": [{"source": "wildberries", "status": "ok"}],
        "offers": [],
    }
    status_e, ok_e, bad_e = classify_compare_response(empty_ok_resp)
    assert status_e == PRICE_SOURCE_NO_OFFERS
    assert ok_e == ["wildberries"]
    assert bad_e == []

    check_e = parse_comparison(empty_ok_resp, "test query")
    ok2, reason2 = evaluate(check_e, make_config())
    assert ok2 is False
    assert check_e.source_status == PRICE_SOURCE_NO_OFFERS
    assert "нет предложений" in reason2


async def test_enrich_with_competitors_marks_source_failed(caplog: pytest.LogCaptureFixture) -> None:
    cand = DealCandidate(title="GOOD Набор бокалов", brand="GOOD", price=1374.0)

    async def failing_compare(**kwargs: Any) -> dict[str, Any]:
        return {
            "complete": False,
            "sources_ok": [],
            "source_outcomes": [{"source": "wildberries", "status": "blocked"}],
            "offers": [],
        }

    with caplog.at_level("WARNING"):
        enriched = await enrich_with_competitors(cand, make_config(), compare_fn=failing_compare)
    assert enriched.price_source_status == PRICE_SOURCE_FAILED
    assert any("отказ источника цен" in rec.message for rec in caplog.records)
