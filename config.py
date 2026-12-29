"""Загрузка и валидация конфигурации сервиса из .env."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


DEFAULT_OPENAI_MODEL = "hy4-flash"


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_telegram_id: int
    channel_id: str

    # Локальная Ollama (опциональный фолбэк)
    ollama_url: str
    ollama_model: str
    ollama_timeout: float

    # Любой OpenAI-совместимый API (OpenCode Go и др.)
    llm_provider: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout: float
    llm_temperature: float
    llm_json_mode: bool
    llm_enable_fallback: bool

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
    queue_retry_delays_minutes: tuple[int, ...]
    api_retry_attempts: int
    api_retry_backoff: float
    alerts_chat_id: str
    daily_digest_hour: int
    timezone: str
    db_path: str

    # Реальный поиск выгодных товаров (ru-marketplace-mcp, in-process через httpx)
    marketplace_sources: str
    min_real_discount_pct: float
    min_rating: float
    min_reviews: int
    require_price_check: bool
    compare_per_source_limit: int
    price_check_timeout: float
    post_style: str
    default_promo_code: str
    show_ad_footer: bool

    # Опциональный выходной SOCKS5-прокси (обратный туннель с ПК админа); пусто = без прокси
    outbound_proxy: str = ""

    # Автономный режим без LLM + параметры автопоиска и расписания (COZY SALE)
    llm_enabled: bool = False
    show_erid: bool = False
    min_discount_pct: float = 30.0
    max_discount_pct: float = 70.0
    min_promise_rub: float = 70.0
    min_reward_rub: float = 70.0
    min_reward_pct: float = 10.0
    deal_min_price: int = 300
    deal_max_price: int = 50000
    deal_queries_per_run: int = 3
    categories_path: str = "config/categories.json"
    dedup_days: int = 7
    max_posts_per_day: int = 6
    post_window_start: str = "09:00"
    post_window_end: str = "22:00"
    auto_publish: bool = False
    auto_search_interval_minutes: int = 120
    direct_image_download: bool = True
    yandex_region_id: int = 213
    ny_video_audio_file: str = ""
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    youtube_refresh_token: str = ""
    youtube_channel_id: str = "UCZbzqvBgfGTYvTHkhVlv-oA"
    vk_group_crosspost_enabled: bool = False
    vk_group_token: str = ""
    deal_click_base_url: str = ""
    deal_click_port: int = 8080
    vk_clips_token: str = ""
    vk_group_id: str = ""
    vk_clips_wallpost: int = 1
    daily_video_enabled: bool = True
    daily_video_outbox_dir: str = "/app/data/video_outbox"
    daily_video_retention_days: int = 14
    daily_video_slots: tuple[tuple[int, int], ...] = ((13, 0), (20, 0))
    youtube_max_daily_uploads: int = 2
    post_dedup_days: int = 14
    adroi_track_digest_clicks: bool = False
    adroi_public_base_url: str = "https://adroi.ezkit.ru"
    adroi_api_url: str = "http://marketing_adroi:3000"

    @property
    def resolved_llm_model(self) -> str:
        # Модель по умолчанию для OpenAI-совместимого API (OpenCode Go) — hy4-flash.
        # OllamaClient использует отдельное поле ollama_model.
        return self.llm_model or DEFAULT_OPENAI_MODEL

    @property
    def openai_compat_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key and self.resolved_llm_model)


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_int(name: str, default: int, minimum: int | None = None) -> int:
    try:
        value = int(_env(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, value) if minimum is not None else value


def _env_float(name: str, default: float, minimum: float | None = None) -> float:
    try:
        value = float(_env(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, value) if minimum is not None else value


def _env_bool(name: str, default: bool = True) -> bool:
    raw = _env(name, "true" if default else "false").lower()
    return raw in ("true", "1", "yes", "on", "y")


def _env_int_tuple(name: str, default: tuple[int, ...]) -> tuple[int, ...]:
    raw = _env(name, ",".join(str(v) for v in default))
    parsed: list[int] = []
    for chunk in raw.split(","):
        try:
            val = int(chunk.strip())
            if val > 0:
                parsed.append(val)
        except ValueError:
            continue
    return tuple(parsed) or default


def _env_time_slots(name: str, default: str = "13:00,20:00") -> tuple[tuple[int, int], ...]:
    raw = _env(name, default)
    slots: list[tuple[int, int]] = []
    for chunk in raw.split(","):
        part = chunk.strip()
        if ":" not in part:
            continue
        try:
            hh_s, mm_s = part.split(":", 1)
            hh, mm = int(hh_s.strip()), int(mm_s.strip())
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                pair = (hh, mm)
                if pair not in slots:
                    slots.append(pair)
        except ValueError:
            continue
    return tuple(slots) or ((13, 0), (20, 0))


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

    ollama_timeout = _env_float("OLLAMA_TIMEOUT", 180.0, 15.0)
    queue_interval_minutes = _env_int("QUEUE_INTERVAL_MINUTES", 180, 1)

    provider = _env("LLM_PROVIDER", "auto").lower()
    if provider not in ("auto", "openai_compat", "ollama"):
        raise ValueError("LLM_PROVIDER должен быть одним из: auto, openai_compat, ollama")

    return Config(
        bot_token=bot_token,
        admin_telegram_id=admin_telegram_id,
        channel_id=channel_id,
        ollama_url=_env("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
        ollama_model=_env("OLLAMA_MODEL", "qwen3:14b"),
        ollama_timeout=ollama_timeout,
        llm_provider=provider,
        llm_base_url=_env("LLM_BASE_URL").rstrip("/"),
        llm_api_key=_env("LLM_API_KEY"),
        llm_model=_env("LLM_MODEL", DEFAULT_OPENAI_MODEL),
        llm_timeout=_env_float("LLM_TIMEOUT", ollama_timeout, 5.0),
        llm_temperature=_env_float("LLM_TEMPERATURE", 0.65, 0.0),
        llm_json_mode=_env_bool("LLM_JSON_MODE", True),
        llm_enable_fallback=_env_bool("LLM_ENABLE_FALLBACK", True),
        yandex_api_token=_env("YANDEX_API_TOKEN"),
        yandex_api_url=_env(
            "YANDEX_API_URL",
            "https://api.content.market.yandex.ru/v3/affiliate/partner/link/create",
        ),
        yandex_place_id=_env("YANDEX_PLACE_ID"),
        yandex_clid=_env("YANDEX_CLID"),
        yandex_vid=_env("YANDEX_VID"),
        yandex_default_erid=_env("YANDEX_DEFAULT_ERID"),
        yandex_is_use_discount=_env("YANDEX_IS_USE_DISCOUNT", "false"),
        yandex_region_id=_env_int("YANDEX_REGION_ID", 213, 1),
        ad_label_template=_env(
            "AD_LABEL_TEMPLATE",
            "Реклама. ООО «Яндекс Маркет», ИНН 9704254424. erid: {erid}",
        ),
        ad_label_no_erid=_env(
            "AD_LABEL_NO_ERID",
            "Реклама. ООО «Яндекс Маркет», ИНН 9704254424.",
        ),
        queue_interval_minutes=queue_interval_minutes,
        queue_retry_delays_minutes=_env_int_tuple("QUEUE_RETRY_DELAYS_MINUTES", (5, 15, 60)),
        api_retry_attempts=_env_int("API_RETRY_ATTEMPTS", 3, 1),
        api_retry_backoff=_env_float("API_RETRY_BACKOFF_SECONDS", 1.0, 0.0),
        alerts_chat_id=_env("ALERTS_CHAT_ID"),
        daily_digest_hour=_env_int("DAILY_DIGEST_HOUR", 21, 0),
        timezone=_env("TIMEZONE", "Europe/Moscow"),
        db_path=_env("DB_PATH", "data/yanmarket.db"),
        marketplace_sources=_env(
            "MARKETPLACE_SOURCES", "wildberries,yandex_market,compare"
        ),
        min_real_discount_pct=_env_float("MIN_REAL_DISCOUNT_PCT", 15.0, 0.0),
        min_rating=_env_float("MIN_RATING", 4.5, 0.0),
        min_reviews=_env_int("MIN_REVIEWS", 50, 0),
        require_price_check=_env_bool("REQUIRE_PRICE_CHECK", True),
        compare_per_source_limit=_env_int("COMPARE_PER_SOURCE_LIMIT", 5, 1),
        price_check_timeout=_env_float("PRICE_CHECK_TIMEOUT", 60.0, 5.0),
        post_style=_env("POST_STYLE", "minimal").lower(),
        default_promo_code=_env("DEFAULT_PROMO_CODE"),
        show_ad_footer=_env_bool("SHOW_AD_FOOTER", False),
        outbound_proxy=_env("OUTBOUND_PROXY"),
        llm_enabled=_env_bool("LLM_ENABLED", False),
        show_erid=_env_bool("SHOW_ERID", False),
        min_discount_pct=_env_float("MIN_DISCOUNT_PCT", 30.0, 0.0),
        max_discount_pct=_env_float("MAX_DISCOUNT_PCT", 70.0, 1.0),
        min_promise_rub=_env_float(
            "MIN_PROMISE_RUB",
            _env_float("MIN_REWARD_RUB", 70.0, 0.0),
            0.0,
        ),
        min_reward_rub=_env_float(
            "MIN_REWARD_RUB",
            _env_float("MIN_PROMISE_RUB", 70.0, 0.0),
            0.0,
        ),
        min_reward_pct=_env_float("MIN_REWARD_PCT", 10.0, 0.0),
        deal_min_price=_env_int("DEAL_MIN_PRICE", 300, 0),
        deal_max_price=_env_int("DEAL_MAX_PRICE", 50000, 1),
        deal_queries_per_run=_env_int("DEAL_QUERIES_PER_RUN", 3, 1),
        categories_path=_env("CATEGORIES_PATH", "config/categories.json"),
        dedup_days=_env_int("DEDUP_DAYS", 7, 1),
        max_posts_per_day=_env_int("MAX_POSTS_PER_DAY", 6, 1),
        post_window_start=_env("POST_WINDOW_START", "09:00"),
        post_window_end=_env("POST_WINDOW_END", "22:00"),
        auto_publish=_env_bool("AUTO_PUBLISH", False),
        auto_search_interval_minutes=_env_int("AUTO_SEARCH_INTERVAL_MINUTES", 120, 5),
        direct_image_download=_env_bool("DIRECT_IMAGE_DOWNLOAD", True),
        ny_video_audio_file=_env("NY_VIDEO_AUDIO_FILE"),
        youtube_client_id=_env("YOUTUBE_CLIENT_ID"),
        youtube_client_secret=_env("YOUTUBE_CLIENT_SECRET"),
        youtube_refresh_token=_env("YOUTUBE_REFRESH_TOKEN"),
        youtube_channel_id=_env("YOUTUBE_CHANNEL_ID", "UCZbzqvBgfGTYvTHkhVlv-oA"),
        vk_group_crosspost_enabled=_env_bool("VK_GROUP_CROSSPOST_ENABLED", False),
        vk_group_token=_env("VK_GROUP_TOKEN"),
        deal_click_base_url=_env("DEAL_CLICK_BASE_URL"),
        deal_click_port=_env_int("DEAL_CLICK_PORT", 8080, 1),
        vk_clips_token=_env("VK_CLIPS_TOKEN"),
        vk_group_id=_env("VK_GROUP_ID"),
        vk_clips_wallpost=_env_int("VK_CLIPS_WALLPOST", 1, 0),
        daily_video_enabled=_env_bool("DAILY_VIDEO_ENABLED", True),
        daily_video_outbox_dir=_env("DAILY_VIDEO_OUTBOX_DIR", "/app/data/video_outbox"),
        daily_video_retention_days=_env_int("DAILY_VIDEO_RETENTION_DAYS", 14, 1),
        daily_video_slots=_env_time_slots("DAILY_VIDEO_SLOTS", "13:00,20:00"),
        youtube_max_daily_uploads=_env_int("YOUTUBE_MAX_DAILY_UPLOADS", 2, 1),
        post_dedup_days=_env_int("POST_DEDUP_DAYS", 14, 1),
        adroi_track_digest_clicks=_env_bool("ADROI_TRACK_DIGEST_CLICKS", False),
        adroi_public_base_url=_env("ADROI_PUBLIC_BASE_URL", "https://adroi.ezkit.ru").rstrip("/"),
        adroi_api_url=_env("ADROI_API_URL", "http://marketing_adroi:3000").rstrip("/"),
    )
