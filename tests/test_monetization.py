"""Жёсткая защита комиссии: блокировка «голых» ссылок и алерты админу (Y2)."""

from __future__ import annotations

import html

import pytest

from llm import format_telegram_post
from monetization import (
    BLOCKED_STATUS,
    block_unmonetized,
    check_monetization,
    has_partner_marker,
    is_monetized,
    replace_affiliate_url,
)
from tests.conftest import MARKET_URL, PARTNER_URL, FakeBot, RecordingNotifier, make_config, make_post


def _labeled_text(url: str, erid: str = "TESTERID") -> str:
    cfg = make_config()
    return format_telegram_post(
        post_data={"problem": "Полезная вещь", "pros": ["Плюс 1", "Плюс 2", "Плюс 3"],
                   "con": "Есть нюанс", "who_for": "Практичным покупателям", "cta": "Глянуть цену"},
        affiliate_url=url,
        erid=erid,
        ad_label_template=cfg.ad_label_template,
        ad_label_no_erid=cfg.ad_label_no_erid,
    )


def test_partner_link_with_erid_is_monetized() -> None:
    cfg = make_config()
    post = make_post()
    ok, reason = check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)
    assert ok is True
    assert reason == ""
    assert is_monetized(post, cfg.ad_label_template, cfg.ad_label_no_erid) is True


def test_bare_link_from_dash_is_blocked() -> None:
    cfg = make_config()
    post = make_post(affiliate_url=MARKET_URL)
    ok, reason = check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)
    assert ok is False
    assert "голая" in reason


def test_marked_text_without_partner_link_is_blocked() -> None:
    cfg = make_config()
    post = make_post(post_text="<i>Реклама. ООО «Яндекс Маркет», ИНН 9704254424. erid: TESTERID</i>")
    ok, reason = check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)
    assert ok is False
    assert "отсутствует в тексте" in reason


def test_link_without_partner_marker_is_blocked() -> None:
    cfg = make_config()
    url = "https://market.yandex.ru/product--kronshteyn/999999"
    post = make_post(affiliate_url=url, post_text=_labeled_text(url))
    ok, reason = check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)
    assert ok is False
    assert "маркера" in reason


def test_non_yandex_host_is_blocked() -> None:
    cfg = make_config()
    url = "https://example.com/landing?erid=TESTERID"
    post = make_post(affiliate_url=url, post_text=_labeled_text(url))
    ok, reason = check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)
    assert ok is False
    assert "не ведёт на Яндекс Маркет" in reason


def test_missing_ad_label_is_blocked() -> None:
    cfg = make_config()
    post = make_post(post_text=f'<a href="{html.escape(PARTNER_URL, quote=True)}">Яндекс Маркет</a>')
    ok, reason = check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)
    assert ok is False
    assert "маркировка" in reason


def test_empty_affiliate_url_is_blocked() -> None:
    cfg = make_config()
    post = make_post(affiliate_url="")
    ok, reason = check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)
    assert ok is False
    assert "отсутствует" in reason


@pytest.mark.parametrize(
    "url",
    [
        "https://ya.cc/AbCd12",
        "https://market.yandex.ru/cc/AbCd12",
        "https://market.yandex.ru/product--x/1?clid=777",
        "https://market.yandex.ru/product--x/1?utm_source=partner&utm_campaign=test",
    ],
)
def test_short_and_marked_partner_links_pass(url: str) -> None:
    cfg = make_config()
    post = make_post(affiliate_url=url, post_text=_labeled_text(url))
    assert has_partner_marker(url) is True
    assert check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)[0] is True


def test_marker_helpers() -> None:
    assert has_partner_marker("") is False
    assert has_partner_marker(MARKET_URL) is False
    assert has_partner_marker("https://ya.cc/short") is True
    assert has_partner_marker("https://example.com/?erid=X") is True


def test_replace_affiliate_url_updates_html() -> None:
    old = PARTNER_URL
    new = "https://ya.cc/NEW123"
    text = _labeled_text(old)
    updated = replace_affiliate_url(text, old, new)
    assert new in updated
    assert old not in updated
    assert "Реклама." in updated
    assert replace_affiliate_url(text, "", new) == text


async def test_block_unmonetized_marks_db_and_alerts(db, fake_bot: FakeBot, notifier: RecordingNotifier) -> None:
    cfg = make_config()
    post_id = db.create_post(
        {
            "original_url": MARKET_URL,
            "normalized_key": "ym:item:123456",
            "affiliate_url": MARKET_URL,
            "post_text": _labeled_text(MARKET_URL),
            "status": "queued",
        }
    )
    post = db.get_post(post_id)
    reason = "использована исходная «голая» ссылка товара без партнёрской метки"
    await block_unmonetized(fake_bot, db, cfg, post, reason, notify=notifier)
    updated = db.get_post(post_id)
    assert updated["status"] == BLOCKED_STATUS
    assert updated["blocked_reason"] == reason
    assert len(notifier.calls) == 1
    assert notifier.calls[0][1] is True
    assert "заблокирована" in notifier.texts[0]
    assert reason in notifier.texts[0]
