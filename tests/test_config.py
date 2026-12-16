"""Загрузка конфигурации: LLM_PROVIDER, OpenAI-совместимые ключи, ретраи, дайджест."""

from __future__ import annotations

import pytest

from config import load_config


def _base_env(monkeypatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "TEST_TOKEN")
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", "42")
    monkeypatch.setenv("CHANNEL_ID", "@test_channel")


def test_load_config_defaults_no_openai_keys(monkeypatch) -> None:
    _base_env(monkeypatch)
    for key in ("LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_TIMEOUT",
                "LLM_JSON_MODE", "LLM_ENABLE_FALLBACK", "API_RETRY_ATTEMPTS",
                "API_RETRY_BACKOFF_SECONDS", "QUEUE_RETRY_DELAYS_MINUTES", "DAILY_DIGEST_HOUR",
                "MARKETPLACE_SOURCES", "MIN_REAL_DISCOUNT_PCT", "MIN_RATING", "MIN_REVIEWS",
                "REQUIRE_PRICE_CHECK", "POST_STYLE", "SHOW_AD_FOOTER",
                "MIN_REWARD_RUB", "MIN_REWARD_PCT", "MIN_DISCOUNT_PCT", "MIN_PROMISE_RUB", "DEAL_MIN_PRICE"):
        monkeypatch.delenv(key, raising=False)
    cfg = load_config()
    assert cfg.llm_provider == "auto"
    assert cfg.openai_compat_configured is False
    assert cfg.llm_model == "hy4-flash"
    assert cfg.resolved_llm_model == "hy4-flash"
    assert cfg.api_retry_attempts == 3
    assert cfg.queue_retry_delays_minutes == (5, 15, 60)
    assert cfg.daily_digest_hour == 21
    assert cfg.llm_enable_fallback is True
    assert cfg.llm_json_mode is True
    assert cfg.marketplace_sources == "wildberries,yandex_market,compare"
    assert cfg.min_real_discount_pct == 15.0
    assert cfg.require_price_check is True
    assert cfg.post_style == "minimal"
    assert cfg.show_ad_footer is False
    assert cfg.direct_image_download is True
    assert cfg.max_discount_pct == 70.0
    assert cfg.min_discount_pct == 30.0
    assert cfg.min_rating == 4.5
    assert cfg.min_reviews == 50
    assert cfg.min_promise_rub == 70.0
    assert cfg.min_reward_rub == 70.0
    assert cfg.min_reward_pct == 10.0
    assert cfg.deal_min_price == 300
    assert cfg.yandex_is_use_discount == "false"
    assert cfg.yandex_region_id == 213


def test_load_config_openai_compat_keys(monkeypatch) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "openai_compat")
    monkeypatch.setenv("LLM_BASE_URL", "https://opencode.ai/zen/go/v1/")
    monkeypatch.setenv("LLM_API_KEY", "FAKE_KEY_FOR_TEST")
    monkeypatch.setenv("LLM_MODEL", "hy4-flash")
    monkeypatch.setenv("LLM_TIMEOUT", "60")
    monkeypatch.setenv("LLM_JSON_MODE", "false")
    monkeypatch.setenv("LLM_ENABLE_FALLBACK", "false")
    cfg = load_config()
    assert cfg.llm_provider == "openai_compat"
    assert cfg.llm_base_url == "https://opencode.ai/zen/go/v1"
    assert cfg.llm_api_key == "FAKE_KEY_FOR_TEST"
    assert cfg.resolved_llm_model == "hy4-flash"
    assert cfg.llm_timeout == 60.0
    assert cfg.llm_json_mode is False
    assert cfg.llm_enable_fallback is False
    assert cfg.openai_compat_configured is True


def test_invalid_provider_rejected(monkeypatch) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "unknown_provider")
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        load_config()


def test_required_keys_validation(monkeypatch) -> None:
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", "42")
    monkeypatch.setenv("CHANNEL_ID", "@test_channel")
    with pytest.raises(ValueError, match="BOT_TOKEN"):
        load_config()


def test_retry_tuple_parsing(monkeypatch) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("QUEUE_RETRY_DELAYS_MINUTES", "1, garbage, 2,3")
    cfg = load_config()
    assert cfg.queue_retry_delays_minutes == (1, 2, 3)
    monkeypatch.setenv("QUEUE_RETRY_DELAYS_MINUTES", "nonsense")
    assert load_config().queue_retry_delays_minutes == (5, 15, 60)


def test_default_openai_model_is_hy4_flash() -> None:
    from llm import OpenAICompatClient
    from tests.conftest import make_config

    cfg = make_config(llm_model="", ollama_model="qwen3:14b")
    assert cfg.resolved_llm_model == "hy4-flash"
    assert OpenAICompatClient(cfg).model == "hy4-flash"
    assert cfg.ollama_model == "qwen3:14b"  # Ollama остаётся независимым фолбэком
