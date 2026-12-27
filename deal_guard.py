"""Авто-защита качества скидок (pre-publish валидатор), ретраи и тихий 24-часовой Watchdog."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import html
import logging
import random
import re
from typing import Any, Awaitable, Callable

import httpx

from config import Config
from db import Database, utc_now_iso
from monetization import has_partner_marker

logger = logging.getLogger("yanmarket_bot.deal_guard")

_INTERNAL_HOSTS = ("127.0.0.1", "localhost", "marketing_adroi", "host.docker.internal")
_OOS_MARKERS = (
    "нет в наличии",
    "товар разобран",
    "страница не найдена",
    "товар закончился",
    "снят с продажи",
    "больше не продается",
    "больше не продаётся",
)
_ANTIBOT_MARKERS = ("smartcaptcha", "вы не робот", "showcaptcha", "access denied")
_URL_ID_PATTERNS = (
    re.compile(r"/product--[^/?#]+/(\d+)", re.IGNORECASE),
    re.compile(r"/product/(\d+)", re.IGNORECASE),
    re.compile(r"/card/[^/?#]+/(\d+)", re.IGNORECASE),
    re.compile(r"[?&](?:sku|offerid)=([\w-]+)", re.IGNORECASE),
)
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def normalize_title_key(title: str) -> str:
    """Нормализует название для дедупликации (lowercase, только буквы/цифры, без лишних пробелов)."""
    cleaned = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in (title or "").lower())
    return " ".join(cleaned.split())


def normalize_item_key(
    *,
    title: str = "",
    url: str = "",
    sku: str = "",
    normalized_key: str = "",
) -> str:
    """Возвращает канонический ключ товара для 14-дневного дедупа и deal_quality_skips."""
    raw_url = (url or "").strip()
    for pat in _URL_ID_PATTERNS:
        m = pat.search(raw_url)
        if m:
            return f"ym:item:{m.group(1)}"
    clean_sku = (sku or "").strip()
    if clean_sku:
        return f"ym:item:{clean_sku}"
    clean_norm = (normalized_key or "").strip()
    if clean_norm:
        return clean_norm
    title_norm = normalize_title_key(title)
    if title_norm:
        digest = hashlib.sha1(title_norm.encode("utf-8")).hexdigest()[:12]
        return f"title:{digest}"
    return "unknown"


def _parse_pos_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if f > 0 else None
    text = re.sub(r"[^\d.,]", "", str(val).replace("\u00a0", "").replace(" ", ""))
    if not text:
        return None
    try:
        f = float(text.replace(",", "."))
        return f if f > 0 else None
    except ValueError:
        return None


async def retry_with_backoff(
    fn: Callable[[], Awaitable[Any]],
    *,
    attempts: int = 3,
    base_delay: float = 0.8,
    jitter: float = 0.25,
    label: str = "network",
    db: Database | None = None,
    health_key: str = "",
) -> Any:
    """Повторяет асинхронную операцию до attempts раз с экспоненциальным бэкоффом + jitter."""
    last_exc: Exception | None = None
    retries_used = 0
    for attempt in range(1, max(1, attempts) + 1):
        try:
            result = await fn()
            if db is not None and health_key:
                db.record_pipeline_health(health_key, ok=True, retries_delta=retries_used)
            return result
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= attempts:
                break
            retries_used += 1
            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0.0, max(0.0, jitter))
            logger.debug("retry_with_backoff(%s) attempt %s/%s failed: %s; sleep %.2fs", label, attempt, attempts, type(exc).__name__, delay)
            await asyncio.sleep(delay)

    err_msg = f"{label}: {type(last_exc).__name__}: {str(last_exc)[:160]}" if last_exc else label
    if db is not None and health_key:
        db.record_pipeline_health(health_key, ok=False, error_text=err_msg, retries_delta=retries_used)
    assert last_exc is not None
    raise last_exc


def _default_client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=8.0,
        follow_redirects=True,
        headers={"User-Agent": _BROWSER_UA, "Accept-Language": "ru-RU,ru;q=0.9"},
    )


async def verify_deal_before_publish(
    item: dict[str, Any],
    db: Database,
    config: Config,
    *,
    check_http: bool = True,
    check_dedup: bool = True,
    max_price_jump_pct: float = 15.0,
    max_allowed_price: int | None = None,
    require_discount: bool = False,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> tuple[bool, str]:
    """Единый pre-publish валидатор: наличие, актуальная цена, честная скидка, 14-дневный дедуп и живая ссылка."""
    title = str(item.get("title") or "").strip()
    orig_url = str(item.get("original_url") or item.get("url") or "").strip()
    aff_url = str(item.get("affiliate_url") or "").strip()
    item_key = normalize_item_key(
        title=title,
        url=orig_url or aff_url,
        sku=str(item.get("sku") or item.get("product_id") or ""),
        normalized_key=str(item.get("normalized_key") or ""),
    )
    title_norm = normalize_title_key(title)

    def _reject(reason: str) -> tuple[bool, str]:
        db.record_deal_quality_skip(item_key, reason)
        logger.info("Deal quality skip [%s]: %s", item_key, reason)
        return False, reason

    # 1. Наличие
    if item.get("in_stock") is False:
        return _reject("out_of_stock")
    stock_count = item.get("stock_count")
    if stock_count is not None:
        try:
            if int(stock_count) <= 0:
                return _reject("out_of_stock")
        except (TypeError, ValueError):
            pass
    stock_txt = str(item.get("stock_amount") or "").strip().lower()
    if stock_txt and any(m in stock_txt for m in ("нет в наличии", "0 шт", "закончился")):
        return _reject("out_of_stock")

    # 2. Актуальная цена и честная скидка
    price = _parse_pos_float(item.get("price"))
    if price is None or price <= 0:
        return _reject("invalid_price")

    fresh_raw = item.get("fresh_price")
    if fresh_raw is not None and fresh_raw != "":
        fresh_price = _parse_pos_float(fresh_raw)
        if fresh_price is None or fresh_price <= 0:
            return _reject("invalid_price")
        if fresh_price > price * (1.0 + max_price_jump_pct / 100.0):
            return _reject(f"price_jump:{price:.0f}->{fresh_price:.0f}")
        if max_allowed_price is not None and fresh_price > max_allowed_price:
            return _reject("price_over_limit")

    if max_allowed_price is not None and price > max_allowed_price:
        return _reject("price_over_limit")

    old_price = _parse_pos_float(item.get("old_price"))
    raw_disc = item.get("verified_discount_pct")
    if raw_disc is None or raw_disc == "":
        raw_disc = item.get("discount_pct")
    disc_val = _parse_pos_float(raw_disc)
    if old_price is not None and old_price <= price and disc_val is not None and disc_val > 0:
        return _reject("fake_discount")
    if require_discount and (disc_val is None or disc_val <= 0):
        return _reject("fake_discount")

    # 3. 14-дневная дедупликация в Telegram
    if check_dedup:
        dedup_days = int(getattr(config, "post_dedup_days", 14))
        excl = item.get("id")
        excl_int = int(excl) if excl is not None and str(excl).isdigit() else None
        if db.is_deal_published_recently(item_key, title_norm=title_norm, days=dedup_days, exclude_post_id=excl_int):
            return _reject(f"duplicate_{dedup_days}d")

    # 4. Безопасность ссылки и партнёрский маркер
    target_url = aff_url or orig_url
    if not target_url.lower().startswith("https://"):
        return _reject("invalid_url")
    if any(h in target_url.lower() for h in _INTERNAL_HOSTS):
        return _reject("internal_url")
    if aff_url and not has_partner_marker(aff_url):
        return _reject("missing_partner_marker")

    # 5. Асинхронная проверка доступности URL (с защитой от датацентрового anti-bot)
    if check_http:
        factory = client_factory or _default_client_factory
        try:
            async def _fetch() -> httpx.Response:
                async with factory() as client:
                    return await client.get(target_url)

            resp = await retry_with_backoff(_fetch, attempts=2, base_delay=0.5, jitter=0.1, label="url_check")
        except Exception as exc:  # noqa: BLE001
            return _reject(f"url_unreachable:{type(exc).__name__}")

        if resp.status_code in (404, 410) or resp.status_code >= 500:
            return _reject(f"http_{resp.status_code}")

        if resp.status_code in (403, 429):
            logger.debug("verify_deal_before_publish: HTTP %s (anti-bot) for %s — skipping hard reject", resp.status_code, item_key)
        elif resp.status_code == 200:
            body_low = (resp.text or "")[:120000].lower()
            if any(m in body_low for m in _ANTIBOT_MARKERS):
                logger.debug("verify_deal_before_publish: antibot/captcha for %s — skipping hard reject", item_key)
            elif any(m in body_low for m in _OOS_MARKERS):
                return _reject("out_of_stock")

    return True, "ok"


async def autonomous_watchdog_job(
    bot: Any,
    db: Database,
    config: Config,
    *,
    dry_run: bool = False,
    cooldown_hours: int = 24,
    retry_fn: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """Тихий 24-часовой Watchdog: молчит при здоровом потоке, самолечит видео и шлёт не более 1 алерта за 24 ч."""
    posts_24h = db.count_published_since(hours=24)
    videos_24h = db.count_uploaded_videos_since(hours=24)
    skips_24h = db.get_quality_skips_stats(hours=24)
    health = db.get_pipeline_health()

    if posts_24h >= 1 and videos_24h >= 1:
        db.record_pipeline_health("watchdog", ok=True)
        return {
            "status": "ok",
            "alert_sent": False,
            "posts_24h": posts_24h,
            "videos_24h": videos_24h,
            "skips_24h": skips_24h,
            "self_healed": [],
        }

    self_healed: list[str] = []
    if videos_24h == 0 and not dry_run:
        try:
            if retry_fn is None:
                from new_year import retry_failed_video_uploads
                res = await retry_failed_video_uploads(db, config, force=True)
            else:
                res = await retry_fn(db, config, force=True)
            if res:
                self_healed.append(f"video_retry({len(res)})")
                videos_24h = db.count_uploaded_videos_since(hours=24)
        except Exception as exc:  # noqa: BLE001
            self_healed.append(f"video_retry_err:{type(exc).__name__}")

    if posts_24h >= 1 and videos_24h >= 1:
        db.record_pipeline_health("watchdog", ok=True)
        return {
            "status": "self_healed",
            "alert_sent": False,
            "posts_24h": posts_24h,
            "videos_24h": videos_24h,
            "skips_24h": skips_24h,
            "self_healed": self_healed,
        }

    # Проверка 24-часового cooldown
    last_alert_raw = db.get_setting("last_watchdog_alert_at", "").strip()
    if last_alert_raw:
        try:
            last_dt = datetime.fromisoformat(last_alert_raw)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            age_h = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600.0
            if age_h < cooldown_hours:
                return {
                    "status": "cooldown",
                    "alert_sent": False,
                    "posts_24h": posts_24h,
                    "videos_24h": videos_24h,
                    "skips_24h": skips_24h,
                    "self_healed": self_healed,
                }
        except ValueError:
            pass

    err_lines: list[str] = []
    for comp, info in health.items():
        if info.get("last_error"):
            err_lines.append(f"{comp}: {html.escape(str(info['last_error'])[:120])}")

    skip_total = skips_24h.get("total", 0)
    skip_top = ", ".join(f"{k}={v}" for k, v in list((skips_24h.get("by_reason") or {}).items())[:3]) or "нет"
    healed_txt = ", ".join(self_healed) if self_healed else "не требовалось / нет failed в outbox"

    alert_text = (
        "⚠️ <b>Watchdog @lovec_ym (24ч)</b>\n"
        f"• Постов за 24ч: <b>{posts_24h}</b>\n"
        f"• Выгружено видео за 24ч: <b>{videos_24h}</b>\n"
        f"• Отсевы качества (24ч): <b>{skip_total}</b> ({html.escape(skip_top)})\n"
        f"• Self-healing: {html.escape(healed_txt)}\n"
    )
    if err_lines:
        alert_text += "• Последние ошибки:\n  " + "\n  ".join(err_lines[:4])

    alert_sent = False
    if not dry_run and bot is not None:
        try:
            await bot.send_message(
                chat_id=config.admin_telegram_id,
                text=alert_text,
                parse_mode="HTML",
            )
            db.set_setting("last_watchdog_alert_at", utc_now_iso())
            alert_sent = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Watchdog failed to send alert: %s", type(exc).__name__)

    return {
        "status": "alert",
        "alert_sent": alert_sent,
        "posts_24h": posts_24h,
        "videos_24h": videos_24h,
        "skips_24h": skips_24h,
        "self_healed": self_healed,
        "message": alert_text,
    }
