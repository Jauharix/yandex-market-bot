"""Тесты парсинга slug, Affiliate API v3 полей, фильтров (stock/promise/WB/1-per-query), дедупликации и превью."""

from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from PIL import Image

from bot import build_and_render_cozy_post, build_service_header, is_within_post_window
from deal_finder import (
    DealCandidate,
    build_wb_compare_query,
    enrich_with_affiliate,
    enrich_with_competitors,
    filter_candidate,
    find_best_deals,
)
from llm import LLMClient, OpenAICompatClient, generate_or_template
from partner_link import extract_slug_query, resolve_partner_link
from scraper import ScrapedProduct, is_stub_title
from tests.conftest import make_config
from yandex_affiliate import YandexAffiliateClient, parse_link_response


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (300, 300), (200, 50, 50)).save(buf, format="PNG")
    return buf.getvalue()


def test_extract_slug_query_transliterates_and_never_returns_stub() -> None:
    assert extract_slug_query("https://market.yandex.ru/product--nabor-5-pertsev/123456") == "набор 5 перцев"
    assert extract_slug_query("https://market.yandex.ru/card/kofevarka-kapelnaya/998877") == "кофеварка капелная"
    assert is_stub_title("Яндекс Маркет") is True
    assert is_stub_title("Яндекс.Маркет") is True


def test_parse_link_response_preserves_all_affiliate_v3_fields() -> None:
    payload = {
        "result": {
            "link": {
                "shortUrl": "https://market.yandex.ru/cc/XYZ99",
                "url": "https://market.yandex.ru/product--ssd/777?clid=555",
                "title": "Твердотельный накопитель Samsung 980 1TB M.2",
                "productPhoto": "//avatars.mds.yandex.net/get-mpic/123/orig",
            },
            "price": 6490,
            "discount": 28,
            "promise": 320,
            "stockAmount": 14,
        }
    }
    res = parse_link_response(payload)
    assert res.short_url == "https://market.yandex.ru/cc/XYZ99"
    assert res.product_photo == "https://avatars.mds.yandex.net/get-mpic/123/orig"
    assert res.price_rub == 6490.0
    assert res.discount_pct == 28.0
    assert res.promise_rub == 320.0
    assert res.stock_count == 14
    assert res.promise == "320 ₽"
    assert res.stock_amount == "14 шт."
    assert res.potential_discount == "28%"


async def test_resolve_partner_link_uses_slug_when_captcha_returns_stub_title() -> None:
    cc_url = "https://market.yandex.ru/cc/SLUG1"

    async def stub_scrape(url: str, **kwargs) -> ScrapedProduct:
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
                    "price_rub": 1290.0,
                    "price_old_rub": 1890.0,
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
    assert product.price == "1 290 ₽"
    assert product.old_price == "1 890 ₽"


def test_filter_candidate_rejects_zero_stock_low_promise_huge_discount_and_cheaper_wb() -> None:
    cfg = make_config(
        deal_min_price=1000,
        min_discount_pct=25.0,
        max_discount_pct=70.0,
        min_promise_rub=50.0,
        min_rating=4.6,
        min_reviews=30,
    )
    base = dict(
        product_id="1",
        normalized_key="ym:item:1",
        title="Термокружка подарочная",
        price=2000.0,
        old_price=3000.0,
        discount_pct=33.3,
        rating=4.8,
        reviews_count=100,
        stock_count=5,
        promise_rub=120.0,
        wb_price=2400.0,
    )
    assert filter_candidate(DealCandidate(**base), cfg)[0] is True
    assert filter_candidate(DealCandidate(**{**base, "stock_count": 0}), cfg)[0] is False
    assert filter_candidate(DealCandidate(**{**base, "promise_rub": 20.0}), cfg)[0] is False
    assert filter_candidate(DealCandidate(**{**base, "discount_pct": 85.0}), cfg)[0] is False
    assert filter_candidate(DealCandidate(**{**base, "price": 800.0}), cfg)[0] is False
    assert filter_candidate(DealCandidate(**{**base, "wb_price": 1800.0}), cfg)[0] is False


