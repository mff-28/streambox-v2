#!/usr/bin/env python3
"""
generate_thumbs.py — dijalankan saat Docker startup (background).
Scan seluruh VIDEO_ROOT dan generate thumbnail untuk semua video
yang belum punya thumbnail atau mtime-nya berubah.
"""
import os
import sys
import time
import hashlib
import sqlite3
import subprocess
from pathlib import Path

VIDEO_ROOT = os.environ.get("VIDEO_ROOT", "/videos")
DB_PATH    = os.environ.get("DB_PATH",    "/data/streambox.db")
THUMB_DIR  = os.environ.get("THUMB_DIR",  "/data/thumbnails")
THUMB_SIZE = "320:180"
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".ts", ".m4v"}

os.makedirs(THUMB_DIR, exist_ok=True)

# ── Tunggu DB siap dan tabel sudah dibuat (max 30 detik) ──
for i in range(60):
    try:
        if os.path.exists(DB_PATH):
            conn_test = sqlite3.connect(DB_PATH)
            conn_test.execute("SELECT 1 FROM thumbnails LIMIT 1")
            conn_test.close()
            break
    except Exception:
        pass
    time.sleep(0.5)
else:
    print("[generate_thumbs] TIMEOUT tunggu DB, keluar.", flush=True)
    sys.exit(1)

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def get_thumb_path(filepath):
    key = hashlib.md5(filepath.encode()).hexdigest()
    return os.path.join(THUMB_DIR, f"{key}.jpg")

def already_generated(conn, filepath):
    """Return True kalau thumbnail sudah ada dan mtime masih sama."""
    try:
        mtime = os.path.getmtime(filepath)
    except OSError:
        return True  # file hilang, skip

    row = conn.execute(
        "SELECT video_mtime, thumb_data, thumb_path FROM thumbnails WHERE filepath=?",
        (filepath,)
    ).fetchone()

    if not row:
        return False
    if row["video_mtime"] != mtime:
        return False
    # Cek apakah data/file benar-benar ada
    if row["thumb_data"]:
        return True
    if row["thumb_path"] and os.path.exists(row["thumb_path"]):
        return True
    return False

def generate_thumbnail(conn, filepath):
    thumb_path = get_thumb_path(filepath)
    try:
        mtime = os.path.getmtime(filepath)
    except OSError:
        return False

    # Coba 3 posisi seek: 3s, 1s, 0s
    # -ss setelah -i = accurate seek (baca header dulu, baru seek)
    for ss in ["3", "1", "0"]:
        try:
            result = subprocess.run([
                "ffmpeg", "-y",
                "-i", filepath,
                "-ss", ss,
                "-vframes", "1",
                "-vf", (
                    "scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2:black"
                ),
                "-q:v", "3",
                thumb_path
            ], capture_output=True, timeout=30)

            if result.returncode == 0 and os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 500:
                with open(thumb_path, "rb") as f:
                    data = f.read()

                conn.execute(
                    "INSERT INTO thumbnails (filepath, thumb_path, video_mtime, thumb_data, generated_at) "
                    "VALUES (?,?,?,?,datetime('now')) "
                    "ON CONFLICT(filepath) DO UPDATE SET "
                    "thumb_path=excluded.thumb_path, video_mtime=excluded.video_mtime, "
                    "thumb_data=excluded.thumb_data, generated_at=datetime('now')",
                    (filepath, thumb_path, mtime, data)
                )
                conn.commit()
                return True
        except Exception as e:
            print(f"[generate_thumbs] Error {filepath} ss={ss}: {e}", flush=True)

    return False


def main():
    print(f"[generate_thumbs] Mulai scan {VIDEO_ROOT}", flush=True)

    if not os.path.exists(VIDEO_ROOT):
        print(f"[generate_thumbs] VIDEO_ROOT tidak ditemukan: {VIDEO_ROOT}", flush=True)
        return

    conn = get_db()
    videos = [
        str(p) for p in Path(VIDEO_ROOT).rglob("*")
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS
    ]
    videos.sort()

    print(f"[generate_thumbs] Ditemukan {len(videos)} video", flush=True)

    ok = skip = fail = 0
    for filepath in videos:
        name = os.path.basename(filepath)
        if already_generated(conn, filepath):
            skip += 1
            print(f"[generate_thumbs] SKIP  {name}", flush=True)
            continue

        print(f"[generate_thumbs] GEN   {name} ...", flush=True)
        if generate_thumbnail(conn, filepath):
            ok += 1
            print(f"[generate_thumbs] OK    {name}", flush=True)
        else:
            fail += 1
            print(f"[generate_thumbs] FAIL  {name}", flush=True)

        # Jeda kecil agar tidak blokir gunicorn saat startup
        time.sleep(0.1)

    conn.close()
    print(f"[generate_thumbs] Selesai — OK:{ok}  Skip:{skip}  Fail:{fail}", flush=True)


if __name__ == "__main__":
    main()
