"""Тесты органической атрибуции chat_member и синхронизации с AdROI Tracker."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx

from adroi_organic import (
    VK_CAMPAIGN_SLUG,
    VK_INVITE_NAME,
    YT_CAMPAIGN_SLUG,
    YT_INVITE_NAME,
    ensure_adroi_organic_campaigns,
    handle_chat_member_update,
    sync_organic_to_adroi,
)
from tests.conftest import make_config


def _member_event(
    *,
    username: str = "lovec_ym",
    chat_id: int = -100123,
    user_id: int = 42,
    old_status: str = "left",
    new_status: str = "member",
    invite_name: str = "",
) -> Any:
    invite = SimpleNamespace(name=invite_name, invite_link=f"https://t.me/+INV_{invite_name}") if invite_name else None
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, username=username),
        old_chat_member=SimpleNamespace(status=old_status, user=SimpleNamespace(id=user_id)),
        new_chat_member=SimpleNamespace(status=new_status, user=SimpleNamespace(id=user_id)),
        invite_link=invite,
    )


def test_chat_member_attribution_leave_and_dedup(db) -> None:
    # Чужой канал игнорируется
    ev_other = _member_event(username="other_channel", invite_name=YT_INVITE_NAME)
    assert handle_chat_member_update(ev_other, db, "@lovec_ym", update_id=1) is None

    # Вступление по YT-ссылке
    ev_yt = _member_event(user_id=101, invite_name=YT_INVITE_NAME)
    assert handle_chat_member_update(ev_yt, db, "@lovec_ym", update_id=10) == "join:youtube"
    # Повторный update_id дедуплицируется
    assert handle_chat_member_update(ev_yt, db, "@lovec_ym", update_id=10) == "duplicate"

    # Вступление по VK-ссылке
    ev_vk = _member_event(user_id=202, invite_name=VK_INVITE_NAME)
    assert handle_chat_member_update(ev_vk, db, "@lovec_ym", update_id=11) == "join:vk"

    # Выход пользователя из YT-когорты атрибутируется к youtube
    ev_leave = _member_event(user_id=101, old_status="member", new_status="left")
    assert handle_chat_member_update(ev_leave, db, "@lovec_ym", update_id=12) == "leave:youtube"

    stats = db.get_organic_stats()
    assert stats["sources"]["youtube"] == {"joins": 1, "leaves": 1, "net": 0}
    assert stats["sources"]["vk"] == {"joins": 1, "leaves": 0, "net": 1}
    assert stats["total_joins"] == 2
    assert stats["total_leaves"] == 1
    assert stats["total_net"] == 1


async def test_ensure_campaigns_and_sync_organic_to_adroi(db) -> None:
    handle_chat_member_update(_member_event(user_id=1, invite_name=YT_INVITE_NAME), db, "@lovec_ym", update_id=100)
    handle_chat_member_update(_member_event(user_id=2, invite_name=YT_INVITE_NAME), db, "@lovec_ym", update_id=101)
    handle_chat_member_update(_member_event(user_id=3, invite_name=VK_INVITE_NAME), db, "@lovec_ym", update_id=102)
    db.record_video_upload("2026-12-26", "youtube", "uploaded", external_id="YT1")

    store: dict[str, dict[str, Any]] = {}
    patches: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and url.endswith("/api/campaigns"):
            return httpx.Response(200, json={"campaigns": list(store.values())})
        if request.method == "POST" and url.endswith("/api/campaigns"):
            body = json.loads(request.content.decode("utf-8"))
            cid = f"cid-{len(store) + 1}"
            rec = {"id": cid, "clicks": 0, "leads": 0, "sales": 0, "revenue": 0, **body}
            store[cid] = rec
            return httpx.Response(201, json={"campaign": rec})
        if request.method == "PATCH" and "/api/campaigns/" in url:
            cid = url.rsplit("/", 1)[-1]
            body = json.loads(request.content.decode("utf-8"))
            patches.append((cid, body))
            store[cid].update(body)
            return httpx.Response(200, json={"campaign": store[cid]})
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "YT_TOK"})
        if "youtube/v3/channels" in url:
            return httpx.Response(
                200,
                json={"items": [{"statistics": {"viewCount": "5432", "videoCount": "7", "subscriberCount": "19"}}]},
            )
        return httpx.Response(404)

    factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))

    # Идемпотентное создание
    c1 = await ensure_adroi_organic_campaigns(
        "http://adroi.local",
        yt_invite_url="https://t.me/+YT_INV",
        vk_invite_url="https://t.me/+VK_INV",
        client_factory=factory,
    )
    c2 = await ensure_adroi_organic_campaigns(
        "http://adroi.local",
        yt_invite_url="https://t.me/+YT_INV",
        vk_invite_url="https://t.me/+VK_INV",
        client_factory=factory,
    )
    assert len(store) == 2
    assert c1["youtube"]["id"] == c2["youtube"]["id"]
    assert c1["vk"]["id"] == c2["vk"]["id"]
    assert store[c1["youtube"]["id"]]["utmCampaign"] == YT_CAMPAIGN_SLUG
    assert store[c1["vk"]["id"]]["utmCampaign"] == VK_CAMPAIGN_SLUG

    class FakeBot:
        def __init__(self) -> None:
            self.created_invites: list[str] = []
            self.messages: list[str] = []

        async def create_chat_invite_link(self, chat_id: str, name: str) -> SimpleNamespace:
            self.created_invites.append(name)
            return SimpleNamespace(invite_link=f"https://t.me/+REAL_{name}")

        async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
            self.messages.append(text)

        async def get_chat_member_count(self, chat_id: str) -> int:
            return 250

    bot = FakeBot()
    cfg = make_config(
        channel_id="@lovec_ym",
        adroi_api_url="http://adroi.local",
        youtube_client_id="cid",
        youtube_client_secret="sec",
        youtube_refresh_token="ref",
    )
    summary = await sync_organic_to_adroi(bot, db, cfg, client_factory=factory)
    assert set(bot.created_invites) == {YT_INVITE_NAME, VK_INVITE_NAME}
    assert len(bot.messages) == 1
    assert summary["member_count"] == 250
    assert summary["yt_stats"]["views"] == 5432
    assert summary["campaigns"]["youtube"]["leads"] == 2
    assert summary["campaigns"]["vk"]["leads"] == 1
    assert summary["campaigns"]["youtube"]["spend"] == 0
    assert summary["funnel"]["youtube"]["view_to_join_pct"] == round(2 / 5432 * 100.0, 2)
    assert summary["funnel"]["youtube"]["join_to_click_pct"] == 0.0
    assert "5432" in store[c1["youtube"]["id"]]["note"]
    assert "просмотр→вступление=" in store[c1["youtube"]["id"]]["note"]
    assert db.get_setting("last_organic_funnel_json")
    # Повторный sync не пересоздаёт ссылки и не спамит админа
    await sync_organic_to_adroi(bot, db, cfg, client_factory=factory)
    assert len(bot.created_invites) == 2
    assert len(bot.messages) == 1

    # Проверка сбора VK просмотров при заданных VK ключах
    def handler_with_vk(request: httpx.Request) -> httpx.Response:
        if "api.vk.com/method/video.get" in str(request.url):
            return httpx.Response(200, json={"response": {"count": 3, "items": [{"views": 120}, {"views": 380}]}})
        return handler(request)

    cfg_vk = make_config(
        channel_id="@lovec_ym",
        adroi_api_url="http://adroi.local",
        vk_clips_token="VK_TOK",
        vk_group_id="12345",
    )
    sum_vk = await sync_organic_to_adroi(
        bot, db, cfg_vk,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler_with_vk)),
    )
    assert sum_vk["vk_stats"] == {"views": 500, "videos": 3}
    assert sum_vk["funnel"]["vk"]["views"] == 500
    assert sum_vk["funnel"]["vk"]["view_to_join_pct"] == round(1 / 500 * 100.0, 2)
