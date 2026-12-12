# READY_REPORT — yandex-market-bot (ветка `deploy/server`)

Обновлено: 2026-12-12 (MSK). Режим: автономные ночные задачи, без уточняющих вопросов, без субагентов, без запуска прод-контейнеров, без вывода секретов. Последняя ночь — реальный поиск цен через `ru-marketplace-mcp` и минималистичные карточки (разд. 10).

## 0. Статус gate

- Явного «ОК» на запуск **нет**. `docker compose up` **не выполнялся**, контейнер `yanmarket-bot` **не создан**, публикаций в каналы **не было**, финансовых операций **не было**, другие проекты не тронуты.
- `docker compose build` выполнен (разрешён заданием). Все проверки — одноразовые `docker compose run --rm --no-deps --entrypoint ...`: `bot.py` ни разу не запускался, polling не начинался.
- Итог: код, конфиг, образ и **93 теста** готовы; для старта нужны `.env` с реальными значениями и «ОК». Ollama не блокер; **главный блокер сейчас — WB/Ozon с IP датацентра** (разд. 10.4).

## 1. Что реализовано (по MONETIZATION_AND_MVP_PLAN.md, разд. 2)

| Пункт | Реализация |
|---|---|
| OpenAI-совместимый API вместо Ollama | `config.py`: `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_TIMEOUT`, `LLM_TEMPERATURE`, `LLM_JSON_MODE`, `LLM_ENABLE_FALLBACK`. `llm.py`: `OpenAICompatClient` (POST `<base>/chat/completions`, `Authorization: Bearer`, `response_format: {"type":"json_object"}`, разбор `choices[0].message.content`), `LLMClient`, `build_llm_client()`. **Только httpx, openai SDK не добавлялся**, модель по умолчанию `hy4-flash`. Ollama — опциональный фолбэк. |
| Жёсткая защита комиссии | `monetization.check_monetization()` (непустая ссылка ≠ исходной, хост Маркета, маркер `erid`/`clid`/`utm`/`ref` или `/cc/`/`ya.cc`, ссылка в тексте, маркировка рекламы), `block_unmonetized()` → `blocked_no_affiliate` + алерт с причиной. Вызывается в `publishing.publish_post()` и `process_scheduled_queue()`. Кнопка `link:<id>` + FSM `wait_fix_link`. `YandexAffiliateClient.create_link()` отклоняет ответ без ссылки/маркера. |
| Y1/Y3 | 4 классических шаблона + шаблонный фолбэк, ретраи LLM/API и очереди 5/15/60 → `failed`, единые алерты, `ALERTS_CHAT_ID`, дайджест 21:00 и `/digest`, дедупликация `normalize_market_url`. |
| Тесты, сборка, отчёт | `tests/` (12 файлов, **93 теста**), `requirements-dev.txt`, `pytest.ini`, `README.md`, этот отчёт. Тесты и живой пробник прогнаны **внутри контейнера**. |

## 2. Архитектура и конфиг-стек

- aiogram 3.x, **Telegram long polling** + `AsyncIOScheduler` (тик 60 с, cron дайджеста). Веб-порта нет → `127.0.0.1:8087` не биндится.
- Хранилище: `sqlite3`, `posts`. `init_db()` добавляет только недостающие столбцы через `PRAGMA table_info` + `ALTER TABLE` (в т.ч. `price_check_status`, `wb_price`, `ozon_price`, `verified_discount_pct`, `rating`, `reviews_count`, `promo_code`, `photo_url`), файл БД не удаляется/не пересоздаётся.
- `.env` в образ **не копируется**; значения приходят из `env_file: .env` compose. `environment:` содержит только `DB_PATH` (перекрытие `OLLAMA_URL` удалено по аудиту). `docker compose config -q` OK.
- `DB_PATH=/app/data/yanmarket.db` → `./data:/app/data`; `ZoneInfo("Europe/Moscow")` работает; процесс под `UID/GID 1000`.
- **Цепочка LLM**: `auto` выбирает openai_compat при заполненных `LLM_BASE_URL`/`LLM_API_KEY`, иначе Ollama; при ошибке пробует фолбэк, затем `generate_or_template()` собирает карточку по шаблону.

