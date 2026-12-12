"""Миграции БД, дедупликация, выборка очереди с ретраями, статистика дайджеста."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import Database, utc_after_minutes, utc_now_iso
from monetization import BLOCKED_STATUS
from tests.conftest import MARKET_URL, PARTNER_URL


def _create_post(db: Database, **fields) -> int:
    payload = {"original_url": MARKET_URL, "normalized_key": "ym:item:123456"}
    payload.update(fields)
    return db.create_post(payload)


def _past(minutes: int = 5) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _future(minutes: int = 30) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def test_migration_adds_columns_without_data_loss(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_url TEXT NOT NULL,
            normalized_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        "INSERT INTO posts (original_url, normalized_key, status, created_at, updated_at) VALUES (?,?,?,?,?)",
        (MARKET_URL, "ym:item:123456", "draft", utc_now_iso(), utc_now_iso()),
    )
    conn.commit()
    conn.close()

    db = Database(str(path))
    db.init_db()
    conn = sqlite3.connect(path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(posts)")}
    conn.close()
    assert {"retry_count", "next_attempt_at", "blocked_reason"} <= columns
    assert len(db.list_recent_posts()) == 1
    assert db.get_post(1)["original_url"] == MARKET_URL
    # Повторная инициализация идемпотентна
    db.init_db()


def test_due_queued_posts_respect_next_attempt_at(db: Database) -> None:
    ready = _create_post(db, status="queued", scheduled_at=_past(), affiliate_url=PARTNER_URL)
    waiting = _create_post(db, status="queued", scheduled_at=_past(), next_attempt_at=_future(), affiliate_url=PARTNER_URL)
    retry_ready = _create_post(db, status="queued", scheduled_at=_past(), next_attempt_at=_past(1), retry_count=1)
    _create_post(db, status="queued", scheduled_at=_future())
    _create_post(db, status="published", scheduled_at=_past())

    due = [p["id"] for p in db.get_due_queued_posts(utc_now_iso())]
    assert ready in due and retry_ready in due
    assert waiting not in due
    assert len(due) == 2


def test_find_duplicates_and_cancelled(db: Database) -> None:
    first = _create_post(db, status="published")
    second = _create_post(db, status="queued")
    _create_post(db, status="cancelled")
    _create_post(db, normalized_key="ym:item:999", status="draft")

    keys = [p["id"] for p in db.find_duplicates("ym:item:123456")]
    assert set(keys) == {first, second}
    assert db.find_duplicates("") == []


def test_update_post_fields_and_retry_counter(db: Database) -> None:
    post_id = _create_post(db, status="queued", scheduled_at=_past())
    db.update_post(post_id, retry_count=2, next_attempt_at=_future(), blocked_reason="ошибка канала")
    post = db.get_post(post_id)
    assert post["retry_count"] == 2
    assert post["next_attempt_at"]
    assert post["blocked_reason"] == "ошибка канала"
    assert db.get_post(99999) is None


def test_digest_stats(db: Database) -> None:
    _create_post(db, status="published", affiliate_url=PARTNER_URL)
    _create_post(db, status=BLOCKED_STATUS, affiliate_url=MARKET_URL)
    _create_post(db, status="queued", affiliate_url=PARTNER_URL)
    _create_post(db, status="failed")
    stats = db.get_digest_stats("2000-01-01T00:00:00+00:00")
    assert stats["total"] == 4
    assert stats["published"] == 1
    assert stats["with_affiliate"] == 2
    assert stats["blocked_no_affiliate"] == 1
    assert stats["queued"] == 1
    assert stats["failed"] == 1
    assert stats["affiliate_urls"] == [PARTNER_URL]


def test_next_queue_slot_is_in_future(db: Database) -> None:
    slot = db.get_next_queue_slot(180, "Europe/Moscow")
    assert datetime.fromisoformat(slot) > datetime.now(timezone.utc)
    _create_post(db, status="queued", scheduled_at=_future(60))
    later = db.get_next_queue_slot(180, "Europe/Moscow")
    assert datetime.fromisoformat(later) > datetime.fromisoformat(slot)


def test_utc_helpers() -> None:
    assert utc_now_iso().endswith("+00:00")
    assert datetime.fromisoformat(utc_after_minutes(5)) > datetime.now(timezone.utc)
