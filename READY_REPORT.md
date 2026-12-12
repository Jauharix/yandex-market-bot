# READY_REPORT — yandex-market-bot (ночная подготовка, ветка `deploy/server`)

Дата: 2026-12-12 (MSK). Режим: автономная подготовка без уточняющих вопросов, без субагентов, без запуска боевых контейнеров.

## 0. Статус gate

- Явного «ОК» на запуск **нет**, `docker compose up` **не выполнялся**, контейнер `yanmarket-bot` **не создан**, публикаций в каналы **не было**, финансовых операций **не было**.
- `docker compose build` выполнен (разрешено заданием, п. 5). Проверки сделаны одноразовым `docker compose run --rm --no-deps --entrypoint sh ...` с подменой entrypoint: процесс `bot.py` ни разу не запускался.
- Итог: **инфраструктура и образ готовы; для реального старта нужны 3 вещи от администратора** (заполнить .env, поднять Ollama с моделью, права бота в канале). Детали в п. 8–9.

## 1. Префлайт сервера

- Docker 29.10.2, Docker Compose v5.8.1; эффективные группы: `uid=1000(deploy) ... 988(docker)` — `docker`/`docker compose` вызывались напрямую, без `sg`.
- Сети: `app_net` (external), `bridge`, `host`, `none`, `dropship-bot_default`. Общие сервисы: `shared-postgres` (Up, 5432/tcp, без публикации порта), `shared-redis` (Up, 6379/tcp, без публикации порта), `dropship-bot` (Up, `127.0.0.1:8085->8085/tcp`) — **не тронуты**.
- Занятые порты: 22, 53, 443/8443 (tailscale), 8085 (dropship-bot), 8113/53567 (hermes). Порт 8087 **свободен**.
- `df -h ~/projects`: 237G, занято 9.7G, свободно 215G (5%).
- Ollama: бинарника нет, `http://127.0.0.1:11434/api/tags` не отвечает → см. блокер Б-2.
- Регламент `~/projects/ECOSYSTEM.md`: проект относится к волне 1 (Яндекс Маркет — бот); `~/infra/docker-compose.yml` описывает `app_net` + shared-postgres/redis с ограничениями памяти.

## 2. Структура и трассировка конфигурации

Файлы: `bot.py`, `config.py`, `db.py`, `llm.py`, `scraper.py`, `yandex_affiliate.py`, `Dockerfile`, `docker-compose.yml`, `.env.example`, `.gitignore`, `requirements.txt`, `README.md`. Тестов/папки `tests/` в проекте нет.

- Приложение: aiogram 3.x, **Telegram long polling** (`dp.start_polling`), плюс `AsyncIOScheduler` (APScheduler, интервал 60 с для очереди постинга). Веб-сервера, хелсчек-порта, health-роутов **нет**.
- Хранилище: `sqlite3` без ORM, `Database(config.db_path)` создаёт родительскую папку и таблицу `posts`. Очередь и история — в том же файле.
- `config.py` → `load_dotenv()` + `os.getenv(...)`: единственный источник значений для приложения — переменные окружения процесса. `.env` в образ **не копируется** (Dockerfile копирует только 6 .py-файлов; `.dockerignore` тоже его исключает), поэтому `load_dotenv()` внутри контейнера ничего не находит, а нужные значения приходят из `env_file: .env` и `environment:` compose. **Раздвоенного конфиг-стека нет**: корневой `.env` является и compose-подстановкой, и конфигом приложения; вложенных `data/.env` и JSON-конфигов нет.
- Проверено разрешение `DB_PATH`: compose `environment.DB_PATH=/app/data/yanmarket.db` → bind `./data:/app/data` → хост `~/projects/yandex-market-bot/data/yanmarket.db`. `load_config()` внутри образа вернул именно `/app/data/yanmarket.db`.
- `ZoneInfo("Europe/Moscow")` внутри образа работает (в образе есть системная tzdata, `tzlocal` установлен как зависимость APScheduler).
- `extra_hosts: host.docker.internal=host-gateway` + `OLLAMA_URL=http://host.docker.internal:11434` — обращение к Ollama на хосте; `llm.py` ходит на `<base_url>/api/chat`.

