FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py db.py scraper.py yandex_affiliate.py llm.py bot.py ./

# UID/GID 1000 = пользователь deploy на хосте (владелец bind-монтируемого ./data)
RUN mkdir -p /app/data && chown 1000:1000 /app/data

USER 1000:1000

CMD ["python", "bot.py"]
