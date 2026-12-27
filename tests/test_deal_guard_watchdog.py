"""Тесты pre-publish валидатора verify_deal_before_publish, retry_with_backoff и тихого 24h Watchdog."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from deal_guard import (
    autonomous_watchdog_job,
    normalize_item_key,
    retry_with_backoff,
    verify_deal_before_publish,
)
from new_year import generate_ollama_video_hook
from tests.conftest import make_config
from youtube_uploader import build_shorts_title


def _http_factory(status: int, body: str = "<html><body>В наличии</body></html>"):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body)
    return lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_verify_deal_before_publish_checks_all_rules(db) -> None:
    cfg = make_config(post_dedup_days=14)
    assert normalize_item_key(url="https://market.yandex.ru/product--test/12345678") == "ym:item:12345678"

    good_item = {
        "title": "Аромасвеча подарочная для дома в банке",
        "original_url": "https://market.yandex.ru/product--candle/11122233",
        "affiliate_url": "https://market.yandex.ru/cc/ABC123?clid=777&erid=ERID1",
        "price": 1200,
        "old_price": 2400,
        "discount_pct": 50.0,
        "stock_count": 5,
    }
    ok, reason = await verify_deal_before_publish(good_item, db, cfg, client_factory=_http_factory(200))
    assert ok is True and reason == "ok"

    # 404 ссылка
    ok404, r404 = await verify_deal_before_publish(good_item, db, cfg, client_factory=_http_factory(404))
    assert ok404 is False and r404 == "http_404"

    # Нет в наличии на странице
    ok_oos, r_oos = await verify_deal_before_publish(
        good_item, db, cfg, client_factory=_http_factory(200, "<html>Товар разобран</html>")
    )
    assert ok_oos is False and r_oos == "out_of_stock"

    # Скачок цены > +15%
    jumped = dict(good_item, fresh_price=1500)
    ok_jmp, r_jmp = await verify_deal_before_publish(jumped, db, cfg, check_http=False)
    assert ok_jmp is False and r_jmp.startswith("price_jump")

    # 14-дневный дубль
    pub_iso = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds")
    db.create_post(
        {
            "original_url": good_item["original_url"],
            "normalized_key": "ym:item:11122233",
            "title": good_item["title"],
            "price": "1200",
            "status": "published",
            "published_at": pub_iso,
        }
    )
    ok_dup, r_dup = await verify_deal_before_publish(good_item, db, cfg, check_http=False)
    assert ok_dup is False and r_dup == "duplicate_14d"

    # В deal_quality_skips зафиксированы все 4 отсева
    skips = db.get_quality_skips_stats(hours=24)
    assert skips["total"] == 4


async def test_retry_with_backoff_and_ollama_non_tautology(db) -> None:
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary network glitch")
        return "ok"

    res = await retry_with_backoff(flaky, attempts=3, base_delay=0.0, jitter=0.0, label="test_net", db=db, health_key="parser")
    assert res == "ok" and calls == 2
    health = db.get_pipeline_health()
    assert health["parser"]["status"] == "ok"
    assert health["parser"]["retry_count"] == 1

    # Ollama недоступна -> 2 попытки -> бесшумный fallback БЕЗ тавтологии и БЕЗ URL
    attempts = 0
    def fail_ollama(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("refused")

    cfg = make_config(ollama_url="http://ollama.local:11434")
    hook = await generate_ollama_video_hook(
        cfg,
        items_count=5,
        max_discount=69,
        max_price=1500,
        theme_title="Топ до 1 500 ₽",
        db=db,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(fail_ollama)),
    )
    assert attempts == 2
    yt_title = build_shorts_title(hook)
    assert len(yt_title) <= 95
    assert yt_title.lower().count("наход") <= 1
    assert "http" not in yt_title.lower() and "t.me" not in yt_title.lower()
    assert db.get_pipeline_health()["ollama"]["status"] == "degraded"


async def test_autonomous_watchdog_silent_self_heal_and_cooldown(db) -> None:
    cfg = make_config(admin_telegram_id=999)
    sent: list[str] = []

    class FakeBot:
        async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
            assert chat_id == 999
            sent.append(text)

    bot = FakeBot()

    # 1. Когда есть и пост, и видео за 24ч -> тишина
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db.create_post(
        {
            "original_url": "https://market.yandex.ru/product/1",
            "normalized_key": "ym:item:1",
            "title": "Плед",
            "price": "990",
            "status": "published",
            "published_at": now_iso,
        }
    )
    db.record_video_upload("2026-12-27_slot1", "youtube", "uploaded", external_id="YT1")
    r_ok = await autonomous_watchdog_job(bot, db, cfg)
    assert r_ok["status"] == "ok" and r_ok["alert_sent"] is False
    assert sent == []

    # 2. Если видео = 0 -> пытается self-heal, затем шлёт 1 алерт; повторный вызов уходит в cooldown
    db_zero = db
    with db_zero._connect() as conn:
        conn.execute("DELETE FROM video_uploads")
        conn.commit()
    retried = 0
    async def fake_retry(_db, _cfg, force=True):
        nonlocal retried
        retried += 1
        return []

    r_alert = await autonomous_watchdog_job(bot, db_zero, cfg, retry_fn=fake_retry)
    assert r_alert["status"] == "alert" and r_alert["alert_sent"] is True
    assert retried == 1 and len(sent) == 1

    r_cool = await autonomous_watchdog_job(bot, db_zero, cfg, retry_fn=fake_retry)
    assert r_cool["status"] == "cooldown" and r_cool["alert_sent"] is False
    assert len(sent) == 1
