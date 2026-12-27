"""Тесты предновогоднего режима (21–30.12.2026 МСК) и ежедневного вертикального ролика."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
import struct
import subprocess
from types import SimpleNamespace
from typing import Any
import wave
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw
import pytest

import bot as bot_module
from deal_finder import DealCandidate
from llm import _EMOJI_RE, format_telegram_post, strip_ai_cliches
from new_year import (
    NEW_YEAR_SLOTS,
    NY_VIDEO_HEADER,
    _load_pil_font,
    _wrap_text_lines,
    build_ffmpeg_slideshow_command,
    clean_short_video_title,
    collect_daily_ny_items,
    extract_clean_product_image,
    find_unsupported_glyphs,
    is_gift_suitable,
    is_new_year_period,
    is_valid_cc_link,
    run_daily_ny_video_job,
    run_new_year_slot,
    score_ny_gift,
)
from tests.conftest import make_config

MSK = ZoneInfo("Europe/Moscow")


def _make_deal(
    *,
    product_id: str = "1001",
    title: str = "Термокружка подарочная",
    price: float = 890.0,
    affiliate_url: str = "https://market.yandex.ru/cc/NYGIFT1",
) -> DealCandidate:
    return DealCandidate(
        product_id=product_id,
        normalized_key=f"ym:item:{product_id}",
        title=title,
        url=f"https://market.yandex.ru/product/{product_id}",
        affiliate_url=affiliate_url,
        erid="ERID123",
        price=price,
        old_price=price * 1.5,
        discount_pct=33.0,
        rating=4.8,
        reviews_count=120,
        reward_rub=120.0,
        reward_pct=13.5,
        images=["https://avatars.mds.yandex.net/get-mpic/1/orig"],
    )


def test_new_year_period_dates_msk() -> None:
    assert is_new_year_period(datetime(2026, 12, 20, 23, 59, tzinfo=MSK)) is False
    assert is_new_year_period(datetime(2026, 12, 21, 0, 0, tzinfo=MSK)) is True
    assert is_new_year_period(datetime(2026, 12, 25, 15, 0, tzinfo=MSK)) is True
    assert is_new_year_period(datetime(2026, 12, 29, 23, 59, tzinfo=MSK)) is True
    assert is_new_year_period(datetime(2026, 12, 30, 0, 0, tzinfo=MSK)) is False
    assert is_new_year_period(datetime(2026, 12, 31, 0, 0, tzinfo=MSK)) is False
    assert is_new_year_period(datetime(2027, 1, 1, 12, 0, tzinfo=MSK)) is False
    # Проверка конвертации из UTC: 2026-12-29 21:00 UTC == 2026-12-30 00:00 MSK -> уже отключено
    assert is_new_year_period(datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc), "Europe/Moscow") is False


async def test_regular_auto_cycle_yields_during_ny_and_resumes_on_dec_31(db, fake_bot, monkeypatch) -> None:
    cfg = make_config(auto_publish=False, post_window_start="09:00", post_window_end="22:00")
    called = 0

    async def fake_deals(*args, **kwargs):
        nonlocal called
        called += 1
        return []

    res_ny = await bot_module.run_auto_deal_cycle(
        fake_bot,
        db,
        cfg,
        SimpleNamespace(is_configured=False),
        now_local=datetime(2026, 12, 22, 12, 0, tzinfo=MSK),
        deals_fn=fake_deals,
    )
    assert res_ny == 0
    assert called == 0

    res_dec31 = await bot_module.run_auto_deal_cycle(
        fake_bot,
        db,
        cfg,
        SimpleNamespace(is_configured=False),
        now_local=datetime(2026, 12, 31, 12, 0, tzinfo=MSK),
        deals_fn=fake_deals,
    )
    assert res_dec31 == 0
    assert called == 1


async def test_ny_slot_price_thresholds_dedup_cc_and_daily_limit(db, fake_bot, tmp_path: Path) -> None:
    cfg = make_config(
        auto_publish=True,
        show_ad_footer=False,
        require_price_check=False,
        max_posts_per_day=2,
        deal_min_price=300,
    )
    slot1, slot2, slot3 = NEW_YEAR_SLOTS
    assert (slot1.max_price, slot2.max_price, slot3.max_price) == (1800, 2800, 3500)

    # Порог слота 1 (до 1800 ₽): товар за 2500 ₽ должен отфильтроваться, а за 890 ₽ пройти
    deals_batch = [
        _make_deal(product_id="too_expensive", title="Дорогой подарок", price=2500.0),
        _make_deal(product_id="no_cc", title="Без cc ссылки", price=790.0, affiliate_url="https://market.yandex.ru/product/2"),
        _make_deal(product_id="ok_1", title="Кружка 890", price=890.0),
    ]

    async def fake_deals(slot_cfg, _db, limit=1, queries=None):
        return [d for d in deals_batch if d.price <= slot_cfg.deal_max_price]

    async def fake_build(db_arg, cfg_arg, aff_arg, info, **kwargs):
        pid = db_arg.create_post(
            {
                "original_url": kwargs["original_url"],
                "normalized_key": kwargs["normalized_key"],
                "title": info["title"],
                "price": str(info["price"]),
                "affiliate_url": kwargs["affiliate_url"],
                "erid": kwargs.get("erid", ""),
                "post_text": f"<b>{info['title']}</b>\n{kwargs['affiliate_url']}",
                "user_note": kwargs.get("user_note", ""),
                "photo_ref": str(tmp_path / "dummy.png"),
                "status": "draft",
            }
        )
        db_arg.mark_product_seen(kwargs["normalized_key"], title=info["title"])
        return pid

    async def fake_sender(**kwargs):
        return SimpleNamespace(message_id=501)

    ny_now = datetime(2026, 12, 21, 11, 0, tzinfo=MSK)
    created = await run_new_year_slot(
        fake_bot,
        db,
        cfg,
        SimpleNamespace(is_configured=True),
        slot1,
        now_local=ny_now,
        deals_fn=fake_deals,
        build_post_fn=fake_build,
        send_content_fn=fake_sender,
    )
    assert len(created) == 1
    assert db.get_post(created[0])["title"] == "Кружка 890"
    assert is_valid_cc_link(db.get_post(created[0])["affiliate_url"])

    # Повторный запуск с тем же товаром должен отсечься дедупликацией БД
    created_dup = await run_new_year_slot(
        fake_bot,
        db,
        cfg,
        SimpleNamespace(is_configured=True),
        slot1,
        now_local=ny_now,
        deals_fn=fake_deals,
        build_post_fn=fake_build,
        send_content_fn=fake_sender,
    )
    assert created_dup == []

    # После достижения max_posts_per_day (2) слот 2 не публикует сверх лимита
    deals_slot2 = [
        _make_deal(product_id="ok_2", title="Наушники 2500", price=2500.0),
        _make_deal(product_id="ok_3", title="Лампа 2900", price=2900.0),
    ]
    created_slot2 = await run_new_year_slot(
        fake_bot,
        db,
        cfg,
        SimpleNamespace(is_configured=True),
        slot2,
        now_local=datetime(2026, 12, 21, 15, 0, tzinfo=MSK),
        deals_fn=lambda sc, _db, limit=1, queries=None: __import__("asyncio").sleep(0, result=deals_slot2),
        build_post_fn=fake_build,
        send_content_fn=fake_sender,
    )
    assert len(created_slot2) == 1
    assert db.count_published_today(cfg.timezone) == 2

    created_over_limit = await run_new_year_slot(
        fake_bot,
        db,
        cfg,
        SimpleNamespace(is_configured=True),
        slot3,
        now_local=datetime(2026, 12, 21, 19, 0, tzinfo=MSK),
        deals_fn=lambda sc, _db, limit=1, queries=None: __import__("asyncio").sleep(
            0, result=[_make_deal(product_id="ok_4", title="Колонка 4500", price=4500.0)]
        ),
        build_post_fn=fake_build,
        send_content_fn=fake_sender,
    )
    assert created_over_limit == []


def test_extract_clean_product_image_crops_carousel_card() -> None:
    # Имитация карусели 840x980 из card_renderer: левая карточка (x=16..598) + белый зазор (x=598..610) + правый сосед (x=610..840)
    card = Image.new("RGB", (840, 980), (255, 255, 255))
    for x in range(16, 598):
        for y in range(16, 796):
            card.putpixel((x, y), (30, 120, 220))
    for x in range(610, 840):
        for y in range(16, 796):
            card.putpixel((x, y), (220, 40, 40))

    cropped = extract_clean_product_image(card)
    assert cropped.size == (582, 780)
    # Правый сосед не должен попасть в кадр
    assert cropped.getpixel((cropped.width - 5, 100)) == (30, 120, 220)


def test_font_glyphs_and_title_truncation() -> None:
    font = _load_pil_font(40, bold=True)
    rendered_samples = (
        f"{NY_VIDEO_HEADER} · 1 / 3",
        "Все скидки и ссылки",
        "в Telegram",
        "@lovec_ym",
        "990 ₽",
        "1 490 ₽",
        "Термокружка подарочная…",
    )
    for sample in rendered_samples:
        assert find_unsupported_glyphs(font, sample) == [], f"Битый глиф в {sample!r}"

    long_title = "Лазерный нивелир HORDER LSK-4D, 16 линий, автоматический, зелёный луч"
    short = clean_short_video_title(long_title)
    assert "HORDER" in short
    assert not short.endswith(",")

    dummy = ImageDraw.Draw(Image.new("RGB", (800, 200), (255, 255, 255)))
    lines = _wrap_text_lines(
        dummy,
        "Лазерный нивелир HORDER LSK-4D для дома и ремонта с автовыравниванием и чехлом",
        font,
        max_width=520,
        max_lines=2,
    )
    assert 1 <= len(lines) <= 2
    last_line = lines[-1]
    assert ", …" not in last_line and ",…" not in last_line
    for bad_tail in (" и…", " в…", " с…", " для…", " к…"):
        assert not last_line.lower().endswith(bad_tail)


def test_strip_ai_cliches_filter() -> None:
    raw = (
        "Идеальный подарок, незаменимый помощник и стильный и функциональный гаджет! "
        "Уникальное предложение — порадует любого!!! Не упустите шанс!!!"
    )
    cleaned = strip_ai_cliches(raw)
    low = cleaned.lower()
    for banned in (
        "идеальный подарок",
        "незаменимый помощник",
        "стильный и функциональный",
        "уникальное предложение",
        "порадует любого",
        "не упустите шанс",
    ):
        assert banned not in low
    assert "!!!" not in cleaned
    assert "!!" not in cleaned
    assert "гаджет" in low

    post = format_telegram_post(
        {
            "problem": "🎁🔥❄️🎄⭐ Это идеальный подарок и идеальное решение для дома!!!",
            "pros": ["Успейте купить сегодня 🔥", "Лёгкий корпус"],
            "con": "Подарите себе короткий провод.",
            "who_for": "Лучший выбор для поездок.",
            "cta": "Не упустите шанс посмотреть цену",
        },
        "https://market.yandex.ru/cc/TEST",
        "ERID1",
        "Реклама. erid: {erid}",
        "Реклама.",
    )
    low_post = post.lower()
    for banned in (
        "идеальный подарок",
        "идеальное решение",
        "успейте купить",
        "подарите себе",
        "лучший выбор",
        "не упустите шанс",
    ):
        assert banned not in low_post
    assert "!!!" not in post
    assert len(_EMOJI_RE.findall(post)) <= 3


def test_gift_blacklist_and_priority_slots() -> None:
    from deal_finder import filter_candidate, is_blocked_consumer_product

    cfg = make_config(min_rating=4.0, min_reviews=10, min_discount_pct=15.0, max_discount_pct=70.0)
    for bad in (
        "Игровая мышь Vitumi VCAMO08, беспроводная, 70 г, PAW-3311, 12000 DPI, с базой, белая",
        "Defender Игровая клавиатура механическая для компьютера Apex",
        "Игровая мышь беспроводная Logitech",
        "Видеокарта RTX 4060 для ПК",
        "SSD накопитель NVMe 1 ТБ",
        "Лазерный нивелир HORDER LSK-4D, 16 линий",
        "Лазерный уровень 360 градусов",
        "Перфоратор электрический Bosch GBH",
        "Болгарка УШМ 125 мм",
        "Сварочный аппарат инверторный",
        "Штроборез строительный",
        "Бетономешалка 140 литров",
        "Дрель ударная электрическая 850 Вт",
        "Смеситель для кухни с гибким изливом",
        "Моторное масло Shell Helix 5W-40",
        "Видеорегистратор автомобильный Full HD",
        "Автомобильный компрессор для шин",
        "Корм для кошек сухой 2 кг",
        "Стиральный порошок автомат 6 кг",
    ):
        assert is_gift_suitable(bad) is False, f"Должен отсеяться: {bad}"

    for blocked in (
        "Игровая мышь Vitumi VCAMO08, беспроводная, 70 г, PAW-3311, 12000 DPI, с базой, белая",
        "Defender Игровая клавиатура механическая для компьютера Apex",
        "Видеокарта RTX 4060 для ПК",
        "Моторное масло Shell Helix 5W-40",
        "Видеорегистратор автомобильный Full HD",
        "Лазерный нивелир HORDER LSK-4D, 16 линий",
        "Лазерный уровень 360 градусов",
        "Перфоратор электрический Bosch GBH",
        "Болгарка УШМ 125 мм",
        "Сварочный аппарат инверторный",
        "Штроборез строительный",
        "Бетономешалка 140 литров",
        "Дрель ударная электрическая 850 Вт",
    ):
        assert is_blocked_consumer_product(blocked) is True, f"Должен блокироваться в filter_candidate: {blocked}"
        ok, reason = filter_candidate(_make_deal(product_id="t", title=blocked, price=2500.0), cfg, require_reward=False)
        assert ok is False and "исключённая категория" in reason.lower()

    for good in (
        "Подарочный набор косметики для ухода за кожей",
        "Новогодний подарочный бокс для женщин",
        "Фен для волос мощный с ионизацией",
        "Аромасвеча подарочная для дома в банке",
        "Плед уютный мягкий 200x220",
        "Набор бокалов для шампанского подарочный",
        "Заварочный чайник стеклянный 900 мл",
        "Термокружка подарочная 400 мл",
    ):
        assert is_gift_suitable(good) is True, f"Должен пройти: {good}"
        assert is_blocked_consumer_product(good) is False

    all_queries = " ".join(q for slot in NEW_YEAR_SLOTS for q in slot.queries).lower()
    for banned_q in ("нивелир", "перфоратор", "мыш", "клавиатур", "гейминг", "игров", "авто"):
        assert banned_q not in all_queries, f"Запрещённый запрос '{banned_q}' остался в NEW_YEAR_SLOTS"
    assert "косметик" in all_queries
    assert "фен" in all_queries
    assert "посуд" in all_queries or "бокал" in all_queries or "круж" in all_queries
    assert "плед" in all_queries or "свеча" in all_queries
    assert all(700 <= slot.max_price <= 3500 for slot in NEW_YEAR_SLOTS)


async def test_ny_slot_filters_non_gifts_and_scores_rating(db, fake_bot, tmp_path: Path) -> None:
    cfg = make_config(
        auto_publish=True,
        show_ad_footer=False,
        require_price_check=False,
        max_posts_per_day=3,
        deal_min_price=300,
    )
    slot = NEW_YEAR_SLOTS[2]  # до 5 000 ₽

    level = _make_deal(product_id="lvl", title="Лазерный нивелир 16 линий", price=3200.0)
    low_rating = DealCandidate(
        product_id="low_r",
        normalized_key="ym:item:low_r",
        title="Беспроводные наушники TWS Noname",
        url="https://market.yandex.ru/product/low_r",
        affiliate_url="https://market.yandex.ru/cc/LOWR",
        erid="ERID1",
        price=2200.0,
        discount_pct=45.0,
        rating=4.2,
        reviews_count=100,
        reward_rub=200.0,
        reward_pct=9.0,
    )
    low_reviews = DealCandidate(
        product_id="low_rev",
        normalized_key="ym:item:low_rev",
        title="Умная колонка Яндекс Станция Мини",
        url="https://market.yandex.ru/product/low_rev",
        affiliate_url="https://market.yandex.ru/cc/LOWREV",
        erid="ERID2",
        price=4500.0,
        discount_pct=40.0,
        rating=4.9,
        reviews_count=5,
        reward_rub=300.0,
        reward_pct=6.7,
    )
    plain_good = DealCandidate(
        product_id="plain_ok",
        normalized_key="ym:item:plain_ok",
        title="Подставка декоративная настольная",
        url="https://market.yandex.ru/product/plain_ok",
        affiliate_url="https://market.yandex.ru/cc/PLAIN",
        erid="ERID3",
        price=2500.0,
        discount_pct=30.0,
        rating=4.7,
        reviews_count=40,
        reward_rub=150.0,
        reward_pct=5.0,
    )
    gift_hit = DealCandidate(
        product_id="gift_ok",
        normalized_key="ym:item:gift_ok",
        title="Новогодний подарочный набор косметики для ухода",
        url="https://market.yandex.ru/product/gift_ok",
        affiliate_url="https://market.yandex.ru/cc/GIFT",
        erid="ERID4",
        price=2990.0,
        discount_pct=32.0,
        rating=4.9,
        reviews_count=1200,
        reward_rub=280.0,
        reward_pct=7.0,
    )
    assert score_ny_gift(gift_hit) > score_ny_gift(plain_good)

    async def fake_deals(slot_cfg, _db, limit=1, queries=None):
        assert slot_cfg.min_rating >= 4.7
        assert slot_cfg.deal_min_price >= 700
        assert slot_cfg.deal_max_price <= 3500
        return [level, low_rating, low_reviews, plain_good, gift_hit]

    async def fake_build(db_arg, cfg_arg, aff_arg, info, **kwargs):
        pid = db_arg.create_post(
            {
                "original_url": kwargs["original_url"],
                "normalized_key": kwargs["normalized_key"],
                "title": info["title"],
                "price": str(info["price"]),
                "affiliate_url": kwargs["affiliate_url"],
                "erid": kwargs.get("erid", ""),
                "post_text": f"<b>{info['title']}</b>\n{kwargs['affiliate_url']}",
                "user_note": kwargs.get("user_note", ""),
                "photo_ref": str(tmp_path / "dummy.png"),
                "status": "draft",
            }
        )
        db_arg.mark_product_seen(kwargs["normalized_key"], title=info["title"])
        return pid

    async def fake_sender(**kwargs):
        return SimpleNamespace(message_id=601)

    created = await run_new_year_slot(
        fake_bot,
        db,
        cfg,
        SimpleNamespace(is_configured=True),
        slot,
        now_local=datetime(2026, 12, 23, 19, 0, tzinfo=MSK),
        deals_fn=fake_deals,
        build_post_fn=fake_build,
        send_content_fn=fake_sender,
    )
    assert len(created) == 1
    assert db.get_post(created[0])["title"] == "Новогодний подарочный набор косметики для ухода"


def _write_test_wav(path: Path, duration_sec: float = 2.0, sample_rate: int = 44100) -> None:
    n_samples = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            val = int(4000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))


def test_build_ffmpeg_command_and_dry_run_mp4(tmp_path: Path, monkeypatch) -> None:
    from new_year import (
        _load_pil_font,
        build_dynamic_video_title,
        find_unsupported_glyphs,
        resolve_item_metrics,
    )

    monkeypatch.delenv("NY_VIDEO_AUDIO_FILE", raising=False)
    imgs: list[Path] = []
    # Не-квадратные цветные фото: проверяем, что cover-кроп 780x800 не оставляет белых полей
    for idx, color in enumerate(((210, 60, 60), (60, 160, 90), (60, 110, 210))):
        p = tmp_path / f"img_{idx}.png"
        Image.new("RGB", (800, 500), color=color).save(p)
        imgs.append(p)

    # Проверяем безопасное извлечение метрик (без 0 ₽, None, −0%)
    m_full = resolve_item_metrics({"price": "1926", "verified_discount_pct": 69.4, "rating": "4.8"})
    assert m_full["price"] == 1926
    assert m_full["discount_pct"] == 69
    assert m_full["old_price"] > 1926
    assert m_full["rating"] == 4.8

    m_empty = resolve_item_metrics({"price": "0", "verified_discount_pct": 0, "rating": ""})
    assert m_empty == {"price": None, "old_price": None, "discount_pct": None, "rating": None}

    # Проверяем отсутствие неподдерживаемых глифов в Roboto
    for fnt in (_load_pil_font(48, black=True), _load_pil_font(36, bold=True)):
        sample = "Скидки до −72% сегодня на Маркете · 1 926 ₽ 4.8 / 5 В ОПИСАНИИ КАНАЛА Ловец Скидок @lovec_ym"
        assert find_unsupported_glyphs(fnt, sample) == []

    # Динамические заголовки в обоих режимах
    assert "−72%" in build_dynamic_video_title(items_count=5, max_discount=72, max_price=3500, is_new_year=False)
    assert "Топ-5 подарков" in build_dynamic_video_title(items_count=5, max_discount=72, max_price=3500, is_new_year=True)
    assert "до 2 500 ₽" in build_dynamic_video_title(items_count=4, max_discount=10, max_price=2500, is_new_year=False)

    # 1. По умолчанию: без синтетического aevalsrc-гула (включая товар без old_price/rating/discount)
    out_mp4 = tmp_path / "out_silent.mp4"
    cmd = build_ffmpeg_slideshow_command(
        imgs,
        ["801", "1629", "755"],
        out_mp4,
        work_dir=tmp_path,
        channel_mention="@lovec_ym",
        titles=[
            "Арт. 123456 Подарок чайный набор Ароматы зимы",
            "Подарочный набор GAYA уходовая косметика 6 предметов",
            "Кружка для чая Elan Gallery Гномики фарфор набор",
        ],
        old_prices=[2567, 2956, None],
        discounts=[69, 45, None],
        ratings=[4.9, 4.7, None],
        is_new_year=True,
    )
    joined = " ".join(cmd)
    assert cmd[0] == "ffmpeg"
    assert "zoompan=" in joined
    assert "s=780x800" in joined
    assert "xfade=transition=slideleft:duration=0.25" in joined
    assert "aevalsrc=" not in joined
    assert "-an" in cmd
    assert (tmp_path / "slide_hook.png").is_file()
    assert (tmp_path / "slide_bg_0.png").is_file()
    assert (tmp_path / "slide_card_0.png").is_file()
    assert (tmp_path / "slide_overlay_0.png").is_file()
    assert (tmp_path / "slide_final_cta.png").is_file()
    assert Image.open(tmp_path / "slide_hook.png").size == (1080, 1920)
    assert Image.open(tmp_path / "slide_bg_0.png").size == (1080, 1920)
    card_0 = Image.open(tmp_path / "slide_card_0.png").convert("RGB")
    assert card_0.size == (780, 800)
    assert card_0.getpixel((5, 400)) == (210, 60, 60)
    assert card_0.getpixel((774, 400)) == (210, 60, 60)
    assert card_0.getpixel((390, 5)) == (210, 60, 60)
    assert Image.open(tmp_path / "slide_final_cta.png").size == (1080, 1920)

    # Проверяем, что в safe-zone снизу (y >= 1520) и справа (x >= 920) оверлей прозрачен
    ov = Image.open(tmp_path / "slide_overlay_0.png").convert("RGBA")
    assert ov.getpixel((500, 1600))[3] == 0
    assert ov.getpixel((960, 1300))[3] == 0
    # В левом верхнем углу карточки присутствует красный бейдж скидки (255, 59, 48)
    assert ov.getpixel((120 + 28, 304 + 28))[:3] == (255, 59, 48)

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg не установлен на хосте; dry-run прогоняется в контейнере")

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert out_mp4.is_file() and out_mp4.stat().st_size > 1024

    if shutil.which("ffprobe") is not None:
        probe = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", str(out_mp4)],
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(probe.stdout)
        vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
        audio_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        assert int(vstream["width"]) == 1080
        assert int(vstream["height"]) == 1920
        assert audio_streams == []
        duration = float(info["format"]["duration"])
        assert 12.5 <= duration <= 16.5

    # 2. Круглогодичный режим (is_new_year=False) + реальный аудиофайл AAC
    bg_wav = tmp_path / "bg_music.wav"
    _write_test_wav(bg_wav)
    out_audio_mp4 = tmp_path / "out_with_audio.mp4"
    cmd_audio = build_ffmpeg_slideshow_command(
        imgs,
        ["990", "2490", "3490"],
        out_audio_mp4,
        work_dir=tmp_path,
        channel_mention="@lovec_ym",
        old_prices=[None, None, None],
        discounts=[None, None, None],
        ratings=[None, None, None],
        audio_file=bg_wav,
        header="Топ находок · Яндекс Маркет",
        is_new_year=False,
    )
    joined_audio = " ".join(cmd_audio)
    assert "aevalsrc=" not in joined_audio
    assert "volume=0.18" in joined_audio
    assert "afade=t=in" in joined_audio and "afade=t=out" in joined_audio

    proc_audio = subprocess.run(cmd_audio, capture_output=True, text=True, check=False)
    assert proc_audio.returncode == 0, proc_audio.stderr
    assert out_audio_mp4.is_file() and out_audio_mp4.stat().st_size > 1024

    if shutil.which("ffprobe") is not None:
        probe_a = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", str(out_audio_mp4)],
            capture_output=True,
            text=True,
            check=True,
        )
        info_a = json.loads(probe_a.stdout)
        astream = next(s for s in info_a["streams"] if s["codec_type"] == "audio")
        assert astream["codec_name"] == "aac"
        duration_a = float(info_a["format"]["duration"])
        assert 12.5 <= duration_a <= 16.5


async def test_daily_ny_video_job_retry_dedup_and_cleanup(db, tmp_path: Path) -> None:
    outbox = tmp_path / "video_outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    # Старый файл (старше 14 дней) должен удалиться при сохранении нового
    stale = outbox / "lovec_ym_2026-11-01.mp4"
    stale.write_bytes(b"OLD")
    import os, time as _time
    old_ts = _time.time() - 20 * 86400
    os.utime(stale, (old_ts, old_ts))

    cfg = make_config(
        api_retry_attempts=2,
        api_retry_backoff=0.0,
        channel_id="@yanmarket_test",
        daily_video_outbox_dir=str(outbox),
        daily_video_retention_days=14,
    )
    ny_time = datetime(2026, 12, 21, 20, 0, tzinfo=MSK)
    pub_iso = ny_time.replace(hour=12).astimezone(timezone.utc).isoformat(timespec="seconds")

    for idx in range(3):
        img = tmp_path / f"card_{idx}.png"
        Image.new("RGB", (400, 400), color=(100 + idx * 40, 80, 140)).save(img)
        pid = db.create_post(
            {
                "original_url": f"https://market.yandex.ru/product/{idx}",
                "normalized_key": f"ym:item:{idx}",
                "title": f"Подарок {idx}",
                "price": str(900 + idx * 1000),
                "photo_ref": str(img),
                "user_note": f"ny_2026:slot_{idx + 1}",
                "status": "published",
                "published_at": pub_iso,
            }
        )
        assert pid > 0

    assert len(collect_daily_ny_items(db, cfg.timezone, now_local=ny_time)) == 3

    class FlakyVideoBot:
        def __init__(self) -> None:
            self.attempts = 0
            self.sent_paths: list[Path] = []
            self.captions: list[str] = []

        async def send_video(self, **kwargs: Any) -> SimpleNamespace:
            self.attempts += 1
            self.sent_paths.append(Path(kwargs["video"].path))
            self.captions.append(str(kwargs.get("caption") or ""))
            if self.attempts == 1:
                raise RuntimeError("temporary telegram timeout")
            return SimpleNamespace(message_id=999)

    bot = FlakyVideoBot()

    async def fake_render(cmd: list[str]) -> None:
        Path(cmd[-1]).write_bytes(b"FAKE_MP4_DATA")

    ok = await run_daily_ny_video_job(bot, db, cfg, now_local=ny_time, render_fn=fake_render)
    assert ok is True
    assert bot.attempts == 2
    assert db.has_ny_video_sent("2026-12-21") is True
    # Файл атомарно сохранён в video_outbox, старый удалён
    saved = outbox / "lovec_ym_2026-12-21.mp4"
    assert saved.is_file() and saved.read_bytes() == b"FAKE_MP4_DATA"
    assert not stale.exists()
    assert "🎄" in bot.captions[-1] and "Топ подарков" in bot.captions[-1]

    # Повторный запуск в тот же день не отправляет повторно
    ok_second = await run_daily_ny_video_job(bot, db, cfg, now_local=ny_time, render_fn=fake_render)
    assert ok_second is False
    assert bot.attempts == 2

    # Круглогодичный режим: после 29.12.2026 (например 2027-01-05) ролик генерируется с нейтральной шапкой
    post_ny = datetime(2027, 1, 5, 20, 0, tzinfo=MSK)
    pub_post_ny = post_ny.replace(hour=12).astimezone(timezone.utc).isoformat(timespec="seconds")
    for idx in range(3):
        img = tmp_path / f"jan_{idx}.png"
        Image.new("RGB", (400, 400), color=(90 + idx * 30, 120, 100)).save(img)
        db.create_post(
            {
                "original_url": f"https://market.yandex.ru/product/jan_{idx}",
                "normalized_key": f"ym:item:jan_{idx}",
                "title": f"Плед уютный {idx}",
                "price": str(1200 + idx * 500),
                "photo_ref": str(img),
                "status": "published",
                "published_at": pub_post_ny,
            }
        )
    ok_jan = await run_daily_ny_video_job(bot, db, cfg, now_local=post_ny, render_fn=fake_render)
    assert ok_jan is True
    assert (outbox / "lovec_ym_2027-01-05.mp4").is_file()
    jan_cap = bot.captions[-1]
    assert "🔥" in jan_cap
    assert "Топ находок · Яндекс Маркет" in jan_cap
    assert "подарков" not in jan_cap.lower()
