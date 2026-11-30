FROM python:3.12-slim

# ffmpeg с libass (субтитры) и шрифты с кириллицей и узбекской латиницей
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-montserrat fonts-noto-core fonts-noto-color-emoji fontconfig \
    && fc-cache -f && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PYTHONUNBUFFERED=1 WORK_DIR=/tmp/reelsmart
# Один образ — два сервиса на Railway:
#   web:    SERVICE_ROLE=web    (по умолчанию)
#   worker: SERVICE_ROLE=worker
CMD ["sh", "-c", "if [ \"$SERVICE_ROLE\" = \"worker\" ]; then python worker.py; else gunicorn app:app --bind 0.0.0.0:${PORT:-8080} --workers 2 --threads 4 --timeout 600; fi"]