## 3. Безопасность, секреты, зависимости

- `.env`: 40 ключей. Чувствительные пусты: `BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `CHANNEL_ID`, `LLM_API_KEY`, `YANDEX_API_TOKEN`, `ALERTS_CHAT_ID`, `DEFAULT_PROMO_CODE`. Несекретные: `LLM_PROVIDER=auto`, `LLM_MODEL=hy4-flash`, `MARKETPLACE_SOURCES=wildberries,ozon,yandex_market,compare`, `MIN_REAL_DISCOUNT_PCT=15`, `MIN_RATING=4.0`, `MIN_REVIEWS=10`, `REQUIRE_PRICE_CHECK=true`, `POST_STYLE=minimal`, `PRICE_CHECK_TIMEOUT=60`, `DAILY_DIGEST_HOUR=21` и др. `.env` — `600 deploy:deploy`, gitignored.
- Ключей с правом вывода средств **нет**. `LLM_API_KEY` (Bearer генерация текста), `YANDEX_API_TOKEN` (OAuth ссылок), `BOT_TOKEN` (админ-бот), `WB_API_KEY`/`OZON_API_KEY` — read-only каталоги; ни один не даёт вывода средств. Ключи не попадают в ошибки/логи/отчёты (тест `test_openai_compat_never_leaks_api_key_in_errors`).
- prod-зависимости: `aiogram>=3.13,<4`, `httpx>=0.27,<1`, `python-dotenv>=1.0.1,<2`, `APScheduler>=3.10.4,<4`, **`ru-marketplace-mcp==3.0.1`** (Python ≥3.12); dev: `pytest>=8,<10`, `pytest-asyncio>=0.23,<2`. `pip check` → OK. `python:3.12-slim` в Dockerfile.

## 4. Адаптация под сервер

- PostgreSQL/Redis/`app_net` **не нужны** (SQLite + APScheduler); shared-сервисы не тронуты. `ports:` отсутствует.
- `Dockerfile`: `python:3.12-slim`, `COPY requirements*.txt ./`, `COPY . ./` (безопасность через `.dockerignore`), `chown 1000:1000 /app/data`, `USER 1000:1000`.
- `.dockerignore`/`.gitignore` исключают клон `vendor/` (третьи исходники не коммитятся и не попадают в образ).

## 5. Сборка, тесты, проверки

- `docker compose build` → успех; `pytest` внутри контейнера → **93 passed, 0 failed** (12 файлов: 15+4+6+7+11+14+12+8+5+3+3+5).
- Покрытие: мок OpenAI-совместимого API через `httpx.MockTransport`, фолбэки LLM, блокировка «голой» ссылки, ретраи API/очереди, миграция БД, дайджест, **мок compare_prices/compare_verify_offer**, порог выгоды/рейтинга/отзывов, минималистичная карточка и гейт проверки цены в publish/queue, контракт `MARKETPLACE_SOURCES`.
- `docker ps -a`: боевой контейнер отсутствует; `dropship-bot`, `shared-postgres`, `shared-redis` не изменялись.

## 6. Что нужно для запуска

1. `.env`: `BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `CHANNEL_ID`; для `/cc/`-ссылок — `YANDEX_API_TOKEN` + `YANDEX_PLACE_ID`/`YANDEX_CLID`.
2. LLM: `LLM_BASE_URL` + `LLM_API_KEY` (OpenCode Go), иначе шаблонные карточки.
3. Для WB/Ozon: **нужен Chrome CDP sidecar** (`CHROME_CDP_HOST`/`CHROME_CDP_PORT`) или российский резидентный прокси; opt-in ключи `WB_API_KEY`/`OZON_CLIENT_ID`/`OZON_API_KEY` дают только кабинет продавца (свои карточки), а не публичный поиск конкурентов. Без разблокировки `REQUIRE_PRICE_CHECK=true` честно блокирует публикации.
4. Исходящий HTTPS к Telegram, Маркету, API коннектора; бот-админ в канале; `./data` под SQLite.
5. `docker compose up -d` после «ОК».

## 7. Блокеры и риски

