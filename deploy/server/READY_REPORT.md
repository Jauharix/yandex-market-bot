# READY_REPORT — патч-конфиг OpenCode Go (yandex-market-bot, `deploy/server`)

> ⚠️ **УСТАРЕЛО / закрыто в этой же ветке.** Описанный ниже «минимальный патч» реализован:
> в `config.py`/`llm.py` появились `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`
> и `OpenAICompatClient` (`/chat/completions`), Ollama оставлена опциональным фолбэком,
> правка `docker-compose.yml` сведена к удалению перекрывающей строки `environment.OLLAMA_URL`
> (п. 5.3 аудита) — теперь `env_file: .env` авторитетен; `DB_PATH`/`extra_hosts`/`volumes` не менялись.
> Актуальный статус, тесты и гейт — в корневом `~/projects/yandex-market-bot/READY_REPORT.md`.
> Текст ниже сохранён как историческая справка по аудиту CLI/библиотек хоста.

Дата: 2026-12-12 (MSK). Задача: проверить CLI/библиотеки на хосте для `yandex-market-bot` и `steamspread`
и подготовить замену локальной Ollama (~10 ГБ) на OpenAI-совместимый API OpenCode Go, чтобы не грузить CPU сервера.

**Gate status: подготовлено, НЕ применено.** Явного «ОК» нет: `docker compose build`, `up`, рестарты,
правки `llm.py`/`docker-compose.yml`, публикации в канал, финансовые операции и платные вызовы
`/chat/completions` не выполнялись. Работающий `dropship-bot` не тронут. Единственный внешний запрос —
бесплатный `GET /zen/go/v1/models` (список моделей, без генерации и без траты квоты). Ключ никуда не выведен.

## 1. CLI-утилиты на хосте (проверено `command -v` / `--version`)

| Утилита | Версия / статус | Зачем проектам |
|---|---|---|
| docker | 29.10.2 | оба проекта: сборка/запуск (группа `988(docker)` эффективна, `sg` не нужен) |
| docker compose | v5.8.1 | оба проекта: `docker-compose.yml` / `docker compose config` |
| git | 2.43.0 | оба проекта: ветка `deploy/server` |
| python3 / pip | 3.14.9 / 26.2.2 | хост-запуск yandex-market-bot через venv (в образе Python 3.11.18) |
| node / npm | 26.12.1 / 12.2.2 | steamspread: только при пересборке фронтенда из исходников |
| curl 8.5.0, jq 1.7, bash 5.2, awk, sed, grep, tar | есть | проверки, санитизация логов, watchdog |
| ffmpeg | n9.0.1 | не нужен ни одному из этих двух проектов (нужен ZAVOD/avito-video) |
| **ollama** | **MISSING** | бинарника нет, `~/.ollama` нет, образа нет, `127.0.0.1:11434` не отвечает |
| sqlite3 (CLI) | MISSING | не blocker: оба проекта используют `sqlite3` из Python внутри образа |
| gh, poetry, uv, unzip, make, gcc | MISSING | не нужны: зависимости ставятся pip в образ, фронтенд уже собран |

Хост: 8 vCPU, 15 ГБ ОЗУ (свободно ~14 ГБ), диск 237 ГБ, занято 6% (212 ГБ свободно).
То есть 9–10 ГБ под `qwen3:14b` место не проблема, проблема — CPU/ОЗУ при генерации на хосте.

## 2. Библиотеки

**yandex-market-bot** (`requirements.txt`, 4 пакета; образ `yandex-market-bot-yanmarket-bot:latest`, 241 МБ уже собран):
- `aiogram>=3.13,<4` → 3.34.0, `httpx>=0.27,<1` → 0.29.0, `python-dotenv>=1.0.1,<2` → 1.2.4, `APScheduler>=3.10.4,<4` → 3.11.3; транзитивно `aiohttp`, `pydantic`, `certifi`, `tzlocal`.
- На хосте `aiogram` отсутствует, `httpx`, `dotenv`, `pydantic`, `openai 2.54.0` присутствуют — но приложение работает **в образе**, где набор проверен (`IMPORTS_OK`, `pip check` OK в корневом READY_REPORT.md).
- Для перехода на OpenCode Go **новых библиотек не нужно**: `httpx` уже есть и в requirements, и в образе. `openai` SDK есть только на хосте, в образе его нет — подключать его специально не стоит (лишняя зависимость).

**steamspread** (`backend/requirements.txt`, 22 пакета, образ `steamspread-v2-backend:latest`, 657 МБ собран):
- FastAPI, `uvicorn[standard]`, pydantic, pydantic-settings, SQLAlchemy, greenlet, asyncpg, aiosqlite, httpx, tenacity, brotli, ijson, `cs2inspect`, `python-socketio[asyncio_client]`, aiohttp, msgpack, python-dotenv, PyJWT, pytest, pytest-asyncio.
- На хосте не хватает `sqlalchemy`, `tenacity`, `fastapi`-стека в полном объёме — это нормально, backend запускается в контейнере.
- Фронтенд: react 18.2, react-dom, `@tanstack/react-query`, axios, lucide-react, clsx; dev — typescript 5.3, vite 5.0.11, tailwindcss 3.4, postcss, autoprefixer, `@vitejs/plugin-react`, `@types/react`. `package-lock.json` есть, `frontend/dist` уже собран, `frontend/Dockerfile.simple` просто `COPY dist` в `nginx:alpine` → **npm на хосте для деплоя не требуется**.
- Compose `steamspread-v2`: SQLite (`sqlite+aiosqlite:///./steamspread.db`), UI только `127.0.0.1:8088:80`, shared-postgres/redis не подключены.

