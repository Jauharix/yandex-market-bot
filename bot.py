"""Админский Telegram-бот и планировщик отложенного постинга на aiogram 3 + APScheduler."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import replace
from datetime import datetime, time as dt_time, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx
from outbound_http import async_client, proxy_active, proxy_url
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from alerts import notify_admin
from card_renderer import download_product_images, render_product_card, save_card_image
from config import Config, load_config
from db import Database, utc_after_minutes, utc_now_iso
from deal_finder import DealCandidate, find_best_deals
from digest import build_digest_text, send_daily_digest
from llm import (
    LLMClient,
    build_ad_label,
    build_llm_client,
    generate_or_template,
    strip_html_tags,
)
from manual_card import manual_fsm_data, parse_manual_card
from market_research import (
    PRICE_CHECK_BLOCKED,
    PRICE_CHECK_VERIFIED,
    compare_candidate,
    evaluate_price_gate,
    fetch_yandex_candidate,
    find_deals,
)
from adroi_organic import handle_chat_member_update, sync_organic_to_adroi
from deal_guard import autonomous_watchdog_job, verify_deal_before_publish
from deal_metrics import start_click_server, telegram_post_text
from new_year import (
    NEW_YEAR_SLOTS,
    NY_VIDEO_HOUR,
    NY_VIDEO_MINUTE,
    is_new_year_period,
    retry_failed_video_uploads,
    run_daily_ny_video_job,
    run_new_year_slot,
)
from vk_clips_uploader import is_vk_clips_configured
from youtube_uploader import is_youtube_configured
from monetization import (
    BLOCKED_STATUS,
    block_unmonetized,
    check_monetization,
    has_partner_marker,
    replace_affiliate_url,
)
from partner_link import resolve_partner_link
from postcard import attach_partner_link, build_cozy_content, build_minimal_content
from publishing import after_telegram_publish, is_ambiguous_delivery_error, publish_post
from scraper import canonical_yandex_image_key, dedupe_image_urls, scrape_product
from yandex_affiliate import (
    AffiliateAPIError,
    YandexAffiliateClient,
    extract_erid_from_url,
    normalize_market_url,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("yanmarket_bot")

URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


class PostFlow(StatesGroup):
    confirm_duplicate = State()
    wait_erid = State()
    wait_manual_details = State()
    wait_manual_link = State()
    wait_manual_erid = State()
    wait_photo = State()
    wait_replace_photo = State()
    wait_fix_link = State()
    wait_manual_card = State()


class AdminOnlyMiddleware(BaseMiddleware):
    """Пропускает только сообщения и нажатия от ADMIN_TELEGRAM_ID."""

    def __init__(self, admin_id: int) -> None:
        self.admin_id = admin_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if not user or user.id != self.admin_id:
            if isinstance(event, CallbackQuery):
                await event.answer("Доступ запрещён.", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("⛔ Это приватный админ-бот.")
            return None
        return await handler(event, data)


def extract_url_and_note(text: str) -> tuple[str, str]:
    match = URL_REGEX.search(text or "")
    if not match:
        return "", (text or "").strip()
    url = match.group(0).rstrip(".,);!")
    note = (text[: match.start()] + " " + text[match.end() :]).strip()
    note = re.sub(r"\s+", " ", note)
    return url, note


def format_local_dt(iso_str: str | None, tz_name: str) -> str:
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone(ZoneInfo(tz_name))
        return local_dt.strftime("%d.%m.%Y %H:%M")
    except Exception:
        return iso_str


def build_service_header(post: dict[str, Any]) -> str:
    """Компактная 1-строчная служебная шапка предпросмотра для админа (в канал не уходит)."""
    parts: list[str] = []
    promise = str(post.get("promise") or "").strip()
    if promise:
        rew_pct = post.get("reward_pct")
        pct_str = f" ({float(rew_pct):.1f}%)" if rew_pct else ""
        parts.append(f"💰 {html.escape(promise)}{pct_str}")
    stock = str(post.get("stock_amount") or "").strip()
    if stock:
        parts.append(f"Ост: {html.escape(stock)}")
    wb_price = str(post.get("wb_price") or "").strip()
    if wb_price:
        wb_clean = wb_price if "₽" in wb_price else f"{wb_price} ₽"
        parts.append(f"WB: {html.escape(wb_clean)}")
    original = str(post.get("original_url") or "").strip()
    if original.startswith("http"):
        safe_original = html.escape(original, quote=True)
        parts.append(f'<a href="{safe_original}">Открыть товар на ЯМ</a>')
    return " · ".join(parts) if parts else "📋 Предпросмотр поста"


def build_preview_keyboard(post_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Опубликовать в канал",
                    callback_data=f"pub:{post_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🕒 В отложенный постинг (очередь)",
                    callback_data=f"queue:{post_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Обновить карточку",
                    callback_data=f"regen:{post_id}",
                ),
                InlineKeyboardButton(
                    text="🖼 Фото",
                    callback_data=f"photo:{post_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔗 Партнёрская ссылка (/cc/)",
                    callback_data=f"link:{post_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=f"cancel:{post_id}",
                )
            ],
        ]
    )


def _cards_dir(config: Config) -> str:
    return str(Path(config.db_path).parent / "cards")


def _active_promo(db: Database, config: Config) -> str:
    stored = db.get_setting("active_promo", "").strip()
    if stored == "__NONE__":
        return ""
    return stored or config.default_promo_code


def _effective_show_erid(config: Config) -> bool:
    return bool(config.show_erid or config.show_ad_footer)


def is_within_post_window(
    now_local: datetime,
    start_hhmm: str = "09:00",
    end_hhmm: str = "22:00",
) -> bool:
    """Проверяет, попадает ли локальное время в рабочее окно [start, end)."""
    def _parse(val: str, fallback: dt_time) -> dt_time:
        try:
            hh, mm = val.strip().split(":", 1)
            return dt_time(int(hh), int(mm))
        except Exception:
            return fallback

    start_t = _parse(start_hhmm, dt_time(9, 0))
    end_t = _parse(end_hhmm, dt_time(22, 0))
    current_t = now_local.time().replace(second=0, microsecond=0)
    if start_t <= end_t:
        return start_t <= current_t < end_t
    return current_t >= start_t or current_t < end_t


def _is_short_cc_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return "/cc/" in low or "ya.cc/" in low or "yandex.cc/" in low


async def build_and_render_cozy_post(
    db: Database,
    config: Config,
    affiliate: YandexAffiliateClient,
    product_info: dict[str, Any],
    *,
    original_url: str,
    normalized_key: str,
    affiliate_url: str = "",
    erid: str = "",
    price_check_status: str = "",
    verified_discount_pct: float = 0.0,
    user_note: str = "",
    status: str = "draft",
    require_photo: bool = False,
    require_cc_link: bool = False,
) -> int | None:
    """Собирает COZY-карточку (Pillow + минималистичный caption) и сохраняет в БД.

    Не теряет поля Affiliate API (shortUrl, productPhoto, title, price, discount, promise, stockAmount).
    При require_photo=True / require_cc_link=True возвращает None, если нет фото или /cc/-ссылки.
    """
    promo = str(product_info.get("promo_code") or "").strip() or _active_promo(db, config)
    info = dict(product_info)
    info["promo_code"] = promo

    chosen_url = (affiliate_url or info.get("affiliate_url") or "").strip()
    resolved_erid = (erid or info.get("erid") or config.yandex_default_erid).strip()

    image_urls = dedupe_image_urls([str(u).strip() for u in (info.get("images") or []) if str(u).strip()], limit=3)
    if not image_urls and info.get("photo_url"):
        image_urls = dedupe_image_urls([str(info["photo_url"]).strip()], limit=3)
    if not image_urls and info.get("photo_ref") and str(info["photo_ref"]).startswith("http"):
        image_urls = dedupe_image_urls([str(info["photo_ref"]).strip()], limit=3)

    if not chosen_url and original_url.startswith("http") and affiliate.is_configured:
        api_res, via_api = await affiliate.safe_create_link_full(original_url, erid=resolved_erid)
        if via_api and api_res is not None:
            chosen_url = api_res.short_url or api_res.best_url
            resolved_erid = api_res.erid or resolved_erid
            if api_res.title and len(api_res.title) > len(str(info.get("title") or "")):
                info["title"] = api_res.title
            if api_res.product_photo:
                api_key = canonical_yandex_image_key(api_res.product_photo)
                rest = [u for u in image_urls if canonical_yandex_image_key(u) != api_key]
                image_urls = dedupe_image_urls([api_res.product_photo, *rest], limit=3)
            if api_res.price_rub and api_res.price_rub > 0:
                info["price"] = int(round(api_res.price_rub))
                if api_res.discount_pct and 0 < api_res.discount_pct < 95:
                    info["old_price"] = int(round(api_res.price_rub / (1.0 - api_res.discount_pct / 100.0)))
                    verified_discount_pct = round(api_res.discount_pct, 1)
            if api_res.promise:
                info["promise"] = api_res.promise
            if getattr(api_res, "reward_rub", None) is not None:
                info["reward_rub"] = api_res.reward_rub
            if getattr(api_res, "reward_pct", None) is not None:
                info["reward_pct"] = api_res.reward_pct
            if api_res.stock_amount:
                info["stock_amount"] = api_res.stock_amount
            if api_res.potential_discount:
                info["potential_discount"] = api_res.potential_discount

    if require_cc_link and affiliate.is_configured and not _is_short_cc_url(chosen_url):
        logger.warning("Пропуск '%s': Affiliate API не вернул короткую /cc/-ссылку", info.get("title", "")[:50])
        return None

    if not chosen_url:
        chosen_url = original_url

    show_erid = _effective_show_erid(config)
    content = build_cozy_content(
        info,
        chosen_url,
        resolved_erid,
        config.ad_label_template,
        config.ad_label_no_erid,
        show_erid=show_erid,
    )

    direct_dl = getattr(config, "direct_image_download", True)
    photo_ref = str(info.get("photo_ref") or info.get("photo_url") or "")
    downloaded: list[bytes] = []
    if image_urls:
        downloaded = await download_product_images(image_urls[:2], max_images=1, direct=direct_dl)

    if require_photo and not downloaded:
        logger.warning("Пропуск '%s': не удалось скачать ни одного реального фото", info.get("title", "")[:50])
        return None

    if downloaded:
        try:
            card_bytes = render_product_card(info, downloaded)
            photo_ref = save_card_image(card_bytes, output_dir=_cards_dir(config))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Не удалось отрендерить Pillow-карточку: %s", exc)
            if require_photo:
                return None

    post_id = db.create_post(
        {
            "original_url": original_url,
            "normalized_key": normalized_key,
            "user_note": user_note,
            "title": str(info.get("title") or ""),
            "price": str(info.get("price") or ""),
            "promise": str(info.get("promise") or ""),
            "reward_rub": float(info.get("reward_rub") or 0.0),
            "reward_pct": float(info.get("reward_pct") or 0.0),
            "potential_discount": str(info.get("potential_discount") or ""),
            "stock_amount": str(info.get("stock_amount") or ""),
            "description": str(info.get("description") or ""),
            "photo_ref": photo_ref,
            "photo_url": image_urls[0] if image_urls else str(info.get("photo_url") or ""),
            "affiliate_url": chosen_url,
            "affiliate_full_url": chosen_url,
            "erid": resolved_erid,
            "post_text": content.post_text,
            "video_script_json": json.dumps(content.video_script, ensure_ascii=False),
            "status": status,
            "price_check_status": price_check_status,
            "wb_price": str(info.get("wb_price") or ""),
            "ozon_price": str(info.get("ozon_price") or ""),
            "verified_discount_pct": verified_discount_pct,
            "rating": str(info.get("rating") or ""),
            "reviews_count": int(info.get("reviews_count") or 0),
            "promo_code": promo,
        }
    )
    logger.info(
        "Пост #%s создан (%s): price=%s ₽, discount=%.1f%%, reward_rub=%.2f ₽, reward_pct=%.2f%%",
        post_id,
        str(info.get("title") or "")[:40],
        info.get("price") or "",
        verified_discount_pct,
        float(info.get("reward_rub") or 0.0),
        float(info.get("reward_pct") or 0.0),
    )
    db.mark_product_seen(normalized_key, title=str(info.get("title") or ""))
    return post_id


async def send_post_content(
    bot: Bot,
    chat_id: int | str,
    text: str,
    photo_ref: str = "",
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Отправляет пост с фото (локальный файл, file_id или URL) либо текстом."""
    clean_photo = (photo_ref or "").strip()
    visible_len = len(strip_html_tags(text))

    if clean_photo and visible_len <= 1024:
        photo_arg: Any = clean_photo
        if not clean_photo.startswith(("http://", "https://")) and Path(clean_photo).is_file():
            photo_arg = FSInputFile(clean_photo)
        try:
            return await bot.send_photo(
                chat_id=chat_id,
                photo=photo_arg,
                caption=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except TelegramBadRequest as exc:
            logger.warning("Не удалось отправить фото напрямую (%s): %s", clean_photo[:80], exc)
            if clean_photo.startswith("http"):
                try:
                    async with async_client(timeout=15.0, follow_redirects=True) as client:
                        img_resp = await client.get(clean_photo)
                    if img_resp.status_code == 200 and img_resp.content:
                        file_obj = BufferedInputFile(img_resp.content, filename="product.jpg")
                        return await bot.send_photo(
                            chat_id=chat_id,
                            photo=file_obj,
                            caption=text,
                            parse_mode="HTML",
                            reply_markup=reply_markup,
                        )
                except Exception as dl_exc:
                    logger.warning("Не удалось скачать фото по URL: %s", dl_exc)

    if clean_photo and visible_len > 1024:
        try:
            photo_arg = FSInputFile(clean_photo) if Path(clean_photo).is_file() else clean_photo
            await bot.send_photo(chat_id=chat_id, photo=photo_arg)
        except Exception:
            pass

    return await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        reply_markup=reply_markup,
        disable_web_page_preview=True,
    )


