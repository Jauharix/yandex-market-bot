"""Тесты реального поиска выгодных товаров (compare_prices / compare_verify_offer)."""

from __future__ import annotations

from typing import Any

import pytest

from market_research import (
    PRICE_CHECK_BLOCKED,
    PRICE_CHECK_VERIFIED,
    best_offer,
    compare_candidate,
    evaluate,
    evaluate_price_gate,
    find_deals,
    parse_comparison,
)
from tests.conftest import make_config


def make_offer(source: str, price: float | None, **extra: Any) -> dict[str, Any]:
    offer = {
        "source": source,
        "product_id": f"{source}-1",
        "variant_id": "SKU-1",
        "title": f"Товар {source}",
        "price_rub": price,
        "price_kind": "regular",
        "currency": "rub",
        "rating": 4.7,
        "rating_count": 320,
        "image_url": "https://avatars.mds.yandex.net/get/photo.jpg",
        "url": f"https://{source}.example/product/1",
        "in_stock": True,
    }
    offer.update(extra)
    return offer


def make_result(
    *,
    ym: float | None = 600,
    wb: float | None = 1190,
    ozon: float | None = 1050,
    complete: bool = True,
    statuses: dict[str, str] | None = None,
    ym_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    statuses = statuses or {"wildberries": "ok", "ozon": "ok", "yandex_market": "ok"}
    outcomes = [{"source": s, "status": status} for s, status in statuses.items()]
    return {
        "query": "наушники",
        "complete": complete,
        "sources_ok": [s for s, status in statuses.items() if status == "ok"],
        "source_outcomes": outcomes,
        "offers": [
            make_offer("yandex_market", ym, **(ym_extra or {})),
            make_offer("wildberries", wb),
            make_offer("ozon", ozon),
        ],
        "warnings": [],
    }


async def fake_compare(**kwargs: Any) -> dict[str, Any]:
    assert kwargs["sources"] == ["wildberries", "ozon", "yandex_market"]
    assert kwargs["in_stock_only"] is True
    return make_result()


async def fake_verify(**kwargs: Any) -> dict[str, Any]:
    assert kwargs["source"] == "yandex_market"
    return {"record": {"price_rub": 600}}


def test_best_offer_ignores_conditional_and_out_of_stock() -> None:
    offers = [
        make_offer("wildberries", 990, price_kind="wallet"),
        make_offer("wildberries", 1200, in_stock=False),
        make_offer("wildberries", 1190),
        make_offer("ozon", 1050),
    ]
    chosen = best_offer(offers, "wildberries")
    assert chosen and chosen["price_rub"] == 1190
    assert best_offer(offers, "yandex_market") is None


def test_parse_comparison_prices_and_discount() -> None:
    check = parse_comparison(make_result(), "наушники")
    assert check.complete is True
    assert (check.ym_price, check.wb_price, check.ozon_price) == (600, 1190, 1050)
    assert check.best_competitor_price == 1050
    assert check.discount_pct == pytest.approx(42.9, abs=0.1)
    assert check.rating == 4.7 and check.rating_count == 320
    assert check.title == "Товар yandex_market"


def test_evaluate_accepts_real_discount() -> None:
    cfg = make_config()
    check = parse_comparison(make_result(), "наушники")
    ok, reason = evaluate(check, cfg)
    assert ok is True and reason == "ok"
    assert "600 ₽" in check.as_post_fields()["price"]
    assert check.as_post_fields()["price_check_status"] == PRICE_CHECK_VERIFIED


def test_evaluate_rejects_partial_comparison() -> None:
    cfg = make_config()
    check = parse_comparison(
        make_result(complete=False, statuses={"wildberries": "blocked", "ozon": "blocked", "yandex_market": "ok"}),
        "наушники",
    )
    ok, reason = evaluate(check, cfg)
    assert ok is False
    assert "неполное" in reason and "wildberries" in reason


def test_evaluate_rejects_small_discount() -> None:
    check = parse_comparison(make_result(wb=650, ozon=640), "наушники")
    ok, reason = evaluate(check, make_config(min_real_discount_pct=15))
    assert ok is False
    assert "меньше порога" in reason


def test_evaluate_rejects_no_rating_or_few_reviews() -> None:
    no_rating = parse_comparison(make_result(ym_extra={"rating": None}), "x")
    assert evaluate(no_rating, make_config())[0] is False
    few = parse_comparison(make_result(ym_extra={"rating_count": 2}), "x")
    assert "отзывов" in evaluate(few, make_config())[1]


def test_evaluate_rejects_missing_price() -> None:
    check = parse_comparison(make_result(wb=None), "x")
    ok, reason = evaluate(check, make_config())
    assert ok is False and "нет обычной цены" in reason


async def test_compare_candidate_with_mocked_mcp() -> None:
    cfg = make_config()
    check = await compare_candidate("наушники", cfg, compare_fn=fake_compare, verify_fn=fake_verify)
    assert check.ok is True
    assert check.verified_offer is True
    assert check.discount_pct > 15
    assert check.erid == ""  # не подставляем выдуманный erid


async def test_compare_candidate_handles_transport_failure() -> None:
    async def broken(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("transport_down")

    check = await compare_candidate("наушники", make_config(), compare_fn=broken, verify_fn=fake_verify)
    assert check.ok is False and "transport_down" in check.reason
    assert check.as_post_fields()["price_check_status"] == PRICE_CHECK_BLOCKED


async def test_find_deals_filters_only_passing() -> None:
    async def mixed(**kwargs: Any) -> dict[str, Any]:
        if kwargs["query"] == "плохой":
            return make_result(wb=650, ozon=640)
        return make_result()

    deals = await find_deals(["хороший", "плохой", "ещё"], make_config(), compare_fn=mixed, verify_fn=fake_verify)
    assert [d.query for d in deals] == ["хороший", "ещё"]


def test_evaluate_price_gate_on_stored_post() -> None:
    cfg = make_config(require_price_check=True)
    good = {
        "price_check_status": PRICE_CHECK_VERIFIED,
        "verified_discount_pct": 42.9,
        "rating": 4.7,
        "reviews_count": 320,
    }
    assert evaluate_price_gate(good, cfg)[0] is True
    assert "не проверена" in evaluate_price_gate({**good, "price_check_status": ""}, cfg)[1]
    assert "порога" in evaluate_price_gate({**good, "verified_discount_pct": 3}, cfg)[1]
    assert "рейтинг" in evaluate_price_gate({**good, "rating": 3.0}, cfg)[1]
    assert "отзывов" in evaluate_price_gate({**good, "reviews_count": 1}, cfg)[1]
    assert evaluate_price_gate({}, make_config(require_price_check=False))[0] is True


@pytest.mark.parametrize("first_status", ["timeout", "429"])
async def test_retry_only_wb_and_merge_other_prices(first_status):
    calls = []

    async def compare(**kwargs):
        calls.append(kwargs["sources"])
        if len(calls) == 1:
            raw = make_result(wb=None, complete=False, statuses={
                "wildberries": "timeout" if first_status == "timeout" else "blocked",
                "yandex_market": "ok", "ozon": "ok",
            })
            if first_status == "429":
                raw["source_outcomes"][0].update(error_code="rate_limited", retry_after_s=0.1)
            return raw
        return make_result(statuses={"wildberries": "ok"})

    check = await compare_candidate("наушники", make_config(), compare_fn=compare, verify_fn=fake_verify)
    assert calls == [["wildberries", "ozon", "yandex_market"], ["wildberries"]]
    assert check.complete and check.ok
    assert (check.ym_price, check.wb_price, check.ozon_price) == (600, 1190, 1050)


async def test_wb_retry_respects_cooldown_and_preserves_partial_prices(caplog):
    calls = []

    async def compare(**kwargs):
        calls.append(kwargs["sources"])
        raw = make_result(complete=False, statuses={
            "wildberries": "blocked", "yandex_market": "ok", "ozon": "ok",
        })
        raw["source_outcomes"][0].update(error_code="rate_limited", retry_after_s=60)
        return raw

    check = await compare_candidate("наушники", make_config(), compare_fn=compare)
    assert len(calls) == 1
    assert not check.complete and not check.ok
    assert (check.ym_price, check.wb_price, check.ozon_price) == (600, None, 1050)
    assert "сравнение неполное" in caplog.text


async def test_wb_retry_stops_after_two_retries_on_timeouts(caplog):
    from market_research import compare_with_wb_retry

    calls = []

    async def compare(**kwargs):
        calls.append(kwargs["sources"])
        raise TimeoutError

    raw = await compare_with_wb_retry(
        compare, query="наушники", sources=["wildberries"], per_source_limit=3, timeout=5,
    )
    assert calls == [["wildberries"]] * 3
    assert raw["source_outcomes"][0]["status"] == "timeout"
    assert not raw["complete"]
    assert "Wildberries" in caplog.text


async def test_builtin_wb_connector_sends_catalog_headers():
    from wb_connector.server import _wb_client

    async with _wb_client() as client:
        request = client.build_request("GET", "https://search.wb.ru/")
    assert request.headers["accept"].startswith("application/json")
    assert request.headers["accept-language"].startswith("ru")
    assert request.headers["origin"] == "https://www.wildberries.ru"
    assert request.headers["referer"] == "https://www.wildberries.ru/"
    assert request.headers["user-agent"].startswith("Mozilla/")
