"""Прямой ввод готовой реферальной /cc/-ссылки сообщением боту.

Резолвим редирект до карточки Яндекс Маркета, вытягиваем фото/название/цену/рейтинг,
но в пост подставляем ИСХОДНУЮ ссылку пользователя (без YANDEX_PLACE_ID/CLID и без затирания).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlparse

from config import Config
from monetization import has_partner_marker, is_yandex_market_url
from scraper import ScrapedProduct, is_stub_title, scrape_product
from yandex_affiliate import extract_erid_from_url, normalize_market_url

logger = logging.getLogger("yanmarket_bot.partner_link")

ScrapeFn = Callable[..., Awaitable[Any]]
SearchFn = Callable[..., Awaitable[Any]]


@dataclass
class PartnerProduct:
    partner_url: str = ""
    resolved_url: str = ""
    title: str = ""
    brand: str = ""
    price: str = ""
    old_price: str = ""
    photo_url: str = ""
    images: list[str] = field(default_factory=list)
    rating: str = ""
    reviews_count: int = 0
    bought_text: str = ""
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
            "brand": self.brand,
            "price": self.price,
            "old_price": self.old_price,
            "description": self.description,
            "photo_ref": self.photo_url,
            "photo_url": self.photo_url,
            "images": self.images or ([self.photo_url] if self.photo_url else []),
            "rating": self.rating,
            "reviews_count": self.reviews_count,
            "bought_text": self.bought_text,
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


_TRANSLIT_MULTI = (
    ("shch", "щ"), ("sch", "щ"), ("yo", "ё"), ("zh", "ж"),
    ("ts", "ц"), ("ch", "ч"), ("sh", "ш"), ("yu", "ю"),
    ("ya", "я"), ("kh", "х"), ("ey", "ей"), ("iy", "ий"),
    ("yy", "ый"),
)
_TRANSLIT_SINGLE = str.maketrans({
    "a": "а", "b": "б", "v": "в", "g": "г", "d": "д", "e": "е",
    "z": "з", "i": "и", "j": "й", "y": "ы", "k": "к", "l": "л",
    "m": "м", "n": "н", "o": "о", "p": "п", "r": "р", "s": "с",
    "t": "т", "u": "у", "f": "ф", "h": "х", "c": "к", "w": "в",
    "q": "к", "x": "кс",
})


def _translit_slug_word(word: str) -> str:
    if not re.fullmatch(r"[a-z]+", word):
        return word
    res = word
    for lat, cyr in _TRANSLIT_MULTI:
        res = res.replace(lat, cyr)
    return res.translate(_TRANSLIT_SINGLE)


def extract_slug_query(url: str) -> str:
    """Извлекает читаемый поисковый запрос из slug URL Яндекс Маркета.

    Пример: .../product--nabor-5-pertsev/123456 -> "набор 5 перцев".
    """
    if not url:
        return ""
    try:
        path = unquote(urlparse(url.strip()).path or "")
    except Exception:
        return ""

    match = re.search(r"/product--([^/]+)", path, re.IGNORECASE)
    if not match:
        match = re.search(r"/card/([^/]+)", path, re.IGNORECASE)
    if not match:
        return ""

    slug = match.group(1).strip()
    if not slug or slug.isdigit():
        return ""
    tokens = [t for t in re.split(r"[-_]+", slug.lower()) if t]
    if not tokens:
        return ""
    # Короткие латинские слова, если это не очевидные бренды/аббревиатуры, транслитерируем
    converted = [_translit_slug_word(tok) if len(tok) > 1 else tok for tok in tokens]
    query = re.sub(r"\s+", " ", " ".join(converted)).strip()
    if is_stub_title(query):
        return ""
    return query[:80]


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
    if best is None and items:
        best = items[0]
    if best is None:
        return product
    item_title = str(_get(best, "title", "") or "").strip()
    if (not product.title or is_stub_title(product.title)) and item_title and not is_stub_title(item_title):
        product.title = item_title
    if not product.brand:
        product.brand = str(_get(best, "brand", "") or _get(best, "vendor", "") or "").strip()
    if not product.price:
        price = _get(best, "price_rub")
        try:
            product.price = f"{float(price):,.0f} ₽".replace(",", " ") if price else ""
        except (TypeError, ValueError):
            pass
    if not product.old_price:
        old_p = _get(best, "price_old_rub")
        try:
            product.old_price = f"{float(old_p):,.0f} ₽".replace(",", " ") if old_p else ""
        except (TypeError, ValueError):
            pass
    if not product.photo_url:
        product.photo_url = str(_get(best, "image", "") or _get(best, "image_url", "") or "")
    extra_imgs = _get(best, "images")
    if isinstance(extra_imgs, list) and not product.images:
        product.images = [str(u) for u in extra_imgs if u][:2]
    if product.photo_url and not product.images:
        product.images = [product.photo_url]
    if not product.rating:
        rating = _get(best, "rating")
        product.rating = str(rating) if rating else ""
    if not product.reviews_count:
        count = _get(best, "rating_count")
        product.reviews_count = int(count) if isinstance(count, (int, float)) else 0
    if not product.bought_text:
        product.bought_text = str(_get(best, "bought_text", "") or "").strip()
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
    raw_title = str(_get(scraped, "title", "") or "").strip()
    result.title = "" if is_stub_title(raw_title) else raw_title
    result.price = str(_get(scraped, "price", "") or "")
    result.photo_url = str(_get(scraped, "photo_url", "") or "")
    if result.photo_url:
        result.images = [result.photo_url]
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
        # Никогда не отправляем "Яндекс Маркет" (stub title) в поиск:
        # приоритет: подсказка пользователя -> не-stub заголовок -> slug из URL.
        clean_hint = "" if is_stub_title(query_hint) else query_hint.strip()
        slug_query = extract_slug_query(result.resolved_url) or extract_slug_query(clean)
        query = (clean_hint or result.title or slug_query or "").strip()[:80]
        if is_stub_title(query):
            query = ""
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
