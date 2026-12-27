"""Автопоиск ходовых скидок на базе ru-marketplace-mcp (read-only), Affiliate API и сравнения с WB.

Конвейер минимизирует трафик OUTBOUND_PROXY:
1. За один цикл берётся ограниченное число поисковых запросов (DEAL_QUERIES_PER_RUN) и максимум 1 товар на запрос.
2. Переиспользуются cookies внутри цикла yandex_search (меньше 302-редиректов).
3. Кандидаты из yandex_search фильтруются локально (цена, рейтинг, отзывы, скидка) и через SQLite seen_products.
4. Далее обогащаются через Affiliate API v3 (короткая /cc/-ссылка, реальные price/discount/promise/stock/productPhoto)
   и сравниваются только с Wildberries (как внутренний фильтр и подсказка для админа).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator

from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx

from config import Config
from db import Database
from market_research import (
    PRICE_SOURCE_FAILED,
    PRICE_SOURCE_NO_OFFERS,
    _as_float,
    _get,
    best_offer,
    classify_compare_response,
)
from scraper import (
    canonical_yandex_image_key,
    dedupe_image_urls,
    extract_ids_from_url,
    extract_search_extras_from_html,
    extract_valid_promo_code,
    infer_brand_from_title,
    is_stub_title,
    normalize_title_key,
    parse_bought_count,
)
from yandex_affiliate import YandexAffiliateClient, normalize_market_url

logger = logging.getLogger("yanmarket_bot.deal_finder")

SearchFn = Callable[..., Awaitable[Any]]
CompareFn = Callable[..., Awaitable[Any]]
HistoryFn = Callable[..., Awaitable[Any]]

_STOP_WORDS = frozenset(
    {
        "для", "с", "и", "в", "на", "по", "от", "до", "под", "без", "из", "со",
        "цвета", "цвет", "черный", "чёрный", "белый", "серый", "синий", "красный",
        "новый", "оригинал", "ростест", "eac", "global", "ru",
    }
)


@dataclass
class DealCandidate:
    product_id: str = ""
    sku_id: str = ""
    ware_md5: str = ""
    normalized_key: str = ""
    title: str = ""
    brand: str = ""
    url: str = ""
    affiliate_url: str = ""
    erid: str = ""
    price: float = 0.0
    old_price: float | None = None
    discount_pct: float = 0.0
    rating: float = 0.0
    reviews_count: int = 0
    bought_count: int | None = None
    bought_text: str = ""
    promo_code: str = ""
    images: list[str] = field(default_factory=list)
    wb_price: float | None = None
    ozon_price: float | None = None
    promise: str = ""
    promise_rub: float | None = None
    reward_rub: float | None = None
    reward_pct: float | None = None
    stock_amount: str = ""
    stock_count: int | None = None
    potential_discount: str = ""
    price_history_ok: bool = True
    price_history_note: str = ""
    price_source_status: str = ""
    category: str = ""
    query: str = ""

    @property
    def effective_reward_rub(self) -> float | None:
        if self.reward_rub is not None:
            return self.reward_rub
        return self.promise_rub

    @property
    def effective_reward_pct(self) -> float | None:
        if self.reward_pct is not None:
            return self.reward_pct
        rew = self.effective_reward_rub
        if rew is not None and rew > 0 and self.price > 0:
            return round(rew / self.price * 100.0, 2)
        return None

    def as_post_info(self, promo_code: str = "") -> dict[str, Any]:
        rew_rub = self.effective_reward_rub
        rew_pct = self.effective_reward_pct
        return {
            "title": self.title,
            "brand": self.brand,
            "price": int(round(self.price)),
            "old_price": int(round(self.old_price)) if self.old_price else None,
            "wb_price": int(round(self.wb_price)) if self.wb_price else None,
            "ozon_price": int(round(self.ozon_price)) if self.ozon_price else None,
            "rating": self.rating,
            "reviews_count": self.reviews_count,
            "bought_count": self.bought_count,
            "bought_text": self.bought_text,
            "promo_code": self.promo_code or promo_code,
            "photo_url": self.images[0] if self.images else "",
            "images": list(self.images[:2]),
            "verified_discount_pct": round(self.discount_pct, 1),
            "original_url": self.url,
            "affiliate_url": self.affiliate_url,
            "erid": self.erid,
            "promise": self.promise,
            "promise_rub": rew_rub,
            "reward_rub": round(rew_rub, 2) if rew_rub is not None else 0.0,
            "reward_pct": round(rew_pct, 2) if rew_pct is not None else 0.0,
            "stock_amount": self.stock_amount,
            "stock_count": self.stock_count,
            "potential_discount": self.potential_discount,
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
            if u.startswith(("http://", "https://")):
                urls.append(u)
    for key in ("image", "image_url", "photo", "photo_url"):
        u = str(_get(item, key, "") or "").strip()
        if u.startswith("//"):
            u = f"https:{u}"
        if u.startswith(("http://", "https://")):
            urls.append(u)
    return dedupe_image_urls(urls, limit=3)


def _extract_bought_info(item: Any) -> tuple[int | None, str]:
    direct = str(
        _get(item, "bought_text")
        or _get(item, "boughtText")
        or _get(item, "orders_text")
        or _get(item, "ordersText")
        or ""
    ).strip()
    if direct.lower() == "none":
        direct = ""
    raw_num = None
    for key in (
        "purchaseCount",
        "ordersCount",
        "boughtCount",
        "soldCount",
        "orders_count",
        "bought_count",
        "sold_count",
    ):
        val = _get(item, key)
        if val is not None:
            raw_num = val
            break
    count = parse_bought_count(raw_num if raw_num is not None else direct)
    if count and not direct:
        direct = f"{count} купили"
    return count, direct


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
    product_id = str(_get(item, "product_id", "") or _get(item, "productId", "") or "").strip()
    sku_id = str(
        _get(item, "sku_id")
        or _get(item, "skuId")
        or _get(item, "market_sku")
        or _get(item, "marketSku")
        or ""
    ).strip()
    if not product_id:
        product_id = sku_id
    ware_md5 = str(_get(item, "ware_md5") or _get(item, "wareMd5") or "").strip()
    norm_key = normalize_market_url(url) if url else ""
    if not norm_key and product_id:
        norm_key = f"ym:item:{product_id}"
    if not norm_key:
        norm_key = f"ym:title:{title.lower()[:64]}"

    raw_brand = (
        _get(item, "brandName")
        or _get(item, "vendorName")
        or _get(item, "brand")
        or _get(item, "vendor")
        or _get(item, "manufacturer")
        or ""
    )
    if isinstance(raw_brand, dict):
        brand = str(raw_brand.get("name") or raw_brand.get("title") or "").strip()
    else:
        brand = str(raw_brand).strip()

    bought_count, bought_text = _extract_bought_info(item)
    promo_code = ""
    for pk in ("promocodeText", "promoCode", "promocode", "promo_code"):
        promo_code = extract_valid_promo_code(_get(item, pk))
        if promo_code:
            break

    return DealCandidate(
        product_id=product_id,
        sku_id=sku_id,
        ware_md5=ware_md5,
        normalized_key=norm_key,
        title=title,
        brand=brand,
        url=url,
        price=price,
        old_price=old_price if old_price and old_price > price else None,
        discount_pct=discount_pct,
        rating=rating,
        reviews_count=reviews_count,
        bought_count=bought_count,
        bought_text=bought_text,
        promo_code=promo_code,
        images=_extract_images(item),
        category=category,
        query=query,
    )


def build_wb_compare_query(brand: str, title: str) -> str:
    """Сокращает запрос для compare_prices до бренда + модели + 2–3 значимых слов."""
    clean_brand = re.sub(r"[^\w\s-]", " ", (brand or "").strip())
    clean_title = re.sub(r"[^\w\s-]", " ", (title or "").strip())
    tokens: list[str] = []
    seen: set[str] = set()
    for word in clean_brand.split():
        low = word.lower()
        if low not in seen:
            seen.add(low)
            tokens.append(word)
    for word in clean_title.split():
        low = word.lower()
        if low in seen or low in _STOP_WORDS or len(low) < 2:
            continue
        seen.add(low)
        tokens.append(word)
        if len(tokens) >= 5:
            break
    return " ".join(tokens[:5])[:60] or (title or "")[:60]


CONSTRUCTION_STOP_RE = re.compile(
    r"("
    r"лазерн\w*\s+уровен|нивелир|перфоратор|болгарк|ушм\b|сварочн|штроборез|"
    r"бетономешалк|шуруповерт|шуруповёрт|отбойный\s+молоток|плиткорез|"
    r"гайковерт|гайковёрт|бензопил|циркулярн\w*\s+пил|стройматериал|"
    r"электроинструмент|электропил|цепн\w*\s+пил|дрель\b|лобзик|рубанок|фрезер|реноватор|строительн\w*\s+фен|краскопульт"
    r")",
    re.IGNORECASE,
)

PC_AND_AUTO_STOP_RE = re.compile(
    r"("
    r"игров\w*\s+(?:мыш|клавиатур|гарнитур|коврик|кресл|компьютер|монитор)|"
    r"механическ\w*\s+клавиатур|клавиатур\w*\s+(?:для\s+(?:пк|компьютер)|проводн|беспроводн|игров)|(?:^|[\s,;(])клавиатура\b|"
    r"(?:^|[\s,;(])мыш[ьи]\b|компьютерн\w*\s+мыш|беспроводн\w*\s+мыш|проводн\w*\s+мыш|оптическ\w*\s+мыш|\bdpi\b|"
    r"пк-?комплектующ|комплектующ\w*\s+для\s+пк|видеокарт|материнск\w*\s+плат|"
    r"процессор\s+(?:intel|amd|ryzen|core|am4|am5|lga|для\s+пк)|оперативн\w*\s+памят|"
    r"\bddr[345]\b|\bssd\b|\bhdd\b|\bnvme\b|жестк\w*\s+диск|жёстк\w*\s+диск|"
    r"блок\s+питания\s+для\s+пк|кулер\s+для\s+процессор|корпус\s+для\s+пк|кронштейн\s+для\s+монитор|"
    r"\bgpu\b|\bcpu\b|\brtx\s*\d|\bgtx\s*\d|radeon|geforce|геймпад|джойстик|"
    r"автотовар|автозапчаст|автохими|автокосметик|видеорегистратор|антирадар|радар-?детектор|парктроник|"
    r"тормозн\w*\s+колодк|моторн\w*\s+масл|антифриз|маслян\w*\s+фильтр|воздушн\w*\s+фильтр|"
    r"свеч\w*\s+зажигания|аккумулятор\s+автомобил|автомобильн\w*\s+(?:аккумулятор|компрессор|пылесос|зарядн|держател|холодильник|видеорегистратор|инвертор|коврик|набор|ламп|щётк|щетк)|"
    r"омывател\w*\s+стек|незамерзайк|домкрат|буксировочн|пуско-?зарядн|\bавтошин|\bшины\b|щётк\w*\s+стеклоочистител|щетк\w*\s+стеклоочистител"
    r")",
    re.IGNORECASE,
)


def is_blocked_consumer_product(title: str, category: str = "") -> bool:
    """Возвращает True для строительного/электроинструмента, ПК-периферии/комплектующих и автотоваров."""
    text = f"{title or ''} {category or ''}".strip()
    if not text:
        return False
    return CONSTRUCTION_STOP_RE.search(text) is not None or PC_AND_AUTO_STOP_RE.search(text) is not None


def filter_candidate(
    candidate: DealCandidate,
    config: Config,
    *,
    require_reward: bool = True,
) -> tuple[bool, str]:
    """Жёсткий фильтр «Двойная выгода»: качество для подписчика + подтверждённая награда владельца."""
    if is_blocked_consumer_product(candidate.title, candidate.category):
        if CONSTRUCTION_STOP_RE.search(f"{candidate.title} {candidate.category}"):
            return False, "исключённая категория (строительный инструмент/стройматериалы)"
        return False, "исключённая категория (ПК-периферия/комплектующие/автотовары)"
    if candidate.stock_count is not None and candidate.stock_count <= 0:
        return False, "нет в наличии (stockAmount == 0)"
    if candidate.price < config.deal_min_price or candidate.price > config.deal_max_price:
        return False, f"цена {candidate.price:.0f} ₽ вне диапазона {config.deal_min_price}–{config.deal_max_price}"
    if candidate.rating < config.min_rating:
        return False, f"рейтинг {candidate.rating:.1f} < {config.min_rating}"
    if candidate.reviews_count < config.min_reviews:
        return False, f"отзывов {candidate.reviews_count} < {config.min_reviews}"
    if candidate.discount_pct < config.min_discount_pct:
        return False, f"скидка {candidate.discount_pct:.1f}% < {config.min_discount_pct:.0f}%"
    max_disc = getattr(config, "max_discount_pct", 70.0)
    if candidate.discount_pct > max_disc:
        return False, f"нереалистичная скидка {candidate.discount_pct:.1f}% > {max_disc:.0f}%"
    if require_reward:
        reward_rub = candidate.effective_reward_rub
        reward_pct = candidate.effective_reward_pct
        if reward_rub is None or reward_rub <= 0:
            return False, "нулевое или неподтверждённое реферальное вознаграждение (reward_rub <= 0)"
        min_reward_rub = getattr(config, "min_reward_rub", getattr(config, "min_promise_rub", 70.0))
        min_reward_pct = getattr(config, "min_reward_pct", 10.0)
        if reward_rub < min_reward_rub and (reward_pct is None or reward_pct < min_reward_pct):
            return (
                False,
                f"вознаграждение {reward_rub:.0f} ₽ ({reward_pct or 0:.1f}%) < {min_reward_rub:.0f} ₽ и < {min_reward_pct:.0f}%",
            )
    if candidate.wb_price is not None and candidate.wb_price < candidate.price:
        return False, f"на WB дешевле ({candidate.wb_price:.0f} ₽ < {candidate.price:.0f} ₽)"
    if not candidate.price_history_ok:
        return False, candidate.price_history_note or "фейковая скидка по истории цен"
    return True, "ok"


def score_deal(candidate: DealCandidate) -> float:
    """Баланс выгоды для владельца и подписчика (рублёвая награда + скидка + % ставка)."""
    rew_rub = candidate.effective_reward_rub or 0.0
    rew_pct = candidate.effective_reward_pct or 0.0
    return round(rew_rub * 0.6 + candidate.discount_pct * 4.0 + rew_pct * 8.0, 2)


def _deal_tier(candidate: DealCandidate) -> str:
    rew_rub = candidate.effective_reward_rub or 0.0
    if candidate.price <= 1500:
        return "impulse"
    if rew_rub >= 300:
        return "hit"
    return "mid"


def mix_deal_tiers(
    candidates: list[DealCandidate],
    *,
    last_price: float | None = None,
) -> list[DealCandidate]:
    """Сортирует по балансу reward+discount и чередует импульсные (<=1500 ₽) и дорогие хиты (300+ ₽)."""
    if len(candidates) <= 1:
        return list(candidates)

    buckets: dict[str, list[DealCandidate]] = {"impulse": [], "hit": [], "mid": []}
    for cand in candidates:
        buckets[_deal_tier(cand)].append(cand)
    for tier_list in buckets.values():
        tier_list.sort(key=score_deal, reverse=True)

    if last_price is not None and last_price <= 1500:
        order = ("hit", "mid", "impulse")
    else:
        order = ("impulse", "hit", "mid")

    mixed: list[DealCandidate] = []
    while any(buckets.values()):
        progressed = False
        for tier in order:
            if buckets[tier]:
                mixed.append(buckets[tier].pop(0))
                progressed = True
        if not progressed:
            break
    return mixed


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
        if current_price > avg_hist * 1.05 and current_price > min_hist * 1.15:
            return False, f"текущая цена {current_price:.0f} ₽ выше истории ({avg_hist:.0f} ₽)"
    return True, ""


def _is_short_cc_url(url: str) -> bool:
    clean = (url or "").strip().lower()
    return "/cc/" in clean or "ya.cc/" in clean or "yandex.cc/" in clean


async def enrich_with_affiliate(
    candidate: DealCandidate,
    affiliate: YandexAffiliateClient | None,
    config: Config,
) -> tuple[DealCandidate, bool]:
    """Генерирует короткую /cc/-ссылку через Affiliate API v3 и переносит все метаданные."""
    if affiliate is None or not affiliate.is_configured:
        return candidate, True

    if not candidate.url:
        return candidate, False

    res, via_api = await affiliate.safe_create_link_full(candidate.url, erid=config.yandex_default_erid)
    if not via_api or res is None or not _is_short_cc_url(res.short_url):
        logger.info("Кандидат '%s' пропущен: Affiliate API не вернул короткую /cc/-ссылку", candidate.title[:50])
        return candidate, False

    candidate.affiliate_url = res.short_url
    candidate.erid = res.erid or candidate.erid
    if res.title and len(res.title) > len(candidate.title):
        candidate.title = res.title
    if res.product_photo:
        api_key = canonical_yandex_image_key(res.product_photo)
        rest = [img for img in candidate.images if canonical_yandex_image_key(img) != api_key]
        candidate.images = dedupe_image_urls([res.product_photo, *rest], limit=3)
    if res.price_rub and res.price_rub > 0:
        candidate.price = res.price_rub
    if res.discount_pct and 0 < res.discount_pct < 95:
        # Пересчитываем старую цену от реальных price и discount API, если поиск дал накрутку
        candidate.discount_pct = round(res.discount_pct, 1)
        candidate.old_price = float(round(candidate.price / (1.0 - candidate.discount_pct / 100.0)))
    elif candidate.old_price and candidate.old_price > candidate.price:
        candidate.discount_pct = round((candidate.old_price - candidate.price) / candidate.old_price * 100.0, 1)

    if res.promise:
        candidate.promise = res.promise
    resolved_reward_rub = res.reward_rub if getattr(res, "reward_rub", None) is not None else res.promise_rub
    if resolved_reward_rub is not None:
        candidate.promise_rub = resolved_reward_rub
        candidate.reward_rub = resolved_reward_rub
    resolved_reward_pct = getattr(res, "reward_pct", None)
    if resolved_reward_pct is not None:
        candidate.reward_pct = resolved_reward_pct
    elif candidate.reward_rub is not None and candidate.reward_rub > 0 and candidate.price > 0:
        candidate.reward_pct = round(candidate.reward_rub / candidate.price * 100.0, 2)
    if res.stock_amount:
        candidate.stock_amount = res.stock_amount
    if res.stock_count is not None:
        candidate.stock_count = res.stock_count
    if res.potential_discount:
        candidate.potential_discount = res.potential_discount

    return candidate, True


def _inject_region_lr(url_str: str, region_id: int) -> str:
    parsed = urlparse(url_str)
    if "market.yandex." not in (parsed.hostname or "").lower():
        return url_str
    qs = parse_qs(parsed.query, keep_blank_values=True)
    if "lr" in qs:
        return url_str
    qs["lr"] = [str(region_id)]
    new_query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


@contextlib.contextmanager
def _yandex_search_session(
    region_id: int = 213,
    html_sink: list[str] | None = None,
) -> Iterator[None]:
    """Переиспользует cookies в yandex_connector, фиксирует регион (lr / yandex_gid) и перехватывает HTML (_fetch_html + send)."""
    try:
        import yandex_connector.server as ys
    except ImportError:
        yield
        return

    original_build = getattr(ys, "build_client", None)
    original_fetch_html = getattr(ys, "_fetch_html", None)
    if original_build is None and original_fetch_html is None:
        yield
        return

    jar = httpx.Cookies()
    jar.set("yandex_gid", str(region_id), domain=".yandex.ru", path="/")

    if original_build is not None:
        def build_with_session(**kwargs: Any) -> httpx.AsyncClient:
            headers = dict(kwargs.pop("headers", None) or {})
            headers.setdefault("Cookie", f"yandex_gid={region_id}")
            client = original_build(headers=headers, **kwargs)
            client.cookies = jar
            orig_send = client.send

            async def wrapped_send(request: httpx.Request, **send_kwargs: Any) -> httpx.Response:
                target_url = _inject_region_lr(str(request.url), region_id)
                if target_url != str(request.url):
                    request = httpx.Request(
                        method=request.method,
                        url=target_url,
                        headers=request.headers,
                        content=request.content,
                    )
                resp = await orig_send(request, **send_kwargs)
                if html_sink is not None and resp.status_code == 200 and "/search" in str(request.url):
                    try:
                        body_txt = resp.text
                        if body_txt and body_txt not in html_sink:
                            html_sink.append(body_txt)
                    except Exception:
                        pass
                return resp

            client.send = wrapped_send  # type: ignore[method-assign]
            return client

        ys.build_client = build_with_session

    if original_fetch_html is not None:
        async def wrapped_fetch_html(url: str, label: str, ctx: Any = None) -> str:
            target_url = _inject_region_lr(url, region_id)
            body = await original_fetch_html(target_url, label, ctx)
            if html_sink is not None and isinstance(body, str) and body and "/search" in target_url:
                if body not in html_sink:
                    html_sink.append(body)
            return body

        ys._fetch_html = wrapped_fetch_html  # type: ignore[assignment]

    try:
        yield
    finally:
        if original_build is not None:
            ys.build_client = original_build
        if original_fetch_html is not None:
            ys._fetch_html = original_fetch_html


_reuse_yandex_cookies = _yandex_search_session


def _title_words(text: str) -> set[str]:
    norm = normalize_title_key(text)
    if norm.startswith("title:"):
        norm = norm[len("title:") :]
    return {w for w in norm.split() if len(w) >= 3 and w not in _STOP_WORDS}


def _merge_matched_dict(target: dict[str, Any], source: dict[str, Any]) -> None:
    for field_name, val in source.items():
        if field_name == "images" and isinstance(val, list):
            existing = list(target.get("images") or [])
            target["images"] = dedupe_image_urls([*existing, *val], limit=3)
        elif val and not target.get(field_name):
            target[field_name] = val


def _apply_html_extras(candidates: list[DealCandidate], html_pages: list[str]) -> None:
    if not candidates or not html_pages:
        return
    extras_by_key: dict[str, dict[str, Any]] = {}
    for page_html in html_pages:
        for key, info in extract_search_extras_from_html(page_html).items():
            _merge_matched_dict(extras_by_key.setdefault(key, {}), info)

    title_entries = [
        (k, info, _title_words(k))
        for k, info in extras_by_key.items()
        if k.startswith("title:")
    ]

    for cand in candidates:
        lookup_keys: list[str] = []
        for direct_id in (cand.product_id, cand.sku_id, cand.ware_md5):
            if direct_id and direct_id not in lookup_keys:
                lookup_keys.append(direct_id)
        for uid in extract_ids_from_url(cand.url):
            if uid not in lookup_keys:
                lookup_keys.append(uid)
        t_key = normalize_title_key(cand.title)
        if t_key:
            lookup_keys.append(t_key)

        matched: dict[str, Any] = {}
        # 1. Точное сопоставление по ID или точному нормализованному названию
        for lk in lookup_keys:
            if lk in extras_by_key:
                _merge_matched_dict(matched, extras_by_key[lk])

        cand_words = _title_words(cand.title)

        # 2. Сопоставление по названию (подстрока >= 12 символов или >= 4 общих значимых слова)
        if t_key and (not matched.get("bought_count") or not matched.get("brand") or len(matched.get("images") or []) < 2):
            raw_norm = t_key[len("title:") :]
            for ek, info, e_words in title_entries:
                other = ek[len("title:") :]
                if (len(raw_norm) >= 12 and (raw_norm in other or other in raw_norm)) or (
                    len(cand_words & e_words) >= 4
                ):
                    _merge_matched_dict(matched, info)

        # 3. Резервное сопоставление по (round(rating, 1), reviews_count) + >= 2 общих слова (или без title у виджета)
        if cand.rating > 0 and cand.reviews_count > 0 and not matched.get("bought_count"):
            rg_key = f"rg:{round(cand.rating, 1):.1f}:{cand.reviews_count}"
            rg_info = extras_by_key.get(rg_key)
            if rg_info:
                rg_title = str(rg_info.get("title") or "")
                rg_words = _title_words(rg_title)
                if not rg_words or len(cand_words & rg_words) >= 2:
                    _merge_matched_dict(matched, rg_info)

        if matched:
            if not cand.brand and matched.get("brand"):
                cand.brand = str(matched["brand"])
            if cand.bought_count is None and matched.get("bought_count"):
                cand.bought_count = int(matched["bought_count"])
            if not cand.bought_text and matched.get("bought_text"):
                cand.bought_text = str(matched["bought_text"])
            elif cand.bought_count and not cand.bought_text:
                cand.bought_text = f"{cand.bought_count} купили"
            if not cand.promo_code and matched.get("promo_code"):
                cand.promo_code = str(matched["promo_code"])
            if matched.get("images"):
                cand.images = dedupe_image_urls([*cand.images, *matched["images"]], limit=3)

        if not cand.brand:
            cand.brand = infer_brand_from_title(cand.title)


async def search_yandex_deals(
    query: str,
    config: Config,
    *,
    category: str = "",
    search_fn: SearchFn | None = None,
    html_pages: list[str] | None = None,
) -> list[DealCandidate]:
    """Вызывает yandex_search из ru-marketplace-mcp (in-process, read-only) и всегда перехватывает HTML."""
    use_builtin_search = search_fn is None
    if use_builtin_search:
        try:
            from yandex_connector.server import yandex_search as _yandex_search
        except ImportError as exc:
            logger.warning("yandex_connector недоступен: %s", exc)
            return []
        search_fn = _yandex_search

    captured_pages: list[str] = []
    region_id = getattr(config, "yandex_region_id", 213)
    try:
        if use_builtin_search:
            with _yandex_search_session(region_id=region_id, html_sink=captured_pages):
                raw = await asyncio.wait_for(
                    search_fn(query, limit=max(5, config.compare_per_source_limit)),
                    timeout=config.price_check_timeout,
                )
        else:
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

    raw_html = str(_get(raw, "html", "") or "")
    pages = list(html_pages or [])
    for page in captured_pages:
        if page and page not in pages:
            pages.append(page)
    if raw_html and raw_html not in pages:
        pages.append(raw_html)
    _apply_html_extras(candidates, pages)
    for cand in candidates:
        if not cand.brand:
            cand.brand = infer_brand_from_title(cand.title)
    return candidates


async def enrich_with_competitors(
    candidate: DealCandidate,
    config: Config,
    *,
    compare_fn: CompareFn | None = None,
    history_fn: HistoryFn | None = None,
) -> DealCandidate:
    """Сверяет цену с Wildberries (как внутренний фильтр) и историей цен (если доступна)."""
    if compare_fn is None:
        try:
            from compare_connector.server import compare_prices as _compare_prices
            compare_fn = _compare_prices
        except ImportError:
            compare_fn = None

    if compare_fn is not None:
        short_query = build_wb_compare_query(candidate.brand, candidate.title)
        try:
            raw_cmp = await asyncio.wait_for(
                compare_fn(
                    query=short_query,
                    sources=["wildberries"],
                    per_source_limit=min(3, config.compare_per_source_limit),
                    in_stock_only=True,
                ),
                timeout=config.price_check_timeout,
            )
            cmp_status, ok_sources, failed_sources = classify_compare_response(raw_cmp)
            candidate.price_source_status = cmp_status
            if cmp_status == PRICE_SOURCE_FAILED:
                logger.warning(
                    "compare_prices(%s): отказ источника цен (offers=0, ok_sources=%d, failed=%d, sources_failed=%s)",
                    short_query, len(ok_sources), len(failed_sources), ",".join(failed_sources) or "unknown",
                )
            elif cmp_status == PRICE_SOURCE_NO_OFFERS:
                logger.info(
                    "compare_prices(%s): предложений нет (ok_sources=%d, failed=0)",
                    short_query, len(ok_sources),
                )
            offers = list(_get(raw_cmp, "offers", []) or [])
            wb = best_offer(offers, "wildberries")
            wb_p = _as_float(_get(wb, "price_rub")) if wb else None
            if wb_p:
                candidate.wb_price = wb_p
        except Exception as exc:  # noqa: BLE001 — тихий фолбэк при 403/блокировке WB
            candidate.price_source_status = PRICE_SOURCE_FAILED
            logger.warning("compare_prices(%s): отказ источника цен (%s): %s", short_query, type(exc).__name__, exc)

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
    affiliate: YandexAffiliateClient | None = None,
    search_fn: SearchFn | None = None,
    compare_fn: CompareFn | None = None,
    history_fn: HistoryFn | None = None,
) -> list[DealCandidate]:
    """Подбирает до `limit` ходовых скидок: максимум 1 товар на запрос, с фильтрами и Affiliate API."""
    if queries is not None:
        pairs = [("Ручной поиск", q.strip()) for q in queries if q and q.strip()]
    else:
        all_pairs = load_categories(config.categories_path)
        sample_size = min(len(all_pairs), max(1, config.deal_queries_per_run))
        pairs = random.sample(all_pairs, sample_size) if len(all_pairs) > sample_size else all_pairs

    seen_in_run: set[str] = set()
    verified: list[DealCandidate] = []
    region_id = getattr(config, "yandex_region_id", 213)
    captured_html: list[str] = []

    with _yandex_search_session(region_id=region_id, html_sink=captured_html):
        for cat_name, query in pairs:
            start_idx = len(captured_html)
            from deal_guard import retry_with_backoff

            async def _do_search(q: str = query, c: str = cat_name) -> list[DealCandidate]:
                return await search_yandex_deals(
                    q,
                    config,
                    category=c,
                    search_fn=search_fn,
                )

            try:
                items = await retry_with_backoff(
                    _do_search,
                    attempts=3 if search_fn is None else 1,
                    base_delay=0.8,
                    jitter=0.25,
                    label=f"yandex_search:{query[:24]}",
                    db=db if search_fn is None else None,
                    health_key="parser",
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("yandex_search(%s) failed after retries: %s", query, type(exc).__name__)
                items = []
            if len(captured_html) > start_idx:
                _apply_html_extras(items, captured_html[start_idx:])
            query_candidates: list[DealCandidate] = []
            for cand in items:
                if cand.normalized_key in seen_in_run:
                    continue
                if db.is_product_seen(cand.normalized_key, days=config.dedup_days):
                    continue
                ok_basic, _ = filter_candidate(cand, config, require_reward=False)
                if not ok_basic:
                    continue
                seen_in_run.add(cand.normalized_key)
                query_candidates.append(cand)

            query_candidates.sort(key=lambda c: (c.discount_pct, c.rating, c.reviews_count), reverse=True)

            # На один поисковый запрос берём максимум 1 прошедшего все фильтры кандидата
            for cand in query_candidates:
                cand, has_link = await enrich_with_affiliate(cand, affiliate, config)
                if not has_link:
                    continue
                ok_aff, aff_reason = filter_candidate(cand, config, require_reward=True)
                if not ok_aff:
                    logger.info("Кандидат '%s' отфильтрован (до WB): %s", cand.title[:45], aff_reason)
                    continue

                enriched = await enrich_with_competitors(
                    cand, config, compare_fn=compare_fn, history_fn=history_fn
                )
                ok_final, reason = filter_candidate(enriched, config, require_reward=True)
                if not ok_final:
                    logger.info("Кандидат '%s' отфильтрован: %s", enriched.title[:45], reason)
                    continue

                verified.append(enriched)
                break

    last_post = db.get_last_published_post() if hasattr(db, "get_last_published_post") else None
    last_price = _as_float(last_post.get("price")) if last_post else None
    ordered = mix_deal_tiers(verified, last_price=last_price)
    return ordered[:limit]
