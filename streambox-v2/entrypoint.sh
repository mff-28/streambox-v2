#!/bin/sh
# ── StreamBox Entrypoint ──────────────────────────────────────
set -e

echo "🎬 StreamBox v2 Starting..."

# Buat direktori yang diperlukan
mkdir -p /data/hls /data/thumbnails /app/static/thumbnails

# Init database jika belum ada
python3 -c "from app import init_db; init_db()" && echo "✅ Database ready"

# Start Nginx di background
nginx -c /etc/nginx/nginx.conf
echo "✅ Nginx started"

# Pre-generate thumbnail untuk semua video yang ditemukan
echo "🖼  Pre-generating thumbnails..."
python3 /app/generate_thumbs.py &
echo "✅ Thumbnail generation berjalan di background (PID=$!)"

# Start Gunicorn (lebih stabil dari Flask dev server)
echo "✅ Starting Gunicorn..."
exec gunicorn \
    --bind 127.0.0.1:8080 \
    --workers 4 \
    --threads 2 \
    --worker-class gthread \
    --timeout 180 \
    --keep-alive 10 \
    --max-requests 1000 \
    --max-requests-jitter 100 \
    --access-logfile - \
    --error-logfile - \
    app:app
