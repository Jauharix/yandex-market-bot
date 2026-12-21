"""Предновогодний режим автопостинга (21–30 декабря 2026 МСК) и ежедневный вертикальный ролик."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
import html
import io
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from aiogram.types import FSInputFile
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from alerts import notify_admin
from card_renderer import download_product_images
from config import Config
from db import Database
from deal_finder import DealCandidate, find_best_deals
from market_research import PRICE_CHECK_VERIFIED
from publishing import publish_post
from vk_clips_uploader import upload_vk_clip
from youtube_uploader import upload_youtube_short

logger = logging.getLogger("yanmarket_bot.new_year")

NY_START_DATE = date(2026, 12, 21)
NY_END_DATE = date(2026, 12, 30)
NY_USER_NOTE_PREFIX = "ny_2026:"
NY_VIDEO_HOUR = 20
NY_VIDEO_MINUTE = 0
NY_VIDEO_HEADER = "Топ подарков · Яндекс Маркет"
NY_VIDEO_WIDTH = 1080
NY_VIDEO_HEIGHT = 1920
NY_VIDEO_FPS = 25
NY_TRANSITION_DURATION = 0.25
NY_CTA_DURATION = 2.8
NY_DEFAULT_AUDIO_PATH = Path("assets/bg_music.mp3")
NY_MIN_RATING = 4.6
NY_MIN_REVIEWS = 30

_NON_GIFT_RE = re.compile(
    r"("
    r"стройматериал|нивелир|лазерн\w*\s+уровен|перфоратор|шуруповерт|шуруповёрт|"
    r"болгарк|ушм\b|сварочн|штроборез|бетономешалк|отбойный\s+молоток|плиткорез|"
    r"гайковерт|гайковёрт|бензопил|циркулярн\w*\s+пил|"
    r"сантехник|смесител|унитаз|сифон|гофр\w*\s+для|"
    r"автозапчаст|тормозн\w*\s+колодк|моторн\w*\s+масл|антифриз|маслян\w*\s+фильтр|"
    r"свеч\w*\s+зажигания|аккумулятор\s+автомобил|автомобильн\w*\s+аккумулятор|"
    r"корм\s+для|наполнитель\s+для\s+(?:кош|туалет|лотк)|сухой\s+корм|влажный\s+корм|"
    r"бытов\w*\s+хими|стиральн\w*\s+порош|гель\s+для\s+стирки|кондиционер\s+для\s+белья|"
    r"чистящ\w*\s+средств|таблетк\w*\s+для\s+посудомоеч|отбеливател"
    r")",
    re.IGNORECASE,
)

_PRIORITY_GIFT_RE = re.compile(
    r"("
    r"наушник|tws|колонк|саундбар|повербанк|пауэрбанк|powerbank|"
    r"алиса|яндекс\s+станци|умн\w*\s+(?:дом|ламп|розетк|часы)|"
    r"парфюм|духи|туалетн\w*\s+вод|фен\b|стайлер|плойк|бьюти|косметик|массажер|массажёр|ирригатор|"
    r"кофеварк|кофемолк|турк|тостер|блендер|аэрогриль|отпаривател|увлажнител|чайник\s+электрич|"
    r"геймер|игров\w*\s+(?:мыш|клавиатур|гарнитур|коврик)|механическ\w*\s+клавиатур|беспроводн\w*\s+мыш|"
    r"настольн\w*\s+игр|конструктор|lego|лего|подарочн\w*\s+набор|термокружк|термос|плед\b"
    r")",
    re.IGNORECASE,
)

_FONT_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Bold.ttf",
    "/usr/share/fonts/truetype/roboto/Roboto-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
_FONT_REGULAR_CANDIDATES = (
    "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Regular.ttf",
    "/usr/share/fonts/truetype/roboto/Roboto-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


@dataclass(frozen=True)
class NewYearSlot:
    slot_id: int
    hour: int
    minute: int
    max_price: int
    title: str
    queries: tuple[str, ...]


NEW_YEAR_SLOTS: tuple[NewYearSlot, ...] = (
    NewYearSlot(
        slot_id=1,
        hour=11,
        minute=0,
        max_price=1000,
        title="Подарки до 1 000 ₽",
        queries=(
            "подарочный набор косметики",
            "термокружка подарок",
            "настольная игра",
            "подарочный набор уход",
            "беспроводные наушники tws",
        ),
    ),
    NewYearSlot(
        slot_id=2,
        hour=15,
        minute=0,
        max_price=3000,
        title="Подарки до 3 000 ₽",
        queries=(
            "беспроводные наушники tws",
            "повербанк быстрая зарядка",
            "игровая мышь беспроводная",
            "настольная игра конструктор",
            "парфюм подарочный набор",
            "умная розетка лампа умный дом",
        ),
    ),
    NewYearSlot(
        slot_id=3,
        hour=19,
        minute=0,
        max_price=5000,
        title="Подарки до 5 000 ₽",
        queries=(
            "яндекс станция алиса",
            "портативная колонка беспроводная",
            "фен стайлер для волос",
            "кофеварка для дома",
            "механическая клавиатура игровая",
            "игровая гарнитура беспроводная",
            "отпариватель ручной для одежды",
        ),
    ),
)


def is_gift_suitable(title: str, category: str = "") -> bool:
    """Отсекает неподарочные категории (стройинструмент, нивелиры, автозапчасти, корма, бытовая химия)."""
    text = f"{title or ''} {category or ''}".strip()
    if not text:
        return False
    return _NON_GIFT_RE.search(text) is None


def score_ny_gift(deal: DealCandidate) -> float:
    """Скоринг новогодних подарков: скидка + партнёрская ставка + рейтинг + отзывы + приоритет категории."""
    rew_rub = deal.effective_reward_rub or 0.0
    rew_pct = deal.effective_reward_pct or 0.0
    rating_bonus = max(0.0, (deal.rating - 4.4)) * 80.0
    reviews_bonus = math.log1p(max(0, deal.reviews_count)) * 12.0
    priority_bonus = 40.0 if _PRIORITY_GIFT_RE.search(f"{deal.title} {deal.category}") else 0.0
    return round(
        deal.discount_pct * 2.5
        + rew_rub * 0.45
        + rew_pct * 6.0
        + rating_bonus
        + reviews_bonus
        + priority_bonus,
        2,
    )


def resolve_ny_audio_file(audio_file: str | Path | None = None) -> Path | None:
    """Ищет реальный аудиофайл (аргумент -> NY_VIDEO_AUDIO_FILE -> assets/bg_music.mp3); иначе None."""
    candidates: list[Path] = []
    if audio_file:
        candidates.append(Path(str(audio_file).strip()))
    env_audio = os.getenv("NY_VIDEO_AUDIO_FILE", "").strip()
    if env_audio:
        candidates.append(Path(env_audio))
    candidates.append(NY_DEFAULT_AUDIO_PATH)

    for path in candidates:
        if path.is_file() and path.stat().st_size > 0:
            return path
    return None


def _resolve_tz(tz_name: str) -> ZoneInfo | timezone:
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return timezone.utc


def _to_local_dt(now_local: datetime | None, tz_name: str) -> datetime:
    tz = _resolve_tz(tz_name)
    if now_local is None:
        return datetime.now(tz)
    if now_local.tzinfo is None:
        return now_local.replace(tzinfo=tz)
    return now_local.astimezone(tz)


def is_new_year_period(now_local: datetime | None = None, tz_name: str = "Europe/Moscow") -> bool:
    """Возвращает True строго с 21.12.2026 по 30.12.2026 включительно по МСК (с 31.12 — False)."""
    local_dt = _to_local_dt(now_local, tz_name)
    return NY_START_DATE <= local_dt.date() <= NY_END_DATE


def is_valid_cc_link(url: str) -> bool:
    low = (url or "").strip().lower()
    return "/cc/" in low or "ya.cc/" in low or "yandex.cc/" in low


def _active_promo_code(db: Database, config: Config) -> str:
    try:
        val = (db.get_setting("active_promo_code") or "").strip()
        if val:
            return val
    except Exception:
        pass
    return (config.default_promo_code or "").strip()


async def run_new_year_slot(
    bot: Any,
    db: Database,
    config: Config,
    affiliate: Any,
    slot: NewYearSlot,
    *,
    now_local: datetime | None = None,
    deals_fn: Callable[..., Awaitable[list[DealCandidate]]] | None = None,
    build_post_fn: Callable[..., Awaitable[int | None]] | None = None,
    send_content_fn: Callable[..., Awaitable[Any]] | None = None,
    preview_fn: Callable[..., Awaitable[Any]] | None = None,
) -> list[int]:
    """Выполняет один предновогодний слот (11:00 / 15:00 / 19:00 МСК) с проверкой дат, дедупа, /cc/ и лимита."""
    current_local = _to_local_dt(now_local, config.timezone)
    if not is_new_year_period(current_local, config.timezone):
        logger.debug("Новогодний слот #%s пропущен: вне периода 21–30.12.2026", slot.slot_id)
        return []

    published_today = db.count_published_today(config.timezone)
    if published_today >= config.max_posts_per_day:
        logger.info(
            "Новогодний слот #%s пропущен: дневной лимит исчерпан (%s/%s)",
            slot.slot_id,
            published_today,
            config.max_posts_per_day,
        )
        return []

    remaining = max(0, config.max_posts_per_day - published_today)
    target_posts = min(remaining, 2 if config.max_posts_per_day >= 6 else 1)
    if target_posts <= 0:
        return []

    slot_config = replace(
        config,
        deal_max_price=slot.max_price,
        min_rating=max(config.min_rating, NY_MIN_RATING),
        min_reviews=max(config.min_reviews, NY_MIN_REVIEWS),
    )
    finder = deals_fn or find_best_deals
    if deals_fn is None:
        deals = await finder(
            slot_config,
            db,
            limit=target_posts * 2,
            queries=list(slot.queries),
            affiliate=affiliate,
        )
    else:
        deals = await finder(slot_config, db, limit=target_posts * 2, queries=list(slot.queries))

    if not deals:
        logger.info("Новогодний слот #%s (%s): подходящие товары не найдены", slot.slot_id, slot.title)
        return []

    filtered_deals: list[DealCandidate] = []
    for deal in deals:
        if not is_gift_suitable(deal.title, deal.category):
            logger.info("Новогодний слот #%s: пропуск неподарочного товара '%s'", slot.slot_id, deal.title[:50])
            continue
        if deal.rating < slot_config.min_rating:
            logger.info(
                "Новогодний слот #%s: пропуск '%s' — рейтинг %.2f < %.2f",
                slot.slot_id,
                deal.title[:40],
                deal.rating,
                slot_config.min_rating,
            )
            continue
        if deal.reviews_count < slot_config.min_reviews:
            logger.info(
                "Новогодний слот #%s: пропуск '%s' — отзывов %s < %s",
                slot.slot_id,
                deal.title[:40],
                deal.reviews_count,
                slot_config.min_reviews,
            )
            continue
        filtered_deals.append(deal)

    if not filtered_deals:
        logger.info("Новогодний слот #%s (%s): после фильтра подарков кандидатов не осталось", slot.slot_id, slot.title)
        return []

    filtered_deals.sort(key=score_ny_gift, reverse=True)
    deals = filtered_deals

    if build_post_fn is None or send_content_fn is None or preview_fn is None:
        import bot as bot_module

        build_post_fn = build_post_fn or bot_module.build_and_render_cozy_post
        send_content_fn = send_content_fn or bot_module.send_post_content
        preview_fn = preview_fn or bot_module.send_admin_preview

    created_ids: list[int] = []
    promo = _active_promo_code(db, slot_config)

    for deal in deals:
        if len(created_ids) >= target_posts:
            break
        if db.count_published_today(config.timezone) >= config.max_posts_per_day:
            logger.info("Новогодний слот #%s: достигнут дневной лимит постов", slot.slot_id)
            break

        if deal.price < slot_config.deal_min_price or deal.price > slot.max_price:
            logger.info(
                "Новогодний слот #%s: пропуск '%s' — цена %.0f ₽ вне [%.0f, %s]",
                slot.slot_id,
                deal.title[:40],
                deal.price,
                slot_config.deal_min_price,
                slot.max_price,
            )
            continue

        if db.is_product_seen(deal.normalized_key, days=slot_config.dedup_days) or db.find_duplicates(
            deal.normalized_key
        ):
            logger.info("Новогодний слот #%s: пропуск дубля '%s'", slot.slot_id, deal.normalized_key)
            continue

        post_id = await build_post_fn(
            db,
            slot_config,
            affiliate,
            deal.as_post_info(promo_code=promo),
            original_url=deal.url or f"https://market.yandex.ru/product/{deal.product_id}",
            normalized_key=deal.normalized_key,
            affiliate_url=deal.affiliate_url,
            erid=deal.erid,
            price_check_status=PRICE_CHECK_VERIFIED,
            verified_discount_pct=deal.discount_pct,
            user_note=f"{NY_USER_NOTE_PREFIX}slot_{slot.slot_id}",
            require_photo=True,
            require_cc_link=True,
        )
        if not post_id:
            continue

        post = db.get_post(post_id)
        if not post:
            continue

        if not is_valid_cc_link(str(post.get("affiliate_url") or "")):
            logger.warning("Новогодний слот #%s: пост #%s отклонён без /cc/-ссылки", slot.slot_id, post_id)
            db.update_post(post_id, status="cancelled", blocked_reason="нет /cc/ ссылки")
            continue

        if slot_config.auto_publish:
            status = await publish_post(bot, db, slot_config, post, send_content_fn)
            if status != "published":
                await preview_fn(bot, slot_config.admin_telegram_id, post)
        else:
            await preview_fn(bot, slot_config.admin_telegram_id, post)

        created_ids.append(post_id)

    return created_ids


def collect_daily_ny_items(
    db: Database,
    tz_name: str = "Europe/Moscow",
    *,
    min_items: int = 3,
    max_items: int = 5,
    now_local: datetime | None = None,
) -> list[dict[str, Any]]:
    """Собирает 3–5 опубликованных за день новогодних товаров (с фото и ценой)."""
    ny_posts = db.list_published_today_posts(
        tz_name,
        user_note_prefix=NY_USER_NOTE_PREFIX,
        now_local=now_local,
    )
    items: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    def _append_valid(rows: list[dict[str, Any]]) -> None:
        for row in rows:
            pid = int(row.get("id") or 0)
            if pid in seen_ids:
                continue
            has_photo = bool((row.get("photo_ref") or "").strip() or (row.get("photo_url") or "").strip())
            has_price = bool(str(row.get("price") or "").strip())
            if not (has_photo and has_price):
                continue
            if not is_gift_suitable(str(row.get("title") or "")):
                continue
            seen_ids.add(pid)
            items.append(row)
            if len(items) >= max_items:
                return

    _append_valid(ny_posts)
    if len(items) < min_items:
        all_today = db.list_published_today_posts(tz_name, now_local=now_local)
        _append_valid(all_today)

    return items[:max_items]


def format_price_label(raw_price: Any) -> str:
    """Форматирует цену вида '1990' -> '1 990 ₽'."""
    text = str(raw_price or "").strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if not digits:
        return text if "₽" in text else f"{text} ₽".strip()
    value = int(digits)
    return f"{value:,}".replace(",", " ") + " ₽"


def _load_pil_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _FONT_BOLD_CANDIDATES if bold else _FONT_REGULAR_CANDIDATES
    for path in (*candidates, *_FONT_REGULAR_CANDIDATES):
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def extract_clean_product_image(img: Image.Image) -> Image.Image:
    """Вырезает чистое левое фото товара, если передана рендер-карточка карусели (840px из card_renderer)."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    if w == 840 and h > 850:
        # Проверяем вертикальный зазор карусели (pad=16, left_w=582 -> x=598..610)
        gap_samples = [rgb.getpixel((603, y)) for y in range(120, min(700, h), 40)]
        is_carousel = all(r >= 245 and g >= 245 and b >= 245 for (r, g, b) in gap_samples)
        if is_carousel:
            return rgb.crop((16, 16, 16 + 582, 16 + 780))
        return rgb.crop((16, 16, 840 - 16, min(h, 16 + 820)))
    return rgb


