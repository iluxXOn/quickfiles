FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VAULT_FILES_DIR=/files \
    VAULT_DATA_DIR=/data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py vaultctl.py vaultcrypt.py storage.py i18n.py bot.py ./
COPY static ./static

# по умолчанию не root; docker-compose задаёт пользователя через VAULT_UID/VAULT_GID
RUN useradd --system --uid 10001 --no-create-home vault
USER vault

EXPOSE 8000
# 1 воркер + потоки: защита от перебора и лимиты хранятся в памяти процесса.
# Каждое скачивание занимает поток, поэтому их с запасом (скачиваний по ссылкам — не больше 10)
CMD ["gunicorn", "--workers", "1", "--threads", "32", "--bind", "0.0.0.0:8000", \
     "--access-logfile", "-", "--forwarded-allow-ips", "*", "--no-control-socket", "app:app"]
