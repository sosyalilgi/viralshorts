"""
Mobile-friendly web UI for AutoShorts AI.

Starts generation jobs, streams their log, and lists the finished videos for
download — so a short can be produced and saved from a phone.

    python webapp.py --host 0.0.0.0 --port 8000

Set APP_PASSWORD to expose it beyond localhost. Without it the server refuses
any host but 127.0.0.1: an open instance lets anyone burn your Gemini and
Pexels quota.
"""
import argparse
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from functools import wraps

import requests
from dotenv import load_dotenv
from flask import (Flask, abort, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

from modules import (activity, ceo_agent, countdown, pipeline_guard, quiet,
                     run_log, slot_optimizer, telegram_bot, win_tasks)
from modules.paths import ensure_ffmpeg_on_path

load_dotenv()
ensure_ffmpeg_on_path()
activity.backfill()

# Tek deploy / çakışma önleme: Windows geliştirme ortamında otomasyon kapatılır,
# Ubuntu/Docker üretim ortamında açık kalır. Varsayılan = açık (geriye uyumlu).
AUTOMATION_ENABLED = (os.getenv("AUTOMATION_ENABLED") or "true").strip().lower() \
    in ("1", "true", "yes", "on")

if AUTOMATION_ENABLED:
    telegram_bot.start()
    threading.Thread(
        target=countdown.reminder_loop,
        args=(activity.emit,),
        daemon=True,
        name="countdown-reminders",
    ).start()
    threading.Thread(
        target=slot_optimizer.optimizer_loop,
        daemon=True,
        name="slot-optimizer",
    ).start()
    threading.Thread(
        target=pipeline_guard.loop,
        daemon=True,
        name="pipeline-healer",
    ).start()
    threading.Thread(
        target=ceo_agent.loop,
        daemon=True,
        name="ceo-agent",
    ).start()
else:
    print("ℹ️ AUTOMATION_ENABLED=false — otomatik üretim/Telegram/healer/CEO kapalı "
          "(bu ortam geliştirme/repo rolünde).")

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
FINAL_DIR = os.path.join(PROJECT_ROOT, "assets", "final")

_FFMPEG_VERSION = None


def _local_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except Exception:
        return "bilinmiyor"
    finally:
        sock.close()


def _boot_time():
    return win_tasks.boot_time()


def _scheduled_tasks():
    tasks = win_tasks.task_list()
    return [
        {
            "name": task.get("name", ""),
            "state": task.get("state", ""),
            "next": task.get("next", ""),
            "last": task.get("last", ""),
            "result": task.get("result", ""),
        }
        for task in tasks
    ]


def _ffmpeg_version():
    global _FFMPEG_VERSION
    if _FFMPEG_VERSION is None:
        try:
            raw = quiet.check_output(
                [shutil.which("ffmpeg") or "ffmpeg", "-version"],
                stderr=subprocess.DEVNULL, text=True, timeout=10,
            )
            _FFMPEG_VERSION = raw.splitlines()[0][:120]
        except Exception:
            _FFMPEG_VERSION = "bulunamadı"
    return _FFMPEG_VERSION


_THUMB_DIR = os.path.join(PROJECT_ROOT, ".mp", "thumbnails")
_THUMB_LOCK = threading.Lock()
_DURATION_CACHE = {}


def _format_duration(seconds):
    if not seconds or seconds <= 0:
        return "--:--"
    seconds = int(seconds)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _video_duration(path, mtime):
    """ffprobe ile süre; mtime başına bir kez önbelleğe alınır."""
    key = (path, mtime)
    if key in _DURATION_CACHE:
        return _format_duration(_DURATION_CACHE[key])
    seconds = 0
    try:
        probe = shutil.which("ffprobe") or "ffprobe"
        raw = quiet.check_output(
            [probe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            stderr=subprocess.DEVNULL, text=True, timeout=10,
        ).strip()
        seconds = float(raw)
    except Exception:
        seconds = 0
    _DURATION_CACHE[key] = seconds
    return _format_duration(seconds)


def ensure_thumbnail(name):
    """Her video için gerçek bir poster üretir; asla boş/kırık görüntü bırakmaz."""
    name = os.path.basename(name)
    out = os.path.join(_THUMB_DIR, os.path.splitext(name)[0] + ".jpg")
    if os.path.exists(out) and os.path.getsize(out) > 1000:
        return out
    with _THUMB_LOCK:
        if os.path.exists(out) and os.path.getsize(out) > 1000:
            return out
        try:
            os.makedirs(_THUMB_DIR, exist_ok=True)
            source = os.path.join(FINAL_DIR, name)
            ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
            if os.path.isfile(source):
                for seek in ("1", "0.2", "0"):
                    quiet.run(
                        [ffmpeg_bin, "-y", "-ss", seek, "-i", source,
                         "-frames:v", "1", "-q:v", "3", "-vf", "scale=540:-1", out],
                        capture_output=True, timeout=30,
                    )
                    if os.path.exists(out) and os.path.getsize(out) > 1000:
                        return out
            # Son çare: sabit renkli geçerli bir JPEG (kırık <img> olmasın).
            quiet.run(
                [ffmpeg_bin, "-y", "-f", "lavfi", "-i",
                 "color=c=0x171922:s=540x960:d=1", "-frames:v", "1",
                 "-q:v", "3", out],
                capture_output=True, timeout=20,
            )
        except Exception:
            pass
    return out if os.path.exists(out) and os.path.getsize(out) > 100 else None


def monitor_snapshot():
    """Everything the status page needs, in one cheap call."""
    from modules import intelligence, llm, llm_guard, retry_manager, telegram

    disk = shutil.disk_usage(PROJECT_ROOT)
    registry = intelligence.load_registry()
    videos = []
    for entry in registry[:6]:
        upload = entry.get("upload") or {}
        videos.append({
            "filename": entry.get("filename"),
            "topic": (entry.get("topic") or "")[:90],
            "status": upload.get("status") or "yok",
            "verified": upload.get("verified"),
            "privacy": upload.get("privacy"),
            "url": upload.get("url"),
            "attempts": len(entry.get("upload_attempts") or []),
        })

    # Sunucu / konteyner bilgileri (Telegram 🩺 Kontrol raporunda da kullanılır).
    def _container_uptime():
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                seconds = int(float(f.read().split()[0]))
            days, rem = divmod(seconds, 86400)
            hours, rem = divmod(rem, 3600)
            minutes = rem // 60
            if days:
                return f"{days}g {hours}s"
            if hours:
                return f"{hours}s {minutes}dk"
            return f"{minutes}dk"
        except Exception:
            return "?"

    def _tunnel_alive():
        # cloudflared VM host'unda calisiyor, container icinden gorunmez.
        # Tunelin sagligini public URL'e kisa bir HEAD istegiyle olc.
        url = (os.getenv("PUBLIC_TUNNEL_URL") or "").strip()
        if not url:
            return False
        try:
            response = requests.head(url, timeout=8, allow_redirects=True)
            return response.status_code < 500
        except Exception:
            try:
                response = requests.get(url, timeout=8, allow_redirects=True)
                return response.status_code < 500
            except Exception:
                return False

    server = {
        "platform": "docker" if os.path.exists("/.dockerenv") else (
            "windows" if os.name == "nt" else "linux"),
        "timezone": os.getenv("TZ") or "sistem",
        "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S %Z"),
        "uptime": _container_uptime(),
        "tunnel": _tunnel_alive(),
        "videos_count": len(registry),
    }

    return {
        "now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "server": server,
        "pc": {
            "hostname": socket.gethostname(),
            "ip": _local_ip(),
            "boot": _boot_time(),
            "python": platform.python_version(),
            "ffmpeg": _ffmpeg_version(),
            "disk_total_gb": round(disk.total / 1024 ** 3, 1),
            "disk_free_gb": round(disk.free / 1024 ** 3, 1),
            "webapp": "çalışıyor",
        },
        "services": {
            "freellmapi": llm_guard.is_alive(),
            "model_count": len(llm.discover_models()),
            "model_base": (os.getenv("LLM_BASE_URL") or "http://127.0.0.1:31415/v1"),
            "upload_retries_pending": len(retry_manager.pending()),
            "telegram": telegram.status(),
            "scheduler_state": os.path.join(PROJECT_ROOT, ".mp", "scheduler_state.json"),
        },
        "tasks": _scheduled_tasks(),
        "platform": "windows" if os.name == "nt" else (
            "docker" if os.path.exists("/.dockerenv") else "linux"),
        "automation_enabled": AUTOMATION_ENABLED,
        "videos": videos,
    }

VOICES = [
    ("en-US-AvaNeural", "Ava — US female"),
    ("en-US-AndrewNeural", "Andrew — US male"),
    ("en-GB-SoniaNeural", "Sonia — UK female"),
    ("en-GB-RyanNeural", "Ryan — UK male"),
    ("en-AU-NatashaNeural", "Natasha — AU female"),
    ("pt-BR-FranciscaNeural", "Francisca — BR female"),
    ("pt-BR-AntonioNeural", "Antonio — BR male"),
]

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)


