"""Генератор визуальной карточки товара на Pillow (минималистичный стиль COZY SALE).

Верхний блок: 1–2 фото товара рядом на белом фоне с аккуратными скруглениями и обрезкой
под единую высоту.
Нижний блок: белый инфоблок с кириллическим шрифтом (DejaVuSans / системный шрифт):
  - Строка 1 (жирный, до 2 строк): "{BRAND} › {TITLE}" (или "{TITLE}", если бренда нет)
  - Строка 2 (оранжевые звёзды + серый текст): "★★★★★ {RATING} ({REVIEWS}) · {BOUGHT}"
    (отсутствующие поля аккуратно скрываются без пустых точек и None).
"""

from __future__ import annotations

import io
import logging
import math
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

from outbound_http import async_client

logger = logging.getLogger("yanmarket_bot.card_renderer")

_BG_COLOR = (245, 246, 248)
_CARD_BG = (255, 255, 255)
_BORDER_COLOR = (229, 231, 235)
_TEXT_PRIMARY = (17, 24, 39)
_TEXT_SECONDARY = (107, 114, 128)
_STAR_ACTIVE = (245, 158, 11)
_STAR_MUTED = (209, 213, 219)
_PLACEHOLDER_BG = (243, 244, 246)

_FONT_REGULAR_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)
_FONT_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)


def _find_font_path(bold: bool = False) -> str | None:
    candidates = _FONT_BOLD_CANDIDATES if bold else _FONT_REGULAR_CANDIDATES
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _find_font_path(bold=bold) or _find_font_path(bold=False)
    if path:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            pass
    return ImageFont.load_default()


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> float:
    bbox = draw.textbbox((0, 0), text, font=font)
    return float(bbox[2] - bbox[0])


def _wrap_title(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 2,
) -> list[str]:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return ["Товар на Яндекс Маркете"]

    words = clean.split(" ")
    lines: list[str] = []
    current = ""

    for word in words:
        candidate = f"{current} {word}".strip() if current else word
        if _text_width(draw, candidate, font) <= max_width:
            current = candidate
            continue

        if current:
            lines.append(current)
            if len(lines) >= max_lines:
                break
            current = word
        else:
            # Длинное одиночное слово режем по ширине
            lines.append(word)
            if len(lines) >= max_lines:
                current = ""
                break
            current = ""

    if len(lines) < max_lines and current:
        lines.append(current)

    # Если текст не уместился в max_lines — аккуратно ставим многоточие на последней строке
    consumed_words = sum(len(line.split(" ")) for line in lines)
    if consumed_words < len(words) or _text_width(draw, lines[-1], font) > max_width:
        last = lines[-1].rstrip(" ,;:-.")
        while last and _text_width(draw, f"{last}…", font) > max_width:
            last = last[:-1].rstrip(" ,;:-.")
        lines[-1] = f"{last}…" if last else "…"

    return lines[:max_lines]


def _draw_star(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    outer_r: float,
    fill: tuple[int, int, int],
) -> None:
    inner_r = outer_r * 0.42
    points: list[tuple[float, float]] = []
    for i in range(10):
        angle = math.radians(-90 + i * 36)
        r = outer_r if i % 2 == 0 else inner_r
        points.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    draw.polygon(points, fill=fill)


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([(0, 0), (size[0] - 1, size[1] - 1)], radius=radius, fill=255)
    return mask


