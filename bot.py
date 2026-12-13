"""Админский Telegram-бот и планировщик отложенного постинга на aiogram 3 + APScheduler."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx
from outbound_http import async_client
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from alerts import notify_admin
from config import Config, load_config
from db import Database, utc_after_minutes, utc_now_iso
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
from monetization import (
    BLOCKED_STATUS,
    block_unmonetized,
    check_monetization,
    has_partner_marker,
    replace_affiliate_url,
)
from partner_link import resolve_partner_link
from postcard import attach_partner_link, build_minimal_content
from publishing import publish_post
from scraper import scrape_product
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
    """Служебная шапка предпросмотра для админа (в канал не уходит)."""
    price = post.get("price") or "—"
    promise = post.get("promise") or "—"
    stock = post.get("stock_amount") or "—"
    discount = post.get("potential_discount") or ""

    parts = [
        f"Цена: <b>{html.escape(str(price))}</b>",
        f"Вознаграждение (promise): <b>{html.escape(str(promise))}</b>",
        f"Остаток: <b>{html.escape(str(stock))}</b>",
    ]
    if discount:
        parts.append(f"Скидка: <b>{html.escape(str(discount))}</b>")

    line1 = "📊 " + " | ".join(parts)
    erid = post.get("erid") or "нет"
    char_count = len(strip_html_tags(post.get("post_text") or ""))
    line2 = f"🏷 erid: <code>{html.escape(str(erid))}</code> | Длина поста: {char_count}/900 симв."
    try:
        script = json.loads(post.get("video_script_json") or "{}")
        if isinstance(script, dict) and script.get("source") in ("template", "minimal"):
            line2 += " | ⚙️ карточка-шаблон"
    except (ValueError, TypeError):
        pass
    try:
        if float(post.get("verified_discount_pct") or 0) > 0:
            line2 += f" | ✅ выгода {float(post['verified_discount_pct']):.0f}%"
    except (ValueError, TypeError):
        pass
    original = str(post.get("original_url") or "").strip()
    if original.startswith("http"):
        # Только в служебной шапке админского предпросмотра, НЕ в тексте поста
        safe_original = html.escape(original, quote=True)
        line2 += f'\n🔗 <a href="{safe_original}">Открыть товар на ЯМ</a>'
    return f"{line1}\n{line2}"


def build_preview_keyboard(post_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Опубликовать сейчас",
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
                    text="🔄 Перегенерировать текст",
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
                    text="🎬 Экспортировать сценарий для видео (.json)",
                    callback_data=f"export:{post_id}",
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


async def send_post_content(
    bot: Bot,
    chat_id: int | str,
    text: str,
    photo_ref: str = "",
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    """Отправляет пост с фото (caption) или текстом; при ошибке URL-картинки пробует скачать её."""
    clean_photo = (photo_ref or "").strip()
    visible_len = len(strip_html_tags(text))

    if clean_photo and visible_len <= 1024:
        try:
            return await bot.send_photo(
                chat_id=chat_id,
                photo=clean_photo,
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
        # Случай только для админского предпросмотра при длинной служебной шапке
        try:
            await bot.send_photo(chat_id=chat_id, photo=clean_photo)
        except Exception:
            pass

    return await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        reply_markup=reply_markup,
        disable_web_page_preview=False,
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

        status_msg = await message.answer(
            f"🧠 Генерирую пост и видео-сценарий ({html.escape(llm.provider_label)})..."
        )

        product_info = {
            "title": data.get("title", ""),
            "price": data.get("price", ""),
            "user_note": data.get("user_note", ""),
            "description": data.get("description", ""),
            "stock_amount": data.get("stock_amount", ""),
            "potential_discount": data.get("potential_discount", ""),
            "promise": data.get("promise", ""),
            "wb_price": data.get("wb_price", ""),
            "ozon_price": data.get("ozon_price", ""),
            "old_price": data.get("old_price", ""),
            "rating": data.get("rating", ""),
            "reviews_count": data.get("reviews_count", 0),
            "promo_code": data.get("promo_code", "") or config.default_promo_code,
        }
        affiliate_url = data.get("affiliate_url") or data.get("original_url", "")
        erid = data.get("erid", "")

        # Шаблонный фолбэк (Y1): воронка не роняет черновик при недоступности всех LLM
        generated, template_used = await generate_or_template(
            llm, config, product_info, affiliate_url, erid
        )
        if template_used:
            await notify_admin(
                message.bot,
                config,
                "⚙️ Все LLM-провайдеры недоступны — текст собран по шаблону. "
                "Проверьте LLM_BASE_URL / LLM_API_KEY или локальную Ollama.",
                alert=True,
            )

        post_id = db.create_post(
            {
                "original_url": data["original_url"],
                "normalized_key": data["normalized_key"],
                "user_note": data.get("user_note", ""),
                "title": data.get("title", ""),
                "price": data.get("price", ""),
                "promise": data.get("promise", ""),
                "potential_discount": data.get("potential_discount", ""),
                "stock_amount": data.get("stock_amount", ""),
                "description": data.get("description", ""),
                "photo_ref": data.get("photo_ref", "") or data.get("photo_url", ""),
                "affiliate_url": affiliate_url,
                "affiliate_full_url": data.get("affiliate_full_url", affiliate_url),
                "erid": erid,
                "post_text": generated.post_text,
                "video_script_json": json.dumps(generated.video_script, ensure_ascii=False, indent=2),
                "status": "draft",
                "price_check_status": data.get("price_check_status", ""),
                "wb_price": data.get("wb_price", ""),
                "ozon_price": data.get("ozon_price", ""),
                "verified_discount_pct": data.get("verified_discount_pct", 0),
                "rating": data.get("rating", ""),
                "reviews_count": data.get("reviews_count", 0),
                "promo_code": data.get("promo_code", "") or config.default_promo_code,
                "photo_url": data.get("photo_url", ""),
            }
        )

        post = db.get_post(post_id)
        await status_msg.delete()
        if post:
            await send_admin_preview(message.bot, config.admin_telegram_id, post)
            await notify_admin(
                message.bot,
                config,
                f"📝 Создан черновик #{post_id}" + (" (шаблонный текст)" if template_used else ""),
            )

    async def proceed_after_dup_check(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        original_url = data["original_url"]

        if affiliate.is_configured:
            url_erid = extract_erid_from_url(original_url)
            if url_erid:
                await run_api_step(message, state, erid=url_erid)
                return

            await state.set_state(PostFlow.wait_erid)
            buttons: list[list[InlineKeyboardButton]] = []
            if config.yandex_default_erid:
                buttons.append(
                    [
                        InlineKeyboardButton(
                            text=f"🏷 Использовать erid по умолчанию ({config.yandex_default_erid[:14]}…)",
                            callback_data="erid:default",
                        )
                    ]
                )
            buttons.append(
                [InlineKeyboardButton(text="➡️ Продолжить без erid", callback_data="erid:skip")]
            )
            await message.answer(
                "🏷 Введите <b>erid</b> для маркировки рекламы (или вставьте готовую промаркированную ссылку целиком — я сам достану erid).\n"
                "Либо выберите вариант кнопкой ниже:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            )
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
            "👋 <b>Бот контент-воронки Яндекс Маркета готов к работе.</b>\n\n"
            f"Режим партнёрки: {api_mode}\n"
            f"LLM: <code>{html.escape(llm.provider_label)}</code> | модель: "
            f"<code>{html.escape(config.resolved_llm_model)}</code>\n"
            f"Канал: <code>{html.escape(config.channel_id)}</code>\n\n"
            "<b>Как пользоваться:</b>\n"
            "Просто отправьте ссылку на товар Яндекс Маркета и (по желанию) короткую заметку в том же сообщении.\n"
            "Например:\n"
            "<code>https://market.yandex.ru/product--.../123456 хороший бюджетный кронштейн для монитора</code>\n"
            "Или просто готовую реферальную ссылку <code>market.yandex.ru/cc/...</code> "
            "(лучше с коротким запросом-подсказкой через пробел — поможет достать рейтинг/фото).\n\n"
            "Команды:\n"
            "/queue — показать очередь отложенного постинга\n"
            "/history — последние 10 товаров в базе\n"
            "/digest — сводка по постам и партнёрским ссылкам\n"
            "/find &lt;запрос&gt; — реальное сравнение цен ЯМ/WB/Ozon и карточка находки\n"
            "🔗 «Партнёрская ссылка (/cc/)» — кнопка в предпросмотре, чтобы вставить свою реферальную ссылку\n"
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
        if affiliate.is_configured and check.url:
            try:
                link = await affiliate.create_link(check.url)
                affiliate_url = link.best_url
                erid = link.erid or erid
            except AffiliateAPIError as exc:
                await notify_admin(
                    message.bot,
                    config,
                    f"⚠️ Не удалось получить партнёрскую ссылку для «{html.escape(query)}»: "
                    f"<code>{html.escape(str(exc))}</code>",
                    alert=True,
                )

        product_info = {
            "title": check.title,
            "price": check.ym_price,
            "wb_price": check.wb_price,
            "ozon_price": check.ozon_price,
            "old_price": check.old_price,
            "rating": check.rating or "",
            "reviews_count": check.rating_count or 0,
            "promo_code": check.promo_code,
            "photo_url": check.image_url,
        }
        content = build_minimal_content(
            product_info, affiliate_url, erid,
            config.ad_label_template, config.ad_label_no_erid,
            show_ad_footer=config.show_ad_footer,
        )
        fields = check.as_post_fields()
        if not check.ok:
            fields["price_check_status"] = ""
            fields["blocked_reason"] = ""
        fields.update(
            {
                "normalized_key": normalize_market_url(check.url) or f"find:{query.lower()}",
                "affiliate_url": affiliate_url,
                "affiliate_full_url": affiliate_url,
                "erid": erid,
                "post_text": content.post_text,
                "video_script_json": json.dumps(content.video_script, ensure_ascii=False, indent=2),
                "status": "draft",
                "photo_ref": check.image_url,
            }
        )
        post_id = db.create_post(fields)
        post = db.get_post(post_id)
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

        db.update_post(int(post_id), photo_ref=new_photo)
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

        await callback.answer("Перегенерирую...")
        wait_msg = await callback.message.answer(
            f"🔄 Перегенерирую текст и сценарий для #{post_id} ({html.escape(llm.provider_label)})..."
        )
        generated, template_used = await generate_or_template(
            llm,
            config,
            {
                "title": post.get("title", ""),
                "price": post.get("price", ""),
                "user_note": post.get("user_note", ""),
                "description": post.get("description", ""),
                "stock_amount": post.get("stock_amount", ""),
                "potential_discount": post.get("potential_discount", ""),
                "promise": post.get("promise", ""),
            },
            post.get("affiliate_url") or post.get("original_url", ""),
            post.get("erid", ""),
            regenerate=True,
        )
        if template_used:
            await notify_admin(
                callback.bot,
                config,
                f"⚙️ Перегенерация #{post_id}: LLM недоступна, использован шаблон.",
                alert=True,
            )

        db.update_post(
            post_id,
            post_text=generated.post_text,
            video_script_json=json.dumps(generated.video_script, ensure_ascii=False, indent=2),
        )
        await wait_msg.delete()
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
        await state.update_data(**product.as_fsm_data(note, config), partner_ready=True)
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

        try:
            sent = await send_post_content(
                bot=bot,
                chat_id=config.channel_id,
                text=post["post_text"],
                photo_ref=post.get("photo_ref") or "",
            )
        except Exception as exc:  # noqa: BLE001 — ошибка канала уходит в ретрай/алерт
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
        await send(bot, config, f"🕒✅ Отложенный пост #{post_id} опубликован в канал!")


async def main() -> None:
    config = load_config()
    db = Database(config.db_path)
    db.init_db()

    affiliate = YandexAffiliateClient(config)
    llm = build_llm_client(config)

    bot = Bot(token=config.bot_token)
    dp = Dispatcher(storage=MemoryStorage())

    admin_guard = AdminOnlyMiddleware(config.admin_telegram_id)
    dp.message.middleware(admin_guard)
    dp.callback_query.middleware(admin_guard)

    dp.include_router(create_router(config, db, affiliate, llm))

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
        send_daily_digest,
        trigger=CronTrigger(hour=config.daily_digest_hour, minute=0, timezone=config.timezone),
        args=[bot, db, config],
        id="daily_digest_job",
        replace_existing=True,
    )
    scheduler.start()

    logger.info(
        "Бот запущен. API Яндекс Маркета: %s | LLM: %s (%s) | ретраи API: %s | дайджест: %02d:00",
        "включён" if affiliate.is_configured else "ручной фолбэк",
        llm.provider_label,
        config.resolved_llm_model,
        config.api_retry_attempts,
        config.daily_digest_hour,
    )
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
