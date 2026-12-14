"""Лёгкий фолбэк-парсер OpenGraph / JSON-LD (используется только без API-токена)."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Any

import httpx
from outbound_http import async_client


CAPTCHA_MARKERS = (
    "showcaptcha",
    "smartcaptcha",
    "вы не робот",
    "подтвердите, что запросы отправляли вы",
    "доступ ограничен",
)

STUB_TITLES = frozenset(
    {
        "яндекс маркет",
        "яндекс.маркет",
        "yandex market",
        "маркет",
        "ой!",
        "вы не робот",
        "проверка браузера",
    }
)


def is_stub_title(title: str) -> bool:
    clean = re.sub(r"\s+", " ", (title or "").strip()).lower()
    if not clean:
        return True
    return clean in STUB_TITLES

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


@dataclass
class ScrapedProduct:
    title: str = ""
    price: str = ""
    description: str = ""
    photo_url: str = ""
    rating: str = ""
    reviews_count: int = 0
    resolved_url: str = ""
    blocked: bool = False
    error: str = ""


def _clean_text(text: str) -> str:
    cleaned = html.unescape(text or "")
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_meta(page_html: str, attr_name: str, attr_value: str) -> str:
    patterns = (
        rf'<meta[^>]+{attr_name}=["\']{re.escape(attr_value)}["\'][^>]+content=["\']([^"\']*)["\']',
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+{attr_name}=["\']{re.escape(attr_value)}["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, page_html, re.IGNORECASE | re.DOTALL)
        if match:
            return _clean_text(match.group(1))
    return ""


def _extract_from_json_ld(page_html: str) -> dict[str, str]:
    out: dict[str, str] = {}
    scripts = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    )

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return

        node_type = str(node.get("@type", "")).lower()
        if "product" in node_type:
            if not out.get("title") and node.get("name"):
                out["title"] = _clean_text(str(node["name"]))
            if not out.get("description") and node.get("description"):
                out["description"] = _clean_text(str(node["description"]))
            if not out.get("photo_url") and node.get("image"):
                img = node["image"]
                if isinstance(img, list) and img:
                    img = img[0]
                if isinstance(img, dict):
                    img = img.get("url", "")
                out["photo_url"] = str(img).strip()

            offers = node.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict) and not out.get("price"):
                raw_price = offers.get("price") or offers.get("lowPrice")
                if raw_price is not None:
                    out["price"] = f"{raw_price} ₽"

            aggregate = node.get("aggregateRating")
            if isinstance(aggregate, dict):
                value = aggregate.get("ratingValue")
                count = aggregate.get("ratingCount") or aggregate.get("reviewCount")
                if value is not None and not out.get("rating"):
                    out["rating"] = str(value)
                if count is not None and not out.get("rating_count"):
                    try:
                        out["rating_count"] = str(int(float(count)))
                    except (TypeError, ValueError):
                        pass

        for value in node.values():
            if isinstance(value, (dict, list)):
                walk(value)

    for raw_json in scripts:
        try:
            data = json.loads(raw_json.strip())
            walk(data)
        except Exception:
            continue

    return out


async def scrape_product(url: str, timeout: float = 12.0) -> ScrapedProduct:
    """Пробует извлечь OpenGraph / JSON-LD из страницы товара без обхода антибота."""
    try:
        async with async_client(
            timeout=timeout, follow_redirects=True, headers=HEADERS
        ) as client:
            resp = await client.get(url.strip())
    except httpx.HTTPError as exc:
        return ScrapedProduct(blocked=True, error=f"Ошибка сети: {exc}")

    if resp.status_code in (403, 429, 503):
        return ScrapedProduct(
            blocked=True,
            resolved_url=str(resp.url),
            error=f"Антибот/ограничение доступа (HTTP {resp.status_code})",
        )

    body = resp.text or ""
    lower_body = body.lower()
    final_url = str(resp.url).lower()

    if any(marker in final_url or marker in lower_body for marker in CAPTCHA_MARKERS):
        return ScrapedProduct(
            blocked=True,
            resolved_url=str(resp.url),  # редирект /cc/ -> карточка ЯМ всё равно известен
            error="Страница закрыта антибот-проверкой (капча)",
        )

    ld = _extract_from_json_ld(body)

    og_title = _extract_meta(body, "property", "og:title")
    og_desc = _extract_meta(body, "property", "og:description")
    og_image = _extract_meta(body, "property", "og:image")
    meta_desc = _extract_meta(body, "name", "description")

    title_match = re.search(r"<title[^>]*>(.*?)</title>", body, re.IGNORECASE | re.DOTALL)
    html_title = _clean_text(title_match.group(1)) if title_match else ""

    title = ld.get("title") or og_title or html_title
    # Отрезаем хвост вида " — купить по выгодной цене на Яндекс Маркете"
    title = re.sub(r"\s*[—|-]\s*купить.*яндекс\s*маркет.*$", "", title, flags=re.IGNORECASE).strip()
    if is_stub_title(title):
        title = ""

    description = ld.get("description") or og_desc or meta_desc
    photo_url = ld.get("photo_url") or og_image
    if photo_url.startswith("//"):
        photo_url = f"https:{photo_url}"

    price = ld.get("price") or ""
    if not price:
        price_meta = _extract_meta(body, "property", "product:price:amount")
        if price_meta:
            price = f"{price_meta} ₽"

    if not title and (not description or not price):
        return ScrapedProduct(
            blocked=True,
            resolved_url=str(resp.url),
            error="Страница отдала заглушку вместо карточки товара",
        )

    return ScrapedProduct(
        title=title,
        price=price,
        description=description[:600],
        photo_url=photo_url,
        rating=ld.get("rating", ""),
        reviews_count=int(ld.get("rating_count") or 0),
        resolved_url=str(resp.url),
        blocked=False,
    )
