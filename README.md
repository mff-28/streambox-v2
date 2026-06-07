# StreamBox v2

Self-hosted video streaming server untuk jaringan lokal. Deploy via Docker dalam satu perintah, akses video dari Samba/NAS lewat browser tanpa install apapun di client.

---

## Fitur

- **Streaming langsung** — tonton video di browser tanpa download
- **Multi-format** — MP4, MKV, AVI, MOV, WebM, FLV, TS, M4V
- **HLS transcoding** — video format tidak-native (MKV, AVI, dll) di-transcode ke HLS di background
- **Thumbnail otomatis** — di-generate dari frame video via FFmpeg, di-cache di DB
- **Resume watching** — posisi tonton disimpan per-user, bisa lanjut dari mana saja
- **Continue Watching** — daftar video yang belum selesai ditonton
- **Multi-user** — sistem login dengan role `admin` dan `user`
- **Admin panel** — kelola user, monitor HLS jobs, regenerasi thumbnail
- **Efisien** — Nginx serve file langsung via `X-Accel-Redirect`, Python tidak ikut campur
- **Docker** — satu perintah deploy, persistent data via Docker volume

---

## Arsitektur

```
Browser Client
      │
      │ HTTP port 8096
      ▼
┌─────────────────────────────────────┐
│            Nginx (port 80)          │
│                                     │
│  /static/       → file statis       │
│  /videos-internal/ → file video     │ ← X-Accel-Redirect (efisien)
│  /hls-internal/    → HLS segments   │
│  /thumb-internal/  → thumbnails     │
│  /*             → proxy ke Flask    │
└──────────────┬──────────────────────┘
               │ proxy_pass
               ▼
┌─────────────────────────────────────┐
│     Gunicorn + Flask (port 8080)    │
│                                     │
│  Auth & session management          │
│  File browser API                   │
│  HLS transcode manager              │
│  Thumbnail generator (ThreadPool)   │
│  Watch history & progress           │
└──────────────┬──────────────────────┘
               │
       ┌───────┴────────┐
       ▼                ▼
  /videos (ro)     /data (rw)
  └── media files  ├── streambox.db  (SQLite)
                   ├── hls/          (HLS cache)
                   └── thumbnails/   (thumbnail cache)
```

### Stack

| Komponen | Teknologi |
|---|---|
| Web server | Nginx (serve static + video langsung) |
| App server | Gunicorn (4 worker, gthread) |
| Framework | Flask (Python 3.11) |
| Database | SQLite (WAL mode) |
| Transcode | FFmpeg |
| Deploy | Docker + docker-compose |

---

## Persyaratan

- **Docker** + **docker-compose** (atau `docker compose` v2)
- **RAM**: minimal 512MB (768MB direkomendasikan untuk transcode)
- **CPU**: minimal 1 core (1.5 core untuk transcode HLS lancar)
- **Storage**: cukup untuk video + HLS cache + thumbnail cache

---

## Instalasi & Menjalankan

### 1. Clone atau download

```bash
git clone https://github.com/mff-28/streambox-v2.git
cd streambox
```

### 2. Edit konfigurasi

```bash
nano .env
```

```env
# Port akses dari browser (default: 8096)
PORT=8096

# Path folder video di server/NAS
VIDEO_ROOT=/mnt/hdd1/media
```

### 3. Jalankan

```bash
chmod +x manage.sh
./manage.sh start
```

Output:
```
✅ StreamBox v2 berjalan!
🌐 Akses : http://192.168.1.10:8096
👤 Login : admin / admin123
📁 Video : /mnt/hdd1/media
```

### 4. Login pertama

Buka browser → `http://IP-SERVER:8096`

Login dengan:
- **Username**: `admin`
- **Password**: `admin123`

> ⚠️ **Ganti password admin segera** setelah login pertama via Admin Panel → Users.

---

## Struktur File

```
streambox-v2/
├── app.py                  # Flask app + semua API
├── generate_thumbs.py      # Script pre-generate thumbnail saat startup
├── entrypoint.sh           # Docker entrypoint (init DB, start nginx + gunicorn)
├── Dockerfile              # Docker image definition
├── docker-compose.yml      # Service definition + volume mapping
├── manage.sh               # CLI manager (start/stop/logs/dll)
├── requirements.txt        # Python dependencies (flask, gunicorn)
├── .env                    # Konfigurasi (PORT, VIDEO_ROOT)
├── nginx/
│   └── nginx.conf          # Nginx: proxy + X-Accel-Redirect + static files
├── templates/
│   ├── index.html          # Halaman utama (file browser + video player)
│   ├── login.html          # Halaman login
│   └── admin.html          # Admin panel
└── static/
    └── thumbnails/         # (folder, isi di-generate otomatis)
```