async def send_admin_preview(bot: Bot, admin_id: int, post: dict[str, Any]) -> None:
    header = build_service_header(post)
    preview_text = f"{header}\n{'─' * 24}\n{post['post_text']}"
    await send_post_content(
        bot=bot,
        chat_id=admin_id,
        text=preview_text,
        photo_ref=post.get("photo_ref") or "",
        reply_markup=build_preview_keyboard(int(post["id"])),
    )


def create_router(
    config: Config,
    db: Database,
    affiliate: YandexAffiliateClient,
    llm: LLMClient,
) -> Router:
    router = Router()

    async def finalize_and_preview(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        await state.clear()

        status_msg = await message.answer("🖼 Собираю карточку товара...")

        product_info = {
            "title": data.get("title", ""),
            "brand": data.get("brand", ""),
            "price": data.get("price", ""),
            "promise": data.get("promise", ""),
            "potential_discount": data.get("potential_discount", ""),
            "stock_amount": data.get("stock_amount", ""),
            "wb_price": data.get("wb_price", ""),
            "ozon_price": data.get("ozon_price", ""),
            "old_price": data.get("old_price", ""),
            "rating": data.get("rating", ""),
            "reviews_count": data.get("reviews_count", 0),
            "bought_text": data.get("bought_text", ""),
            "promo_code": data.get("promo_code", "") or _active_promo(db, config),
            "photo_url": data.get("photo_url", "") or data.get("photo_ref", ""),
            "photo_ref": data.get("photo_ref", "") or data.get("photo_url", ""),
            "images": data.get("images") or [],
            "description": data.get("description", ""),
        }
        affiliate_url = data.get("affiliate_url") or data.get("original_url", "")
        erid = data.get("erid", "")

        post_id = await build_and_render_cozy_post(
            db,
            config,
            affiliate,
            product_info,
            original_url=data["original_url"],
            normalized_key=data["normalized_key"],
            affiliate_url=affiliate_url,
            erid=erid,
            price_check_status=data.get("price_check_status", ""),
            verified_discount_pct=float(data.get("verified_discount_pct", 0) or 0),
            user_note=data.get("user_note", ""),
        )
        if not post_id:
            await status_msg.delete()
            await message.answer("⚠️ Не удалось собрать карточку товара.")
            return

        post = db.get_post(post_id)
        try:
            await status_msg.delete()
        except Exception:
            pass
        if post:
            await send_admin_preview(message.bot, config.admin_telegram_id, post)

    async def proceed_after_dup_check(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        original_url = data["original_url"]

        if affiliate.is_configured:
            url_erid = extract_erid_from_url(original_url) or config.yandex_default_erid
            await run_api_step(message, state, erid=url_erid)
            return

        # Фолбэк-режим без API-токена: лёгкий парсинг HTML/OpenGraph
        wait_msg = await message.answer(
            "ℹ️ API-токен Яндекс Маркета не задан — пробую аккуратно прочитать карточку товара..."
        )
        scraped = await scrape_product(original_url)
        await wait_msg.delete()

        await state.update_data(
            title=scraped.title,
            price=scraped.price,
            description=scraped.description,
            photo_ref=scraped.photo_url,
        )

        if (scraped.blocked or not scraped.title) and not data.get("user_note"):
            await state.set_state(PostFlow.wait_manual_details)
            reason = scraped.error or "карточка не отдала метаданные"
            await message.answer(
                f"⚠️ Не удалось автоматически прочитать товар ({html.escape(reason)}).\n"
                "Напишите в одном сообщении: <b>название, примерную цену и пару характеристик/заметку</b>.",
                parse_mode="HTML",
            )
            return

        await ask_manual_link(message, state)

    async def run_api_step(
        message: Message,
        state: FSMContext,
        erid: str = "",
        custom_ready_link: str = "",
    ) -> None:
        data = await state.get_data()
        original_url = data["original_url"]
        wait_msg = await message.answer("🔗 Запрашиваю партнёрскую ссылку и данные товара через API Яндекс Маркета...")

        try:
            res = await affiliate.create_link(original_url, erid=erid)
            await wait_msg.delete()
        except AffiliateAPIError as exc:
            await notify_admin(
                message.bot,
                config,
                "❌ Ошибка API Яндекс Маркета при генерации партнёрской ссылки: "
                f"<code>{html.escape(str(exc))}</code>. Переключаюсь на ручной фолбэк.",
                alert=True,
            )
            await wait_msg.edit_text(
                f"⚠️ Не удалось получить ссылку через API Яндекс Маркета:\n<code>{html.escape(str(exc))}</code>\n\n"
                "Переключаюсь на ручной фолбэк: пробую прочитать страницу или запросить данные вручную.",
                parse_mode="HTML",
            )
            scraped = await scrape_product(original_url)
            await state.update_data(
                title=scraped.title,
                price=scraped.price,
                description=scraped.description,
                photo_ref=scraped.photo_url,
                erid=erid,
            )
            if custom_ready_link:
                await state.update_data(
                    affiliate_url=custom_ready_link,
                    affiliate_full_url=custom_ready_link,
                )
                await check_photo_and_finish(message, state)
                return
            if (scraped.blocked or not scraped.title) and not data.get("user_note"):
                await state.set_state(PostFlow.wait_manual_details)
                await message.answer(
                    "Напишите в одном сообщении <b>название, цену и короткое описание товара</b>:",
                    parse_mode="HTML",
                )
            else:
                await ask_manual_link(message, state)
            return

        chosen_short = custom_ready_link or res.best_url or original_url
        chosen_full = custom_ready_link or res.full_url or chosen_short
        resolved_erid = (
            extract_erid_from_url(custom_ready_link)
            or res.erid
            or erid
        )

        await state.update_data(
            title=res.title or data.get("title", ""),
            price=res.price or data.get("price", ""),
            promise=res.promise,
            potential_discount=res.potential_discount,
            stock_amount=res.stock_amount,
            photo_ref=res.product_photo or data.get("photo_ref", ""),
            affiliate_url=chosen_short,
            affiliate_full_url=chosen_full,
            erid=resolved_erid,
        )
        await check_photo_and_finish(message, state)

    async def ask_manual_link(message: Message, state: FSMContext) -> None:
        await state.set_state(PostFlow.wait_manual_link)
        await message.answer(
            "🔗 Вставьте <b>готовую партнёрскую ссылку</b> из кабинета Дистрибуции Яндекса "
            "(если в ней уже есть <code>?erid=...</code>, я извлеку его автоматически).\n"
            "Или отправьте <code>-</code> для черновика без партнёрки: такой пост "
            "<b>не будет опубликован</b> (защита комиссии) и потребует готовую ссылку.",
            parse_mode="HTML",
        )

    async def check_photo_and_finish(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        if data.get("photo_ref"):
            await finalize_and_preview(message, state)
            return

        await state.set_state(PostFlow.wait_photo)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="➡️ Продолжить без фото", callback_data="skip_photo")]
            ]
        )
        await message.answer(
            "🖼 Картинка товара не найдена автоматически.\n"
            "Пришлите фото товара (картинкой или ссылкой) или нажмите «Продолжить без фото»:",
            reply_markup=kb,
        )

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        api_mode = (
            "🟢 API Яндекс Маркета подключено"
            if affiliate.is_configured
            else "🟡 Ручной фолбэк (YANDEX_API_TOKEN не задан)"
        )
        await message.answer(
            "👋 <b>Бот автопостинга скидок Яндекс Маркета (COZY SALE) готов к работе.</b>\n\n"
            f"Режим партнёрки: {api_mode}\n"
            f"Автопубликация: <code>{'AUTO' if config.auto_publish else 'предпросмотр админу'}</code> | "
            f"Лимит: <code>{config.max_posts_per_day}/день</code> ({config.post_window_start}–{config.post_window_end} MSK)\n"
            f"Канал: <code>{html.escape(config.channel_id)}</code>\n\n"
            "<b>Как пользоваться:</b>\n"
            "• Пришлите любую ссылку Яндекс Маркета (обычную или чужую <code>/cc/</code>) — "
            "бот соберёт карточку-картинку и перебьёт ссылку на вашу.\n\n"
            "<b>Команды:</b>\n"
            "/find_now — разово найти 1–3 лучших скидки и показать превью\n"
            "/set_promo &lt;код&gt; — задать или сбросить временный промокод\n"
            "/status — посты сегодня, очередь, активный промокод и прокси\n"
            "/find &lt;запрос&gt; — сравнение цен ЯМ/WB/Ozon по запросу\n"
            "/queue — очередь отложенного постинга\n"
            "/history — последние 10 постов\n"
            "/digest — сводка за сутки\n"
            "/cancel — сбросить текущий ввод",
            parse_mode="HTML",
        )

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("Текущий шаг сброшен. Пришлите новую ссылку на товар.")

    @router.message(Command("queue"))
    async def cmd_queue(message: Message) -> None:
        items = db.list_queued_posts()
        if not items:
            await message.answer("📭 Очередь отложенного постинга пуста.")
            return
        lines = ["🕒 <b>Очередь публикаций:</b>"]
        for item in items:
            dt_str = format_local_dt(item.get("scheduled_at"), config.timezone)
            title = html.escape((item.get("title") or "Без названия")[:55])
            suffix = ""
            retry = int(item.get("retry_count") or 0)
            if retry:
                suffix = f" | ретрай {retry}, следующая попытка {format_local_dt(item.get('next_attempt_at'), config.timezone)}"
            lines.append(f"• #{item['id']} — {dt_str} — {title}{suffix}")
        await message.answer("\n".join(lines), parse_mode="HTML")

    @router.message(Command("history"))
    async def cmd_history(message: Message) -> None:
        items = db.list_recent_posts(limit=10)
        if not items:
            await message.answer("История пока пуста.")
            return
        lines = ["🗂 <b>Последние товары в базе:</b>"]
        for item in items:
            title = html.escape((item.get("title") or "Без названия")[:45])
            price = html.escape(item.get("price") or "—")
            status = html.escape(str(item.get("status") or ""))
            suffix = ""
            if item.get("status") == BLOCKED_STATUS and item.get("blocked_reason"):
                suffix = f" — {html.escape(str(item['blocked_reason'])[:90])}"
            if item.get("price_check_status") == PRICE_CHECK_VERIFIED:
                suffix += f" | ✅ выгода {float(item.get('verified_discount_pct') or 0):.0f}%"
            lines.append(f"• #{item['id']} [{status}] {title} ({price}){suffix}")
        await message.answer("\n".join(lines), parse_mode="HTML")

    @router.message(Command("digest"))
    async def cmd_digest(message: Message) -> None:
        await message.answer(build_digest_text(db, config), parse_mode="HTML")

    @router.message(Command("set_promo"))
    async def cmd_set_promo(message: Message) -> None:
        parts = (message.text or "").split(maxsplit=1)
        raw_code = parts[1].strip() if len(parts) > 1 else ""
        if not raw_code or raw_code.lower() in ("-", "off", "clear", "сброс", "нет"):
            db.set_setting("active_promo", "__NONE__")
            await message.answer("🎟 Временный промокод сброшен.")
            return
        db.set_setting("active_promo", raw_code)
        await message.answer(
            f"🎟 Активный промокод установлен: <code>{html.escape(raw_code)}</code>",
            parse_mode="HTML",
        )

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        published_today = db.count_published_today(config.timezone)
        queued_count = len(db.list_queued_posts())
        seen_count = db.count_seen_products()
        promo = _active_promo(db, config) or "нет"
        try:
            now_local = datetime.now(ZoneInfo(config.timezone))
        except Exception:
            now_local = datetime.now(timezone.utc)
        in_window = is_within_post_window(now_local, config.post_window_start, config.post_window_end)
        proxy_state = (
            "🟢 активен"
            if proxy_active()
            else ("🟡 задан, но в паузе/нет socksio" if proxy_url() else "⚪ выключен (напрямую)")
        )
        api_state = "🟢 подключено" if affiliate.is_configured else "🟡 фолбэк (токен не задан)"
        await message.answer(
            "📊 <b>Состояние конвейера</b>\n\n"
            f"• Постов сегодня: <b>{published_today} / {config.max_posts_per_day}</b>\n"
            f"• Окно постинга ({html.escape(config.timezone)}): "
            f"<code>{config.post_window_start}–{config.post_window_end}</code> "
            f"({'🟢 открыто' if in_window else '⏸ закрыто'})\n"
            f"• Режим: <code>{'AUTO_PUBLISH' if config.auto_publish else 'превью админу'}</code>\n"
            f"• Очередь публикаций: <b>{queued_count}</b>\n"
            f"• Дедупликация (seen_products): <b>{seen_count}</b> (окно {config.dedup_days} дн.)\n"
            f"• Активный промокод: <code>{html.escape(promo)}</code>\n"
            f"• Партнёрское API: {api_state}\n"
            f"• OUTBOUND_PROXY (только маркетплейсы/фото): {proxy_state}\n"
            "• Telegram Bot API: 🟢 напрямую без прокси",
            parse_mode="HTML",
        )

    def _build_ops_health_summary() -> str:
        yt_ok = is_youtube_configured(
            config.youtube_client_id,
            config.youtube_client_secret,
            config.youtube_refresh_token,
        )
        vk_ok = is_vk_clips_configured(config.vk_clips_token, config.vk_group_id)
        outbox_dir = Path(config.daily_video_outbox_dir)
        outbox_files = sorted(outbox_dir.glob("*.mp4")) if outbox_dir.is_dir() else []
        recent = db.list_recent_video_uploads(limit=6)
        try:
            today_msk = datetime.now(ZoneInfo(config.timezone)).strftime("%Y-%m-%d")
        except Exception:
            today_msk = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        yt_today = db.count_youtube_uploads_for_date(today_msk)
        slots_lbl = ", ".join(f"{hh:02d}:{mm:02d}" for hh, mm in config.daily_video_slots)
        posts_24h = db.count_published_since(hours=24)
        videos_24h = db.count_uploaded_videos_since(hours=24)
        skips_24h = db.get_quality_skips_stats(hours=24)
        health = db.get_pipeline_health()
        ollama_state = health.get("ollama", {}).get("status", "fallback")
        parser_state = health.get("parser", {}).get("status", "н/д")
        skip_top = ", ".join(f"{k}={v}" for k, v in list((skips_24h.get("by_reason") or {}).items())[:3]) or "нет"

        lines = [
            "🎬 <b>Статус контент-завода @lovec_ym</b>",
            f"• За 24ч: постов=<b>{posts_24h}</b> | видео выгружено=<b>{videos_24h}</b>",
            f"• Отсевы качества (24ч): <b>{skips_24h.get('total', 0)}</b> ({html.escape(skip_top)})",
            f"• Компоненты: парсер=<code>{html.escape(parser_state)}</code> | Ollama=<code>{html.escape(ollama_state)}</code>",
            f"• Слоты видео: <b>{'включены' if config.daily_video_enabled else 'выключены'}</b> ({slots_lbl} МСК)",
            f"• YouTube Shorts: {'🟢 заданы' if yt_ok else '⚪ не заданы'} | квота сегодня: <b>{yt_today}/{config.youtube_max_daily_uploads}</b>",
            f"• VK Клипы (token+group_id): {'🟢 заданы' if vk_ok else '⚪ не заданы'}",
            f"• Файлов в outbox: <b>{len(outbox_files)}</b> (<code>{html.escape(str(outbox_dir))}</code>)",
            "",
            "<b>Последние загрузки:</b>",
        ]
        if not recent:
            lines.append("• записей пока нет")
        else:
            for row in recent:
                lines.append(
                    f"• <code>{html.escape(str(row['date_key']))}</code> [{html.escape(str(row['platform']))}]: "
                    f"<b>{html.escape(str(row['status']))}</b> (попыток: {int(row.get('attempts') or 0)})"
                )
        raw_funnel = db.get_setting("last_organic_funnel_json", "").strip()
        if raw_funnel:
            try:
                f_data = json.loads(raw_funnel)
                fn = f_data.get("funnel") or {}
                lines.append("")
                lines.append(f"<b>Органическая воронка ({html.escape(str(f_data.get('synced_at_msk') or ''))} МСК):</b>")
                for key, lbl in (("youtube", "YT Shorts"), ("vk", "VK Клипы")):
                    b = fn.get(key) or {}
                    v2j = f"{b['view_to_join_pct']:.2f}%" if b.get("view_to_join_pct") is not None else "н/д"
                    j2c = f"{b['join_to_click_pct']:.2f}%" if b.get("join_to_click_pct") is not None else "н/д"
                    views = b["views"] if b.get("views") is not None else "н/д"
                    lines.append(
                        f"• {lbl}: видео={b.get('videos', 0)}, просм={views}, вступл={b.get('joins', 0)}, "
                        f"клики={b.get('clicks', 0)} ({v2j} / {j2c})"
                    )
            except Exception:
                pass
        return "\n".join(lines)

    @router.message(Command("video_status"))
    async def cmd_video_status(message: Message) -> None:
        await message.answer(_build_ops_health_summary(), parse_mode="HTML")

    @router.message(Command("health"))
    async def cmd_health(message: Message) -> None:
        await message.answer(_build_ops_health_summary(), parse_mode="HTML")

    @router.message(Command("video_retry"))
    async def cmd_video_retry(message: Message) -> None:
        results = await retry_failed_video_uploads(db, config, force=True)
        if not results:
            await message.answer("ℹ️ Нет failed-роликов в outbox для повторной загрузки.")
            return
        lines = ["🔁 <b>Результат дозалива из outbox:</b>"]
        for item in results:
            err_part = f" ({html.escape(str(item['error'])[:80])})" if item.get("error") else ""
            lines.append(
                f"• <code>{html.escape(str(item['date_key']))}</code> [{html.escape(str(item['platform']))}]: "
                f"<b>{html.escape(str(item['status']))}</b>{err_part}"
            )
        await message.answer("\n".join(lines), parse_mode="HTML")

    @router.message(Command("find_now"))
    async def cmd_find_now(message: Message) -> None:
        wait_msg = await message.answer(
            "🔎 Ищу 1–3 лучших скидки (рейтинг/отзывы/история цен + сравнение WB)..."
        )
        deals = await find_best_deals(config, db, limit=3, affiliate=affiliate)
        try:
            await wait_msg.delete()
        except Exception:
            pass
        if not deals:
            await message.answer(
                "😔 Подходящих скидок сейчас не найдено (или все уже были за последние 7 дней)."
            )
            return

        promo = _active_promo(db, config)
        sent_count = 0
        for deal in deals:
            post_id = await build_and_render_cozy_post(
                db,
                config,
                affiliate,
                deal.as_post_info(promo_code=promo),
                original_url=deal.url or f"https://market.yandex.ru/product/{deal.product_id}",
                normalized_key=deal.normalized_key,
                affiliate_url=deal.affiliate_url,
                erid=deal.erid,
                price_check_status=PRICE_CHECK_VERIFIED,
                verified_discount_pct=deal.discount_pct,
                require_photo=True,
                require_cc_link=affiliate.is_configured,
            )
            if not post_id:
                continue
            post = db.get_post(post_id)
            if post:
                await send_admin_preview(message.bot, config.admin_telegram_id, post)
                sent_count += 1
        if sent_count == 0:
            await message.answer(
                "😔 Кандидаты отфильтрованы (не удалось получить реальное фото или /cc/-ссылку)."
            )

    @router.message(Command("find"))
    async def cmd_find(message: Message) -> None:
        """Реальный поиск выгоды: compare_prices по ЯМ/WB/Ozon + минималистичная карточка."""
        parts = (message.text or "").split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else ""
        if len(query) < 2:
            await message.answer("Формат: <code>/find наушники беспроводные</code>", parse_mode="HTML")
            return

        wait_msg = await message.answer(
            f"🔎 Сверяю цены: <code>{html.escape(query)}</code> "
            "(Яндекс Маркет / Wildberries / Ozon)...",
            parse_mode="HTML",
        )
        check = await fetch_yandex_candidate(query, config)
        # Никаких черновиков-заглушек: без реальной цены/названия ЯМ честно сообщаем о неудаче
        if not (check.ym_price and check.title):
            await wait_msg.edit_text(
                f"⚠️ <b>«{html.escape(query)}»: данных Яндекс Маркета сейчас нет</b>\n"
                f"Причина: {html.escape(check.reason)}\n"
                "Черновик не создан. Попробуйте позже или другой запрос / пришлите ссылку на товар.",
                parse_mode="HTML",
            )
            await notify_admin(
                message.bot,
                config,
                f"⚠️ /find «{html.escape(query)}»: нет данных ЯМ, черновик не создан",
                alert=True,
            )
            return
        # При REQUIRE_PRICE_CHECK=false карточка формируется и при заблокированных WB/Ozon
        if not check.ok and config.require_price_check:
            outcomes = ", ".join(f"{k}: {v}" for k, v in sorted(check.outcomes.items()))
            text = (
                f"⛔ <b>«{html.escape(query)}» не прошёл отбор</b>\n"
                f"Причина: {html.escape(check.reason)}\n"
                f"Источники: <code>{html.escape(outcomes) or 'нет ответа'}</code>\n"
                "Публикация и очередь закрыты: выгода не доказана."
            )
            await wait_msg.edit_text(text, parse_mode="HTML")
            await notify_admin(message.bot, config, text, alert=True)
            return

        affiliate_url = ""
        erid = check.erid
        api_res = None
        if affiliate.is_configured and check.url:
            api_res, via_api = await affiliate.safe_create_link_full(check.url)
            if via_api and api_res is not None:
                affiliate_url = api_res.short_url or api_res.best_url
                erid = api_res.erid or erid

        image_list = [check.image_url] if check.image_url else []
        if api_res and api_res.product_photo:
            api_key = canonical_yandex_image_key(api_res.product_photo)
            rest = [u for u in image_list if canonical_yandex_image_key(u) != api_key]
            image_list = dedupe_image_urls([api_res.product_photo, *rest], limit=3)
        else:
            image_list = dedupe_image_urls(image_list, limit=3)

        product_info = {
            "title": (api_res.title if api_res and len(api_res.title) > len(check.title) else check.title),
            "price": (api_res.price_rub if api_res and api_res.price_rub else check.ym_price),
            "wb_price": check.wb_price,
            "ozon_price": check.ozon_price,
            "old_price": check.old_price,
            "rating": check.rating or "",
            "reviews_count": check.rating_count or 0,
            "promo_code": check.promo_code or _active_promo(db, config),
            "photo_url": image_list[0] if image_list else "",
            "images": image_list[:2],
            "promise": api_res.promise if api_res else "",
            "stock_amount": api_res.stock_amount if api_res else "",
            "potential_discount": api_res.potential_discount if api_res else "",
        }
        fields_status = PRICE_CHECK_VERIFIED if check.ok else ""
        post_id = await build_and_render_cozy_post(
            db,
            config,
            affiliate,
            product_info,
            original_url=check.url or f"find:{query.lower()}",
            normalized_key=normalize_market_url(check.url) or f"find:{query.lower()}",
            affiliate_url=affiliate_url,
            erid=erid,
            price_check_status=fields_status,
            verified_discount_pct=round(check.discount_pct, 1),
        )
        post = db.get_post(post_id) if post_id else None
        await wait_msg.delete()
        if post:
            await send_admin_preview(message.bot, config.admin_telegram_id, post)
            summary = f"✅ Находка #{post_id}: ЯМ {check.ym_price:.0f} ₽" if check.ym_price else f"✅ Находка #{post_id}"
            if check.discount_pct > 0 and check.best_competitor_price:
                summary += f", выгода {check.discount_pct:.1f}%"
            if not check.complete:
                summary += " (WB/Ozon недоступны, сравнение частичное)"
            await notify_admin(message.bot, config, summary)

    @router.callback_query(PostFlow.confirm_duplicate, F.data == "dup:continue")
    async def cb_dup_continue(callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
            data = await state.get_data()
            if data.get("partner_ready"):
                await finalize_and_preview(callback.message, state)
            else:
                await proceed_after_dup_check(callback.message, state)

    @router.callback_query(PostFlow.confirm_duplicate, F.data == "dup:cancel")
    async def cb_dup_cancel(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.answer("Отменено")
        if callback.message:
            await callback.message.edit_text("❌ Добавление дубля отменено.")

    @router.callback_query(PostFlow.wait_erid, F.data.startswith("erid:"))
    async def cb_wait_erid(callback: CallbackQuery, state: FSMContext) -> None:
        action = callback.data.split(":", 1)[1]
        await callback.answer()
        erid_val = config.yandex_default_erid if action == "default" else ""
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
            await run_api_step(callback.message, state, erid=erid_val)

    @router.message(PostFlow.wait_erid)
    async def msg_wait_erid(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip()
        if raw.startswith("http://") or raw.startswith("https://"):
            url_erid = extract_erid_from_url(raw)
            await run_api_step(message, state, erid=url_erid, custom_ready_link=raw)
            return

        if raw in ("-", "нет", "skip"):
            raw = ""
        await run_api_step(message, state, erid=raw)

    @router.message(PostFlow.wait_manual_details)
    async def msg_manual_details(message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if not text:
            await message.answer("Напишите хотя бы название или пару слов о товаре.")
            return
        data = await state.get_data()
        combined_note = f"{data.get('user_note', '')} {text}".strip()
        await state.update_data(
            title=data.get("title") or text[:80],
            user_note=combined_note,
        )
        await ask_manual_link(message, state)

    @router.message(PostFlow.wait_manual_link)
    async def msg_manual_link(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip()
        data = await state.get_data()
        if raw in ("-", "skip"):
            chosen_link = data["original_url"]
        else:
            url_match = URL_REGEX.search(raw)
            if not url_match:
                await message.answer("Не вижу ссылки. Вставьте URL (начинается с http/https) или `-`.")
                return
            chosen_link = url_match.group(0).rstrip(".,);!")

        found_erid = extract_erid_from_url(chosen_link) or config.yandex_default_erid
        await state.update_data(
            affiliate_url=chosen_link,
            affiliate_full_url=chosen_link,
        )

        if found_erid:
            await state.update_data(erid=found_erid)
            await check_photo_and_finish(message, state)
            return

        await state.set_state(PostFlow.wait_manual_erid)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="➡️ Без erid", callback_data="manual_erid:skip")]
            ]
        )
        await message.answer(
            "🏷 В ссылке не найден <code>erid</code>. Введите его вручную или нажмите «Без erid»:",
            parse_mode="HTML",
            reply_markup=kb,
        )

    @router.callback_query(PostFlow.wait_manual_erid, F.data == "manual_erid:skip")
    async def cb_manual_erid_skip(callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        await state.update_data(erid="")
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
            await check_photo_and_finish(callback.message, state)

    @router.message(PostFlow.wait_manual_erid)
    async def msg_manual_erid(message: Message, state: FSMContext) -> None:
        erid = (message.text or "").strip()
        if erid in ("-", "нет"):
            erid = ""
        await state.update_data(erid=erid)
        await check_photo_and_finish(message, state)

    @router.callback_query(PostFlow.wait_photo, F.data == "skip_photo")
    async def cb_skip_photo(callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        await state.update_data(photo_ref="")
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
            await finalize_and_preview(callback.message, state)

    @router.message(PostFlow.wait_photo)
    async def msg_wait_photo(message: Message, state: FSMContext) -> None:
        photo_ref = ""
        if message.photo:
            photo_ref = message.photo[-1].file_id
        elif message.text and message.text.strip().startswith(("http://", "https://")):
            photo_ref = message.text.strip()
        elif message.text and message.text.strip() in ("-", "нет"):
            photo_ref = ""
        else:
            await message.answer("Пришлите изображение, прямую URL-ссылку на фото или нажмите кнопку.")
            return

        await state.update_data(photo_ref=photo_ref)
        await finalize_and_preview(message, state)

    @router.message(PostFlow.wait_replace_photo)
    async def msg_replace_photo(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        post_id = data.get("replace_post_id")
        if not post_id:
            await state.clear()
            return

        if message.photo:
            new_photo = message.photo[-1].file_id
        elif message.text and message.text.strip().startswith(("http://", "https://")):
            new_photo = message.text.strip()
        elif message.text and message.text.strip() in ("-", "удалить", "нет"):
            new_photo = ""
        else:
            await message.answer("Отправьте фото, ссылку на картинку или `-` чтобы убрать фото.")
            return

        if not new_photo:
            new_photo_ref = ""
        elif message.photo:
            new_photo_ref = new_photo
        else:
            existing_post = db.get_post(int(post_id)) or {}
            info = {
                "title": existing_post.get("title", ""),
                "price": existing_post.get("price", ""),
                "rating": existing_post.get("rating", ""),
                "reviews_count": existing_post.get("reviews_count", 0),
                "photo_url": new_photo,
            }
            new_photo_ref = new_photo
            try:
                imgs = await download_product_images([new_photo], max_images=1)
                if imgs:
                    new_photo_ref = save_card_image(render_product_card(info, imgs), output_dir=_cards_dir(config))
            except Exception as exc:
                logger.warning("Рендер нового фото #%s не прошёл: %s", post_id, exc)

        db.update_post(int(post_id), photo_ref=new_photo_ref, photo_url=new_photo)
        await state.clear()
        post = db.get_post(int(post_id))
        if post:
            await send_admin_preview(message.bot, config.admin_telegram_id, post)

    # --- Inline-кнопки предпросмотра ---

    @router.callback_query(F.data.startswith("pub:"))
    async def cb_publish_now(callback: CallbackQuery) -> None:
        post_id = int(callback.data.split(":", 1)[1])
        post = db.get_post(post_id)
        if not post:
            await callback.answer("Пост не найден в БД", show_alert=True)
            return
        if post["status"] == "published":
            await callback.answer("Этот пост уже опубликован.", show_alert=True)
            return

        await callback.answer("Публикую в канал...")
        fix_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔗 Ввести партнёрскую ссылку", callback_data=f"link:{post_id}")]
            ]
        )
        # Жёсткая защита комиссии (Y2): без партнёрского маркера в канал не уходит ничего
        result = await publish_post(
            callback.bot, db, config, post, send_post_content, reply_markup=fix_kb
        )
        if result == "published":
            await callback.message.edit_reply_markup(reply_markup=None)
            await callback.message.answer(f"✅ Пост #{post_id} опубликован в канал!")
        elif result == BLOCKED_STATUS:
            await callback.message.edit_reply_markup(reply_markup=fix_kb)
            await callback.answer("⛔ Публикация заблокирована: нет партнёрской ссылки", show_alert=True)
        else:
            await callback.message.answer(
                f"❌ Пост #{post_id} не опубликован (отказ канала). Алерт отправлен админу."
            )

    @router.callback_query(F.data.startswith("link:"))
    async def cb_fix_link(callback: CallbackQuery, state: FSMContext) -> None:
        post_id = int(callback.data.split(":", 1)[1])
        post = db.get_post(post_id)
        if not post:
            await callback.answer("Пост не найден в БД", show_alert=True)
            return
        await callback.answer()
        await state.set_state(PostFlow.wait_fix_link)
        await state.update_data(fix_post_id=post_id)
        await callback.message.answer(
            f"🔗 Пришлите готовую реферальную ссылку для поста #{post_id}: "
            "<code>market.yandex.ru/cc/...</code> или ссылку из реферальной программы "
            "(с <code>erid</code>/<code>clid</code>/<code>utm</code>).\n"
            "Работает и без YANDEX_PLACE_ID/YANDEX_CLID. Для отмены — /cancel.",
            parse_mode="HTML",
        )

    @router.message(PostFlow.wait_fix_link)
    async def msg_fix_link(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        post_id = int(data.get("fix_post_id") or 0)
        post = db.get_post(post_id)
        if not post:
            await state.clear()
            await message.answer("Пост не найден в БД.")
            return

        match = URL_REGEX.search(message.text or "")
        if not match:
            await message.answer("Не вижу ссылки. Вставьте URL, начинающийся с http/https.")
            return
        new_url = match.group(0).rstrip(".,);!")
        if new_url.rstrip("/") == str(post.get("original_url") or "").rstrip("/") or not has_partner_marker(new_url):
            await message.answer(
                "⛔ Это «голая» ссылка или ссылка без партнёрского маркера — публикация всё равно "
                "будет заблокирована. Пришлите готовую партнёрскую ссылку из кабинета Дистрибуции."
            )
            return

        old_url = str(post.get("affiliate_url") or "")
        erid = extract_erid_from_url(new_url) or str(post.get("erid") or "") or config.yandex_default_erid
        if old_url:
            new_text = replace_affiliate_url(str(post.get("post_text") or ""), old_url, new_url)
        else:
            # Ссылки ещё не было: аккуратно вставляем /cc/-ссылку вместо заглушки
            new_text = attach_partner_link(str(post.get("post_text") or ""), new_url)
        old_label = build_ad_label(str(post.get("erid") or ""), config.ad_label_template, config.ad_label_no_erid)
        new_label = build_ad_label(erid, config.ad_label_template, config.ad_label_no_erid)
        if old_label != new_label:
            new_text = new_text.replace(html.escape(old_label), html.escape(new_label))

        db.update_post(
            post_id,
            affiliate_url=new_url,
            affiliate_full_url=new_url,
            erid=erid,
            post_text=new_text,
            status="draft",
            blocked_reason="",
            retry_count=0,
            next_attempt_at=None,
        )
        await state.clear()
        updated = db.get_post(post_id)
        if updated:
            await send_admin_preview(message.bot, config.admin_telegram_id, updated)

    @router.callback_query(F.data.startswith("queue:"))
    async def cb_queue_post(callback: CallbackQuery) -> None:
        post_id = int(callback.data.split(":", 1)[1])
        post = db.get_post(post_id)
        if not post:
            await callback.answer("Пост не найден в БД", show_alert=True)
            return
        if post["status"] == "published":
            await callback.answer("Этот пост уже опубликован.", show_alert=True)
            return

        slot_utc = db.get_next_queue_slot(config.queue_interval_minutes, config.timezone)
        db.update_post(post_id, status="queued", scheduled_at=slot_utc)
        local_time = format_local_dt(slot_utc, config.timezone)

        await callback.answer(f"В очереди на {local_time}")
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(
            f"🕒 Пост #{post_id} добавлен в отложенную очередь.\n"
            f"Время публикации ({html.escape(config.timezone)}): <b>{local_time}</b>",
            parse_mode="HTML",
        )

    @router.callback_query(F.data.startswith("regen:"))
    async def cb_regenerate(callback: CallbackQuery) -> None:
        post_id = int(callback.data.split(":", 1)[1])
        post = db.get_post(post_id)
        if not post:
            await callback.answer("Пост не найден в БД", show_alert=True)
            return

        await callback.answer("Обновляю карточку...")
        info = {
            "title": post.get("title", ""),
            "price": post.get("price", ""),
            "wb_price": post.get("wb_price", ""),
            "ozon_price": post.get("ozon_price", ""),
            "rating": post.get("rating", ""),
            "reviews_count": post.get("reviews_count", 0),
            "promo_code": post.get("promo_code", "") or _active_promo(db, config),
            "photo_url": post.get("photo_url", ""),
        }
        content = build_cozy_content(
            info,
            post.get("affiliate_url") or post.get("original_url", ""),
            post.get("erid", ""),
            config.ad_label_template,
            config.ad_label_no_erid,
            show_erid=_effective_show_erid(config),
            regenerate=True,
        )
        new_photo_ref = post.get("photo_ref") or ""
        try:
            imgs = await download_product_images(
                [post.get("photo_url", "")] if post.get("photo_url") else [],
                max_images=2,
            )
            card_bytes = render_product_card(info, imgs)
            new_photo_ref = save_card_image(card_bytes, output_dir=_cards_dir(config))
        except Exception as exc:
            logger.warning("Ошибка ререндера карточки #%s: %s", post_id, exc)

        db.update_post(
            post_id,
            post_text=content.post_text,
            photo_ref=new_photo_ref,
            video_script_json=json.dumps(content.video_script, ensure_ascii=False),
        )
        updated = db.get_post(post_id)
        if updated:
            await send_admin_preview(callback.bot, config.admin_telegram_id, updated)

    @router.callback_query(F.data.startswith("photo:"))
    async def cb_replace_photo(callback: CallbackQuery, state: FSMContext) -> None:
        post_id = int(callback.data.split(":", 1)[1])
        post = db.get_post(post_id)
        if not post:
            await callback.answer("Пост не найден", show_alert=True)
            return
        await callback.answer()
        await state.set_state(PostFlow.wait_replace_photo)
        await state.update_data(replace_post_id=post_id)
        await callback.message.answer(
            f"🖼 Отправьте новое фото для поста #{post_id} (картинкой или URL), либо `-` чтобы удалить фото."
        )

    @router.callback_query(F.data.startswith("export:"))
    async def cb_export_video_json(callback: CallbackQuery) -> None:
        post_id = int(callback.data.split(":", 1)[1])
        post = db.get_post(post_id)
        if not post:
            await callback.answer("Пост не найден в БД", show_alert=True)
            return

        try:
            script_data = json.loads(post.get("video_script_json") or "{}")
        except json.JSONDecodeError:
            script_data = {"raw": post.get("video_script_json") or ""}

        export_payload = {
            "post_id": post_id,
            "product": {
                "title": post.get("title", ""),
                "price": post.get("price", ""),
                "affiliate_url": post.get("affiliate_url", ""),
                "erid": post.get("erid", ""),
                "photo_ref": post.get("photo_ref", ""),
            },
            "video_script": script_data,
        }
        raw_bytes = json.dumps(export_payload, ensure_ascii=False, indent=2).encode("utf-8")
        doc = BufferedInputFile(raw_bytes, filename=f"video_script_{post_id}.json")
        await callback.answer("Отправляю JSON...")
        await callback.message.answer_document(
            document=doc,
            caption=f"🎬 Сценарий ролика 15–25 сек для поста #{post_id}",
        )

    @router.callback_query(F.data.startswith("cancel:"))
    async def cb_cancel_post(callback: CallbackQuery) -> None:
        post_id = int(callback.data.split(":", 1)[1])
        db.update_post(post_id, status="cancelled")
        await callback.answer("Отменено")
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(f"❌ Черновик #{post_id} отменён.")

    # --- Входящее сообщение с готовой реферальной /cc/-ссылкой ---

    async def handle_partner_link(
        message: Message, state: FSMContext, partner_url: str, note: str
    ) -> None:
        wait_msg = await message.answer(
            "🔗 Открываю вашу реферальную ссылку и читаю карточку Яндекс Маркета..."
        )
        product = await resolve_partner_link(partner_url, config, query_hint=note)
        await wait_msg.delete()
        if not product.ok:
            await notify_admin(
                message.bot,
                config,
                f"⚠️ /cc/-ссылка: антибот/капча, данные товара не получены "
                f"({html.escape(product.reason)}). Переключён ручной ввод карточки.",
                alert=True,
            )
            await state.clear()
            await state.set_state(PostFlow.wait_manual_card)
            await state.update_data(manual_partner_url=partner_url, user_note=note)
            await message.answer(
                f"⚠️ Не удалось прочитать карточку: {html.escape(product.reason)}\n\n"
                "<b>Пришлите данные одним сообщением</b> (можно с прикреплённым фото):\n"
                "<code>Название: Беспроводные TWS наушники\n"
                "Цена: 574 ₽\n"
                "Рейтинг: 4.7 · 927 оценок\n"
                "Фото: https://.../photo.jpg\n"
                "Ссылка: https://market.yandex.ru/cc/ABC123</code>\n\n"
                "Соберу готовый пост без парсинга страницы, /cc/-ссылка останется вашей. "
                "Отмена — /cancel.",
                parse_mode="HTML",
            )
            return

        await state.clear()
        fsm_data = product.as_fsm_data(note, config)
        # Если настроено своё партнёрское API — перебиваем чужую /cc/-ссылку на свою партнёрскую
        if affiliate.is_configured:
            canonical = product.resolved_url or partner_url
            own_url, own_erid, via_api = await affiliate.safe_create_link(
                canonical, erid=product.erid or config.yandex_default_erid
            )
            if via_api and own_url:
                fsm_data["affiliate_url"] = own_url
                fsm_data["affiliate_full_url"] = own_url
                fsm_data["erid"] = own_erid
        await state.update_data(**fsm_data, partner_ready=True)
        dups = db.find_duplicates(product.normalized_key)
        if dups:
            last = dups[0]
            when = format_local_dt(
                last.get("published_at") or last.get("scheduled_at") or last.get("created_at"),
                config.timezone,
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="✅ Всё равно продолжить", callback_data="dup:continue"),
                        InlineKeyboardButton(text="❌ Отмена", callback_data="dup:cancel"),
                    ]
                ]
            )
            await state.set_state(PostFlow.confirm_duplicate)
            await message.answer(
                f"⚠️ <b>Этот товар уже есть в базе</b> (пост #{last['id']}, статус: <code>{last['status']}</code>, {when}).\n"
                "Создать новый пост по этому товару?",
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        await finalize_and_preview(message, state)

    # --- Ручной фолбэк при капче на /cc/-ссылке ---

    @router.message(PostFlow.wait_manual_card)
    async def msg_manual_card(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        default_link = str(data.get("manual_partner_url") or "")
        note = str(data.get("user_note") or "")
        text = (message.text or message.caption or "").strip()
        card = parse_manual_card(text, default_partner_url=default_link)
        if message.photo:
            # Прикреплённое фото надёжнее URL: Telegram file_id
            card.photo_url = message.photo[-1].file_id
        if not card.ok:
            await message.answer(
                "⚠️ Не хватает данных: " + html.escape(", ".join(card.errors)) + "\n"
                "Пришлите одним сообщением <code>Название: …\nЦена: … ₽\n"
                "Фото: … (или приложите картинку)\nСсылка: …/cc/…</code>. Отмена — /cancel.",
                parse_mode="HTML",
            )
            return
        await state.clear()
        await state.update_data(**manual_fsm_data(card, config, note))
        await finalize_and_preview(message, state)

    # --- Входящее сообщение со ссылкой от админа ---

    @router.message(F.text)
    async def handle_incoming_text(message: Message, state: FSMContext) -> None:
        url, note = extract_url_and_note(message.text or "")
        if not url:
            await message.answer(
                "Отправьте ссылку на товар Яндекс Маркета (можно вместе с короткой заметкой в том же сообщении)."
            )
            return

        # Готовая реферальная /cc/-ссылка: данные тянем из карточки, но в пост ставим саму ссылку
        if has_partner_marker(url):
            await handle_partner_link(message, state, url, note)
            return

        normalized_key = normalize_market_url(url)
        await state.clear()
        await state.update_data(
            original_url=url,
            normalized_key=normalized_key,
            user_note=note,
        )

        dups = db.find_duplicates(normalized_key)
        if dups:
            last = dups[0]
            when = format_local_dt(
                last.get("published_at") or last.get("scheduled_at") or last.get("created_at"),
                config.timezone,
            )
            title = html.escape(last.get("title") or "Без названия")
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="✅ Всё равно продолжить", callback_data="dup:continue"),
                        InlineKeyboardButton(text="❌ Отмена", callback_data="dup:cancel"),
                    ]
                ]
            )
            await state.set_state(PostFlow.confirm_duplicate)
            await message.answer(
                f"⚠️ <b>Этот товар уже есть в базе</b> (пост #{last['id']}, статус: <code>{last['status']}</code>, {when}):\n"
                f"<i>{title}</i>\n\n"
                "Создать новый пост по этому товару?",
                parse_mode="HTML",
                reply_markup=kb,
            )
            return

        await proceed_after_dup_check(message, state)

    return router


