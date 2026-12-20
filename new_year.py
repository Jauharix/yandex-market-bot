"""Предновогодний режим автопостинга (21–30 декабря 2026 МСК) и ежедневный вертикальный ролик."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
import html
import logging
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from aiogram.types import FSInputFile

from alerts import notify_admin
from card_renderer import download_product_images
from config import Config
from db import Database
from deal_finder import DealCandidate, find_best_deals
from market_research import PRICE_CHECK_VERIFIED
from publishing import publish_post

logger = logging.getLogger("yanmarket_bot.new_year")

NY_START_DATE = date(2026, 12, 21)
NY_END_DATE = date(2026, 12, 30)
NY_USER_NOTE_PREFIX = "ny_2026:"
NY_VIDEO_HOUR = 20
NY_VIDEO_MINUTE = 0
NY_VIDEO_HEADER = "Топ подарков с Яндекс Маркета"

_CYRILLIC_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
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
            "новогодний подарок до 1000 рублей",
            "термокружка подарок",
            "гирлянда светодиодная",
            "подарочный набор косметики",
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
            "плед новогодний подарок",
            "настольная лампа светодиодная",
        ),
    ),
    NewYearSlot(
        slot_id=3,
        hour=19,
        minute=0,
        max_price=5000,
        title="Подарки до 5 000 ₽",
        queries=(
            "умная колонка",
            "кофеварка капельная",
            "отпариватель ручной",
            "механическая клавиатура",
        ),
    ),
)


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

    slot_config = replace(config, deal_max_price=slot.max_price)
    finder = deals_fn or find_best_deals
    if deals_fn is None:
        deals = await finder(
            slot_config,
            db,
            limit=target_posts,
            queries=list(slot.queries),
            affiliate=affiliate,
        )
    else:
        deals = await finder(slot_config, db, limit=target_posts, queries=list(slot.queries))

    if not deals:
        logger.info("Новогодний слот #%s (%s): подходящие товары не найдены", slot.slot_id, slot.title)
        return []

    if build_post_fn is None or send_content_fn is None or preview_fn is None:
        import bot as bot_module

        build_post_fn = build_post_fn or bot_module.build_and_render_cozy_post
        send_content_fn = send_content_fn or bot_module.send_post_content
        preview_fn = preview_fn or bot_module.send_admin_preview

    created_ids: list[int] = []
    promo = _active_promo_code(db, slot_config)

    for deal in deals:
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


def resolve_cyrillic_font() -> str:
    """Возвращает путь к системному шрифту с поддержкой кириллицы (или пустую строку)."""
    for candidate in _CYRILLIC_FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return ""


def _ffmpeg_filter_path(path: Path | str) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:")


def build_ffmpeg_slideshow_command(
    image_paths: list[Path],
    prices: list[str],
    output_path: Path,
    *,
    work_dir: Path,
    channel_mention: str,
    font_path: str = "",
) -> list[str]:
    """Собирает команду ffmpeg для вертикального слайдшоу 1080x1920 (12–15 сек)."""
    if not image_paths or len(image_paths) != len(prices):
        raise ValueError("image_paths и prices должны быть непустыми и одинаковой длины")

    total_slides = len(image_paths) + 1
    xfade_dur = 0.5
    target_total = 13.5
    slide_dur = round((target_total + (total_slides - 1) * xfade_dur) / total_slides, 2)

    font_opt = f"fontfile={_ffmpeg_filter_path(font_path)}:" if font_path else ""

    header_file = work_dir / "header.txt"
    header_file.write_text(NY_VIDEO_HEADER, encoding="utf-8")

    cta_title_file = work_dir / "cta_title.txt"
    cta_title_file.write_text("Все ссылки и скидки\nв нашем Telegram:", encoding="utf-8")

    cta_channel_file = work_dir / "cta_channel.txt"
    cta_channel_file.write_text((channel_mention or "@yanmarket").strip(), encoding="utf-8")

    cmd: list[str] = ["ffmpeg", "-y"]
    for img_path in image_paths:
        cmd.extend(["-loop", "1", "-t", f"{slide_dur:.2f}", "-i", str(img_path)])
    cmd.extend(["-f", "lavfi", "-t", f"{slide_dur:.2f}", "-i", "color=c=#141824:s=1080x1920:r=25"])

    filter_parts: list[str] = []
    header_tf = _ffmpeg_filter_path(header_file)

    for idx, raw_price in enumerate(prices):
        price_file = work_dir / f"price_{idx}.txt"
        price_file.write_text(format_price_label(raw_price), encoding="utf-8")
        price_tf = _ffmpeg_filter_path(price_file)
        filter_parts.append(
            f"[{idx}:v]scale=1080:1920:force_original_aspect_ratio=decrease,"
            f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=#141824,setsar=1,fps=25,format=yuv420p,"
            f"drawbox=x=0:y=0:w=1080:h=210:color=#0B0E17@0.78:t=fill,"
            f"drawbox=x=180:y=1580:w=720:h=150:color=#E53935@0.92:t=fill,"
            f"drawtext={font_opt}textfile='{header_tf}':fontcolor=white:fontsize=46:x=(w-text_w)/2:y=82,"
            f"drawtext={font_opt}textfile='{price_tf}':fontcolor=white:fontsize=74:x=(w-text_w)/2:y=1618"
            f"[v{idx}]"
        )

    cta_idx = len(image_paths)
    cta_title_tf = _ffmpeg_filter_path(cta_title_file)
    cta_chan_tf = _ffmpeg_filter_path(cta_channel_file)
    filter_parts.append(
        f"[{cta_idx}:v]setsar=1,fps=25,format=yuv420p,"
        f"drawtext={font_opt}textfile='{header_tf}':fontcolor=#FFD54F:fontsize=50:x=(w-text_w)/2:y=560,"
        f"drawtext={font_opt}textfile='{cta_title_tf}':fontcolor=white:fontsize=56:line_spacing=20:x=(w-text_w)/2:y=820,"
        f"drawtext={font_opt}textfile='{cta_chan_tf}':fontcolor=#4FC3F7:fontsize=64:x=(w-text_w)/2:y=1080"
        f"[v{cta_idx}]"
    )

    prev_label = "v0"
    for idx in range(1, total_slides):
        offset = round(idx * (slide_dur - xfade_dur), 2)
        out_label = "vout" if idx == total_slides - 1 else f"xf{idx}"
        filter_parts.append(
            f"[{prev_label}][v{idx}]xfade=transition=fade:duration={xfade_dur:.2f}:offset={offset:.2f}[{out_label}]"
        )
        prev_label = out_label

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[vout]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-r",
            "25",
            str(output_path),
        ]
    )
    return cmd


async def _prepare_slide_images(items: list[dict[str, Any]], work_dir: Path, direct: bool = True) -> tuple[list[Path], list[str]]:
    image_paths: list[Path] = []
    prices: list[str] = []

    for idx, item in enumerate(items):
        dest = work_dir / f"slide_{idx}.jpg"
        photo_ref = str(item.get("photo_ref") or "").strip()
        photo_url = str(item.get("photo_url") or "").strip()

        if photo_ref and Path(photo_ref).is_file():
            shutil.copy2(photo_ref, dest)
        elif photo_url.startswith(("http://", "https://")) or photo_ref.startswith(("http://", "https://")):
            url = photo_url if photo_url.startswith(("http://", "https://")) else photo_ref
            downloaded = await download_product_images([url], max_images=1, direct=direct)
            if not downloaded:
                continue
            dest.write_bytes(downloaded[0])
        else:
            continue

        image_paths.append(dest)
        prices.append(str(item.get("price") or ""))

    return image_paths, prices


def _run_ffmpeg_sync(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg exited with {proc.returncode}: {proc.stderr[-600:]}")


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
        image_paths, prices = await _prepare_slide_images(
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
            channel_mention=config.channel_id,
            font_path=resolve_cyrillic_font(),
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
            f"Собрано товаров: {len(image_paths)} | Канал: {html.escape(config.channel_id)}"
        )

        for attempt in range(1, attempts + 1):
            try:
                await bot.send_video(
                    chat_id=config.admin_telegram_id,
                    video=FSInputFile(str(output_path)),
                    caption=caption,
                    parse_mode="HTML",
                    width=1080,
                    height=1920,
                    supports_streaming=True,
                )
                db.mark_ny_video_sent(date_key)
                logger.info("Новогодний ролик за %s отправлен админу (попытка %s)", date_key, attempt)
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
