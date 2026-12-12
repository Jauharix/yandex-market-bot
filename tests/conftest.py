"""Общие фикстуры и помощники для тестов воронки."""

from __future__ import annotations

import html
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import httpx
import pytest

from config import Config
from db import Database


def make_config(**overrides: Any) -> Config:
    defaults: dict[str, Any] = {
        "bot_token": "TEST_BOT_TOKEN",
        "admin_telegram_id": 42,
        "channel_id": "@test_channel",
        "ollama_url": "http://ollama:11434",
        "ollama_model": "qwen3:14b",
        "ollama_timeout": 15.0,
        "llm_provider": "openai_compat",
        "llm_base_url": "https://api.example.test/v1",
        "llm_api_key": "TEST_API_KEY",
        "llm_model": "test-model",
        "llm_timeout": 15.0,
        "llm_temperature": 0.65,
        "llm_json_mode": True,
        "llm_enable_fallback": True,
        "yandex_api_token": "",
        "yandex_api_url": "https://api.content.market.yandex.ru/v3/affiliate/partner/link/create",
        "yandex_place_id": "",
        "yandex_clid": "",
        "yandex_vid": "",
        "yandex_default_erid": "",
        "yandex_is_use_discount": "",
        "ad_label_template": "Реклама. ООО «Яндекс Маркет», ИНН 9704254424. erid: {erid}",
        "ad_label_no_erid": "Реклама. ООО «Яндекс Маркет», ИНН 9704254424.",
        "queue_interval_minutes": 180,
        "queue_retry_delays_minutes": (5, 15, 60),
        "api_retry_attempts": 3,
        "api_retry_backoff": 0.0,
        "alerts_chat_id": "",
        "daily_digest_hour": 21,
        "timezone": "Europe/Moscow",
        "db_path": "/tmp/yanmarket_tests.db",
        "marketplace_sources": "wildberries,ozon,yandex_market,compare",
        "min_real_discount_pct": 15.0,
        "min_rating": 4.0,
        "min_reviews": 10,
        "require_price_check": False,
        "compare_per_source_limit": 5,
        "price_check_timeout": 60.0,
        "post_style": "minimal",
        "default_promo_code": "",
        "show_ad_footer": True,  # в тестах по умолчанию футер включён для совместимости guard-тестов
    }
    defaults.update(overrides)
    return Config(**defaults)


@pytest.fixture
def config() -> Config:
    return make_config()


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(str(tmp_path / "test.db"))
    database.init_db()
    return database


class FakeBot:
    """Минимальная замена aiogram.Bot: фиксирует все исходящие сообщения."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.photos: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.messages.append(kwargs)
        return SimpleNamespace(message_id=100 + len(self.messages))

    async def send_photo(self, **kwargs: Any) -> SimpleNamespace:
        self.photos.append(kwargs)
        return SimpleNamespace(message_id=200 + len(self.photos))


@pytest.fixture
def fake_bot() -> FakeBot:
    return FakeBot()


class RecordingNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def __call__(self, bot: Any, config: Config, text: str, **kwargs: Any) -> None:
        self.calls.append((text, bool(kwargs.get("alert"))))

    @property
    def texts(self) -> list[str]:
        return [text for text, _ in self.calls]


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


def product_payload() -> dict[str, Any]:
    """Валидный JSON-ответ LLM в формате, которого ждёт SYSTEM_PROMPT."""
    return {
        "telegram_post": {
            "problem": "Кронштейн держит монитор и освобождает стол.",
            "pros": ["Стальная пластина", "Регулировка по высоте", "Цена без накрутки"],
            "con": "Для тяжёлых 32-дюймовых панелей слабоват.",
            "who_for": "Подойдёт для одного монитора до 27 дюймов.",
            "cta": "Посмотреть цену",
        },
        "video_script": {
            "duration_sec": 20,
            "hook_0_2s": "Стол без проводов?",
            "on_screen_points": [
                {"time": "02-07s", "screen_text": "Крепление", "voiceover": "Показываем крепление"},
                {"time": "07-13s", "screen_text": "Цена", "voiceover": "Сколько стоит"},
                {"time": "13-19s", "screen_text": "Нюанс", "voiceover": "Кому не подойдёт"},
            ],
            "cta_plate": "Ссылка в шапке",
            "voiceover_cta": "Разбор в канале",
        },
    }


def openai_response(content: dict[str, Any] | str | None = None) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content or product_payload(), ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"total_tokens": 100},
        },
    )


def ollama_response(content: dict[str, Any] | str | None = None) -> httpx.Response:
    text = content if isinstance(content, str) else json.dumps(content or product_payload(), ensure_ascii=False)
    return httpx.Response(200, json={"message": {"role": "assistant", "content": text}, "done": True})


def mock_factory(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[..., httpx.AsyncClient]:
    """Фабрика httpx.AsyncClient с MockTransport — мок OpenAI-совместимого API без сети."""

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    return factory


MARKET_URL = "https://market.yandex.ru/product--kronshteyn/123456"
PARTNER_URL = "https://market.yandex.ru/product--kronshteyn/123456?erid=TESTERID&clid=777"
ESCAPED_PARTNER_URL = html.escape(PARTNER_URL, quote=True)


def make_post(**overrides: Any) -> dict[str, Any]:
    """Пост, который по умолчанию проходит жёсткую проверку комиссии."""
    from llm import format_telegram_post

    cfg = make_config()
    post = {
        "id": 1,
        "original_url": MARKET_URL,
        "normalized_key": "ym:item:123456",
        "affiliate_url": PARTNER_URL,
        "affiliate_full_url": PARTNER_URL,
        "erid": "TESTERID",
        "post_text": format_telegram_post(
            post_data={
                "problem": "Кронштейн держит монитор и освобождает стол.",
                "pros": ["Стальная пластина", "Регулировка по высоте", "Цена без накрутки"],
                "con": "Для тяжёлых панелей слабоват.",
                "who_for": "Для одного монитора до 27 дюймов.",
                "cta": "Посмотреть цену",
            },
            affiliate_url=PARTNER_URL,
            erid="TESTERID",
            ad_label_template=cfg.ad_label_template,
            ad_label_no_erid=cfg.ad_label_no_erid,
            title="Кронштейн для монитора",
            price="2 490 ₽",
        ),
        "photo_ref": "",
        "status": "draft",
    }
    post.update(overrides)
    return post