def test_build_wb_compare_query_shortens_long_title() -> None:
    q = build_wb_compare_query("Xiaomi", "Беспроводные наушники Redmi Buds 6 черный новый ростест с шумоподавлением")
    assert q.startswith("Xiaomi")
    assert len(q.split()) <= 5


async def test_find_best_deals_max_one_per_query_and_skips_missing_cc(db) -> None:
    cfg = make_config(
        yandex_api_token="TOKEN_X",
        yandex_clid="555",
        min_rating=4.6,
        min_reviews=30,
        min_discount_pct=25.0,
        max_discount_pct=70.0,
        min_promise_rub=50.0,
        deal_min_price=1000,
        deal_max_price=50000,
        dedup_days=7,
    )

    def api_handler(request: httpx.Request) -> httpx.Response:
        target = request.url.params.get("url", "")
        if "nocc" in target:
            return httpx.Response(200, json={"result": {"link": {"url": target}}})
        return httpx.Response(
            200,
            json={
                "result": {
                    "link": {
                        "shortUrl": "https://market.yandex.ru/cc/GOOD1",
                        "title": "Увлажнитель воздуха Xiaomi Smart Humidifier",
                        "productPhoto": "https://avatars.mds.yandex.net/api_main.jpg",
                    },
                    "price": 6000,
                    "discount": 35,
                    "promise": 250,
                    "stockAmount": 7,
                }
            },
        )

    def factory(**kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(api_handler), **kwargs)

    affiliate = YandexAffiliateClient(cfg, client_factory=factory)

    async def fake_search(query: str, **kwargs):
        return {
            "items": [
                {
                    "product_id": "100",
                    "title": "Товар без cc-ссылки",
                    "price_rub": 2000.0,
                    "price_old_rub": 4000.0,
                    "rating": 4.9,
                    "rating_count": 200,
                    "url": "https://market.yandex.ru/product--nocc/100",
                    "image": "https://avatars.mds.yandex.net/nocc.jpg",
                },
                {
                    "product_id": "200",
                    "title": "Увлажнитель Xiaomi",
                    "brand": "Xiaomi",
                    "price_rub": 6000.0,
                    "price_old_rub": 10000.0,
                    "rating": 4.9,
                    "rating_count": 250,
                    "url": "https://market.yandex.ru/product--kbd1/200",
                    "image": "https://avatars.mds.yandex.net/search_2.jpg",
                },
                {
                    "product_id": "300",
                    "title": "Второй товар в том же запросе",
                    "brand": "Keychron",
                    "price_rub": 5000.0,
                    "price_old_rub": 7000.0,
                    "rating": 4.8,
                    "rating_count": 150,
                    "url": "https://market.yandex.ru/product--kbd2/300",
                    "image": "https://avatars.mds.yandex.net/search_3.jpg",
                },
            ]
        }

    async def fake_compare(**kwargs):
        assert kwargs["sources"] == ["wildberries"]
        return {
            "complete": True,
            "sources_ok": ["wildberries"],
            "offers": [
                {"source": "wildberries", "price_rub": 7900.0, "price_kind": "regular", "currency": "rub", "in_stock": True}
            ],
        }

    deals = await find_best_deals(
        cfg,
        db,
        limit=3,
        queries=["увлажнитель воздуха"],
        affiliate=affiliate,
        search_fn=fake_search,
        compare_fn=fake_compare,
    )
    # Строго 1 товар на запрос, с пропуском nocc, и пересчитанной старой ценой от API (6000 / 0.65 = 9231)
    assert len(deals) == 1
    d = deals[0]
    assert d.product_id == "200"
    assert d.affiliate_url == "https://market.yandex.ru/cc/GOOD1"
    assert d.images[0] == "https://avatars.mds.yandex.net/api_main.jpg"
    assert d.images[1] == "https://avatars.mds.yandex.net/search_2.jpg"
    assert d.price == 6000.0
    assert d.old_price == 9231.0
    assert d.promise == "250 ₽"
    assert d.stock_amount == "7 шт."
    assert d.wb_price == 7900.0


