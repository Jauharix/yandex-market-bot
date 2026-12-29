"""Формат выгод и необязательная атрибуция переходов по партнёрским ссылкам."""

from __future__ import annotations

import html
import logging
import re
from secrets import token_urlsafe
from urllib.parse import urlencode, urlsplit

from aiohttp import web

from market_research import PRICE_CHECK_VERIFIED
from monetization import has_partner_marker, is_yandex_market_url
from llm import strip_html_tags
from postcard import _format_rub, _parse_int_price

logger = logging.getLogger(__name__)


def market_saving(post: dict) -> str:
    if post.get("price_check_status") != PRICE_CHECK_VERIFIED:
        return ""
    price = _parse_int_price(post.get("price"))
    competing = [
        p for key in ("wb_price", "ozon_price")
        if (p := _parse_int_price(post.get(key))) is not None
    ]
    if not price or not competing or min(competing) <= price:
        return ""
    reference = min(competing)
    percent = (reference - price) * 100 / reference
    percent_text = f"{percent:.1f}".removesuffix(".0").replace(".", ",")
    return f"Дешевле рынка на {_format_rub(reference - price)} / −{percent_text}%"


def tracked_url(db, config, post: dict, destination: str, format_name: str) -> str:
    target = str(post.get("affiliate_url") or "").strip()
    base = config.deal_click_base_url.rstrip("/")
    try:
        parsed = urlsplit(base)
        enabled = (
            parsed.scheme == "https" and parsed.hostname and not parsed.username
            and not parsed.query and not parsed.fragment
            and urlsplit(target).scheme == "https"
            and is_yandex_market_url(target) and has_partner_marker(target)
        )
        token = db.prepare_deal_metrics(
            int(post["id"]), destination, format_name,
            token_urlsafe(18) if enabled else None, target if enabled else None,
        )
        if enabled and token:
            erid = str(post.get("erid") or "").strip()
            query = "?" + urlencode({"erid": erid}) if erid else ""
            return f"{base}/deal/{token}{query}"
    except Exception:
        logger.warning("Не удалось подготовить метрики поста #%s", post["id"], exc_info=True)
    return target


def telegram_post_text(db, config, post: dict) -> str:
    text = post["post_text"]
    saving = market_saving(post)
    tagged = f"<b>{saving}</b>\n{text}"
    limit = 1024 if post.get("photo_ref") else 4096
    has_header = bool(saving and len(strip_html_tags(tagged)) <= limit)
    if has_header:
        text = tagged
    old_url = str(post.get("affiliate_url") or "")
    escaped_url = html.escape(old_url, quote=True)
    new_url = tracked_url(db, config, post, "telegram", "market_saving" if has_header else "standard")
    if new_url and new_url != old_url:
        text = re.sub(
            r'(<a\s+href=")' + re.escape(escaped_url) + r'(")',
            lambda match: match[1] + html.escape(new_url, quote=True) + match[2],
            text,
        )
    return text


def mark_published(db, post: dict, destination: str) -> None:
    try:
        db.mark_deal_published(int(post["id"]), destination)
    except Exception:
        logger.warning("Не удалось отметить формат поста #%s", post["id"], exc_info=True)


def click_app(db) -> web.Application:
    async def redirect(request: web.Request) -> web.Response:
        target = db.record_deal_click(request.match_info["token"])
        if not target:
            raise web.HTTPNotFound()
        return web.Response(status=302, headers={"Location": target, "Cache-Control": "no-store"})

    app = web.Application()
    app.router.add_get("/deal/{token:[A-Za-z0-9_-]{24}}", redirect, allow_head=False)
    return app


async def start_click_server(db, config) -> web.AppRunner | None:
    if not config.deal_click_base_url:
        return None
    runner = web.AppRunner(click_app(db), access_log=None)
    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", config.deal_click_port).start()
    except OSError:
        await runner.cleanup()
        logger.exception("Сервер переходов недоступен — используем партнёрские ссылки напрямую")
        return None
    return runner