## 3. Git, игноры, права

- `git init -q -b deploy/server`, локальные `user.name=deploy`, `user.email=deploy@localhost`. Ветка: `deploy/server` (других веток нет).
- Первый коммит: `Initial server import (deploy/server)` — 12 файлов, `git ls-files` подтверждает отсутствие `.env`, `*.db`, `*.session`, `data/`.
- `git check-ignore` (пофайлово): `.env` IGNORED, `data/.env` IGNORED, `data/yanmarket.db` IGNORED, `yanmarket.db` IGNORED, `__pycache__/...pyc` IGNORED, `.venv/bin/python` IGNORED, `venv/bin/python` IGNORED, `.env.example` TRACKED (эталон без секретов).
- `.gitignore` дополнен: `.env.local`, `.env.*.local`, `.pytest_cache/`, `.mypy_cache/`, `*.session`, `*.log`, `*.db-wal`, `*.db-shm` (сессии, кэши, WAL/SHM БД).
- Создан `.dockerignore`: `.git`, `.env`, `.env.*` (кроме `.env.example`), `data`, БД/кэши/сессии/логи, `READY_REPORT.md` — в контекст сборки секреты не попадают.
- `.env` создан на основе `.env.example` **с пустыми значениями у всех чувствительных ключей**, `chmod 600`, владелец `deploy:deploy`. Папка `data/` (`775 deploy:deploy`) создана заранее, чтобы compose не создал bind-источник от root; на момент отчёта пустая (БД ещё не создавалась).

## 4. Аудит .env, секретов и зависимостей

Санитизированный скан `.env` (18 ключей; значения несекретных настроек приведены, секретоносные — только статус):

| Ключ | Статус / значение |
|---|---|
| `BOT_TOKEN` | `<пусто>` |
| `ADMIN_TELEGRAM_ID` | `<пусто>` |
| `CHANNEL_ID` | `<пусто>` |
| `OLLAMA_URL` | `http://host.docker.internal:11434` |
| `OLLAMA_MODEL` | `qwen3:14b` |
| `OLLAMA_TIMEOUT` | `180` |
| `YANDEX_API_TOKEN` | `<пусто>` |
| `YANDEX_API_URL` | `https://api.content.market.yandex.ru/v3/affiliate/partner/link/create` |
| `YANDEX_PLACE_ID`, `YANDEX_CLID`, `YANDEX_VID`, `YANDEX_DEFAULT_ERID`, `YANDEX_IS_USE_DISCOUNT` | `<пусто>` |
| `AD_LABEL_TEMPLATE`, `AD_LABEL_NO_ERID` | заданы (шаблоны маркировки рекламы, не секреты) |
| `QUEUE_INTERVAL_MINUTES` | `180` |
| `TIMEZONE` | `Europe/Moscow` |
| `DB_PATH` | `/app/data/yanmarket.db` |

- Ключей с правом вывода средств **нет**: скан имён по `withdraw|payout|transfer|private_key|seed|mnemonic|wallet|card|crypto|qiwi|yoomoney|payment|cash|money` дал пустой список; по коду и README такие эндпоинты/поля отсутствуют. Единственный внешний API-вызов с токеном — `GET v3/affiliate/partner/link/create` (генерация партнёрской ссылки и метаданных товара), остальные запросы — чтение карточек (`scraper.py`), Ollama `/api/chat` и Telegram Bot API. Денежных переводов, заказов, платежей и операций с балансом код не выполняет.
- Классификация возможных кредов: `BOT_TOKEN` — токен админ-бота (доступ к боту и публикация в канал, **не вывод средств**); `YANDEX_API_TOKEN` — OAuth партнёрского API (генерация ссылок, **не вывод средств**); `CHANNEL_ID` — канал публикации. Полноценных сессионных cookie / `golden_key` в проекте нет. `DRY_RUN`-флага в проекте нет, «безопасным режимом» здесь служит пустой `BOT_TOKEN`/`CHANNEL_ID` + незапущенный контейнер.
- Плейсхолдеры: `replace_with_your_bot_token` и `@your_channel_username` остались только в `.env.example` (эталон, в коммите); в `.env` и в коде их нет, в тексты публикаций они не попадают.
- Зависимости `requirements.txt`: `aiogram>=3.13.0,<4.0.0`, `httpx>=0.27.0,<1.0.0`, `python-dotenv>=1.0.1,<2.0.0`, `APScheduler>=3.10.4,<4.0.0`. Разрешилось при сборке: `aiogram 3.34.0`, `httpx 0.29.0`, `python-dotenv 1.2.4`, `APScheduler 3.11.3` (+ `aiohttp 3.14.5`, `pydantic 2.14.4`, `certifi 2026.11.20`, `tzlocal 5.4.5` и др.). `pip check` → `No broken requirements found`. Риск: верхние границы — это диапазоны, а не фиксации версий, поэтому повторная сборка позже может принести другие версии; при желании зафиксировать `pip freeze` перед продом.

