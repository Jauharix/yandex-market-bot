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
import shutil
import subprocess
import tempfile
import time
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from alerts import notify_admin
from card_renderer import download_product_images
from config import Config
from db import Database, utc_after_minutes
from deal_finder import DealCandidate, find_best_deals
from deal_guard import retry_with_backoff, verify_deal_before_publish
from market_research import PRICE_CHECK_VERIFIED
from publishing import publish_post
from vk_clips_uploader import sanitize_vk_error, upload_vk_clip
from youtube_uploader import _strip_urls, upload_youtube_short

logger = logging.getLogger("yanmarket_bot.new_year")

NY_START_DATE = date(2026, 12, 21)
NY_END_DATE = date(2026, 12, 29)
NY_USER_NOTE_PREFIX = "ny_2026:"
NY_VIDEO_HOUR = 20
NY_VIDEO_MINUTE = 0
NY_VIDEO_HEADER = "Топ подарков · Яндекс Маркет"
DAILY_VIDEO_HEADER = "Топ находок · Яндекс Маркет"
NY_VIDEO_HINT = "Ежедневные подборки выгодных подарков"
DAILY_VIDEO_HINT = "Ежедневные подборки выгодных находок"
VIDEO_RETRY_BACKOFF_MINUTES = (15, 45, 90)
NY_VIDEO_WIDTH = 1080
NY_VIDEO_HEIGHT = 1920
NY_VIDEO_FPS = 25
NY_TRANSITION_DURATION = 0.25
NY_HOOK_DURATION = 1.6
NY_CTA_DURATION = 2.7
NY_VIDEO_SAFE_LEFT = 72
NY_VIDEO_SAFE_RIGHT = 904
NY_VIDEO_SAFE_TOP = 206
NY_VIDEO_SAFE_BOTTOM = 1510
NY_CARD_W = 780
NY_CARD_H = 800
NY_CARD_X = 120
NY_CARD_Y = 304
NY_DEFAULT_AUDIO_PATH = Path("assets/bg_music.mp3")
NY_MIN_RATING = 4.7
NY_MIN_REVIEWS = 30
NY_MIN_PRICE = 700
NY_MAX_PRICE = 3500

_NON_GIFT_RE = re.compile(
    r"("
    r"стройматериал|нивелир|лазерн\w*\s+уровен|перфоратор|шуруповерт|шуруповёрт|"
    r"болгарк|ушм\b|сварочн|штроборез|бетономешалк|отбойный\s+молоток|плиткорез|"
    r"гайковерт|гайковёрт|бензопил|циркулярн\w*\s+пил|"
    r"электроинструмент|электропил|цепн\w*\s+пил|дрель\b|лобзик|рубанок|фрезер|реноватор|строительн\w*\s+фен|краскопульт|"
    r"сантехник|смесител|унитаз|сифон|гофр\w*\s+для|"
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
    r"омывател\w*\s+стек|незамерзайк|домкрат|буксировочн|пуско-?зарядн|\bавтошин|\bшины\b|щётк\w*\s+стеклоочистител|щетк\w*\s+стеклоочистител|"
    r"корм\s+для|наполнитель\s+для\s+(?:кош|туалет|лотк)|сухой\s+корм|влажный\s+корм|"
    r"бытов\w*\s+хими|стиральн\w*\s+порош|гель\s+для\s+стирки|кондиционер\s+для\s+белья|"
    r"чистящ\w*\s+средств|таблетк\w*\s+для\s+посудомоеч|отбеливател"
    r")",
    re.IGNORECASE,
)

_PRIORITY_GIFT_RE = re.compile(
    r"("
    r"плед\b|покрывал|подушк|аромасвеч|диффузор|свеч\w*\s+(?:аромат|подароч|соев)|"
    r"ночник|гирлянд|увлажнител|органайзер|ваз[аеуы]|светильник|декор|шкатулк|постельн\w*\s+бель|полотенц|халат|тапочк|"
    r"посуд|кружк|термокружк|термос|чайник|бокал|стакан|тарелк|сервиз|кастрюл|сковород|"
    r"кофеварк|кофемолк|турк|тостер|блендер|аэрогриль|френч-?пресс|заварник|менажниц|графин|кувшин|"
    r"фен\b|стайлер|плойк|выпрямител|бьюти|косметик|косметичк|зеркало\s+с\s+подсветк|"
    r"крем\b|сыворотк|маск\w*\s+для\s+лиц|патчи|парфюм|духи|туалетн\w*\s+вод|скраб|гель\s+для\s+душа|"
    r"бомбочк\w*\s+для\s+ванн|соль\s+для\s+ванн|массажер|массажёр|ирригатор|отпаривател|"
    r"новогодн|подарочн\w*\s+(?:набор|бокс)|бокс\s+подароч|адвент|елочн\w*\s+игруш|ёлочн\w*\s+игруш|набор\s+чая|подарок\s+(?:для\s+)?женщин"
    r")",
    re.IGNORECASE,
)

_FONT_BLACK_CANDIDATES = (
    "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Black.ttf",
    "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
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
        max_price=1800,
        title="Уют и подарки до 1 800 ₽",
        queries=(
            "новогодний подарочный набор косметики",
            "аромасвеча подарочная для дома",
            "термокружка подарочная",
            "плед уютный для дома",
            "набор кружек подарочный",
            "диффузор для дома ароматический",
        ),
    ),
    NewYearSlot(
        slot_id=2,
        hour=15,
        minute=0,
        max_price=2800,
        title="Посуда и уход до 2 800 ₽",
        queries=(
            "подарочный набор для ухода за кожей",
            "набор бокалов подарочный",
            "заварочный чайник стеклянный",
            "косметичка женская подарочная",
            "новогодний подарочный бокс для женщин",
            "набор полотенец подарочный",
        ),
    ),
    NewYearSlot(
        slot_id=3,
        hour=19,
        minute=0,
        max_price=3500,
        title="Красота и дом до 3 500 ₽",
        queries=(
            "фен для волос с ионизацией",
            "стайлер плойка для волос",
            "набор посуды для кухни",
            "увлажнитель воздуха для дома",
            "массажер для лица и тела",
            "зеркало для макияжа с подсветкой",
        ),
    ),
)


def is_gift_suitable(title: str, category: str = "") -> bool:
    """Отсекает неподарочные категории (строй/электроинструмент, ПК-периферия и комплектующие, автотовары, корма, химия)."""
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
    """Возвращает True строго с 21.12.2026 по 29.12.2026 включительно по МСК (с 30.12 — False)."""
    local_dt = _to_local_dt(now_local, tz_name)
    return NY_START_DATE <= local_dt.date() <= NY_END_DATE


def get_daily_video_copy(
    now_local: datetime | None = None,
    tz_name: str = "Europe/Moscow",
) -> tuple[str, str, str, bool]:
    """Возвращает (заголовок, эмодзи, подпись CTA, is_new_year) для ежедневного ролика."""
    if is_new_year_period(now_local, tz_name):
        return NY_VIDEO_HEADER, "🎄", NY_VIDEO_HINT, True
    return DAILY_VIDEO_HEADER, "🔥", DAILY_VIDEO_HINT, False


def save_video_to_outbox(
    src_path: Path,
    outbox_dir: str | Path,
    date_key: str,
    retention_days: int = 14,
    *,
    slot_key: str = "",
) -> Path:
    """Атомарно копирует готовый MP4 в outbox (lovec_ym_YYYY-MM-DD[_slotN].mp4) и чистит старые файлы."""
    outbox = Path(outbox_dir)
    outbox.mkdir(parents=True, exist_ok=True)
    stem = f"{date_key}_{slot_key}" if slot_key else date_key
    target = outbox / f"lovec_ym_{stem}.mp4"
    fd, tmp_name = tempfile.mkstemp(prefix=f".lovec_ym_{stem}_", suffix=".mp4.tmp", dir=str(outbox))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(src_path, tmp_path)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    if retention_days > 0:
        cutoff_ts = time.time() - (retention_days * 86400)
        for existing in outbox.glob("lovec_ym_*.mp4"):
            if existing == target:
                continue
            try:
                if existing.stat().st_mtime < cutoff_ts:
                    existing.unlink(missing_ok=True)
            except OSError:
                continue
    return target


