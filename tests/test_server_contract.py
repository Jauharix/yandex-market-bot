"""Контракт серверной адаптации по аудиту deploy/server/READY_REPORT.md:
только httpx (без openai SDK), .env авторитетен, compose не перекрывает OLLAMA_URL/LLM_*."""

from __future__ import annotations

import re
from pathlib import Path

from tests.conftest import make_config

ROOT = Path(__file__).resolve().parents[1]


def _compose_environment_keys() -> list[str]:
    """Имена ключей в блоке environment: сервиса (без env_file)."""
    lines = (ROOT / "docker-compose.yml").read_text().splitlines()
    keys: list[str] = []
    in_environment = False
    for line in lines:
        if re.match(r"^\s{4}environment:\s*$", line):
            in_environment = True
            continue
        if in_environment:
            if line.strip() and not line.startswith(" " * 6) and not line.lstrip().startswith("#"):
                break
            m = re.match(r"^\s{6}([A-Z_0-9]+):", line)
            if m:
                keys.append(m.group(1))
    return keys


def test_no_openai_sdk_dependency() -> None:
    for name in ("requirements.txt", "requirements-dev.txt"):
        text = (ROOT / name).read_text()
        packages = [
            line.split(">")[0].split("<")[0].split("=")[0].strip().lower()
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        assert "openai" not in packages
        assert not any(p.startswith("openai[") or p.startswith("openai=") for p in packages)
    # Реализация построена на уже установленном httpx
    assert "httpx" in (ROOT / "requirements.txt").read_text()
    llm_source = (ROOT / "llm.py").read_text()
    assert "import openai" not in llm_source
    assert "from openai" not in llm_source


def test_compose_does_not_override_ollama_url() -> None:
    keys = _compose_environment_keys()
    assert "OLLAMA_URL" not in keys
    assert not any(key.startswith("LLM_") for key in keys)
    # DB_PATH оставлен по аудиту; он совпадает со значением в .env
    assert "DB_PATH" in keys


def test_compose_keeps_env_file_and_host_gateway() -> None:
    text = (ROOT / "docker-compose.yml").read_text()
    assert "env_file:" in text and "- .env" in text
    assert "host.docker.internal:host-gateway" in text
    assert "ports:" not in text


def test_marketplace_sources_strict_and_pinned_mcp() -> None:
    example = (ROOT / ".env.example").read_text()
    line = next(l for l in example.splitlines() if l.startswith("MARKETPLACE_SOURCES="))
    assert line.split("=", 1)[1] == "wildberries,ozon,yandex_market,compare"
    requirements = (ROOT / "requirements.txt").read_text()
    assert "ru-marketplace-mcp==3.0.1" in requirements
    assert "SHOW_AD_FOOTER=false" in example
    assert "python:3.12-slim" in (ROOT / "Dockerfile").read_text()
    assert "vendor/" in (ROOT / ".dockerignore").read_text()
    gitignore = ROOT / ".gitignore"
    if gitignore.exists():  # в образ .dockerignore его исключает
        assert "vendor/" in gitignore.read_text()


def test_openai_client_uses_chat_completions_bearer_and_json_object() -> None:
    import asyncio
    import json

    import httpx

    from llm import OpenAICompatClient
    from tests.conftest import mock_factory, openai_response

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return openai_response()

    cfg = make_config(llm_base_url="https://opencode.ai/zen/go/v1", llm_model="")
    client = OpenAICompatClient(cfg, client_factory=mock_factory(handler))
    assert client.model == "hy4-flash"
    asyncio.run(client.generate_content({}, "https://ya.cc/ABC", ""))
    req = seen[0]
    assert req.url.path == "/zen/go/v1/chat/completions"
    assert req.headers["Authorization"].startswith("Bearer ")
    body = json.loads(req.content)
    assert body["model"] == "hy4-flash"
    assert body["response_format"] == {"type": "json_object"}
