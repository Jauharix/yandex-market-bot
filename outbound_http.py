"""Опциональный выходной SOCKS5-прокси (обратный туннель с ПК администратора).

OUTBOUND_PROXY=socks5h://host.docker.internal:1080 приходит из .env / env_file.
Прокси НЕ обязателен: если ПК выключен, туннель недоступен или в образе нет
socksio, сервис не падает — клиент работает без прокси, а при сетевой ошибке
на прокси ошибка уходит в существующие фолбэки (шаблонные тексты, ручной режим).

OUTBOUND_PROXY_ALLOW_DIRECT=1 разрешает одноразовый повтор запроса напрямую при
недоступности прокси. По умолчанию выключено, чтобы случайно не подставлять
серверный IP вместо домашнего РФ IP в автоматических сценариях.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_cooldown_until: float = 0.0
_last_warn: float = 0.0
_WARN_INTERVAL_SEC = 60.0
_COOLDOWN_SEC = 60.0


def proxy_url() -> str | None:
    return (os.getenv("OUTBOUND_PROXY") or "").strip() or None


def socks_available() -> bool:
    try:
        import socksio  # noqa: F401
        return True
    except ImportError:
        return False


def allow_direct() -> bool:
    return (os.getenv("OUTBOUND_PROXY_ALLOW_DIRECT") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def proxy_active() -> bool:
    """Прокси включён, библиотека на месте и circuit breaker не держит паузу."""
    return bool(proxy_url() and socks_available() and time.monotonic() >= _cooldown_until)


def _warn_down(exc: Exception) -> None:
    global _last_warn, _cooldown_until
    now = time.monotonic()
    if now - _last_warn > _WARN_INTERVAL_SEC:
        logger.warning(
            "OUTBOUND_PROXY недоступен (%s): %.0f с работаем в штатном/ручном режиме без прокси",
            type(exc).__name__, _COOLDOWN_SEC,
        )
        _last_warn = now
    _cooldown_until = now + _COOLDOWN_SEC


class ResilientAsyncClient(httpx.AsyncClient):
    """httpx.AsyncClient, не роняющий сервис при недоступном SOCKS-прокси."""

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        try:
            return await super().send(request, **kwargs)
        except (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout) as exc:
            _warn_down(exc)
            if not allow_direct():
                # ошибка уходит в существующие except-фолбэки -> ручной режим, без падения сервиса
                raise
            logger.warning("OUTBOUND_PROXY: повторяем запрос напрямую (разрешено OUTBOUND_PROXY_ALLOW_DIRECT=1)")
            async with httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=self.follow_redirects
            ) as plain:
                return await plain.send(request, **kwargs)


def async_client(**kwargs: Any) -> httpx.AsyncClient:
    """Фабрика httpx.AsyncClient с опциональным прокси и мягкой деградацией.

    Не добавляет proxy, если передан transport (тесты с MockTransport) или proxy
    уже задан вызывающим кодом.
    """
    if proxy_active() and "proxy" not in kwargs and "transport" not in kwargs:
        try:
            return ResilientAsyncClient(proxy=proxy_url(), **kwargs)
        except (ImportError, ValueError) as exc:
            logger.warning("OUTBOUND_PROXY отключён (нет socksio или неверный URL): %s", exc)
    return httpx.AsyncClient(**kwargs)
