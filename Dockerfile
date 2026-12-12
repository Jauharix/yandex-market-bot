FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py db.py scraper.py yandex_affiliate.py llm.py bot.py ./

RUN mkdir -p /app/data

CMD ["python", "bot.py"]