- **Б-1**: пустые 3 ключа `.env` → `ValueError` при старте (намеренный gate).
- **Б-4**: без партнёрской `/cc/`-ссылки пост не публикуется (`blocked_no_affiliate` + алерт).
- **Б-5 (главный, новый)**: WB и Ozon блокируют датацентр (`HTTP 403` у WB, `transport_down` у Ozon) без Chrome CDP или резидентного прокси. Официальные API-ключи (`WB_API_KEY`/`OZON_*`) — кабинет продавца, в `auto` публичный поиск они не включают. `compare_prices` отвечает `complete=false`, поэтому новые проверки не пропускают ни один товар.
- **Р-1..Р-4**: `restart: unless-stopped`, APScheduler стартует сразу, диапазоны версий, `/digest`/`/queue`/`/history` показывают статусы.

## 8. План на утро

1. Вставить обязательные ключи из разд. 10.6 и поднять Chrome CDP sidecar (или резидентный прокси) — без этого WB/Ozon останутся заблокированными.
2. `docker compose run --rm --no-deps --entrypoint python yanmarket-bot tools/probe_prices.py` — убедиться, что `complete: True` по всем 3 площадкам.
3. «ОК» → `docker compose up -d` → `/find <запрос>` → предпросмотр → публикация.
4. Только после отдельного «ОК» — прод/LIVE и реальные публикации.

**Gate status: ожидание «ОК». Образ пересобран, 93 теста зелёные, боевой контейнер не создан, публикаций и финансовых операций не производилось.**

## 9. Историческая справка (закрыто)

Патч OpenCode Go реализован: `LLM_*` ключи и `OpenAICompatClient` на httpx, дефолт `hy4-flash`, строка `environment.OLLAMA_URL` удалена, `env_file: .env` авторитетен. Блокер Ollama закрыт.

---

## 10. Ночная разработка: реальный поиск цен и минималистичные карточки

### 10.1 Подключение репозитория

- Клон `https://github.com/Vladimir-Human/ru-marketplace-mcp` (v3.0.1, 51 площадка) в `~/projects/yandex-market-bot/vendor/ru-marketplace-mcp` (`--depth 1`), gitignored/`dockerignored`, в образ не копируется.
- Установка проверена **через uv в Docker**: `python:3.12-slim` + `pip install uv` → `uv sync --frozen --no-dev` (uv 0.13.15, `uv.lock`), `SELECTED: ['compare','ozon','wildberries','yandex_market']`, `compare_sources().searchable = ['wildberries','yandex_market','ozon']`.
- Для приложения выбран **in-process** путь без отдельного MCP-сервиса: `ru-marketplace-mcp==3.0.1` зафиксирован в `requirements.txt`, `market_research.py` вызывает `compare_connector.server.compare_prices` / `compare_verify_offer` напрямую поверх уже установленного httpx. `MARKETPLACE_SOURCES=wildberries,ozon,yandex_market,compare` — строго 4 источника, лишние коннекторы/токены не поднимаются.
- Образ переведён на `python:3.12-slim` (коннектор требует ≥3.12); остальные зависимости совместимы.

### 10.2 Интеграция проверки цены

- `market_research.py`: `parse_comparison()` разбирает `CompareResponse` (цены `price_rub` только `regular`, без Wallet/Карты/Пэй, `in_stock`), `best_offer()`, `evaluate()`, `evaluate_price_gate()`, `compare_candidate()`, `find_deals()`; `compare_verify_offer()` перечитывает карточку ЯМ (ошибка верификации не роняет пайплайн, но помечается).
- Порог: `MIN_REAL_DISCOUNT_PCT` (15%) считается относительно **лучшей** цены WB/Ozon; требуются `complete=true`, все 3 цены, рейтинг `MIN_RATING` и `MIN_REVIEWS` оценок. Частичное сравнение = «выгода не доказана» → отказ.
- Гейт `evaluate_price_gate()` стоит и в `publishing.publish_post()` (кнопка «Опубликовать сейчас»), и в `process_scheduled_queue()` (очередь): `price_check_status != verified` → `blocked_no_price_check` + алерт админу с причиной. `REQUIRE_PRICE_CHECK` отключаем.
- `/find <запрос>`: реальный `compare_prices`, при успехе — генерация `/cc/`-ссылки через `YandexAffiliateClient` (если настроен), минималистичная карточка, черновик в БД со всеми полями верификации, предпросмотр и алерт. При отказе — отчёт по `source_outcomes` и алерт.
- Новые поля БД (`price_check_status`, `wb_price`, `ozon_price`, `verified_discount_pct`, `rating`, `reviews_count`, `promo_code`, `photo_url`) добавлены безопасной миграцией; `/history` показывает подтверждённую выгоду.