class Job:
    """
    Tracks the one generation run allowed at a time. Rendering saturates the
    CPU, so a second concurrent run would only make both slower.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self.lines = []
        self.started_at = None
        self.finished_at = None
        self.returncode = None
        self.command = None

    @property
    def running(self):
        return self.process is not None and self.process.poll() is None

    def start(self, argv):
        with self.lock:
            if self.running:
                return False
            self.lines = []
            self.started_at = datetime.now()
            self.finished_at = None
            self.returncode = None
            self.command = " ".join(argv[1:])
            activity.emit("webapp", "info", "başlatma",
                          f"Web arayüzünden üretim başlatıldı: {self.command}")
            self.process = quiet.Popen(
                argv,
                cwd=PROJECT_ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                # Unbuffered child output, otherwise the log only appears at the end.
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )

        threading.Thread(target=self._drain, daemon=True).start()
        return True

    def _drain(self):
        process = self.process
        for line in process.stdout:
            line = line.rstrip()
            # ffmpeg's progress carriage-returns would flood the log.
            if not line or line.startswith("frame=") or line.startswith("["):
                continue
            self.lines.append(line)
            # Keep memory bounded on long batches.
            if len(self.lines) > 2000:
                del self.lines[:500]
        process.wait()
        self.returncode = process.returncode
        self.finished_at = datetime.now()
        activity.emit(
            "webapp",
            "success" if self.returncode == 0 else "error",
            "bitiş",
            f"Üretim {'tamamlandı' if self.returncode == 0 else 'hata verdi'} (kod {self.returncode})",
        )

    def stop(self):
        with self.lock:
            if self.running:
                self.process.terminate()
                self.lines.append("🛑 Stopped by user.")
                activity.emit("webapp", "warn", "bitiş", "Kullanıcı üretimi durdurdu.")
                return True
        return False

    def snapshot(self):
        return {
            "running": self.running,
            "lines": list(self.lines),
            "returncode": self.returncode,
            "command": self.command,
            "started_at": self.started_at.strftime("%H:%M:%S") if self.started_at else None,
        }


job = Job()
analyst_state = {"running": False, "last": None}


def password_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not os.getenv("APP_PASSWORD") or session.get("authed"):
            return view(*args, **kwargs)
        return redirect(url_for("login", next=request.path))
    return wrapper


def summarize_pool(record):
    """Turn a production record into short, human-readable Turkish lines."""
    if not record:
        return None

    direction = record.get("creative_direction") or {}
    if direction.get("niche"):
        direction_text = " · ".join(
            x for x in (direction.get("niche"), direction.get("hook"),
                        direction.get("storyline")) if x
        )
    else:
        direction_text = "Önceki üretim (yön kaydı yok)"

    originality = record.get("originality") or {}
    if originality.get("ok") is True:
        worst = (originality.get("worst") or {}).get("similarity", 0)
        originality_text = f"Özgün ✓ (benzerlik {worst:.2f})"
    elif originality.get("ok") is False:
        originality_text = "⚠️ Benzerlik uyarısı"
    else:
        originality_text = "Kayıt yok (eski video)"

    source = record.get("script_source") or {}
    engine = source.get("engine") or "Bilinmiyor"
    if engine == "freellmapi":
        llm_text = f"FreeLLMAPI · {source.get('model', 'auto')}"
    else:
        llm_text = engine

    assets = record.get("assets") or {}
    provider = assets.get("provider") or "bilinmiyor"
    api_text = "API kullanıldı" if assets.get("api_used") else "API yok / yerel üretim"
    visual_text = f"{provider} · {api_text} · {len(assets.get('scenes') or [])} sahne"

    audio = record.get("audio") or {}
    atempo = audio.get("atempo")
    audio_text = "Edge TTS"
    if audio.get("voice"):
        audio_text += f" · {audio['voice']}"
    if atempo and atempo != 1:
        audio_text += f" · hız {atempo}x"

    details = (record.get("render") or {}).get("details") or {}
    render_text = "1080×1920 · altyazı · özel thumbnail · BGM"

    upload = record.get("upload") or {}
    if upload.get("url"):
        upload_text = f"{upload.get('privacy', 'private')} · {upload['url']}"
    else:
        upload_text = "Henüz yayınlanmadı"

    creative = record.get("creative") or {}
    if creative.get("candidates"):
        creative_text = (
            f"Fusion {len(creative['candidates'])} aday · "
            f"hook: {(creative.get('rank') or {}).get('model')} · "
            f"hakem: {(creative.get('judge') or {}).get('model')}"
        )
    else:
        creative_text = "Tek model"

    guard = record.get("guard") or {}
    guard_text = (
        f"{'Geçti' if guard.get('ok') else 'UYARI'} · {guard.get('model', '—')}"
        if guard.get("model") else "—"
    )

    vqa = record.get("visual_qa") or {}
    thumb_info = vqa.get("thumbnail") or {}
    cap_info = vqa.get("captions") or {}
    if thumb_info.get("model"):
        visual_text = (
            f"Thumbnail: {thumb_info['model']} · kare #{thumb_info.get('chosen_index', '?')} · "
            f"altyazı: {'OK' if cap_info.get('ok') else 'kontrol et'} ({cap_info.get('ratio', 'n/a')})"
        )
    else:
        visual_text = "—"

    meta = upload.get("metadata") or {}
    tags = meta.get("tags") or []
    return {
        "topic": record.get("topic") or "—",
        "language": "İngilizce" if record.get("language") == "en" else "Portekizce",
        "direction": direction_text,
        "script": [s.get("text", "") for s in (record.get("script") or [])[:6]],
        "originality": originality_text,
        "creative": creative_text,
        "guard": guard_text,
        "llm": llm_text,
        "audio": audio_text,
        "visuals": visual_text,
        "render": render_text,
        "avatar": (", ".join(str(x) for x in details.get("avatar_scenes", []))
                   if isinstance(details.get("avatar_scenes"), list) else "—"),
        "visual": visual_text,
        "upload": upload_text,
        "title": meta.get("title") or "—",
        "tags": ", ".join(tags[:7]) + (" …" if len(tags) > 7 else ""),
    }


def list_videos():
    if not os.path.isdir(FINAL_DIR):
        return []

    videos = []
    for name in os.listdir(FINAL_DIR):
        if not name.endswith(".mp4"):
            continue
        path = os.path.join(FINAL_DIR, name)
        stat = os.stat(path)
        info = {
            "name": name,
            "pool": None,
            "summary": None,
            "size_mb": round(stat.st_size / (1024 * 1024), 1),
            "created": datetime.fromtimestamp(stat.st_mtime).strftime("%d/%m %H:%M"),
            "mtime": stat.st_mtime,
            "duration": _video_duration(path, stat.st_mtime),
            "thumb": bool(ensure_thumbnail(name)),
        }
        from modules import intelligence

        info["title"] = "Shorts video"
        for record in intelligence.load_registry():
            if record.get("filename") == name:
                info["pool"] = record
                info["summary"] = summarize_pool(record)
                info["title"] = (record.get("topic") or name)[:90]
                break

        meta_path = os.path.splitext(path)[0] + ".youtube.json"
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                info["youtube_url"] = meta.get("url")
                info["privacy"] = meta.get("privacy")
            except (json.JSONDecodeError, OSError):
                pass
        videos.append(info)

    videos.sort(key=lambda v: v["mtime"], reverse=True)
    return videos


def safe_video_path(name):
    """
    Resolves name inside FINAL_DIR, refusing anything that escapes it.
    """
    path = os.path.abspath(os.path.join(FINAL_DIR, name))
    if os.path.dirname(path) != os.path.abspath(FINAL_DIR) or not os.path.exists(path):
        abort(404)
    return path


@app.route("/monitor")
@password_required
def monitor():
    return render_template("monitor.html")


@app.route("/api/monitor")
@password_required
def monitor_api():
    return jsonify(monitor_snapshot())


@app.route("/api/runs")
@password_required
def api_runs():
    response = jsonify(run_log.latest(limit=25))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/countdown")
@password_required
def api_countdown():
    """Sıradaki üretim geri sayımı (hafif, 5 sn'de bir okunur)."""
    response = jsonify(countdown.snapshot())
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/slots")
@password_required
def api_slots():
    response = jsonify(slot_optimizer.status())
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/slots/check", methods=["POST"])
@password_required
def api_slots_check():
    return jsonify(slot_optimizer.run_once(auto_apply=False))


@app.route("/api/slots/apply", methods=["POST"])
@password_required
def api_slots_apply():
    return jsonify(slot_optimizer.apply_switch(activity.emit))


@app.route("/health")
def health():
    """Lightweight probe endpoint (keeps monitor logs clean)."""
    return jsonify({"ok": True, "status": "idle" if not job.running else "running"})


@app.route("/login", methods=["GET", "POST"])
def login():
    expected = os.getenv("APP_PASSWORD")
    if not expected:
        return redirect(url_for("index"))

    error = None
    if request.method == "POST":
        # Constant-time compare so the password cannot be guessed by timing.
        if secrets.compare_digest(request.form.get("password", ""), expected):
            session["authed"] = True
            return redirect(request.args.get("next") or url_for("index"))
        error = "Wrong password."

    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@password_required
def index():
    from modules import analyst

    return render_template(
        "index.html",
        voices=VOICES,
        videos=list_videos(),
        protected=bool(os.getenv("APP_PASSWORD")),
        report=analyst.latest_report(),
        analyst_running=analyst_state["running"],
    )


@app.route("/generate", methods=["POST"])
@password_required
def generate():
    if job.running:
        return {"ok": False, "error": "A run is already in progress."}, 409

    argv = [sys.executable, "main.py"]

    topic = (request.form.get("topic") or "").strip()
    if topic:
        # Aynı/çok yakın konu daha önce üretilip yüklendiyse tekrar üretme.
        from modules import upload_ledger

        repeat = upload_ledger.topic_already_uploaded(topic)
        if repeat and (os.getenv("ALLOW_REPEAT_TOPIC") or "").lower() not in ("1", "true", "yes"):
            return {
                "ok": False,
                "already_uploaded": True,
                "error": (
                    "Bu konu daha önce üretilip YouTube'a yüklendi "
                    f"(benzerlik {repeat['similarity']:.2f}): {repeat['topic']} — "
                    "tekrar üretilmedi. Farklı bir konu girin."
                ),
                "url": repeat["url"],
                "similarity": repeat["similarity"],
            }, 409
        argv += ["--topic", topic]

    voice = request.form.get("voice") or "en-US-AvaNeural"
    if voice not in dict(VOICES):
        return {"ok": False, "error": "Unknown voice."}, 400
    argv += ["--voice", voice]

    lang = request.form.get("lang") or "en"
    if lang not in ("en", "pt-BR"):
        return {"ok": False, "error": "Unknown language."}, 400
    argv += ["--lang", lang]

    profile = request.form.get("llm_profile") or "auto"
    if profile not in ("auto", "quality", "fast"):
        return {"ok": False, "error": "Unknown model profile."}, 400
    argv += ["--llm-profile", profile]

    if request.form.get("upload"):
        privacy = request.form.get("privacy") or "private"
        if privacy not in ("private", "unlisted", "public"):
            return {"ok": False, "error": "Unknown privacy setting."}, 400
        argv += ["--upload", "--privacy", privacy]
        method = request.form.get("upload_method") or "auto"
        if method not in ("auto", "api", "browser"):
            return {"ok": False, "error": "Unknown upload method."}, 400
        argv += ["--upload-method", method]

    try:
        runs = max(1, min(10, int(request.form.get("runs", 1))))
    except ValueError:
        runs = 1
    argv += ["--runs", str(runs)]

    if not job.start(argv):
        return {"ok": False, "error": "A run is already in progress."}, 409
    return {"ok": True}


@app.route("/stop", methods=["POST"])
@password_required
def stop():
    return {"ok": job.stop()}


@app.route("/api/status")
@password_required
def status():
    payload = job.snapshot()
    payload["videos"] = list_videos()
    return payload


@app.route("/api/feed")
@password_required
def api_feed():
    """Artımlı olay akışı: ?since=<seq> ile yalnızca yeni satırlar döner."""
    try:
        since = int(request.args.get("since") or 0)
    except ValueError:
        since = 0
    limit = request.args.get("limit")
    try:
        limit = max(1, min(3000, int(limit))) if limit else None
    except ValueError:
        limit = None

    source = request.args.get("source")
    sources = [s for s in source.split(",") if s] if source else None
    level = request.args.get("level")
    levels = [s for s in level.split(",") if s] if level else None

    data = activity.read(since=since, limit=limit, source=sources, level=levels)
    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/videos/<path:name>")
@password_required
def video(name):
    return send_file(safe_video_path(name), mimetype="video/mp4", conditional=True)


@app.route("/analyze", methods=["POST"])
@password_required
def analyze():
    if analyst_state["running"]:
        return {"ok": False, "error": "Analyst is already running."}, 409

    def worker():
        analyst_state["running"] = True
        activity.emit("webapp", "info", "analiz", "Haftalık strateji analizi başlatıldı.")
        try:
            from modules import analyst

            analyst_state["last"] = analyst.run_report()
            result = analyst_state["last"]
            if result.get("ok"):
                activity.emit("analyst", "success", "analiz",
                              f"Strateji raporu hazır: {result.get('summary', '')[:180]}")
            else:
                activity.emit("analyst", "warn", "analiz",
                              f"Analiz tamamlanamadı: {result.get('reason')}")
        except Exception as e:
            analyst_state["last"] = {"ok": False, "reason": str(e)[:200]}
            activity.emit("analyst", "error", "analiz", f"Analiz hatası: {e}")
        finally:
            analyst_state["running"] = False

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True}


