"""Жёсткая защита комиссии: ни один пост без сгенерированной партнёрской ссылки
не уходит в канал (Y2 в MONETIZATION_AND_MVP_PLAN.md)."""

from __future__ import annotations

import html
import logging
from typing import Any
from urllib.parse import parse_qs, urlparse

from config import Config
from llm import build_ad_label

logger = logging.getLogger("yanmarket_bot.monetization")

BLOCKED_STATUS = "blocked_no_affiliate"

# Маркеры партнёрской ссылки в query
PARTNER_QUERY_KEYS = frozenset(
    {
        "erid", "clid", "vid", "place_id", "partner", "partner_id",
        "affiliate", "affiliate_id", "subid", "sub_id", "cpa",
        "ref", "referrer", "utm_source", "utm_medium", "utm_campaign",
        "utm_content", "utm_term",
    }
)
# Короткие партнёрские домены / пути /cc/ уже сами по себе означают партнёрскую ссылку
SHORT_PARTNER_HOSTS = frozenset({"ya.cc", "yandex.cc"})
YANDEX_HOST_SUFFIXES = (
    "yandex.ru", "yandex.com", "yandex.kz", "yandex.by", "yandex.net", "ya.cc",
)


def _host(url: str) -> str:
    try:
        return (urlparse((url or "").strip()).hostname or "").lower()
    except Exception:
        return ""


def is_yandex_market_url(url: str) -> bool:
    host = _host(url)
    if not host:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in YANDEX_HOST_SUFFIXES)


def has_partner_marker(url: str) -> bool:
    """Проверяет, что ссылка реально партнёрская, а не «голая» карточка товара."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
        keys = {k.lower() for k in parse_qs(parsed.query)}
    except Exception:
        return False
    if keys & PARTNER_QUERY_KEYS:
        return True
    host = _host(raw)
    path = (parsed.path or "").lower().rstrip("/")
    if host in SHORT_PARTNER_HOSTS:
        return True
    return is_yandex_market_url(raw) and (path.startswith("/cc/") or path == "/cc")


def link_in_text(text: str, url: str) -> bool:
    """Ссылка должна реально присутствовать в тексте поста (в т.ч. в HTML-escaped виде)."""
    if not url:
        return False
    body = text or ""
    variants = {url, html.escape(url, quote=True), html.escape(url), html.unescape(url)}
    return any(variant and variant in body for variant in variants)


def ad_label_in_text(text: str, erid: str, ad_label_template: str, ad_label_no_erid: str) -> bool:
    visible = html.unescape(text or "")
    label = build_ad_label(erid, ad_label_template, ad_label_no_erid)
    if label and label in visible:
        return True
    return "Реклама." in visible or "erid:" in visible


def check_monetization(
    post: dict[str, Any],
    ad_label_template: str = "",
    ad_label_no_erid: str = "",
    *,
    require_ad_label: bool = True,
) -> tuple[bool, str]:
    """Возвращает (можно_публиковать, причина_отказа)."""
    affiliate_url = str(post.get("affiliate_url") or "").strip()
    original_url = str(post.get("original_url") or "").strip()
    post_text = str(post.get("post_text") or "")

    if not affiliate_url:
        return False, "партнёрская ссылка отсутствует (не сгенерирована и не введена)"
    if affiliate_url.rstrip("/") == original_url.rstrip("/"):
        return False, "использована исходная «голая» ссылка товара без партнёрской метки"
    if not is_yandex_market_url(affiliate_url):
        return False, "ссылка не ведёт на Яндекс Маркет / партнёрский шорт-домен"
    if not has_partner_marker(affiliate_url):
        return False, "в партнёрской ссылке нет маркера (erid/clid/utm/ref или короткий /cc/ домен)"
    if not link_in_text(post_text, affiliate_url):
        return False, "партнёрская ссылка отсутствует в тексте поста"
    if require_ad_label and not ad_label_in_text(
        post_text, str(post.get("erid") or ""), ad_label_template, ad_label_no_erid
    ):
        return False, "в посте отсутствует маркировка рекламы (erid / AD_LABEL_*)"
    return True, ""


def is_monetized(
    post: dict[str, Any],
    ad_label_template: str = "",
    ad_label_no_erid: str = "",
    *,
    require_ad_label: bool = True,
) -> bool:
    return check_monetization(
        post, ad_label_template, ad_label_no_erid,
        require_ad_label=require_ad_label,
    )[0]


def replace_affiliate_url(text: str, old_url: str, new_url: str) -> str:
    """Заменяет ссылку в HTML-посте, сохраняя экранирование."""
    if not old_url or not new_url or old_url == new_url:
        return text
    body = text or ""
    for old, new in (
        (html.escape(old_url, quote=True), html.escape(new_url, quote=True)),
        (html.escape(old_url), html.escape(new_url)),
        (old_url, new_url),
    ):
        body = body.replace(old, new)
    return body


async def block_unmonetized(
    bot: Any,
    db: Any,
    config: Config,
    post: dict[str, Any],
    reason: str,
    *,
    notify: Any = None,
    reply_markup: Any = None,
    **kwargs: Any,
) -> None:
    """Отменяет публикацию, помечает пост и шлёт алерт админу с причиной."""
    from alerts import notify_admin

    send = notify or notify_admin
    post_id = int(post["id"])
    status = kwargs.get("status", BLOCKED_STATUS)
    db.update_post(post_id, status=status, blocked_reason=reason)
    logger.warning("Публикация #%s заблокирована (%s): %s", post_id, status, reason)
    await send(
        bot,
        config,
        f"🚫 <b>Публикация поста #{post_id} заблокирована</b>\n"
        f"Причина: {html.escape(reason)}\n"
        "Пост не ушёл в канал: партнёрская комиссия и выгода цены защищены. "
        "Введите готовую партнёрскую ссылку из кабинета Дистрибуции и повторите проверку цен.",
        alert=True,
        reply_markup=reply_markup,
    )