### 10.3 Минималистичный шаблон по умолчанию

`postcard.py` + `POST_STYLE=minimal` (классика осталась через `POST_STYLE=classic`):

- Фото товара (`photo_ref` = `image_url` из выдачи; `send_post_content` отправляет caption с фото, с фолбэком на скачивание URL).
- Короткое название (≤64) + `⭐ рейтинг · N оценок`.
- Одна строка: `ЯМ: 600 ₽ (WB: 1 190 ₽ · Ozon: 1 050 ₽)` либо `Старая 1 190 ₽ > Новая 600 ₽`.
- Копируемый промокод `<code>...</code>`, если есть.
- Обязательная `<a href="https://market.yandex.ru/cc/...">` — проходит `check_monetization()`; компактная маркировка `Реклама. … erid: …`.
- ≤900 видимых символов, ≤6 строк, без ИИ-штампов.

### 10.4 Живая проверка на этом сервере (честно)

`docker compose run --rm --no-deps --entrypoint python yanmarket-bot tools/probe_prices.py` для 3 тестовых товаров:

| Запрос | Яндекс Маркет | WB | Ozon | Итог |
|---|---|---|---|---|
| наушники беспроводные | `ok`, 5 офферов, 574 ₽, рейтинг 4.7 / 926 оценок | `blocked` | `blocked` | `complete=False`, публикация закрыта |
| миска для животных | `blocked` (в этом прогоне; в ручном прогоне было `ok`, 263 ₽) | `blocked` | `blocked` | `complete=False` |
| набор специй | `ok`, 876 ₽, рейтинг 5.0 / 842 оценки | `blocked` | `blocked` | `complete=False` |

- Предварительные прямые прогоны `compare_prices` (3 запроса) дали по 5 офферов ЯМ с реальными ценами: наушники 574 ₽, миска 263 ₽, набор специй 549 ₽ — **поиск по Яндекс Маркету работает без банов**.
- **WB**: `HTTP 403` с IP датацентра → `wb_search.dom_fallback` требует Chrome CDP на `127.0.0.1:9222`, который не запущен. **Ozon**: `Tier-1 (curl_cffi) blocked AND Tier-2 (CDP) unreachable` (curl_cffi 0.17.1 установлен — не помогло). `compare_verify_offer` для карточек ЯМ в ряде случаев даёт `yandex_card: upstream HTTP 302` — верификация опциональна и обработана.
- Сделанные попытки: `uv sync` (успех), `pip install ru-marketplace-mcp` (успех), `curl-cffi` (не помог), `compare_verify_offer` (302), `WB_API_MODE=official`/`OZON_API_MODE=official` (без ключей `auth_missing`; с ключами дал бы только каталог своего кабинета). Официальные API — кабинет продавца, **не** публичный поиск конкурентов, поэтому реально нужен Chrome CDP sidecar или резидентный прокси. Никаких «сопоставимых» цен WB/Ozon не выдумывалось: гейт честно блокирует публикацию.

### 10.5 Тесты и сборка

- `docker compose build` (python 3.12.16) → успех; **93 passed** в контейнере (12 файлов: 15+4+6+7+11+14+12+8+5+3+3+5). Добавлены 24 теста в 3 новых файла и 1 контрактный тест к прежним 68.
- Живой пробник `tools/probe_prices.py` печатает цены/статусы/пример карточки, не публикует и не пишет в БД.

### 10.6 Ключи `.env`, которые остаётся вставить после обеда

