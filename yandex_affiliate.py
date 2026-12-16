"""Клиент партнёрского API Яндекс Маркета и утилиты работы со ссылками."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx
from outbound_http import async_client

from config import Config
from monetization import has_partner_marker

logger = logging.getLogger("yanmarket_bot.affiliate")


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
    price_rub: float | None = None
    discount_pct: float | None = None
    promise_rub: float | None = None
    reward_rub: float | None = None
    reward_pct: float | None = None
    stock_count: int | None = None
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


# Трекинг/партнёрские параметры не должны менять ключ дедупликации товара
TRACKING_QUERY_KEYS = frozenset(
    {
        "erid", "clid", "utm_source", "utm_medium", "utm_campaign", "utm_content",
        "utm_term", "ref", "referrer", "spm", "lr", "noreask", "cpa", "hid",
        "subid", "partner", "partner_id", "vid", "place_id", "yandexuid",
    }
)


def normalize_market_url(url: str) -> str:
    """Нормализует ссылку Яндекс Маркета для защиты от дублей в SQLite.

    Убирает трекинг-параметры, фрагмент, регистр хоста и завершающий слэш,
    чтобы один и тот же товар с разными erid/clid/utm не создавал новые посты.
    """
    raw = url.strip()
    if not raw:
        return ""

    parsed = urlparse(raw)
    path = (parsed.path or "").rstrip("/")
    qs = {k: v for k, v in parse_qs(parsed.query).items() if k.lower() not in TRACKING_QUERY_KEYS}

    # 1. Явный SKU / modelid в query-параметрах
    for key in ("sku", "modelid", "offerid"):
        vals = qs.get(key)
        if vals and vals[0].strip():
            return f"ym:{key}:{vals[0].strip().lower()}"

    # 2. Числовой ID карточки товара в пути (/product--slug/123456 или /card/slug/123456)
    m_product = re.search(r"/(?:product--[^/]+|card/[^/]+|offer)/(\d+)", path)
    if m_product:
        return f"ym:item:{m_product.group(1)}"

    # 3. Короткие ссылки (ya.cc/..., market.yandex.ru/cc/...) или прочие URL
    clean_host = parsed.netloc.lower()
    return f"{clean_host}{path}"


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


def normalize_is_use_discount(value: str | None) -> str:
    """Нормализует флаг isUseDiscount: по умолчанию 'false' (полная выплата партнёру)."""
    raw = (value or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return "true"
    return "false"


def _extract_numeric(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        for key in ("value", "amount", "percent", "pct"):
            if value.get(key) is not None:
                return _extract_numeric(value[key])
        return None
    text = re.sub(r"[^\d.,-]", "", str(value).replace("\u00a0", "").replace(" ", "").replace(",", "."))
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _extract_stock_count(value: Any) -> int | None:
    num = _extract_numeric(value)
    if num is None:
        return None
    return max(0, int(round(num)))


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
    raw_promise = next(
        (
            v
            for v in (
                result.get("promise"),
                link.get("promise"),
                result.get("reward"),
                link.get("reward"),
                result.get("partnerReward"),
                link.get("partnerReward"),
            )
            if v is not None
        ),
        None,
    )
    raw_reward_pct = next(
        (
            v
            for v in (
                result.get("promisePercent"),
                link.get("promisePercent"),
                result.get("rewardPercent"),
                link.get("rewardPercent"),
                result.get("commissionPercent"),
                link.get("commissionPercent"),
                result.get("rate"),
                link.get("rate"),
            )
            if v is not None
        ),
        None,
    )
    raw_discount = (
        result.get("discount")
        if result.get("discount") is not None
        else link.get("discount")
        if link.get("discount") is not None
        else result.get("potential_discount")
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

    price_rub = _extract_numeric(raw_price)
    promise_rub = _extract_numeric(raw_promise)
    reward_pct = _extract_numeric(raw_reward_pct)
    discount_pct = _extract_numeric(raw_discount)
    stock_count = _extract_stock_count(raw_stock)

    normalized_promise = promise_rub if promise_rub is not None and promise_rub >= 0 else None
    normalized_reward_pct = reward_pct if reward_pct is not None and reward_pct >= 0 else None

    if normalized_promise is None and normalized_reward_pct and normalized_reward_pct > 0 and price_rub and price_rub > 0:
        normalized_promise = round(price_rub * normalized_reward_pct / 100.0, 2)
    if (normalized_reward_pct is None or normalized_reward_pct == 0) and normalized_promise and normalized_promise > 0 and price_rub and price_rub > 0:
        normalized_reward_pct = round(normalized_promise / price_rub * 100.0, 2)

    # Поле discount в Affiliate API v3 обычно приходит как % (если > 0 и <= 99) либо формат денег для potentialDiscount
    formatted_discount = ""
    if raw_discount is not None and raw_discount != "":
        if (result.get("discount") is not None or link.get("discount") is not None) and discount_pct is not None and discount_pct <= 99:
            formatted_discount = f"{int(round(discount_pct))}%"
        else:
            formatted_discount = _format_money(raw_discount)

    return AffiliateResult(
        short_url=short_url,
        full_url=full_url,
        erid=resolved_erid,
        title=title,
        product_photo=product_photo,
        price=_format_money(raw_price),
        promise=_format_money(raw_promise),
        potential_discount=formatted_discount,
        stock_amount=_format_stock(raw_stock),
        price_rub=price_rub if price_rub and price_rub > 0 else None,
        discount_pct=discount_pct if discount_pct and discount_pct > 0 else None,
        promise_rub=normalized_promise,
        reward_rub=normalized_promise,
        reward_pct=normalized_reward_pct,
        stock_count=stock_count,
        raw_response=payload,
    )


class YandexAffiliateClient:
    """Асинхронный клиент GET v3/affiliate/partner/link/create."""

    def __init__(
        self,
        config: Config,
        client_factory: Callable[..., httpx.AsyncClient] | None = None,
    ) -> None:
        self.api_url = config.yandex_api_url
        self.token = config.yandex_api_token
        self.place_id = config.yandex_place_id
        self.clid = config.yandex_clid
        self.vid = config.yandex_vid
        self.default_erid = config.yandex_default_erid
        self.is_use_discount = config.yandex_is_use_discount
        self.retries = config.api_retry_attempts
        self.backoff = config.api_retry_backoff
        if client_factory is not None:
            self.client_factory = client_factory
        elif getattr(config, "direct_image_download", True):
            # Affiliate API Яндекс Маркета отвечает с VPS напрямую — не тратим трафик ASocks
            self.client_factory = httpx.AsyncClient
        else:
            self.client_factory = async_client

    @property
    def is_configured(self) -> bool:
        """API готов к работе, если заданы OAuth-токен и place_id или clid."""
        return bool(self.token and (self.place_id or self.clid))

    async def _get_payload(self, params: dict[str, str], headers: dict[str, str]) -> dict[str, Any]:
        """GET с ретраями на сетевых ошибках, 429 и 5xx (ретраи API, Y3)."""
        last_error = "нет ответа API"
        for attempt in range(max(1, self.retries)):
            try:
                async with self.client_factory(timeout=20.0, follow_redirects=True) as client:
                    resp = await client.get(self.api_url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                last_error = f"Сетевая ошибка при запросе к API Яндекс Маркета: {exc}"
                if attempt + 1 < self.retries:
                    await asyncio.sleep(self.backoff * (attempt + 1))
                    continue
                raise AffiliateAPIError(last_error) from exc

            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = f"API Яндекс Маркета вернул HTTP {resp.status_code}"
                if attempt + 1 < self.retries:
                    await asyncio.sleep(self.backoff * (attempt + 1))
                    continue
                raise AffiliateAPIError(f"{last_error} после {self.retries} попыток")

            if resp.status_code >= 400:
                snippet = resp.text.strip()[:400]
                raise AffiliateAPIError(f"API Яндекс Маркета вернул HTTP {resp.status_code}: {snippet}")

            try:
                return resp.json()
            except ValueError as exc:
                raise AffiliateAPIError(
                    f"Не удалось разобрать JSON-ответ API Яндекс Маркета: {resp.text[:300]}"
                ) from exc
        raise AffiliateAPIError(last_error)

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

        params["isUseDiscount"] = normalize_is_use_discount(self.is_use_discount)

        headers = {
            "Authorization": f"OAuth {self.token}",
            "Accept": "application/json",
        }

        payload = await self._get_payload(params, headers)
        result = parse_link_response(payload, fallback_erid=effective_erid)

        # Жёсткая защита комиссии уже на этапе генерации ссылки
        if not result.best_url:
            raise AffiliateAPIError("API Яндекс Маркета не вернул партнёрскую ссылку")
        if not has_partner_marker(result.best_url) and not result.erid:
            raise AffiliateAPIError("API вернул ссылку без партнёрского маркера (0% комиссии)")
        return result

    async def safe_create_link_full(self, url: str, erid: str = "") -> tuple[AffiliateResult | None, bool]:
        """Безопасный вызов Affiliate API с сохранением всех полей ответа (photo, price, discount, promise, stock)."""
        clean = (url or "").strip()
        if not clean or not self.is_configured:
            if not self.is_configured:
                logger.warning(
                    "YANDEX_API_TOKEN или YANDEX_CLID/YANDEX_PLACE_ID не заданы — оставляем исходную ссылку без падения"
                )
            return None, False
        try:
            res = await self.create_link(clean, erid=erid)
            return res, True
        except AffiliateAPIError as exc:
            logger.warning("Фолбэк партнёрской ссылки (API недоступен: %s) -> %s", exc, clean)
            return None, False

    async def safe_create_link(self, url: str, erid: str = "") -> tuple[str, str, bool]:
        """Безопасный фолбэк генерации реферальной ссылки: (url, erid, generated_via_api)."""
        clean = (url or "").strip()
        if not clean:
            return "", "", False

        parsed = urlparse(clean)
        path = (parsed.path or "").lower().rstrip("/")
        is_short_cc = path.startswith("/cc/") or (parsed.hostname or "").lower() in ("ya.cc", "yandex.cc")
        if is_short_cc and not self.is_configured:
            logger.info("Используем готовую /cc/-ссылку (API партнёрки не настроен): %s", clean)
            return clean, extract_erid_from_url(clean) or erid, False

        res, via_api = await self.safe_create_link_full(clean, erid=erid)
        if via_api and res is not None:
            return res.best_url, res.erid or erid, True
        return clean, extract_erid_from_url(clean) or erid, False
