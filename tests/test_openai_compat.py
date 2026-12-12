"""Моки OpenAI-совместимого API (OpenCode Go и аналогов), ретраи, фолбэк на Ollama, шаблоны."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from config import Config
from llm import (
    LLMClient,
    LLMError,
    OllamaClient,
    OpenAICompatClient,
    build_template_content,
    build_template_post,
    choose_template,
    generate_or_template,
    strip_html_tags,
)
from monetization import check_monetization
from tests.conftest import (
    ESCAPED_PARTNER_URL,
    MARKET_URL,
    PARTNER_URL,
    make_config,
    mock_factory,
    ollama_response,
    openai_response,
    product_payload,
)


def test_openai_compat_request_shape_and_content() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return openai_response()

    cfg = make_config(llm_provider="openai_compat")
    client = OpenAICompatClient(cfg, client_factory=mock_factory(handler))

    import asyncio

    result = asyncio.run(
        client.generate_content(
            product_info={"title": "Кронштейн", "price": "2 490 ₽", "user_note": "для стола"},
            affiliate_url=PARTNER_URL,
            erid="TESTERID",
        )
    )

    assert len(requests) == 1
    req = requests[0]
    assert req.url.path == "/v1/chat/completions"
    assert req.headers["Authorization"] == "Bearer TEST_API_KEY"
    body = json.loads(req.content)
    assert body["model"] == "test-model"
    assert body["response_format"] == {"type": "json_object"}
    assert body["stream"] is False
    assert body["messages"][0]["role"] == "system"
    assert "Кронштейн" in body["messages"][1]["content"]
    assert ESCAPED_PARTNER_URL in result.post_text
    assert "Реклама." in strip_html_tags(result.post_text)
    assert len(strip_html_tags(result.post_text)) <= 900
    assert result.video_script["duration_sec"] == 20
    assert len(result.video_script["on_screen_points"]) == 3


def test_openai_compat_retries_on_5xx() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, text="upstream error") if calls < 3 else openai_response()

    cfg = make_config(api_retry_attempts=3, api_retry_backoff=0)
    client = OpenAICompatClient(cfg, client_factory=mock_factory(handler))

    import asyncio

    result = asyncio.run(client.generate_content({}, PARTNER_URL, "TESTERID"))
    assert calls == 3
    assert ESCAPED_PARTNER_URL in result.post_text


def test_openai_compat_retries_on_429() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, text="rate limit") if calls == 1 else openai_response()

    cfg = make_config(api_retry_attempts=2, api_retry_backoff=0)
    client = OpenAICompatClient(cfg, client_factory=mock_factory(handler))
    import asyncio

    asyncio.run(client.generate_content({}, PARTNER_URL, ""))
    assert calls == 2


def test_openai_compat_drops_unsupported_response_format() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, text="response_format is not supported by this model")
        return openai_response()

    cfg = make_config(api_retry_attempts=3, api_retry_backoff=0)
    client = OpenAICompatClient(cfg, client_factory=mock_factory(handler))
    import asyncio

    result = asyncio.run(client.generate_content({}, PARTNER_URL, ""))
    assert len(bodies) == 2
    assert "response_format" not in bodies[1]
    assert ESCAPED_PARTNER_URL in result.post_text


def test_openai_compat_never_leaks_api_key_in_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid credentials")

    cfg = make_config(api_retry_attempts=1)
    client = OpenAICompatClient(cfg, client_factory=mock_factory(handler))
    import asyncio

    with pytest.raises(LLMError) as exc:
        asyncio.run(client.generate_content({}, PARTNER_URL, ""))
    assert "TEST_API_KEY" not in str(exc.value)
    assert "Bearer" not in str(exc.value)
    assert "401" in str(exc.value)


def test_openai_compat_handles_markdown_and_think_blocks() -> None:
    wrapped = "```json\n" + json.dumps(product_payload(), ensure_ascii=False) + "\n```"
    cfg = make_config()
    client = OpenAICompatClient(cfg, client_factory=mock_factory(lambda r: openai_response("<think>рассуждение</think>" + wrapped)))
    import asyncio

    result = asyncio.run(client.generate_content({}, PARTNER_URL, ""))
    assert "Реклама." in strip_html_tags(result.post_text)


def test_llm_client_falls_back_to_ollama() -> None:
    cfg = make_config(llm_provider="openai_compat", api_retry_attempts=1, api_retry_backoff=0)
    openai_calls = 0
    ollama_calls = 0

    def openai_handler(request: httpx.Request) -> httpx.Response:
        nonlocal openai_calls
        openai_calls += 1
        return httpx.Response(503, text="unavailable")

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ollama_calls
        ollama_calls += 1
        assert request.url.path == "/api/chat"
        return ollama_response()

    client = LLMClient(
        cfg,
        openai_client=OpenAICompatClient(cfg, client_factory=mock_factory(openai_handler)),
        ollama_client=OllamaClient(cfg, client_factory=mock_factory(ollama_handler)),
    )
    assert client.provider_label.startswith("OpenAI-совместимый API → Ollama")
    import asyncio

    result = asyncio.run(client.generate_content({}, PARTNER_URL, ""))
    assert openai_calls == 1
    assert ollama_calls == 1
    assert ESCAPED_PARTNER_URL in result.post_text


def test_all_providers_down_raises_without_secrets() -> None:
    cfg = make_config(llm_provider="openai_compat", api_retry_attempts=1, api_retry_backoff=0)
    client = LLMClient(
        cfg,
        openai_client=OpenAICompatClient(cfg, client_factory=mock_factory(lambda r: httpx.Response(500))),
        ollama_client=OllamaClient(cfg, client_factory=mock_factory(lambda r: httpx.Response(500))),
    )
    import asyncio

    with pytest.raises(LLMError) as exc:
        asyncio.run(client.generate_content({}, PARTNER_URL, ""))
    assert "Все LLM-провайдеры недоступны" in str(exc.value)
    assert "TEST_API_KEY" not in str(exc.value)


def test_provider_resolution() -> None:
    auto = LLMClient(make_config(llm_provider="auto"))
    assert auto.active_provider == "OpenAI-совместимый API"
    assert len(auto.chain) == 2

    only_ollama = make_config(llm_provider="auto", llm_base_url="", llm_api_key="")
    assert LLMClient(only_ollama).active_provider == "Ollama"

    forced = LLMClient(make_config(llm_provider="ollama"))
    assert forced.active_provider == "Ollama"

    no_fallback = LLMClient(make_config(llm_provider="openai_compat", llm_enable_fallback=False))
    assert len(no_fallback.chain) == 1

    empty = LLMClient(make_config(llm_base_url="", llm_api_key="", ollama_url="", ollama_model=""))
    assert empty.chain == []
    assert empty.provider_label == "нет LLM-провайдера (шаблоны)"


async def test_generate_or_template_when_no_provider() -> None:
    cfg = make_config(llm_base_url="", llm_api_key="", ollama_url="", ollama_model="")
    client = LLMClient(cfg)
    content, used_template = await generate_or_template(
        client,
        cfg,
        {"title": "Кронштейн", "price": "2 490 ₽", "potential_discount": "300 ₽"},
        PARTNER_URL,
        "TESTERID",
    )
    assert used_template is True
    assert content.raw_json["source"] == "minimal"
    assert content.video_script["source"] == "minimal"
    assert len(content.video_script["on_screen_points"]) == 3
    assert len(strip_html_tags(content.post_text)) <= 900
    assert ESCAPED_PARTNER_URL in content.post_text
    assert "TESTERID" in content.post_text
    post = {"original_url": MARKET_URL, "affiliate_url": PARTNER_URL, "erid": "TESTERID", "post_text": content.post_text}
    assert check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)[0] is True


def test_templates_vary_and_include_price_discount() -> None:
    cfg = make_config()
    base = {"title": "Кронштейн", "price": "2 490 ₽", "potential_discount": "300 ₽", "stock_amount": "12 шт."}
    texts = {
        build_template_post(base, PARTNER_URL, "TESTERID", cfg.ad_label_template, cfg.ad_label_no_erid, regenerate=flag)
        for flag in (False, True)
    }
    assert len(texts) == 2
    for text in texts:
        assert "2 490 ₽" in text
        assert "300 ₽" in text
        assert "Реклама." in strip_html_tags(text)
        assert len(strip_html_tags(text)) <= 900

    assert choose_template({"title": "скидка распродажа"})["problem"] != choose_template({"title": "кронштейн для монитора"})["problem"]
    content = build_template_content(base, PARTNER_URL, "", cfg.ad_label_template, cfg.ad_label_no_erid)
    assert content.video_script["duration_sec"] == 20
    assert content.raw_json["source"] == "minimal"  # минималистичная карточка по умолчанию
    classic = build_template_content(
        base, PARTNER_URL, "", cfg.ad_label_template, cfg.ad_label_no_erid, style="classic"
    )
    assert classic.raw_json["source"] == "template"


async def test_openai_compat_json_mode_disabled() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return openai_response()

    cfg = make_config(llm_json_mode=False)
    client = OpenAICompatClient(cfg, client_factory=mock_factory(handler))
    await client.generate_content({}, PARTNER_URL, "")
    assert "response_format" not in bodies[0]
