"""Служебная шапка и прямой ввод готовой /cc/-ссылки."""

from __future__ import annotations

import html
from typing import Any

import pytest

from bot import build_service_header
from monetization import check_monetization
from partner_link import resolve_partner_link
from postcard import build_minimal_content
from scraper import ScrapedProduct
from tests.conftest import make_config

CC_URL = "https://market.yandex.ru/cc/ABC123"
CANONICAL = "https://market.yandex.ru/product--tws/5970900628"


def test_service_header_has_clickable_ym_link_only_in_header() -> None:
    post = {
        "original_url": CANONICAL,
        "affiliate_url": CC_URL,
        "erid": "TESTERID",
        "post_text": "<b>Карточка</b>\nЯМ: 574 ₽",
        "price": "574 ₽",
    }
    header = build_service_header(post)
    assert f'<a href="{html.escape(CANONICAL, quote=True)}">Открыть товар на ЯМ</a>' in header
    assert "Открыть товар на ЯМ" not in post["post_text"]


def _scraped(**overrides) -> ScrapedProduct:
    data = dict(
        title="Беспроводные TWS наушники",
        price="574 ₽",
        photo_url="https://avatars.mds.yandex.net/get/photo.jpg",
        rating="4.7",
        reviews_count=927,
        description="TWS с дисплеем",
        resolved_url=CANONICAL,
        blocked=False,
        error="",
    )
    data.update(overrides)
    return ScrapedProduct(**data)


async def fake_scrape(url: str, **kwargs) -> ScrapedProduct:
    assert url == CC_URL
    return _scraped()


async def fake_search(*args, **kwargs):
    raise AssertionError("поиск не должен вызываться при полных данных")


async def test_resolve_partner_link_keeps_original_cc_url() -> None:
    cfg = make_config(show_ad_footer=False, require_price_check=False)
    product = await resolve_partner_link(
        CC_URL, cfg, scrape_fn=fake_scrape, search_fn=fake_search
    )
    assert product.ok is True
    assert product.partner_url == CC_URL
    assert product.resolved_url == CANONICAL
    assert product.title == "Беспроводные TWS наушники"
    assert product.price == "574 ₽"
    assert product.photo_url.endswith("photo.jpg")
    assert product.rating == "4.7" and product.reviews_count == 927
    assert product.normalized_key == "ym:item:5970900628"
    data = product.as_fsm_data("классная находка", cfg)
    assert data["affiliate_url"] == CC_URL and data["affiliate_full_url"] == CC_URL
    assert data["original_url"] == CANONICAL
    assert data["photo_ref"] == product.photo_url
    assert data["price_check_status"] == ""


async def test_partner_link_card_uses_real_data_and_cc_link() -> None:
    cfg = make_config(show_ad_footer=False, require_price_check=False)
    product = await resolve_partner_link(CC_URL, cfg, scrape_fn=fake_scrape, search_fn=fake_search)
    data = product.as_fsm_data("", cfg)
    content = build_minimal_content(
        {
            "title": data["title"],
            "price": data["price"],
            "rating": data["rating"],
            "reviews_count": data["reviews_count"],
            "promo_code": data["promo_code"],
        },
        data["affiliate_url"],
        data["erid"],
        cfg.ad_label_template,
        cfg.ad_label_no_erid,
        show_ad_footer=cfg.show_ad_footer,
    )
    assert "574 ₽" in content.post_text and "⭐ 4.7" in content.post_text
    assert html.escape(CC_URL, quote=True) in content.post_text
    assert "Цена в карточке" not in content.post_text
    post = {
        "original_url": data["original_url"],
        "affiliate_url": data["affiliate_url"],
        "erid": data["erid"],
        "post_text": content.post_text,
    }
    assert check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid, require_ad_label=False)[0] is True


async def test_resolve_partner_link_enriches_from_search_when_data_missing() -> None:
    async def poor_scrape(url, **kwargs):
        return _scraped(photo_url="", rating="", reviews_count=0)

    async def search(query, **kwargs):
        return {
            "items": [
                {
                    "title": "Беспроводные TWS наушники",
                    "image": "https://avatars.mds.yandex.net/get/photo.jpg",
                    "rating": 4.7,
                    "rating_count": 927,
                    "price_rub": 574.0,
                }
            ]
        }

    cfg = make_config()
    product = await resolve_partner_link(CC_URL, cfg, scrape_fn=poor_scrape, search_fn=search)
    assert product.ok is True
    assert product.photo_url.endswith("photo.jpg")
    assert product.rating == "4.7" and product.reviews_count == 927
    assert product.partner_url == CC_URL


async def test_resolve_partner_link_rejects_bare_url() -> None:
    cfg = make_config()
    called = []

    async def scrape(*args, **kwargs):
        called.append(True)
        return _scraped()

    product = await resolve_partner_link(CANONICAL, cfg, scrape_fn=scrape)
    assert product.ok is False
    assert "партнёрскую" in product.reason
    assert called == []


async def test_resolve_partner_link_handles_scrape_failure() -> None:
    async def broken(*args, **kwargs):
        raise RuntimeError("transport_down")

    cfg = make_config()
    product = await resolve_partner_link(CC_URL, cfg, scrape_fn=broken)
    assert product.ok is False and "transport_down" in product.reason
    assert product.partner_url == CC_URL


async def test_captcha_blocked_card_enriched_by_search_hint() -> None:
    """Реальный сценарий сервера: карточка закрыта капчей, работает только поиск ЯМ."""
    async def captcha_scrape(url, **kwargs):
        return ScrapedProduct(
            blocked=True,
            error="Страница закрыта антибот-проверкой (капча)",
            resolved_url="https://market.yandex.ru/card/x/5970900628",
        )

    async def search(query, **kwargs):
        assert query == "наушники"
        return {
            "items": [
                {
                    "product_id": "5970900628",
                    "sku_id": "SKU-1",
                    "title": "Беспроводные TWS наушники с дисплеем",
                    "price_rub": 574.0,
                    "image": "https://avatars.mds.yandex.net/get/photo.jpg",
                    "rating": 4.7,
                    "rating_count": 927,
                    "url": "https://market.yandex.ru/card/x/5970900628",
                }
            ]
        }

    cfg = make_config()
    product = await resolve_partner_link(
        CC_URL, cfg, scrape_fn=captcha_scrape, search_fn=search, query_hint="наушники"
    )
    assert product.ok is True
    assert product.title == "Беспроводные TWS наушники с дисплеем"
    assert product.price == "574 ₽"
    assert product.photo_url.endswith("photo.jpg")
    assert product.rating == "4.7" and product.reviews_count == 927
    assert product.resolved_url.endswith("5970900628")
    assert product.normalized_key == "ym:item:5970900628"
    assert product.as_fsm_data("наушники", cfg)["affiliate_url"] == CC_URL
