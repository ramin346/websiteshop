FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client-15 age && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=10001:10001 app.py bot.py common.py orders.py ./
COPY --chown=10001:10001 templates templates
COPY --chown=10001:10001 static static
RUN useradd --uid 10001 --no-create-home shop
USER shop