_DANGLING_WORDS = frozenset(
    {
        "и", "в", "с", "к", "о", "у", "а", "но", "по", "на", "от", "до",
        "из", "за", "со", "во", "для", "при", "без", "под", "над", "про",
        "или", "как", "что", "чтобы", "среди", "между",
    }
)


def find_unsupported_glyphs(
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    text: str,
) -> list[str]:
    """Возвращает уникальные непробельные символы, отсутствующие в шрифте (совпадающие с .notdef)."""
    try:
        missing_mask = bytes(font.getmask("\uffff"))
    except Exception:
        return []
    unsupported: list[str] = []
    seen: set[str] = set()
    for ch in text or "":
        if ch.isspace() or ch in seen:
            continue
        seen.add(ch)
        try:
            glyph_mask = bytes(font.getmask(ch))
        except Exception:
            unsupported.append(ch)
            continue
        if not glyph_mask or glyph_mask == missing_mask:
            unsupported.append(ch)
    return unsupported


def clean_short_video_title(title: str, max_chars: int = 58) -> str:
    """Сокращает длинное название с маркетплейса до чистого вида (бренд + суть товара) по границам слов."""
    clean = re.sub(r"\s+", " ", (title or "").strip())
    if not clean:
        return ""
    if len(clean) <= max_chars:
        return clean.rstrip(" ,;:-–—(/")

    # Если есть перечисление характеристик через запятую — берём основную часть до первой/второй запятой
    parts = [p.strip() for p in clean.split(",") if p.strip()]
    if len(parts) > 1:
        head = parts[0]
        if len(head) >= 16 and len(head) <= max_chars:
            if len(parts) >= 2 and len(f"{head}, {parts[1]}") <= max_chars:
                return f"{head}, {parts[1]}".rstrip(" ,;:-–—(/")
            return head.rstrip(" ,;:-–—(/")
        clean = parts[0]

    words = clean.split()
    kept: list[str] = []
    for word in words:
        candidate = " ".join((*kept, word))
        if len(candidate) <= max_chars or not kept:
            kept.append(word)
        else:
            break
    while kept and kept[-1].rstrip(" ,;:-–—(/").lower() in _DANGLING_WORDS:
        kept.pop()
    result = " ".join(kept).rstrip(" ,;:-–—(/")
    return result or words[0]


