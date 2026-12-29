"""Реальный поиск выгодных товаров через ru-marketplace-mcp (compare_prices / compare_verify_offer).

Интеграция in-process: коннектор установлен в образ (ru-marketplace-mcp==3.0.1),
вызовы идут поверх уже установленного httpx, отдельный MCP-сервер/контейнер не нужен.
MARKETPLACE_SOURCES ограничивает источники: wildberries,ozon,yandex_market,compare.

Жёсткое правило: частичное сравнение (complete=false или заблокированный источник)
НЕ считается выгодой и не пропускает товар в публикацию/очередь.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from config import Config

logger = logging.getLogger("yanmarket_bot.research")

PRICE_SOURCES: tuple[str, ...] = ("wildberries", "ozon", "yandex_market")
PRICE_CHECK_VERIFIED = "verified"
PRICE_CHECK_BLOCKED = "blocked_no_price_check"

PRICE_SOURCE_OK = "ok"
PRICE_SOURCE_FAILED = "source_failed"
PRICE_SOURCE_NO_OFFERS = "no_offers"
PRICE_SOURCE_NO_DISCOUNT = "no_discount"

CompareFn = Callable[..., Awaitable[Any]]
VerifyFn = Callable[..., Awaitable[Any]]


@dataclass
class PriceCheck:
    query: str
    complete: bool = False
    sources_ok: list[str] = field(default_factory=list)
    outcomes: dict[str, str] = field(default_factory=dict)
    source_status: str = PRICE_SOURCE_OK
    ym_price: float | None = None
    wb_price: float | None = None
    ozon_price: float | None = None
    discount_pct: float = 0.0
    old_price: float | None = None
    title: str = ""
    rating: float | None = None
    rating_count: int | None = None
    image_url: str = ""
    url: str = ""
    product_id: str = ""
    variant_id: str = ""
    promo_code: str = ""
    erid: str = ""
    verified_offer: bool = False
    ok: bool = False
    reason: str = ""

    @property
    def best_competitor_price(self) -> float | None:
        prices = [p for p in (self.wb_price, self.ozon_price) if p and p > 0]
        return min(prices) if prices else None

    def as_post_fields(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "price": _fmt_price(self.ym_price),
            "wb_price": _fmt_price(self.wb_price),
            "ozon_price": _fmt_price(self.ozon_price),
            "verified_discount_pct": round(self.discount_pct, 1),
            "rating": self.rating or "",
            "reviews_count": self.rating_count or 0,
            "promo_code": self.promo_code,
            "photo_url": self.image_url,
            "price_check_status": PRICE_CHECK_VERIFIED if self.ok else PRICE_CHECK_BLOCKED,
            "blocked_reason": "" if self.ok else self.reason,
            "original_url": self.url,
        }


def _fmt_price(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:,.0f} ₽".replace(",", " ")


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_float(value: Any) -> float | None:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def best_offer(offers: list[Any], source: str) -> Any | None:
    """Самый дешёвый сопоставимый оффер площадки (только обычная цена, без Wallet/Карты/Пэй)."""
    candidates = []
    for offer in offers or []:
        if str(_get(offer, "source", "")).lower() != source:
            continue
        price = _as_float(_get(offer, "price_rub"))
        kind = str(_get(offer, "price_kind") or "regular").lower()
        if price is None or kind not in ("regular", "", "none"):
            continue
        if str(_get(offer, "currency", "rub")).lower() != "rub":
            continue
        if _get(offer, "in_stock") is False:
            continue
        candidates.append((price, offer))
    if not candidates:
        return None
    return min(candidates, key=lambda pair: pair[0])[1]


def classify_compare_response(result: Any) -> tuple[str, list[str], list[str]]:
    """Классифицирует ответ compare_prices: отказ источника vs отсутствие офферов vs успех.

    Возвращает (status, ok_sources, failed_sources).
    """
    offers = list(_get(result, "offers", []) or [])
    raw_outcomes = list(_get(result, "source_outcomes", []) or [])
    ok_sources = [str(s) for s in (_get(result, "sources_ok", []) or [])]
    if not ok_sources and raw_outcomes:
        ok_sources = [
            str(_get(o, "source", ""))
            for o in raw_outcomes
            if str(_get(o, "status", "")).lower() == "ok" and _get(o, "source")
        ]
    failed_sources = [
        str(_get(o, "source", ""))
        for o in raw_outcomes
        if str(_get(o, "status", "")).lower() not in ("ok", "") and _get(o, "source")
    ]
    complete = bool(_get(result, "complete", False))

    if not ok_sources and (failed_sources or (not complete and not offers)):
        return PRICE_SOURCE_FAILED, ok_sources, failed_sources
    if ok_sources and not offers:
        return PRICE_SOURCE_NO_OFFERS, ok_sources, failed_sources
    if failed_sources and not offers:
        return PRICE_SOURCE_FAILED, ok_sources, failed_sources
    return PRICE_SOURCE_OK, ok_sources, failed_sources


def parse_comparison(result: Any, query: str) -> PriceCheck:
    """Разбирает CompareResponse (pydantic-модель или dict) без выдумывания данных."""
    offers = list(_get(result, "offers", []) or [])
    outcomes = {str(_get(o, "source", "")): str(_get(o, "status", "")) for o in (_get(result, "source_outcomes", []) or [])}
    source_status, ok_sources, _ = classify_compare_response(result)
    check = PriceCheck(
        query=query,
        complete=bool(_get(result, "complete", False)),
        sources_ok=ok_sources,
        outcomes=outcomes,
        source_status=source_status,
    )
    ym = best_offer(offers, "yandex_market")
    wb = best_offer(offers, "wildberries")
    ozon = best_offer(offers, "ozon")
    check.ym_price = _as_float(_get(ym, "price_rub")) if ym else None
    check.wb_price = _as_float(_get(wb, "price_rub")) if wb else None
    check.ozon_price = _as_float(_get(ozon, "price_rub")) if ozon else None
    if ym:
        check.title = str(_get(ym, "title", "") or "")
        check.rating = _as_float(_get(ym, "rating"))
        count = _get(ym, "rating_count")
        check.rating_count = int(count) if isinstance(count, (int, float)) else None
        check.image_url = str(_get(ym, "image_url", "") or "")
        check.url = str(_get(ym, "url", "") or "")
        check.product_id = str(_get(ym, "product_id", "") or "")
        check.variant_id = str(_get(ym, "variant_id", "") or "")
        conditional = _as_float(_get(ym, "price_with_subscription_rub"))
        check.old_price = conditional if conditional and check.ym_price and conditional > check.ym_price else None
    competitor = check.best_competitor_price
    if check.ym_price and competitor:
        check.discount_pct = round((competitor - check.ym_price) / competitor * 100, 1)
    return check


def evaluate(check: PriceCheck, config: Config) -> tuple[bool, str]:
    """Решение «публиковать ли»: полное сравнение, выгода, рейтинг и отзывы."""
    missing = [s for s in PRICE_SOURCES if check.outcomes.get(s) not in ("ok", "") or s not in check.sources_ok]
    if check.source_status == PRICE_SOURCE_FAILED:
        failed = ", ".join(missing) or "все источники"
        result = False, f"отказ источника цен ({failed}): сбой парсера (offers=0, ok_sources=0)"
    elif check.source_status == PRICE_SOURCE_NO_OFFERS:
        result = False, "нет предложений и скидок по запросу (источники ответили ok)"
    elif not check.complete or missing:
        failed = ", ".join(missing) or "часть площадок"
        result = False, f"сравнение цен неполное: нет ответа от {failed} (данные частичные, выгода не доказана)"
    elif check.ym_price is None or check.wb_price is None or check.ozon_price is None:
        result = False, "нет обычной цены по одной из площадок (ЯМ/WB/Ozon)"
    elif check.discount_pct < config.min_real_discount_pct:
        check.source_status = PRICE_SOURCE_NO_DISCOUNT
        result = False, f"выгода {check.discount_pct:.1f}% меньше порога {config.min_real_discount_pct:.0f}%"
    elif check.rating is None or check.rating < config.min_rating:
        result = False, "нет рейтинга или он ниже MIN_RATING"
    elif check.rating_count is None or check.rating_count < config.min_reviews:
        result = False, "мало отзывов/оценок (MIN_REVIEWS)"
    else:
        result = True, "ok"
    check.ok, check.reason = result
    return result


def evaluate_price_gate(post: dict[str, Any], config: Config) -> tuple[bool, str]:
    """Проверка сохранённой в БД верификации цены перед публикацией/постановкой в очередь."""
    if not config.require_price_check:
        return True, ""
    if str(post.get("price_check_status") or "") != PRICE_CHECK_VERIFIED:
        return False, "цена не проверена через compare_prices (REQUIRE_PRICE_CHECK=true)"
    try:
        discount = float(post.get("verified_discount_pct") or 0)
    except (TypeError, ValueError):
        discount = 0.0
    if discount < config.min_real_discount_pct:
        return False, f"подтверждённая выгода {discount:.1f}% ниже порога {config.min_real_discount_pct:.0f}%"
    try:
        rating = float(post.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0.0
    if rating < config.min_rating:
        return False, "рейтинг ниже MIN_RATING"
    try:
        reviews = int(post.get("reviews_count") or 0)
    except (TypeError, ValueError):
        reviews = 0
    if reviews < config.min_reviews:
        return False, "отзывов меньше MIN_REVIEWS"
    return True, ""


def _wb_outcome(raw: Any) -> Any:
    return next(
        (outcome for outcome in (_get(raw, "source_outcomes", []) or [])
         if _get(outcome, "source") == "wildberries"),
        None,
    )


def _wb_retryable(outcome: Any) -> bool:
    code = _get(outcome, "error_code")
    return (
        code in ("rate_limited", "timeout")
        or _get(outcome, "status") == "timeout"
        or (_get(outcome, "status") in ("blocked", "error")
            and "429" in str(_get(outcome, "detail", "")))
    )


def _merge_wb_result(initial: Any, wb_result: Any, sources: list[str]) -> dict:
    offers = [offer for offer in (_get(initial, "offers", []) or [])
              if _get(offer, "source") != "wildberries"]
    other_outcomes = [item for item in (_get(initial, "source_outcomes", []) or [])
                      if _get(item, "source") != "wildberries"]
    wb = _wb_outcome(wb_result)
    if wb is not None and _get(wb, "status") == "ok":
        offers.extend(offer for offer in (_get(wb_result, "offers", []) or [])
                      if _get(offer, "source") == "wildberries")
    outcomes = other_outcomes + ([wb] if wb is not None else [])
    _, good_sources, bad_sources = classify_compare_response(initial)
    good_sources = set(good_sources) - set(bad_sources) - {"wildberries"}
    if wb is not None and _get(wb, "status") == "ok":
        good_sources.add("wildberries")
    return {
        "offers": offers,
        "source_outcomes": outcomes,
        "sources_ok": sorted(good_sources),
        "complete": good_sources == set(sources),
    }


async def compare_with_wb_retry(
    compare_fn: CompareFn, *, query: str, sources: list[str], per_source_limit: int, timeout: float,
) -> Any:
    """Повторяет только WB. При исчерпании бюджета сохраняет частичное сравнение."""
    async def fetch(selected: list[str], limit: float) -> Any:
        try:
            return await asyncio.wait_for(
                compare_fn(query=query, sources=selected, per_source_limit=per_source_limit, in_stock_only=True),
                timeout=limit,
            )
        except (TimeoutError, httpx.TimeoutException):
            status, code, wait = "timeout", "timeout", None
        except httpx.HTTPStatusError as exc:
            if selected != ["wildberries"] or exc.response.status_code != 429:
                raise
            status, code = "blocked", "rate_limited"
            header = exc.response.headers.get("Retry-After", "").strip()
            wait = float(header) if header.isascii() and header.isdigit() else (math.inf if header else None)
        return {
            "complete": False,
            "source_outcomes": [
                {"source": name, "status": status, "error_code": code, "retry_after_s": wait}
                for name in selected
            ],
        }

    initial = await fetch(sources, timeout)
    wb_result = initial
    wb = _wb_outcome(initial)
    if not _wb_retryable(wb):
        return initial
    logger.warning("Wildberries: %s при сравнении %r", _get(wb, "error_code") or _get(wb, "status"), query)
    deadline = asyncio.get_running_loop().time() + min(timeout, 15.0)
    for exponent in range(2):
        advised = _get(wb, "retry_after_s")
        delay = max(0.5 * 2**exponent, advised if isinstance(advised, (int, float)) else 0)
        remaining = deadline - asyncio.get_running_loop().time()
        if delay >= remaining:
            break
        await asyncio.sleep(delay)
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            wb_result = await fetch(["wildberries"], remaining / (2 - exponent))
        except Exception as exc:
            logger.warning("Wildberries: повтор сравнения %r прерван (%s)", query, type(exc).__name__)
            break
        wb = _wb_outcome(wb_result)
        if not _wb_retryable(wb):
            break

    if _get(wb, "status") != "ok":
        logger.warning("Wildberries: цена для %r недоступна; сравнение неполное", query)
    # Ответ без outcome при повторе не должен затирать диагностику первой ошибки.
    return _merge_wb_result(initial, wb_result if wb is not None else initial, sources)


async def compare_candidate(
    query: str,
    config: Config,
    *,
    compare_fn: CompareFn | None = None,
    verify_fn: VerifyFn | None = None,
) -> PriceCheck:
    """Реальный вызов compare_prices + (опционально) compare_verify_offer."""
    if compare_fn is None:
        try:
            from compare_connector.server import compare_prices as _compare_prices
            from compare_connector.server import compare_verify_offer as _compare_verify_offer
        except ImportError as exc:
            return PriceCheck(query=query, reason=f"ru-marketplace-mcp не установлен: {exc}")
        compare_fn = _compare_prices
        if verify_fn is None:
            verify_fn = _compare_verify_offer

    try:
        raw = await compare_with_wb_retry(
            compare_fn, query=query, sources=list(PRICE_SOURCES),
            per_source_limit=config.compare_per_source_limit, timeout=config.price_check_timeout,
        )
    except Exception as exc:  # noqa: BLE001 — сетевой/transport_down не должен ронять воронку
        logger.warning("compare_prices(%s) отказ источника цен: %s", query, exc)
        return PriceCheck(
            query=query,
            source_status=PRICE_SOURCE_FAILED,
            reason=f"отказ источника цен (ошибка compare_prices): {str(exc)[:180]}",
        )

    check = parse_comparison(raw, query)
    if check.source_status == PRICE_SOURCE_FAILED:
        logger.warning(
            "compare_prices(%s): отказ источника цен (ok_sources=%s, outcomes=%s)",
            query, len(check.sources_ok), check.outcomes,
        )
    if check.ym_price and check.product_id and verify_fn is not None:
        try:
            verified = await asyncio.wait_for(
                verify_fn(
                    source="yandex_market",
                    product_id_or_url=check.product_id,
                    expected_price_rub=check.ym_price,
                    expected_variant_id=check.variant_id or None,
                ),
                timeout=config.price_check_timeout,
            )
            check.verified_offer = bool(verified)
            record = verified.get("record") if isinstance(verified, dict) else None
            live = _as_float(_get(record, "price_rub")) if record else None
            if live and abs(live - check.ym_price) / check.ym_price < 0.1:
                check.ym_price = live
                competitor = check.best_competitor_price
                if competitor:
                    check.discount_pct = round((competitor - live) / competitor * 100, 1)
        except Exception as exc:  # noqa: BLE001 — верификация не обязательна, но помечаем её отсутствие
            logger.warning("compare_verify_offer(%s) не прошёл: %s", check.product_id, exc)
            check.verified_offer = False

    check.promo_code = config.default_promo_code
    check.erid = config.yandex_default_erid
    check.ok, check.reason = evaluate(check, config)
    return check


async def find_deals(
    queries: list[str],
    config: Config,
    *,
    compare_fn: CompareFn | None = None,
    verify_fn: VerifyFn | None = None,
) -> list[PriceCheck]:
    """Проверяет несколько запросов и возвращает только прошедшие порог выгоды."""
    checks: list[PriceCheck] = []
    for query in queries:
        if not query or len(query.strip()) < 2:
            continue
        checks.append(await compare_candidate(query.strip(), config, compare_fn=compare_fn, verify_fn=verify_fn))
    return [c for c in checks if c.ok]


def _ym_check_from_search(result: Any, query: str, config: Config) -> PriceCheck:
    """Собирает карточку ЯМ из прямого yandex_search (фолбэк при сбое compare_prices)."""
    items = list(_get(result, "items", []) or [])
    candidates = []
    for item in items:
        price = _as_float(_get(item, "price_rub"))
        title = str(_get(item, "title", "") or "").strip()
        if price and title:
            candidates.append((price, item))
    check = PriceCheck(
        query=query,
        complete=False,
        sources_ok=["yandex_market"],
        outcomes={"wildberries": "blocked", "ozon": "blocked", "yandex_market": "ok"},
    )
    check.promo_code = config.default_promo_code
    check.erid = config.yandex_default_erid
    if not candidates:
        check.reason = "Яндекс Маркет не вернул товары с ценой и названием"
        return check
    price, item = min(candidates, key=lambda pair: pair[0])
    check.ym_price = price
    check.title = str(_get(item, "title", "") or "")
    check.rating = _as_float(_get(item, "rating"))
    count = _get(item, "rating_count")
    check.rating_count = int(count) if isinstance(count, (int, float)) else None
    check.image_url = str(_get(item, "image", "") or "")
    check.url = str(_get(item, "url", "") or "")
    check.product_id = str(_get(item, "product_id", "") or "")
    check.variant_id = str(_get(item, "sku_id", "") or "")
    old = _as_float(_get(item, "price_old_rub"))
    check.old_price = old if old and old > price else None
    check.ok, check.reason = evaluate(check, config)
    return check


def _enrich_from_search(check: PriceCheck, result: Any) -> PriceCheck:
    """Добирает фото/рейтинг из прямого yandex_search, если compare_prices их не отдал."""
    best = None
    for item in list(_get(result, "items", []) or []):
        pid = str(_get(item, "product_id", "") or "")
        title = str(_get(item, "title", "") or "")
        if check.product_id and pid == check.product_id:
            best = item
            break
        if check.title and (title == check.title or title[:40] == check.title[:40]):
            best = item
            break
    if best is None:
        return check
    if not check.image_url:
        check.image_url = str(_get(best, "image", "") or "")
    if check.rating is None:
        check.rating = _as_float(_get(best, "rating"))
    if check.rating_count is None:
        count = _get(best, "rating_count")
        check.rating_count = int(count) if isinstance(count, (int, float)) else None
    if not check.url:
        check.url = str(_get(best, "url", "") or "")
    return check


async def fetch_yandex_candidate(
    query: str,
    config: Config,
    *,
    compare_fn: CompareFn | None = None,
    verify_fn: VerifyFn | None = None,
    search_fn: CompareFn | None = None,
) -> PriceCheck:
    """Данные товара ЯМ для карточки: compare_prices, а при его сбое — прямой yandex_search.

    Используется /find: даже при заблокированных WB/Ozon нужны реальные цена/рейтинг/фото ЯМ.
    """
    check = await compare_candidate(query, config, compare_fn=compare_fn, verify_fn=verify_fn)
    if check.ym_price and check.title and check.image_url:
        return check
    need_fallback = not (check.ym_price and check.title)

    logger.info("Добираем данные ЯМ через прямой yandex_search для %s", query)
    if search_fn is None:
        try:
            from yandex_connector.server import yandex_search as _yandex_search
        except ImportError as exc:
            check.reason = f"{check.reason}; yandex_search недоступен: {exc}"
            return check
        search_fn = _yandex_search
    try:
        raw = await asyncio.wait_for(
            search_fn(query, limit=config.compare_per_source_limit),
            timeout=config.price_check_timeout,
        )
    except Exception as exc:  # noqa: BLE001 — сетевой сбой не должен создавать черновик-заглушку
        logger.warning("yandex_search(%s) недоступен: %s", query, exc)
        check.reason = f"{check.reason}; yandex_search: {str(exc)[:140]}"
        return check

    fresh = _ym_check_from_search(raw, query, config)
    if need_fallback:
        if not (fresh.ym_price and fresh.title):
            check.reason = f"{check.reason}; {fresh.reason}"
            return check
        return fresh
    # compare_prices дал цену/название, но без фото — обогащаем из поисковой выдачи
    _enrich_from_search(check, raw)
    return check
