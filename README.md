# YanMarket Funnel MVP

Локальный Python-сервис для автоматизации контент-воронки под реферальную программу **Яндекс Маркета**:
- управление строго через личного админ-бота в Telegram (`ADMIN_TELEGRAM_ID`);
- генерация партнёрской ссылки через `GET /v3/affiliate/partner/link/create` (или ручной фолбэк без API-токена);
- генерация «человечного» поста (до 900 символов под фото) и JSON-сценария для короткого видео (15–25 сек) локальной LLM через **Ollama** (`qwen3:14b`);
- учёт товаров, дублей и отложенной очереди в **SQLite** + **APScheduler**.

## Структура проекта
- `bot.py` — админ-бот (`aiogram 3.x`), FSM, предпросмотр, публикация, экспорт `.json`, планировщик очереди (`APScheduler`).
- `yandex_affiliate.py` — клиент API Яндекс Маркета (`v3/affiliate/partner/link/create`), разбор ответа (`shortUrl`, `url`, `title`, `productPhoto`, `price`, `promise`, `potential_discount`, `stockAmount`) и нормализация ссылок.
- `llm.py` — клиент локальной Ollama (`/api/chat`), «антиспам» системный промпт и жёсткий контроль длины поста (≤ 900 символов).
- `scraper.py` — лёгкий фолбэк-парсер OpenGraph / JSON-LD (вызывается только если не задан `YANDEX_API_TOKEN` или API вернул ошибку).
- `db.py` — `sqlite3` без ORM (товары, статусы, защита от дублей, очередь).
- `config.py` — загрузка `.env`.

---

## Быстрый запуск за 5 минут