### Data persistent (Docker volume `streambox-data`)

| Path dalam container | Isi |
|---|---|
| `/data/streambox.db` | Database SQLite (users, sessions, watch history, HLS jobs, thumbnails) |
| `/data/hls/` | HLS cache (hasil transcode, per-video subfolder) |
| `/data/thumbnails/` | File thumbnail JPEG |

---

## Manajemen via `manage.sh`

```bash
./manage.sh start       # Build image dan jalankan container
./manage.sh stop        # Hentikan container
./manage.sh restart     # Restart container
./manage.sh logs        # Log real-time (Ctrl+C untuk keluar)
./manage.sh status      # Status container + CPU/RAM usage
./manage.sh update      # Rebuild image dari awal dan restart
./manage.sh clean-hls   # Hapus semua cache HLS (hemat storage)
./manage.sh reset       # Reset semua data (DB + HLS + thumbnails)
```

---

## Format Video yang Didukung

| Extension | Direct Stream | HLS Transcode |
|---|---|---|
| `.mp4` | ✅ Ya | Opsional |
| `.webm` | ✅ Ya | Opsional |
| `.mov` | ✅ Ya | Opsional |
| `.mkv` | ❌ | ✅ Ya (background) |
| `.avi` | ❌ | ✅ Ya (background) |
| `.flv` | ❌ | ✅ Ya (background) |
| `.ts` | ❌ | ✅ Ya (background) |
| `.m4v` | ❌ | ✅ Ya (background) |

Format yang bisa **direct stream** (MP4/WebM/MOV) langsung diputar tanpa transcode. Format lain akan di-transcode ke HLS di background saat pertama kali dibuka.

---

## Cara Kerja HLS Transcode

1. User klik video format non-native (misalnya MKV)
2. App cek apakah HLS sudah siap → belum
3. Trigger `start_hls_job()` → FFmpeg jalan di background thread
4. Player polling `/api/hls/status` sampai status `done`
5. Setelah done, player load playlist HLS dan mulai streaming

FFmpeg output: `libx264 + AAC, CRF 23, max 1280px, 6-detik segments`

HLS cache disimpan di `/data/hls/{md5-filepath}/` dan **tidak dihapus otomatis**. Gunakan `./manage.sh clean-hls` jika storage penuh.

---

## API Reference

Semua endpoint API memerlukan autentikasi via cookie `sb_token` atau header `X-Token`.

### Auth

| Method | Endpoint | Keterangan |
|---|---|---|
| `POST` | `/api/login` | Login, set cookie `sb_token` |
| `POST` | `/api/logout` | Logout, hapus session |
| `GET` | `/api/me` | Info user aktif |

**Login request:**
```json
POST /api/login
{"username": "admin", "password": "admin123"}
```

### File Browser

| Method | Endpoint | Keterangan |
|---|---|---|
| `GET` | `/api/files` | List file & folder |
| `GET` | `/api/files?path=subfolder` | List isi subfolder |

**Response:**
```json
{
  "path": "Movies",
  "files": [
    {
      "type": "folder",
      "name": "Action",
      "path": "Movies/Action"
    },
    {
      "type": "video",
      "name": "film.mkv",
      "path": "Movies/film.mkv",
      "size": 1073741824,
      "size_str": "1.0 GB",
      "ext": "mkv",
      "needs_hls": true,
      "hls_ready": false
    }
  ]
}
```

### Streaming

| Method | Endpoint | Keterangan |
|---|---|---|
| `GET` | `/api/stream?path=...` | Stream video langsung (support Range) |
| `POST` | `/api/hls/start` | Mulai transcode HLS |
| `GET` | `/api/hls/status?path=...` | Status transcode (`pending`/`processing`/`done`/`error`) |
| `GET` | `/api/hls/playlist?path=...` | Ambil M3U8 playlist |
| `GET` | `/api/hls/segment-file?key=...&seg=...` | Ambil HLS segment |

### Thumbnail

| Method | Endpoint | Keterangan |
|---|---|---|
| `GET` | `/api/thumbnail?path=...` | Ambil thumbnail (generate otomatis jika belum ada) |
| `POST` | `/api/thumbnail/bulk` | Pre-warm thumbnail untuk list video |

### Watch History

