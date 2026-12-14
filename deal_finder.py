"""Автопоиск ходовых скидок на базе ru-marketplace-mcp (read-only) и сравнение с WB/Ozon.

Конвейер минимизирует трафик OUTBOUND_PROXY:
1. За один цикл берётся ограниченное число поисковых запросов (DEAL_QUERIES_PER_RUN).
2. Кандидаты из yandex_search сначала фильтруются локально (рейтинг, отзывы, скидка, цена)
   и проверяются в SQLite-дедупликации (seen_products за DEDUP_DAYS дней).
3. Только прошедшие отбор кандидаты уходят в сравнение с Wildberries и Ozon
   (с graceful fallback при недоступности Ozon) и опционально в compare_price_history.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from config import Config
from db import Database
from market_research import _as_float, _get, best_offer
from scraper import is_stub_title
from yandex_affiliate import normalize_market_url

logger = logging.getLogger("yanmarket_bot.deal_finder")

SearchFn = Callable[..., Awaitable[Any]]
CompareFn = Callable[..., Awaitable[Any]]
HistoryFn = Callable[..., Awaitable[Any]]


@dataclass
class DealCandidate:
    product_id: str = ""
    normalized_key: str = ""
    title: str = ""
    brand: str = ""
    url: str = ""
    price: float = 0.0
    old_price: float | None = None
    discount_pct: float = 0.0
    rating: float = 0.0
    reviews_count: int = 0
    bought_text: str = ""
    images: list[str] = field(default_factory=list)
    wb_price: float | None = None
    ozon_price: float | None = None
    price_history_ok: bool = True
    price_history_note: str = ""
    category: str = ""
    query: str = ""

    def as_post_info(self, promo_code: str = "") -> dict[str, Any]:
        return {
            "title": self.title,
            "brand": self.brand,
            "price": int(round(self.price)),
            "old_price": int(round(self.old_price)) if self.old_price else None,
            "wb_price": int(round(self.wb_price)) if self.wb_price else None,
            "ozon_price": int(round(self.ozon_price)) if self.ozon_price else None,
            "rating": self.rating,
            "reviews_count": self.reviews_count,
            "bought_text": self.bought_text,
            "promo_code": promo_code,
            "photo_url": self.images[0] if self.images else "",
            "images": list(self.images[:2]),
            "verified_discount_pct": round(self.discount_pct, 1),
            "original_url": self.url,
            "normalized_key": self.normalized_key,
        }


def load_categories(path: str = "config/categories.json") -> list[tuple[str, str]]:
    """Возвращает список пар (категория, поисковый запрос) из JSON-конфига."""
    cfg_path = Path(path)
    if not cfg_path.is_file():
        return [("Популярное", "беспроводные наушники")]
    try:
        payload = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Не удалось прочитать %s: %s", path, exc)
        return [("Популярное", "беспроводные наушники")]

    pairs: list[tuple[str, str]] = []
    for entry in payload.get("categories", []):
        cat_name = str(entry.get("name") or "Подборка").strip()
        for q in entry.get("queries", []):
            query = str(q or "").strip()
            if len(query) >= 2:
                pairs.append((cat_name, query))
    return pairs or [("Популярное", "беспроводные наушники")]


def _extract_images(item: Any) -> list[str]:
    urls: list[str] = []
    raw_images = _get(item, "images")
    if isinstance(raw_images, list):
        for img in raw_images:
            u = str(img or "").strip()
            if u.startswith("//"):
                u = f"https:{u}"
            if u.startswith(("http://", "https://")) and u not in urls:
                urls.append(u)
    for key in ("image", "image_url", "photo", "photo_url"):
        u = str(_get(item, key, "") or "").strip()
        if u.startswith("//"):
            u = f"https:{u}"
        if u.startswith(("http://", "https://")) and u not in urls:
            urls.append(u)
    return urls[:2]


def _extract_bought_text(item: Any) -> str:
    direct = str(_get(item, "bought_text") or _get(item, "orders_text") or "").strip()
    if direct and direct.lower() != "none":
        return direct
    orders = _get(item, "orders_count") or _get(item, "bought_count")
    try:
        num = int(float(orders))
        if num > 0:
            return f"Купили {num:,}+ раз".replace(",", " ")
    except (TypeError, ValueError):
        pass
    return ""


def _parse_item_to_candidate(item: Any, *, category: str = "", query: str = "") -> DealCandidate | None:
    title = str(_get(item, "title", "") or "").strip()
    if not title or is_stub_title(title):
        return None
    if _get(item, "in_stock") is False:
        return None

    price = _as_float(_get(item, "price_rub"))
    if not price:
        return None

    old_price = _as_float(_get(item, "price_old_rub")) or _as_float(_get(item, "old_price_rub"))
    raw_discount = _as_float(_get(item, "discount_pct")) or _as_float(_get(item, "discount"))
    discount_pct = 0.0
    if old_price and old_price > price:
        discount_pct = round((old_price - price) / old_price * 100.0, 1)
    elif raw_discount:
        discount_pct = round(raw_discount, 1)
        if not old_price and 0 < discount_pct < 95:
            old_price = round(price / (1.0 - discount_pct / 100.0))

    rating = _as_float(_get(item, "rating")) or 0.0
    raw_reviews = _get(item, "rating_count")
    if raw_reviews is None:
        raw_reviews = _get(item, "reviews_count")
    try:
        reviews_count = int(float(raw_reviews or 0))
    except (TypeError, ValueError):
        reviews_count = 0

    url = str(_get(item, "url", "") or "").strip()
    product_id = str(_get(item, "product_id", "") or _get(item, "sku_id", "") or "").strip()
    norm_key = normalize_market_url(url) if url else ""
    if not norm_key and product_id:
        norm_key = f"ym:item:{product_id}"
    if not norm_key:
        norm_key = f"ym:title:{title.lower()[:64]}"

    brand = str(_get(item, "brand") or _get(item, "vendor") or "").strip()

    return DealCandidate(
        product_id=product_id,
        normalized_key=norm_key,
        title=title,
        brand=brand,
        url=url,
        price=price,
        old_price=old_price if old_price and old_price > price else None,
        discount_pct=discount_pct,
        rating=rating,
        reviews_count=reviews_count,
        bought_text=_extract_bought_text(item),
        images=_extract_images(item),
        category=category,
        query=query,
    )


def filter_candidate(candidate: DealCandidate, config: Config) -> tuple[bool, str]:
    """Фильтр качества и реальности скидки без лишнего расхода трафика."""
    if candidate.price < config.deal_min_price or candidate.price > config.deal_max_price:
        return False, f"цена {candidate.price:.0f} ₽ вне диапазона {config.deal_min_price}–{config.deal_max_price}"
    if candidate.rating < config.min_rating:
        return False, f"рейтинг {candidate.rating:.1f} < {config.min_rating}"
    if candidate.reviews_count < config.min_reviews:
        return False, f"отзывов {candidate.reviews_count} < {config.min_reviews}"
    if candidate.discount_pct < config.min_discount_pct:
        return False, f"скидка {candidate.discount_pct:.1f}% < {config.min_discount_pct:.0f}%"
    if not candidate.price_history_ok:
        return False, candidate.price_history_note or "фейковая скидка по истории цен"
    return True, "ok"


def _evaluate_price_history(history_payload: Any, current_price: float) -> tuple[bool, str]:
    """Отсекает фейковые скидки: если текущая цена не ниже медианы/средней истории цен."""
    if not history_payload:
        return True, ""

    is_fake = _get(history_payload, "is_fake_discount")
    if is_fake is True:
        return False, "история цен: скидка признана искусственной"

    avg_price = (
        _as_float(_get(history_payload, "avg_price_rub"))
        or _as_float(_get(history_payload, "median_price_rub"))
        or _as_float(_get(history_payload, "average_price"))
    )
    if avg_price and current_price > avg_price * 1.03:
        return False, f"цена {current_price:.0f} ₽ выше средней по истории ({avg_price:.0f} ₽)"

    points = _get(history_payload, "points") or _get(history_payload, "history") or []
    prices = [_as_float(_get(p, "price_rub") or _get(p, "price")) for p in points]
    valid = [p for p in prices if p]
    if len(valid) >= 3:
        min_hist = min(valid)
        avg_hist = sum(valid) / len(valid)
        # Если товар почти всегда стоил дешевле или столько же, скидка накручена
        if current_price > avg_hist * 1.05 and current_price > min_hist * 1.15:
            return False, f"текущая цена {current_price:.0f} ₽ выше истории ({avg_hist:.0f} ₽)"
    return True, ""


async def search_yandex_deals(
    query: str,
    config: Config,
    *,
    category: str = "",
    search_fn: SearchFn | None = None,
) -> list[DealCandidate]:
    """Вызывает yandex_search из ru-marketplace-mcp (in-process, read-only)."""
    if search_fn is None:
        try:
            from yandex_connector.server import yandex_search as _yandex_search
        except ImportError as exc:
            logger.warning("yandex_connector недоступен: %s", exc)
            return []
        search_fn = _yandex_search

    try:
        raw = await asyncio.wait_for(
            search_fn(query, limit=max(5, config.compare_per_source_limit)),
            timeout=config.price_check_timeout,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("yandex_search(%s) ошибка: %s", query, exc)
        return []

    candidates: list[DealCandidate] = []
    for item in list(_get(raw, "items", []) or []):
        cand = _parse_item_to_candidate(item, category=category, query=query)
        if cand is not None:
            candidates.append(cand)
    return candidates


async def enrich_with_competitors(
    candidate: DealCandidate,
    config: Config,
    *,
    compare_fn: CompareFn | None = None,
    history_fn: HistoryFn | None = None,
) -> DealCandidate:
    """Сверяет цену с WB (и Ozon с graceful fallback) и историей цен (если доступна)."""
    if compare_fn is None:
        try:
            from compare_connector.server import compare_prices as _compare_prices
            compare_fn = _compare_prices
        except ImportError:
            compare_fn = None

    if compare_fn is not None:
        try:
            raw_cmp = await asyncio.wait_for(
                compare_fn(
                    query=candidate.title[:80],
                    sources=["wildberries", "ozon"],
                    per_source_limit=min(3, config.compare_per_source_limit),
                    in_stock_only=True,
                ),
                timeout=config.price_check_timeout,
            )
            offers = list(_get(raw_cmp, "offers", []) or [])
            wb = best_offer(offers, "wildberries")
            ozon = best_offer(offers, "ozon")
            wb_p = _as_float(_get(wb, "price_rub")) if wb else None
            ozon_p = _as_float(_get(ozon, "price_rub")) if ozon else None
            if wb_p and wb_p > candidate.price:
                candidate.wb_price = wb_p
            if ozon_p and ozon_p > candidate.price:
                candidate.ozon_price = ozon_p
        except Exception as exc:  # noqa: BLE001 — graceful fallback при блокировке Ozon/WB
            logger.info("Сравнение WB/Ozon для '%s' пропущено (graceful fallback): %s", candidate.title[:40], exc)

    # Проверка истории цен (опционально, если инструмент доступен в установленном MCP)
    if history_fn is None:
        try:
            from compare_connector import server as cmp_srv
            history_fn = getattr(cmp_srv, "compare_price_history", None)
        except ImportError:
            history_fn = None

    if history_fn is not None and (candidate.product_id or candidate.url):
        try:
            hist = await asyncio.wait_for(
                history_fn(
                    source="yandex_market",
                    product_id_or_url=candidate.product_id or candidate.url,
                ),
                timeout=config.price_check_timeout,
            )
            ok_hist, note = _evaluate_price_history(hist, candidate.price)
            candidate.price_history_ok = ok_hist
            candidate.price_history_note = note
        except Exception as exc:  # noqa: BLE001
            logger.debug("compare_price_history пропущен для %s: %s", candidate.product_id, exc)

    return candidate


async def find_best_deals(
    config: Config,
    db: Database,
    *,
    limit: int = 3,
    queries: list[str] | None = None,
    search_fn: SearchFn | None = None,
    compare_fn: CompareFn | None = None,
    history_fn: HistoryFn | None = None,
) -> list[DealCandidate]:
    """Подбирает 1–N лучших ходовых скидок с минимальным числом сетевых запросов."""
    if queries is not None:
        pairs = [("Ручной поиск", q.strip()) for q in queries if q and q.strip()]
    else:
        all_pairs = load_categories(config.categories_path)
        sample_size = min(len(all_pairs), max(1, config.deal_queries_per_run))
        pairs = random.sample(all_pairs, sample_size) if len(all_pairs) > sample_size else all_pairs

    seen_in_run: set[str] = set()
    pre_filtered: list[DealCandidate] = []

    for cat_name, query in pairs:
        items = await search_yandex_deals(query, config, category=cat_name, search_fn=search_fn)
        for cand in items:
            if cand.normalized_key in seen_in_run:
                continue
            if db.is_product_seen(cand.normalized_key, days=config.dedup_days):
                continue
            ok, _ = filter_candidate(cand, config)
            if not ok:
                continue
            seen_in_run.add(cand.normalized_key)
            pre_filtered.append(cand)

    # Сортируем по размеру скидки и рейтингу до походов в WB/Ozon, чтобы экономить прокси-трафик
    pre_filtered.sort(key=lambda c: (c.discount_pct, c.rating, c.reviews_count), reverse=True)
    top_to_verify = pre_filtered[: max(limit * 2, limit)]

    verified: list[DealCandidate] = []
    for cand in top_to_verify:
        enriched = await enrich_with_competitors(
            cand, config, compare_fn=compare_fn, history_fn=history_fn
        )
        ok, _ = filter_candidate(enriched, config)
        if ok:
            verified.append(enriched)
        if len(verified) >= limit:
            break

    return verified[:limit]
