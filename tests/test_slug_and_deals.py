"""Тесты парсинга slug вместо 'Яндекс Маркет', deal_finder, дедупликации и safe_create_link."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from bot import is_within_post_window
from deal_finder import (
    DealCandidate,
    enrich_with_competitors,
    filter_candidate,
    find_best_deals,
)
from llm import LLMClient, generate_or_template
from partner_link import extract_slug_query, resolve_partner_link
from scraper import ScrapedProduct, is_stub_title
from tests.conftest import make_config
from yandex_affiliate import YandexAffiliateClient


def test_extract_slug_query_transliterates_and_never_returns_stub() -> None:
    assert extract_slug_query("https://market.yandex.ru/product--nabor-5-pertsev/123456") == "набор 5 перцев"
    assert extract_slug_query("https://market.yandex.ru/card/kofevarka-kapelnaya/998877") == "кофеварка капелная"
    assert is_stub_title("Яндекс Маркет") is True
    assert is_stub_title("Яндекс.Маркет") is True


async def test_resolve_partner_link_uses_slug_when_captcha_returns_stub_title() -> None:
    cc_url = "https://market.yandex.ru/cc/SLUG1"

    async def stub_scrape(url: str, **kwargs) -> ScrapedProduct:
        # Имитация заглушки с title «Яндекс Маркет», но редирект уже дал slug
        return ScrapedProduct(
            title="Яндекс Маркет",
            blocked=True,
            resolved_url="https://market.yandex.ru/product--nabor-5-pertsev/555666777",
            error="капча",
        )

    seen_queries: list[str] = []

    async def fake_search(query: str, **kwargs):
        seen_queries.append(query)
        assert "яндекс маркет" not in query.lower()
        return {
            "items": [
                {
                    "product_id": "555666777",
                    "title": "Набор 5 перцев в мельницах",
                    "price_rub": 490.0,
                    "price_old_rub": 790.0,
                    "rating": 4.9,
                    "rating_count": 310,
                    "image": "https://avatars.mds.yandex.net/get/pepper.jpg",
                }
            ]
        }

    cfg = make_config()
    product = await resolve_partner_link(cc_url, cfg, scrape_fn=stub_scrape, search_fn=fake_search)
    assert seen_queries == ["набор 5 перцев"]
    assert product.ok is True
    assert product.title == "Набор 5 перцев в мельницах"
    assert product.price == "490 ₽"
    assert product.old_price == "790 ₽"


async def test_find_best_deals_filters_deduplicates_and_graceful_fallback_ozon(db) -> None:
    cfg = make_config(
        min_rating=4.6,
        min_reviews=30,
        min_discount_pct=25.0,
        deal_min_price=300,
        deal_max_price=50000,
        dedup_days=7,
    )

    # Товар already-seen должен быть отброшен до compare_prices
    db.mark_product_seen("ym:item:111111", title="Уже постили вчера")

    async def fake_search(query: str, **kwargs):
        return {
            "items": [
                {
                    "product_id": "111111",
                    "title": "Уже постили вчера",
                    "price_rub": 1000.0,
                    "price_old_rub": 2000.0,
                    "rating": 4.9,
                    "rating_count": 200,
                    "url": "https://market.yandex.ru/product--old/111111",
                    "image": "https://cdn.example/old.jpg",
                },
                {
                    "product_id": "222222",
                    "title": "Плохой рейтинг",
                    "price_rub": 1000.0,
                    "price_old_rub": 2000.0,
                    "rating": 4.2,
                    "rating_count": 100,
                    "url": "https://market.yandex.ru/product--low/222222",
                },
                {
                    "product_id": "333333",
                    "title": "Механическая клавиатура RGB",
                    "brand": "Keychron",
                    "price_rub": 3000.0,
                    "price_old_rub": 4500.0,
                    "rating": 4.8,
                    "rating_count": 150,
                    "url": "https://market.yandex.ru/product--kbd/333333",
                    "image": "https://cdn.example/kbd1.jpg",
                },
            ]
        }

    async def fake_compare(**kwargs):
        # Ozon недоступен/без оффера, WB дороже ЯМ — graceful fallback не роняет выборку
        return {
            "complete": False,
            "sources_ok": ["wildberries"],
            "source_outcomes": [
                {"source": "wildberries", "status": "ok"},
                {"source": "ozon", "status": "blocked"},
            ],
            "offers": [
                {
                    "source": "wildberries",
                    "price_rub": 3890.0,
                    "price_kind": "regular",
                    "currency": "rub",
                    "in_stock": True,
                }
            ],
        }

    async def fake_history(**kwargs):
        return {"avg_price_rub": 4400.0, "is_fake_discount": False}

    deals = await find_best_deals(
        cfg,
        db,
        limit=2,
        queries=["механическая клавиатура"],
        search_fn=fake_search,
        compare_fn=fake_compare,
        history_fn=fake_history,
    )
    assert len(deals) == 1
    assert deals[0].product_id == "333333"
    assert deals[0].wb_price == 3890.0
    assert deals[0].ozon_price is None


async def test_fake_discount_rejected_by_price_history() -> None:
    cfg = make_config(min_rating=4.6, min_reviews=30, min_discount_pct=25.0)
    cand = DealCandidate(
        product_id="444444",
        normalized_key="ym:item:444444",
        title="Фейковая скидка",
        price=2000.0,
        old_price=3000.0,
        discount_pct=33.3,
        rating=4.8,
        reviews_count=80,
    )

    async def fake_history(**kwargs):
        return {"is_fake_discount": True}

    async def no_compare(**kwargs):
        return {"offers": []}

    enriched = await enrich_with_competitors(cand, cfg, compare_fn=no_compare, history_fn=fake_history)
    ok, reason = filter_candidate(enriched, cfg)
    assert ok is False
    assert "искусственной" in reason or "история" in reason


def test_seen_products_expires_after_7_days(db) -> None:
    old_ts = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
    db.mark_product_seen("ym:item:999", title="Старый", seen_at_iso=old_ts)
    assert db.is_product_seen("ym:item:999", days=7) is False
    db.mark_product_seen("ym:item:999", title="Свежий")
    assert db.is_product_seen("ym:item:999", days=7) is True


async def test_safe_create_link_fallback_and_official_api() -> None:
    cfg_no_token = make_config(yandex_api_token="", yandex_clid="")
    client_no_token = YandexAffiliateClient(cfg_no_token)
    url, erid, via_api = await client_no_token.safe_create_link("https://market.yandex.ru/cc/MY123")
    assert url == "https://market.yandex.ru/cc/MY123"
    assert via_api is False

    seen_reqs: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_reqs.append(request)
        return httpx.Response(
            200,
            json={"result": {"link": {"shortUrl": "https://ya.cc/t/NEW999", "url": "https://market.yandex.ru/product/1?clid=555"}}},
        )

    def factory(**kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    cfg_api = make_config(yandex_api_token="TOKEN_X", yandex_clid="555", yandex_vid="v1")
    client_api = YandexAffiliateClient(cfg_api, client_factory=factory)
    new_url, _, via_api_ok = await client_api.safe_create_link("https://market.yandex.ru/product--x/1")
    assert via_api_ok is True
    assert new_url == "https://ya.cc/t/NEW999"
    assert seen_reqs[0].url.path == "/v3/affiliate/partner/link/create"
    assert seen_reqs[0].headers["Authorization"] == "OAuth TOKEN_X"
    assert "clid=555" in str(seen_reqs[0].url)


async def test_llm_disabled_never_calls_network() -> None:
    from llm import OpenAICompatClient

    def fail_factory(**kwargs):
        raise AssertionError("LLM HTTP client не должен вызываться при LLM_ENABLED=false")

    cfg = make_config(llm_enabled=False, llm_base_url="https://api.example.test/v1", llm_api_key="KEY")
    client = LLMClient(cfg, openai_client=OpenAICompatClient(cfg, client_factory=fail_factory))
    content, used_template = await generate_or_template(
        client, cfg, {"title": "Товар", "price": "500 ₽"}, "https://ya.cc/1", ""
    )
    assert used_template is True
    assert "https://ya.cc/1" in content.post_text


def test_post_window_msk() -> None:
    tz = ZoneInfo("Europe/Moscow")
    assert is_within_post_window(datetime(2026, 12, 14, 9, 0, tzinfo=tz), "09:00", "22:00") is True
    assert is_within_post_window(datetime(2026, 12, 14, 21, 59, tzinfo=tz), "09:00", "22:00") is True
    assert is_within_post_window(datetime(2026, 12, 14, 22, 0, tzinfo=tz), "09:00", "22:00") is False
    assert is_within_post_window(datetime(2026, 12, 14, 8, 59, tzinfo=tz), "09:00", "22:00") is False
