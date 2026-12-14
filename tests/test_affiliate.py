"""Ретраи API Яндекс Маркета, разбор ответа, дедупликация товаров."""

from __future__ import annotations

import json

import httpx
import pytest

from tests.conftest import MARKET_URL, make_config, mock_factory
from yandex_affiliate import (
    AffiliateAPIError,
    YandexAffiliateClient,
    extract_erid_from_url,
    normalize_market_url,
    parse_link_response,
)


def _api_config(**kw):
    return make_config(yandex_api_token="TEST_OAUTH", yandex_place_id="42", api_retry_backoff=0.0, **kw)


def _link_payload(url: str, **extra):
    payload = {"result": {"link": {"shortUrl": url, "url": url, "title": "Кронштейн"}}}
    payload["result"].update(extra)
    return payload


async def test_create_link_retries_on_5xx_then_succeeds() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert "OAuth" in request.headers.get("Authorization", "")
        if calls < 3:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json=_link_payload("https://ya.cc/ABC123"))

    client = YandexAffiliateClient(_api_config(api_retry_attempts=3), client_factory=mock_factory(handler))
    result = await client.create_link(MARKET_URL)
    assert calls == 3
    assert result.best_url == "https://ya.cc/ABC123"
    assert result.title == "Кронштейн"


async def test_create_link_retries_on_network_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(200, json=_link_payload("https://ya.cc/ABC123"))

    client = YandexAffiliateClient(_api_config(api_retry_attempts=2), client_factory=mock_factory(handler))
    result = await client.create_link(MARKET_URL)
    assert calls == 2
    assert result.best_url


async def test_create_link_does_not_retry_400() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, text="bad request")

    client = YandexAffiliateClient(_api_config(api_retry_attempts=3), client_factory=mock_factory(handler))
    with pytest.raises(AffiliateAPIError) as exc:
        await client.create_link(MARKET_URL)
    assert calls == 1
    assert "HTTP 400" in str(exc.value)


async def test_create_link_rejects_unmarked_link() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_link_payload("https://market.yandex.ru/product--x/999"))

    client = YandexAffiliateClient(_api_config(), client_factory=mock_factory(handler))
    with pytest.raises(AffiliateAPIError) as exc:
        await client.create_link(MARKET_URL)
    assert "партнёрского маркера" in str(exc.value)


async def test_create_link_rejects_empty_link() -> None:
    client = YandexAffiliateClient(_api_config(), client_factory=mock_factory(lambda r: httpx.Response(200, json={"result": {}})))
    with pytest.raises(AffiliateAPIError) as exc:
        await client.create_link(MARKET_URL)
    assert "не вернул партнёрскую ссылку" in str(exc.value)


async def test_create_link_accepts_erid_without_url_marker() -> None:
    client = YandexAffiliateClient(
        _api_config(),
        client_factory=mock_factory(
            lambda r: httpx.Response(200, json=_link_payload("https://market.yandex.ru/product--x/999"))
        ),
    )
    # erid из запроса/ответа тоже считается признаком сгенерированной партнёрки
    client.default_erid = "TESTERID"
    result = await client.create_link(MARKET_URL)
    assert result.erid == "TESTERID"


async def test_create_link_not_configured() -> None:
    client = YandexAffiliateClient(make_config())
    with pytest.raises(AffiliateAPIError):
        await client.create_link(MARKET_URL)


def test_parse_link_response_and_erid() -> None:
    payload = _link_payload(
        "https://market.yandex.ru/product--x/1?erid=ERID123",
        price=2490,
        promise={"value": 120, "currency": "RUR"},
        potentialDiscount=300,
        stockAmount=7,
        productPhoto="//avatars.mds.yandex.net/get/xxx/orig",
    )
    result = parse_link_response(payload)
    assert result.price == "2 490 ₽"
    assert result.promise == "120 ₽"
    assert result.potential_discount == "300 ₽"
    assert result.stock_amount == "7 шт."
    assert result.product_photo.startswith("https://")
    assert result.erid == "ERID123"
    assert extract_erid_from_url("https://ya.cc/x?ERID=AbC") == "AbC"


def test_parse_link_response_errors() -> None:
    with pytest.raises(AffiliateAPIError):
        parse_link_response({"errors": [{"code": "BAD"}]})


@pytest.mark.parametrize(
    "url,expected",
    [
        (MARKET_URL, "ym:item:123456"),
        (MARKET_URL + "/?erid=AAA&clid=1&utm_source=partner", "ym:item:123456"),
        ("https://MARKET.YANDEX.RU/product--kronshteyn/123456/", "ym:item:123456"),
        ("https://market.yandex.ru/product--x/1?sku=ABC", "ym:sku:abc"),
        ("https://ya.cc/AbCd", "ya.cc/AbCd"),
    ],
)
def test_normalize_market_url_dedup(url: str, expected: str) -> None:
    assert normalize_market_url(url) == expected


def test_normalize_market_url_handles_empty() -> None:
    assert normalize_market_url("") == ""


async def test_is_use_discount_defaults_to_false_and_normalizes_values() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("isUseDiscount", ""))
        return httpx.Response(200, json=_link_payload("https://ya.cc/ABC123"))

    # По умолчанию ("") и при "0" / "false" передаётся "false" (полная реферальная выплата)
    for raw_flag, expected in (("", "false"), ("0", "false"), ("false", "false"), ("1", "true"), ("true", "true")):
        seen.clear()
        client = YandexAffiliateClient(
            _api_config(yandex_is_use_discount=raw_flag),
            client_factory=mock_factory(handler),
        )
        await client.create_link(MARKET_URL)
        assert seen == [expected]
