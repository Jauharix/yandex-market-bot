"""Хранилище SQLite для учёта товаров, ссылок, очереди и истории публикаций."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo


ALLOWED_POST_FIELDS = frozenset(
    {
        "original_url",
        "normalized_key",
        "user_note",
        "title",
        "price",
        "promise",
        "reward_rub",
        "reward_pct",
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
    ("reward_rub", "REAL DEFAULT 0"),
    ("reward_pct", "REAL DEFAULT 0"),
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


def _norm_video_platform(platform: str) -> str:
    low = (platform or "").strip().lower()
    if low in ("vk", "vk_clips", "vkclips"):
        return "vk"
    return low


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
                    reward_rub REAL DEFAULT 0,
                    reward_pct REAL DEFAULT 0,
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_products (
                    normalized_key TEXT PRIMARY KEY,
                    product_id TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    last_seen_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS video_uploads (
                    date_key TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    status TEXT NOT NULL,
                    external_id TEXT DEFAULT '',
                    external_url TEXT DEFAULT '',
                    error_text TEXT DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    file_path TEXT DEFAULT '',
                    next_retry_at TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (date_key, platform)
                )
                """
            )
            vu_cols = {row["name"] for row in conn.execute("PRAGMA table_info(video_uploads)")}
            for col_name, col_ddl in (
                ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                ("file_path", "TEXT DEFAULT ''"),
                ("next_retry_at", "TEXT DEFAULT ''"),
                ("title", "TEXT DEFAULT ''"),
            ):
                if col_name not in vu_cols:
                    conn.execute(f"ALTER TABLE video_uploads ADD COLUMN {col_name} {col_ddl}")
            # Нормализуем legacy platform='vk_clips' -> 'vk' без конфликта ключей
            legacy_vk = conn.execute(
                "SELECT date_key FROM video_uploads WHERE platform = 'vk_clips'"
            ).fetchall()
            for row in legacy_vk:
                dk = row["date_key"]
                exists_vk = conn.execute(
                    "SELECT 1 FROM video_uploads WHERE date_key = ? AND platform = 'vk'",
                    (dk,),
                ).fetchone()
                if not exists_vk:
                    conn.execute(
                        "UPDATE video_uploads SET platform = 'vk' WHERE date_key = ? AND platform = 'vk_clips'",
                        (dk,),
                    )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS organic_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    invite_link_name TEXT DEFAULT '',
                    user_id_hash TEXT NOT NULL,
                    update_id INTEGER,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_organic_events_update_id
                ON organic_events(update_id) WHERE update_id IS NOT NULL
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_organic_events_user_src ON organic_events(user_id_hash, event_type, id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS video_slot_items (
                    date_key TEXT NOT NULL,
                    slot_key TEXT NOT NULL,
                    post_id INTEGER NOT NULL,
                    normalized_key TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (date_key, slot_key, post_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_video_slot_items_created ON video_slot_items(created_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS deal_quality_skips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date_key TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_deal_quality_skips_created ON deal_quality_skips(created_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pipeline_health (
                    component TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    last_ok_at TEXT DEFAULT '',
                    last_error_at TEXT DEFAULT '',
                    last_error TEXT DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS vk_group_posts (
                    post_id INTEGER NOT NULL,
                    group_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'sending',
                    vk_post_id INTEGER,
                    PRIMARY KEY (post_id, group_id),
                    UNIQUE (group_id, vk_post_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS deal_post_metrics (
                    post_id INTEGER NOT NULL,
                    destination TEXT NOT NULL,
                    format TEXT NOT NULL,
                    token TEXT UNIQUE,
                    target_url TEXT,
                    clicks INTEGER NOT NULL DEFAULT 0,
                    published_at TEXT,
                    PRIMARY KEY (post_id, destination)
                )
            """)
            conn.commit()

    def claim_vk_group_post(self, post_id: int, group_id: int) -> bool:
        with self._connect() as conn, conn:
            return conn.execute(
                "INSERT OR IGNORE INTO vk_group_posts (post_id, group_id) VALUES (?, ?)",
                (post_id, group_id),
            ).rowcount == 1

    def finish_vk_group_post(
        self, post_id: int, group_id: int, status: str, vk_post_id: int | None = None,
    ) -> None:
        with self._connect() as conn, conn:
            conn.execute(
                """UPDATE vk_group_posts SET status = ?, vk_post_id = ?
                   WHERE post_id = ? AND group_id = ? AND status = 'sending'""",
                (status, vk_post_id, post_id, group_id),
            )

    def prepare_deal_metrics(
        self, post_id: int, destination: str, format_name: str,
        token: str | None, target_url: str | None,
    ) -> str | None:
        with self._connect() as conn, conn:
            row = conn.execute(
                """INSERT INTO deal_post_metrics (post_id, destination, format, token, target_url)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (post_id, destination) DO UPDATE SET
                     format = excluded.format, token = COALESCE(deal_post_metrics.token, excluded.token),
                     target_url = excluded.target_url
                   RETURNING token""",
                (post_id, destination, format_name, token, target_url),
            ).fetchone()
            return row["token"]

    def mark_deal_published(self, post_id: int, destination: str) -> None:
        with self._connect() as conn, conn:
            conn.execute(
                """UPDATE deal_post_metrics SET published_at = COALESCE(published_at, ?)
                   WHERE post_id = ? AND destination = ?""",
                (utc_now_iso(), post_id, destination),
            )

    def record_deal_click(self, token: str) -> str | None:
        with self._connect() as conn, conn:
            row = conn.execute(
                """UPDATE deal_post_metrics SET
                       clicks = clicks + CASE WHEN published_at IS NULL THEN 0 ELSE 1 END
                   WHERE token = ? AND target_url IS NOT NULL
                   RETURNING target_url""",
                (token,),
            ).fetchone()
            return row["target_url"] if row else None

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

    def get_last_published_post(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, title, price, reward_rub, reward_pct, published_at
                FROM posts
                WHERE status = 'published'
                ORDER BY COALESCE(published_at, created_at) DESC, id DESC
                LIMIT 1
                """
            ).fetchone()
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

    # --- Дедупликация товаров (seen_products) и настройки (settings) ---

    def is_product_seen(self, normalized_key: str, *, days: int = 7) -> bool:
        """True, если товар уже проверялся или постился за последние `days` дней."""
        key = (normalized_key or "").strip()
        if not key:
            return False
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).isoformat(timespec="seconds")
        with self._connect() as conn:
            seen_row = conn.execute(
                "SELECT last_seen_at FROM seen_products WHERE normalized_key = ?",
                (key,),
            ).fetchone()
            if seen_row and str(seen_row["last_seen_at"] or "") >= cutoff:
                return True
            post_row = conn.execute(
                """
                SELECT created_at FROM posts
                WHERE normalized_key = ? AND status != 'cancelled' AND created_at >= ?
                LIMIT 1
                """,
                (key, cutoff),
            ).fetchone()
            return post_row is not None

    def mark_product_seen(
        self,
        normalized_key: str,
        *,
        product_id: str = "",
        title: str = "",
        seen_at_iso: str | None = None,
    ) -> None:
        key = (normalized_key or "").strip()
        if not key:
            return
        ts = seen_at_iso or utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO seen_products (normalized_key, product_id, title, last_seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(normalized_key) DO UPDATE SET
                    product_id = COALESCE(NULLIF(excluded.product_id, ''), seen_products.product_id),
                    title = COALESCE(NULLIF(excluded.title, ''), seen_products.title),
                    last_seen_at = excluded.last_seen_at
                """,
                (key, product_id, title, ts),
            )
            conn.commit()

    def count_seen_products(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM seen_products").fetchone()
        return int(row["cnt"]) if row else 0

    def count_published_today(self, tz_name: str = "Europe/Moscow") -> int:
        """Считает количество постов, опубликованных с начала текущих суток в `tz_name`."""
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
        now_local = datetime.now(tz)
        start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        start_utc_iso = start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM posts
                WHERE status = 'published' AND published_at IS NOT NULL AND published_at >= ?
                """,
                (start_utc_iso,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def list_published_today_posts(
        self,
        tz_name: str = "Europe/Moscow",
        *,
        user_note_prefix: str = "",
        now_local: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает опубликованные за текущие сутки в `tz_name` посты (опционально с префиксом user_note)."""
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
        current_local = now_local or datetime.now(tz)
        if current_local.tzinfo is None:
            current_local = current_local.replace(tzinfo=tz)
        start_local = current_local.replace(hour=0, minute=0, second=0, microsecond=0)
        start_utc_iso = start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            if user_note_prefix:
                rows = conn.execute(
                    """
                    SELECT * FROM posts
                    WHERE status = 'published'
                      AND published_at IS NOT NULL
                      AND published_at >= ?
                      AND user_note LIKE ?
                    ORDER BY published_at ASC, id ASC
                    """,
                    (start_utc_iso, f"{user_note_prefix}%"),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM posts
                    WHERE status = 'published'
                      AND published_at IS NOT NULL
                      AND published_at >= ?
                    ORDER BY published_at ASC, id ASC
                    """,
                    (start_utc_iso,),
                ).fetchall()
        return [dict(r) for r in rows]

    def has_ny_video_sent(self, date_str: str) -> bool:
        """Проверяет, отправлялся ли уже ежедневный новогодний ролик за дату YYYY-MM-DD."""
        return bool(self.get_setting(f"ny_video_sent:{date_str}"))

    def mark_ny_video_sent(self, date_str: str) -> None:
        """Фиксирует в БД факт отправки ежедневного новогоднего ролика за дату YYYY-MM-DD."""
        self.set_setting(f"ny_video_sent:{date_str}", utc_now_iso())

    def get_video_upload(self, date_key: str, platform: str) -> dict[str, Any] | None:
        """Возвращает запись о кросспостинге ролика за дату на площадку (youtube / vk)."""
        norm = _norm_video_platform(platform)
        candidates = (norm, "vk_clips") if norm == "vk" else (norm,)
        with self._connect() as conn:
            for plat in candidates:
                row = conn.execute(
                    """
                    SELECT date_key, platform, status, external_id, external_url,
                           error_text, attempts, file_path, next_retry_at, title, updated_at
                    FROM video_uploads
                    WHERE date_key = ? AND platform = ?
                    """,
                    (date_key, plat),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    def has_video_uploaded(self, date_key: str, platform: str) -> bool:
        """Возвращает True, если ролик за date_key уже успешно загружен на platform."""
        rec = self.get_video_upload(date_key, platform)
        return bool(rec and rec.get("status") == "uploaded")

    def record_video_upload(
        self,
        date_key: str,
        platform: str,
        status: str,
        *,
        external_id: str = "",
        external_url: str = "",
        error_text: str = "",
        attempts: int | None = None,
        file_path: str = "",
        next_retry_at: str = "",
        title: str = "",
    ) -> None:
        """Сохраняет результат загрузки ежедневного MP4 в таблицу video_uploads."""
        now = utc_now_iso()
        norm = _norm_video_platform(platform)
        existing = self.get_video_upload(date_key, norm)
        prev_attempts = int((existing or {}).get("attempts") or 0)
        if attempts is not None:
            resolved_attempts = int(attempts)
        elif status == "failed":
            resolved_attempts = prev_attempts + 1
        elif status == "uploaded":
            resolved_attempts = max(prev_attempts, 1)
        else:
            resolved_attempts = prev_attempts
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO video_uploads (
                    date_key, platform, status, external_id, external_url,
                    error_text, attempts, file_path, next_retry_at, title, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date_key, platform) DO UPDATE SET
                    status = excluded.status,
                    external_id = COALESCE(NULLIF(excluded.external_id, ''), video_uploads.external_id),
                    external_url = COALESCE(NULLIF(excluded.external_url, ''), video_uploads.external_url),
                    error_text = excluded.error_text,
                    attempts = excluded.attempts,
                    file_path = COALESCE(NULLIF(excluded.file_path, ''), video_uploads.file_path),
                    next_retry_at = excluded.next_retry_at,
                    title = COALESCE(NULLIF(excluded.title, ''), video_uploads.title),
                    updated_at = excluded.updated_at
                """,
                (
                    date_key,
                    norm,
                    status,
                    external_id,
                    external_url,
                    error_text,
                    resolved_attempts,
                    file_path,
                    next_retry_at,
                    title,
                    now,
                ),
            )
            conn.commit()

    def list_recent_video_uploads(self, limit: int = 10) -> list[dict[str, Any]]:
        """Возвращает последние записи таблицы video_uploads."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT date_key, platform, status, external_id, external_url,
                       error_text, attempts, file_path, next_retry_at, title, updated_at
                FROM video_uploads
                ORDER BY date_key DESC, updated_at DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_retryable_video_uploads(
        self,
        *,
        max_attempts: int = 3,
        now_utc_iso: str | None = None,
        ignore_backoff: bool = False,
    ) -> list[dict[str, Any]]:
        """Возвращает упавшие загрузки из video_uploads, готовые к ретраю из outbox."""
        cutoff = now_utc_iso or utc_now_iso()
        with self._connect() as conn:
            if ignore_backoff:
                rows = conn.execute(
                    """
                    SELECT date_key, platform, status, external_id, external_url,
                           error_text, attempts, file_path, next_retry_at, title, updated_at
                    FROM video_uploads
                    WHERE status = 'failed'
                      AND attempts < ?
                      AND file_path != ''
                    ORDER BY date_key ASC, platform ASC
                    """,
                    (max_attempts,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT date_key, platform, status, external_id, external_url,
                           error_text, attempts, file_path, next_retry_at, title, updated_at
                    FROM video_uploads
                    WHERE status = 'failed'
                      AND attempts < ?
                      AND file_path != ''
                      AND (next_retry_at = '' OR next_retry_at <= ?)
                    ORDER BY date_key ASC, platform ASC
                    """,
                    (max_attempts, cutoff),
                ).fetchall()
        return [dict(r) for r in rows]

    def count_uploaded_videos_by_platform(self) -> dict[str, int]:
        """Считает количество успешно загруженных роликов по площадкам."""
        counts: dict[str, int] = {"youtube": 0, "vk": 0}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT platform, COUNT(*) AS cnt FROM video_uploads WHERE status = 'uploaded' GROUP BY platform"
            ).fetchall()
        for row in rows:
            norm = _norm_video_platform(str(row["platform"]))
            counts[norm] = counts.get(norm, 0) + int(row["cnt"])
        return counts

    def count_youtube_uploads_for_date(self, date_prefix: str) -> int:
        """Считает число успешных YouTube-загрузок за день YYYY-MM-DD (для лимита квоты)."""
        prefix = (date_prefix or "").strip()[:10]
        if not prefix:
            return 0
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM video_uploads
                WHERE platform = 'youtube' AND status = 'uploaded' AND date_key LIKE ?
                """,
                (f"{prefix}%",),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def list_recent_published_posts_for_video(
        self,
        *,
        hours: int = 96,
        limit: int = 50,
        now_utc_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает опубликованные посты с фото и ценой за последние hours (или последние limit)."""
        ref_dt = datetime.fromisoformat(now_utc_iso) if now_utc_iso else datetime.now(timezone.utc)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        cutoff = (ref_dt - timedelta(hours=max(1, hours))).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM posts
                WHERE status = 'published'
                  AND published_at IS NOT NULL
                  AND published_at >= ?
                  AND (TRIM(COALESCE(photo_ref, '')) != '' OR TRIM(COALESCE(photo_url, '')) != '')
                  AND TRIM(COALESCE(price, '')) != ''
                ORDER BY published_at DESC, id DESC
                LIMIT ?
                """,
                (cutoff, max(1, limit)),
            ).fetchall()
            if len(rows) < 5:
                rows = conn.execute(
                    """
                    SELECT * FROM posts
                    WHERE status = 'published'
                      AND (TRIM(COALESCE(photo_ref, '')) != '' OR TRIM(COALESCE(photo_url, '')) != '')
                      AND TRIM(COALESCE(price, '')) != ''
                    ORDER BY COALESCE(published_at, created_at) DESC, id DESC
                    LIMIT ?
                    """,
                    (max(1, limit),),
                ).fetchall()
        return [dict(r) for r in rows]

    def record_video_slot_items(
        self,
        date_key: str,
        slot_key: str,
        items: list[dict[str, Any]],
        *,
        created_at: str | None = None,
    ) -> None:
        """Фиксирует товары, использованные в видео-слоте, для 48-часовой дедупликации."""
        ts = created_at or utc_now_iso()
        with self._connect() as conn:
            for item in items:
                pid = int(item.get("id") or 0)
                if pid <= 0:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO video_slot_items (date_key, slot_key, post_id, normalized_key, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (date_key, slot_key, pid, str(item.get("normalized_key") or ""), ts),
                )
            conn.commit()

    def get_recently_used_video_post_ids(
        self,
        *,
        hours: int = 48,
        now_utc_iso: str | None = None,
    ) -> set[int]:
        """Возвращает ID постов, уже попавших в видео за последние hours часов."""
        ref_dt = datetime.fromisoformat(now_utc_iso) if now_utc_iso else datetime.now(timezone.utc)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        cutoff = (ref_dt - timedelta(hours=max(1, hours))).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT post_id FROM video_slot_items WHERE created_at >= ?",
                (cutoff,),
            ).fetchall()
        return {int(row["post_id"]) for row in rows}

    def record_deal_quality_skip(
        self,
        item_key: str,
        reason: str,
        *,
        created_at: str | None = None,
    ) -> None:
        """Логирует отсев кандидата pre-publish валидатором в deal_quality_skips."""
        ts = created_at or utc_now_iso()
        date_key = ts[:10]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO deal_quality_skips (date_key, item_key, reason, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (date_key, (item_key or "")[:120], (reason or "")[:200], ts),
            )
            conn.commit()

    def get_quality_skips_stats(
        self,
        *,
        hours: int = 24,
        now_utc_iso: str | None = None,
    ) -> dict[str, Any]:
        """Возвращает статистику отсевов фильтра качества за последние hours часов."""
        ref_dt = datetime.fromisoformat(now_utc_iso) if now_utc_iso else datetime.now(timezone.utc)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        cutoff = (ref_dt - timedelta(hours=max(1, hours))).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT reason, COUNT(*) AS cnt
                FROM deal_quality_skips
                WHERE created_at >= ?
                GROUP BY reason
                ORDER BY cnt DESC
                """,
                (cutoff,),
            ).fetchall()
        by_reason = {str(r["reason"]): int(r["cnt"]) for r in rows}
        return {"total": sum(by_reason.values()), "by_reason": by_reason}

    def record_pipeline_health(
        self,
        component: str,
        *,
        ok: bool,
        error_text: str = "",
        retries_delta: int = 0,
    ) -> None:
        """Обновляет состояние компонента конвейера в pipeline_health."""
        now = utc_now_iso()
        clean_err = (error_text or "")[:240]
        with self._connect() as conn:
            prev = conn.execute(
                "SELECT last_ok_at, last_error_at, last_error, retry_count FROM pipeline_health WHERE component = ?",
                (component,),
            ).fetchone()
            last_ok = now if ok else (str(prev["last_ok_at"]) if prev else "")
            last_err_at = (str(prev["last_error_at"]) if prev else "") if ok else now
            last_err = (str(prev["last_error"]) if prev else "") if ok else clean_err
            retries = (int(prev["retry_count"]) if prev else 0) + max(0, int(retries_delta))
            conn.execute(
                """
                INSERT INTO pipeline_health (component, status, last_ok_at, last_error_at, last_error, retry_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(component) DO UPDATE SET
                    status = excluded.status,
                    last_ok_at = excluded.last_ok_at,
                    last_error_at = excluded.last_error_at,
                    last_error = excluded.last_error,
                    retry_count = excluded.retry_count,
                    updated_at = excluded.updated_at
                """,
                (component, "ok" if ok else "degraded", last_ok, last_err_at, last_err, retries, now),
            )
            conn.commit()

    def get_pipeline_health(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM pipeline_health ORDER BY component ASC").fetchall()
        return {str(r["component"]): dict(r) for r in rows}

    def count_published_since(
        self,
        *,
        hours: int = 24,
        now_utc_iso: str | None = None,
    ) -> int:
        ref_dt = datetime.fromisoformat(now_utc_iso) if now_utc_iso else datetime.now(timezone.utc)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        cutoff = (ref_dt - timedelta(hours=max(1, hours))).isoformat(timespec="seconds")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM posts
                WHERE status = 'published' AND published_at IS NOT NULL AND published_at >= ?
                """,
                (cutoff,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def count_uploaded_videos_since(
        self,
        *,
        hours: int = 24,
        now_utc_iso: str | None = None,
    ) -> int:
        ref_dt = datetime.fromisoformat(now_utc_iso) if now_utc_iso else datetime.now(timezone.utc)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        cutoff = (ref_dt - timedelta(hours=max(1, hours))).isoformat(timespec="seconds")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM video_uploads
                WHERE status = 'uploaded' AND updated_at >= ?
                """,
                (cutoff,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def is_deal_published_recently(
        self,
        item_key: str,
        *,
        title_norm: str = "",
        days: int = 14,
        exclude_post_id: int | None = None,
        now_utc_iso: str | None = None,
    ) -> bool:
        """Проверяет публикацию товара в Telegram за последние days дней по key, ID в URL или заголовку."""
        ref_dt = datetime.fromisoformat(now_utc_iso) if now_utc_iso else datetime.now(timezone.utc)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        cutoff = (ref_dt - timedelta(days=max(1, days))).isoformat(timespec="seconds")
        key = (item_key or "").strip()
        pid_digits = key.rsplit(":", 1)[-1] if key.startswith("ym:") else ""

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, normalized_key, original_url, title
                FROM posts
                WHERE status = 'published'
                  AND COALESCE(published_at, created_at) >= ?
                """,
                (cutoff,),
            ).fetchall()

        for row in rows:
            if exclude_post_id is not None and int(row["id"]) == int(exclude_post_id):
                continue
            r_key = str(row["normalized_key"] or "").strip()
            r_url = str(row["original_url"] or "")
            r_title = "".join(ch for ch in str(row["title"] or "").lower() if ch.isalnum() or ch.isspace())
            r_title = " ".join(r_title.split())
            if key and r_key and r_key == key:
                return True
            if pid_digits and len(pid_digits) >= 5 and f"/{pid_digits}" in r_url:
                return True
            if title_norm and len(title_norm) >= 12 and r_title == title_norm:
                return True
        return False

    def record_organic_event(
        self,
        event_type: str,
        source: str,
        invite_link_name: str,
        user_id_hash: str,
        *,
        update_id: int | None = None,
        created_at: str | None = None,
    ) -> bool:
        """Записывает событие join/leave в organic_events; возвращает False при дубле update_id."""
        ts = created_at or utc_now_iso()
        with self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO organic_events (event_type, source, invite_link_name, user_id_hash, update_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (event_type, source, invite_link_name, user_id_hash, update_id, ts),
                )
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def get_last_organic_join_source(self, user_id_hash: str) -> str | None:
        """Возвращает источник последнего вступления пользователя по user_id_hash."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT source FROM organic_events
                WHERE user_id_hash = ? AND event_type = 'join'
                ORDER BY id DESC
                LIMIT 1
                """,
                (user_id_hash,),
            ).fetchone()
        return str(row["source"]) if row else None

    def get_organic_stats(self) -> dict[str, Any]:
        """Агрегирует вступления/выходы/чистый прирост по источникам."""
        by_source: dict[str, dict[str, int]] = {
            "youtube": {"joins": 0, "leaves": 0, "net": 0},
            "vk": {"joins": 0, "leaves": 0, "net": 0},
            "other": {"joins": 0, "leaves": 0, "net": 0},
        }
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source, event_type, COUNT(*) AS cnt FROM organic_events GROUP BY source, event_type"
            ).fetchall()
        for row in rows:
            src = str(row["source"] or "other")
            ev = str(row["event_type"] or "")
            cnt = int(row["cnt"] or 0)
            bucket = by_source.setdefault(src, {"joins": 0, "leaves": 0, "net": 0})
            if ev == "join":
                bucket["joins"] += cnt
            elif ev == "leave":
                bucket["leaves"] += cnt
        total_joins = 0
        total_leaves = 0
        for bucket in by_source.values():
            bucket["net"] = bucket["joins"] - bucket["leaves"]
            total_joins += bucket["joins"]
            total_leaves += bucket["leaves"]
        return {
            "sources": by_source,
            "total_joins": total_joins,
            "total_leaves": total_leaves,
            "total_net": total_joins - total_leaves,
        }

    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return str(row["value"])

    def set_setting(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            conn.commit()