async def process_scheduled_queue(bot: Bot, db: Database, config: Config, *, notify: Any = None) -> None:
    """Фоновая задача APScheduler: публикует созревшие посты из очереди.

    Y2: жёсткая проверка партнёрской ссылки до отправки в канал.
    Y3: ретраи 5/15/60 мин вместо вечного 'failed' + единые алерты админу.
    """
    send = notify or notify_admin
    delays = config.queue_retry_delays_minutes or (5, 15, 60)
    due_posts = db.get_due_queued_posts(utc_now_iso())
    for post in due_posts:
        post_id = int(post["id"])

        ok, reason = check_monetization(
            post, config.ad_label_template, config.ad_label_no_erid,
            require_ad_label=config.show_ad_footer,
        )
        if not ok:
            await block_unmonetized(bot, db, config, post, reason, notify=send)
            continue

        price_ok, price_reason = evaluate_price_gate(post, config)
        if not price_ok:
            await block_unmonetized(
                bot, db, config, post, price_reason,
                notify=send, status=PRICE_CHECK_BLOCKED,
            )
            continue

        current = db.get_post(post_id) if hasattr(db, "get_post") else post
        if current and (
            str(current.get("status") or "") == "published"
            or (current.get("channel_message_id") is not None and str(current.get("channel_message_id")).strip() != "")
        ):
            logger.info("Отложенный пост #%s уже опубликован — повторная отправка пропущена", post_id)
            continue

        try:
            sent = await send_post_content(
                bot=bot,
                chat_id=config.channel_id,
                text=telegram_post_text(db, config, post),
                photo_ref=post.get("photo_ref") or "",
            )
        except Exception as exc:  # noqa: BLE001 — ошибка канала уходит в ретрай/алерт
            if is_ambiguous_delivery_error(exc):
                logger.error(
                    "Неопределённый результат доставки отложенного поста #%s (%s) — повтор отключён во избежание дубля",
                    post_id, type(exc).__name__,
                )
                db.update_post(
                    post_id,
                    status="failed",
                    next_attempt_at=None,
                    blocked_reason=f"неопределённый результат доставки (повтор отключён во избежание дубля): {exc}",
                )
                await send(
                    bot,
                    config,
                    f"⚠️ Пост #{post_id}: неопределённый результат доставки в Telegram "
                    f"(повтор отключён во избежание дубля): <code>{html.escape(str(exc))}</code>",
                    alert=True,
                )
                continue
            logger.exception("Ошибка публикации отложенного поста #%s", post_id)
            retry_count = int(post.get("retry_count") or 0)
            if retry_count < len(delays):
                delay = delays[retry_count]
                db.update_post(
                    post_id,
                    status="queued",
                    retry_count=retry_count + 1,
                    next_attempt_at=utc_after_minutes(delay),
                    blocked_reason=f"ошибка канала: {exc}",
                )
                await send(
                    bot,
                    config,
                    f"⚠️ Пост #{post_id}: ошибка публикации, ретрай {retry_count + 1}/{len(delays)} "
                    f"через {delay} мин. Причина: <code>{html.escape(str(exc))}</code>",
                    alert=True,
                )
            else:
                db.update_post(post_id, status="failed", blocked_reason=f"исчерпаны ретраи: {exc}")
                await send(
                    bot,
                    config,
                    f"❌ Пост #{post_id} не опубликован после {retry_count} ретраев, статус failed.",
                    alert=True,
                )
            continue

        db.update_post(
            post_id,
            status="published",
            published_at=utc_now_iso(),
            channel_message_id=getattr(sent, "message_id", None),
            blocked_reason="",
            next_attempt_at=None,
        )
        await after_telegram_publish(db, config, post)
        await send(bot, config, f"🕒✅ Отложенный пост #{post_id} опубликован в канал!")


