"""Прямой ввод готовой реферальной /cc/-ссылки сообщением боту.

Резолвим редирект до карточки Яндекс Маркета, вытягиваем фото/название/цену/рейтинг,
но в пост подставляем ИСХОДНУЮ ссылку пользователя (без YANDEX_PLACE_ID/CLID и без затирания).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from config import Config
from monetization import has_partner_marker, is_yandex_market_url
from scraper import ScrapedProduct, scrape_product
from yandex_affiliate import extract_erid_from_url, normalize_market_url

logger = logging.getLogger("yanmarket_bot.partner_link")

ScrapeFn = Callable[..., Awaitable[Any]]
SearchFn = Callable[..., Awaitable[Any]]


@dataclass
class PartnerProduct:
    partner_url: str = ""
    resolved_url: str = ""
    title: str = ""
    price: str = ""
    photo_url: str = ""
    rating: str = ""
    reviews_count: int = 0
    description: str = ""
    erid: str = ""
    normalized_key: str = ""
    ok: bool = False
    reason: str = ""

    def as_fsm_data(self, note: str, config: Config) -> dict[str, Any]:
        """Данные для FSM: ссылка в посте = исходная /cc/-ссылка пользователя."""
        return {
            "original_url": self.resolved_url or self.partner_url,
            "normalized_key": self.normalized_key,
            "user_note": note,
            "title": self.title,
            "price": self.price,
            "description": self.description,
            "photo_ref": self.photo_url,
            "photo_url": self.photo_url,
            "rating": self.rating,
            "reviews_count": self.reviews_count,
            "promo_code": config.default_promo_code,
            "affiliate_url": self.partner_url,
            "affiliate_full_url": self.partner_url,
            "erid": self.erid,
            "price_check_status": "",
        }


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _product_id_from_url(url: str) -> str:
    match = re.search(r"/(\d{6,})(?:[/?#]|$)", url or "")
    return match.group(1) if match else ""


def _enrich_from_search(product: PartnerProduct, result: Any, product_id: str = "") -> PartnerProduct:
    items = list(_get(result, "items", []) or [])
    best = None
    for item in items:
        pid = str(_get(item, "product_id", "") or "")
        sku = str(_get(item, "sku_id", "") or "")
        if product_id and product_id in (pid, sku):
            best = item
            break
    if best is None:
        for item in items:
            title = str(_get(item, "title", "") or "")
            if product.title and title[:40] == product.title[:40]:
                best = item
                break
    if best is None:
        return product
    if not product.title:
        product.title = str(_get(best, "title", "") or "")
    if not product.price:
        price = _get(best, "price_rub")
        try:
            product.price = f"{float(price):,.0f} ₽".replace(",", " ") if price else ""
        except (TypeError, ValueError):
            pass
    if not product.photo_url:
        product.photo_url = str(_get(best, "image", "") or "")
    if not product.rating:
        rating = _get(best, "rating")
        product.rating = str(rating) if rating else ""
    if not product.reviews_count:
        count = _get(best, "rating_count")
        product.reviews_count = int(count) if isinstance(count, (int, float)) else 0
    return product


async def resolve_partner_link(
    url: str,
    config: Config,
    *,
    scrape_fn: ScrapeFn | None = None,
    search_fn: SearchFn | None = None,
    query_hint: str = "",
) -> PartnerProduct:
    """Возвращает данные товара ЯМ, сохранённую /cc/-ссылку и ключ дедупликации."""
    clean = (url or "").strip()
    result = PartnerProduct(partner_url=clean)
    if not (has_partner_marker(clean) and is_yandex_market_url(clean)):
        result.reason = "ссылка не похожа на партнёрскую /cc/-ссылку Яндекс Маркета"
        return result

    result.erid = extract_erid_from_url(clean) or config.yandex_default_erid
    scrape = scrape_fn or scrape_product
    try:
        scraped: ScrapedProduct = await asyncio.wait_for(
            scrape(clean), timeout=config.price_check_timeout
        )
    except Exception as exc:  # noqa: BLE001 — сеть/антибот не должны ронять ввод
        logger.warning("Не удалось резолвить /cc/-ссылку: %s", exc)
        result.reason = f"не удалось открыть ссылку: {str(exc)[:140]}"
        return result

    result.resolved_url = str(_get(scraped, "resolved_url", "") or "") or clean
    result.title = str(_get(scraped, "title", "") or "")
    result.price = str(_get(scraped, "price", "") or "")
    result.photo_url = str(_get(scraped, "photo_url", "") or "")
    result.rating = str(_get(scraped, "rating", "") or "")
    count = _get(scraped, "reviews_count", 0)
    result.reviews_count = int(count) if isinstance(count, (int, float)) else 0
    result.description = str(_get(scraped, "description", "") or "")
    result.normalized_key = normalize_market_url(result.resolved_url) or normalize_market_url(clean)

    if not (result.title and result.price) or not (result.rating and result.photo_url):
        if search_fn is None:
            try:
                from yandex_connector.server import yandex_search as _yandex_search
                search_fn = _yandex_search
            except ImportError:
                search_fn = None
        # Карточка часто закрыта капчей с датацентрового IP: данные берём из рабочего
        # поиска Яндекс Маркета, матча оффер по product_id из резолвленного редиректа.
        query = (query_hint or result.title or "").strip()[:80]
        if search_fn is not None and len(query) >= 2:
            try:
                raw = await asyncio.wait_for(
                    search_fn(query, limit=config.compare_per_source_limit),
                    timeout=config.price_check_timeout,
                )
                _enrich_from_search(result, raw, _product_id_from_url(result.resolved_url))
            except Exception as exc:  # noqa: BLE001
                logger.warning("yandex_search для обогащения /cc/-карточки не прошёл: %s", exc)

    result.ok = bool(result.title and result.price)
    if not result.ok:
        result.reason = str(_get(scraped, "error", "") or "") or "карточка не отдала название и цену"
    return result
