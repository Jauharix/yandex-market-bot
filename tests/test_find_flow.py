"""Реестр: /find с реальными данными ЯМ и ручная подстановка реферальной ссылки."""

from __future__ import annotations

import html
from typing import Any

import pytest

from bot import build_preview_keyboard
from market_research import fetch_yandex_candidate
from monetization import check_monetization
from postcard import attach_partner_link, build_minimal_post
from tests.conftest import make_config

CC_URL = "https://market.yandex.ru/cc/ABC123"


async def empty_compare(**kwargs: Any) -> dict[str, Any]:
    return {"complete": False, "sources_ok": [], "offers": [], "source_outcomes": []}


def make_search_result() -> dict[str, Any]:
    return {
        "query": "наушники беспроводные",
        "returned": 2,
        "items": [
            {
                "product_id": "5970900628",
                "sku_id": "SKU-1",
                "title": "Беспроводные TWS наушники с цифровым дисплеем",
                "price_rub": 574.0,
                "price_old_rub": 890.0,
                "rating": 4.7,
                "rating_count": 926,
                "url": "https://market.yandex.ru/product--tws/5970900628",
                "image": "https://avatars.mds.yandex.net/get/photo.jpg",
                "in_stock": True,
            },
            {
                "product_id": "123",
                "sku_id": "SKU-2",
                "title": "Дорогие наушники",
                "price_rub": 1990.0,
                "rating": 4.9,
                "rating_count": 12,
                "url": "https://market.yandex.ru/product--x/123",
                "image": "",
            },
        ],
    }


async def fake_search(query: str, **kwargs: Any) -> dict[str, Any]:
    assert query == "наушники беспроводные"
    return make_search_result()


def _card(check) -> str:
    cfg = make_config(show_ad_footer=False)
    return build_minimal_post(
        {
            "title": check.title,
            "price": check.ym_price,
            "wb_price": check.wb_price,
            "ozon_price": check.ozon_price,
            "old_price": check.old_price,
            "rating": check.rating or "",
            "reviews_count": check.rating_count or 0,
        },
        CC_URL,
        "TESTERID",
        cfg.ad_label_template,
        cfg.ad_label_no_erid,
        show_ad_footer=False,
    )


async def test_find_falls_back_to_yandex_search_with_real_data() -> None:
    cfg = make_config(require_price_check=False, show_ad_footer=False)
    check = await fetch_yandex_candidate(
        "наушники беспроводные", cfg,
        compare_fn=empty_compare, verify_fn=None, search_fn=fake_search,
    )
    assert check.ym_price == 574.0
    assert check.title == "Беспроводные TWS наушники с цифровым дисплеем"
    assert check.rating == 4.7 and check.rating_count == 926
    assert check.image_url.endswith("photo.jpg")
    assert check.url.startswith("https://market.yandex.ru/")
    assert check.old_price == 890.0
    assert check.complete is False
    assert "574 ₽" in check.as_post_fields()["price"]
    card = _card(check)
    assert "574 ₽" in card
    assert "TWS наушники" in card
    assert "⭐ 4.7" in card and "926 оценок" in card
    assert "Цена в карточке" not in card
    assert html.escape(CC_URL, quote=True) in card


async def test_find_uses_compare_when_it_has_ym_data() -> None:
    from tests.test_market_research import make_result

    async def compare(**kwargs):
        return make_result(ym=600, wb=1190, ozon=1050)

    called = []
    async def search(*args, **kwargs):
        called.append(True)
        return make_search_result()

    cfg = make_config(require_price_check=False)
    check = await fetch_yandex_candidate(
        "наушники", cfg, compare_fn=compare, verify_fn=None, search_fn=search
    )
    assert check.ym_price == 600 and check.wb_price == 1190 and check.ozon_price == 1050
    assert called == []


async def test_find_no_data_does_not_create_placeholder_card() -> None:
    async def empty_search(*args, **kwargs):
        return {"items": []}

    cfg = make_config(require_price_check=False)
    check = await fetch_yandex_candidate(
        "наушники", cfg, compare_fn=empty_compare, verify_fn=None, search_fn=empty_search
    )
    assert not (check.ym_price and check.title)
    assert "не вернул" in check.reason or "Яндекс" in check.reason
    # бот при таких данных не создаёт черновик (ветка проверяется в cmd_find)
    assert check.as_post_fields()["price"] == ""


def test_attach_partner_link_replaces_placeholder() -> None:
    cfg = make_config(show_ad_footer=False)
    placeholder = build_minimal_post(
        {"title": "", "price": ""}, "", "", cfg.ad_label_template, cfg.ad_label_no_erid,
        show_ad_footer=False,
    )
    assert "Яндекс Маркет" in placeholder
    attached = attach_partner_link(placeholder, CC_URL)
    assert html.escape(CC_URL, quote=True) in attached
    assert "<a href=" in attached
    assert attached.count("<a href=") == 1
    assert attach_partner_link(attached, CC_URL) == attached  # не дублируем ссылку
    post = {
        "original_url": "https://market.yandex.ru/product--x/1",
        "affiliate_url": CC_URL,
        "erid": "TESTERID",
        "post_text": attached,
    }
    assert check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid, require_ad_label=False)[0] is True


async def test_enrich_photo_from_yandex_search_when_compare_has_no_image() -> None:
    from tests.test_market_research import make_offer, make_result

    async def compare(**kwargs):
        return make_result(
            ym=574, wb=1190, ozon=1050,
            ym_extra={"image_url": "", "title": "Беспроводные TWS наушники с цифровым дисплеем"},
        )

    calls = []
    async def search(*args, **kwargs):
        calls.append(True)
        result = make_search_result()
        result["items"][0]["title"] = "Беспроводные TWS наушники с цифровым дисплеем"
        return result

    cfg = make_config(require_price_check=False)
    check = await fetch_yandex_candidate(
        "наушники", cfg, compare_fn=compare, verify_fn=None, search_fn=search
    )
    assert check.ym_price == 574 and check.wb_price == 1190
    assert check.image_url.endswith("photo.jpg")
    assert calls == [True]


def test_preview_keyboard_has_link_button() -> None:
    buttons = [b for row in build_preview_keyboard(7).inline_keyboard for b in row]
    assert any(b.callback_data == "link:7" for b in buttons)
