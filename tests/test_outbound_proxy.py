"""Тесты опционального выходного SOCKS5-прокси и мягкой деградации."""
from __future__ import annotations

import httpx
import pytest

import outbound_http as mod


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    monkeypatch.delenv("OUTBOUND_PROXY", raising=False)
    monkeypatch.delenv("OUTBOUND_PROXY_ALLOW_DIRECT", raising=False)
    monkeypatch.setattr(mod, "_cooldown_until", 0.0)
    monkeypatch.setattr(mod, "_last_warn", 0.0)
    yield


def test_no_proxy_returns_plain_client(monkeypatch):
    monkeypatch.setattr(mod, "socks_available", lambda: True)
    client = mod.async_client(timeout=1.0)
    assert type(client) is httpx.AsyncClient
    assert mod.proxy_active() is False


def test_missing_socksio_does_not_crash(monkeypatch):
    monkeypatch.setenv("OUTBOUND_PROXY", "socks5h://host.docker.internal:1080")
    monkeypatch.setattr(mod, "socks_available", lambda: False)
    client = mod.async_client(timeout=1.0)
    assert type(client) is httpx.AsyncClient  # без socksio работаем без прокси
    assert mod.proxy_active() is False


def test_proxy_configured_returns_resilient_client(monkeypatch):
    monkeypatch.setenv("OUTBOUND_PROXY", "socks5h://host.docker.internal:1080")
    monkeypatch.setattr(mod, "socks_available", lambda: True)
    client = mod.async_client(timeout=1.0)
    assert isinstance(client, mod.ResilientAsyncClient)
    assert mod.proxy_url() == "socks5h://host.docker.internal:1080"
    assert mod.proxy_active() is True


def test_transport_kwarg_disables_proxy_injection(monkeypatch):
    monkeypatch.setenv("OUTBOUND_PROXY", "socks5h://host.docker.internal:1080")
    monkeypatch.setattr(mod, "socks_available", lambda: True)
    transport = httpx.MockTransport(lambda r: httpx.Response(200, request=r))
    client = mod.async_client(transport=transport)
    assert type(client) is httpx.AsyncClient  # тестовые MockTransport остаются рабочими


@pytest.mark.asyncio
async def test_proxy_down_manual_mode_does_not_crash(monkeypatch):
    """ПК выключен: ошибка прокси уходит в фолбэк, процесс жив, circuit breaker включён."""
    monkeypatch.setenv("OUTBOUND_PROXY", "socks5h://host.docker.internal:1080")
    monkeypatch.setattr(mod, "socks_available", lambda: True)

    async def failed_send(self, request, **kwargs):
        raise httpx.ProxyError("tunnel down", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", failed_send)
    async with mod.async_client(timeout=1.0) as client:
        with pytest.raises(httpx.ProxyError):
            await client.get("https://example.com/x")
    assert mod.proxy_active() is False          # 60 с работаем без прокси/в ручном режиме
    assert mod.allow_direct() is False          # обход на серверный IP по умолчанию запрещён


@pytest.mark.asyncio
async def test_proxy_down_allow_direct_retries_once(monkeypatch):
    monkeypatch.setenv("OUTBOUND_PROXY", "socks5h://host.docker.internal:1080")
    monkeypatch.setenv("OUTBOUND_PROXY_ALLOW_DIRECT", "1")
    monkeypatch.setattr(mod, "socks_available", lambda: True)
    calls = {"n": 0}

    async def flaky_send(self, request, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ProxyError("tunnel down", request=request)
        return httpx.Response(200, request=request, json={"ok": True})

    monkeypatch.setattr(httpx.AsyncClient, "send", flaky_send)
    async with mod.async_client(timeout=1.0) as client:
        resp = await client.get("https://example.com/x")
    assert resp.status_code == 200
    assert calls["n"] == 2
