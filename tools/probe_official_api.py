"""T4-проба: официальные API / MCP-инструменты без HTML-скрейпинга маркета.

    docker compose run --rm --no-deps --entrypoint python yanmarket-bot tools/probe_official_api.py

Печатает только статусы/названия, значения ключей не выводятся.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["BOT_TOKEN"] = "PROBE"
os.environ["ADMIN_TELEGRAM_ID"] = "1"
os.environ["CHANNEL_ID"] = "PROBE"

from config import load_config  # noqa: E402
from mcp_core.official_api import read_secret_env, resolve_api_mode  # noqa: E402
from yandex_connector import official_api  # noqa: E402


async def main() -> None:
    cfg = load_config()
    mode = resolve_api_mode("auto", "YANDEX_MARKET_API_MODE", "YANDEX_API_MODE")
    print("MARKETPLACE_SOURCES:", cfg.marketplace_sources)
    print("OFFICIAL_MODE:", mode)
    for key in ("YANDEX_MARKET_API_KEY", "YANDEX_API_KEY", "YANDEX_MARKET_BUSINESS_ID",
                "WB_API_KEY", "OZON_CLIENT_ID", "OZON_API_KEY"):
        print(f"{key}:", "<НЕПУСТОЕ>" if read_secret_env(None, key) else "<пусто/нет>")
    print("OFFICIAL_HOSTS:", sorted(official_api.OFFICIAL_HOSTS))
    print("SSR_HTML_PATH: yandex_search/yandex_card -> ssr.parse_search/parse_card (HTML) при auto")
    from yandex_connector.server import yandex_search

    try:
        result = await yandex_search("наушники беспроводные", limit=3)
        rows = result.items if hasattr(result, "items") else result.get("items", [])
        tier = getattr(getattr(result, "meta", None), "source_tier", None)
        print("SEARCH_OK rows:", len(rows), "| source_tier:", tier)
        for row in rows[:3]:
            print("  ", getattr(row, "title", "")[:60], getattr(row, "price_rub", None),
                  getattr(row, "rating", None), bool(getattr(row, "image", "")))
    except Exception as exc:
        print("SEARCH_ERR:", type(exc).__name__, str(exc)[:250])
    print("ВЫВОД: без HTML работает только official-режим с YANDEX_MARKET_API_KEY,",
          "и он читает лишь каталог своего бизнеса (offer-mappings), а не публичные карточки.")


if __name__ == "__main__":
    asyncio.run(main())
