"""Генератор визуальной карточки товара на Pillow в стиле мобильной карточки ЯМ (COZY SALE / ELECTRONIC SALES).

Особенности вёрстки:
- Чистый белый фон (#FFFFFF) от края до края, без внешней серой рамки.
- Вертикальный формат (ширина 840 px, минимальные отступы 16 px), область фото ~75–80% высоты.
- 2 фото: эффект карусели — левое фото ~72% ширины со скруглением 24 px, зазор 12 px, справа
  «выглядывает» левая часть второго фото (~26% ширины, обрезанная по правому краю холста).
- 1 фото: крупно на всю доступную ширину со скруглением 24 px, без серых полей.
- Шрифты: Roboto (Bold для бренда + Regular для названия) с фолбэком на DejaVuSans/системный шрифт.
- Рейтинг: тёпло-золотые звёзды (#E59B38) + серый текст (#8A8A8A) формата "4.8 (5.8K) · 1.5K купили".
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
from scraper import dedupe_image_urls, infer_brand_from_title, parse_bought_count

logger = logging.getLogger("yanmarket_bot.card_renderer")

_CARD_BG = (255, 255, 255)
_TEXT_PRIMARY = (26, 26, 26)
_TEXT_SECONDARY = (138, 138, 138)
_STAR_ACTIVE = (229, 155, 56)
_STAR_MUTED = (224, 224, 224)

_IMAGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/jpeg,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    "Referer": "https://market.yandex.ru/",
}

_FONT_REGULAR_CANDIDATES = (
    "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Regular.ttf",
    "/usr/share/fonts/truetype/roboto/Roboto-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)
_FONT_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Bold.ttf",
    "/usr/share/fonts/truetype/roboto/Roboto-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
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


def format_compact_count(value: int) -> str:
    """Форматирует числа >= 1000 в компактный вид: 5800 -> '5.8K', 1500 -> '1.5K'."""
    if value < 1000:
        return str(value)
    short = value / 1000.0
    if short >= 100:
        return f"{int(round(short))}K"
    formatted = f"{short:.1f}"
    if formatted.endswith(".0"):
        formatted = formatted[:-2]
    return f"{formatted}K"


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


def _rounded_mask(
    size: tuple[int, int],
    radius: int,
    *,
    right_rounded: bool = True,
) -> Image.Image:
    w, h = size
    mask = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask)
    if right_rounded:
        draw.rounded_rectangle([(0, 0), (w - 1, h - 1)], radius=radius, fill=255)
    else:
        # Скругляем только левые углы, правый край уходит за границу холста
        draw.rounded_rectangle([(0, 0), (w + radius, h - 1)], radius=radius, fill=255)
    return mask


def _decode_image_bytes(raw_bytes: bytes) -> Image.Image | None:
    if not raw_bytes:
        return None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as src:
            src.load()
            img = ImageOps.exif_transpose(src)
            if img.mode in ("P", "LA", "PA"):
                img = img.convert("RGBA")
            elif img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            return img.copy()
    except Exception as exc:
        logger.warning("Ошибка декодирования изображения Pillow: %s", exc)
        return None


def _dhash64(img: Image.Image) -> int:
    """Вычисляет 64-битный difference hash (8x8 grayscale)."""
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = list(small.getdata())
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            if px[base + col] > px[base + col + 1]:
                bits |= 1 << (row * 8 + col)
    return bits


def _mean_abs_diff_16x16(img1: Image.Image, img2: Image.Image) -> float:
    a = img1.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
    b = img2.convert("RGB").resize((16, 16), Image.Resampling.BILINEAR)
    pa = list(a.getdata())
    pb = list(b.getdata())
    total = sum(abs(c1 - c2) for p1, p2 in zip(pa, pb) for c1, c2 in zip(p1, p2))
    return total / (len(pa) * 3)


def _images_visually_similar(img1: Image.Image, img2: Image.Image) -> bool:
    """Отсекает визуально одинаковое 2-е фото (разное разрешение/сжатие одного ракурса)."""
    mad = _mean_abs_diff_16x16(img1, img2)
    if mad < 10.0:
        return True
    if mad > 25.0:
        # Разные цвета/контраст (включая разные однотонные фото) — это разные картинки
        return False
    hamming = (_dhash64(img1) ^ _dhash64(img2)).bit_count()
    return hamming <= 8


def _fit_photo_slot(
    img: Image.Image,
    slot_size: tuple[int, int],
    radius: int = 24,
    *,
    right_rounded: bool = True,
    crop_to_fill: bool = False,
    force_cover: bool = False,
    centering: tuple[float, float] = (0.5, 0.0),
) -> Image.Image:
    w, h = slot_size
    canvas = Image.new("RGBA", (w, h), (*_CARD_BG, 255))
    rgba = img.convert("RGBA")

    slot_ratio = h / max(1, w)
    img_ratio = rgba.height / max(1, rgba.width)

    if force_cover:
        fitted = ImageOps.fit(rgba, (w, h), Image.Resampling.LANCZOS, centering=centering)
        canvas.paste(fitted, (0, 0), fitted)
    elif crop_to_fill:
        # Никогда не режем верх инфографики: если фото близко к 3:4 (ratio <= 1.45), вписываем без обрезки,
        # либо при точном совпадении/сильно вытянутых фото кропаем строго с якорем y=0 (верх не срезается).
        if abs(img_ratio - slot_ratio) <= 0.12 or img_ratio > 1.45:
            fitted = ImageOps.fit(rgba, (w, h), Image.Resampling.LANCZOS, centering=centering)
            canvas.paste(fitted, (0, 0), fitted)
        else:
            scale_fit = ImageOps.contain(rgba, (w, h), Image.Resampling.LANCZOS)
            ox = (w - scale_fit.width) // 2
            oy = (h - scale_fit.height) // 2
            canvas.paste(scale_fit, (ox, oy), scale_fit)
    else:
        scale_fit = ImageOps.contain(rgba, (w, h), Image.Resampling.LANCZOS)
        ox = (w - scale_fit.width) // 2
        oy = (h - scale_fit.height) // 2
        canvas.paste(scale_fit, (ox, oy), scale_fit)

    canvas.putalpha(_rounded_mask((w, h), radius, right_rounded=right_rounded))
    return canvas


def _split_brand_and_title(product: dict[str, Any]) -> tuple[str, str]:
    brand = re.sub(r"\s+", " ", str(product.get("brand") or "").strip())
    title = re.sub(r"\s+", " ", str(product.get("title") or product.get("short_title") or "").strip())
    if not title:
        title = brand or "Находка на Яндекс Маркете"
        brand = ""
    if not brand:
        brand = infer_brand_from_title(title)
    if brand:
        if title.lower().startswith(brand.lower()):
            rest = title[len(brand) :].lstrip(" ›:-—")
            if rest:
                return brand.upper(), rest
            return "", title
        return brand.upper(), title
    return "", title


def _wrap_styled_title(
    draw: ImageDraw.ImageDraw,
    brand_prefix: str,
    title: str,
    bold_font: ImageFont.ImageFont,
    regular_font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 3,
) -> list[list[tuple[str, bool]]]:
    """Разбивает 'BRAND › ' (жирным) + 'название' (обычным) до 3 аккуратных строк."""
    tokens: list[tuple[str, bool]] = []
    if brand_prefix:
        tokens.append((f"{brand_prefix} ›", True))
    for word in title.split(" "):
        if word:
            tokens.append((word, False))
    if not tokens:
        return [[("Находка на Яндекс Маркете", False)]]

    lines: list[list[tuple[str, bool]]] = []
    current_line: list[tuple[str, bool]] = []

    def _measure(line_tokens: list[tuple[str, bool]]) -> float:
        total = 0.0
        for idx, (word, is_bold) in enumerate(line_tokens):
            fnt = bold_font if is_bold else regular_font
            piece = word if idx == 0 else f" {word}"
            total += _text_width(draw, piece, fnt)
        return total

    consumed = 0
    for idx, tok in enumerate(tokens):
        candidate = [*current_line, tok]
        if _measure(candidate) <= max_width or not current_line:
            current_line = candidate
            consumed = idx + 1
            continue
        lines.append(current_line)
        if len(lines) >= max_lines:
            current_line = []
            break
        current_line = [tok]
        consumed = idx + 1

    if current_line and len(lines) < max_lines:
        lines.append(current_line)

    if consumed < len(tokens) and lines:
        last_line = lines[-1]
        while last_line:
            last_word, last_bold = last_line[-1]
            trimmed = last_word.rstrip(" ,;:-.")
            test_line = [*last_line[:-1], (f"{trimmed}…", last_bold)] if trimmed else last_line[:-1]
            if test_line and _measure(test_line) <= max_width:
                lines[-1] = test_line
                break
            if len(trimmed) > 2:
                last_line[-1] = (trimmed[:-1], last_bold)
            else:
                last_line.pop()
        if not lines[-1]:
            lines[-1] = [("…", False)]

    return lines[:max_lines]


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

    bought_raw = re.sub(r"\s+", " ", str(product.get("bought_text") or "").strip())
    bought_num = parse_bought_count(product.get("bought_count"))
    if bought_num is None and bought_raw and bought_raw.lower() != "none":
        bought_num = parse_bought_count(bought_raw)

    bought_clean = ""
    if bought_num is not None and bought_num > 0:
        bought_clean = f"{format_compact_count(bought_num)} купили"
    elif bought_raw and bought_raw.lower() != "none":
        bought_clean = bought_raw

    parts: list[str] = []
    if rating_val is not None:
        rating_str = f"{rating_val:.1f}"
        if reviews_num > 0:
            rating_str = f"{rating_str} ({format_compact_count(reviews_num)})"
        parts.append(rating_str)
    elif reviews_num > 0:
        parts.append(f"{format_compact_count(reviews_num)} отзывов")

    if bought_clean:
        parts.append(bought_clean)

    return rating_val, " · ".join(parts)


async def download_product_images(
    urls: list[str],
    *,
    max_images: int = 2,
    timeout: float = 12.0,
    direct: bool = True,
    client_factory: Callable[..., httpx.AsyncClient] | None = None,
) -> list[bytes]:
    """Скачивает 1–2 уникальных фото товара напрямую (или через OUTBOUND_PROXY при direct=False)."""
    clean_urls = dedupe_image_urls(
        [str(u or "").strip() for u in (urls or []) if str(u or "").strip()],
        limit=max(1, max_images),
    )

    if not clean_urls:
        return []

    if client_factory is not None:
        factory = client_factory
    elif direct:
        factory = httpx.AsyncClient
    else:
        factory = async_client

    downloaded: list[bytes] = []
    try:
        async with factory(timeout=timeout, follow_redirects=True, headers=_IMAGE_HEADERS) as client:
            for url in clean_urls:
                try:
                    resp = await client.get(url)
                    if resp.status_code != 200 or not resp.content:
                        logger.warning(
                            "Не удалось скачать фото %s (HTTP %s, bytes=%s)",
                            url[:120],
                            resp.status_code,
                            len(resp.content or b""),
                        )
                        continue
                    decoded = _decode_image_bytes(resp.content)
                    if decoded is None:
                        logger.warning("Ответ %s не является валидным изображением", url[:120])
                        continue
                    downloaded.append(resp.content)
                except Exception as exc:
                    logger.warning("Ошибка скачивания фото %s: %s", url[:120], exc)
    except Exception as exc:
        logger.warning("Ошибка HTTP-клиента при загрузке фото: %s", exc)
    return downloaded


def render_product_card(
    product: dict[str, Any],
    images: list[bytes] | None = None,
    *,
    width: int = 840,
    output_format: str = "PNG",
) -> bytes:
    """Рендерит мобильную карточку ЯМ на чистом белом фоне (840px, портрет 3:4 без обрезки верха)."""
    pad = 16
    photo_gap = 12
    radius = 24
    content_width = width - pad * 2

    decoded_imgs: list[Image.Image] = []
    for raw in images or []:
        if raw:
            decoded = _decode_image_bytes(raw)
            if decoded is None:
                continue
            if not decoded_imgs:
                decoded_imgs.append(decoded)
            elif not _images_visually_similar(decoded_imgs[0], decoded):
                decoded_imgs.append(decoded)
            if len(decoded_imgs) >= 2:
                break

    # Компактные пропорции карточки (width/height >= 0.78, без серых полос Telegram по бокам):
    # - при 2 фото (карусель 72% + 26%) высота области фото = 780 px
    # - при 1 фото высота области фото ограничена 820 px (contain на белом фоне без обрезки верха)
    if len(decoded_imgs) >= 2:
        left_w = int(round(content_width * 0.72))
        photo_height = 780
    else:
        left_w = content_width
        photo_height = 820

    bold_font = _load_font(28, bold=True)
    regular_font = _load_font(28, bold=False)
    meta_font = _load_font(23, bold=False)

    probe = Image.new("RGB", (width, 200), _CARD_BG)
    probe_draw = ImageDraw.Draw(probe)

    brand_prefix, clean_title = _split_brand_and_title(product)
    title_lines = _wrap_styled_title(
        probe_draw, brand_prefix, clean_title, bold_font, regular_font, content_width, max_lines=3
    )

    rating_val, meta_text = _format_rating_meta(product)
    has_meta_row = rating_val is not None or bool(meta_text)

    line_height = 36
    title_h = len(title_lines) * line_height
    meta_gap = 12 if has_meta_row else 0
    meta_h = 30 if has_meta_row else 0
    bottom_pad = 22

    total_height = pad + photo_height + 20 + title_h + meta_gap + meta_h + bottom_pad
    base = Image.new("RGBA", (width, total_height), (*_CARD_BG, 255))

    # Верхняя область фото: 2 фото (карусель без обрезки верха, правое фото во всю высоту с левого края) или 1 фото
    if len(decoded_imgs) >= 2:
        right_w = width - (pad + left_w + photo_gap)
        slot_1 = _fit_photo_slot(
            decoded_imgs[0],
            (left_w, photo_height),
            radius=radius,
            right_rounded=True,
            crop_to_fill=True,
            centering=(0.5, 0.0),
        )
        slot_2 = _fit_photo_slot(
            decoded_imgs[1],
            (right_w, photo_height),
            radius=radius,
            right_rounded=False,
            crop_to_fill=True,
            force_cover=True,
            centering=(0.0, 0.0),
        )
        base.alpha_composite(slot_1, (pad, pad))
        base.alpha_composite(slot_2, (pad + left_w + photo_gap, pad))
    elif len(decoded_imgs) == 1:
        slot_1 = _fit_photo_slot(
            decoded_imgs[0],
            (content_width, photo_height),
            radius=radius,
            right_rounded=True,
            crop_to_fill=False,
        )
        base.alpha_composite(slot_1, (pad, pad))

    # Нижний текстовый блок на чистом белом фоне
    draw = ImageDraw.Draw(base)
    text_y = pad + photo_height + 20
    for row_idx, line_tokens in enumerate(title_lines):
        cursor_x = float(pad)
        y_row = text_y + row_idx * line_height
        for tok_idx, (word, is_bold) in enumerate(line_tokens):
            fnt = bold_font if is_bold else regular_font
            piece = word if tok_idx == 0 else f" {word}"
            draw.text((cursor_x, y_row), piece, font=fnt, fill=_TEXT_PRIMARY)
            cursor_x += _text_width(draw, piece, fnt)

    if has_meta_row:
        meta_y = text_y + title_h + meta_gap
        cursor_x = float(pad)
        if rating_val is not None:
            star_r = 10.0
            star_step = 23.0
            full_stars = max(0, min(5, round(rating_val)))
            star_cy = meta_y + 14
            for i in range(5):
                fill = _STAR_ACTIVE if i < full_stars else _STAR_MUTED
                _draw_star(draw, cursor_x + star_r + i * star_step, star_cy, star_r, fill)
            cursor_x += 5 * star_step + 8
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
