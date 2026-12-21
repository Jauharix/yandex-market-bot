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
    assert is_new_year_period(datetime(2026, 12, 30, 23, 59, tzinfo=MSK)) is True
    assert is_new_year_period(datetime(2026, 12, 31, 0, 0, tzinfo=MSK)) is False
    assert is_new_year_period(datetime(2027, 1, 1, 12, 0, tzinfo=MSK)) is False
    # Проверка конвертации из UTC: 2026-12-30 21:00 UTC == 2026-12-31 00:00 MSK -> уже отключено
    assert is_new_year_period(datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc), "Europe/Moscow") is False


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
    assert (slot1.max_price, slot2.max_price, slot3.max_price) == (1000, 3000, 5000)

    # Порог слота 1 (до 1000 ₽): товар за 1500 ₽ должен отфильтроваться, а за 890 ₽ пройти
    deals_batch = [
        _make_deal(product_id="too_expensive", title="Дорогой подарок", price=1500.0),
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
        "Лазерный нивелир HORDER LSK-4D, 16 линий",
        "Лазерный уровень 360 градусов",
        "Перфоратор электрический Bosch GBH",
        "Болгарка УШМ 125 мм",
        "Сварочный аппарат инверторный",
        "Штроборез строительный",
        "Бетономешалка 140 литров",
        "Смеситель для кухни с гибким изливом",
        "Моторное масло Shell Helix 5W-40",
        "Корм для кошек сухой 2 кг",
        "Стиральный порошок автомат 6 кг",
    ):
        assert is_gift_suitable(bad) is False, f"Должен отсеяться: {bad}"

    for tool in (
        "Лазерный нивелир HORDER LSK-4D, 16 линий",
        "Лазерный уровень 360 градусов",
        "Перфоратор электрический Bosch GBH",
        "Болгарка УШМ 125 мм",
        "Сварочный аппарат инверторный",
        "Штроборез строительный",
        "Бетономешалка 140 литров",
    ):
        assert is_blocked_consumer_product(tool) is True, f"Должен блокироваться в filter_candidate: {tool}"
        ok, reason = filter_candidate(_make_deal(product_id="t", title=tool, price=3500.0), cfg, require_reward=False)
        assert ok is False and "строительн" in reason.lower()

    for good in (
        "Беспроводные наушники TWS Xiaomi",
        "Умная колонка Яндекс Станция Лайт с Алисой",
        "Фен для волос мощный с ионизацией",
        "Кофеварка капельная Polaris",
        "Настольная игра для компании",
        "Игровая мышь беспроводная Logitech",
        "Подарочный набор косметики",
    ):
        assert is_gift_suitable(good) is True, f"Должен пройти: {good}"
        assert is_blocked_consumer_product(good) is False

    all_queries = " ".join(q for slot in NEW_YEAR_SLOTS for q in slot.queries).lower()
    assert "нивелир" not in all_queries
    assert "перфоратор" not in all_queries
    assert "алиса" in all_queries
    assert "наушники" in all_queries
    assert "кофеварка" in all_queries
    assert "настольная игра" in all_queries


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
        title="Лампа декоративная настольная",
        url="https://market.yandex.ru/product/plain_ok",
        affiliate_url="https://market.yandex.ru/cc/PLAIN",
        erid="ERID3",
        price=3000.0,
        discount_pct=30.0,
        rating=4.6,
        reviews_count=40,
        reward_rub=150.0,
        reward_pct=5.0,
    )
    alice_hit = DealCandidate(
        product_id="alice_ok",
        normalized_key="ym:item:alice_ok",
        title="Яндекс Станция Лайт с Алисой",
        url="https://market.yandex.ru/product/alice_ok",
        affiliate_url="https://market.yandex.ru/cc/ALICE",
        erid="ERID4",
        price=3990.0,
        discount_pct=32.0,
        rating=4.9,
        reviews_count=1200,
        reward_rub=280.0,
        reward_pct=7.0,
    )
    assert score_ny_gift(alice_hit) > score_ny_gift(plain_good)

    async def fake_deals(slot_cfg, _db, limit=1, queries=None):
        return [level, low_rating, low_reviews, plain_good, alice_hit]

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
    assert db.get_post(created[0])["title"] == "Яндекс Станция Лайт с Алисой"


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
    monkeypatch.delenv("NY_VIDEO_AUDIO_FILE", raising=False)
    imgs: list[Path] = []
    # Не-квадратные цветные фото: проверяем, что cover-кроп 780x960 не оставляет белых полей
    for idx, color in enumerate(((210, 60, 60), (60, 160, 90), (60, 110, 210))):
        p = tmp_path / f"img_{idx}.png"
        Image.new("RGB", (800, 500), color=color).save(p)
        imgs.append(p)

    # 1. По умолчанию: без синтетического aevalsrc-гула (для наложения звука в Shorts/VK Clips)
    out_mp4 = tmp_path / "out_silent.mp4"
    cmd = build_ffmpeg_slideshow_command(
        imgs,
        ["990", "2490", "4990"],
        out_mp4,
        work_dir=tmp_path,
        channel_mention="@lovec_ym",
        titles=[
            "Термокружка подарочная из нержавеющей стали",
            "Беспроводные наушники TWS с шумоподавлением",
            "Яндекс Станция Лайт с Алисой, фиолетовая",
        ],
    )
    joined = " ".join(cmd)
    assert cmd[0] == "ffmpeg"
    assert "zoompan=" in joined
    assert "s=780x960" in joined
    assert "xfade=transition=slideleft:duration=0.25" in joined
    assert "aevalsrc=" not in joined
    assert "-an" in cmd
    assert (tmp_path / "slide_bg_0.png").is_file()
    assert (tmp_path / "slide_card_0.png").is_file()
    assert (tmp_path / "slide_overlay_0.png").is_file()
    assert (tmp_path / "slide_final_cta.png").is_file()
    assert Image.open(tmp_path / "slide_bg_0.png").size == (1080, 1920)
    card_0 = Image.open(tmp_path / "slide_card_0.png").convert("RGB")
    assert card_0.size == (780, 960)
    # Без белых полос по бокам/сверху: края заполнены цветом фото (210, 60, 60)
    assert card_0.getpixel((5, 480)) == (210, 60, 60)
    assert card_0.getpixel((774, 480)) == (210, 60, 60)
    assert card_0.getpixel((390, 5)) == (210, 60, 60)
    assert Image.open(tmp_path / "slide_final_cta.png").size == (1080, 1920)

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
        assert 12.0 <= duration <= 15.0

    # 2. Опциональный реальный аудиофайл: аккуратное подмешивание с volume и afade в AAC
    bg_wav = tmp_path / "bg_music.wav"
    _write_test_wav(bg_wav)
    out_audio_mp4 = tmp_path / "out_with_audio.mp4"
    cmd_audio = build_ffmpeg_slideshow_command(
        imgs,
        ["990", "2490", "4990"],
        out_audio_mp4,
        work_dir=tmp_path,
        channel_mention="@lovec_ym",
        audio_file=bg_wav,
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
        assert 12.0 <= duration_a <= 15.0


async def test_daily_ny_video_job_retry_dedup_and_cleanup(db, tmp_path: Path) -> None:
    cfg = make_config(api_retry_attempts=2, api_retry_backoff=0.0, channel_id="@yanmarket_test")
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

        async def send_video(self, **kwargs: Any) -> SimpleNamespace:
            self.attempts += 1
            self.sent_paths.append(Path(kwargs["video"].path))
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
    # Временный файл .mp4 удалён после отправки
    assert all(not p.exists() for p in bot.sent_paths)

    # Повторный запуск в тот же день не отправляет повторно
    ok_second = await run_daily_ny_video_job(bot, db, cfg, now_local=ny_time, render_fn=fake_render)
    assert ok_second is False
    assert bot.attempts == 2