| Method | Endpoint | Keterangan |
|---|---|---|
| `POST` | `/api/progress` | Simpan posisi tonton |
| `GET` | `/api/progress?path=...` | Ambil posisi tonton |
| `GET` | `/api/continue-watching` | List video yang belum selesai |

**Save progress:**
```json
POST /api/progress
{"path": "Movies/film.mkv", "position": 1234.5, "duration": 7200.0}
```

### Admin (role `admin` saja)

| Method | Endpoint | Keterangan |
|---|---|---|
| `GET` | `/api/admin/users` | List semua user |
| `POST` | `/api/admin/users` | Tambah user baru |
| `DELETE` | `/api/admin/users/{id}` | Hapus user |
| `PUT` | `/api/admin/users/{id}/password` | Ganti password |
| `GET` | `/api/admin/hls-jobs` | Monitor semua HLS jobs |
| `POST` | `/api/admin/regenerate-thumbnails` | Regenerasi semua thumbnail |
| `POST` | `/api/faststart` | Apply MP4 faststart ke semua video |

---

## Database Schema

```sql
-- User & autentikasi
users (id, username, password, role, created)
sessions (token, user_id, expires)

-- Riwayat tonton
watch_history (id, user_id, filepath, position, duration, updated)

-- HLS transcode jobs
hls_jobs (filepath, status, progress, created, updated)

-- Thumbnail cache
thumbnails (filepath, thumb_path, video_mtime, thumb_data, generated_at)
```

Password di-hash dengan SHA-256. Session token expire setelah 7 hari.

---

## Konfigurasi Lanjutan

### Ganti port

Edit `.env`:
```env
PORT=9090
```
Restart: `./manage.sh restart`

### Batasi bandwidth streaming

Edit `nginx/nginx.conf`, uncomment baris:
```nginx
location /videos-internal/ {
    ...
    limit_rate 5m;   # 5 MB/s per koneksi
}
```
Rebuild: `./manage.sh update`

### Tambah folder video lain

Edit `docker-compose.yml`:
```yaml
volumes:
  - /mnt/hdd1/media:/videos:ro
  - /mnt/hdd2/series:/videos/series:ro   # folder tambahan
```
Rebuild: `./manage.sh update`

### Resource limit

Edit `docker-compose.yml`:
```yaml
deploy:
  resources:
    limits:
      memory: 1G      # naikkan jika sering transcode besar
      cpus: "2.0"
```

---

## Troubleshooting

### Video tidak muncul di file browser

```bash
# Cek apakah folder video ter-mount
docker exec streambox ls /videos

# Cek log
./manage.sh logs
```

### HLS transcode stuck

```bash
# Cek status job via admin panel atau API
curl -b cookies.txt http://localhost:8096/api/admin/hls-jobs

# Reset HLS cache
./manage.sh clean-hls
```

### Thumbnail tidak muncul

```bash
# Cek FFmpeg tersedia
docker exec streambox ffmpeg -version

# Trigger regenerasi dari admin panel:
# Admin → Regenerate Thumbnails
```

### Container langsung restart

```bash
# Lihat log error
./manage.sh logs

# Atau
docker logs streambox --tail=50
```

### Cek resource usage

```bash
./manage.sh status

# Atau lebih detail
docker stats streambox
```

---

## Keamanan

- Semua route (kecuali `/login`) memerlukan autentikasi
- Session token disimpan di httponly cookie, expire 7 hari
- Path traversal dicegah dengan validasi `VIDEO_ROOT` prefix
- Admin endpoint memerlukan role `admin`
- Video di-mount read-only (`/videos:ro`) — app tidak bisa modifikasi file asli

> ⚠️ StreamBox dirancang untuk **jaringan lokal** (LAN). Tidak disarankan expose langsung ke internet tanpa reverse proxy tambahan (seperti Nginx/Caddy dengan HTTPS).

---

## Changelog

### v2 (current)
- Arsitektur ulang: Nginx + Gunicorn menggantikan Flask dev server
- Thumbnail di-generate dari frame pertama video, di-cache sebagai BLOB di SQLite
- HLS pre-transcode (bukan on-the-fly) untuk stabilitas streaming
- Watch history & resume watching per-user
- Continue Watching widget
- Admin panel: user management, HLS monitor, thumbnail regeneration
- `X-Accel-Redirect` untuk serve file video langsung dari Nginx (efisiensi kernel-level)
- Resource limit via Docker deploy constraints
- `manage.sh` CLI untuk operasi sehari-hari

---

## Lisensi

MIT License — bebas digunakan dan dimodifikasi.
