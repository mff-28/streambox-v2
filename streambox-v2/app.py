import os
import re
import sqlite3
import subprocess
import mimetypes
import hashlib
import secrets
import threading
import json
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from flask import (Flask, request, jsonify, send_file,
                   render_template, Response, abort, redirect)

app = Flask(__name__)
app.secret_key = secrets.token_hex(32)

# ── CONFIG ───────────────────────────────────────────────────
VIDEO_ROOT  = os.environ.get("VIDEO_ROOT",  "/videos")
DB_PATH     = os.environ.get("DB_PATH",     "/data/streambox.db")
HLS_DIR     = os.environ.get("HLS_DIR",     "/data/hls")
THUMB_DIR   = os.environ.get("THUMB_DIR",   "/data/thumbnails")
THUMB_SIZE  = "320:180"
VIDEO_EXTS  = {".mp4",".mkv",".avi",".mov",".webm",".flv",".ts",".m4v"}
DIRECT_EXTS = {".mp4",".webm",".mov"}

os.makedirs(HLS_DIR,   exist_ok=True)
os.makedirs(THUMB_DIR, exist_ok=True)
os.makedirs("/data",   exist_ok=True)

# ── THREAD POOL untuk thumbnail (max 2 worker) ──────────────
_thumb_executor = ThreadPoolExecutor(max_workers=2)
_thumb_in_progress: set = set()
_thumb_lock = threading.Lock()

# ── DATABASE (thread-local connection pool) ──────────────────
_db_local = threading.local()

def get_db():
    if not getattr(_db_local, "conn", None):
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=2000")
        _db_local.conn = conn
    return _db_local.conn


def get_thumb_record(filepath):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM thumbnails WHERE filepath = ?", (filepath,)
    ).fetchone()
    return dict(row) if row else None


def save_thumb_record(filepath, thumb_path, video_mtime, data=None):
    conn = get_db()
    conn.execute(
        "INSERT INTO thumbnails (filepath, thumb_path, video_mtime, thumb_data, generated_at) VALUES (?,?,?,?,datetime('now')) "
        "ON CONFLICT(filepath) DO UPDATE SET thumb_path=excluded.thumb_path, video_mtime=excluded.video_mtime, "
        "thumb_data=excluded.thumb_data, generated_at=datetime('now')",
        (filepath, thumb_path, video_mtime, data)
    )
    conn.commit()


