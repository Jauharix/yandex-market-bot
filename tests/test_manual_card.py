"""Ручной фолбэк при капче на /cc/-ссылке: карточка без парсинга страницы."""

from __future__ import annotations

import html

import pytest

from manual_card import manual_fsm_data, parse_manual_card
from monetization import check_monetization
from postcard import build_minimal_content
from tests.conftest import make_config

CC_URL = "https://market.yandex.ru/cc/ABC123"
PHOTO = "https://avatars.mds.yandex.net/get/photo.jpg"


def _labeled() -> str:
    return (
        "Название: Беспроводные TWS наушники\n"
        "Цена: 574 ₽\n"
        "Рейтинг: 4.7 · 927 оценок\n"
        f"Фото: {PHOTO}\n"
        f"Ссылка: {CC_URL}"
    )


def test_parse_labeled_manual_card() -> None:
    card = parse_manual_card(_labeled())
    assert card.ok is True and card.errors == []
    assert card.title == "Беспроводные TWS наушники"
    assert card.price == "574 ₽"
    assert card.photo_url == PHOTO
    assert card.affiliate_url == CC_URL
    assert card.rating == "4.7"


def test_parse_freeform_manual_card() -> None:
    text = "Беспроводные TWS наушники 574 ₽ ⭐ 4.8 · 120 оценок\n" + CC_URL
    card = parse_manual_card(text)
    assert card.ok is True
    assert "TWS наушники" in card.title
    assert "574" in card.price
    assert card.affiliate_url == CC_URL


def test_manual_card_uses_default_partner_url() -> None:
    card = parse_manual_card("Название: Миска для кота\nЦена: 283 ₽", default_partner_url=CC_URL)
    assert card.ok is True and card.affiliate_url == CC_URL


def test_manual_card_reports_missing_fields() -> None:
    card = parse_manual_card("Название: Миска")
    assert card.ok is False
    assert any("цену" in e for e in card.errors)
    assert any("/cc/" in e for e in card.errors)


def test_manual_card_rejects_bare_link() -> None:
    card = parse_manual_card(
        "Название: Миска\nЦена: 283 ₽\nСсылка: https://market.yandex.ru/product--x/1"
    )
    assert card.ok is False


def test_manual_fsm_data_keeps_partner_link_and_builds_post() -> None:
    cfg = make_config(show_ad_footer=False, require_price_check=False)
    card = parse_manual_card(_labeled())
    data = manual_fsm_data(card, cfg, "классная находка")
    assert data["affiliate_url"] == CC_URL and data["affiliate_full_url"] == CC_URL
    assert data["original_url"].startswith("manual:")
    assert data["normalized_key"] == "market.yandex.ru/cc/ABC123"
    assert data["photo_ref"] == PHOTO
    assert data["price_check_status"] == "" and data["manual_card"] is True

    content = build_minimal_content(
        {
            "title": data["title"], "price": data["price"],
            "rating": data["rating"], "reviews_count": data["reviews_count"],
            "promo_code": data["promo_code"],
        },
        data["affiliate_url"], data["erid"],
        cfg.ad_label_template, cfg.ad_label_no_erid,
        show_ad_footer=cfg.show_ad_footer,
    )
    assert "574 ₽" in content.post_text and "TWS наушники" in content.post_text
    assert html.escape(CC_URL, quote=True) in content.post_text
    post = {
        "original_url": data["original_url"],
        "affiliate_url": data["affiliate_url"],
        "erid": data["erid"],
        "post_text": content.post_text,
    }
    assert check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid, require_ad_label=False)[0] is True
