#!/bin/sh
# StreamBox v2 Docker Manager
set -e
COMPOSE="docker-compose"
command -v docker-compose>/dev/null 2>&1 || COMPOSE="docker compose"

case "$1" in
  start)
    echo "🚀 Membangun dan menjalankan StreamBox v2..."
    $COMPOSE up -d --build
    sleep 2
    IP=$(ip route get 1 2>/dev/null | awk '{print $7;exit}')
    PORT=$(grep '^PORT=' .env 2>/dev/null | cut -d= -f2 || echo "8096")
    echo ""
    echo "✅ StreamBox v2 berjalan!"
    echo "🌐 Akses : http://${IP:-[IP-OpenWrt]}:${PORT}"
    echo "👤 Login : admin / admin123"
    echo "📁 Video : $(grep VIDEO_ROOT .env 2>/dev/null | cut -d= -f2 || echo '/mnt/samba/videos')"
    ;;
  stop)    $COMPOSE down && echo "✅ Dihentikan" ;;
  restart) $COMPOSE restart && echo "✅ Restarted" ;;
  logs)    $COMPOSE logs -f --tail=60 ;;
  status)
    echo "📊 Container:"
    docker ps -a --filter "name=streambox" --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
    echo ""
    echo "💾 Resource:"
    docker stats streambox --no-stream --format "  CPU: {{.CPUPerc}}  RAM: {{.MemUsage}}" 2>/dev/null || echo "  Tidak berjalan"
    ;;
  update)
    $COMPOSE down
    $COMPOSE build --no-cache
    $COMPOSE up -d
    echo "✅ Update selesai"
    ;;
  clean-hls)
    echo "🗑  Hapus semua cache HLS?"
    printf "Ketik 'yes': "; read c
    [ "$c" = "yes" ] && docker exec streambox rm -rf /data/hls/* && echo "✅ HLS cache dihapus" || echo "Dibatalkan"
    ;;
  reset)
    echo "⚠️  Reset semua data (DB + HLS + thumbnails)?"
    printf "Ketik 'yes': "; read c
    if [ "$c" = "yes" ]; then
      $COMPOSE down
      docker volume rm streambox_streambox-data 2>/dev/null || true
      echo "✅ Data direset. Jalankan: ./manage.sh start"
    else echo "Dibatalkan"; fi
    ;;
  *)
    echo ""
    echo "StreamBox v2 Manager"
    echo "===================="
    echo "  start      Jalankan container"
    echo "  stop       Hentikan"
    echo "  restart    Restart"
    echo "  logs       Log real-time"
    echo "  status     Status & resource usage"
    echo "  update     Rebuild & restart"
    echo "  clean-hls  Hapus cache HLS"
    echo "  reset      Reset semua data"
    echo ""
    echo "📝 Edit .env untuk kustomisasi port & path video"
    ;;
esac