async def test_build_and_render_skips_when_no_real_photo_or_no_cc_link(db, monkeypatch) -> None:
    import bot as bot_module

    async def no_images(*args, **kwargs):
        return []

    monkeypatch.setattr(bot_module, "download_product_images", no_images)
    cfg = make_config(db_path=db.db_path, yandex_api_token="", yandex_clid="")
    aff = YandexAffiliateClient(cfg)
    skipped_photo = await build_and_render_cozy_post(
        db,
        cfg,
        aff,
        {"title": "Товар без фото", "price": 2000, "photo_url": "https://cdn.example/missing.jpg"},
        original_url="https://market.yandex.ru/product--x/1",
        normalized_key="ym:item:1",
        affiliate_url="https://market.yandex.ru/cc/OK1",
        require_photo=True,
    )
    assert skipped_photo is None

    async def ok_images(*args, **kwargs):
        return [_png_bytes()]

    monkeypatch.setattr(bot_module, "download_product_images", ok_images)
    cfg_api = make_config(db_path=db.db_path, yandex_api_token="TOK", yandex_clid="555")
    aff_api = YandexAffiliateClient(cfg_api)
    skipped_cc = await build_and_render_cozy_post(
        db,
        cfg_api,
        aff_api,
        {"title": "Товар без cc", "price": 2000, "photo_url": "https://cdn.example/ok.jpg"},
        original_url="https://market.yandex.ru/product--x/2",
        normalized_key="ym:item:2",
        affiliate_url="https://market.yandex.ru/card/x/2",
        require_photo=True,
        require_cc_link=True,
    )
    assert skipped_cc is None


def test_compact_service_header_separate_from_clean_channel_caption() -> None:
    header = build_service_header(
        {
            "promise": "320 ₽",
            "stock_amount": "14 шт.",
            "wb_price": "7900",
            "original_url": "https://market.yandex.ru/product--kbd/200",
        }
    )
    assert "\n" not in header
    assert "💰 320 ₽" in header
    assert "Ост: 14 шт." in header
    assert "WB: 7900 ₽" in header
    assert "Открыть товар на ЯМ" in header


