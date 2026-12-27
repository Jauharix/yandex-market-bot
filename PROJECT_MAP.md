# PROJECT_MAP: yandex-market-bot (Волна 1, Telegram long polling)
Статус: ветка deploy/server, 68 passed; старт после 3 ключей и «ОК».

## Структура
- bot.py — точка входа (aiogram + APScheduler), CMD ["python", "bot.py"]
- config.py — Settings, OLLAMA_*/LLM_*, DATA_DIR; llm.py, db.py, scraper.py, yandex_affiliate.py, web/
- tests/ — 13 тест-файлов; tools/probe_prices.py
- vendor/ru-marketplace-mcp — in-process MCP-коннектор цен ЯМ/WB/Ozon (задача T4)
- deploy/server/ — .env.opencode.example, READY_REPORT.md (патч-конфиг OpenCode Go)
- data/ — yanmarket.db, .env, lots.json, сканы

## Ключевые конфиги
- .env (gitignored), .env.example; нужны BOT_TOKEN, ADMIN_TELEGRAM_ID, CHANNEL_ID
- OLLAMA_URL/OLLAMA_MODEL/OLLAMA_TIMEOUT или LLM_*; OPENCODE_GO_API_KEY задан в ~/.hermes/.env
- compose: env_file .env, DB_PATH=/app/data/yanmarket.db, volume ./data, без проброса портов
- requirements.txt — aiogram, httpx, python-dotenv, APScheduler
- requirements-dev.txt — ru-marketplace-mcp==3.0.1, pytest, pytest-asyncio

## Команды
- docker compose config -q
- pytest (в одноразовом контейнере) → 68 passed / 0 failed
- pytest.ini: asyncio_mode=auto, testpaths=tests, addopts -q
- python bot.py (локально через venv); docker compose build / up -d — только после «ОК»
- Проверка T4: tests/test_openai_compat.py, test_market_research.py, test_publishing.py

## Важно
- Патч OpenCode Go (httpx, hy4-flash) подготовлен, но не применён; локальная Ollama ~10 ГБ не нужна
- Жёсткий фильтр check_monetization блокирует пост без партнёрской ссылки/маркера