### Шаг 1. Подготовьте Ollama
Установите [Ollama](https://ollama.com) и скачайте модель:
```bash
ollama pull qwen3:14b
```
Убедитесь, что сервис Ollama запущен и отвечает на `http://localhost:11434`.

### Шаг 2. Создайте бота и канал в Telegram
1. Создайте бота через `@BotFather`, скопируйте `BOT_TOKEN`.
2. Узнайте свой числовой ID через `@userinfobot` (`ADMIN_TELEGRAM_ID`).
3. Добавьте бота в свой Telegram-канал как администратора с правом публикации сообщений и укажите `CHANNEL_ID` (`@username` или `-100...`).

### Шаг 3. Настройте `.env`
Скопируйте `.env.example` в `.env`:
```bash
cp .env.example .env
```
*(В Windows PowerShell: `Copy-Item .env.example .env`)*

Заполните минимум 3 поля для старта в ручном фолбэк-режиме:
- `BOT_TOKEN`
- `ADMIN_TELEGRAM_ID`
- `CHANNEL_ID`

Когда получите доступ к API Дистрибуции Яндекса, добавьте:
- `YANDEX_API_TOKEN` — OAuth-токен Яндекса
- `YANDEX_PLACE_ID` (или `YANDEX_CLID`) — ID вашей площадки
- опционально `YANDEX_VID`, `YANDEX_DEFAULT_ERID`, `YANDEX_IS_USE_DISCOUNT`

---

## Вариант A: Запуск через Python `venv` (Windows / Linux)

Требуется **Python 3.11+**.

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python bot.py
```

**Linux / macOS:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python bot.py
```

---

## Вариант B: Запуск через Docker Compose

В `docker-compose.yml` уже прописаны `extra_hosts: ["host.docker.internal:host-gateway"]` и `OLLAMA_URL=http://host.docker.internal:11434`, чтобы контейнер видел локальную Ollama на хосте.

```bash
docker compose up -d --build
docker compose logs -f
```

*(Если Ollama запущена на хосте и слушает только `127.0.0.1:11434`, задайте ей переменную окружения `OLLAMA_HOST=0.0.0.0:11434` перед запуском Docker.)*

---

## Режимы LLM и защита комиссии (ветка `deploy/server`)

- `LLM_PROVIDER=auto|openai_compat|ollama`. Любой OpenAI-совместимый API подключается ключами
  `LLM_BASE_URL` (без `/chat/completions`), `LLM_API_KEY`, `LLM_MODEL`; пример для OpenCode Go —
  `deploy/server/.env.opencode.example`. Ollama остаётся опциональным фолбэком (`LLM_ENABLE_FALLBACK`).
  Реализация на уже установленном `httpx` (openai SDK не добавлялся), модель по умолчанию `hy4-flash`.
  `docker-compose.yml` не перекрывает `OLLAMA_URL`/`LLM_*`: значения авторитетно приходят из `env_file: .env`.
- Ретраи: `API_RETRY_ATTEMPTS`, `API_RETRY_BACKOFF_SECONDS` (LLM и API Яндекс Маркета),
  `QUEUE_RETRY_DELAYS_MINUTES` (очередь публикаций).
- Алерты: `ALERTS_CHAT_ID` (дубль уведомлений), ежедневный дайджест в `DAILY_DIGEST_HOUR` по `TIMEZONE`,
  команда `/digest`.
- Если все LLM-провайдеры недоступны, черновик собирается по одному из 4 шаблонов с ценой/скидкой
  (≤900 символов, обязательная маркировка рекламы и ссылка).
- **Публикация в канал блокируется**, если партнёрская ссылка не сгенерирована, не содержит маркера
  (`erid`/`clid`/`utm`/`ref` или короткий `/cc/`), не ведёт на Яндекс Маркет либо отсутствует в тексте поста.
  Статус `blocked_no_affiliate`, админу уходит алерт с причиной и кнопкой «Ввести партнёрскую ссылку».
- Тесты: `docker compose run --rm --no-deps --entrypoint pytest yanmarket-bot -q`.
- Живая проверка цен без публикаций: `docker compose run --rm --no-deps --entrypoint python yanmarket-bot tools/probe_prices.py`.

---

## Поиск выгодных товаров (ru-marketplace-mcp)

Интеграция in-process через уже установленный `httpx`: в образе зафиксирован
`ru-marketplace-mcp==3.0.1` (Python 3.12), отдельный MCP-сервер/контейнер не нужен.
`MARKETPLACE_SOURCES=wildberries,ozon,yandex_market,compare` ограничивает источники строгими четырьмя.

- `/find <запрос>` вызывает `compare_prices` (ЯМ/WB/Ozon) и `compare_verify_offer`; из ответа
  берутся обычные цены (не Wallet/Карта/Пэй), рейтинг, число оценок и фото товара.
  Если `compare_prices` не вернул данных ЯМ (транспортный сбой/302), добавляется фолбэк на прямой
  `yandex_search`; если и он пуст — черновик с заглушками **не создаётся**, а админ получает честный отчёт.
  При отсутствии фото в ответе compare оно добирается из `yandex_search` по `product_id`/названию.
- Публикация и очередь разрешены только при `price_check_status=verified`, выгоде
  `>= MIN_REAL_DISCOUNT_PCT` (по умолчанию 15%), рейтинге `>= MIN_RATING` и `>= MIN_REVIEWS` оценок.
  Частичное сравнение (`complete=false`, заблокированный источник) выгодой **не считается**.
- Шаблон по умолчанию `POST_STYLE=minimal`: фото, короткое название, рейтинг/оценки, одна строка
  «ЯМ: … (WB: … · Ozon: …)» или «Старая > Новая», копируемый промокод,
  партнёрская ссылка `market.yandex.ru/cc/...` (проверяется `check_monetization`) и erid.
  Классические 4 шаблона остаются через `POST_STYLE=classic`.
- `SHOW_AD_FOOTER` (по умолчанию `false`) убирает футер «Реклама / ИНН / erid» из минималистичной
  карточки; guard `check_monetization` при выключенном футере не требует пометки в тексте,
  но по-прежнему требует партнёрский маркер в ссылке. При `true` компактная пометка возвращается.
- При `REQUIRE_PRICE_CHECK=false` карточка собирается по цене Яндекс Маркета даже если WB/Ozon
  пустые или заблокированы; если цены конкурентов пришли, они аккуратно добавляются в строку сравнения.
- Кнопка **«🔗 Партнёрская ссылка (/cc/)»** есть в каждом предпросмотре (`link:<id>`): работает
  и без `YANDEX_PLACE_ID`/`YANDEX_CLID`, принимает `market.yandex.ru/cc/...` или ссылку из реферальной
  программы с `erid`/`clid`/`utm`. При отсутствии старой ссылки `attach_partner_link()` аккуратно
  заменяет строку-заглушку, черновик не зависает; отмена ввода — `/cancel`. Guard по-прежнему
  требует партнёрский маркер перед публикацией.
- Прямой ввод готовой `/cc/`-ссылки сообщением боту (`partner_link.resolve_partner_link`): ссылка
  резолвится по редиректу до карточки ЯМ, из OpenGraph/JSON-LD берутся фото/название/цена/рейтинг;
  если карточка закрыта капчей (типично для датацентра), данные добираются из рабочего `yandex_search`
  по `product_id` из редиректа и/или подсказке-запросу в сообщении. **В пост всегда вставляется
  исходная ссылка пользователя**, `original_url` = каноническая карточка (для дедупа и кнопки
  «Открыть товар на ЯМ» в служебной шапке предпросмотра). `YANDEX_PLACE_ID`/`YANDEX_CLID` не нужны.
- **Ручной фолбэк при капче**: если `/cc/` не отдал данные, бот просит одним сообщением
  `Название / Цена / Рейтинг / Фото / Ссылка` (или фото вложением) и собирает готовый пост
  через `manual_card.parse_manual_card()` + `manual_fsm_data()` **без парсинга страницы маркета**;
  `/cc/`-ссылка остаётся пользовательской, guard `check_monetization` сохраняется. `/cancel` отменяет ввод.
- **T4**: `tools/probe_official_api.py` проверяет официальные API/MCP-инструменты без HTML-скрейпинга.
  `YANDEX_MARKET_API_MODE=official` + `YANDEX_MARKET_API_KEY` даёт только каталог своего бизнеса
  (`api.partner.market.yandex.ru` → `offer-mappings`); без ключей — `auth_missing`, а публичный
  `yandex_search`/`compare_prices` в `auto` всё равно работает через SSR HTML (`ssr.parse_search`).
- Опциональные read-only API коннектора — это **кабинетные API продавца** (только свои карточки/цены),
  а не публичный поиск по всему маркетплейсу: `WB_API_KEY`, `OZON_CLIENT_ID`, `OZON_API_KEY`,
  `YANDEX_MARKET_API_KEY`. В режиме `auto` `wb_search`/`ozon_search` остаются на публичном web/CDP,
  поэтому сравнение цен конкурентов требует Chrome CDP sidecar (`CHROME_CDP_HOST`/`CHROME_CDP_PORT`)
  или российского резидентного прокси (`OZON_PROXY`/`HTTPS_PROXY`), см. `docs/CDP_SETUP.md` в клоне.
  Ключи читаются из окружения процесса, в отчёты и логи не попадают.

---

## Как работать с ботом
1. Отправьте боту ссылку на товар Яндекс Маркета и при желании короткую заметку, например:
   `https://market.yandex.ru/product--.../123456 хороший бюджетный кронштейн для монитора`
2. Если `YANDEX_API_TOKEN` задан:
   - введите `erid` (или вставьте уже промаркированную ссылку, или нажмите «Без erid»);
   - бот сам заберёт партнёрскую ссылку, название, цену, `promise`, остаток и `productPhoto` из API.
3. Если токен ещё не задан:
   - бот попробует аккуратно прочитать карточку (либо попросит название/заметку вручную) и запросит готовую партнёрскую ссылку из кабинета Дистрибуции.
4. В предпросмотре сверху отображается служебная строка `Цена | Вознаграждение (promise) | Остаток`, ниже — пост с фото и кнопки:
   - **Опубликовать сейчас** — сразу отправляет пост с картинкой в канал;
   - **В отложенный постинг (очередь)** — ставит в следующий слот (шаг `QUEUE_INTERVAL_MINUTES`);
   - **Перегенерировать текст** — новый вариант текста и сценария;
   - **Экспортировать сценарий для видео (.json)** — отдаёт готовый JSON-файл для нарезки Shorts/Reels;
   - **Фото / Отмена**.
