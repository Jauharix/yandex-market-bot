from __future__ import annotations

import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

import bot
import publishing
import vk_group
from db import utc_now_iso
from tests.conftest import make_config, make_post
from tests.test_publishing import Sender


@pytest.fixture
def deal(db):
    post_id = db.create_post({
        **make_post(), "status": "draft", "price": "700", "wb_price": "1000",
        "ozon_price": "1200", "price_check_status": "verified",
    })
    return db.get_post(post_id)


@pytest.fixture
def vk_config():
    return make_config(vk_group_crosspost_enabled=True, vk_group_id="123", vk_group_token="test-token")


def mock_vk_api(monkeypatch, *, fail_wall=None):
    calls = []

    async def photo(*args):
        return b"photo-bytes"

    async def handle(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append((method, request.content))
        if method == "upload":
            return httpx.Response(200, json={"server": 99, "photo": "photo-data", "hash": "hash"})
        if method == "wall.post" and fail_wall:
            failure = fail_wall(request, sum(name == method for name, _ in calls))
            if failure is not None:
                return failure
        return httpx.Response(200, json={"response": {
            "photos.getWallUploadServer": {"upload_url": "https://upload.example/upload"},
            "photos.saveWallPhoto": [{"owner_id": -123, "id": 99}],
            "wall.post": {"post_id": 421},
        }[method]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(vk_group, "_photo_bytes", photo)
    return calls, factory


async def test_vk_posts_photo_comparison_and_ad_once(db, deal, vk_config, monkeypatch):
    calls, factory = mock_vk_api(monkeypatch)
    results = await asyncio.gather(*[
        vk_group.crosspost_deal(db, vk_config, deal, client_factory=factory) for _ in range(2)
    ])
    assert results.count(421) == results.count(None) == 1
    assert [name for name, _ in calls] == [
        "photos.getWallUploadServer", "upload", "photos.saveWallPhoto", "wall.post",
    ]
    assert b"photo-bytes" in calls[1][1]
    fields = parse_qs(calls[-1][1].decode())
    assert fields["owner_id"] == ["-123"]
    assert fields["attachments"] == ["photo-123_99"]
    assert fields["mark_as_ads"] == ["1"]
    assert all(value in fields["message"][0] for value in (
        "Дешевле рынка на 300", "−30%", "Wildberries: 1000 ₽", "Ozon: 1200 ₽",
        deal["affiliate_url"], "Реклама.", f'erid: {deal["erid"]}',
    ))
    with db._connect() as conn:
        assert tuple(conn.execute("SELECT status, vk_post_id FROM vk_group_posts").fetchone()) == (
            "published", 421,
        )


async def test_vk_skips_flag_off_missing_erid_and_missing_comparison(db, deal, vk_config, monkeypatch):
    calls, factory = mock_vk_api(monkeypatch)
    assert await vk_group.crosspost_deal(db, make_config(), deal, client_factory=factory) is None
    assert await vk_group.crosspost_deal(db, vk_config, {**deal, "erid": ""}, client_factory=factory) is None
    assert await vk_group.crosspost_deal(db, vk_config, {**deal, "wb_price": "", "ozon_price": ""},
                                         client_factory=factory) is None
    assert not calls


async def test_vk_retries_explicit_throttle_with_same_guid(db, deal, vk_config, monkeypatch):
    calls, factory = mock_vk_api(
        monkeypatch, fail_wall=lambda _, attempt: httpx.Response(200, json={"error": {"error_code": 6}})
        if attempt == 1 else None,
    )
    assert await vk_group.crosspost_deal(db, vk_config, deal, client_factory=factory) == 421
    payloads = [parse_qs(data.decode()) for name, data in calls if name == "wall.post"]
    assert len(payloads) == 2 and payloads[0]["guid"] == payloads[1]["guid"]


async def test_vk_never_repeats_ambiguous_wall_post(db, deal, vk_config, monkeypatch):
    def timeout(request, attempt):
        raise httpx.ReadTimeout("lost response", request=request)

    calls, factory = mock_vk_api(monkeypatch, fail_wall=timeout)
    for _ in range(2):
        assert await vk_group.crosspost_deal(db, vk_config, deal, client_factory=factory) is None
    assert [name for name, _ in calls].count("wall.post") == 1
    with db._connect() as conn:
        assert tuple(conn.execute("SELECT status, vk_post_id FROM vk_group_posts").fetchone()) == (
            "uncertain", None,
        )


@pytest.mark.parametrize("queued", [False, True])
async def test_vk_failure_preserves_telegram_publishing(db, deal, vk_config, fake_bot, notifier, monkeypatch, queued):
    async def fail(*args):
        assert db.get_post(deal["id"])["status"] == "published"
        raise RuntimeError("VK down")

    monkeypatch.setattr(publishing, "crosspost_deal", fail)
    sender = Sender()
    if queued:
        db.update_post(deal["id"], status="queued", scheduled_at=utc_now_iso())
        monkeypatch.setattr(bot, "send_post_content", sender)
        await bot.process_scheduled_queue(fake_bot, db, vk_config, notify=notifier)
    else:
        assert await publishing.publish_post(fake_bot, db, vk_config, deal, sender, notify=notifier) == "published"
    assert len(sender.calls) == 1
    assert "Дешевле рынка" in sender.calls[0]["text"]
    assert "Реклама." in sender.calls[0]["text"]
    assert db.get_post(deal["id"])["channel_message_id"] == 555