@app.route("/thumb/<path:name>")
@password_required
def thumb(name):
    """Serve a still frame as poster so videos wait in paused/ready mode."""
    safe_video_path(name)  # path traversal koruması
    out = ensure_thumbnail(name)
    if out and os.path.exists(out):
        return send_file(out, mimetype="image/jpeg")
    abort(404)


@app.route("/info/<path:name>")
@password_required
def info(name):
    """Full JSON record from the shared video info pool."""
    from modules import intelligence

    for record in intelligence.load_registry():
        if record.get("filename") == name:
            return jsonify(record)
    abort(404)


@app.route("/download/<path:name>")
@password_required
def download(name):
    return send_file(safe_video_path(name), as_attachment=True, download_name=name)


@app.route("/delete/<path:name>", methods=["POST"])
@password_required
def delete(name):
    os.remove(safe_video_path(name))
    return {"ok": True}


@app.route("/upload/<path:name>", methods=["POST"])
@password_required
def upload_existing(name):
    """One-click upload of an already generated video, via the selected method."""
    if job.running:
        return {"ok": False, "error": "A run is already in progress."}, 409

    path = safe_video_path(name)

    # Zaten yüklenmiş (durumu bilinen) bir video ASLA tekrar yüklenmesin.
    # Webapp'ten, Telegram ajanından veya doğrudan CLI'dan gelse de aynı kontrol.
    from modules import upload_ledger

    hit = upload_ledger.find(path)
    if hit and hit.get("uploaded"):
        return {
            "ok": False,
            "already_uploaded": True,
            "url": hit["url"],
            "privacy": hit.get("privacy"),
            "error": upload_ledger.describe(path),
        }, 409

    privacy = request.form.get("privacy") or "private"
    if privacy not in ("private", "unlisted", "public"):
        return {"ok": False, "error": "Unknown privacy setting."}, 400
    method = request.form.get("upload_method") or "auto"
    if method not in ("auto", "api", "browser"):
        return {"ok": False, "error": "Unknown upload method."}, 400
    lang = request.form.get("lang") or "en"
    if lang not in ("en", "pt-BR"):
        return {"ok": False, "error": "Unknown language."}, 400

    meta_path = os.path.splitext(path)[0] + ".youtube.meta.json"
    metadata = None
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                metadata = json.load(f)
        except (json.JSONDecodeError, OSError):
            metadata = None

    if not metadata:
        supplied_topic = (request.form.get("topic") or "").strip()
        script_data = None
        topic = ""

        script_sidecar = os.path.splitext(path)[0] + ".script.json"
        if os.path.exists(script_sidecar):
            try:
                with open(script_sidecar, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                topic = saved.get("topic") or ""
                script_data = saved.get("script")
            except (json.JSONDecodeError, OSError):
                pass

        if not topic:
            topic = supplied_topic

        if not topic:
            return {
                "ok": False,
                "error": "This older video has no saved script. Enter its topic in the 'Video topic' box above, then try again.",
            }, 400

        try:
            from modules.brain import ContentBrain

            metadata = ContentBrain().generate_metadata(
                topic,
                script_data if script_data else [{'text': topic}],
                lang=lang,
            )
        except Exception as e:
            return {"ok": False, "error": f"Metadata generation failed: {e}"}, 500

        try:
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(metadata, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    argv = [
        sys.executable, "main.py",
        "--upload-existing", name,
        "--privacy", privacy,
        "--upload-method", method,
        "--lang", lang,
    ]
    if not job.start(argv):
        return {"ok": False, "error": "A run is already in progress."}, 409
    return {"ok": True}


def main():
    parser = argparse.ArgumentParser(description="Web UI for AutoShorts AI.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8000, help="Port (default: 8000).")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    if args.host != "127.0.0.1" and not os.getenv("APP_PASSWORD"):
        parser.error(
            "Refusing to listen on a public address without APP_PASSWORD set. "
            "Anyone who finds the URL could spend your Gemini and Pexels quota. "
            "Set APP_PASSWORD in your .env and try again."
        )

    if not os.getenv("FLASK_SECRET_KEY"):
        print("⚠️ FLASK_SECRET_KEY not set — using a random key, so logins drop on restart.")

    print(f"🌐 http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)


if __name__ == "__main__":
    main()
