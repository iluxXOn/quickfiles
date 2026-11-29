# Telegram-бот. Собирается из корня проекта (нужен vaultctl.py): docker compose build bot
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VAULT_FILES_DIR=/files \
    VAULT_DATA_DIR=/data

WORKDIR /app
COPY bot/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY vaultctl.py ./
COPY bot/bot.py ./bot/

# по умолчанию не root; docker-compose задаёт пользователя через VAULT_UID/VAULT_GID (как у сайта)
RUN useradd --system --uid 10001 --no-create-home vault
USER vault

CMD ["python", "bot/bot.py"]