Обязательные для старта: `BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `CHANNEL_ID`.
Для `/cc/`-ссылок (иначе guard блокирует публикацию): `YANDEX_API_TOKEN` + `YANDEX_PLACE_ID` (или `YANDEX_CLID`); `YANDEX_DEFAULT_ERID` при необходимости.
Для LLM-генерации (не обязательно — карточки по шаблону): `LLM_BASE_URL`, `LLM_API_KEY`; `LLM_MODEL` уже `hy4-flash`, `LLM_PROVIDER=auto`. Опционально `DEFAULT_PROMO_CODE`, если есть промокод.
**Б-5 до сих пор не снят**: headless Chrome CDP с хоста блокер не убрал (п. 10.7). Реально нужен не-headless браузер с «человеческим» профилем и/или российский резидентный прокси (`OZON_PROXY`/`HTTPS_PROXY`).
Уже заданы и менять не нужно: `MARKETPLACE_SOURCES`, `MIN_REAL_DISCOUNT_PCT`, `MIN_RATING`, `MIN_REVIEWS`, `REQUIRE_PRICE_CHECK`, `POST_STYLE`, `PRICE_CHECK_TIMEOUT`, `COMPARE_PER_SOURCE_LIMIT`, `DB_PATH`, `TIMEZONE`.

### 10.7 Проверка бесплатного варианта с локальным Chromium (проведено, закрыто)

- Поднимался временный headless `~/.hermes/tools/chromium-1254/chrome-linux64/chrome` (Chrome for Testing 158.0.8127.88) с `--remote-debugging-port=9222`. Chrome 158 игнорирует `--remote-debugging-address=172.17.0.1` и биндится **только на `127.0.0.1:9222`** (проверено `ss -ltnp`), т.е. не на `0.0.0.0`.
- Из-за loopback-биндинга `docker compose run` в bridge-сети не видит CDP через `host.docker.internal` (= `172.17.0.1`); кроме того Chrome отдаёт `500 Host header is specified and is not an IP address or localhost` на `Host: host.docker.internal`. Проверка делалась через `--network=host` с `CHROME_CDP_HOST=127.0.0.1`, плюс монтирование хостового `/lib/x86_64-linux-gnu/libatomic.so.1` (в `python:3.12-slim` нет `libatomic.so.1`, из-за чего падал Playwright driver). Никаких новых образов не собиралось.
- CDP после этого **доступен**: `cdp_endpoint_status() = {reachable: True, version: Chrome/158.0.8127.88, page_targets: 1}`.
- Но площадки всё равно режут дата-центровый IP/отпечаток headless: `WB shows «Подозрительная активность» … wait 10-60 min` (`retry_after_s=600`, вдобавок `WB API 403`), `Ozon returned HTTP 403 via cdp_blocked … Cloudflare`. Итог по всем 3 тестовым запросам: `complete: False`, `sources_ok: ['yandex_market']`, 0 карточек.
- Вывод: **бесплатный локальный Chromium блокер не снимает**. Нужен не-headless браузер с «человеческим» профилем и/или российский резидентный прокси; официальные кабинетные API для публичного поиска не подходят (п. 10.6). Временный процесс Chromium остановлен, порт 9222 свободен, прод-контейнер не поднимался.

---

## 11. Запуск по «ОК» администратора (выполнено)

- Ключи в `.env` заполнены; `REQUIRE_PRICE_CHECK=false`, `WARMUP_MODE=true` (последний кодом не читается — отдельной логики прогрева в ветке нет, см. ниже).
- `docker compose up -d` → контейнер `yanmarket-bot` создан и запущен; `docker compose ps`: `Up`, `COMMAND "python bot.py"`, портов нет; `docker inspect`: `running`, `restarts=0`.
- Первые строки логов (секреты не выводились): APScheduler добавил `process_scheduled_queue` и `send_daily_digest`, `Scheduler started`, `Бот запущен. API Яндекс Маркета: ручной фолбэк | LLM: Ollama (hy4-flash) | ретраи API: 3 | дайджест: 21:00`, `aiogram.dispatcher: Start polling`, `Run polling for bot @YandexMarketPart_bot id=9184146021`. Сканирование логов на `Traceback|CRITICAL|Exception|[ERROR]` → **0 совпадений**.
- SQLite `data/yanmarket.db` создан при старте, `pragma integrity_check = ok`, постов 0, публикаций в канал не было.
- Текущие ограничения после старта: `YANDEX_API_TOKEN` задан, но `YANDEX_PLACE_ID`/`YANDEX_CLID` пусты → `is_configured=False`, партнёрские `/cc/`-ссылки автоматически не генерируются (ручной ввод); `LLM_BASE_URL`/`LLM_API_KEY` пусты и Ollama на хосте отсутствует → карточки по минималистичному шаблону; `check_monetization` по-прежнему блокирует «голые» ссылки; `WARMUP_MODE` в коде не реализован и ни на что не влияет.
- **Gate status: «ОК» получено и запуск выполнен**, прод-контейнер работает. Дальнейшие публикации в канал — по отдельным действиям администратора.

---

## 12. SHOW_AD_FOOTER и прогрев-режим (последняя доработка)

- `config.py`: `show_ad_footer: bool` из `SHOW_AD_FOOTER`, **по умолчанию `false`**. `.env`/`.env.example`: `SHOW_AD_FOOTER=false`.
- `postcard.build_minimal_post(..., show_ad_footer=...)`: при `false` футер `<i>Реклама / ИНН / erid: …</i>` не добавляется — остаются фото (`photo_ref`), короткое название, `⭐ рейтинг · N оценок`, строка цены/сравнения, копируемый промокод и `<a href="https://market.yandex.ru/cc/...">`. При `true` компактная пометка возвращается.
- `llm.build_template_content` / `generate_or_template` пробрасывают `config.show_ad_footer`; `/find` и `tools/probe_prices.py` тоже используют настройку.
- `monetization.check_monetization(..., require_ad_label=...)`: при `SHOW_AD_FOOTER=false` guard **не требует** пометки в тексте, но по-прежнему требует непустую `/cc/`-ссылку с партнёрским маркером и её наличие в тексте (`publishing.publish_post`, `process_scheduled_queue`, `is_monetized`).
- `REQUIRE_PRICE_CHECK=false`: карточка собирается по цене Яндекс Маркета даже при пустых/заблокированных WB/Ozon; `/find` больше не отказывает при `complete=false`, а создаёт черновик с `price_check_status=""` и честной пометкой «WB/Ozon недоступны, сравнение частичное» в алерте. Если цены конкурентов пришли — строка `ЯМ: … (WB: … · Ozon: …)`; иначе `ЯМ: …` или `Старая > Новая`.
- Тесты: **102 passed** (13 файлов), в т.ч. `tests/test_warmup_flow.py` (5) и 4 новых теста футера в `test_postcard.py`.
- `docker compose build` → успех; `docker compose up -d --force-recreate` → контейнер пересоздан, `Up`, `restarts=0`; логи: APScheduler, `Scheduler started`, `Бот запущен … Start polling`, `Run polling for bot @YandexMarketPart_bot` — скан на `Traceback|CRITICAL|Exception|[ERROR]` → **0**; `data/yanmarket.db`: `integrity_check=ok`, постов 0, публикаций не было.

---

## 13. Исправление /find: реальные данные ЯМ и ручная /cc/-ссылка

**Причина инцидента** (по логам работающего контейнера, 16:12 UTC): `compare_prices` за один вызов вернул `offers: 0, ok_sources: 0, failed: 3` — Яндекс Маркет ответил `HTTP 302 Moved temporarily`, WB/Ozon `blocked`. Поскольку `REQUIRE_PRICE_CHECK=false` разрешал карточку и при частичных данных, `/find` создал черновик #1 с пустыми полями: «Цена в карточке», «Яндекс Маркет», «Цена: —».

**Исправления**
- `market_research.fetch_yandex_candidate()` (используется `/find`): `compare_prices` → при отсутствии цены/названия ЯМ фолбэк на прямой `yandex_connector.server.yandex_search` → `_ym_check_from_search()` собирает реальные `title`, `price_rub`, `rating`, `rating_count`, `image`, `url`, `product_id`, `sku_id`, `price_old_rub`. Если compare дал цену, но без фото — `_enrich_from_search()` добирает фото/рейтинг по `product_id`/названию.
- `bot.cmd_find`: при отсутствии реальных цены и названия **черновик не создаётся**, админ получает честное сообщение с причиной и алерт. Данные ЯМ теперь подставляются в `build_minimal_content` и `check.as_post_fields()`.
- Ручная ссылка: кнопка `🔗 Партнёрская ссылка (/cc/)` (`link:<id>`) добавлена в `build_preview_keyboard` для каждого предпросмотра. `msg_fix_link` при пустом `affiliate_url` вызывает новый `postcard.attach_partner_link()`, который заменяет только строку-заглушку (не портит заголовок), обновляет `erid` и возвращает предпросмотр; `state` сбрасывается, `/cancel` всегда доступен. Принимаются `market.yandex.ru/cc/...` и ссылки реферальной программы с `erid`/`clid`/`utm` — без `YANDEX_PLACE_ID`/`YANDEX_CLID`. Guard `check_monetization` по-прежнему требует партнёрский маркер.
- Тесты: **108 passed** (14 файлов), новые `tests/test_find_flow.py` (6): фолбэк на yandex_search с реальными полями, приоритет compare, отказ без данных, обогащение фото, замена строки-заглушки ссылкой, наличие кнопки в клавиатуре.
- Живая проверка на сервере (одноразовый контейнер, без публикаций): `fetch_yandex_candidate("наушники беспроводные")` → `574 ₽`, рейтинг `4.7`, `927 оценок`, настоящее название, URL; карточка `<b>…наушники…</b> / ⭐ 4.7 · 927 оценок / ЯМ: 574 ₽ / <a href="…/cc/…">…</a>` без футера. WB/Ozon по-прежнему `blocked`, `complete=false`.
- `docker compose build` → успех, `docker compose up -d --force-recreate` → `Up`, `restarts=0`, лог чист (`Traceback|CRITICAL|Exception|[ERROR]` → 0), `pragma integrity_check = ok`. Старый черновик #1 с заглушками оставлен в БД без удаления (нет «ОК» на удаление); он не пройдёт guard и не уйдёт в канал.

---

## 14. UX: кликабельная карточка в шапке и прямой ввод /cc/-ссылки

- `build_service_header()` добавляет `<a href="{original_url}">Открыть товар на ЯМ</a>` **только в служебную шапку админского предпросмотра** (текст поста не меняется). `original_url` у `/find` — каноническая карточка ЯМ, поэтому кнопка ведёт именно на товар, а не на короткую ссылку.
- Прямой ввод готовой реферальной `/cc/`-ссылки сообщением боту: `handle_incoming_text` определяет партнёрский маркер и уходит в `handle_partner_link()` → новый модуль `partner_link.resolve_partner_link()`.
  - `scraper.scrape_product()` теперь возвращает `resolved_url` даже при капче/403 (редирект `/cc/` → карточка ЯМ известен), плюс `rating`, `reviews_count` из JSON-LD `aggregateRating`.
  - Если HTML карточки закрыт антиботом (проверено на сервере: капча на `market.yandex.ru/card/...`, `yandex_card` → `HTTP 302`), данные добираются из рабочего `yandex_connector.yandex_search`: матч по `product_id`/`sku_id` из резолвленного URL или по названию, с опциональной подсказкой-запросом из того же сообщения (`query_hint`).
  - `PartnerProduct.as_fsm_data()` кладёт **исходную ссылку пользователя** в `affiliate_url`/`affiliate_full_url`, канонический URL — в `original_url` и `normalized_key` (дедуп), `erid` извлекается из ссылки. Черновик сразу уходит в `finalize_and_preview` (без повторного запроса «введите партнёрскую ссылку»); `YANDEX_PLACE_ID`/`YANDEX_CLID` не требуются. При дубле `dup:continue` по флагу `partner_ready` тоже идёт сразу в финализацию.
  - Если данные получить не удалось — честное сообщение с причиной, черновик-заглушка не создаётся. Guard `check_monetization` не затирает ссылку и требует маркер только при публикации.
- `/start` дополнен: готовая `/cc/`-ссылка принимается напрямую, лучше с коротким запросом-подсказкой через пробел.
- Тесты: **115 passed** (15 файлов), `tests/test_partner_link.py` (7) — сохранение исходной ссылки, реальные поля, обогащение из поиска, капча-сценарий, отказ без данных, ссылка в шапке только в предпросмотре.
- `docker compose build` → успех, `docker compose up -d --force-recreate` → `Up`, лог без ошибок, `pragma integrity_check = ok`, публикаций в канал не было.

---

## 15. Ручной фолбэк при капче и аудит T4 (официальные API без HTML)

### 15.1 Ручной фолбэк

- При капче на `/cc/` (`resolve_partner_link` → `ok=false`) `handle_partner_link` больше не отказывает:
  переводит в новое состояние `PostFlow.wait_manual_card`, сохраняет исходную ссылку в `manual_partner_url`
  и просит админа прислать одним сообщением `Название / Цена / Рейтинг / Фото / Ссылка` (фото можно
  вложением). `/cancel` сбрасывает ввод.
- `manual_card.parse_manual_card()` — терпимый парсер подписей `Ключ: значение`, `Ключ=значение`
  и свободного текста (ссылка, цена `… ₽`, `⭐ … · N оценок`, фото URL, остаток строки как название).
  `manual_fsm_data()` кладёт **пользовательскую `/cc/`-ссылку** в `affiliate_url`, канонический ключ
  дедупа в `normalized_key`, `original_url = manual:<key>` (не-http, чтобы шапка не показывала
  несуществующую карточку), `erid` из ссылки, `price_check_status=""`.
- `msg_manual_card` при вложенном фото использует `message.photo[-1].file_id`, затем сразу
  `finalize_and_preview()` → минималистичная карточка **без какого-либо парсинга страницы маркета**.
  Guard `check_monetization` и кнопка «Партнёрская ссылка» работают как обычно; неполный ввод
  возвращает подсказку с форматом, черновик-заглушка не создаётся.

### 15.2 T4: данные товаров без HTML-скрейпинга маркета

Проверено `tools/probe_official_api.py` (секреты не выводятся) + чтением кода MCP-коннектора:

| Путь | Без HTML? | Результат на сервере |
|---|---|---|
| `yandex_search` / `yandex_card` в `auto` | ❌ `_fetch_parsed(..., ssr.parse_search/parse_card)` — SSR HTML | работает: 3 реальных товара (2243 ₽ / 574 ₽ / 797 ₽, рейтинги 4.6/4.7/4.1) |
| `compare_prices` (ЯМ/WB/Ozon) | ❌ внутри те же поисковые адаптеры + CDP | `complete=false`, WB/Ozon blocked |
| `YANDEX_MARKET_API_MODE=official` без ключей | ✅ (не доходит до HTML) | `auth_missing`, `status_code=401` |
| `YANDEX_MARKET_API_KEY` + official | ✅ `api.partner.market.yandex.ru` (`v2/campaigns`, `businesses/{id}/offer-mappings`, `goods-feedback`) | ключи не заданы; по коду/доке — **только каталог своего бизнеса**, не публичные карточки |

Вывод T4: **HTML-free путь для публичных карточек товаров отсутствует**. Единственный официальный
API — кабинет партнёра/продавца (read-only, свои офферы), требует `YANDEX_MARKET_API_KEY` и
опционально `YANDEX_MARKET_BUSINESS_ID`; WB/Ozon official API аналогично seller-only.
Поэтому для `/cc/`-ссылок с капчей надёжный путь — ручной фолбэк (п. 15.1) или рабочий,
но HTML-зависимый `yandex_search` для обогащения (разд. 13–14).

### 15.3 Проверки

- `docker compose build` → успех; **121 тест зелёный** (16 файлов), новые `tests/test_manual_card.py` (6):
  парсер подписей/свободного текста, дефолтная ссылка, ошибки полей, отказ «голой» ссылки,
  сборка поста с сохранением `/cc/` и прохождение guard.
- После отдельного «ОК» администратора: `docker compose up -d --force-recreate` → `Up`, `restarts=0`,
  логи чистые (`Traceback|CRITICAL|Exception|[ERROR]` → 0), `pragma integrity_check = ok`, постов 2,
  опубликованных 0. В работающем образе проверено наличие `PostFlow.wait_manual_card` и
  `parse_manual_card()` — ручной фолбэк готов к тесту `/cc/`-ссылкой.