def init_db():
    conn = get_db()
    c = conn.cursor()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role     TEXT DEFAULT 'user',
            created  TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token    TEXT PRIMARY KEY,
            user_id  INTEGER NOT NULL,
            expires  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS watch_history (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id  INTEGER NOT NULL,
            filepath TEXT NOT NULL,
            position REAL DEFAULT 0,
            duration REAL DEFAULT 0,
            updated  TEXT DEFAULT (datetime('now')),
            UNIQUE(user_id, filepath)
        );
        CREATE TABLE IF NOT EXISTS hls_jobs (
            filepath  TEXT PRIMARY KEY,
            status    TEXT DEFAULT 'pending',
            progress  INTEGER DEFAULT 0,
            created   TEXT DEFAULT (datetime('now')),
            updated   TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS thumbnails (
            filepath     TEXT PRIMARY KEY,
            thumb_path   TEXT NOT NULL,
            video_mtime  REAL NOT NULL,
            thumb_data   BLOB,
            generated_at TEXT DEFAULT (datetime('now'))
        );
    """)
    # Migrasi: tambah kolom thumb_data jika DB lama belum punya
    try:
        c.execute("ALTER TABLE thumbnails ADD COLUMN thumb_data BLOB")
        conn.commit()
    except Exception:
        pass

    pw = hashlib.sha256("admin123".encode()).hexdigest()
    c.execute("INSERT OR IGNORE INTO users (username,password,role) VALUES (?,?,?)",
              ("admin", pw, "admin"))
    conn.commit()

# ── AUTH ─────────────────────────────────────────────────────
def hash_pw(pw): return hashlib.sha256(pw.encode()).hexdigest()

def create_token(user_id):
    token = secrets.token_urlsafe(32)
    expires = (datetime.utcnow() + timedelta(days=7)).isoformat()
    conn = get_db()
    conn.execute("INSERT INTO sessions VALUES (?,?,?)", (token, user_id, expires))
    conn.commit()
    return token

def get_user_from_token(token):
    if not token: return None
    conn = get_db()
    row = conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON s.user_id=u.id "
        "WHERE s.token=? AND s.expires > datetime('now')", (token,)
    ).fetchone()
    return dict(row) if row else None

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.cookies.get("sb_token") or request.headers.get("X-Token")
        user  = get_user_from_token(token)
        if not user:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect("/login")
        request.current_user = user
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.cookies.get("sb_token") or request.headers.get("X-Token")
        user  = get_user_from_token(token)
        if not user or user["role"] != "admin":
            return jsonify({"error": "Forbidden"}), 403
        request.current_user = user
        return f(*args, **kwargs)
    return decorated

# ── THUMBNAIL ────────────────────────────────────────────────
def get_thumb_path(filepath):
    key = hashlib.md5(filepath.encode()).hexdigest()
    return os.path.join(THUMB_DIR, f"{key}.jpg")

def get_video_mtime(filepath):
    try:
        return os.path.getmtime(filepath)
    except OSError:
        return 0.0


def generate_thumbnail(filepath):
    """
    Ambil frame PERTAMA video (detik ke-0).
    Simpan ke file disk + kolom thumb_data (BLOB) di DB.
    Return bytes jika sukses, None jika gagal.
    """
    thumb_path  = get_thumb_path(filepath)
    video_mtime = get_video_mtime(filepath)

    # Cache hit: record valid + mtime sama
    record = get_thumb_record(filepath)
    if record and record.get("video_mtime") == video_mtime:
        if record.get("thumb_data"):
            return bytes(record["thumb_data"])
        if record.get("thumb_path") and os.path.exists(record["thumb_path"]):
            with open(record["thumb_path"], "rb") as f:
                return f.read()

    # Generate: coba beberapa posisi (3s, 1s, 0s) agar lebih reliable
    # PENTING: -ss diletakkan SETELAH -i supaya ffmpeg baca header dulu
    # lalu seek — ini menghindari blank/hitam pada banyak format video.
    seek_times = ["3", "1", "0"]
    for ss in seek_times:
        try:
            result = subprocess.run([
                "ffmpeg", "-y",
                "-i", filepath,
                "-ss", ss,
                "-vframes", "1",
                "-vf", (
                    f"scale=320:180:force_original_aspect_ratio=decrease,"
                    f"pad=320:180:(ow-iw)/2:(oh-ih)/2:black"
                ),
                "-q:v", "3",
                thumb_path
            ], capture_output=True, timeout=30)

            if result.returncode == 0 and os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 500:
                with open(thumb_path, "rb") as f:
                    data = f.read()
                save_thumb_record(filepath, thumb_path, video_mtime, data)
                print(f"[Thumbnail] OK  {os.path.basename(filepath)} (ss={ss}s)")
                return data
        except Exception as e:
            print(f"[Thumbnail] Error {filepath} ss={ss}: {e}")

    print(f"[Thumbnail] FAIL {os.path.basename(filepath)} — semua posisi gagal")
    return None


def queue_thumbnail(filepath: str):
    """Queue thumbnail ke ThreadPoolExecutor (max 2 worker). Skip jika sudah antri."""
    with _thumb_lock:
        if filepath in _thumb_in_progress:
            return
        _thumb_in_progress.add(filepath)

    def _task():
        try:
            generate_thumbnail(filepath)
        finally:
            with _thumb_lock:
                _thumb_in_progress.discard(filepath)

    _thumb_executor.submit(_task)


def get_video_duration(filepath):
    try:
        probe = subprocess.run([
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_format", filepath
        ], capture_output=True, text=True, timeout=10)
        if probe.returncode == 0:
            info = json.loads(probe.stdout)
            return float(info.get("format", {}).get("duration", 0))
    except Exception:
        pass
    return 0

# ── FASTSTART (MP4) ──────────────────────────────────────────
def apply_faststart(filepath):
    ext = Path(filepath).suffix.lower()
    if ext != ".mp4":
        return filepath
    tmp = filepath + ".faststart.mp4"
    try:
        result = subprocess.run([
            "ffmpeg", "-y", "-i", filepath,
            "-c", "copy", "-movflags", "+faststart", tmp
        ], capture_output=True, timeout=120)
        if result.returncode == 0 and os.path.exists(tmp):
            os.replace(tmp, filepath)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
    return filepath

# ── HLS (pre-transcode, bukan on-the-fly) ───────────────────
def get_hls_dir(filepath):
    key = hashlib.md5(filepath.encode()).hexdigest()
    return os.path.join(HLS_DIR, key)

def get_hls_playlist(filepath):
    return os.path.join(get_hls_dir(filepath), "index.m3u8")

def is_hls_ready(filepath):
    return os.path.exists(get_hls_playlist(filepath))

def hls_job_status(filepath):
    conn = get_db()
    row = conn.execute(
        "SELECT status, progress FROM hls_jobs WHERE filepath=?", (filepath,)
    ).fetchone()
    return dict(row) if row else None

_hls_locks: dict = {}
_hls_global_lock = threading.Lock()

def _get_hls_lock(filepath):
    with _hls_global_lock:
        if filepath not in _hls_locks:
            _hls_locks[filepath] = threading.Lock()
        return _hls_locks[filepath]

def start_hls_job(filepath):
    """Pre-transcode ke HLS di background. Tidak spawn dobel."""
    lock = _get_hls_lock(filepath)
    if not lock.acquire(blocking=False):
        return

    status = hls_job_status(filepath)
    if status and status["status"] == "done":
        lock.release()
        return

    conn = get_db()
    conn.execute(
        "INSERT INTO hls_jobs (filepath,status,progress) VALUES (?,?,?) "
        "ON CONFLICT(filepath) DO UPDATE SET status='processing',progress=0,updated=datetime('now')",
        (filepath, "processing", 0)
    )
    conn.commit()

    def run():
        hls_out  = get_hls_dir(filepath)
        os.makedirs(hls_out, exist_ok=True)
        playlist = os.path.join(hls_out, "index.m3u8")
        try:
            proc = subprocess.run([
                "ffmpeg", "-y",
                "-i", filepath,
                "-c:v", "libx264",
                "-preset", "fast",
                "-crf", "23",
                "-c:a", "aac",
                "-b:a", "128k",
                "-vf", "scale=min(iw\\,1280):min(ih\\,720):force_original_aspect_ratio=decrease",
                "-hls_time", "6",
                "-hls_playlist_type", "vod",
                "-hls_segment_filename", os.path.join(hls_out, "seg%04d.ts"),
                playlist
            ], capture_output=True, timeout=3600)

            c = get_db()
            if proc.returncode == 0 and os.path.exists(playlist):
                c.execute(
                    "UPDATE hls_jobs SET status='done',progress=100,updated=datetime('now') WHERE filepath=?",
                    (filepath,)
                )
            else:
                c.execute(
                    "UPDATE hls_jobs SET status='error',updated=datetime('now') WHERE filepath=?",
                    (filepath,)
                )
            c.commit()
        except Exception as e:
            print(f"[HLS] Error {filepath}: {e}")
            c = get_db()
            c.execute(
                "UPDATE hls_jobs SET status='error',updated=datetime('now') WHERE filepath=?",
                (filepath,)
            )
            c.commit()
        finally:
            lock.release()

    threading.Thread(target=run, daemon=True).start()

# ── FILE SCANNER ─────────────────────────────────────────────
def fmt_size(b):
    for u in ["B","KB","MB","GB","TB"]:
        if b < 1024: return f"{b:.1f} {u}"
        b /= 1024
    return f"{b:.1f} PB"

def scan_directory(path=None):
    root = Path(path or VIDEO_ROOT)
    if not root.exists(): return []
    results = []
    try:
        entries = sorted(root.iterdir(), key=lambda e: (e.is_file(), e.name.lower()))
    except PermissionError:
        return []
    for entry in entries:
        rel = str(entry.relative_to(VIDEO_ROOT))
        if entry.is_dir():
            results.append({"type":"folder","name":entry.name,"path":rel})
        elif entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
            size = entry.stat().st_size
            ext  = entry.suffix.lower().lstrip(".")
            needs_hls = entry.suffix.lower() not in DIRECT_EXTS
            hls_ready = is_hls_ready(str(entry))
            results.append({
                "type":      "video",
                "name":      entry.name,
                "path":      rel,
                "size":      size,
                "size_str":  fmt_size(size),
                "ext":       ext,
                "needs_hls": needs_hls,
                "hls_ready": hls_ready,
            })
    return results

# ── PAGES ────────────────────────────────────────────────────
@app.route("/")
@login_required
def index():
    files = scan_directory(VIDEO_ROOT)
    videos = [f for f in files if f['type'] == 'video']
    return render_template("index.html", user=request.current_user, videos=videos)

@app.route("/login")
def login_page():
    return render_template("login.html")

@app.route("/admin")
@admin_required
def admin_page():
    return render_template("admin.html", user=request.current_user)

# ── AUTH API ─────────────────────────────────────────────────
@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.json or {}
    username = data.get("username","").strip()
    password = hash_pw(data.get("password",""))
    conn = get_db()
    user = conn.execute(
        "SELECT * FROM users WHERE username=? AND password=?",
        (username, password)
    ).fetchone()
    if not user:
        return jsonify({"error": "Username atau password salah"}), 401
    token = create_token(user["id"])
    resp  = jsonify({"ok": True, "username": user["username"], "role": user["role"]})
    resp.set_cookie("sb_token", token, max_age=60*60*24*7, httponly=True, samesite="Lax")
    return resp

@app.route("/api/logout", methods=["POST"])
def api_logout():
    token = request.cookies.get("sb_token")
    if token:
        conn = get_db()
        conn.execute("DELETE FROM sessions WHERE token=?", (token,))
        conn.commit()
    resp = jsonify({"ok": True})
    resp.delete_cookie("sb_token")
    return resp

@app.route("/api/me")
@login_required
def api_me():
    return jsonify({"username": request.current_user["username"],
                    "role":     request.current_user["role"]})

# ── FILES API ────────────────────────────────────────────────
@app.route("/api/files")
@login_required
def api_files():
    subpath = request.args.get("path", "")
    safe = os.path.normpath(os.path.join(VIDEO_ROOT, subpath))
    if not safe.startswith(VIDEO_ROOT):
        return jsonify({"error": "Invalid path"}), 400
    files = scan_directory(safe)
    return jsonify({"path": subpath, "files": files})

# ── THUMBNAIL API ────────────────────────────────────────────
@app.route("/api/thumbnail")
@login_required
def api_thumbnail():
    rel  = request.args.get("path","")
    full = os.path.normpath(os.path.join(VIDEO_ROOT, rel))
    if not full.startswith(VIDEO_ROOT) or not os.path.isfile(full):
        abort(404)

    video_mtime = get_video_mtime(full)
    record = get_thumb_record(full)

    if record and record.get("video_mtime") == video_mtime:
        # Prioritas 1: Return BLOB dari DB
        if record.get("thumb_data"):
            resp = Response(bytes(record["thumb_data"]), mimetype="image/jpeg")
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp
        # Prioritas 2: X-Accel-Redirect ke file
        if record.get("thumb_path") and os.path.exists(record["thumb_path"]):
            resp = Response()
            resp.headers["X-Accel-Redirect"] = f"/thumb-internal/{os.path.basename(record['thumb_path'])}"
            resp.headers["Content-Type"] = "image/jpeg"
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp

    # Belum ada / expired → queue background, return placeholder SVG
    queue_thumbnail(full)
    svg = """<svg xmlns='http://www.w3.org/2000/svg' width='320' height='180'>
      <rect width='320' height='180' fill='#0d1117'/>
      <text x='160' y='100' font-family='sans-serif' font-size='48'
            text-anchor='middle' fill='#2a2f3a'>&#9654;</text></svg>"""
    resp = Response(svg, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/api/thumbnail/bulk", methods=["POST"])
@login_required
def api_thumbnail_bulk():
    """Pre-warm cache thumbnail untuk list video (max 50)."""
    data  = request.json or {}
    paths = data.get("paths", [])[:50]
    queued = 0
    for rel in paths:
        full = os.path.normpath(os.path.join(VIDEO_ROOT, rel))
        if full.startswith(VIDEO_ROOT) and os.path.isfile(full):
            record    = get_thumb_record(full)
            mtime     = get_video_mtime(full)
            needs_gen = not record or record.get("video_mtime") != mtime or not record.get("thumb_data")
            if needs_gen:
                queue_thumbnail(full)
                queued += 1
    return jsonify({"ok": True, "queued": queued})


# ── STREAM API ───────────────────────────────────────────────
@app.route("/api/stream")
@login_required
def api_stream():
    rel  = request.args.get("path","")
    full = os.path.normpath(os.path.join(VIDEO_ROOT, rel))
    if not full.startswith(VIDEO_ROOT) or not os.path.isfile(full):
        abort(404)

    file_size = os.path.getsize(full)
    mime, _   = mimetypes.guess_type(full)
    if not mime: mime = "video/mp4"

    range_header = request.headers.get("Range")
    if not range_header:
        resp = Response()
        resp.headers["X-Accel-Redirect"] = f"/videos-internal/{rel}"
        resp.headers["Content-Type"]     = mime
        return resp

    match  = re.search(r"bytes=(\d+)-(\d*)", range_header)
    start  = int(match.group(1))
    end    = int(match.group(2)) if match.group(2) else file_size - 1
    end    = min(end, file_size - 1)
    length = end - start + 1

    def generate():
        with open(full, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining:
                chunk = f.read(min(65536, remaining))
                if not chunk: break
                remaining -= len(chunk)
                yield chunk

    return Response(generate(), 206, headers={
        "Content-Range":  f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges":  "bytes",
        "Content-Length": str(length),
        "Content-Type":   mime,
    })

# ── HLS API ──────────────────────────────────────────────────
@app.route("/api/hls/start", methods=["POST"])
@login_required
def api_hls_start():
    data = request.json or {}
    rel  = data.get("path","")
    full = os.path.normpath(os.path.join(VIDEO_ROOT, rel))
    if not full.startswith(VIDEO_ROOT) or not os.path.isfile(full):
        return jsonify({"error": "File tidak ditemukan"}), 404
    if is_hls_ready(full):
        return jsonify({"status": "done"})
    start_hls_job(full)
    return jsonify({"status": "processing"})

@app.route("/api/hls/status")
@login_required
def api_hls_status():
    rel  = request.args.get("path","")
    full = os.path.normpath(os.path.join(VIDEO_ROOT, rel))
    if not full.startswith(VIDEO_ROOT):
        return jsonify({"status": "error"}), 400
    if is_hls_ready(full):
        return jsonify({"status": "done"})
    job = hls_job_status(full)
    if job:
        return jsonify({"status": job["status"], "progress": job["progress"]})
    return jsonify({"status": "pending"})

@app.route("/api/hls/playlist")
@login_required
def api_hls_playlist():
    rel  = request.args.get("path","")
    full = os.path.normpath(os.path.join(VIDEO_ROOT, rel))
    if not full.startswith(VIDEO_ROOT) or not os.path.isfile(full):
        abort(403)
    playlist = get_hls_playlist(full)
    if not os.path.exists(playlist):
        abort(404)

    with open(playlist, "r") as f:
        content = f.read()

    hls_key  = hashlib.md5(full.encode()).hexdigest()
    base_url = f"/api/hls/segment-file?key={hls_key}&seg="
    content  = re.sub(
        r"^(seg\d+\.ts)$",
        lambda m: base_url + m.group(1),
        content,
        flags=re.MULTILINE
    )
    return content, 200, {"Content-Type": "application/x-mpegURL"}

@app.route("/api/hls/segment-file")
@login_required
def api_hls_segment_file():
    key      = request.args.get("key","")
    seg_name = request.args.get("seg","")
    if not key or not seg_name or not re.match(r"seg\d+\.ts$", seg_name):
        abort(400)
    seg_path = os.path.normpath(os.path.join(HLS_DIR, key, seg_name))
    if not seg_path.startswith(HLS_DIR) or not os.path.isfile(seg_path):
        abort(404)
    resp = Response()
    resp.headers["X-Accel-Redirect"] = f"/hls-internal/{key}/{seg_name}"
    resp.headers["Content-Type"]     = "video/MP2T"
    resp.headers["Cache-Control"]    = "private, max-age=86400"
    return resp

# ── FASTSTART API ─────────────────────────────────────────────
@app.route("/api/faststart", methods=["POST"])
@admin_required
def api_faststart():
    def run():
        root = Path(VIDEO_ROOT)
        for f in root.rglob("*.mp4"):
            apply_faststart(str(f))
    threading.Thread(target=run, daemon=True).start()
    return jsonify({"ok": True, "message": "Faststart berjalan di background"})

# ── WATCH HISTORY ────────────────────────────────────────────
@app.route("/api/progress", methods=["POST"])
@login_required
def api_save_progress():
    data = request.json or {}
    uid  = request.current_user["id"]
    conn = get_db()
    conn.execute("""
        INSERT INTO watch_history (user_id, filepath, position, duration, updated)
        VALUES (?,?,?,?,datetime('now'))
        ON CONFLICT(user_id,filepath) DO UPDATE
        SET position=excluded.position, duration=excluded.duration, updated=excluded.updated
    """, (uid, data.get("path",""), float(data.get("position",0)), float(data.get("duration",0))))
    conn.commit()
    return jsonify({"ok": True})

@app.route("/api/progress")
@login_required
def api_get_progress():
    rel = request.args.get("path","")
    uid = request.current_user["id"]
    conn = get_db()
    row  = conn.execute(
        "SELECT position, duration FROM watch_history WHERE user_id=? AND filepath=?",
        (uid, rel)
    ).fetchone()
    return jsonify(dict(row) if row else {"position": 0, "duration": 0})

@app.route("/api/continue-watching")
@login_required
def api_continue_watching():
    uid = request.current_user["id"]
    conn = get_db()
    rows = conn.execute("""
        SELECT filepath, position, duration, updated
        FROM watch_history
        WHERE user_id=? AND position > 10 AND (duration=0 OR position < duration*0.95)
        ORDER BY updated DESC LIMIT 10
    """, (uid,)).fetchall()
    result = []
    for r in rows:
        full = os.path.normpath(os.path.join(VIDEO_ROOT, r["filepath"]))
        if os.path.exists(full):
            result.append({
                "path":     r["filepath"],
                "name":     Path(r["filepath"]).name,
                "position": r["position"],
                "duration": r["duration"],
                "ext":      Path(r["filepath"]).suffix.lower().lstrip("."),
                "percent":  int(r["position"] / r["duration"] * 100) if r["duration"] else 0,
            })
    return jsonify(result)

# ── ADMIN API ─────────────────────────────────────────────────
@app.route("/api/admin/users", methods=["GET"])
@admin_required
def api_list_users():
    conn = get_db()
    users = conn.execute("SELECT id,username,role,created FROM users").fetchall()
    return jsonify([dict(u) for u in users])

@app.route("/api/admin/users", methods=["POST"])
@admin_required
def api_add_user():
    data = request.json or {}
    username = data.get("username","").strip()
    password = data.get("password","")
    role     = data.get("role","user")
    if not username or not password:
        return jsonify({"error": "Username dan password wajib diisi"}), 400
    try:
        conn = get_db()
        conn.execute("INSERT INTO users (username,password,role) VALUES (?,?,?)",
                     (username, hash_pw(password), role))
        conn.commit()
        return jsonify({"ok": True})
    except Exception:
        return jsonify({"error": "Username sudah ada"}), 409

@app.route("/api/admin/users/<int:uid>", methods=["DELETE"])
@admin_required
def api_delete_user(uid):
    if uid == request.current_user["id"]:
        return jsonify({"error": "Tidak bisa hapus diri sendiri"}), 400
    conn = get_db()
    conn.execute("DELETE FROM users WHERE id=?", (uid,))
    conn.commit()
    return jsonify({"ok": True})

@app.route("/api/admin/users/<int:uid>/password", methods=["PUT"])
@admin_required
def api_change_password(uid):
    data = request.json or {}
    pw = data.get("password","")
    if not pw:
        return jsonify({"error": "Password kosong"}), 400
    conn = get_db()
    conn.execute("UPDATE users SET password=? WHERE id=?", (hash_pw(pw), uid))
    conn.commit()
    return jsonify({"ok": True})

@app.route("/api/admin/hls-jobs")
@admin_required
def api_hls_jobs():
    conn = get_db()
    rows = conn.execute(
        "SELECT filepath, status, progress, updated FROM hls_jobs ORDER BY updated DESC"
    ).fetchall()
    return jsonify([dict(r) for r in rows])

@app.route("/api/admin/regenerate-thumbnails", methods=["POST"])
@admin_required
def api_regenerate_thumbnails():
    """Hapus semua record thumbnail lama dan queue ulang semua video."""
    def run():
        root  = Path(VIDEO_ROOT)
        count = 0
        for entry in root.rglob("*"):
            if entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
                conn = get_db()
                conn.execute("DELETE FROM thumbnails WHERE filepath=?", (str(entry),))
                conn.commit()
                queue_thumbnail(str(entry))
                count += 1
        print(f"[Thumbnail] Queued {count} thumbnails untuk regenerasi")
    threading.Thread(target=run, daemon=True).start()
    return jsonify({"ok": True, "message": "Regenerasi thumbnail dimulai di background"})

# ── MAIN ─────────────────────────────────────────────────────
if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", 8080))
    print(f"\n🎬 StreamBox v2 running on http://0.0.0.0:{port}")
    print(f"📁 Video root  : {VIDEO_ROOT}")
    print(f"📦 HLS cache   : {HLS_DIR}")
    print(f"🖼  Thumbnails  : {THUMB_DIR}")
    print(f"👤 Default login: admin / admin123\n")
    app.run(host="0.0.0.0", port=8080, debug=False, threaded=True)
