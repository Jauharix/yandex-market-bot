"""Загрузка и валидация конфигурации сервиса из .env."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_telegram_id: int
    channel_id: str

    ollama_url: str
    ollama_model: str
    ollama_timeout: float

    yandex_api_token: str
    yandex_api_url: str
    yandex_place_id: str
    yandex_clid: str
    yandex_vid: str
    yandex_default_erid: str
    yandex_is_use_discount: str

    ad_label_template: str
    ad_label_no_erid: str

    queue_interval_minutes: int
    timezone: str
    db_path: str


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def load_config() -> Config:
    """Читает .env и возвращает проверенный объект Config."""
    load_dotenv()

    bot_token = _env("BOT_TOKEN")
    if not bot_token:
        raise ValueError("Не задан BOT_TOKEN в .env")

    raw_admin_id = _env("ADMIN_TELEGRAM_ID")
    if not raw_admin_id:
        raise ValueError("Не задан ADMIN_TELEGRAM_ID в .env")
    try:
        admin_telegram_id = int(raw_admin_id)
    except ValueError as exc:
        raise ValueError("ADMIN_TELEGRAM_ID должен быть целым числом") from exc

    channel_id = _env("CHANNEL_ID")
    if not channel_id:
        raise ValueError("Не задан CHANNEL_ID в .env (например, @my_channel или -100...)")

    raw_timeout = _env("OLLAMA_TIMEOUT", "180")
    try:
        ollama_timeout = max(15.0, float(raw_timeout))
    except ValueError:
        ollama_timeout = 180.0

    raw_interval = _env("QUEUE_INTERVAL_MINUTES", "180")
    try:
        queue_interval_minutes = max(1, int(raw_interval))
    except ValueError:
        queue_interval_minutes = 180

    return Config(
        bot_token=bot_token,
        admin_telegram_id=admin_telegram_id,
        channel_id=channel_id,
        ollama_url=_env("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
        ollama_model=_env("OLLAMA_MODEL", "qwen3:14b"),
        ollama_timeout=ollama_timeout,
        yandex_api_token=_env("YANDEX_API_TOKEN"),
        yandex_api_url=_env(
            "YANDEX_API_URL",
            "https://api.content.market.yandex.ru/v3/affiliate/partner/link/create",
        ),
        yandex_place_id=_env("YANDEX_PLACE_ID"),
        yandex_clid=_env("YANDEX_CLID"),
        yandex_vid=_env("YANDEX_VID"),
        yandex_default_erid=_env("YANDEX_DEFAULT_ERID"),
        yandex_is_use_discount=_env("YANDEX_IS_USE_DISCOUNT"),
        ad_label_template=_env(
            "AD_LABEL_TEMPLATE",
            "Реклама. ООО «Яндекс Маркет», ИНН 9704254424. erid: {erid}",
        ),
        ad_label_no_erid=_env(
            "AD_LABEL_NO_ERID",
            "Реклама. ООО «Яндекс Маркет», ИНН 9704254424.",
        ),
        queue_interval_minutes=queue_interval_minutes,
        timezone=_env("TIMEZONE", "Europe/Moscow"),
        db_path=_env("DB_PATH", "data/yanmarket.db"),
    )