def _wrap_text_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 2,
) -> list[str]:
    words = [w for w in (text or "").strip().split() if w]
    if not words:
        return []

    def _fits(s: str) -> bool:
        bbox = draw.textbbox((0, 0), s, font=font)
        return (bbox[2] - bbox[0]) <= max_width

    lines: list[str] = []
    idx = 0
    while idx < len(words) and len(lines) < max_lines:
        is_last = len(lines) == max_lines - 1
        current_words: list[str] = []
        while idx < len(words):
            cand_words = [*current_words, words[idx]]
            if _fits(" ".join(cand_words)) or not current_words:
                current_words = cand_words
                idx += 1
            else:
                break
        if is_last and idx < len(words):
            # Убираем целые слова, висячие предлоги и пунктуацию перед многоточием
            while current_words:
                while len(current_words) > 1 and (
                    current_words[-1].rstrip(" ,;:-–—(/").lower() in _DANGLING_WORDS
                ):
                    current_words.pop()
                trimmed = " ".join(current_words).rstrip(" ,;:-–—(/")
                if not trimmed:
                    current_words.pop()
                    continue
                candidate = f"{trimmed}…"
                if _fits(candidate) or len(current_words) == 1:
                    lines.append(candidate)
                    break
                current_words.pop()
        else:
            line = " ".join(current_words).rstrip(" ,;:-–—(/") if is_last else " ".join(current_words)
            if line:
                lines.append(line)
    return lines[:max_lines]


