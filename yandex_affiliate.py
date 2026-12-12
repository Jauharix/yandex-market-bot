"""Клиент партнёрского API Яндекс Маркета и утилиты работы со ссылками."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from config import Config


class AffiliateAPIError(Exception):
    """Ошибка при обращении к API партнёрской программы Яндекс Маркета."""


@dataclass
class AffiliateResult:
    short_url: str = ""
    full_url: str = ""
    erid: str = ""
    title: str = ""
    product_photo: str = ""
    price: str = ""
    promise: str = ""
    potential_discount: str = ""
    stock_amount: str = ""
    raw_response: dict[str, Any] = field(default_factory=dict)

    @property
    def best_url(self) -> str:
        return self.short_url or self.full_url


def extract_erid_from_url(url: str) -> str:
    """Извлекает параметр erid из query-строки URL, если он там присутствует."""
    if not url:
        return ""
    try:
        parsed = urlparse(url.strip())
        qs = parse_qs(parsed.query)
        for key in ("erid", "ERID"):
            vals = qs.get(key)
            if vals and vals[0].strip():
                return vals[0].strip()
    except Exception:
        return ""
    return ""


def normalize_market_url(url: str) -> str:
    """Нормализует ссылку Яндекс Маркета для защиты от дублей в SQLite."""
    raw = url.strip()
    if not raw:
        return ""

    parsed = urlparse(raw)
    path = parsed.path or ""
    qs = parse_qs(parsed.query)

    # 1. Явный SKU / modelid в query-параметрах
    for key in ("sku", "modelid", "offerid"):
        vals = qs.get(key)
        if vals and vals[0].strip():
            return f"ym:{key}:{vals[0].strip()}"

    # 2. Числовой ID карточки товара в пути (/product--slug/123456 или /card/slug/123456)
    m_product = re.search(r"/(?:product--[^/]+|card/[^/]+|offer)/(\d+)", path)
    if m_product:
        return f"ym:item:{m_product.group(1)}"

    # 3. Короткие ссылки (ya.cc/..., market.yandex.ru/cc/...) или прочие URL
    clean_host = parsed.netloc.lower()
    clean_path = path.rstrip("/")
    return f"{clean_host}{clean_path}"


def _format_currency_code(code: str) -> str:
    upper = code.strip().upper()
    if upper in ("RUR", "RUB", "₽"):
        return "₽"
    if upper == "USD":
        return "$"
    if upper == "EUR":
        return "€"
    return code.strip()


def _format_number(val: Any) -> str:
    if val is None or val == "":
        return ""
    try:
        num = float(str(val).replace(" ", "").replace(",", "."))
        if num.is_integer():
            return f"{int(num):,}".replace(",", " ")
        return f"{num:,.2f}".replace(",", " ").rstrip("0").rstrip(".")
    except (ValueError, TypeError):
        return str(val).strip()


def _format_money(value: Any) -> str:
    """Форматирует цену/вознаграждение/скидку из разных возможных форматов ответа API."""
    if value is None or value == "":
        return ""

    if isinstance(value, (int, float)):
        return f"{_format_number(value)} ₽"

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if re.fullmatch(r"\d+(?:[.,]\d+)?", text):
            return f"{_format_number(text)} ₽"
        return text

    if isinstance(value, dict):
        currency = _format_currency_code(
            str(value.get("currency") or value.get("currencyCode") or "₽")
        )
        if "value" in value and value["value"] is not None:
            return f"{_format_number(value['value'])} {currency}".strip()
        if "amount" in value and value["amount"] is not None:
            return f"{_format_number(value['amount'])} {currency}".strip()
        if "min" in value or "max" in value:
            lo = _format_number(value.get("min"))
            hi = _format_number(value.get("max"))
            if lo and hi and lo != hi:
                return f"{lo}–{hi} {currency}".strip()
            single = lo or hi
            return f"{single} {currency}".strip() if single else ""

    return str(value).strip()


def _format_stock(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        return f"{int(value)} шт."
    text = str(value).strip()
    if text.isdigit():
        return f"{text} шт."
    return text


def _normalize_photo_url(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, list) and value:
        return _normalize_photo_url(value[0])
    if isinstance(value, dict):
        for key in ("url", "src", "href"):
            if value.get(key):
                return _normalize_photo_url(value[key])
        return ""
    url = str(value).strip()
    if url.startswith("//"):
        return f"https:{url}"
    return url


def parse_link_response(payload: dict[str, Any], fallback_erid: str = "") -> AffiliateResult:
    """Разбирает JSON-ответ метода v3/affiliate/partner/link/create."""
    if not isinstance(payload, dict):
        raise AffiliateAPIError("Некорректный формат ответа API (ожидался JSON-объект)")

    if payload.get("errors"):
        raise AffiliateAPIError(f"Ошибка API Яндекс Маркета: {payload['errors']}")
    if payload.get("error"):
        raise AffiliateAPIError(f"Ошибка API Яндекс Маркета: {payload['error']}")

    result = payload.get("result")
    if not isinstance(result, dict):
        result = payload

    link = result.get("link")
    if not isinstance(link, dict):
        link = result

    short_url = str(link.get("shortUrl") or result.get("shortUrl") or "").strip()
    full_url = str(link.get("url") or result.get("url") or "").strip()
    title = str(link.get("title") or result.get("title") or "").strip()
    product_photo = _normalize_photo_url(
        link.get("productPhoto") or result.get("productPhoto")
    )

    raw_price = result.get("price") if result.get("price") is not None else link.get("price")
    raw_promise = (
        result.get("promise") if result.get("promise") is not None else link.get("promise")
    )
    raw_discount = (
        result.get("potential_discount")
        if result.get("potential_discount") is not None
        else result.get("potentialDiscount")
        if result.get("potentialDiscount") is not None
        else link.get("potential_discount")
        if link.get("potential_discount") is not None
        else link.get("potentialDiscount")
    )
    raw_stock = (
        result.get("stockAmount")
        if result.get("stockAmount") is not None
        else link.get("stockAmount")
    )

    resolved_erid = (
        extract_erid_from_url(short_url)
        or extract_erid_from_url(full_url)
        or fallback_erid.strip()
    )

    return AffiliateResult(
        short_url=short_url,
        full_url=full_url,
        erid=resolved_erid,
        title=title,
        product_photo=product_photo,
        price=_format_money(raw_price),
        promise=_format_money(raw_promise),
        potential_discount=_format_money(raw_discount),
        stock_amount=_format_stock(raw_stock),
        raw_response=payload,
    )


class YandexAffiliateClient:
    """Асинхронный клиент GET v3/affiliate/partner/link/create."""

    def __init__(self, config: Config) -> None:
        self.api_url = config.yandex_api_url
        self.token = config.yandex_api_token
        self.place_id = config.yandex_place_id
        self.clid = config.yandex_clid
        self.vid = config.yandex_vid
        self.default_erid = config.yandex_default_erid
        self.is_use_discount = config.yandex_is_use_discount

    @property
    def is_configured(self) -> bool:
        """API готов к работе, если заданы OAuth-токен и place_id или clid."""
        return bool(self.token and (self.place_id or self.clid))

    async def create_link(self, url: str, erid: str = "") -> AffiliateResult:
        """Генерирует партнёрскую ссылку и забирает метаданные товара через API."""
        if not self.is_configured:
            raise AffiliateAPIError(
                "API Яндекс Маркета не настроен (нужны YANDEX_API_TOKEN и YANDEX_PLACE_ID / YANDEX_CLID)"
            )

        effective_erid = (erid or self.default_erid).strip()

        params: dict[str, str] = {
            "url": url.strip(),
            "format": "json",
        }
        if self.place_id:
            params["place_id"] = self.place_id
        elif self.clid:
            params["clid"] = self.clid

        if self.vid:
            params["vid"] = self.vid
        if effective_erid:
            params["erid"] = effective_erid

        discount_flag = self.is_use_discount.strip().lower()
        if discount_flag in ("true", "false"):
            params["isUseDiscount"] = discount_flag

        headers = {
            "Authorization": f"OAuth {self.token}",
            "Accept": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                resp = await client.get(self.api_url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise AffiliateAPIError(f"Сетевая ошибка при запросе к API Яндекс Маркета: {exc}") from exc

        if resp.status_code >= 400:
            snippet = resp.text.strip()[:400]
            raise AffiliateAPIError(
                f"API Яндекс Маркета вернул HTTP {resp.status_code}: {snippet}"
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise AffiliateAPIError(
                f"Не удалось разобрать JSON-ответ API Яндекс Маркета: {resp.text[:300]}"
            ) from exc

        return parse_link_response(payload, fallback_erid=effective_erid)