def select_thematic_video_items(
    db: Database,
    config: Config,
    *,
    slot_index: int = 1,
    min_items: int = 3,
    max_items: int = 5,
    dedup_hours: int = 48,
    now_local: datetime | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Подбирает тематическую подборку для слота 1/2 с 48-часовой дедупликацией товаров."""
    current_local = _to_local_dt(now_local, config.timezone)
    _, _, _, is_ny = get_daily_video_copy(current_local, config.timezone)
    default_theme = NY_VIDEO_HEADER if is_ny else DAILY_VIDEO_HEADER

    raw_rows = db.list_recent_published_posts_for_video(hours=96, limit=50)
    eligible = [
        r for r in raw_rows
        if is_gift_suitable(str(r.get("title") or ""))
        and bool((r.get("photo_ref") or "").strip() or (r.get("photo_url") or "").strip())
        and bool(str(r.get("price") or "").strip())
    ]

    used_48h = db.get_recently_used_video_post_ids(hours=dedup_hours)
    pool = [r for r in eligible if int(r.get("id") or 0) not in used_48h]
    if len(pool) < min_items:
        used_today = db.get_recently_used_video_post_ids(hours=18)
        pool = [r for r in eligible if int(r.get("id") or 0) not in used_today]
    if len(pool) < min_items:
        return [], ""

    def _disc(it: dict[str, Any]) -> int:
        return int(resolve_item_metrics(it)["discount_pct"] or 0)

    def _price(it: dict[str, Any]) -> int:
        return int(resolve_item_metrics(it)["price"] or 0)

    buckets: dict[str, tuple[str, list[dict[str, Any]]]] = {
        "disc50": ("Скидки от −50% сегодня", [it for it in pool if _disc(it) >= 50]),
        "under1500": ("Топ до 1 500 ₽", [it for it in pool if 0 < _price(it) <= 1500]),
        "cozy_beauty": ("Уют и бьюти", [it for it in pool if _PRIORITY_GIFT_RE.search(str(it.get("title") or ""))]),
    }
    order = ("under1500", "cozy_beauty", "disc50") if int(slot_index) % 2 == 1 else ("disc50", "cozy_beauty", "under1500")
    for key in order:
        theme_label, items_list = buckets[key]
        if len(items_list) >= min_items:
            items_list.sort(key=_disc, reverse=True)
            return items_list[:max_items], theme_label

    pool.sort(key=_disc, reverse=True)
    return pool[:max_items], default_theme


_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_OLLAMA_LAST_WARN_TS = 0.0


async def generate_ollama_video_hook(
    config: Config,
    *,
    items_count: int,
    max_discount: int,
    max_price: int,
    theme_title: str = "",
    is_new_year: bool = False,
    timeout: float = 2.5,
    db: Database | None = None,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> str:
    """Генерирует короткий хук-заголовок (2 попытки Ollama -> мгновенный шаблонный fallback без тавтологии и URL)."""
    global _OLLAMA_LAST_WARN_TS
    if theme_title and theme_title not in (NY_VIDEO_HEADER, DAILY_VIDEO_HEADER):
        noun = "товаров" if "наход" in theme_title.lower() else "находок"
        if max_discount >= 20:
            fallback = f"{theme_title}: {items_count} {noun} со скидкой до −{int(max_discount)}% · Яндекс Маркет"
        else:
            fallback = f"{theme_title}: {items_count} {noun} · Яндекс Маркет"
    else:
        fallback = build_dynamic_video_title(
            items_count=items_count,
            max_discount=max_discount,
            max_price=max_price,
            is_new_year=is_new_year,
        )
    fallback = _strip_urls(fallback)[:86].strip()

    ollama_url = (getattr(config, "ollama_url", "") or "").strip().rstrip("/")
    ollama_model = (getattr(config, "ollama_model", "") or "qwen3:14b").strip()
    if not ollama_url:
        return fallback

    prompt = (
        "Придумай ОДИН короткий цепляющий заголовок на русском языке (до 70 символов, без кавычек, без ссылок, без доменов, без #shorts) "
        f"для вертикального ролика со скидками Яндекс Маркета. Тема: {theme_title or 'находки дня'}. "
        f"Товаров: {items_count}, максимальная скидка: {max_discount}%, потолок цены: {format_price_label(max_price)}. "
        "Верни только сам заголовок."
    )
    factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout))

    async def _call_ollama() -> str:
        async with factory() as client:
            resp = await client.post(
                f"{ollama_url}/api/generate",
                json={
                    "model": ollama_model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": 0.6, "num_predict": 48},
                },
                timeout=timeout,
            )
            resp.raise_for_status()
            return str((resp.json() or {}).get("response") or "")

    try:
        raw = await retry_with_backoff(
            _call_ollama,
            attempts=2,
            base_delay=0.3,
            jitter=0.1,
            label="ollama_hook",
            db=db,
            health_key="ollama",
        )
        cleaned = _THINK_TAG_RE.sub("", raw)
        cleaned = cleaned.replace("\n", " ").strip().strip("\"'«»`")
        cleaned = _strip_urls(re.sub(r"\s+", " ", cleaned)).strip()
        cleaned = re.sub(r"\s*#shorts\b", "", cleaned, flags=re.IGNORECASE).strip()
        if 12 <= len(cleaned) <= 84:
            return cleaned
    except Exception as exc:  # noqa: BLE001 — бесшумный fallback с rate-limit логом
        now_ts = time.monotonic()
        if now_ts - _OLLAMA_LAST_WARN_TS >= 1800.0:
            _OLLAMA_LAST_WARN_TS = now_ts
            logger.info("Ollama unavailable (%s), using template fallback", type(exc).__name__)
    return fallback


_INTERNAL_HOSTS = ("127.0.0.1", "localhost", "marketing_adroi", "host.docker.internal")


def build_digest_button_url(
    affiliate_url: str,
    config: Config,
    campaign_slug: str = "",
) -> str:
    """Возвращает безопасную HTTPS-ссылку для кнопки дайджеста (никогда internal/localhost)."""
    raw = (affiliate_url or "").strip()
    if not raw.lower().startswith("https://"):
        return ""
    if any(h in raw.lower() for h in _INTERNAL_HOSTS):
        return ""
    if not getattr(config, "adroi_track_digest_clicks", False):
        return raw
    base = (getattr(config, "adroi_public_base_url", "") or "").strip().rstrip("/")
    slug = (campaign_slug or "").strip()
    if not base.lower().startswith("https://") or any(h in base.lower() for h in _INTERNAL_HOSTS) or not slug:
        return raw
    # На текущем AdROI /r/<slug> редиректит на фиксированный targetUrl кампании и не принимает per-product URL,
    # поэтому сохраняем прямую партнёрскую ссылку ЯМ, чтобы не терять clid/vid/erid.
    return raw


def build_video_digest_message(
    items: list[dict[str, Any]],
    config: Config,
    *,
    now_local: datetime | None = None,
    campaign_slug: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Собирает закрепляемый дайджест «Товары из последнего видео (дд.мм)» с Inline-кнопками."""
    current_local = _to_local_dt(now_local, config.timezone)
    dd_mm = current_local.strftime("%d.%m")
    lines = [f"🔥 <b>Товары из последнего видео ({dd_mm})</b>", ""]
    kb_rows: list[list[InlineKeyboardButton]] = []

    for idx, item in enumerate(items[:5], start=1):
        meta = resolve_item_metrics(item)
        short_name = clean_short_video_title(str(item.get("title") or "Находка Яндекс Маркета"), max_chars=52)
        price_int = meta["price"]
        old_int = meta["old_price"]
        disc = meta["discount_pct"]
        rating = meta["rating"]

        price_lbl = format_price_label(price_int) if price_int else "Цена в карточке"
        if price_int and old_int and old_int > price_int:
            price_part = f"<s>{format_price_label(old_int)}</s> → <b>{price_lbl}</b>"
        else:
            price_part = f"<b>{price_lbl}</b>"
        if disc is not None and disc >= 15:
            price_part += f" (−{disc}%)"
        if rating is not None and rating > 0:
            price_part += f" · ★ {rating:.1f}"

        lines.append(f"{idx}. <b>{html.escape(short_name)}</b>")
        lines.append(f"   {price_part}")

        aff_url = str(item.get("affiliate_url") or item.get("original_url") or "").strip()
        btn_url = build_digest_button_url(aff_url, config, campaign_slug=campaign_slug)
        if btn_url:
            disc_suffix = f" (−{disc}%)" if (disc is not None and disc >= 15) else ""
            btn_text = f"{idx}. Забрать за {price_lbl}{disc_suffix}" if price_int else f"{idx}. Открыть товар"
            kb_rows.append([InlineKeyboardButton(text=btn_text[:64], url=btn_url)])

    lines.append("")
    lines.append("👇 Выбирай товар кнопкой ниже — ссылки прямые на Яндекс Маркет.")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


async def publish_or_update_video_digest(
    bot: Any,
    db: Database,
    config: Config,
    items: list[dict[str, Any]],
    *,
    now_local: datetime | None = None,
    preview_only: bool = False,
) -> int | None:
    """Публикует или обновляет единый закреплённый пост-дайджест (или превью строго в ЛС ADMIN_ID)."""
    if not items:
        return None
    text, markup = build_video_digest_message(items, config, now_local=now_local)

    if preview_only:
        sent = await bot.send_message(
            chat_id=config.admin_telegram_id,
            text=f"🧪 <i>Превью закрепа (в канал не отправлено)</i>\n\n{text}",
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        return int(getattr(sent, "message_id", 0) or 0) or None

    setting_key = "pinned_video_digest_msg_id"
    prev_raw = db.get_setting(setting_key, "").strip()
    if prev_raw.isdigit():
        try:
            await bot.edit_message_text(
                chat_id=config.channel_id,
                message_id=int(prev_raw),
                text=text,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return int(prev_raw)
        except Exception as exc:  # noqa: BLE001
            if "message is not modified" in str(exc).lower():
                return int(prev_raw)
            logger.warning("Не удалось обновить закреплённый дайджест #%s: %s", prev_raw, type(exc).__name__)

    sent = await bot.send_message(
        chat_id=config.channel_id,
        text=text,
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True,
    )
    new_id = int(getattr(sent, "message_id", 0) or 0)
    if new_id > 0:
        db.set_setting(setting_key, str(new_id))
        try:
            await bot.pin_chat_message(
                chat_id=config.channel_id,
                message_id=new_id,
                disable_notification=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось закрепить дайджест #%s: %s", new_id, type(exc).__name__)
        return new_id
    return None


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

    slot_max_price = min(slot.max_price, NY_MAX_PRICE)
    slot_config = replace(
        config,
        deal_min_price=max(config.deal_min_price, NY_MIN_PRICE),
        deal_max_price=slot_max_price,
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

        if deal.price < slot_config.deal_min_price or deal.price > slot_config.deal_max_price:
            logger.info(
                "Новогодний слот #%s: пропуск '%s' — цена %.0f ₽ вне [%.0f, %s]",
                slot.slot_id,
                deal.title[:40],
                deal.price,
                slot_config.deal_min_price,
                slot_config.deal_max_price,
            )
            continue

        if db.is_product_seen(deal.normalized_key, days=slot_config.dedup_days) or db.find_duplicates(
            deal.normalized_key
        ):
            logger.info("Новогодний слот #%s: пропуск дубля '%s'", slot.slot_id, deal.normalized_key)
            continue

        guard_ok, guard_reason = await verify_deal_before_publish(
            {
                "title": deal.title,
                "url": deal.url or f"https://market.yandex.ru/product/{deal.product_id}",
                "affiliate_url": deal.affiliate_url,
                "normalized_key": deal.normalized_key,
                "product_id": deal.product_id,
                "price": deal.price,
                "old_price": deal.old_price,
                "discount_pct": deal.discount_pct,
                "stock_amount": deal.stock_amount,
                "stock_count": deal.stock_count,
            },
            db,
            slot_config,
            check_http=(deals_fn is None),
            check_dedup=True,
            max_allowed_price=slot_config.deal_max_price,
        )
        if not guard_ok:
            logger.info("Новогодний слот #%s: отсев качества '%s' (%s)", slot.slot_id, deal.title[:40], guard_reason)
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


def parse_price_int(raw_price: Any) -> int | None:
    """Парсит положительную цену в рублях; для пустых/нулевых/невалидных значений возвращает None."""
    if raw_price is None or raw_price == "":
        return None
    if isinstance(raw_price, (int, float)):
        val = int(round(float(raw_price)))
        return val if val > 0 else None
    cleaned = re.sub(r"[^\d.,]", "", str(raw_price).replace("\u00a0", "").replace(" ", ""))
    if not cleaned:
        return None
    cleaned = cleaned.replace(",", ".")
    try:
        val = int(round(float(cleaned)))
        return val if val > 0 else None
    except ValueError:
        return None


def _parse_float_opt(raw_val: Any) -> float | None:
    if raw_val is None or raw_val == "":
        return None
    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
        return val if math.isfinite(val) else None
    text = str(raw_val).strip().replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        return None
    try:
        val = float(m.group(0))
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def resolve_item_metrics(item: dict[str, Any]) -> dict[str, Any]:
    """Безопасно извлекает price/old_price/discount_pct/rating для рендера без 0 ₽, None и −0%."""
    price = parse_price_int(item.get("price"))
    raw_old = parse_price_int(item.get("old_price"))

    disc_candidates = (
        _parse_float_opt(item.get("verified_discount_pct")),
        _parse_float_opt(item.get("discount_pct")),
        _parse_float_opt(item.get("potential_discount")),
    )
    disc_float: float | None = None
    for cand in disc_candidates:
        if cand is not None and 0 < cand < 95:
            disc_float = cand
            break

    old_price: int | None = None
    if price is not None and raw_old is not None and raw_old > price:
        old_price = raw_old
        if disc_float is None:
            disc_float = (old_price - price) / old_price * 100.0
    elif price is not None and disc_float is not None and 5.0 <= disc_float < 95.0:
        derived = int(round(price / (1.0 - disc_float / 100.0)))
        if derived > price:
            old_price = derived

    discount_pct = int(round(disc_float)) if (disc_float is not None and disc_float >= 1.0) else None
    if discount_pct is not None and discount_pct <= 0:
        discount_pct = None

    raw_rating = _parse_float_opt(item.get("rating"))
    rating = round(raw_rating, 1) if (raw_rating is not None and 0.0 < raw_rating <= 5.0) else None

    return {
        "price": price,
        "old_price": old_price,
        "discount_pct": discount_pct,
        "rating": rating,
    }


def build_dynamic_video_title(
    *,
    items_count: int,
    max_discount: int,
    max_price: int,
    is_new_year: bool = False,
) -> str:
    """Формирует кликабельный заголовок с реальной скидкой/ценой строго без URL."""
    n = max(1, int(items_count))
    price_lbl = format_price_label(max_price) if max_price > 0 else "3 500 ₽"
    if is_new_year:
        if max_discount >= 20:
            raw = f"Топ-{n} подарков со скидкой до −{int(max_discount)}% · Яндекс Маркет"
        else:
            raw = f"Топ-{n} подарков до {price_lbl} · Яндекс Маркет"
    else:
        if max_discount >= 20:
            raw = f"Скидки до −{int(max_discount)}% на Яндекс Маркете: {n} находок дня"
        else:
            raw = f"{n} выгодных находок до {price_lbl} на Яндекс Маркете"
    return _strip_urls(raw)


def _draw_star_icon(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    outer_r: float,
    fill: tuple[int, int, int, int],
) -> None:
    """Рисует векторную 5-конечную звезду (в Roboto-Bold нет символа ★)."""
    inner_r = outer_r * 0.45
    pts: list[tuple[float, float]] = []
    for i in range(10):
        angle = math.radians(-90 + i * 36)
        r = outer_r if i % 2 == 0 else inner_r
        pts.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    draw.polygon(pts, fill=fill)


def _draw_up_arrow_icon(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    size: float,
    fill: tuple[int, int, int, int],
) -> None:
    """Рисует векторную стрелку вверх (в Roboto нет символа ↑/👆)."""
    half = size / 2.0
    stem_w = max(4.0, size * 0.22)
    head_h = size * 0.46
    pts = [
        (cx, cy - half),
        (cx + half * 0.85, cy - half + head_h),
        (cx + stem_w / 2.0, cy - half + head_h),
        (cx + stem_w / 2.0, cy + half),
        (cx - stem_w / 2.0, cy + half),
        (cx - stem_w / 2.0, cy - half + head_h),
        (cx - half * 0.85, cy - half + head_h),
    ]
    draw.polygon(pts, fill=fill)


def _load_pil_font(
    size: int,
    *,
    bold: bool = False,
    black: bool = False,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if black:
        candidates = (*_FONT_BLACK_CANDIDATES, *_FONT_BOLD_CANDIDATES)
    elif bold:
        candidates = _FONT_BOLD_CANDIDATES
    else:
        candidates = _FONT_REGULAR_CANDIDATES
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


_LEADING_SKU_RE = re.compile(
    r"^(?:арт\.?\s*[\w-]{3,}[\s,.:;-]*|[A-Z0-9][A-Z0-9_-]{5,}\s+)",
    re.IGNORECASE,
)


def clean_short_video_title(title: str, max_chars: int = 58) -> str:
    """Сокращает длинное название с маркетплейса, убирая мусорный артикул в начале строки."""
    clean = re.sub(r"\s+", " ", (title or "").strip())
    clean = _LEADING_SKU_RE.sub("", clean).strip() or clean
    clean = _strip_urls(clean)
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


def _render_hook_intro_slide(
    first_bg_path: Path,
    thumb_paths: list[Path],
    *,
    items_count: int,
    max_discount: int,
    max_price: int,
    is_new_year: bool,
    work_dir: Path,
) -> Path:
    """Рендерит хук-интро (первые ~1,6 сек) строго внутри safe-zones 1080×1920."""
    with Image.open(first_bg_path) as base_bg:
        canvas = base_bg.convert("RGBA")

    tint = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (18, 20, 24, 185))
    canvas = Image.alpha_composite(canvas, tint)
    draw = ImageDraw.Draw(canvas)

    safe_x0 = NY_VIDEO_SAFE_LEFT
    safe_x1 = NY_VIDEO_SAFE_RIGHT
    safe_w = safe_x1 - safe_x0

    # Верхняя жёлтая бренд-капсула
    tag_font = _load_pil_font(30, black=True)
    tag_text = "НОВОГОДНИЕ ПОДАРКИ" if is_new_year else "ЯНДЕКС МАРКЕТ · СКИДКИ"
    tb = draw.textbbox((0, 0), tag_text, font=tag_font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    tag_x0, tag_y0 = safe_x0, 280
    tag_x1, tag_y1 = tag_x0 + tw + 48, tag_y0 + th + 30
    draw.rounded_rectangle((tag_x0, tag_y0, tag_x1, tag_y1), radius=24, fill=(255, 204, 0, 255))
    draw.text((tag_x0 + 24, tag_y0 + 13), tag_text, font=tag_font, fill=(18, 20, 24, 255))

    # Крупный контрастный хук-заголовок
    price_lbl = format_price_label(max_price) if max_price > 0 else "3 500 ₽"
    if is_new_year:
        hook_text = (
            f"Скидки до −{int(max_discount)}% на подарки"
            if max_discount >= 20
            else f"Топ-{max(1, items_count)} подарков до {price_lbl}"
        )
    else:
        hook_text = (
            f"Скидки до −{int(max_discount)}% сегодня на Маркете"
            if max_discount >= 20
            else f"{max(1, items_count)} выгодных находок до {price_lbl}"
        )

    hook_font = _load_pil_font(74, black=True)
    hook_lines = _wrap_text_lines(draw, hook_text, hook_font, safe_w, max_lines=3)
    y_cur = 390
    for line in hook_lines:
        draw.text((safe_x0, y_cur), line, font=hook_font, fill=(255, 255, 255, 255))
        y_cur += 92

    # Акцентная полоса и подзаголовок
    draw.rounded_rectangle((safe_x0, y_cur + 22, safe_x0 + 140, y_cur + 34), radius=6, fill=(255, 204, 0, 255))
    sub_font = _load_pil_font(38, bold=True)
    sub_text = "Рейтинг 4.7+ · реальные падения цен"
    sub_lines = _wrap_text_lines(draw, sub_text, sub_font, safe_w, max_lines=2)
    sy = y_cur + 62
    for line in sub_lines:
        draw.text((safe_x0, sy), line, font=sub_font, fill=(255, 204, 0, 255))
        sy += 50

    # Ряд до 3 мини-превью товаров (коллаж внутри safe-zone)
    thumbs = thumb_paths[:3]
    if thumbs:
        gap = 20
        thumb_size = min(244, (safe_w - gap * (len(thumbs) - 1)) // len(thumbs))
        ty0 = max(sy + 54, 1080)
        ty0 = min(ty0, NY_VIDEO_SAFE_BOTTOM - thumb_size - 24)
        for ti, tpath in enumerate(thumbs):
            tx0 = safe_x0 + ti * (thumb_size + gap)
            with Image.open(tpath) as raw_t:
                sq = ImageOps.fit(extract_clean_product_image(raw_t), (thumb_size, thumb_size), method=Image.Resampling.LANCZOS)
            mask = Image.new("L", (thumb_size, thumb_size), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, thumb_size, thumb_size), radius=26, fill=255)
            canvas.paste(sq.convert("RGBA"), (tx0, ty0), mask)
            draw.rounded_rectangle(
                (tx0, ty0, tx0 + thumb_size, ty0 + thumb_size),
                radius=26,
                outline=(255, 204, 0, 200),
                width=4,
            )

    hook_path = work_dir / "slide_hook.png"
    canvas.convert("RGB").save(hook_path, format="PNG")
    return hook_path


def _render_slide_assets(
    src_image_path: Path,
    price_text: str,
    title_text: str,
    work_dir: Path,
    idx: int,
    *,
    total_items: int = 1,
    header: str = NY_VIDEO_HEADER,
    old_price: int | None = None,
    discount_pct: int | None = None,
    rating: float | None = None,
) -> tuple[Path, Path, Path]:
    """Готовит 3 слоя для слайда 1080×1920 с safe-zones под YouTube Shorts и VK Клипы."""
    with Image.open(src_image_path) as raw_img:
        clean_img = extract_clean_product_image(raw_img)

    # 1. Размытый и затемнённый фон 1080×1920
    bg = ImageOps.fit(clean_img, (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), method=Image.Resampling.LANCZOS)
    bg = bg.filter(ImageFilter.GaussianBlur(radius=38))
    bg = ImageEnhance.Brightness(bg).enhance(0.38)
    bg_path = work_dir / f"slide_bg_{idx}.png"
    bg.save(bg_path, format="PNG")

    # 2. Карточка товара 780×800 (x=120..900, y=304..1104 — справа ≥ 180 px отступ)
    card_w, card_h = NY_CARD_W, NY_CARD_H
    card_x, card_y = NY_CARD_X, NY_CARD_Y
    card_raw = ImageOps.fit(
        clean_img,
        (card_w, card_h),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )
    card_raw_path = work_dir / f"slide_card_{idx}.png"
    card_raw.save(card_raw_path, format="PNG")

    # 3. Оверлей 1080×1920 RGBA
    overlay = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (0, 0, 0, 0))
    radius = 34

    shadow = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (card_x - 4, card_y + 10, card_x + card_w + 4, card_y + card_h + 16),
        radius=radius + 4,
        fill=(0, 0, 0, 150),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=20))
    hole_mask = Image.new("L", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), 255)
    ImageDraw.Draw(hole_mask).rounded_rectangle(
        (card_x, card_y, card_x + card_w, card_y + card_h),
        radius=radius,
        fill=0,
    )
    shadow.putalpha(Image.composite(shadow.getchannel("A"), Image.new("L", shadow.size, 0), hole_mask))
    overlay = Image.alpha_composite(overlay, shadow)

    # Маска-рамка для скруглённых углов при zoompan
    corner_bg = bg.convert("RGBA")
    corner_mask = Image.new("L", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), 0)
    cd = ImageDraw.Draw(corner_mask)
    cd.rectangle((card_x, card_y, card_x + card_w, card_y + card_h), fill=255)
    cd.rounded_rectangle((card_x, card_y, card_x + card_w, card_y + card_h), radius=radius, fill=0)
    corner_patch = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (0, 0, 0, 0))
    corner_patch.paste(corner_bg, (0, 0), corner_mask)
    overlay = Image.alpha_composite(overlay, corner_patch)

    draw = ImageDraw.Draw(overlay)
    draw.rounded_rectangle(
        (card_x, card_y, card_x + card_w, card_y + card_h),
        radius=radius,
        outline=(255, 255, 255, 110),
        width=3,
    )

    safe_x0 = NY_VIDEO_SAFE_LEFT
    safe_x1 = NY_VIDEO_SAFE_RIGHT

    # Тонкий жёлтый прогресс-бар внутри верхней safe-zone (y=206..216)
    pb_x0, pb_y0, pb_x1, pb_y1 = safe_x0, NY_VIDEO_SAFE_TOP, safe_x1, NY_VIDEO_SAFE_TOP + 10
    draw.rounded_rectangle((pb_x0, pb_y0, pb_x1, pb_y1), radius=5, fill=(255, 255, 255, 70))
    progress = min(1.0, max(0.05, (idx + 1) / max(1, total_items)))
    fill_x1 = pb_x0 + max(16, int(round((pb_x1 - pb_x0) * progress)))
    draw.rounded_rectangle((pb_x0, pb_y0, fill_x1, pb_y1), radius=5, fill=(255, 204, 0, 255))

    # Верхний бейдж + счётчик "1 / N" (y=230..286)
    badge_font = _load_pil_font(30, bold=True)
    badge_text = f"{header} · {idx + 1} / {max(1, total_items)}"
    bb = draw.textbbox((0, 0), badge_text, font=badge_font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    bx0 = safe_x0
    by0 = 230
    bx1 = min(safe_x1, bx0 + tw + 64)
    by1 = by0 + th + 26
    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=24, fill=(18, 20, 24, 225), outline=(255, 204, 0, 210), width=2)
    draw.ellipse((bx0 + 18, (by0 + by1) // 2 - 7, bx0 + 32, (by0 + by1) // 2 + 7), fill=(255, 204, 0, 255))
    draw.text((bx0 + 44, by0 + 11), badge_text, font=badge_font, fill=(255, 255, 255, 255))

    # Яркий бейдж скидки −XX% (левый верхний угол карточки, только если скидка >= 15%)
    if discount_pct is not None and int(round(discount_pct)) >= 15:
        disc_txt = f"−{int(round(discount_pct))}%"
        disc_font = _load_pil_font(44, black=True)
        db = draw.textbbox((0, 0), disc_txt, font=disc_font)
        dw, dh = db[2] - db[0], db[3] - db[1]
        dx0, dy0 = card_x + 20, card_y + 20
        dx1, dy1 = dx0 + dw + 40, dy0 + dh + 28
        draw.rounded_rectangle((dx0, dy0, dx1, dy1), radius=24, fill=(255, 59, 48, 250))
        draw.text((dx0 + 20, dy0 + 10), disc_txt, font=disc_font, fill=(255, 255, 255, 255))

    # Бейдж рейтинга с векторной золотой звездой (правый верхний угол карточки)
    if rating is not None and rating > 0:
        rat_txt = f"{rating:.1f}"
        rat_font = _load_pil_font(36, black=True)
        rb = draw.textbbox((0, 0), rat_txt, font=rat_font)
        rw, rh = rb[2] - rb[0], rb[3] - rb[1]
        pill_w = rw + 74
        pill_h = rh + 28
        rx1 = card_x + card_w - 20
        rx0 = rx1 - pill_w
        ry0 = card_y + 20
        ry1 = ry0 + pill_h
        draw.rounded_rectangle((rx0, ry0, rx1, ry1), radius=24, fill=(18, 20, 24, 230), outline=(255, 204, 0, 200), width=2)
        _draw_star_icon(draw, rx0 + 30, (ry0 + ry1) / 2.0, 14, (255, 204, 0, 255))
        draw.text((rx0 + 52, ry0 + 11), rat_txt, font=rat_font, fill=(255, 255, 255, 255))

    # Нижняя карточка цены и названия строго внутри safe-zone (y=1136..1504, x=72..904)
    panel_x0, panel_y0, panel_x1, panel_y1 = safe_x0, 1136, safe_x1, 1504
    draw.rounded_rectangle(
        (panel_x0, panel_y0, panel_x1, panel_y1),
        radius=34,
        fill=(18, 20, 24, 242),
        outline=(255, 204, 0, 230),
        width=3,
    )

    cur_price_int = parse_price_int(price_text)
    price_font = _load_pil_font(68, black=True)
    old_font = _load_pil_font(38, bold=True)
    price_y = panel_y0 + 32

    if cur_price_int is not None:
        formatted_price = format_price_label(cur_price_int)
        pb = draw.textbbox((0, 0), formatted_price, font=price_font)
        pw = pb[2] - pb[0]
        draw.text((panel_x0 + 32, price_y), formatted_price, font=price_font, fill=(255, 204, 0, 255))

        if old_price is not None and old_price > cur_price_int:
            old_lbl = format_price_label(old_price)
            old_x = panel_x0 + 32 + pw + 26
            ob_test = draw.textbbox((0, 0), old_lbl, font=old_font)
            if old_x + (ob_test[2] - ob_test[0]) <= panel_x1 - 24:
                old_y = price_y + 22
                draw.text((old_x, old_y), old_lbl, font=old_font, fill=(168, 176, 190, 255))
                ob = draw.textbbox((old_x, old_y), old_lbl, font=old_font)
                strike_y = (ob[1] + ob[3]) // 2
                draw.line((ob[0] - 4, strike_y, ob[2] + 4, strike_y), fill=(255, 69, 58, 255), width=4)
    else:
        draw.text((panel_x0 + 32, price_y + 8), "Цена в карточке", font=_load_pil_font(48, bold=True), fill=(255, 204, 0, 255))

    # Заголовок товара до 2 строк
    title_font = _load_pil_font(36, bold=True)
    short_video_title = clean_short_video_title(title_text, max_chars=64)
    title_lines = _wrap_text_lines(draw, short_video_title, title_font, (panel_x1 - panel_x0) - 64, max_lines=2)
    title_y = panel_y0 + 138
    for li, line in enumerate(title_lines):
        draw.text((panel_x0 + 32, title_y + li * 48), line, font=title_font, fill=(255, 255, 255, 255))

    overlay_path = work_dir / f"slide_overlay_{idx}.png"
    overlay.save(overlay_path, format="PNG")
    return bg_path, card_raw_path, overlay_path


def _render_final_cta_slide(
    first_bg_path: Path,
    channel_mention: str,
    work_dir: Path,
    *,
    header: str = NY_VIDEO_HEADER,
    hint: str = NY_VIDEO_HINT,
) -> Path:
    """Рендерит сильный финальный экран CTA строго внутри safe-zones 1080×1920 (без URL)."""
    _ = header, hint
    with Image.open(first_bg_path) as base_bg:
        canvas = base_bg.convert("RGBA")

    tint = Image.new("RGBA", (NY_VIDEO_WIDTH, NY_VIDEO_HEIGHT), (18, 20, 24, 190))
    canvas = Image.alpha_composite(canvas, tint)
    draw = ImageDraw.Draw(canvas)

    card_x0, card_y0, card_x1, card_y1 = NY_VIDEO_SAFE_LEFT, 420, NY_VIDEO_SAFE_RIGHT, 1420
    card_cx = (card_x0 + card_x1) // 2
    draw.rounded_rectangle(
        (card_x0, card_y0, card_x1, card_y1),
        radius=44,
        fill=(18, 20, 24, 242),
        outline=(255, 204, 0, 235),
        width=4,
    )

    head_font = _load_pil_font(56, black=True)
    for li, line in enumerate(("Все прямые ссылки", "на товары")):
        hb = draw.textbbox((0, 0), line, font=head_font)
        draw.text(
            (card_cx - (hb[2] - hb[0]) // 2, card_y0 + 110 + li * 74),
            line,
            font=head_font,
            fill=(255, 255, 255, 255),
        )

    # Акцентная жёлтая плашка с векторной стрелкой вверх
    btn_x0, btn_y0, btn_x1, btn_y1 = card_x0 + 48, card_y0 + 340, card_x1 - 48, card_y0 + 490
    draw.rounded_rectangle((btn_x0, btn_y0, btn_x1, btn_y1), radius=34, fill=(255, 204, 0, 255))
    cta_font = _load_pil_font(44, black=True)
    cta_txt = "В ОПИСАНИИ КАНАЛА"
    cb = draw.textbbox((0, 0), cta_txt, font=cta_font)
    cw, ch = cb[2] - cb[0], cb[3] - cb[1]
    total_w = cw + 50
    start_x = card_cx - total_w // 2
    draw.text(
        (start_x, btn_y0 + (btn_y1 - btn_y0 - ch) // 2 - 6),
        cta_txt,
        font=cta_font,
        fill=(18, 20, 24, 255),
    )
    _draw_up_arrow_icon(draw, start_x + cw + 30, (btn_y0 + btn_y1) / 2.0, 32, (18, 20, 24, 255))

    sub_font = _load_pil_font(36, bold=True)
    for li, line in enumerate(("Нажми на аватарку", "ссылка в шапке профиля")):
        sb = draw.textbbox((0, 0), line, font=sub_font)
        draw.text(
            (card_cx - (sb[2] - sb[0]) // 2, card_y0 + 575 + li * 52),
            line,
            font=sub_font,
            fill=(229, 231, 235, 255),
        )

    mention = (channel_mention or "@lovec_ym").strip()
    if not mention.startswith("@") and not mention.startswith("-"):
        mention = f"@{mention}"
    brand_txt = _strip_urls(f"Ловец Скидок · {mention}")
    brand_font = _load_pil_font(32, bold=True)
    bb = draw.textbbox((0, 0), brand_txt, font=brand_font)
    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
    bp_x0 = card_cx - (bw + 56) // 2
    bp_y0 = card_y1 - 140
    bp_x1 = bp_x0 + bw + 56
    bp_y1 = bp_y0 + bh + 32
    draw.rounded_rectangle((bp_x0, bp_y0, bp_x1, bp_y1), radius=24, fill=(36, 40, 50, 255), outline=(255, 204, 0, 140), width=2)
    draw.text((bp_x0 + 28, bp_y0 + 13), brand_txt, font=brand_font, fill=(255, 204, 0, 255))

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
    old_prices: list[int | None] | None = None,
    discounts: list[int | None] | None = None,
    ratings: list[float | None] | None = None,
    font_path: str = "",
    audio_file: str | Path | None = None,
    header: str = NY_VIDEO_HEADER,
    hint: str = NY_VIDEO_HINT,
    is_new_year: bool = False,
) -> list[str]:
    """Собирает команду ffmpeg для вертикального Shorts/VK клипа 1080×1920 (~14–16 сек, хук + карточки + CTA)."""
    if not image_paths or len(image_paths) != len(prices):
        raise ValueError("image_paths и prices должны быть непустыми и одинаковой длины")

    resolved_titles = titles if titles and len(titles) == len(image_paths) else [""] * len(image_paths)
    resolved_old = old_prices if old_prices and len(old_prices) == len(image_paths) else [None] * len(image_paths)
    resolved_disc = discounts if discounts and len(discounts) == len(image_paths) else [None] * len(image_paths)
    resolved_rat = ratings if ratings and len(ratings) == len(image_paths) else [None] * len(image_paths)

    n_products = len(image_paths)
    xfade_dur = NY_TRANSITION_DURATION
    hook_dur = NY_HOOK_DURATION
    cta_dur = NY_CTA_DURATION
    target_total = 14.8
    # total = hook_dur + n_products * slide_dur + cta_dur - (n_products + 1) * xfade_dur
    raw_slide = (target_total - hook_dur - cta_dur + (n_products + 1) * xfade_dur) / n_products
    slide_dur = round(min(3.5, max(2.15, raw_slide)), 2)
    slide_frames = max(25, int(round(slide_dur * NY_VIDEO_FPS)))

    max_discount = max((int(d) for d in resolved_disc if d is not None and d > 0), default=0)
    max_price = max((int(p) for raw in prices if (p := parse_price_int(raw)) is not None), default=0)

    cmd: list[str] = ["ffmpeg", "-y"]
    filter_parts: list[str] = []
    input_idx = 0
    first_bg_path: Path | None = None
    slide_labels: list[str] = []

    for idx, (img_path, price, title, old_p, disc, rat) in enumerate(
        zip(image_paths, prices, resolved_titles, resolved_old, resolved_disc, resolved_rat)
    ):
        bg_path, card_path, overlay_path = _render_slide_assets(
            img_path,
            price,
            title,
            work_dir,
            idx,
            total_items=n_products,
            header=header,
            old_price=old_p,
            discount_pct=disc,
            rating=rat,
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

        # Быстрый и плавный Ken Burns zoompan (1.1x upscale вместо 2x для низкого CPU)
        zoom_w = int(round(NY_CARD_W * 1.1))
        zoom_h = int(round(NY_CARD_H * 1.1))
        filter_parts.append(
            f"[{card_in}:v]scale={zoom_w}:{zoom_h},"
            f"zoompan=z='1+0.04*on/{slide_frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={slide_frames}:s={NY_CARD_W}x{NY_CARD_H}:fps={NY_VIDEO_FPS}[cz{idx}]"
        )
        filter_parts.append(f"[{bg_in}:v][cz{idx}]overlay={NY_CARD_X}:{NY_CARD_Y}:shortest=1[cb{idx}]")
        filter_parts.append(
            f"[cb{idx}][{ov_in}:v]overlay=0:0:shortest=1,fps={NY_VIDEO_FPS},setsar=1,format=yuv420p[vp{idx}]"
        )
        slide_labels.append(f"vp{idx}")

    assert first_bg_path is not None
    # Хук-интро слайд (первый кадр)
    hook_path = _render_hook_intro_slide(
        first_bg_path,
        image_paths[:3],
        items_count=n_products,
        max_discount=max_discount,
        max_price=max_price,
        is_new_year=is_new_year,
        work_dir=work_dir,
    )
    hook_in = input_idx
    input_idx += 1
    cmd.extend(["-loop", "1", "-t", f"{hook_dur:.2f}", "-i", str(hook_path)])
    filter_parts.append(f"[{hook_in}:v]fps={NY_VIDEO_FPS},setsar=1,format=yuv420p[vhook]")

    # Финальный CTA слайд
    cta_path = _render_final_cta_slide(
        first_bg_path,
        channel_mention or "@lovec_ym",
        work_dir,
        header=header,
        hint=hint,
    )
    cta_in = input_idx
    input_idx += 1
    cmd.extend(["-loop", "1", "-t", f"{cta_dur:.2f}", "-i", str(cta_path)])
    filter_parts.append(f"[{cta_in}:v]fps={NY_VIDEO_FPS},setsar=1,format=yuv420p[vcta]")

    chain = [("vhook", hook_dur)] + [(lbl, slide_dur) for lbl in slide_labels] + [("vcta", cta_dur)]
    total_dur = round(sum(d for _, d in chain) - (len(chain) - 1) * xfade_dur, 2)
    fade_out_st = max(0.0, round(total_dur - 1.2, 2))

    resolved_audio = resolve_ny_audio_file(audio_file)
    audio_in: int | None = None
    if resolved_audio is not None:
        audio_in = input_idx
        cmd.extend(["-stream_loop", "-1", "-t", f"{total_dur:.2f}", "-i", str(resolved_audio)])

    prev_label, acc_dur = chain[0]
    for idx in range(1, len(chain)):
        next_label, next_dur = chain[idx]
        offset = round(acc_dur - xfade_dur, 2)
        out_label = "vout" if idx == len(chain) - 1 else f"xf{idx}"
        filter_parts.append(
            f"[{prev_label}][{next_label}]xfade=transition=slideleft:duration={xfade_dur:.2f}:offset={offset:.2f}[{out_label}]"
        )
        prev_label = out_label
        acc_dur = round(acc_dur + next_dur - xfade_dur, 2)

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


async def _prepare_slide_images_with_meta(
    items: list[dict[str, Any]],
    work_dir: Path,
    direct: bool = True,
) -> tuple[list[Path], list[str], list[str], list[int | None], list[int | None], list[float | None]]:
    image_paths: list[Path] = []
    prices: list[str] = []
    titles: list[str] = []
    old_prices: list[int | None] = []
    discounts: list[int | None] = []
    ratings: list[float | None] = []

    for idx, item in enumerate(items):
        dest = work_dir / f"slide_src_{idx}.png"
        photo_url = str(item.get("photo_url") or "").strip()
        photo_ref = str(item.get("photo_ref") or "").strip()
        raw_bytes: bytes | None = None

        if photo_url.startswith(("http://", "https://")):
            downloaded = await download_product_images([photo_url], max_images=1, direct=direct)
            if downloaded:
                raw_bytes = downloaded[0]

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

        meta = resolve_item_metrics(item)
        image_paths.append(dest)
        prices.append(str(meta["price"] or item.get("price") or ""))
        titles.append(str(item.get("title") or ""))
        old_prices.append(meta["old_price"])
        discounts.append(meta["discount_pct"])
        ratings.append(meta["rating"])

    return image_paths, prices, titles, old_prices, discounts, ratings


async def _prepare_slide_images(
    items: list[dict[str, Any]],
    work_dir: Path,
    direct: bool = True,
) -> tuple[list[Path], list[str], list[str]]:
    imgs, prices, titles, _, _, _ = await _prepare_slide_images_with_meta(items, work_dir, direct=direct)
    return imgs, prices, titles


def _run_ffmpeg_sync(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg exited with {proc.returncode}: {proc.stderr[-600:]}")


def _retry_backoff_iso(attempt_num: int) -> str:
    idx = min(max(0, attempt_num - 1), len(VIDEO_RETRY_BACKOFF_MINUTES) - 1)
    return utc_after_minutes(VIDEO_RETRY_BACKOFF_MINUTES[idx])


def _safe_error_text(exc: Exception, *, secret: str = "") -> str:
    text = sanitize_vk_error(exc, token=secret)
    return text[:400]


async def crosspost_daily_ny_video(
    video_path: Path,
    date_key: str,
    db: Database,
    config: Config,
    *,
    title: str = "",
    is_new_year: bool = False,
    dry_run: bool = False,
    yt_upload_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    vk_upload_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Изолированный кросспостинг MP4 в YouTube Shorts и VK Клипы с записью и ретраями в SQLite."""
    results: dict[str, dict[str, Any]] = {}
    channel_mention = config.channel_id or "@lovec_ym"
    default_header = NY_VIDEO_HEADER if is_new_year else DAILY_VIDEO_HEADER
    video_title = title or f"{default_header} ({date_key})"
    file_path_str = str(video_path)

    # 1. YouTube Shorts (жёсткий дневной лимит квоты YOUTUBE_MAX_DAILY_UPLOADS)
    day_prefix = date_key[:10]
    max_yt = int(getattr(config, "youtube_max_daily_uploads", 2))
    if not dry_run and db.has_video_uploaded(date_key, "youtube"):
        results["youtube"] = {"status": "duplicate", "platform": "youtube"}
    elif not dry_run and db.count_youtube_uploads_for_date(day_prefix) >= max_yt:
        logger.info("YouTube daily quota cap reached (%s/%s) for %s", max_yt, max_yt, day_prefix)
        db.record_video_upload(
            date_key,
            "youtube",
            "skipped",
            error_text="daily_quota_limit",
            file_path=file_path_str,
            next_retry_at="",
            title=video_title,
        )
        results["youtube"] = {"status": "skipped", "platform": "youtube", "reason": "daily_quota_limit"}
    else:
        try:
            yt_fn = yt_upload_fn or upload_youtube_short
            yt_kwargs: dict[str, Any] = {
                "title": video_title,
                "channel_mention": channel_mention,
                "client_id": getattr(config, "youtube_client_id", ""),
                "client_secret": getattr(config, "youtube_client_secret", ""),
                "refresh_token": getattr(config, "youtube_refresh_token", ""),
                "dry_run": dry_run,
            }
            if yt_upload_fn is None:
                yt_kwargs["is_new_year"] = is_new_year
            yt_res = await yt_fn(video_path, **yt_kwargs)
            results["youtube"] = yt_res
            yt_status = str(yt_res.get("status") or "")
            if yt_status == "uploaded":
                db.record_video_upload(
                    date_key,
                    "youtube",
                    "uploaded",
                    external_id=str(yt_res.get("id") or ""),
                    external_url=str(yt_res.get("url") or ""),
                    file_path=file_path_str,
                    next_retry_at="",
                    title=video_title,
                )
            elif yt_status == "skipped" and not dry_run:
                db.record_video_upload(
                    date_key,
                    "youtube",
                    "skipped",
                    error_text=str(yt_res.get("reason") or "missing_credentials"),
                    file_path=file_path_str,
                    next_retry_at="",
                    title=video_title,
                )
        except Exception as exc:  # noqa: BLE001 — ошибка YouTube не ломает VK и бота
            safe_err = _safe_error_text(exc, secret=getattr(config, "youtube_client_secret", ""))
            logger.warning("Ошибка загрузки ролика %s в YouTube Shorts: %s", date_key, safe_err)
            prev = db.get_video_upload(date_key, "youtube")
            next_att = int((prev or {}).get("attempts") or 0) + 1
            db.record_video_upload(
                date_key,
                "youtube",
                "failed",
                error_text=safe_err,
                attempts=next_att,
                file_path=file_path_str,
                next_retry_at=_retry_backoff_iso(next_att),
                title=video_title,
            )
            results["youtube"] = {"status": "failed", "platform": "youtube", "error": safe_err}

    # 2. VK Клипы
    if not dry_run and db.has_video_uploaded(date_key, "vk"):
        results["vk"] = {"status": "duplicate", "platform": "vk"}
    else:
        vk_token = getattr(config, "vk_clips_token", "")
        try:
            vk_fn = vk_upload_fn or upload_vk_clip
            vk_kwargs: dict[str, Any] = {
                "title": video_title,
                "channel_mention": channel_mention,
                "token": vk_token,
                "group_id": getattr(config, "vk_group_id", ""),
                "dry_run": dry_run,
            }
            if vk_upload_fn is None:
                vk_kwargs["wallpost"] = int(getattr(config, "vk_clips_wallpost", 1))
            vk_res = await vk_fn(video_path, **vk_kwargs)
            results["vk"] = vk_res
            vk_status = str(vk_res.get("status") or "")
            if vk_status == "uploaded":
                db.record_video_upload(
                    date_key,
                    "vk",
                    "uploaded",
                    external_id=str(vk_res.get("id") or ""),
                    external_url=str(vk_res.get("url") or ""),
                    file_path=file_path_str,
                    next_retry_at="",
                    title=video_title,
                )
            elif vk_status == "skipped" and not dry_run:
                db.record_video_upload(
                    date_key,
                    "vk",
                    "skipped",
                    error_text=str(vk_res.get("reason") or "missing_token_or_group_id"),
                    file_path=file_path_str,
                    next_retry_at="",
                    title=video_title,
                )
        except Exception as exc:  # noqa: BLE001 — ошибка VK не ломает YouTube и бота
            safe_err = _safe_error_text(exc, secret=vk_token)
            logger.warning("Ошибка загрузки ролика %s в VK Клипы: %s", date_key, safe_err)
            prev = db.get_video_upload(date_key, "vk")
            next_att = int((prev or {}).get("attempts") or 0) + 1
            db.record_video_upload(
                date_key,
                "vk",
                "failed",
                error_text=safe_err,
                attempts=next_att,
                file_path=file_path_str,
                next_retry_at=_retry_backoff_iso(next_att),
                title=video_title,
            )
            results["vk"] = {"status": "failed", "platform": "vk", "error": safe_err}

    return results


async def retry_failed_video_uploads(
    db: Database,
    config: Config,
    *,
    max_attempts: int = 3,
    force: bool = False,
    yt_upload_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    vk_upload_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Повторяет упавшие загрузки (до max_attempts) из video_outbox без повторного рендера FFmpeg."""
    pending = db.list_retryable_video_uploads(max_attempts=max_attempts, ignore_backoff=force)
    summary: list[dict[str, Any]] = []
    channel_mention = config.channel_id or "@lovec_ym"

    for row in pending:
        date_key = str(row.get("date_key") or "")
        platform = str(row.get("platform") or "")
        file_path_str = str(row.get("file_path") or "")
        title = str(row.get("title") or f"{DAILY_VIDEO_HEADER} ({date_key})")
        prev_attempts = int(row.get("attempts") or 0)
        mp4 = Path(file_path_str)
        if not mp4.is_file() or mp4.stat().st_size == 0:
            db.record_video_upload(
                date_key,
                platform,
                "failed",
                error_text="outbox file missing",
                attempts=max_attempts,
                file_path=file_path_str,
                next_retry_at="",
                title=title,
            )
            summary.append({"date_key": date_key, "platform": platform, "status": "missing_file"})
            continue

        is_ny = NY_VIDEO_HEADER.lower() in title.lower()
        secret = ""
        if platform == "youtube":
            max_yt = int(getattr(config, "youtube_max_daily_uploads", 2))
            if db.count_youtube_uploads_for_date(date_key[:10]) >= max_yt:
                db.record_video_upload(
                    date_key,
                    "youtube",
                    "skipped",
                    error_text="daily_quota_limit",
                    attempts=prev_attempts,
                    file_path=file_path_str,
                    next_retry_at="",
                    title=title,
                )
                summary.append({"date_key": date_key, "platform": "youtube", "status": "skipped", "reason": "daily_quota_limit"})
                continue
        try:
            if platform == "youtube":
                secret = getattr(config, "youtube_client_secret", "")
                yt_fn = yt_upload_fn or upload_youtube_short
                kw: dict[str, Any] = {
                    "title": title,
                    "channel_mention": channel_mention,
                    "client_id": getattr(config, "youtube_client_id", ""),
                    "client_secret": secret,
                    "refresh_token": getattr(config, "youtube_refresh_token", ""),
                }
                if yt_upload_fn is None:
                    kw["is_new_year"] = is_ny
                res = await yt_fn(mp4, **kw)
            else:
                secret = getattr(config, "vk_clips_token", "")
                vk_fn = vk_upload_fn or upload_vk_clip
                kw = {
                    "title": title,
                    "channel_mention": channel_mention,
                    "token": secret,
                    "group_id": getattr(config, "vk_group_id", ""),
                }
                if vk_upload_fn is None:
                    kw["wallpost"] = int(getattr(config, "vk_clips_wallpost", 1))
                res = await vk_fn(mp4, **kw)

            status = str(res.get("status") or "")
            if status == "uploaded":
                db.record_video_upload(
                    date_key,
                    platform,
                    "uploaded",
                    external_id=str(res.get("id") or ""),
                    external_url=str(res.get("url") or ""),
                    attempts=prev_attempts + 1,
                    file_path=file_path_str,
                    next_retry_at="",
                    title=title,
                )
            elif status == "skipped":
                db.record_video_upload(
                    date_key,
                    platform,
                    "skipped",
                    error_text=str(res.get("reason") or "missing_credentials"),
                    attempts=prev_attempts,
                    file_path=file_path_str,
                    next_retry_at="",
                    title=title,
                )
            summary.append({"date_key": date_key, "platform": platform, "status": status})
        except Exception as exc:  # noqa: BLE001
            safe_err = _safe_error_text(exc, secret=secret)
            next_att = prev_attempts + 1
            next_retry = "" if next_att >= max_attempts else _retry_backoff_iso(next_att)
            db.record_video_upload(
                date_key,
                platform,
                "failed",
                error_text=safe_err,
                attempts=next_att,
                file_path=file_path_str,
                next_retry_at=next_retry,
                title=title,
            )
            summary.append({"date_key": date_key, "platform": platform, "status": "failed", "error": safe_err})

    return summary


async def run_daily_ny_video_job(
    bot: Any,
    db: Database,
    config: Config,
    *,
    now_local: datetime | None = None,
    slot_index: int | None = None,
    min_items: int = 3,
    max_items: int = 5,
    render_fn: Callable[[list[str]], Awaitable[None]] | None = None,
) -> bool:
    """Круглогодичный ежедневный вертикальный MP4: тематические слоты, outbox, Ollama hook, кросспост и закреп."""
    if not getattr(config, "daily_video_enabled", True):
        logger.debug("Ежедневный ролик отключён (DAILY_VIDEO_ENABLED=false)")
        return False

    current_local = _to_local_dt(now_local, config.timezone)
    header, emoji, hint, is_ny = get_daily_video_copy(current_local, config.timezone)

    date_key = current_local.strftime("%Y-%m-%d")
    slot_key = f"slot{slot_index}" if slot_index is not None else ""
    video_key = f"{date_key}_{slot_key}" if slot_key else date_key

    if db.has_ny_video_sent(video_key):
        logger.info("Ежедневный ролик за %s уже отправлен, пропуск", video_key)
        return False

    if slot_index is not None:
        items, theme_title = select_thematic_video_items(
            db,
            config,
            slot_index=slot_index,
            min_items=min_items,
            max_items=max_items,
            now_local=current_local,
        )
        theme_title = theme_title or header
    else:
        items = collect_daily_ny_items(
            db,
            config.timezone,
            min_items=min_items,
            max_items=max_items,
            now_local=current_local,
        )
        theme_title = header

    if len(items) < min_items:
        logger.info(
            "Ежедневный ролик за %s не собран: недостаточно опубликованных подборок (%s < %s)",
            video_key,
            len(items),
            min_items,
        )
        return False

    with tempfile.TemporaryDirectory(prefix="daily_video_") as tmpdir:
        work_dir = Path(tmpdir)
        image_paths, prices, titles, old_prices, discounts, ratings = await _prepare_slide_images_with_meta(
            items, work_dir, direct=getattr(config, "direct_image_download", True)
        )
        if len(image_paths) < min_items:
            logger.warning("Ежедневный ролик за %s: удалось подготовить только %s фото", video_key, len(image_paths))
            return False

        max_disc = max((int(d) for d in discounts if d is not None and d > 0), default=0)
        max_price = max((int(p) for raw in prices if (p := parse_price_int(raw)) is not None), default=0)
        dynamic_title = await generate_ollama_video_hook(
            config,
            items_count=len(image_paths),
            max_discount=max_disc,
            max_price=max_price,
            theme_title=theme_title,
            is_new_year=is_ny,
            db=db,
        )

        output_path = work_dir / f"lovec_ym_{video_key}.mp4"
        cmd = build_ffmpeg_slideshow_command(
            image_paths,
            prices,
            output_path,
            work_dir=work_dir,
            channel_mention=config.channel_id or "@lovec_ym",
            titles=titles,
            old_prices=old_prices,
            discounts=discounts,
            ratings=ratings,
            font_path=resolve_cyrillic_font(),
            audio_file=getattr(config, "ny_video_audio_file", ""),
            header=theme_title,
            hint=hint,
            is_new_year=is_ny,
        )
        if render_fn is not None:
            await render_fn(cmd)
        else:
            await asyncio.to_thread(_run_ffmpeg_sync, cmd)

        if not output_path.is_file() or output_path.stat().st_size == 0:
            logger.error("Ежедневный ролик за %s не создан или пустой", video_key)
            return False

        outbox_dir = getattr(config, "daily_video_outbox_dir", "/app/data/video_outbox")
        retention_days = int(getattr(config, "daily_video_retention_days", 14))
        outbox_path = save_video_to_outbox(
            output_path,
            outbox_dir,
            date_key,
            retention_days=retention_days,
            slot_key=slot_key,
        )

        attempts = max(1, int(getattr(config, "api_retry_attempts", 3)))
        backoff = max(0.0, float(getattr(config, "api_retry_backoff", 1.0)))
        last_exc: Exception | None = None
        caption = (
            f"{emoji} <b>{html.escape(theme_title)}</b> ({video_key})\n"
            f"Собрано товаров: {len(image_paths)} | Канал: {html.escape(config.channel_id or '@lovec_ym')}"
        )

        for attempt in range(1, attempts + 1):
            try:
                await bot.send_video(
                    chat_id=config.admin_telegram_id,
                    video=FSInputFile(str(outbox_path)),
                    caption=caption,
                    parse_mode="HTML",
                    width=NY_VIDEO_WIDTH,
                    height=NY_VIDEO_HEIGHT,
                    supports_streaming=True,
                )
                db.mark_ny_video_sent(video_key)
                if slot_index is not None:
                    db.record_video_slot_items(date_key, slot_key, items)
                logger.info("Ежедневный ролик за %s отправлен админу (попытка %s)", video_key, attempt)
                try:
                    await crosspost_daily_ny_video(
                        outbox_path,
                        video_key,
                        db,
                        config,
                        title=dynamic_title,
                        is_new_year=is_ny,
                    )
                except Exception as xp_exc:  # noqa: BLE001
                    logger.warning("Ошибка кросспостинга ролика за %s: %s", video_key, xp_exc)
                if slot_index is not None and getattr(config, "auto_publish", False):
                    try:
                        await publish_or_update_video_digest(
                            bot, db, config, items, now_local=current_local, preview_only=False
                        )
                    except Exception as dig_exc:  # noqa: BLE001
                        logger.warning("Ошибка публикации закрепа за %s: %s", video_key, dig_exc)
                return True
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                logger.warning(
                    "Ошибка отправки ежедневного ролика за %s (попытка %s/%s): %s",
                    video_key,
                    attempt,
                    attempts,
                    exc,
                )
                if attempt < attempts and backoff > 0:
                    await asyncio.sleep(backoff * attempt)

        await notify_admin(
            bot,
            config,
            f"❌ Не удалось отправить ежедневный ролик за {video_key} после {attempts} попыток: "
            f"<code>{html.escape(str(last_exc))}</code>",
            alert=True,
        )
        return False
