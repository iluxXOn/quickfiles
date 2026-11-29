FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VAULT_FILES_DIR=/files

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py vaultctl.py ./
COPY static ./static

# приложение работает не от root
RUN useradd --system --uid 10001 --no-create-home vault
USER vault

EXPOSE 8000
# 1 воркер + потоки: защита от перебора хранится в памяти процесса
CMD ["gunicorn", "--workers", "1", "--threads", "16", "--bind", "0.0.0.0:8000", \
     "--access-logfile", "-", "--forwarded-allow-ips", "*", "--no-control-socket", "app:app"]