## 5. Адаптация под сервер (простейший рабочий вариант)

- **PostgreSQL / Redis не нужны**: SQLite-файл + APScheduler в процессе закрывают все потребности. Соответственно не создавались БД `yandex_market`, не задавался `REDIS_DB=2`, сервис **не подключался** к `app_net`/`shared-postgres`/`shared-redis`. В compose объявлена только стандартная сеть проекта (неявно).
- **Веб-интерфейса/порта нет**: сервис общается с Telegram исходящими запросами (polling), входящих портов не слушает. `ports:` отсутствует, биндить `127.0.0.1:8087` нечего; порт при этом свободен. Это отвечает условию «если у проекта есть веб-интерфейс/порт» — его нет.
- `Dockerfile`: `python:3.11-slim`, без кэша pip, `PYTHONDONTWRITEBYTECODE`/`PYTHONUNBUFFERED`; добавлены `chown 1000:1000 /app/data` и `USER 1000:1000` — uid/gid совпадают с владельцем `./data` на хосте (`deploy`, 1000). Проверено внутри образа: `uid=1000 gid=1000`, `/app/data` `1000:1000`, `test -w` → `WRITE_OK`.
- `docker-compose.yml`: оставлены `build`, `container_name`, `restart: unless-stopped`, `env_file: .env`, `environment` (`OLLAMA_URL`, `DB_PATH`), `extra_hosts`, `volumes: ./data:/app/data`; добавлен комментарий с обоснованием серверной адаптации. `docker compose config -q` → OK; разрешённая структура: 1 сервис, 1 bind-монтирование, `extra_hosts` = host-gateway, `ports: None`, `networks: {default}`, `user` задан в образе.

## 6. Сборка и проверки (фактические результаты)

- `docker compose build` → **успех**, образ `yandex-market-bot-yanmarket-bot:latest` (`86aaa13990e5`, 241MB). Предупреждения: только штатное `Running pip as the 'root' user...` на этапе установки и notice о новой версии pip — на работу не влияют (дальше процесс под uid 1000).
- Одноразовый `docker compose run --rm --no-deps --entrypoint sh` (контейнер удалён сразу, `bot.py` не запускался):
  - `id` → `uid=1000 gid=1000 groups=1000`; `ls -ldn /app/data` → `1000:1000`; `WRITE_OK`.
  - `Python 3.11.18`, `pip check` → `PIP_CHECK_OK`.
  - Импорты: `aiogram, httpx, dotenv, apscheduler, sqlite3, zoneinfo` и все 6 модулей проекта (`config, db, llm, scraper, yandex_affiliate, bot`) → `IMPORTS_OK`.
  - `ZoneInfo("Europe/Moscow")` → `Europe/Moscow`; поля `Config` (18) совпадают с ключами `.env`.
  - `load_config()` с фиктивными несекретными значениями → `LOAD_CONFIG_OK`, `db_path=/app/data/yanmarket.db`, `timezone=Europe/Moscow`, `queue_interval_minutes=180`, `yandex_api_configured=False`.
  - Автотестов в репозитории нет; вместо них выполнены проверки импортов, конфигурации, зависимостей и прав записи.