def _render_slide_assets(
    src_image_path: Path,
    price_text: str,
    title_text: str,
    work_dir: Path,
    idx: int,
    *,
    total_items: int = 1,
) -> tuple[Path, Path, Path]:
    """Готовит 3 слоя для слайда 1080x1920: размытый фон, cover-кроп карточки (для зума) и RGBA-оверлей."""
    with Image.open(src_image_path) as raw_img:
        clean_img = extract_clean_product_image(raw_img)

    # 1. Размытый и слегка затемнённый фон 1080x1920 без чёрных полос
    bg = ImageOps.fit(clean_img, (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), method=Image.Resampling.LANCZOS)
    bg = bg.filter(ImageFilter.GaussianBlur(radius=38))
    bg = ImageEnhance.Brightness(bg).enhance(0.42)
    bg_path = work_dir / f"slide_bg_{idx}.png"
    bg.save(bg_path, format="PNG")

    # 2. Карточка товара 780x960 с cover-кропом (без белых полей по бокам) для плавного Ken Burns зума
    card_w = 780
    card_h = 960
    card_raw = ImageOps.fit(
        clean_img,
        (card_w, card_h),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )
    card_raw_path = work_dir / f"slide_card_{idx}.png"
    card_raw.save(card_raw_path, format="PNG")

    # 3. Оверлей 1080x1920 RGBA: скруглённая рамка-тень вокруг карточки + верхний бейдж + нижняя плашка Маркета
    overlay = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (0, 0, 0, 0))
    card_x = (NY_VIDEO_WIDTH - card_w) // 2
    card_y = 260
    radius = 36

    # Мягкая тень вокруг области карточки
    shadow = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow)
    shadow_draw.rounded_rectangle(
        (card_x - 4, card_y + 12, card_x + card_w + 4, card_y + card_h + 18),
        radius=radius + 4,
        fill=(0, 0, 0, 140),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=22))
    # Вырезаем внутренность карточки, чтобы тень не затемняла фото
    hole_mask = Image.new("L", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), 255)
    ImageDraw.Draw(hole_mask).rounded_rectangle(
        (card_x, card_y, card_x + card_w, card_y + card_h),
        radius=radius,
        fill=0,
    )
    shadow.putalpha(Image.composite(shadow.getchannel("A"), Image.new("L", shadow.size, 0), hole_mask))
    overlay = Image.alpha_composite(overlay, shadow)

    # Маска-рамка поверх углов карточки (чтобы при Ken Burns зуме углы оставались скруглёнными)
    corner_bg = bg.convert("RGBA")
    corner_mask = Image.new("L", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), 0)
    cd = ImageDraw.Draw(corner_mask)
    cd.rectangle((card_x, card_y, card_x + card_w, card_y + card_h), fill=255)
    cd.rounded_rectangle((card_x, card_y, card_x + card_w, card_y + card_h), radius=radius, fill=0)
    corner_patch = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (0, 0, 0, 0))
    corner_patch.paste(corner_bg, (0, 0), corner_mask)
    overlay = Image.alpha_composite(overlay, corner_patch)

    draw = ImageDraw.Draw(overlay)
    # Тонкая светлая обводка карточки
    draw.rounded_rectangle(
        (card_x, card_y, card_x + card_w, card_y + card_h),
        radius=radius,
        outline=(255, 255, 255, 90),
        width=3,
    )

    # Верхний компактный бейдж с индикатором слайда (1 / N)
    badge_font = _load_pil_font(34, bold=True)
    badge_text = f"{NY_VIDEO_HEADER} · {idx + 1} / {max(1, total_items)}"
    bb = draw.textbbox((0, 0), badge_text, font=badge_font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    bx0 = (NY_VIDEO_WIDTH - (tw + 84)) // 2
    by0 = 128
    bx1 = bx0 + tw + 84
    by1 = by0 + th + 40
    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=34, fill=(18, 22, 34, 215), outline=(255, 204, 0, 190), width=3)
    # Небольшой золотой новогодний акцент
    draw.ellipse((bx0 + 24, (by0 + by1) // 2 - 8, bx0 + 40, (by0 + by1) // 2 + 8), fill=(255, 204, 0, 255))
    draw.text((bx0 + 56, by0 + 17), badge_text, font=badge_font, fill=(255, 255, 255, 255))

    # Нижняя скруглённая плашка в стиле Яндекс Маркета (отступ снизу ~260px -> низ плашки на y=1660)
    pill_margin_x = 80
    pill_x0 = pill_margin_x
    pill_x1 = NY_VIDEO_WIDTH - pill_margin_x
    pill_bottom = NY_VIDEO_HEIGHT - 260
    price_font = _load_pil_font(66, bold=True)
    title_font = _load_pil_font(36, bold=True)
    short_video_title = clean_short_video_title(title_text)
    title_lines = _wrap_text_lines(draw, short_video_title, title_font, (pill_x1 - pill_x0) - 64, max_lines=2)

    line_h = 46
    pill_h = 112 + (len(title_lines) * line_h + 10 if title_lines else 0)
    pill_y0 = pill_bottom - pill_h
    draw.rounded_rectangle(
        (pill_x0, pill_y0, pill_x1, pill_bottom),
        radius=36,
        fill=(255, 204, 0, 248),
        outline=(255, 232, 120, 255),
        width=3,
    )

    formatted_price = format_price_label(price_text)
    pb = draw.textbbox((0, 0), formatted_price, font=price_font)
    pw = pb[2] - pb[0]
    draw.text(((NY_VIDEO_WIDTH - pw) // 2, pill_y0 + 22), formatted_price, font=price_font, fill=(22, 22, 24, 255))

    for li, line in enumerate(title_lines):
        lb = draw.textbbox((0, 0), line, font=title_font)
        lw = lb[2] - lb[0]
        draw.text(
            ((NY_VIDEO_WIDTH - lw) // 2, pill_y0 + 104 + li * line_h),
            line,
            font=title_font,
            fill=(34, 34, 38, 255),
        )

    overlay_path = work_dir / f"slide_overlay_{idx}.png"
    overlay.save(overlay_path, format="PNG")
    return bg_path, card_raw_path, overlay_path


def _render_final_cta_slide(
    first_bg_path: Path,
    channel_mention: str,
    work_dir: Path,
) -> Path:
    """Рендерит оформленный финальный слайд 1080x1920 с @lovec_ym и призывом."""
    with Image.open(first_bg_path) as base_bg:
        canvas = base_bg.convert("RGBA")

    # Мягкий градиентный тинт поверх размытого фона
    tint = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (16, 20, 36, 155))
    canvas = Image.alpha_composite(canvas, tint)
    draw = ImageDraw.Draw(canvas)

    # Центральная оформленная карточка
    card_x0, card_y0, card_x1, card_y1 = 84, 520, NY_VIDEO_WIDTH - 84, 1380
    draw.rounded_rectangle(
        (card_x0, card_y0, card_x1, card_y1),
        radius=48,
        fill=(22, 28, 46, 232),
        outline=(255, 204, 0, 210),
        width=4,
    )

    top_font = _load_pil_font(38, bold=True)
    head_font = _load_pil_font(58, bold=True)
    chan_font = _load_pil_font(66, bold=True)

    top_txt = NY_VIDEO_HEADER
    tb = draw.textbbox((0, 0), top_txt, font=top_font)
    draw.text(((NY_VIDEO_WIDTH - (tb[2] - tb[0])) // 2, card_y0 + 76), top_txt, font=top_font, fill=(255, 204, 0, 255))

    for idx, line in enumerate(("Все скидки и ссылки", "в Telegram")):
        hb = draw.textbbox((0, 0), line, font=head_font)
        draw.text(
            ((NY_VIDEO_WIDTH - (hb[2] - hb[0])) // 2, card_y0 + 190 + idx * 78),
            line,
            font=head_font,
            fill=(255, 255, 255, 255),
        )

    mention = (channel_mention or "@lovec_ym").strip()
    if not mention.startswith("@") and not mention.startswith("-"):
        mention = f"@{mention}"
    cta_label = mention

    btn_x0, btn_y0, btn_x1, btn_y1 = 148, card_y0 + 440, NY_VIDEO_WIDTH - 148, card_y0 + 610
    draw.rounded_rectangle((btn_x0, btn_y0, btn_x1, btn_y1), radius=40, fill=(255, 204, 0, 255))
    cb = draw.textbbox((0, 0), cta_label, font=chan_font)
    cw, ch = cb[2] - cb[0], cb[3] - cb[1]
    draw.text(
        ((NY_VIDEO_WIDTH - cw) // 2, btn_y0 + (btn_y1 - btn_y0 - ch) // 2 - 8),
        cta_label,
        font=chan_font,
        fill=(22, 22, 24, 255),
    )

    hint_font = _load_pil_font(34, bold=False)
    hint_txt = "Ежедневные подборки выгодных подарков"
    hb2 = draw.textbbox((0, 0), hint_txt, font=hint_font)
    draw.text(
        ((NY_VIDEO_WIDTH - (hb2[2] - hb2[0])) // 2, card_y0 + 690),
        hint_txt,
        font=hint_font,
        fill=(198, 208, 228, 255),
    )

    cta_path = work_dir / "slide_final_cta.png"
    canvas.convert("RGB").save(cta_path, format="PNG")
    return cta_path


def resolve_cyrillic_font() -> str:
    """Возвращает путь к системному шрифту с поддержкой кириллицы (или пустую строку)."""
    for candidate in (*_FONT_BOLD_CANDIDATES, *_FONT_REGULAR_CANDIDATES):
        if Path(candidate).is_file():
            return candidate
    return ""


def build_ffmpeg_slideshow_command(
    image_paths: list[Path],
    prices: list[str],
    output_path: Path,
    *,
    work_dir: Path,
    channel_mention: str,
    titles: list[str] | None = None,
    font_path: str = "",
    audio_file: str | Path | None = None,
) -> list[str]:
    """Собирает команду ffmpeg для вертикального Shorts/Reels слайдшоу 1080x1920 (12–15 сек)."""
    if not image_paths or len(image_paths) != len(prices):
        raise ValueError("image_paths и prices должны быть непустыми и одинаковой длины")

    resolved_titles = titles if titles and len(titles) == len(image_paths) else [""] * len(image_paths)
    n_products = len(image_paths)
    xfade_dur = NY_TRANSITION_DURATION
    cta_dur = NY_CTA_DURATION
    target_total = 13.5
    # total = n_products * slide_dur + cta_dur - n_products * xfade_dur
    slide_dur = round((target_total - cta_dur + n_products * xfade_dur) / n_products, 2)
    slide_frames = max(25, int(round(slide_dur * NY_VIDEO_FPS)))

    cmd: list[str] = ["ffmpeg", "-y"]
    filter_parts: list[str] = []
    input_idx = 0
    first_bg_path: Path | None = None

    for idx, (img_path, price, title) in enumerate(zip(image_paths, prices, resolved_titles)):
        bg_path, card_path, overlay_path = _render_slide_assets(
            img_path,
            price,
            title,
            work_dir,
            idx,
            total_items=n_products,
        )
        if first_bg_path is None:
            first_bg_path = bg_path

        bg_in = input_idx
        card_in = input_idx + 1
        ov_in = input_idx + 2
        input_idx += 3

        cmd.extend(["-loop", "1", "-t", f"{slide_dur:.2f}", "-i", str(bg_path)])
        cmd.extend(["-i", str(card_path)])
        cmd.extend(["-loop", "1", "-t", f"{slide_dur:.2f}", "-i", str(overlay_path)])

        # Плавный Ken Burns зум ~4% на cover-кроп карточке товара 780x960 + наложение оверлея
        filter_parts.append(
            f"[{card_in}:v]scale=1560:1920,"
            f"zoompan=z='1+0.04*on/{slide_frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={slide_frames}:s=780x960:fps={NY_VIDEO_FPS}[cz{idx}]"
        )
        filter_parts.append(f"[{bg_in}:v][cz{idx}]overlay=(W-w)/2:260:shortest=1[cb{idx}]")
        filter_parts.append(
            f"[cb{idx}][{ov_in}:v]overlay=0:0:shortest=1,fps={NY_VIDEO_FPS},setsar=1,format=yuv420p[v{idx}]"
        )

    assert first_bg_path is not None
    cta_path = _render_final_cta_slide(first_bg_path, channel_mention or "@lovec_ym", work_dir)
    cta_in = input_idx
    input_idx += 1
    cmd.extend(["-loop", "1", "-t", f"{cta_dur:.2f}", "-i", str(cta_path)])
    filter_parts.append(f"[{cta_in}:v]fps={NY_VIDEO_FPS},setsar=1,format=yuv420p[v{n_products}]")

    total_dur = round(n_products * slide_dur + cta_dur - n_products * xfade_dur, 2)
    fade_out_st = max(0.0, round(total_dur - 1.2, 2))
    resolved_audio = resolve_ny_audio_file(audio_file)
    audio_in: int | None = None
    if resolved_audio is not None:
        audio_in = input_idx
        cmd.extend(["-stream_loop", "-1", "-t", f"{total_dur:.2f}", "-i", str(resolved_audio)])

    prev_label = "v0"
    total_slides = n_products + 1
    for idx in range(1, total_slides):
        offset = round(idx * (slide_dur - xfade_dur), 2)
        out_label = "vout" if idx == total_slides - 1 else f"xf{idx}"
        filter_parts.append(
            f"[{prev_label}][v{idx}]xfade=transition=slideleft:duration={xfade_dur:.2f}:offset={offset:.2f}[{out_label}]"
        )
        prev_label = out_label

    if audio_in is not None:
        filter_parts.append(
            f"[{audio_in}:a]volume=0.18,afade=t=in:st=0:d=0.8,afade=t=out:st={fade_out_st:.2f}:d=1.2[aout]"
        )

    cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", "[vout]"])
    if audio_in is not None:
        cmd.extend(
            [
                "-map",
                "[aout]",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-r",
                str(NY_VIDEO_FPS),
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-shortest",
                str(output_path),
            ]
        )
    else:
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-r",
                str(NY_VIDEO_FPS),
                "-an",
                str(output_path),
            ]
        )
    return cmd


async def _prepare_slide_images(
    items: list[dict[str, Any]],
    work_dir: Path,
    direct: bool = True,
) -> tuple[list[Path], list[str], list[str]]:
    image_paths: list[Path] = []
    prices: list[str] = []
    titles: list[str] = []

    for idx, item in enumerate(items):
        dest = work_dir / f"slide_src_{idx}.png"
        photo_url = str(item.get("photo_url") or "").strip()
        photo_ref = str(item.get("photo_ref") or "").strip()
        raw_bytes: bytes | None = None

        # Приоритет 1: прямой URL чистой картинки товара (без соседних карточек карусели)
        if photo_url.startswith(("http://", "https://")):
            downloaded = await download_product_images([photo_url], max_images=1, direct=direct)
            if downloaded:
                raw_bytes = downloaded[0]

        # Приоритет 2: локальный photo_ref (или URL) с автообрезкой левой карточки при необходимости
        if raw_bytes is None and photo_ref:
            if Path(photo_ref).is_file():
                raw_bytes = Path(photo_ref).read_bytes()
            elif photo_ref.startswith(("http://", "https://")):
                downloaded = await download_product_images([photo_ref], max_images=1, direct=direct)
                if downloaded:
                    raw_bytes = downloaded[0]

        if not raw_bytes:
            continue

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                clean = extract_clean_product_image(img)
                clean.save(dest, format="PNG")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось декодировать фото для слайда #%s: %s", idx, exc)
            continue

        image_paths.append(dest)
        prices.append(str(item.get("price") or ""))
        titles.append(str(item.get("title") or ""))

    return image_paths, prices, titles


def _run_ffmpeg_sync(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg exited with {proc.returncode}: {proc.stderr[-600:]}")


async def crosspost_daily_ny_video(
    video_path: Path,
    date_key: str,
    db: Database,
    config: Config,
    *,
    title: str = "",
    dry_run: bool = False,
    yt_upload_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    vk_upload_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Изолированный кросспостинг MP4 в YouTube Shorts и VK Клипы с записью ID в SQLite."""
    results: dict[str, dict[str, Any]] = {}
    channel_mention = config.channel_id or "@lovec_ym"
    video_title = title or f"{NY_VIDEO_HEADER} ({date_key})"

    # 1. YouTube Shorts
    if not dry_run and db.has_video_uploaded(date_key, "youtube"):
        results["youtube"] = {"status": "duplicate", "platform": "youtube"}
    else:
        try:
            yt_fn = yt_upload_fn or upload_youtube_short
            yt_res = await yt_fn(
                video_path,
                title=video_title,
                channel_mention=channel_mention,
                client_id=getattr(config, "youtube_client_id", ""),
                client_secret=getattr(config, "youtube_client_secret", ""),
                refresh_token=getattr(config, "youtube_refresh_token", ""),
                dry_run=dry_run,
            )
            results["youtube"] = yt_res
            if yt_res.get("status") == "uploaded":
                db.record_video_upload(
                    date_key,
                    "youtube",
                    "uploaded",
                    external_id=str(yt_res.get("id") or ""),
                    external_url=str(yt_res.get("url") or ""),
                )
        except Exception as exc:  # noqa: BLE001 — ошибка YouTube не ломает VK и бота
            logger.warning("Ошибка загрузки ролика %s в YouTube Shorts: %s", date_key, exc)
            db.record_video_upload(date_key, "youtube", "failed", error_text=str(exc)[:500])
            results["youtube"] = {"status": "failed", "platform": "youtube", "error": str(exc)}

    # 2. VK Клипы
    if not dry_run and db.has_video_uploaded(date_key, "vk_clips"):
        results["vk_clips"] = {"status": "duplicate", "platform": "vk_clips"}
    else:
        try:
            vk_fn = vk_upload_fn or upload_vk_clip
            vk_res = await vk_fn(
                video_path,
                title=video_title,
                channel_mention=channel_mention,
                token=getattr(config, "vk_clips_token", ""),
                group_id=getattr(config, "vk_group_id", ""),
                dry_run=dry_run,
            )
            results["vk_clips"] = vk_res
            if vk_res.get("status") == "uploaded":
                db.record_video_upload(
                    date_key,
                    "vk_clips",
                    "uploaded",
                    external_id=str(vk_res.get("id") or ""),
                    external_url=str(vk_res.get("url") or ""),
                )
        except Exception as exc:  # noqa: BLE001 — ошибка VK не ломает YouTube и бота
            logger.warning("Ошибка загрузки ролика %s в VK Клипы: %s", date_key, exc)
            db.record_video_upload(date_key, "vk_clips", "failed", error_text=str(exc)[:500])
            results["vk_clips"] = {"status": "failed", "platform": "vk_clips", "error": str(exc)}

    return results


async def run_daily_ny_video_job(
    bot: Any,
    db: Database,
    config: Config,
    *,
    now_local: datetime | None = None,
    min_items: int = 3,
    max_items: int = 5,
    render_fn: Callable[[list[str]], Awaitable[None]] | None = None,
) -> bool:
    """Рендерит и отправляет админу в ЛС вертикальный MP4 за день (1 раз в день, 21–30.12.2026)."""
    current_local = _to_local_dt(now_local, config.timezone)
    if not is_new_year_period(current_local, config.timezone):
        logger.debug("Новогодний ролик пропущен: вне периода 21–30.12.2026")
        return False

    date_key = current_local.strftime("%Y-%m-%d")
    if db.has_ny_video_sent(date_key):
        logger.info("Новогодний ролик за %s уже отправлен, пропуск", date_key)
        return False

    items = collect_daily_ny_items(
        db,
        config.timezone,
        min_items=min_items,
        max_items=max_items,
        now_local=current_local,
    )
    if len(items) < min_items:
        logger.info(
            "Новогодний ролик за %s не собран: недостаточно опубликованных подборок (%s < %s)",
            date_key,
            len(items),
            min_items,
        )
        return False

    with tempfile.TemporaryDirectory(prefix="ny_video_") as tmpdir:
        work_dir = Path(tmpdir)
        image_paths, prices, titles = await _prepare_slide_images(
            items, work_dir, direct=getattr(config, "direct_image_download", True)
        )
        if len(image_paths) < min_items:
            logger.warning("Новогодний ролик за %s: удалось подготовить только %s фото", date_key, len(image_paths))
            return False

        output_path = work_dir / f"ny_gifts_{date_key}.mp4"
        cmd = build_ffmpeg_slideshow_command(
            image_paths,
            prices,
            output_path,
            work_dir=work_dir,
            channel_mention=config.channel_id or "@lovec_ym",
            titles=titles,
            font_path=resolve_cyrillic_font(),
            audio_file=getattr(config, "ny_video_audio_file", ""),
        )
        if render_fn is not None:
            await render_fn(cmd)
        else:
            await asyncio.to_thread(_run_ffmpeg_sync, cmd)

        if not output_path.is_file() or output_path.stat().st_size == 0:
            logger.error("Новогодний ролик за %s не создан или пустой", date_key)
            return False

        attempts = max(1, int(getattr(config, "api_retry_attempts", 3)))
        backoff = max(0.0, float(getattr(config, "api_retry_backoff", 1.0)))
        last_exc: Exception | None = None
        caption = (
            f"🎄 <b>{NY_VIDEO_HEADER}</b> ({date_key})\n"
            f"Собрано товаров: {len(image_paths)} | Канал: {html.escape(config.channel_id or '@lovec_ym')}"
        )

        for attempt in range(1, attempts + 1):
            try:
                await bot.send_video(
                    chat_id=config.admin_telegram_id,
                    video=FSInputFile(str(output_path)),
                    caption=caption,
                    parse_mode="HTML",
                    width=NY_VIDEO_WIDTH,
                    height=NY_VIDEO_HEIGHT,
                    supports_streaming=True,
                )
                db.mark_ny_video_sent(date_key)
                logger.info("Новогодний ролик за %s отправлен админу (попытка %s)", date_key, attempt)
                try:
                    await crosspost_daily_ny_video(
                        output_path,
                        date_key,
                        db,
                        config,
                        title=f"{NY_VIDEO_HEADER} ({date_key})",
                    )
                except Exception as xp_exc:  # noqa: BLE001
                    logger.warning("Ошибка кросспостинга ролика за %s: %s", date_key, xp_exc)
                return True
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                logger.warning(
                    "Ошибка отправки новогоднего ролика за %s (попытка %s/%s): %s",
                    date_key,
                    attempt,
                    attempts,
                    exc,
                )
                if attempt < attempts and backoff > 0:
                    await asyncio.sleep(backoff * attempt)

        await notify_admin(
            bot,
            config,
            f"❌ Не удалось отправить новогодний ролик за {date_key} после {attempts} попыток: "
            f"<code>{html.escape(str(last_exc))}</code>",
            alert=True,
        )
        return False