async def test_fake_discount_rejected_by_price_history() -> None:
    cfg = make_config(min_rating=4.6, min_reviews=30, min_discount_pct=25.0, deal_min_price=1000)
    cand = DealCandidate(
        product_id="444444",
        normalized_key="ym:item:444444",
        title="Фейковая скидка",
        price=2000.0,
        old_price=3000.0,
        discount_pct=33.3,
        rating=4.8,
        reviews_count=80,
        reward_rub=150.0,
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
    url, _, via_api = await client_no_token.safe_create_link("https://market.yandex.ru/cc/MY123")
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


def test_parse_bought_count_and_extract_search_extras_from_html() -> None:
    from scraper import extract_search_extras_from_html, parse_bought_count

    assert parse_bought_count(671) == 671
    assert parse_bought_count("671 купили") == 671
    assert parse_bought_count("1,5K купили") == 1500
    assert parse_bought_count("Более 1 тыс. купили") == 1000
    assert parse_bought_count("") is None

    search_html = """
    <html><body>
    <script type="application/json">
    {"widgets":{"search":[{"productId":"777888","brand":{"name":"Logitech"},"ordersCount":671}]}}
    </script>
    </body></html>
    """
    extras = extract_search_extras_from_html(search_html)
    assert extras["777888"]["brand"] == "Logitech"
    assert extras["777888"]["bought_count"] == 671


async def test_search_session_injects_region_id_213_and_parses_bought_and_brand(monkeypatch) -> None:
    import yandex_connector.server as ys
    from deal_finder import _yandex_search_session, search_yandex_deals

    seen_urls: list[str] = []
    seen_cookies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_cookies.append(request.headers.get("cookie", ""))
        return httpx.Response(
            200,
            text='<html><script type="application/json">{"productId":"555000","brand":"Anker","ordersCount":1500}</script></html>',
        )

    def fake_build_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(ys, "build_client", fake_build_client)

    captured: list[str] = []
    with _yandex_search_session(region_id=213, html_sink=captured):
        client = ys.build_client()
        async with client:
            await client.get("https://market.yandex.ru/search?text=gan")

    assert len(seen_urls) == 1
    assert "lr=213" in seen_urls[0]
    assert "yandex_gid=213" in seen_cookies[0]

    cfg = make_config()

    async def fake_search(q: str, **kwargs):
        return {
            "items": [
                {
                    "product_id": "555000",
                    "title": "Зарядное устройство 65W",
                    "price_rub": 1590.0,
                    "rating": 4.9,
                    "rating_count": 400,
                    "url": "https://market.yandex.ru/product--gan/555000",
                }
            ]
        }

    cands = await search_yandex_deals("gan", cfg, search_fn=fake_search, html_pages=captured)
    assert len(cands) == 1
    assert cands[0].brand == "Anker"
    assert cands[0].bought_count == 1500
    assert cands[0].bought_text == "1500 купили"


async def test_real_ssr_escaped_html_purchase_count_brand_name_and_dom_linking() -> None:
    from card_renderer import _format_rating_meta, _split_brand_and_title, render_product_card
    from deal_finder import search_yandex_deals

    # Реальный фрагмент выдачи ЯМ: экранированный JSON (&quot;) в data-zone-data + DOM-строка
    real_dump_html = """
    <html><body>
      <article data-zone-name="snippet-card" data-zone-data="{&quot;productId&quot;:&quot;1038495612&quot;,&quot;brandName&quot;:&quot;Ridberg&quot;,&quot;purchaseCount&quot;:&quot;10702&quot;,&quot;title&quot;:&quot;Электрический чайник Ridberg RK-1701&quot;}">
        <a href="/card/elektricheskii-chainik-ridberg-rk-1701/1038495612">Электрический чайник Ridberg RK-1701</a>
        <span>Оценок: (2.2K) · 10.7K купили</span>
      </article>
      <article data-zone-name="snippet-card">
        <a href="/card/kofemolka-elektricheskaya/998811223">Кофемолка электрическая</a>
        <span>Оценок: (410) · 499 купили</span>
      </article>
    </body></html>
    """

    cfg = make_config()

    async def fake_search(q: str, **kwargs):
        return {
            "items": [
                {
                    "product_id": "1038495612",
                    "title": "Электрический чайник Ridberg RK-1701",
                    "price_rub": 1890.0,
                    "price_old_rub": 2990.0,
                    "rating": 4.9,
                    "rating_count": 2200,
                    "url": "https://market.yandex.ru/card/elektricheskii-chainik-ridberg-rk-1701/1038495612",
                    "image": "https://avatars.mds.yandex.net/kettle.jpg",
                },
                {
                    # Связывание по числовому ID из ссылки и DOM-тексту без JSON
                    "product_id": "",
                    "title": "Кофемолка электрическая",
                    "price_rub": 1290.0,
                    "rating": 4.7,
                    "rating_count": 410,
                    "url": "https://market.yandex.ru/card/kofemolka-elektricheskaya/998811223",
                },
            ]
        }

    cands = await search_yandex_deals("чайник", cfg, search_fn=fake_search, html_pages=[real_dump_html])
    assert len(cands) == 2

    kettle = cands[0]
    assert kettle.brand == "Ridberg"
    assert kettle.bought_count == 10702

    info = kettle.as_post_info()
    brand_prefix, clean_title = _split_brand_and_title(info)
    assert brand_prefix == "RIDBERG"
    assert "Электрический чайник" in clean_title
    rating, meta = _format_rating_meta(info)
    assert rating == 4.9
    assert meta == "4.9 (2.2K) · 10.7K купили"

    card_bytes = render_product_card(info, [_png_bytes()])
    assert card_bytes[:8] == b"\x89PNG\r\n\x1a\n"

    grinder = cands[1]
    assert grinder.bought_count == 499
    _, grinder_meta = _format_rating_meta(grinder.as_post_info())
    assert grinder_meta == "4.7 (410) · 499 купили"


async def test_linking_by_sku_id_ware_md5_and_title_brand_fallback() -> None:
    from deal_finder import search_yandex_deals

    dump = """
    <html><body>
      <script type="application/json">
      {"items":[{"market_sku":"900112233","wareMd5":"abcMD5xyz","purchaseCount":"662"}]}
      </script>
    </body></html>
    """
    cfg = make_config()

    async def fake_search(q: str, **kwargs):
        return {
            "items": [
                {
                    "product_id": "111000222",
                    "sku_id": "900112233",
                    "ware_md5": "abcMD5xyz",
                    "title": "Клавиатура механическая AULA F75 беспроводная",
                    "price_rub": 4990.0,
                    "rating": 4.9,
                    "rating_count": 850,
                    "url": "https://market.yandex.ru/product--aula-f75/111000222",
                }
            ]
        }

    cands = await search_yandex_deals("aula f75", cfg, search_fn=fake_search, html_pages=[dump])
    assert len(cands) == 1
    assert cands[0].brand == "AULA"
    assert cands[0].bought_count == 662
    assert cands[0].bought_text == "662 купили"


async def test_search_yandex_deals_captures_fetch_html_and_matches_mismatched_ids_and_promo(monkeypatch) -> None:
    import yandex_connector.server as ys
    from deal_finder import search_yandex_deals
    from postcard import build_cozy_caption
    from scraper import extract_valid_promo_code

    # Проверка фильтрации промокодов: валидные vs технические promoKey/UUID/хэши
    assert extract_valid_promo_code("NOV500") == "NOV500"
    assert extract_valid_promo_code("SALE15") == "SALE15"
    assert extract_valid_promo_code("promoKey") == ""
    assert extract_valid_promo_code("550e8400-e29b-41d4-a716-446655440000") == ""
    assert extract_valid_promo_code("a1b2c3d4e5f60718") == ""

    # Имитация реального продакшн-дампа:
    # Товар 1: в JSON skuId=5866339473 (в выдаче modelId=4865384292), совпадает по названию + 2 фото + промокод
    # Товар 2: в JSON вообще другой ID, но совпадает по (rating=4.8, reviews_count=1240) + общим словам названия
    prod_html = """
    <html><body>
      <article data-zone-name="snippet-card" data-zone-data="{&quot;skuId&quot;:&quot;5866339473&quot;,&quot;brandName&quot;:&quot;Pragma&quot;,&quot;purchaseCount&quot;:&quot;5907&quot;,&quot;title&quot;:&quot;Швабра с отжимом и ведром Pragma Spin Mop&quot;,&quot;promoCodeSnippet&quot;:{&quot;promoKey&quot;:&quot;a1b2c3d4e5f60718&quot;,&quot;promocodeText&quot;:&quot;NOV500&quot;},&quot;pictures&quot;:[{&quot;url&quot;:&quot;//avatars.mds.yandex.net/get-mpic/111/orig&quot;},{&quot;url&quot;:&quot;//avatars.mds.yandex.net/get-mpic/222/orig&quot;}]}">
        <a href="/card/shvabra-pragma/5866339473">Швабра с отжимом</a>
      </article>
      <article data-zone-name="snippet-card" data-zone-data="{&quot;itemId&quot;:&quot;999999999&quot;,&quot;brandName&quot;:&quot;Tuvio&quot;,&quot;purchaseCount&quot;:&quot;3420&quot;,&quot;rating&quot;:4.8,&quot;gradesCount&quot;:1240,&quot;title&quot;:&quot;Аэрогриль Tuvio Digital 5L&quot;,&quot;promoCodeSnippet&quot;:{&quot;code&quot;:&quot;550e8400-e29b-41d4-a716-446655440000&quot;}}">
      </article>
    </body></html>
    """

    async def fake_fetch_html(url: str, label: str, ctx=None) -> str:
        assert "lr=213" in url
        return prod_html

    async def fake_yandex_search(query: str, page: int = 1, limit: int = 12, ctx=None):
        await ys._fetch_html("https://market.yandex.ru/search?text=pragma", "yandex_search", ctx)
        return {
            "items": [
                {
                    "product_id": "4865384292",
                    "title": "Швабра с отжимом и ведром Pragma Spin Mop",
                    "price_rub": 1990.0,
                    "price_old_rub": 2990.0,
                    "rating": 4.9,
                    "rating_count": 3100,
                    "url": "https://market.yandex.ru/card/shvabra/4865384292",
                    "image": "https://avatars.mds.yandex.net/get-mpic/111/orig",
                },
                {
                    "product_id": "777000111",
                    "title": "Аэрогриль Tuvio Digital 5L чёрный",
                    "price_rub": 4990.0,
                    "price_old_rub": 6990.0,
                    "rating": 4.8,
                    "rating_count": 1240,
                    "url": "https://market.yandex.ru/card/tuvio/777000111",
                    "image": "https://avatars.mds.yandex.net/get-mpic/333/orig",
                },
            ]
        }

    monkeypatch.setattr(ys, "_fetch_html", fake_fetch_html)
    monkeypatch.setattr(ys, "yandex_search", fake_yandex_search)

    cfg = make_config(yandex_region_id=213, default_promo_code="DEFAULT10")
    cands = await search_yandex_deals("швабра", cfg)
    assert len(cands) == 2

    mop = cands[0]
    assert mop.bought_count == 5907
    assert mop.brand == "Pragma"
    assert mop.promo_code == "NOV500"
    assert len(mop.images) >= 2
    assert "https://avatars.mds.yandex.net/get-mpic/222/orig" in mop.images
    # Промокод продавца имеет приоритет над DEFAULT_PROMO_CODE
    info = mop.as_post_info(promo_code=cfg.default_promo_code)
    assert info["promo_code"] == "NOV500"
    caption = build_cozy_caption(info, "https://market.yandex.ru/cc/MOP1")
    assert "NOV500" in caption
    assert "DEFAULT10" not in caption

    grill = cands[1]
    assert grill.bought_count == 3420
    assert grill.brand == "Tuvio"
    assert grill.promo_code == ""  # UUID отфильтрован
    assert grill.as_post_info(promo_code="DEFAULT10")["promo_code"] == "DEFAULT10"


def test_dual_benefit_filter_sberboom_vs_reward_107() -> None:
    """Кейс SberBoom (-70%, reward_rub=0) отбрасывается; скидка >=30%, рейтинг >=4.5, reward_rub=107 проходит."""
    cfg = make_config(
        deal_min_price=300,
        deal_max_price=50000,
        min_discount_pct=30.0,
        max_discount_pct=70.0,
        min_rating=4.5,
        min_reviews=50,
        min_reward_rub=70.0,
        min_reward_pct=10.0,
    )

    sberboom_zero = DealCandidate(
        product_id="sber1",
        normalized_key="ym:item:sber1",
        title="Умная колонка Sber SberBoom 40 Вт",
        price=5401.0,
        old_price=18000.0,
        discount_pct=70.0,
        rating=4.7,
        reviews_count=3499,
        reward_rub=0.0,
        promise_rub=0.0,
    )
    ok_zero, reason_zero = filter_candidate(sberboom_zero, cfg)
    assert ok_zero is False
    assert "вознаграждение" in reason_zero.lower()

    sberboom_missing = DealCandidate(
        product_id="sber2",
        normalized_key="ym:item:sber2",
        title="Умная колонка Sber SberBoom 40 Вт",
        price=5401.0,
        old_price=18000.0,
        discount_pct=70.0,
        rating=4.7,
        reviews_count=3499,
        reward_rub=None,
        promise_rub=None,
    )
    assert filter_candidate(sberboom_missing, cfg)[0] is False

    good_deal = DealCandidate(
        product_id="good107",
        normalized_key="ym:item:good107",
        title="Наушники TWS",
        price=1800.0,
        old_price=2571.0,
        discount_pct=30.0,
        rating=4.5,
        reviews_count=50,
        reward_rub=107.0,
        promise_rub=107.0,
    )
    assert filter_candidate(good_deal, cfg)[0] is True

    impulse_pct_deal = DealCandidate(
        product_id="imp55",
        normalized_key="ym:item:imp55",
        title="Кабель USB-C 100W",
        price=500.0,
        old_price=800.0,
        discount_pct=37.5,
        rating=4.8,
        reviews_count=120,
        reward_rub=55.0,
        promise_rub=55.0,
    )
    assert filter_candidate(impulse_pct_deal, cfg)[0] is True

    low_pct_low_rub = DealCandidate(
        product_id="low55",
        normalized_key="ym:item:low55",
        title="Держатель для телефона",
        price=1000.0,
        old_price=1600.0,
        discount_pct=37.5,
        rating=4.8,
        reviews_count=120,
        reward_rub=55.0,
        promise_rub=55.0,
    )
    assert filter_candidate(low_pct_low_rub, cfg)[0] is False


def test_mix_deal_tiers_alternates_impulse_and_hits() -> None:
    from deal_finder import mix_deal_tiers

    hit1 = DealCandidate(product_id="h1", title="Хит 1", price=6000.0, discount_pct=40.0, reward_rub=400.0)
    hit2 = DealCandidate(product_id="h2", title="Хит 2", price=8000.0, discount_pct=35.0, reward_rub=500.0)
    imp1 = DealCandidate(product_id="i1", title="Импульс 1", price=900.0, discount_pct=45.0, reward_rub=110.0)
    imp2 = DealCandidate(product_id="i2", title="Импульс 2", price=1200.0, discount_pct=35.0, reward_rub=130.0)

    mixed_after_hit = mix_deal_tiers([hit1, hit2, imp1, imp2], last_price=6000.0)
    assert mixed_after_hit[0].product_id in ("i1", "i2")
    assert mixed_after_hit[1].product_id in ("h1", "h2")

    mixed_after_imp = mix_deal_tiers([hit1, hit2, imp1, imp2], last_price=900.0)
    assert mixed_after_imp[0].product_id in ("h1", "h2")
    assert mixed_after_imp[1].product_id in ("i1", "i2")


def test_db_stores_reward_fields_and_public_post_hides_reward(db) -> None:
    from postcard import build_cozy_caption

    post_id = db.create_post(
        {
            "original_url": "https://market.yandex.ru/product--test/123",
            "normalized_key": "ym:item:123",
            "title": "Тестовый товар",
            "price": "1800",
            "promise": "107 ₽",
            "reward_rub": 107.0,
            "reward_pct": 5.94,
            "status": "published",
            "published_at": "2026-12-16T10:00:00+00:00",
        }
    )
    row = db.get_post(post_id)
    assert row is not None
    assert row["reward_rub"] == 107.0
    assert row["reward_pct"] == 5.94

    last = db.get_last_published_post()
    assert last is not None
    assert last["id"] == post_id

    caption = build_cozy_caption(
        {
            "title": "Тестовый товар",
            "price": 1800,
            "old_price": 2600,
            "rating": 4.7,
            "reviews_count": 120,
            "promise": "107 ₽",
            "reward_rub": 107.0,
            "reward_pct": 5.94,
        },
        "https://market.yandex.ru/cc/TEST123",
    )
    assert "107" not in caption
    assert "5.94" not in caption
