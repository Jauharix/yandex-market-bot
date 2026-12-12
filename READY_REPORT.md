# READY_REPORT — yandex-market-bot (ветка `deploy/server`)

Обновлено: 2026-12-12 (MSK). Режим: автономная ночная подготовка + ночная разработка, без уточняющих вопросов, без субагентов, без запуска боевых контейнеров, без вывода секретов.

## 0. Статус gate

- Явного «ОК» на запуск **нет**. `docker compose up` **не выполнялся**, контейнер `yanmarket-bot` **не создан**, публикаций в каналы **не было**, финансовых операций **не было**, другие проекты не тронуты.
- `docker compose build` выполнен (прямо разрешён заданием). Все проверки — одноразовые `docker compose run --rm --no-deps --entrypoint ...` с подменой entrypoint: `bot.py` ни разу не запускался, polling не начинался.
- Итог: код, конфиг, образ и 64 теста готовы; для реального старта по-прежнему нужны `.env` с реальными значениями и «ОК». Ollama **больше не является блокером** (есть OpenAI-совместимый API и шаблонный фолбэк).

## 1. Что реализовано за вторую ночь (по MONETIZATION_AND_MVP_PLAN.md, разд. 2)

| Пункт задания | Реализация |
|---|---|
| 1. OpenAI-совместимый API вместо Ollama | `config.py`: `LLM_PROVIDER` (`auto`/`openai_compat`/`ollama`), `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_TIMEOUT`, `LLM_TEMPERATURE`, `LLM_JSON_MODE`, `LLM_ENABLE_FALLBACK`. `llm.py`: `OpenAICompatClient` (POST `<base>/chat/completions`, `Authorization: Bearer`, `response_format: {"type":"json_object"}`, разбор `choices[0].message.content`), `LLMClient` (цепочка провайдеров), `build_llm_client()`. **Только httpx, openai SDK не добавлялся** (по аудиту `deploy/server/READY_REPORT.md`), модель по умолчанию `hy4-flash`. Ollama сохранена как опциональный фолбэк (`OllamaClient`, `/api/chat`). |
| 2. Жёсткая защита комиссии | `monetization.py`: `check_monetization()` (непустая ссылка ≠ исходной, хост Яндекс Маркета, партнёрский маркер `erid`/`clid`/`utm`/`ref` или короткий `/cc/`/`ya.cc`, ссылка реально есть в тексте, маркировка рекламы), `block_unmonetized()` → статус `blocked_no_affiliate` + алерт админу с причиной. Вызывается в `publishing.publish_post()` (кнопка «Опубликовать сейчас») и в `process_scheduled_queue()` (отложенная очередь). Кнопка `link:<id>` + FSM `wait_fix_link` для ввода готовой ссылки с пересборкой `post_text` (`replace_affiliate_url`). Дополнительно: `YandexAffiliateClient.create_link()` отклоняет ответ API без ссылки/маркера. |
| 3. Остальные улучшения воронки (Y1/Y3) | **Y1** — 4 шаблона продающих карточек с ценой/скидкой/вознаграждением/остатком (`build_template_post`, `build_template_content`), `generate_or_template()` в `bot.py`: при недоступности всех LLM черновик всё равно создаётся, в шапке предпросмотра «⚙️ шаблон». **Y3** — ретраи LLM/API (`_post_json`, `_get_payload`: сетевые ошибки, 429, 5xx, `API_RETRY_ATTEMPTS`/`API_RETRY_BACKOFF_SECONDS`), ретраи очереди 5/15/60 мин с `retry_count`/`next_attempt_at` и переходом в `failed` + алерт, единая `notify_admin()` (+ `ALERTS_CHAT_ID`), ежедневный дайджест в 21:00 по `TIMEZONE` и `/digest`, уведомления об ошибках API Яндекса, LLM, канала, блокировках, новых черновиках и публикациях. Улучшена дедупликация: `normalize_market_url` убирает трекинг-параметры, фрагмент, регистр хоста и завершающий слэш. |
| 4. Тесты, сборка, коммит, отчёт | `tests/` (9 файлов, **68 тестов**), `requirements-dev.txt`, `pytest.ini`, `README.md`, этот отчёт. Образ пересобран, тесты и проверки прогнаны **внутри контейнера**. |

Новые модули: `alerts.py`, `monetization.py`, `publishing.py`, `digest.py`; переписаны `config.py`, `llm.py`, `db.py`; точечно обновлены `bot.py`, `yandex_affiliate.py`, `Dockerfile`, `.env.example`, `.env`, `README.md`, `deploy/server/.env.opencode.example`.

## 2. Архитектура и трассировка конфигурации

