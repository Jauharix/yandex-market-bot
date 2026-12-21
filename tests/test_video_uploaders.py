"""Тесты опциональной загрузки ежедневного MP4 в YouTube Shorts и VK Клипы."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from new_year import crosspost_daily_ny_video
from tests.conftest import make_config
from vk_clips_uploader import (
    build_vk_clip_description,
    main as vk_main,
    upload_vk_clip,
)
from youtube_uploader import (
    build_shorts_description,
    build_shorts_title,
    main as yt_main,
    upload_youtube_short,
)


def _dummy_mp4(tmp_path: Path) -> Path:
    path = tmp_path / "daily.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42FAKE_MP4_DATA")
    return path


def test_youtube_title_and_description() -> None:
    title = build_shorts_title("Очень длинный заголовок подборки подарков с Яндекс Маркета для дома, офиса, семьи и друзей на Новый год")
    assert len(title) <= 90
    assert "#shorts" in title.lower()

    desc = build_shorts_description("@lovec_ym")
    assert "@lovec_ym" in desc
    assert "https://t.me/lovec_ym" in desc


async def test_youtube_uploader_skip_and_dry_run(tmp_path: Path, monkeypatch, capsys) -> None:
    for var in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    mp4 = _dummy_mp4(tmp_path)

    res_skip = await upload_youtube_short(mp4, title="Подарки до 3000 ₽")
    assert res_skip["status"] == "skipped"

    res_dry = await upload_youtube_short(mp4, title="Подарки до 3000 ₽", dry_run=True)
    assert res_dry["status"] == "dry_run"
    assert res_dry["metadata"]["status"]["privacyStatus"] == "public"
    assert res_dry["metadata"]["snippet"]["categoryId"] == "22"
    assert "#shorts" in res_dry["metadata"]["snippet"]["title"].lower()


def test_cli_dry_run_flags(tmp_path: Path, capsys) -> None:
    mp4 = _dummy_mp4(tmp_path)

    rc_yt = yt_main(["--video", str(mp4), "--title", "Тест", "--dry-run"])
    assert rc_yt == 0
    out_yt = json.loads(capsys.readouterr().out)
    assert out_yt["status"] == "dry_run"

    rc_vk = vk_main(["--video", str(mp4), "--title", "Тест", "--dry-run"])
    assert rc_vk == 0
    out_vk = json.loads(capsys.readouterr().out)
    assert out_vk["status"] == "dry_run"


async def test_youtube_uploader_mock_http(tmp_path: Path) -> None:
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
        return httpx.Response(404)

    res = await upload_youtube_short(
        mp4,
        title="Топ подарков до 5000 ₽",
        channel_mention="@lovec_ym",
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    assert res["status"] == "uploaded"
    assert res["id"] == "YT_VID_42"
    assert res["url"] == "https://youtube.com/shorts/YT_VID_42"
    assert captured_meta["status"]["privacyStatus"] == "public"
    assert captured_meta["snippet"]["categoryId"] == "22"
    assert "@lovec_ym" in captured_meta["snippet"]["description"]
    assert len(calls) == 3


async def test_vk_clips_uploader_skip_and_dry_run(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("VK_CLIPS_TOKEN", raising=False)
    monkeypatch.delenv("VK_GROUP_ID", raising=False)
    mp4 = _dummy_mp4(tmp_path)

    res_skip = await upload_vk_clip(mp4, title="Подарки на Новый год")
    assert res_skip["status"] == "skipped"

    res_dry = await upload_vk_clip(mp4, title="Подарки", group_id="-12345", dry_run=True)
    assert res_dry["status"] == "dry_run"
    assert res_dry["params"]["wallpost"] == "1"
    assert res_dry["params"]["group_id"] == "12345"
    assert res_dry["params"]["file_size"] == str(mp4.stat().st_size)
    assert "@lovec_ym" in res_dry["params"]["description"]


async def test_vk_clips_uploader_mock_http(tmp_path: Path) -> None:
    mp4 = _dummy_mp4(tmp_path)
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
        description=build_vk_clip_description("Топ подарков", "@lovec_ym"),
        token="VK_FAKE",
        group_id="-999",
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    assert res["status"] == "uploaded"
    assert res["id"] == "-999_777"
    assert res["url"] == "https://vk.com/clip-999_777"
    assert uploaded is True
    assert "wallpost=1" in seen_create_body
    assert "group_id=999" in seen_create_body
    assert f"file_size={mp4.stat().st_size}" in seen_create_body


async def test_crosspost_isolation_and_sqlite_dedup(db, tmp_path: Path) -> None:
    mp4 = _dummy_mp4(tmp_path)
    cfg = make_config(channel_id="@lovec_ym")
    vk_calls = 0

    async def failing_yt(*args, **kwargs):
        raise RuntimeError("youtube quota exceeded")

    async def ok_vk(*args, **kwargs):
        nonlocal vk_calls
        vk_calls += 1
        return {"status": "uploaded", "platform": "vk_clips", "id": "-999_1", "url": "https://vk.com/clip-999_1"}

    res1 = await crosspost_daily_ny_video(
        mp4,
        "2026-12-21",
        db,
        cfg,
        yt_upload_fn=failing_yt,
        vk_upload_fn=ok_vk,
    )
    assert res1["youtube"]["status"] == "failed"
    assert res1["vk_clips"]["status"] == "uploaded"
    assert db.has_video_uploaded("2026-12-21", "youtube") is False
    assert db.has_video_uploaded("2026-12-21", "vk_clips") is True
    assert db.get_video_upload("2026-12-21", "vk_clips")["external_id"] == "-999_1"
    assert vk_calls == 1

    async def ok_yt(*args, **kwargs):
        return {"status": "uploaded", "platform": "youtube", "id": "YT_1", "url": "https://youtube.com/shorts/YT_1"}

    # Повторный вызов за тот же день не дублирует VK, но докачивает упавший YouTube
    res2 = await crosspost_daily_ny_video(
        mp4,
        "2026-12-21",
        db,
        cfg,
        yt_upload_fn=ok_yt,
        vk_upload_fn=ok_vk,
    )
    assert res2["youtube"]["status"] == "uploaded"
    assert res2["vk_clips"]["status"] == "duplicate"
    assert db.has_video_uploaded("2026-12-21", "youtube") is True
    assert vk_calls == 1
