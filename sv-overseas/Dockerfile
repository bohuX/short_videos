FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        nodejs \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -U "yt-dlp[default]" gallery-dl requests

WORKDIR /app
COPY app.py /app/app.py

CMD ["python3", "-u", "/app/app.py"]
