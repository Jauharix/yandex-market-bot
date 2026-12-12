"""Хранилище SQLite для учёта товаров, ссылок, очереди и истории публикаций."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


ALLOWED_POST_FIELDS = frozenset(
    {
        "original_url",
        "normalized_key",
        "user_note",
        "title",
        "price",
        "promise",
        "potential_discount",
        "stock_amount",
        "description",
        "photo_ref",
        "affiliate_url",
        "affiliate_full_url",
        "erid",
        "post_text",
        "video_script_json",
        "status",
        "scheduled_at",
        "published_at",
        "channel_message_id",
        "retry_count",
        "next_attempt_at",
        "blocked_reason",
        "price_check_status",
        "wb_price",
        "ozon_price",
        "verified_discount_pct",
        "rating",
        "reviews_count",
        "promo_code",
        "photo_url",
    }
)

# Миграция уже существующей БД: добавляем только недостающие столбцы,
# никогда не пересоздаём и не удаляем файл/данные
_MIGRATION_COLUMNS = (
    ("user_note", "TEXT DEFAULT ''"),
    ("title", "TEXT DEFAULT ''"),
    ("price", "TEXT DEFAULT ''"),
    ("promise", "TEXT DEFAULT ''"),
    ("potential_discount", "TEXT DEFAULT ''"),
    ("stock_amount", "TEXT DEFAULT ''"),
    ("description", "TEXT DEFAULT ''"),
    ("photo_ref", "TEXT DEFAULT ''"),
    ("affiliate_url", "TEXT DEFAULT ''"),
    ("affiliate_full_url", "TEXT DEFAULT ''"),
    ("erid", "TEXT DEFAULT ''"),
    ("post_text", "TEXT DEFAULT ''"),
    ("video_script_json", "TEXT DEFAULT ''"),
    ("status", "TEXT NOT NULL DEFAULT 'draft'"),
    ("scheduled_at", "TEXT"),
    ("published_at", "TEXT"),
    ("channel_message_id", "INTEGER"),
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("next_attempt_at", "TEXT"),
    ("blocked_reason", "TEXT DEFAULT ''"),
    ("price_check_status", "TEXT DEFAULT ''"),
    ("wb_price", "TEXT DEFAULT ''"),
    ("ozon_price", "TEXT DEFAULT ''"),
    ("verified_discount_pct", "REAL DEFAULT 0"),
    ("rating", "TEXT DEFAULT ''"),
    ("reviews_count", "INTEGER DEFAULT 0"),
    ("promo_code", "TEXT DEFAULT ''"),
    ("photo_url", "TEXT DEFAULT ''"),
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_after_minutes(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


class Database:
    """Минимальная обёртка над sqlite3 без ORM."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_url TEXT NOT NULL,
                    normalized_key TEXT NOT NULL,
                    user_note TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    price TEXT DEFAULT '',
                    promise TEXT DEFAULT '',
                    potential_discount TEXT DEFAULT '',
                    stock_amount TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    photo_ref TEXT DEFAULT '',
                    affiliate_url TEXT DEFAULT '',
                    affiliate_full_url TEXT DEFAULT '',
                    erid TEXT DEFAULT '',
                    post_text TEXT DEFAULT '',
                    video_script_json TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    scheduled_at TEXT,
                    published_at TEXT,
                    channel_message_id INTEGER,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    blocked_reason TEXT DEFAULT '',
                    price_check_status TEXT DEFAULT '',
                    wb_price TEXT DEFAULT '',
                    ozon_price TEXT DEFAULT '',
                    verified_discount_pct REAL DEFAULT 0,
                    rating TEXT DEFAULT '',
                    reviews_count INTEGER DEFAULT 0,
                    promo_code TEXT DEFAULT '',
                    photo_url TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Миграция уже существующей БД (без удаления/пересоздания файла)
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(posts)")}
            for name, ddl in _MIGRATION_COLUMNS:
                if name not in existing:
                    conn.execute(f"ALTER TABLE posts ADD COLUMN {name} {ddl}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_norm_key ON posts(normalized_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_status_sched ON posts(status, scheduled_at)")
            conn.commit()

    def find_duplicates(self, normalized_key: str) -> list[dict[str, Any]]:
        if not normalized_key:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, title, status, created_at, published_at, scheduled_at, affiliate_url
                FROM posts
                WHERE normalized_key = ? AND status != 'cancelled'
                ORDER BY id DESC
                """,
                (normalized_key,),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_post(self, data: dict[str, Any]) -> int:
        now = utc_now_iso()
        filtered = {k: v for k, v in data.items() if k in ALLOWED_POST_FIELDS}
        if "original_url" not in filtered or "normalized_key" not in filtered:
            raise ValueError("original_url и normalized_key обязательны для create_post")

        filtered["created_at"] = now
        filtered["updated_at"] = now

        columns = ", ".join(filtered.keys())
        placeholders = ", ".join(["?"] * len(filtered))
        values = list(filtered.values())

        with self._connect() as conn:
            cur = conn.execute(
                f"INSERT INTO posts ({columns}) VALUES ({placeholders})",
                values,
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_post(self, post_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        return dict(row) if row else None

    def update_post(self, post_id: int, **fields: Any) -> None:
        clean = {k: v for k, v in fields.items() if k in ALLOWED_POST_FIELDS}
        if not clean:
            return
        clean["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{col} = ?" for col in clean)
        values = [*clean.values(), post_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE posts SET {assignments} WHERE id = ?", values)
            conn.commit()

    def get_next_queue_slot(self, interval_minutes: int, tz_name: str = "UTC") -> str:
        """Возвращает ISO UTC время следующего слота отложенной публикации."""
        _ = tz_name  # Хранение в БД всегда в UTC ISO-8601; tz_name оставлен для совместимости сигнатуры
        now_utc = datetime.now(timezone.utc)
        base_dt = now_utc

        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT scheduled_at FROM posts
                WHERE status = 'queued' AND scheduled_at IS NOT NULL
                ORDER BY scheduled_at DESC
                LIMIT 1
                """
            ).fetchone()

        if row and row["scheduled_at"]:
            try:
                latest_dt = datetime.fromisoformat(row["scheduled_at"])
                if latest_dt.tzinfo is None:
                    latest_dt = latest_dt.replace(tzinfo=timezone.utc)
                if latest_dt > base_dt:
                    base_dt = latest_dt
            except ValueError:
                pass

        slot = base_dt + timedelta(minutes=max(1, interval_minutes))
        return slot.astimezone(timezone.utc).isoformat(timespec="seconds")

    def get_due_queued_posts(self, now_utc_iso: str | None = None) -> list[dict[str, Any]]:
        """Посты со сроком публикации и не в ожидании ретрая (next_attempt_at)."""
        cutoff = now_utc_iso or utc_now_iso()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM posts
                WHERE status = 'queued'
                  AND scheduled_at IS NOT NULL AND scheduled_at <= ?
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY scheduled_at ASC, id ASC
                """,
                (cutoff, cutoff),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_queued_posts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, title, price, scheduled_at, affiliate_url,
                       retry_count, next_attempt_at, blocked_reason
                FROM posts
                WHERE status = 'queued'
                ORDER BY scheduled_at ASC, id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_recent_posts(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, title, price, status, created_at, published_at, scheduled_at,
                       affiliate_url, retry_count, next_attempt_at, blocked_reason,
                       price_check_status, verified_discount_pct, wb_price, ozon_price
                FROM posts
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_digest_stats(self, since_utc_iso: str) -> dict[str, Any]:
        """Сводка для ежедневного дайджеста (Y3)."""
        from monetization import has_partner_marker

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT status, affiliate_url, original_url FROM posts
                WHERE created_at >= ? OR updated_at >= ?
                """,
                (since_utc_iso, since_utc_iso),
            ).fetchall()
        records = [dict(r) for r in rows]
        return {
            "total": len(records),
            "published": sum(1 for r in records if r["status"] == "published"),
            "with_affiliate": sum(
                1
                for r in records
                if r["affiliate_url"]
                and r["affiliate_url"] != r["original_url"]
                and has_partner_marker(r["affiliate_url"])
            ),
            "blocked_no_affiliate": sum(
                1 for r in records if r["status"] == "blocked_no_affiliate"
            ),
            "queued": sum(1 for r in records if r["status"] == "queued"),
            "failed": sum(1 for r in records if r["status"] == "failed"),
            "affiliate_urls": [
                r["affiliate_url"]
                for r in records
                if r["status"] == "published" and r["affiliate_url"]
            ],
        }
