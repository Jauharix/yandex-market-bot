"""Прогрев-режим: SHOW_AD_FOOTER=false и REQUIRE_PRICE_CHECK=false."""

from __future__ import annotations

import html
from types import SimpleNamespace
from typing import Any

import bot as bot_module
from llm import strip_html_tags
from market_research import evaluate_price_gate, parse_comparison
from monetization import check_monetization, is_monetized
from postcard import build_minimal_post
from publishing import publish_post
from tests.conftest import FakeBot, RecordingNotifier, make_config
from tests.test_market_research import make_result

CC_URL = "https://market.yandex.ru/cc/ABC123"


def _footerless_post(config, *, wb=None, ozon=None) -> str:
    return build_minimal_post(
        {
            "title": "Беспроводные TWS наушники",
            "price": 574,
            "wb_price": wb,
            "ozon_price": ozon,
            "rating": 4.7,
            "reviews_count": 926,
        },
        CC_URL,
        "TESTERID",
        config.ad_label_template,
        config.ad_label_no_erid,
        show_ad_footer=False,
    )


def test_footerless_card_passes_guard_when_ad_label_not_required() -> None:
    cfg = make_config(show_ad_footer=False, require_price_check=False)
    post = {
        "original_url": "https://market.yandex.ru/product--x/1",
        "affiliate_url": CC_URL,
        "erid": "TESTERID",
        "post_text": _footerless_post(cfg),
    }
    assert "Реклама" not in post["post_text"]
    assert check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid, require_ad_label=False)[0] is True
    assert is_monetized(post, cfg.ad_label_template, cfg.ad_label_no_erid, require_ad_label=False) is True
    ok, reason = check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid, require_ad_label=True)
    assert ok is False and "маркировка" in reason


class Sender:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(message_id=777)


async def test_publish_footerless_ym_only_card(db, fake_bot: FakeBot, notifier: RecordingNotifier) -> None:
    cfg = make_config(show_ad_footer=False, require_price_check=False)
    text = _footerless_post(cfg, wb=None, ozon=None)
    assert "ЯМ: 574 ₽" in text
    assert "WB:" not in text and "Ozon:" not in text
    assert "Реклама" not in text

    post_id = db.create_post(
        {
            "original_url": "https://market.yandex.ru/product--x/1",
            "normalized_key": "ym:item:1",
            "affiliate_url": CC_URL,
            "erid": "TESTERID",
            "post_text": text,
            "status": "draft",
            "price_check_status": "",
        }
    )
    sender = Sender()
    result = await publish_post(fake_bot, db, cfg, db.get_post(post_id), sender, notify=notifier)
    assert result == "published"
    assert len(sender.calls) == 1
    assert "Реклама" not in sender.calls[0]["text"]
    assert html.escape(CC_URL, quote=True) in sender.calls[0]["text"]
    assert db.get_post(post_id)["status"] == "published"


async def test_queue_footerless_ym_only_card(db, fake_bot: FakeBot, notifier: RecordingNotifier, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone

    sender = Sender()
    monkeypatch.setattr(bot_module, "send_post_content", sender)
    cfg = make_config(show_ad_footer=False, require_price_check=False)
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
    post_id = db.create_post(
        {
            "original_url": "https://market.yandex.ru/product--x/1",
            "normalized_key": "ym:item:1",
            "affiliate_url": CC_URL,
            "erid": "TESTERID",
            "post_text": _footerless_post(cfg),
            "status": "queued",
            "scheduled_at": past,
        }
    )
    await bot_module.process_scheduled_queue(fake_bot, db, cfg, notify=notifier)
    assert len(sender.calls) == 1
    assert db.get_post(post_id)["status"] == "published"


def test_partial_comparison_card_with_wb_ozon_when_available() -> None:
    cfg = make_config(show_ad_footer=False, require_price_check=False)
    check = parse_comparison(make_result(ym=600, wb=1190, ozon=1050), "наушники")
    card = build_minimal_post(
        {
            "title": check.title,
            "price": check.ym_price,
            "wb_price": check.wb_price,
            "ozon_price": check.ozon_price,
            "rating": check.rating,
            "reviews_count": check.rating_count,
        },
        CC_URL,
        "TESTERID",
        cfg.ad_label_template,
        cfg.ad_label_no_erid,
        show_ad_footer=False,
    )
    assert "ЯМ: 600 ₽ (WB: 1 190 ₽ · Ozon: 1 050 ₽)" in card
    assert "Реклама" not in card
    assert len(strip_html_tags(card)) <= 900


def test_price_gate_disabled_for_blocked_sources() -> None:
    cfg = make_config(show_ad_footer=False, require_price_check=False)
    check = parse_comparison(
        make_result(complete=False, statuses={"wildberries": "blocked", "ozon": "blocked", "yandex_market": "ok"}),
        "наушники",
    )
    assert check.complete is False
    assert evaluate_price_gate(check.as_post_fields(), cfg)[0] is True
    assert check.as_post_fields()["price"] == "600 ₽"