- Приложение: aiogram 3.x, **Telegram long polling** + `AsyncIOScheduler` (тик 60 с для очереди, cron-джоба дайджеста). Веб-сервера/порта/health-роутов по-прежнему **нет** → `127.0.0.1:8087` не биндится (порт свободен).
- Хранилище: `sqlite3`, `Database(config.db_path)`, таблица `posts`. Миграция `init_db()` добавляет **только недостающие** столбцы (`retry_count`, `next_attempt_at`, `blocked_reason` и остальные) через `PRAGMA table_info` + `ALTER TABLE ADD COLUMN`; файл БД не пересоздаётся и не удаляется. `get_due_queued_posts()` учитывает `next_attempt_at`; `get_digest_stats()` считает сводку.
- `config.py` → `load_dotenv()` + `os.getenv`: единственный источник значений приложения — окружение процесса. `.env` в образ **не копируется** (`.dockerignore`), значения приходят из `env_file: .env` и `environment:` compose. Раздвоенного конфиг-стека и вложенных `data/.env` нет.
- `DB_PATH=/app/data/yanmarket.db` → bind `./data:/app/data` → хост `~/projects/yandex-market-bot/data/yanmarket.db`. `ZoneInfo("Europe/Moscow")` внутри образа работает.
- **Цепочка LLM**: `LLMClient` строит порядок по `LLM_PROVIDER` (`auto` = openai_compat при заполненных ключах, иначе Ollama), отбрасывает не настроенных, при `LLM_ENABLE_FALLBACK=false` оставляет одного; при ошибке первого пробует второго, если все упали — `LLMError`, который `generate_or_template()` превращает в шаблонный черновик. Текущая конфигурация сервера (`LLM_BASE_URL`/`LLM_API_KEY` пусты, Ollama отсутствует) → цепочка `Ollama`, фактически текст по шаблону; при заполнении `LLM_BASE_URL` и `LLM_API_KEY` (`LLM_PROVIDER=auto` переключится сам) основной становится OpenAI-совместимый API (OpenCode Go `https://opencode.ai/zen/go/v1`), модель по умолчанию `hy4-flash`, Ollama остаётся фолбэком. `DEFAULT_OPENAI_MODEL` в `config.py` задаёт дефолт, если `LLM_MODEL` не указан.
- **Публикация**: `cb_publish_now` → `publishing.publish_post()`; `process_scheduled_queue()` → проверка `check_monetization()` → `send_post_content()` → статус `published` или ретрай/`failed`. Отправка в канал физически возможна только после прохождения guard.

## 3. Безопасность, секреты, зависимости

- `.env`: 31 ключ. Санитизированный статус чувствительных: `BOT_TOKEN` `<пусто>`, `ADMIN_TELEGRAM_ID` `<пусто>`, `CHANNEL_ID` `<пусто>`, `LLM_API_KEY` `<пусто>`, `YANDEX_API_TOKEN` `<пусто>`, `ALERTS_CHAT_ID` `<пусто>`. Несекретные значения: `LLM_PROVIDER=auto`, `LLM_MODEL=hy4-flash` (модель по умолчанию), `LLM_TIMEOUT=60`, `LLM_JSON_MODE=true`, `LLM_ENABLE_FALLBACK=true`, `API_RETRY_ATTEMPTS=3`, `API_RETRY_BACKOFF_SECONDS=1`, `QUEUE_RETRY_DELAYS_MINUTES=5,15,60`, `DAILY_DIGEST_HOUR=21`, `TIMEZONE=Europe/Moscow`, `DB_PATH=/app/data/yanmarket.db`, `OLLAMA_URL=http://host.docker.internal:11434` и др. `.env` — `600 deploy:deploy`, gitignored.
- Ключей с правом вывода средств **нет** (скан имён по `withdraw|payout|transfer|private_key|seed|mnemonic|wallet|card|crypto|qiwi|yoomoney|payment|cash|money` — пусто). `LLM_API_KEY` — ключ генерации текста (Bearer), `YANDEX_API_TOKEN` — OAuth генерации партнёрской ссылки, `BOT_TOKEN` — доступ к админ-боту и публикации в канал; ни один не даёт вывода средств. Денежных переводов, заказов и платежей код не выполняет.
- Ключ нигде не попадает в тексты ошибок/логи: `OpenAICompatClient` кладёт его только в заголовок `Authorization`, `_post_json` не печатает заголовки; тест `test_openai_compat_never_leaks_api_key_in_errors` это проверяет. Плейсхолдеры `replace_with_your_bot_token` / `@your_channel_username` остались только в `.env.example`.
- Зависимости: `aiogram>=3.13,<4`, `httpx>=0.27,<1`, `python-dotenv>=1.0.1,<2`, `APScheduler>=3.10.4,<4`; dev: `pytest>=8,<10`, `pytest-asyncio>=0.23,<2`. Разрешилось: `aiogram 3.34.0`, `httpx 0.29.0`, `python-dotenv 1.2.4`, `APScheduler 3.11.3`, `pytest 9.2.0`, `pytest-asyncio 1.5.0` (+ `aiohttp 3.14.5`, `pydantic 2.14.4`, `tzlocal 5.4.5`). `pip check` → `No broken requirements found`. Риск: диапазоны, а не фиксации; перед продом можно зафиксировать `pip freeze`.
- `git check-ignore`: `.env`, `data/.env`, `*.db`, `__pycache__`, `.venv/` — IGNORED; `.env.example` — TRACKED. `.gitignore` дополнен сессиями/кэшами/логами/WAL-SHM. `.dockerignore` исключает `.git`, `.env`, БД, кэши, `READY_REPORT.md` — проверено внутри образа: `find /app -name .env -o -name '*.db'` пусто.