## 3. OpenCode Go: что реально есть на хосте

- `~/.hermes/config.yaml`: `provider: "opencode-go"`, `base_url: "https://opencode.ai/zen/go/v1"`, `api_mode: chat_completions`, `model.default: "hy4"`.
- `~/.hermes/.env`: ключ `OPENCODE_GO_API_KEY` задан (значение не выводилось); это штатный env-ключ авторизации провайдера.
- `GET https://opencode.ai/zen/go/v1/models` с Bearer-ключом → 38 моделей, в т.ч. `hy4`, `hy4-flash`, `qwen3.8-flash`, `glm-5.3-flash`, `mimo-v2.6-flash`, `qwen3.8-max`, `glm-5.3`.
- Формат OpenAI-совместимый: `POST <base>/chat/completions`, заголовок `Authorization: Bearer <key>`, ответ `choices[0].message.content`.

## 4. Почему одного файла `.env.opencode.example` недостаточно (важно)

Текущий `llm.py` — клиент **Ollama**, а не OpenAI-совместимого API:
- URL `<base_url>/api/chat`;
- payload с Ollama-полями `stream`, `format: "json"`, `think`, `options.temperature`, ретрай при HTTP 400 с `think`;
- заголовка `Authorization` нет;
- ответ читается из `body["message"]["content"]` (или `body["response"]`);
- системный промпт и `_extract_json_object` (снятие `<think>`, markdown-обёрток, жёсткий лимит 900 символов) переиспользуемы без изменений.

Поэтому `.env.opencode.example` — это **патч-конфиг/заготовка**, а не работающий переключатель.
`config.py` читает `OLLAMA_URL`, `OLLAMA_MODEL`, `OLLAMA_TIMEOUT` (минимум 15 с) и не знает об
`OPENCODE_GO_*`; чтобы не трогать `config.py`, в примере сохранены прежние имена `OLLAMA_*`
(это самый простой рабочий вариант), а ключ добавлен отдельной переменной.

## 5. Минимальный патч (когда будет «ОК»)

1. Скопировать 6 ключей из `.env.opencode.example` в gitignored `~/projects/yandex-market-bot/.env`
   (`chmod 600`), подставив реальный `OPENCODE_GO_API_KEY` из `~/.hermes/.env`. Не коммитить, не выводить.
2. `llm.py` (ветка `deploy/server`, один файл, ~30 строк):
   - URL → `f"{self.base_url}/chat/completions"`;
   - `headers={"Authorization": "Bearer " + os.getenv('OPENCODE_GO_API_KEY','')}`;
   - payload → `{"model": self.model, "messages": [{"role":"system","content":SYSTEM_PROMPT},{"role":"user","content":user_prompt}], "temperature": ..., `response_format: {"type":"json_object"}` при `OPENCODE_GO_JSON_MODE=true`}; убрать `stream/format/think/options` и ретрай по `think`;
   - ответ → `body["choices"][0]["message"]["content"]` вместо `body["message"]["content"]`;
   - тексты ошибок `LLMError` заменить «Ollama» → «OpenCode Go», `SYSTEM_PROMPT`/`format_telegram_post`/`_normalize_video_script` оставить как есть.
3. `docker-compose.yml`: удалить строку `OLLAMA_URL: http://host.docker.internal:11434` из `environment:`
   (сейчас она **перекрывает** `.env`). `extra_hosts: host.docker.internal=host-gateway` можно оставить
   безвредным или убрать заодно; `env_file: .env`, `DB_PATH`, `volumes` не меняются.
4. Проверить: `docker compose config -q`, `docker compose build`, одноразовый
   `docker compose run --rm --no-deps --entrypoint sh` с импортами и одним тестовым вызовом генерации,
   `docker compose ps`, санитизированные логи. `docker compose up -d` — только после отдельного «ОК».
5. Откат: вернуть 3 значения `OLLAMA_*` из хвоста примера, убрать `OPENCODE_GO_API_KEY`, откатить `llm.py`.

## 6. Требования и риски

- Нужен исходящий HTTPS к `opencode.ai` из контейнера (сейчас сеть `default`, без `app_net`).
  **Сетевые/firewall-настройки не менялись** — перед стартом проверить доступность, не меняя firewall без «ОК».
- Ключ — доступ к API генерации (не ключ вывода средств); `.env` в `.gitignore`, `.env.*` в `.dockerignore`,
  в образ не попадает. `.env.opencode.example` содержит только плейсхолдер и может коммититься.
- `OPENCODE_GO_JSON_MODE` нужен из-за строгого JSON в `SYSTEM_PROMPT`; `_extract_json_object` всё равно
  страхует от `<think>`/markdown-обёрток. `OLLAMA_TIMEOUT=60` вместо 180: удалённый flash-вызов быстрее,
  но при медленной сети возможны `LLMError` — поднять до 90–120 без правки кода.
- Платная квота подписки расходуется при каждом посте/перегенерации; стоимость одного вызова сейчас
  **не проверялась** (генерацию не запускали). Режим `QUEUE_INTERVAL_MINUTES=180` ограничивает частоту.
- Dockerfile копирует только 6 `.py`-файлов; `deploy/server/` в образ не попадёт — это только конфиг-патч на хосте.
- Блокеры из корневого `READY_REPORT.md` остаются: пустые `BOT_TOKEN`/`ADMIN_TELEGRAM_ID`/`CHANNEL_ID`
  и права бота в канале. Снятие Б-2 (Ollama) данным патчем устраняет потребность в 10 ГБ модели на CPU хоста.
