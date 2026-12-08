# OpenToWork — образ для Railway (сервисы bot и worker из одного образа).
# Сервис bot:    python -m app.runner
# Сервис worker: python -m worker.main
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY worker/ worker/
COPY tools/ tools/

# D3: непривилегированный пользователь; каталог data/ для SQLite — его
RUN useradd -m app && mkdir -p /srv/data && chown -R app:app /srv
USER app

# бот и воркер стартуют своей командой (railway.json / docker-compose)
CMD ["python", "-m", "app.runner"]
