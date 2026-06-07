# ── StreamBox v2 Dockerfile ───────────────────────────────────
FROM python:3.11-slim

# Install nginx, ffmpeg, supervisor
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        nginx \
        ffmpeg \
        && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source
COPY app.py .
COPY generate_thumbs.py .
COPY templates/ templates/
COPY static/ static/
COPY entrypoint.sh /entrypoint.sh
COPY nginx/nginx.conf /etc/nginx/nginx.conf

RUN chmod +x /entrypoint.sh && \
    mkdir -p /data/hls /data/thumbnails static/thumbnails && \
    # Hapus config nginx default
    rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf

# Expose port 80 (Nginx yang handle)
EXPOSE 80

ENV VIDEO_ROOT=/videos \
    DB_PATH=/data/streambox.db \
    HLS_DIR=/data/hls \
    THUMB_DIR=/data/thumbnails \
    PYTHONUNBUFFERED=1

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD wget -qO- http://localhost/login > /dev/null || exit 1

ENTRYPOINT ["/entrypoint.sh"]