## 4. Адаптация под сервер (простейший рабочий вариант)

- PostgreSQL/Redis/`app_net` **не нужны** (SQLite + APScheduler): БД `yandex_market` не создавалась, `REDIS_DB=2` не задавался, shared-сервисы не тронуты. В compose только стандартная сеть проекта (неявно).
- `Dockerfile`: `python:3.11-slim`, `COPY requirements*.txt ./` + установка prod и dev-зависимостей, `COPY . ./` (безопасность обеспечивает `.dockerignore`), `chown 1000:1000 /app/data`, `USER 1000:1000` под владельца `./data`. Проверено в образе: `uid=1000 gid=1000`, `/app/data` `1000:1000`, `WRITE_OK`.
- `docker-compose.yml`: **`environment.OLLAMA_URL` удалён по аудиту** (`deploy/server/READY_REPORT.md`, п. 5.3) — строка перекрывала `.env`. Теперь `OLLAMA_URL` и все `LLM_*` приходят авторитетно из `env_file: .env`; в `environment:` остался только `DB_PATH` (совпадает со значением `.env`), `extra_hosts` host-gateway и `volumes: ./data:/app/data` не менялись, `ports:` отсутствует. `docker compose config -q` → OK, разрешённый `OLLAMA_URL` = `http://host.docker.internal:11434` (из `.env`), `LLM_MODEL` = `hy4-flash`.

## 5. Сборка, тесты и проверки (фактические результаты)

- `docker compose build` → успех, образ `yandex-market-bot-yanmarket-bot:latest` (пересобран с dev-зависимостями и тестами). Штатные предупреждения pip про root и новую версию pip — не влияют (дальше uid 1000).
- `docker compose run --rm --no-deps --entrypoint pytest yanmarket-bot -q` → **68 passed, 0 failed**. Состав: `test_affiliate.py` (15), `test_alerts_digest.py` (4), `test_config.py` (6), `test_db.py` (7), `test_monetization.py` (14), `test_openai_compat.py` (12), `test_publishing.py` (3), `test_queue.py` (3), `test_server_contract.py` (4).
- Покрытие ключевых сценариев: мок OpenAI-совместимого API через `httpx.MockTransport` (форма запроса, Bearer, `response_format`, ретраи 500/429, сброс неподдерживаемого `response_format`, отсутствие утечки ключа, `<think>`/markdown), фолбэк OpenAI → Ollama, шаблонный фолбэк, **блокировка «голой» ссылки** (3+ кейса: `-`, помеченный текст без ссылки, ссылка без маркера, чужой хост, без маркировки), короткие `ya.cc`/`/cc/` позитивные кейсы, замена ссылки, ретраи API Яндекса и отклонение ответа без маркера, дедупликация, миграция БД, выборка очереди с `next_attempt_at`, **3 ретрая очереди → failed**, публикация и алерты, дайджест, конфиг.
- Дополнительно в контейнере: импорты всех модулей (`IMPORTS_OK`), `pip check` OK, `load_config()` → `provider=auto`, `openai_compat_configured=False`, `LLM chain: Ollama`, `retries=3`, `queue delays=(5,15,60)`, `digest hour=21`; `docker compose config -q` OK; `.env` и БД внутри образа отсутствуют.
- `docker ps -a`: боевой контейнер `yanmarket-bot` отсутствует. `dropship-bot`, `shared-postgres`, `shared-redis` работали всё время и не изменялись. В ходе прогонов сторонними процессами на сервере появлялись контейнеры других проектов — к этой задаче отношения не имеют, не трогались. Сеть `yandex-market-bot_default` создана compose автоматически при одноразовых прогонах, оставлена как есть; `app_net`/firewall не менялись.

