"""Тесты опциональной загрузки ежедневного MP4 в YouTube Shorts и VK Клипы."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from new_year import crosspost_daily_ny_video, retry_failed_video_uploads
from tests.conftest import make_config
from vk_clips_uploader import (
    build_vk_clip_description,
    is_vk_clips_configured,
    main as vk_main,
    parse_positive_vk_group_id,
    sanitize_vk_error,
    upload_vk_clip,
)
from youtube_uploader import (
    _strip_urls,
    build_shorts_description,
    build_shorts_title,
    build_youtube_metadata,
    fetch_youtube_channel_stats,
    main as yt_main,
    upload_youtube_short,
)


_FORBIDDEN_URL_MARKERS = (
    "http://",
    "https://",
    "www.",
    "t.me",
    "vk.me",
    "vk.com",
    "market.yandex.ru",
    "ya.cc",
    "clck.ru",
    ".ru/",
    ".com/",
)


def _dummy_mp4(tmp_path: Path, name: str = "daily.mp4") -> Path:
    path = tmp_path / name
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42FAKE_MP4_DATA")
    return path


def _assert_zero_urls(text: str) -> None:
    low = text.lower()
    for marker in _FORBIDDEN_URL_MARKERS:
        assert marker not in low, f"Found forbidden URL marker {marker!r} in: {text!r}"


def test_strip_urls_and_zero_urls_in_descriptions() -> None:
    dirty = (
        "Скидка https://market.yandex.ru/cc/ABC http://example.com www.test.ru "
        "t.me/lovec_ym vk.me/club123 ya.cc/m/1 clck.ru/XYZ foo.ru/bar shop.com"
    )
    cleaned = _strip_urls(dirty)
    _assert_zero_urls(cleaned)
    assert "Скидка" in cleaned

    yt_title = build_shorts_title("Топ находок https://t.me/lovec_ym market.yandex.ru/cc/123 для дома")
    assert len(yt_title) <= 95
    assert "#shorts" in yt_title.lower()
    _assert_zero_urls(yt_title)

    from new_year import build_dynamic_video_title
    dyn_ny = build_shorts_title(build_dynamic_video_title(items_count=5, max_discount=72, max_price=3500, is_new_year=True))
    dyn_yr = build_shorts_title(build_dynamic_video_title(items_count=5, max_discount=72, max_price=3500, is_new_year=False))
    assert len(dyn_ny) <= 95 and "#shorts" in dyn_ny.lower() and "−72%" in dyn_ny
    assert len(dyn_yr) <= 95 and "#shorts" in dyn_yr.lower() and "−72%" in dyn_yr
    _assert_zero_urls(dyn_ny)
    _assert_zero_urls(dyn_yr)

    vk_from_dyn = build_vk_clip_description(dyn_yr, "@lovec_ym")
    assert "#shorts" not in vk_from_dyn.lower()
    assert "−72%" in vk_from_dyn
    _assert_zero_urls(vk_from_dyn)

    yt_desc = build_shorts_description("@lovec_ym", extra_lines=["Смотри https://t.me/lovec_ym и ya.cc/123"])
    assert "в описании канала" in yt_desc
    assert "#shorts" in yt_desc and "#яндексмаркет" in yt_desc
    assert "подарков" not in yt_desc.lower()
    _assert_zero_urls(yt_desc)

    yt_meta = build_youtube_metadata("Топ https://vk.me/abc", yt_desc)
    _assert_zero_urls(yt_meta["snippet"]["title"])
    _assert_zero_urls(yt_meta["snippet"]["description"])

    vk_desc = build_vk_clip_description("Топ находок t.me/lovec_ym https://market.yandex.ru/cc/1", "@lovec_ym")
    assert "в описании сообщества/профиля" in vk_desc
    assert "#яндексмаркет" in vk_desc and "#выгодно" in vk_desc
    _assert_zero_urls(vk_desc)


def test_vk_group_id_validation_and_error_sanitization() -> None:
    assert parse_positive_vk_group_id("") is None
    assert parse_positive_vk_group_id("0") is None
    assert parse_positive_vk_group_id("-12345") is None
    assert parse_positive_vk_group_id("abc") is None
    assert parse_positive_vk_group_id("12345") == 12345

    assert is_vk_clips_configured("", "12345") is False
    assert is_vk_clips_configured("tok", "") is False
    assert is_vk_clips_configured("tok", "-12345") is False
    assert is_vk_clips_configured("tok", "12345") is True

    secret = "vk1.a.SUPER_SECRET_TOKEN_XYZ"
    err5 = sanitize_vk_error(
        {"error_code": 5, "error_msg": f"User authorization failed access_token={secret} {secret}"},
        token=secret,
    )
    assert secret not in err5
    assert "VK error 5" in err5
    assert "auth/IP issue" in err5

    err15 = sanitize_vk_error({"error_code": 15, "error_msg": "Access denied"}, token=secret)
    assert "VK error 15" in err15
    assert "auth/IP issue" not in err15


async def test_youtube_uploader_skip_and_dry_run(tmp_path: Path, monkeypatch) -> None:
    for var in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    mp4 = _dummy_mp4(tmp_path)

    res_skip = await upload_youtube_short(mp4, title="Топ находок")
    assert res_skip["status"] == "skipped"

    res_dry = await upload_youtube_short(mp4, title="Топ находок до 3000 ₽", dry_run=True)
    assert res_dry["status"] == "dry_run"
    assert res_dry["metadata"]["status"]["privacyStatus"] == "public"
    assert res_dry["metadata"]["snippet"]["categoryId"] == "22"
    _assert_zero_urls(res_dry["metadata"]["snippet"]["description"])


def test_cli_dry_run_flags(tmp_path: Path, capsys) -> None:
    mp4 = _dummy_mp4(tmp_path)

    rc_yt = yt_main(["--video", str(mp4), "--title", "Тест", "--dry-run"])
    assert rc_yt == 0
    out_yt = json.loads(capsys.readouterr().out)
    assert out_yt["status"] == "dry_run"
    _assert_zero_urls(out_yt["metadata"]["snippet"]["description"])

    rc_vk = vk_main(["--video", str(mp4), "--title", "Тест", "--dry-run"])
    assert rc_vk == 0
    out_vk = json.loads(capsys.readouterr().out)
    assert out_vk["status"] == "dry_run"
    _assert_zero_urls(out_vk["params"]["description"])


async def test_youtube_uploader_and_stats_mock_http(tmp_path: Path) -> None:
    mp4 = _dummy_mp4(tmp_path)
    calls: list[tuple[str, str]] = []
    captured_meta: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if "oauth2.googleapis.com/token" in str(request.url):
            return httpx.Response(200, json={"access_token": "FAKE_ACCESS_TOKEN"})
        if "upload/youtube/v3/videos" in str(request.url):
            assert request.headers["Authorization"] == "Bearer FAKE_ACCESS_TOKEN"
            captured_meta.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, headers={"Location": "https://upload.example/session/123"})
        if "upload.example/session/123" in str(request.url):
            assert request.content == mp4.read_bytes()
            return httpx.Response(200, json={"id": "YT_VID_42"})
        if "youtube/v3/channels" in str(request.url):
            return httpx.Response(
                200,
                json={"items": [{"statistics": {"viewCount": "1234", "videoCount": "12", "subscriberCount": "55"}}]},
            )
        return httpx.Response(404)

    factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    res = await upload_youtube_short(
        mp4,
        title="Топ находок до 3500 ₽",
        channel_mention="@lovec_ym",
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        client_factory=factory,
    )
    assert res["status"] == "uploaded"
    assert res["id"] == "YT_VID_42"
    _assert_zero_urls(captured_meta["snippet"]["description"])
    assert len(calls) == 3

    stats = await fetch_youtube_channel_stats(
        "UCZbzqvBgfGTYvTHkhVlv-oA",
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        client_factory=factory,
    )
    assert stats == {"views": 1234, "videos": 12, "subscribers": 55}


async def test_vk_clips_uploader_skip_invalid_group_and_mock_http(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("VK_CLIPS_TOKEN", raising=False)
    monkeypatch.delenv("VK_GROUP_ID", raising=False)
    mp4 = _dummy_mp4(tmp_path)

    # Нет обоих ключей -> skip
    assert (await upload_vk_clip(mp4, title="Находки"))["status"] == "skipped"
    # Есть токен, но нет или отрицательный group_id -> skip (никогда не льём на личную страницу)
    assert (await upload_vk_clip(mp4, title="Находки", token="tok", group_id=""))["status"] == "skipped"
    assert (await upload_vk_clip(mp4, title="Находки", token="tok", group_id="-12345"))["status"] == "skipped"
    assert (await upload_vk_clip(mp4, title="Находки", token="tok", group_id="0"))["status"] == "skipped"

    res_dry = await upload_vk_clip(mp4, title="Находки", group_id="12345", dry_run=True)
    assert res_dry["status"] == "dry_run"
    assert res_dry["params"]["wallpost"] == "1"
    assert res_dry["params"]["group_id"] == "12345"
    _assert_zero_urls(res_dry["params"]["description"])

    seen_create_body = ""
    uploaded = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_create_body, uploaded
        if "api.vk.com/method/shortVideo.create" in str(request.url):
            seen_create_body = request.content.decode("utf-8")
            return httpx.Response(
                200,
                json={
                    "response": {
                        "upload_url": "https://vk-upload.example/clip",
                        "video_id": 777,
                        "owner_id": -999,
                    }
                },
            )
        if "vk-upload.example/clip" in str(request.url):
            uploaded = True
            return httpx.Response(200, json={"video_id": 777, "owner_id": -999})
        return httpx.Response(404)

    res = await upload_vk_clip(
        mp4,
        description=build_vk_clip_description("Топ находок https://t.me/lovec_ym", "@lovec_ym"),
        token="VK_FAKE",
        group_id="999",
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    assert res["status"] == "uploaded"
    assert res["platform"] == "vk"
    assert res["id"] == "-999_777"
    assert uploaded is True
    assert "wallpost=1" in seen_create_body
    assert "group_id=999" in seen_create_body


async def test_crosspost_isolation_dedup_and_outbox_retry(db, tmp_path: Path) -> None:
    mp4 = _dummy_mp4(tmp_path, "lovec_ym_2026-12-30.mp4")
    secret = "vk1.a.SECRET_ERR_TOKEN"
    cfg = make_config(channel_id="@lovec_ym", vk_clips_token=secret, vk_group_id="999")
    vk_calls = 0

    async def failing_yt(*args, **kwargs):
        raise RuntimeError(f"youtube quota exceeded {secret}")

    async def ok_vk(*args, **kwargs):
        nonlocal vk_calls
        vk_calls += 1
        return {"status": "uploaded", "platform": "vk", "id": "-999_1", "url": "https://vk.com/clip-999_1"}

    res1 = await crosspost_daily_ny_video(
        mp4,
        "2026-12-30",
        db,
        cfg,
        yt_upload_fn=failing_yt,
        vk_upload_fn=ok_vk,
    )
    assert res1["youtube"]["status"] == "failed"
    assert res1["vk"]["status"] == "uploaded"
    assert db.has_video_uploaded("2026-12-30", "youtube") is False
    assert db.has_video_uploaded("2026-12-30", "vk") is True
    yt_rec = db.get_video_upload("2026-12-30", "youtube")
    assert yt_rec["attempts"] == 1
    assert yt_rec["file_path"] == str(mp4)
    assert yt_rec["next_retry_at"] != ""
    assert vk_calls == 1

    # Повторный запуск кросспоста не дублирует VK
    async def ok_yt(*args, **kwargs):
        return {"status": "uploaded", "platform": "youtube", "id": "YT_1", "url": "https://youtube.com/shorts/YT_1"}

    # Ретрай из outbox докачивает только failed YouTube без повторного рендера и без дубля VK
    retried = await retry_failed_video_uploads(db, cfg, force=True, yt_upload_fn=ok_yt, vk_upload_fn=ok_vk)
    assert len(retried) == 1
    assert retried[0]["platform"] == "youtube"
    assert retried[0]["status"] == "uploaded"
    assert db.has_video_uploaded("2026-12-30", "youtube") is True
    assert vk_calls == 1


async def test_two_daily_slots_48h_dedup_quota_ollama_and_digest(db, tmp_path: Path) -> None:
    from new_year import (
        build_digest_button_url,
        build_video_digest_message,
        generate_ollama_video_hook,
        publish_or_update_video_digest,
        select_thematic_video_items,
    )

    # 8 свежих опубликованных товаров
    for i in range(1, 9):
        img = tmp_path / f"p_{i}.png"
        img.write_bytes(b"PNG")
        db.create_post(
            {
                "original_url": f"https://market.yandex.ru/product/{i}",
                "normalized_key": f"ym:item:{i}",
                "title": f"Плед и аромасвеча подарочная #{i}",
                "price": str(900 + i * 100),
                "verified_discount_pct": 55.0 if i <= 4 else 35.0,
                "rating": "4.8",
                "affiliate_url": f"https://market.yandex.ru/cc/ITEM{i}?clid=123&erid=ERID{i}",
                "photo_ref": str(img),
                "status": "published",
                "published_at": "2026-12-27T05:00:00+00:00",
            }
        )

    cfg = make_config(
        youtube_max_daily_uploads=2,
        ollama_url="http://ollama.local:11434",
        ollama_model="qwen3:14b",
        adroi_track_digest_clicks=False,
        adroi_public_base_url="https://adroi.ezkit.ru",
    )

    # Слот 1 и слот 2 не пересекаются (48h дедуп)
    items1, theme1 = select_thematic_video_items(db, cfg, slot_index=1, min_items=3, max_items=4)
    assert len(items1) == 4 and theme1
    db.record_video_slot_items("2026-12-27", "slot1", items1)

    items2, theme2 = select_thematic_video_items(db, cfg, slot_index=2, min_items=3, max_items=4)
    assert len(items2) == 4 and theme2
    ids1 = {x["id"] for x in items1}
    ids2 = {x["id"] for x in items2}
    assert ids1.isdisjoint(ids2)

    # YouTube лимит 2/день соблюдается, но VK не блокируется
    mp4 = _dummy_mp4(tmp_path, "quota.mp4")
    async def ok_yt(*args, **kwargs):
        return {"status": "uploaded", "platform": "youtube", "id": "YT_X", "url": "https://youtube.com/shorts/YT_X"}
    async def ok_vk(*args, **kwargs):
        return {"status": "uploaded", "platform": "vk", "id": "-1_1", "url": "https://vk.com/clip-1_1"}

    await crosspost_daily_ny_video(mp4, "2026-12-27_slot1", db, cfg, yt_upload_fn=ok_yt, vk_upload_fn=ok_vk)
    await crosspost_daily_ny_video(mp4, "2026-12-27_slot2", db, cfg, yt_upload_fn=ok_yt, vk_upload_fn=ok_vk)
    res3 = await crosspost_daily_ny_video(mp4, "2026-12-27_slot3", db, cfg, yt_upload_fn=ok_yt, vk_upload_fn=ok_vk)
    assert res3["youtube"]["status"] == "skipped"
    assert res3["youtube"]["reason"] == "daily_quota_limit"
    assert res3["vk"]["status"] == "uploaded"

    # Ollama hook (успех с очисткой URL + <think>) и fallback на таймаут
    def ollama_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"response": "<think>hmm</think>\"Скидки до −55% на уют https://t.me/lovec_ym!\""})
    hook_ok = await generate_ollama_video_hook(
        cfg, items_count=4, max_discount=55, max_price=1500, theme_title=theme1,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(ollama_ok)),
    )
    assert "Скидки до −55%" in hook_ok
    _assert_zero_urls(hook_ok)

    def ollama_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout")
    hook_fb = await generate_ollama_video_hook(
        cfg, items_count=4, max_discount=55, max_price=1500, theme_title=theme1,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(ollama_fail)),
    )
    assert hook_fb
    assert hook_fb.lower().count("наход") <= 1
    _assert_zero_urls(hook_fb)

    # Закреп-дайджест + кнопки без localhost и с сохранением clid/erid
    text, markup = build_video_digest_message(items1, cfg)
    assert "Товары из последнего видео" in text
    assert len(markup.inline_keyboard) == 4
    first_url = markup.inline_keyboard[0][0].url
    assert first_url.startswith("https://market.yandex.ru/cc/")
    assert "clid=123" in first_url and "erid=ERID" in first_url
    assert "127.0.0.1" not in first_url and "localhost" not in first_url and "marketing_adroi" not in first_url
    assert build_digest_button_url("http://127.0.0.1:3000/r/x", cfg) == ""

    sent_calls: list[dict[str, Any]] = []
    class FakeDigestBot:
        async def send_message(self, **kwargs):
            sent_calls.append(kwargs)
            from types import SimpleNamespace
            return SimpleNamespace(message_id=777)

    mid = await publish_or_update_video_digest(FakeDigestBot(), db, cfg, items1, preview_only=True)
    assert mid == 777
    assert sent_calls[0]["chat_id"] == cfg.admin_telegram_id