async def run_auto_deal_cycle(
    bot: Bot,
    db: Database,
    config: Config,
    affiliate: YandexAffiliateClient,
    *,
    now_local: datetime | None = None,
    deals_fn: Callable[..., Awaitable[list[DealCandidate]]] | None = None,
) -> int:
    """Автоматический поиск и публикация/превью 1 лучшей скидки в окне расписания."""
    try:
        tz = ZoneInfo(config.timezone)
    except Exception:
        tz = timezone.utc
    current_local = now_local or datetime.now(tz)

    if is_new_year_period(current_local, config.timezone):
        logger.debug("Обычный автопоиск пропущен: активен предновогодний режим (21–30.12.2026)")
        return 0

    if not is_within_post_window(current_local, config.post_window_start, config.post_window_end):
        logger.debug("Автопоиск пропущен: вне окна %s–%s", config.post_window_start, config.post_window_end)
        return 0

    published_today = db.count_published_today(config.timezone)
    if published_today >= config.max_posts_per_day:
        logger.info("Дневной лимит публикаций исчерпан (%s/%s)", published_today, config.max_posts_per_day)
        return 0

    finder = deals_fn or find_best_deals
    if deals_fn is None:
        deals = await finder(config, db, limit=3, affiliate=affiliate)
    else:
        deals = await finder(config, db, limit=3)
    if not deals:
        return 0

    promo = _active_promo(db, config)
    for deal in deals:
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
            config,
            check_http=(deals_fn is None),
            check_dedup=True,
        )
        if not guard_ok:
            logger.info("Автопоиск: пропуск '%s' (%s)", deal.title[:40], guard_reason)
            continue

        post_id = await build_and_render_cozy_post(
            db,
            config,
            affiliate,
            deal.as_post_info(promo_code=promo),
            original_url=deal.url or f"https://market.yandex.ru/product/{deal.product_id}",
            normalized_key=deal.normalized_key,
            affiliate_url=deal.affiliate_url,
            erid=deal.erid,
            price_check_status=PRICE_CHECK_VERIFIED,
            verified_discount_pct=deal.discount_pct,
            require_photo=True,
            require_cc_link=affiliate.is_configured,
        )
        if not post_id:
            continue
        post = db.get_post(post_id)
        if not post:
            continue

        if config.auto_publish:
            status = await publish_post(bot, db, config, post, send_post_content)
            if status == "published":
                return post_id
            await send_admin_preview(bot, config.admin_telegram_id, post)
            return post_id

        await send_admin_preview(bot, config.admin_telegram_id, post)
        return post_id
    return 0