- Состояние после проверок: `docker ps -a` — только `dropship-bot`, `shared-postgres`, `shared-redis`; **боевой контейнер отсутствует**. Побочный эффект одноразового прогона: compose автоматически создал стандартную сеть `yandex-market-bot_default`; она оставлена как есть (явных сетей/настроек firewall не менялось, `app_net` не затрагивался).

## 7. Что нужно для запуска (ресурсы)

1. `.env` (уже создан, `600`): заполнить `BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `CHANNEL_ID` реальными значениями; при наличии доступа к API Дистрибуции — `YANDEX_API_TOKEN` + `YANDEX_PLACE_ID`/`YANDEX_CLID`. Файл gitignored, коммит не нужен.
2. Ollama на хосте, слушающая не только loopback (например `OLLAMA_HOST=0.0.0.0:11434`) + модель `qwen3:14b` (`ollama pull qwen3:14b`); обращение из контейнера через `host.docker.internal`. Требует места под модель (~9–10 ГБ) и ОЗУ; диск свободен 215G.
3. Исходящий HTTPS к `api.telegram.org`, `market.yandex.ru`, `api.content.market.yandex.ru` и бот с правами администратора в целевом канале.
4. Хост-папка `./data` (есть, `deploy:deploy`) под `yanmarket.db`; при старте приложение само создаст БД и таблицу `posts`.
5. Образ уже собран; `docker compose up -d` после «ОК» — единственная команда запуска. `127.0.0.1:8087` и shared-postgres/redis **не требуются**.

## 8. Блокеры и риски

- **Б-1 (блокер старта)**: `BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `CHANNEL_ID` пусты → `load_config()` упадёт с `ValueError` сразу при старте. Сделано намеренно, чтобы ночью случайно не начать polling/публикации. Требуется заполнение администратором.
- **Б-2 (блокер функциональности)**: Ollama не установлена и не слушает 11434, модель `qwen3:14b` не скачана. Контейнер поднимется, но генерация поста/видео-сценария будет падать с `LLMError` (бот покажет администратору «Проверьте, что Ollama запущена и модель скачана»). Партнёрская ссылка и карточка товара при этом работают через ручной фолбэк.
- **Б-3 (проверка перед стартом)**: бот должен быть администратором канала с правом публикации, иначе `send_post_content` упадёт; проверить вручную.
- **Р-1**: `restart: unless-stopped` — после «ОК» контейнер будет сам подниматься при перезагрузке демона; при необходимости изменить до старта.
- **Р-2**: при старте `AsyncIOScheduler` включается сразу; если в `./data/yanmarket.db` будут посты в статусе `queued` с наступившим `scheduled_at`, они уйдут в канал в течение минуты. Сейчас `data/` пуста, БД нет — риска нет, но перед продом стоит убедиться, что БД не подменили.
- **Р-3**: версии зависимостей не зафиксированы (диапазоны), повторная сборка может отличаться; `pip`-warning про `/.cache/pip` при работе под uid 1000 — безвредный.
- **Р-4**: `YANDEX_API_TOKEN` пуст → ручной фолбэк, когда бот просит готовую партнёрскую ссылку из кабинета Дистрибуции; это нормальный штатный режим по README, а не ошибка.

## 9. План на утро

1. Администратор заполняет `.env` (п. 7.1) и поднимает Ollama с моделью (п. 7.2) — это можно сделать и до «ОК».
2. Проверить права бота в канале (Б-3) и, при желании, зафиксировать версии зависимостей.
3. Дать «ОК» → `docker compose up -d` (ветка `deploy/server`, образ уже собран).
4. Проверить `docker compose ps`, санитизированные логи, отсутствие `ERROR|Traceback|Exception|CRITICAL`, целостность `yanmarket.db` и работоспособность админ-бота (команда `/start`, предпросмотр поста).
5. Только после отдельного «ОК» — любые шаги в сторону прод/LIVE и публикаций в канал; сейчас они не выполнялись.

**Gate status: ожидание «ОК». Образ собран и проверен, боевой контейнер остановлен (не создан), публикации и финансовые операции не производились.**
