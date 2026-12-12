#!/usr/bin/env python3
"""Живая проверка ru-marketplace-mcp на этом сервере (без публикаций и без записи в БД).

    docker compose run --rm --no-deps --entrypoint python yanmarket-bot tools/probe_prices.py

Печатает только цены/названия/статусы источников; ключи и токены не выводятся.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

# Запуск из /app/tools: добавляем корень проекта в sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Проба только читает цены: фиктивные несекретные значения для валидации конфига
os.environ["BOT_TOKEN"] = "PROBE_NO_TOKEN"
os.environ["ADMIN_TELEGRAM_ID"] = "1"
os.environ["CHANNEL_ID"] = "PROBE_NO_CHANNEL"

from config import load_config
from market_research import compare_candidate
from postcard import build_minimal_post

TEST_QUERIES = ("наушники беспроводные", "миска для животных", "набор специй")


async def main() -> None:
    cfg = load_config()
    print("MARKETPLACE_SOURCES:", cfg.marketplace_sources)
    print("MIN_REAL_DISCOUNT_PCT:", cfg.min_real_discount_pct, "| MIN_RATING:", cfg.min_rating)
    for query in TEST_QUERIES:
        check = await compare_candidate(query, cfg)
        print(f"\n=== {query} ===")
        print("complete:", check.complete, "| sources_ok:", check.sources_ok)
        print("outcomes:", check.outcomes)
        print("prices: ЯМ", check.ym_price, "| WB", check.wb_price, "| Ozon", check.ozon_price,
              "| выгода", check.discount_pct, "%")
        print("rating:", check.rating, "| оценок:", check.rating_count, "| title:", check.title[:70])
        print("ok:", check.ok, "| reason:", check.reason)
        # Пример карточки генерируется реальным кодом шаблона (ссылка-заглушка, не публикация)
        card = build_minimal_post(
            {
                "title": check.title,
                "price": check.ym_price,
                "wb_price": check.wb_price,
                "ozon_price": check.ozon_price,
                "rating": check.rating,
                "reviews_count": check.rating_count,
            },
            "https://market.yandex.ru/cc/EXAMPLE",
            "EXAMPLEERID",
            cfg.ad_label_template,
            cfg.ad_label_no_erid,
            show_ad_footer=cfg.show_ad_footer,
        )
        print("card:\n" + card)


if __name__ == "__main__":
    asyncio.run(main())