async def main() -> None:
    config = load_config()
    db = Database(config.db_path)
    db.init_db()
    click_runner = await start_click_server(db, config)
    if config.deal_click_base_url and click_runner is None:
        config = replace(config, deal_click_base_url="")

    affiliate = YandexAffiliateClient(config)
    llm = build_llm_client(config)

    # Telegram Bot API всегда идёт напрямую без OUTBOUND_PROXY (экономия прокси-трафика)
    bot = Bot(token=config.bot_token)
    dp = Dispatcher(storage=MemoryStorage())

    admin_guard = AdminOnlyMiddleware(config.admin_telegram_id)
    dp.message.middleware(admin_guard)
    dp.callback_query.middleware(admin_guard)

    dp.include_router(create_router(config, db, affiliate, llm))

    @dp.chat_member()
    async def on_chat_member_update(event: ChatMemberUpdated, **data: Any) -> None:
        raw_update = data.get("event_update")
        update_id = getattr(raw_update, "update_id", None)
        handle_chat_member_update(event, db, config.channel_id, update_id=update_id)

    scheduler = AsyncIOScheduler(timezone=config.timezone)
    scheduler.add_job(
        process_scheduled_queue,
        trigger="interval",
        seconds=60,
        args=[bot, db, config],
        id="publish_queue_job",
        replace_existing=True,
    )
    scheduler.add_job(
        run_auto_deal_cycle,
        trigger="interval",
        minutes=config.auto_search_interval_minutes,
        args=[bot, db, config, affiliate],
        id="auto_deal_finder_job",
        replace_existing=True,
    )
    scheduler.add_job(
        send_daily_digest,
        trigger=CronTrigger(hour=config.daily_digest_hour, minute=0, timezone=config.timezone),
        args=[bot, db, config],
        id="daily_digest_job",
        replace_existing=True,
    )
    for ny_slot in NEW_YEAR_SLOTS:
        scheduler.add_job(
            run_new_year_slot,
            trigger=CronTrigger(hour=ny_slot.hour, minute=ny_slot.minute, timezone=config.timezone),
            args=[bot, db, config, affiliate, ny_slot],
            id=f"ny_gift_slot_{ny_slot.slot_id}",
            replace_existing=True,
        )
    for slot_idx, (slot_h, slot_m) in enumerate(config.daily_video_slots, start=1):
        scheduler.add_job(
            run_daily_ny_video_job,
            trigger=CronTrigger(hour=slot_h, minute=slot_m, timezone=config.timezone),
            args=[bot, db, config],
            kwargs={"slot_index": slot_idx},
            id=f"daily_video_slot_{slot_idx}",
            replace_existing=True,
        )
    scheduler.add_job(
        retry_failed_video_uploads,
        trigger="interval",
        minutes=30,
        args=[db, config],
        id="video_retry_job",
        replace_existing=True,
    )
    scheduler.add_job(
        sync_organic_to_adroi,
        trigger="interval",
        hours=3,
        args=[bot, db, config],
        id="sync_organic_adroi_job",
        replace_existing=True,
    )
    scheduler.add_job(
        autonomous_watchdog_job,
        trigger="interval",
        hours=6,
        args=[bot, db, config],
        id="autonomous_watchdog_job",
        replace_existing=True,
    )
    scheduler.start()

    logger.info(
        "Бот запущен (COZY SALE). API Маркета: %s | LLM: %s | Автопоиск: каждые %s мин | Окно: %s–%s",
        "включён" if affiliate.is_configured else "ручной фолбэк",
        "включена" if config.llm_enabled else "отключена",
        config.auto_search_interval_minutes,
        config.post_window_start,
        config.post_window_end,
    )
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query", "chat_member"])
    finally:
        scheduler.shutdown(wait=False)
        if click_runner is not None:
            await click_runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