## 6. Что нужно для запуска (ресурсы)

1. `.env` (`600`, gitignored): заполнить `BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `CHANNEL_ID`; для генерации ссылок через API — `YANDEX_API_TOKEN` + `YANDEX_PLACE_ID`/`YANDEX_CLID`.
2. **LLM (на выбор)**: OpenAI-совместимый API — `LLM_PROVIDER=openai_compat`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` (пример для OpenCode Go — `deploy/server/.env.opencode.example`); либо локальная Ollama + `qwen3:14b` (не обязательна); либо ничего — сработает шаблонный фолбэк. Ключ в git и в отчёты не попадает.
3. Исходящий HTTPS к `api.telegram.org`, `market.yandex.ru`, `api.content.market.yandex.ru` и (при OpenAI-совместимом провайдере) к его базовому URL; бот с правами администратора в целевом канале.
4. Хост-папка `./data` (`deploy:deploy`) под `yanmarket.db`; БД и таблица создадутся при старте, миграция добавит новые столбцы при необходимости.
5. `docker compose up -d` после «ОК» — единственная команда запуска. `127.0.0.1:8087`, shared-postgres/redis и Ollama **не требуются**.

## 7. Блокеры и риски

- **Б-1 (блокер старта, сохраняется)**: `BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `CHANNEL_ID` пусты → `load_config()` бросит `ValueError` при старте. Сделано намеренно. Требуется заполнение администратором.
- **Б-2 (снят)**: Ollama больше не единственная точка отказа — есть OpenAI-совместимый провайдер, фолбэк на Ollama и шаблонный текст; черновик создаётся при любом состоянии LLM.
- **Б-3 (проверка перед стартом)**: права бота-администратора в канале; при отказе канала теперь ретраи 5/15/60 мин и алерт, а не вечный `failed`.
- **Б-4 (новый, по дизайну)**: без валидной партнёрской ссылки пост **не публикуется** — статус `blocked_no_affiliate`, алерт с причиной, кнопка ввода ссылки. Это и есть требуемая защита комиссии, но администратору нужно вводить готовую ссылку из кабинета Дистрибуции (ручной фолбэк при пустом `YANDEX_API_TOKEN`).
- **Р-1**: `restart: unless-stopped` — после «ОК» контейнер сам поднимется при перезагрузке демона.
- **Р-2**: при старте APScheduler включается сразу; посты в `queued` с наступившим `scheduled_at` уйдут в канал в течение минуты (но только прошедшие guard). Сейчас `data/` пуста, БД нет.
- **Р-3**: версии зависимостей не зафиксированы; `pip`-warning про `/.cache/pip` под uid 1000 безвреден; в образе лежат dev-зависимости и тесты (~небольшое увеличение размера) — осознанный компромисс ради запуска тестов внутри контейнера.
- **Р-4**: `/digest`, `/queue`, `/history` показывают статусы `blocked_no_affiliate`, `retry_count`, `next_attempt_at`, причину блокировки.

## 8. План на утро

1. Заполнить `.env` (п. 6.1) и, при желании, ключи LLM-провайдера (п. 6.2) — можно до «ОК».
2. Проверить права бота в канале и при необходимости зафиксировать версии зависимостей.
3. Дать «ОК» → `docker compose up -d` (ветка `deploy/server`, образ собран).
4. Проверить `docker compose ps`, санитизированные логи (счётчик `ERROR|Traceback|Exception|CRITICAL`), `pragma integrity_check` БД, `/start`, создание черновика и предпросмотр; убедиться, что публикация без партнёрской ссылки блокируется с алертом.
5. Только после отдельного «ОК» — прод/LIVE и реальные публикации в канал; сейчас их не было.

**Gate status: ожидание «ОК». Образ пересобран, 68 тестов зелёные внутри контейнера, боевой контейнер не создан, публикации и финансовые операции не производились.**

## 9. Историческая справка (закрыто)

Разд. 10 прежней версии отчёта описывал не применённый «патч-конфиг OpenCode Go»: `llm.py` был жёстко завязан на Ollama `/api/chat`, требовался патч и удаление строки `environment.OLLAMA_URL` в compose. **Патч реализован в этой ветке**: появились `LLM_*` ключи и `OpenAICompatClient` (только httpx, без openai SDK), модель по умолчанию `hy4-flash`, строка `environment.OLLAMA_URL` из compose удалена (п. 5.3 аудита), `env_file: .env` теперь авторитетен; `deploy/server/.env.opencode.example` переписан под новый интерфейс, `DB_PATH`/`extra_hosts`/`volumes` оставлены как в аудите. Блокер Б-2 закрыт; контракт зафиксирован тестами `test_server_contract.py`.
