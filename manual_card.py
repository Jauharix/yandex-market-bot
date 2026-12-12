"""Ручной фолбэк для /cc/-ссылок, закрытых капчей Яндекса.

Бот не парсит страницу маркета: админ присылает название, цену, фото и /cc/-ссылку
сообщением, а карточка собирается из этих данных минималистичным шаблоном.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from config import Config
from monetization import has_partner_marker
from yandex_affiliate import extract_erid_from_url, normalize_market_url

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
PRICE_REGEX = re.compile(r"\d[\d\s.,]*\s*(?:₽|руб\.?|RUB)", re.IGNORECASE)
RATING_REGEX = re.compile(
    r"(?:⭐|рейтинг\s*[:=]?\s*)\s*([1-5](?:[.,]\d)?)(?:\s*[·/|,]\s*(\d[\d\s]*)\s*(?:оцен|отзыв))?",
    re.IGNORECASE,
)

_LABELS = {
    "название": "title", "товар": "title", "title": "title",
    "цена": "price", "price": "price", "ям": "price",
    "фото": "photo_url", "картинка": "photo_url", "photo": "photo_url", "image": "photo_url",
    "ссылка": "affiliate_url", "реф": "affiliate_url", "cc": "affiliate_url", "url": "affiliate_url",
    "рейтинг": "rating", "rating": "rating",
    "оценки": "reviews_count", "отзывы": "reviews_count", "reviews": "reviews_count",
    "промокод": "promo_code", "promo": "promo_code",
}


@dataclass
class ManualCard:
    title: str = ""
    price: str = ""
    photo_url: str = ""
    affiliate_url: str = ""
    rating: str = ""
    reviews_count: int = 0
    promo_code: str = ""
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.title and self.price and self.affiliate_url and not self.errors)


def _first_url(text: str) -> str:
    match = URL_REGEX.search(text or "")
    return match.group(0).rstrip(".,);!") if match else ""


def parse_manual_card(text: str, default_partner_url: str = "") -> ManualCard:
    """Терпимый парсер: поддерживает 'Название: …' построчно и свободный текст."""
    raw = (text or "").strip()
    card = ManualCard(affiliate_url=default_partner_url)
    free_lines: list[str] = []

    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        label_match = re.match(r"^([A-Za-zА-Яа-яЁё_ ]{2,20})\s*[:=]\s*(.+)$", line)
        if label_match:
            key = _LABELS.get(label_match.group(1).strip().lower())
            value = label_match.group(2).strip()
            if key:
                if key == "affiliate_url":
                    found = _first_url(value) or value
                    if has_partner_marker(found):
                        card.affiliate_url = found
                elif key == "reviews_count":
                    digits = re.search(r"\d[\d\s]*", value)
                    if digits:
                        card.reviews_count = int(re.sub(r"\s", "", digits.group(0)))
                elif key == "rating":
                    match = re.search(r"[1-5](?:[.,]\d)?", value)
                    if match:
                        card.rating = match.group(0).replace(",", ".")
                else:
                    setattr(card, key, value)
                continue
        free_lines.append(line)

    # Свободный текст: ссылка, цена, рейтинг, название
    if not card.affiliate_url:
        for line in free_lines:
            candidate = _first_url(line)
            if candidate and has_partner_marker(candidate):
                card.affiliate_url = candidate
                break
    if not card.price:
        for line in free_lines:
            match = PRICE_REGEX.search(line)
            if match:
                card.price = re.sub(r"\s+", " ", match.group(0)).strip()
                break
    if not card.photo_url:
        for line in free_lines:
            candidate = _first_url(line)
            if candidate and candidate != card.affiliate_url and re.search(r"\.(?:jpg|jpeg|png|webp)(?:\?|$)", candidate, re.I):
                card.photo_url = candidate
                break
    if not card.title:
        for line in free_lines:
            # Убираем ссылку, цену и рейтинг — остаток строки считаем названием
            candidate = URL_REGEX.sub("", line)
            candidate = PRICE_REGEX.sub("", candidate)
            candidate = RATING_REGEX.sub("", candidate)
            candidate = re.sub(r"^\s*[-•]\s*", "", candidate).strip(" ,;:·|-")
            if len(candidate) >= 3:
                card.title = candidate[:120]
                break
    if not card.rating:
        match = RATING_REGEX.search(raw)
        if match:
            card.rating = match.group(1).replace(",", ".")
            if match.group(2):
                card.reviews_count = int(re.sub(r"\s", "", match.group(2)))

    if not card.title:
        card.errors.append("не вижу название")
    if not card.price:
        card.errors.append("не вижу цену (например, 574 ₽)")
    if not card.affiliate_url or not has_partner_marker(card.affiliate_url):
        card.errors.append("нужна готовая /cc/-ссылка или ссылка с erid/clid/utm")
    return card


def manual_fsm_data(card: ManualCard, config: Config, note: str = "") -> dict[str, Any]:
    """Данные для finalize_and_preview: ссылка в посте = /cc/-ссылка пользователя."""
    key = normalize_market_url(card.affiliate_url) or f"manual:{card.affiliate_url}"
    return {
        "original_url": f"manual:{key}",  # не http: в шапке не показываем несуществующую карточку
        "normalized_key": key,
        "user_note": note,
        "title": card.title,
        "price": card.price,
        "description": "",
        "photo_ref": card.photo_url,
        "photo_url": card.photo_url,
        "rating": card.rating,
        "reviews_count": card.reviews_count,
        "promo_code": card.promo_code or config.default_promo_code,
        "affiliate_url": card.affiliate_url,
        "affiliate_full_url": card.affiliate_url,
        "erid": extract_erid_from_url(card.affiliate_url) or config.yandex_default_erid,
        "price_check_status": "",
        "manual_card": True,
    }
