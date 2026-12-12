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

from config import Config, load_config
from db import Database, utc_now_iso
from llm import LLMError, OllamaClient, strip_html_tags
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
                    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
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
    ollama: OllamaClient,
) -> Router:
    router = Router()

    async def finalize_and_preview(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        await state.clear()

        status_msg = await message.answer(
            f"🧠 Генерирую пост и видео-сценарий через Ollama ({config.ollama_model})..."
        )

        product_info = {
            "title": data.get("title", ""),
            "price": data.get("price", ""),
            "user_note": data.get("user_note", ""),
            "description": data.get("description", ""),
            "stock_amount": data.get("stock_amount", ""),
        }
        affiliate_url = data.get("affiliate_url") or data.get("original_url", "")
        erid = data.get("erid", "")

        try:
            generated = await ollama.generate_content(
                product_info=product_info,
                affiliate_url=affiliate_url,
                erid=erid,
            )
        except LLMError as exc:
            await status_msg.edit_text(
                f"❌ Ошибка генерации в Ollama:\n<code>{html.escape(str(exc))}</code>\n\n"
                "Проверьте, что Ollama запущена и модель скачана.",
                parse_mode="HTML",
            )
            return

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
                "photo_ref": data.get("photo_ref", ""),
                "affiliate_url": affiliate_url,
                "affiliate_full_url": data.get("affiliate_full_url", affiliate_url),
                "erid": erid,
                "post_text": generated.post_text,
                "video_script_json": json.dumps(generated.video_script, ensure_ascii=False, indent=2),
                "status": "draft",
            }
        )

        post = db.get_post(post_id)
        await status_msg.delete()
        if post:
            await send_admin_preview(message.bot, config.admin_telegram_id, post)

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
            "Или отправьте <code>-</code>, чтобы временно использовать исходную ссылку без партнёрки.",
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
            f"Модель Ollama: <code>{html.escape(config.ollama_model)}</code>\n"
            f"Канал: <code>{html.escape(config.channel_id)}</code>\n\n"
            "<b>Как пользоваться:</b>\n"
            "Просто отправьте ссылку на товар Яндекс Маркета и (по желанию) короткую заметку в том же сообщении.\n"
            "Например:\n"
            "<code>https://market.yandex.ru/product--.../123456 хороший бюджетный кронштейн для монитора</code>\n\n"
            "Команды:\n"
            "/queue — показать очередь отложенного постинга\n"
            "/history — последние 10 товаров в базе\n"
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
            lines.append(f"• #{item['id']} — {dt_str} — {title}")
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
            lines.append(f"• #{item['id']} [{item['status']}] {title} ({price})")
        await message.answer("\n".join(lines), parse_mode="HTML")

    @router.callback_query(PostFlow.confirm_duplicate, F.data == "dup:continue")
    async def cb_dup_continue(callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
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
        try:
            sent = await send_post_content(
                bot=callback.bot,
                chat_id=config.channel_id,
                text=post["post_text"],
                photo_ref=post.get("photo_ref") or "",
            )
        except Exception as exc:
            await callback.message.answer(
                f"❌ Ошибка публикации в канал <code>{html.escape(config.channel_id)}</code>:\n"
                f"<code>{html.escape(str(exc))}</code>",
                parse_mode="HTML",
            )
            return

        db.update_post(
            post_id,
            status="published",
            published_at=utc_now_iso(),
            channel_message_id=sent.message_id,
        )
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(f"✅ Пост #{post_id} опубликован в канал!")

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
            f"🔄 Перегенерирую текст и сценарий для #{post_id} через {config.ollama_model}..."
        )
        try:
            generated = await ollama.generate_content(
                product_info={
                    "title": post.get("title", ""),
                    "price": post.get("price", ""),
                    "user_note": post.get("user_note", ""),
                    "description": post.get("description", ""),
                    "stock_amount": post.get("stock_amount", ""),
                },
                affiliate_url=post.get("affiliate_url") or post.get("original_url", ""),
                erid=post.get("erid", ""),
                regenerate=True,
            )
        except LLMError as exc:
            await wait_msg.edit_text(f"❌ Ошибка Ollama: {html.escape(str(exc))}")
            return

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

    # --- Входящее сообщение со ссылкой от админа ---

    @router.message(F.text)
    async def handle_incoming_text(message: Message, state: FSMContext) -> None:
        url, note = extract_url_and_note(message.text or "")
        if not url:
            await message.answer(
                "Отправьте ссылку на товар Яндекс Маркета (можно вместе с короткой заметкой в том же сообщении)."
            )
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


async def process_scheduled_queue(bot: Bot, db: Database, config: Config) -> None:
    """Фоновая задача APScheduler: публикует созревшие посты из очереди."""
    due_posts = db.get_due_queued_posts(utc_now_iso())
    for post in due_posts:
        post_id = int(post["id"])
        try:
            sent = await send_post_content(
                bot=bot,
                chat_id=config.channel_id,
                text=post["post_text"],
                photo_ref=post.get("photo_ref") or "",
            )
            db.update_post(
                post_id,
                status="published",
                published_at=utc_now_iso(),
                channel_message_id=sent.message_id,
            )
            await bot.send_message(
                chat_id=config.admin_telegram_id,
                text=f"🕒✅ Отложенный пост #{post_id} опубликован в канал!",
            )
        except Exception as exc:
            logger.exception("Ошибка публикации отложенного поста #%s", post_id)
            db.update_post(post_id, status="failed")
            try:
                await bot.send_message(
                    chat_id=config.admin_telegram_id,
                    text=f"❌ Не удалось опубликовать отложенный пост #{post_id}: {exc}",
                )
            except Exception:
                pass


async def main() -> None:
    config = load_config()
    db = Database(config.db_path)
    db.init_db()

    affiliate = YandexAffiliateClient(config)
    ollama = OllamaClient(config)

    bot = Bot(token=config.bot_token)
    dp = Dispatcher(storage=MemoryStorage())

    admin_guard = AdminOnlyMiddleware(config.admin_telegram_id)
    dp.message.middleware(admin_guard)
    dp.callback_query.middleware(admin_guard)

    dp.include_router(create_router(config, db, affiliate, ollama))

    scheduler = AsyncIOScheduler(timezone=config.timezone)
    scheduler.add_job(
        process_scheduled_queue,
        trigger="interval",
        seconds=60,
        args=[bot, db, config],
        id="publish_queue_job",
        replace_existing=True,
    )
    scheduler.start()

    logger.info(
        "Бот запущен. API Яндекс Маркета: %s | Ollama: %s (%s)",
        "включён" if affiliate.is_configured else "ручной фолбэк",
        config.ollama_url,
        config.ollama_model,
    )
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