def _fit_photo_slot(
    raw_bytes: bytes | None,
    slot_size: tuple[int, int],
    radius: int = 24,
) -> Image.Image:
    w, h = slot_size
    canvas = Image.new("RGBA", (w, h), (*_CARD_BG, 255))
    if raw_bytes:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as src:
                img = ImageOps.exif_transpose(src).convert("RGBA")
                # Поля внутри белого слота, чтобы товар не упирался в края
                pad = max(12, min(w, h) // 24)
                fitted = ImageOps.contain(img, (w - pad * 2, h - pad * 2), Image.Resampling.LANCZOS)
                ox = (w - fitted.width) // 2
                oy = (h - fitted.height) // 2
                canvas.paste(fitted, (ox, oy), fitted)
        except Exception as exc:
            logger.debug("Не удалось декодировать фото для карточки: %s", exc)
            canvas = Image.new("RGBA", (w, h), (*_PLACEHOLDER_BG, 255))
    else:
        canvas = Image.new("RGBA", (w, h), (*_PLACEHOLDER_BG, 255))

    border = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    border_draw = ImageDraw.Draw(border)
    border_draw.rounded_rectangle(
        [(0, 0), (w - 1, h - 1)],
        radius=radius,
        outline=(*_BORDER_COLOR, 255),
        width=2,
    )
    canvas = Image.alpha_composite(canvas, border)
    canvas.putalpha(_rounded_mask((w, h), radius))
    return canvas


def _build_title_line(product: dict[str, Any]) -> str:
    brand = re.sub(r"\s+", " ", str(product.get("brand") or "").strip())
    title = re.sub(r"\s+", " ", str(product.get("title") or product.get("short_title") or "").strip())
    if brand and title:
        if title.lower().startswith(brand.lower()):
            return title
        return f"{brand} › {title}"
    return title or brand or "Находка на Яндекс Маркете"


def _format_rating_meta(product: dict[str, Any]) -> tuple[float | None, str]:
    rating_val: float | None = None
    raw_rating = product.get("rating")
    if raw_rating not in (None, "", 0, "0"):
        try:
            parsed = float(str(raw_rating).replace(",", "."))
            if parsed > 0:
                rating_val = min(5.0, parsed)
        except (TypeError, ValueError):
            rating_val = None

    reviews_num = 0
    raw_reviews = product.get("reviews_count")
    if raw_reviews is None:
        raw_reviews = product.get("rating_count")
    if raw_reviews not in (None, ""):
        try:
            reviews_num = max(0, int(float(str(raw_reviews).replace(" ", ""))))
        except (TypeError, ValueError):
            reviews_num = 0

    bought = re.sub(r"\s+", " ", str(product.get("bought_text") or "").strip())

    parts: list[str] = []
    if rating_val is not None:
        rating_str = f"{rating_val:.1f}"
        if reviews_num > 0:
            rating_str = f"{rating_str} ({reviews_num:,})".replace(",", " ")
        parts.append(rating_str)
    elif reviews_num > 0:
        parts.append(f"{reviews_num:,} отзывов".replace(",", " "))

    if bought and bought.lower() != "none":
        parts.append(bought)

    return rating_val, " · ".join(parts)


async def download_product_images(
    urls: list[str],
    *,
    max_images: int = 2,
    timeout: float = 12.0,
    client_factory: Callable[..., httpx.AsyncClient] | None = None,
) -> list[bytes]:
    """Скачивает не более 1–2 изображений товара через OUTBOUND_PROXY для экономии трафика."""
    clean_urls: list[str] = []
    for url in urls or []:
        u = str(url or "").strip()
        if not u or not u.startswith(("http://", "https://")):
            continue
        if u not in clean_urls:
            clean_urls.append(u)
        if len(clean_urls) >= max(1, max_images):
            break

    if not clean_urls:
        return []

    factory = client_factory or async_client
    downloaded: list[bytes] = []
    try:
        async with factory(timeout=timeout, follow_redirects=True) as client:
            for url in clean_urls:
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200 and resp.content:
                        # Валидация через Pillow, чтобы не передавать HTML-заглушки
                        with Image.open(io.BytesIO(resp.content)) as probe:
                            probe.verify()
                        downloaded.append(resp.content)
                except Exception as exc:
                    logger.debug("Пропускаем фото %s: %s", url[:80], exc)
    except Exception as exc:
        logger.warning("Ошибка клиента загрузки фото: %s", exc)
    return downloaded


def render_product_card(
    product: dict[str, Any],
    images: list[bytes] | None = None,
    *,
    width: int = 1080,
    output_format: str = "PNG",
) -> bytes:
    """Рендерит визуальную карточку товара (фото сверху + чистый белый инфоблок снизу)."""
    outer_pad = 28
    card_radius = 32
    inner_pad = 32
    photo_gap = 18
    photo_height = 540

    img_list = [b for b in (images or []) if b][:2]
    content_width = width - outer_pad * 2 - inner_pad * 2

    title_font = _load_font(38, bold=True)
    meta_font = _load_font(28, bold=False)

    probe_img = Image.new("RGB", (width, 200), _BG_COLOR)
    probe_draw = ImageDraw.Draw(probe_img)

    title_text = _build_title_line(product)
    title_lines = _wrap_title(probe_draw, title_text, title_font, content_width, max_lines=2)

    rating_val, meta_text = _format_rating_meta(product)
    has_meta_row = rating_val is not None or bool(meta_text)

    line_height = 48
    title_block_h = len(title_lines) * line_height
    meta_block_h = 40 if has_meta_row else 0
    meta_top_gap = 18 if has_meta_row else 0

    info_height = inner_pad + title_block_h + meta_top_gap + meta_block_h + inner_pad
    photo_section_h = inner_pad + photo_height + 20
    card_height = photo_section_h + info_height
    total_height = outer_pad * 2 + card_height

    base = Image.new("RGBA", (width, total_height), (*_BG_COLOR, 255))

    # Белая карточка со скруглениями и мягкой границей
    card = Image.new("RGBA", (width - outer_pad * 2, card_height), (*_CARD_BG, 255))
    card_border = Image.new("RGBA", card.size, (0, 0, 0, 0))
    ImageDraw.Draw(card_border).rounded_rectangle(
        [(0, 0), (card.width - 1, card.height - 1)],
        radius=card_radius,
        outline=(*_BORDER_COLOR, 255),
        width=2,
    )
    card = Image.alpha_composite(card, card_border)
    card.putalpha(_rounded_mask(card.size, card_radius))
    base.alpha_composite(card, (outer_pad, outer_pad))

    # Верхняя секция: 1 или 2 фото рядом на единой высоте
    photo_x0 = outer_pad + inner_pad
    photo_y0 = outer_pad + inner_pad
    if len(img_list) == 2:
        slot_w = (content_width - photo_gap) // 2
        slot_1 = _fit_photo_slot(img_list[0], (slot_w, photo_height), radius=22)
        slot_2 = _fit_photo_slot(img_list[1], (slot_w, photo_height), radius=22)
        base.alpha_composite(slot_1, (photo_x0, photo_y0))
        base.alpha_composite(slot_2, (photo_x0 + slot_w + photo_gap, photo_y0))
    else:
        single_bytes = img_list[0] if img_list else None
        slot = _fit_photo_slot(single_bytes, (content_width, photo_height), radius=22)
        base.alpha_composite(slot, (photo_x0, photo_y0))

    # Нижний белый инфоблок
    draw = ImageDraw.Draw(base)
    text_x = outer_pad + inner_pad
    text_y = outer_pad + photo_section_h + 12

    for idx, line in enumerate(title_lines):
        draw.text((text_x, text_y + idx * line_height), line, font=title_font, fill=_TEXT_PRIMARY)

    if has_meta_row:
        meta_y = text_y + title_block_h + meta_top_gap
        cursor_x = text_x
        if rating_val is not None:
            star_r = 12.0
            star_step = 28.0
            full_stars = max(0, min(5, round(rating_val)))
            star_cy = meta_y + 16
            for i in range(5):
                fill = _STAR_ACTIVE if i < full_stars else _STAR_MUTED
                _draw_star(draw, cursor_x + star_r + i * star_step, star_cy, star_r, fill)
            cursor_x += int(5 * star_step + 10)
        if meta_text:
            draw.text((cursor_x, meta_y), meta_text, font=meta_font, fill=_TEXT_SECONDARY)

    rgb = base.convert("RGB")
    out = io.BytesIO()
    fmt = output_format.upper()
    if fmt == "JPG":
        fmt = "JPEG"
    save_kwargs: dict[str, Any] = {"optimize": True}
    if fmt == "JPEG":
        save_kwargs["quality"] = 92
    rgb.save(out, format=fmt, **save_kwargs)
    return out.getvalue()


def save_card_image(card_bytes: bytes, output_dir: str = "data/cards", prefix: str = "card") -> str:
    """Сохраняет сгенерированную карточку в каталог и возвращает путь к файлу."""
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:8]}.png"
    path = target_dir / filename
    path.write_bytes(card_bytes)
    return str(path)
