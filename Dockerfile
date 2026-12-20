# ru-marketplace-mcp требует Python >=3.12; остальные зависимости совместимы
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-roboto fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-dev.txt

# .dockerignore исключает .env, .git, data/, БД, кэши и отчёты
COPY . ./

# UID/GID 1000 = пользователь deploy на хосте (владелец bind-монтируемого ./data)
RUN mkdir -p /app/data && chown 1000:1000 /app/data

USER 1000:1000

CMD ["python", "bot.py"]
