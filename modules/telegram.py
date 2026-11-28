"""Telegram bildirim servisi — kuyruklu, yeniden denemeli, hız sınırlı.

Özellikler:
- Kalıcı kuyruk (.mp/telegram_queue.json): gönderim başarısızsa mesaj kaybolmaz.
- Hız sınırlayıcı: sohbet başına TELEGRAM_RATE_LIMIT_SECONDS (varsayılan 1 sn).
- Sessiz saatler: kritik olmayan olaylar sabah tek bir özet mesajda toplanır.
- Kaynak/aşama filtresi, kısa dedupe, HTML formatı (kaçış yapılır).
- Opsiyonel video gönderimi (TELEGRAM_SEND_VIDEO).
- Forum topic yönlendirme (TELEGRAM_TOPIC_IDS JSON).

Bu modül hiçbir zaman ana hattı bloke etmez: tüm ağ işlemleri daemon
thread'lerde ve kısa timeout'larla çalışır.
"""

import html as html_lib
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

import requests
from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
QUEUE_FILE = os.path.join(PROJECT_ROOT, ".mp", "telegram_queue.json")
LOCK_FILE = os.path.join(PROJECT_ROOT, ".mp", "telegram.queue.lock")

_API = "https://api.telegram.org/bot{token}/{method}"
_LEVELS = {"debug": 0, "info": 1, "success": 2, "warn": 3, "error": 4}
_EMOJI = {"info": "ℹ️", "success": "✅", "warn": "⚠️", "error": "❌", "debug": "•"}
_MAX_MESSAGE = 4096  # Telegram Bot API tek mesaj sınırı
_SAFE_CHUNK = 3800   # güvenli marj (HTML etiketleri/escape payı)

# BotFather /setcommands için hazır metin (komutlar / olmadan, küçük harf).
COMMANDS = [
    ("start", "Viral Curiosity kontrol merkezini aç"),
    ("status", "Sistem, slotlar ve kota durumu"),
    ("slots", "Slot saatlerini göster"),
    ("sira", "Sıradaki üretime kalan süre"),
    ("uret", "1 video üret (opsiyonel konu)"),
    ("otomatik", "Otomatik üretimi aç/kapat"),
    ("privacy", "Yayın gizliliğini ayarla"),
    ("saat", "Slot saatini değiştir: /saat 2 13:30"),
    ("saatekle", "Yeni slot ekle: /saatekle 21:00"),
    ("saatsil", "Slot kaldır: /saatsil 3"),
    ("trend", "Bugünün viral konu sinyalleri"),
    ("analiz", "Büyüme ve hit-rate analizi"),
    ("ulke", "Kanal coğrafyası (Studio)"),
    ("log", "Son olaylar"),
    ("hatalar", "Son hatalar ve uyarılar"),
    ("yukele", "Bekleyen yüklemeyi tekrar dene"),
    ("oner", "Trend'den orijinal açı önerileri (LLM)"),
    ("yorum", "Büyüme verisine LLM yorumu"),
    ("saatozeri", "Slot saatleri için LLM önerisi"),
    ("menu", "Inline kontrol panelini aç"),
    ("yardim", "Komutlar ve doğal dil örnekleri"),
]

# Sohbet satırında yalnızca TEK bir düğme kalır; asıl menü inline panelde
# açılıp kapanır (Telegram ReplyKeyboard'ı daraltılamaz).
BUTTONS = [[
    {"text": "☰ Menü"}, {"text": "🎬 Üret"}, {"text": "📈 Trend"}, {"text": "📊 Durum"},
]]


def botfather_commands_text():
    return "\n".join(f"{command} - {description}" for command, description in COMMANDS)

_queue_lock = threading.RLock()
_flushing = False
_recent = {}
_state = {"last_send": 0, "last_error": None, "failures": 0, "sent": 0}


def config():
    raw_topics = (os.getenv("TELEGRAM_TOPIC_IDS") or "").strip()
    try:
        topics = json.loads(raw_topics) if raw_topics else {}
        if not isinstance(topics, dict):
            topics = {}
    except (json.JSONDecodeError, TypeError):
        topics = {}
    sources = (os.getenv("TELEGRAM_SOURCES") or "").strip()
    ignore = (os.getenv("TELEGRAM_IGNORE") or "").strip()
    try:
        rate = max(0.2, float(os.getenv("TELEGRAM_RATE_LIMIT_SECONDS") or "1"))
    except ValueError:
        rate = 1.0
    return {
        "enabled": (os.getenv("TELEGRAM_ENABLED") or "").strip().lower()
        in ("1", "true", "yes", "on"),
        "token": (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip(),
        "chat": (os.getenv("TELEGRAM_CHAT_ID") or "").strip(),
        "min_level": (os.getenv("TELEGRAM_MIN_LEVEL") or "info").strip().lower(),
        "rate": rate,
        "quiet": (os.getenv("TELEGRAM_QUIET_HOURS") or "").strip(),
        "sources": [s.strip() for s in sources.split(",") if s.strip()],
        "ignore": [s.strip().lower() for s in ignore.split(",") if s.strip()],
        "topics": {str(k): v for k, v in topics.items()},
        "send_video": (os.getenv("TELEGRAM_SEND_VIDEO") or "").strip().lower()
        in ("1", "true", "yes", "on"),
        "commands": (os.getenv("TELEGRAM_COMMANDS") or "").strip().lower()
        in ("1", "true", "yes", "on"),
        "keyboard": (os.getenv("TELEGRAM_KEYBOARD") or "").strip().lower()
        not in ("0", "false", "no", "off"),
        "allowed_chats": [
            c.strip() for c in (os.getenv("TELEGRAM_ALLOWED_CHAT_IDS") or "").split(",")
            if c.strip()
        ],
    }


def configured():
    cfg = config()
    return cfg["enabled"] and bool(cfg["token"]) and bool(cfg["chat"])


_bot_info = {}


def bot_username():
    """@BotFather getMe ile bot adını önbelleğe alır (hata verirse None)."""
    if "username" in _bot_info:
        return _bot_info["username"]
    cfg = config()
    username = None
    if cfg["token"]:
        try:
            response = requests.get(
                _API.format(token=cfg["token"], method="getMe"), timeout=6
            )
            if response.status_code == 200:
                username = (response.json().get("result") or {}).get("username")
        except requests.RequestException:
            pass
    _bot_info["username"] = username
    return username


# ----------------------------------------------------------------------
# Biçimlendirme
# ----------------------------------------------------------------------
def format_event(event, html_mode=True):
    level = event.get("level", "info")
    emoji = _EMOJI.get(level, "•")
    source = str(event.get("source", "pipeline"))
    stage = str(event.get("stage", ""))
    message = str(event.get("message", ""))
    # Çok uzun olay mesajları (healer/LLM gerekçesi) tek satırda boğuyor —
    # makul uzunlukta kes, geri kalanı kuyrukta ayrı parça olarak gönderilsin.
    if len(message) > 3000:
        message = message[:3000] + " …"
    if html_mode:
        esc = html_lib.escape
        prefix = esc(os.getenv("TELEGRAM_MESSAGE_PREFIX", ""))
        head = f"{prefix}{esc(str(event.get('time', '')))} · {emoji} <b>{esc(source.upper())}</b>"
        if stage:
            head += f" / <code>{esc(stage)}</code>"
        return f"{head}\n{esc(message)}"
    head = f"{event.get('time', '')} · {emoji} {source.upper()}"
    if stage:
        head += f" / {stage}"
    return f"{head}\n{message}"


def _thread_id(event, cfg):
    topics = cfg["topics"]
    if not topics:
        return None
    if event.get("level") in ("error", "warn") and "error" in topics:
        return topics["error"]
    return topics.get(event.get("source"))


# ----------------------------------------------------------------------
# Sessiz saatler
# ----------------------------------------------------------------------
def _quiet_window():
    raw = config()["quiet"]
    if not raw or raw.lower() in ("off", "false", "none"):
        return False, None
    try:
        start, end = raw.split("-")
        sh, sm = (int(x) for x in start.strip().split(":"))
        eh, em = (int(x) for x in end.strip().split(":"))
    except (ValueError, AttributeError):
        return False, None

    now = datetime.now()
    minute = now.hour * 60 + now.minute
    begin, finish = sh * 60 + sm, eh * 60 + em
    if begin <= finish:
        inside = begin <= minute < finish
        end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
        if inside:
            return True, end_dt.timestamp()
        return False, None
    inside = minute >= begin or minute < finish
    if not inside:
        return False, None
    end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    if minute >= begin:
        end_dt += timedelta(days=1)
    return True, end_dt.timestamp()


# ----------------------------------------------------------------------
# Kalıcı kuyruk + dosya kilidi
# ----------------------------------------------------------------------
@contextmanager
def _file_lock():
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    acquired = False
    for _ in range(60):
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("utf-8"))
            os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(LOCK_FILE) > 10:
                    os.remove(LOCK_FILE)
                    continue
            except OSError:
                pass
            time.sleep(0.05)
    try:
        yield acquired
    finally:
        if acquired:
            try:
                os.remove(LOCK_FILE)
            except OSError:
                pass


def _load_queue():
    try:
        with open(QUEUE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save_queue(items):
    try:
        os.makedirs(os.path.dirname(QUEUE_FILE), exist_ok=True)
        temp = QUEUE_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(items[-300:], f, ensure_ascii=False)
        os.replace(temp, QUEUE_FILE)
    except OSError:
        pass


def _enqueue(item):
    with _queue_lock:
        with _file_lock() as locked:
            items = _load_queue()
            items.append(item)
            if locked:
                _save_queue(items)
            else:
                # kilit alınamadıysa yine de diske yazmayı dene
                _save_queue(items)


# ----------------------------------------------------------------------
# API
# ----------------------------------------------------------------------
def _split_message(text, size=_SAFE_CHUNK):
    """Uzun mesajı satır sınırına saygılı parçalara böler (HTML güvenli)."""
    text = str(text or "")
    if len(text) <= size:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        # Tek satır bile sınırı aşarsa onu karakter karakter böl.
        while len(line) > size:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:size])
            line = line[size:]
        if len(current) + len(line) + 1 > size:
            if current:
                parts.append(current)
            current = line
        else:
            current = current + ("\n" if current else "") + line
    if current:
        parts.append(current)
    return parts


def _post_raw(method, payload, timeout=10, files=None):
    """Tek HTTP isteği — _post bunu parçalar için kullanır."""
    cfg = config()
    try:
        url = _API.format(token=cfg["token"], method=method)
        if files:
            response = requests.post(url, data=payload, files=files, timeout=timeout)
        else:
            response = requests.post(url, json=payload, timeout=timeout)
        if response.status_code == 200:
            _state["sent"] += 1
            _state["last_send"] = time.time()
            _state["last_error"] = None
            return True
        _state["last_error"] = f"HTTP {response.status_code}: {response.text[:120]}"
        _state["failures"] += 1
        return False
    except requests.RequestException as e:
        _state["last_error"] = str(e)[:160]
        _state["failures"] += 1
        return False


def _post(method, payload, timeout=10, files=None):
    """sendMessage için uzun metni otomatik böler, diğer method'ları doğrudan gönderir.

    Telegram tek mesajda 4096 karakter sınırı koyar. Aşılırsa mesaj
    gönderilmez/kesilir — bu yüzden tüm metin yolları buradan geçer.
    """
    if method == "sendMessage" and not files and len(str(payload.get("text", ""))) > _MAX_MESSAGE:
        parts = _split_message(payload["text"])
        ok = True
        for index, part in enumerate(parts):
            chunk = dict(payload)
            chunk["text"] = part
            # Parçalarda klavye sadece son mesajda görünsün
            if index < len(parts) - 1:
                chunk.pop("reply_markup", None)
            if not _post_raw(method, chunk, timeout=timeout):
                ok = False
        return ok
    return _post_raw(method, payload, timeout=timeout, files=files)


def _report_failure(reason):
    """Hatayı olay akışına yazar; Telegram'a geri gönderim yapmaz."""
    try:
        from modules import activity

        activity.emit("telegram", "error", "gönderim", reason, telegram=False)
    except Exception:
        print(f"⚠️ Telegram gönderim hatası: {reason}")


def flush():
    """Kuyruktaki mesajları hız sınırıyla gönderir, başarısızları yeniden dener."""
    global _flushing
    if _flushing or not configured():
        return
    _flushing = True
    try:
        now = time.time()
        with _queue_lock:
            with _file_lock() as locked:
                items = _load_queue()
                if not items:
                    return
                due = [
                    x for x in items
                    if x.get("send_after", 0) <= now and x.get("next_at", 0) <= now
                ]
                if not due:
                    return

                batches = []
                quiet = [x for x in due if x.get("quiet")]
                normal = [x for x in due if not x.get("quiet")]
                if quiet:
                    digest = "🌙 <b>Gece özeti</b>\n" + "\n".join(x["text"] for x in quiet)
                    batches.append((digest, quiet))
                batches.extend((x["text"], [x]) for x in normal)

                remaining = [x for x in items if x not in due]
                cfg = config()

                for text, group in batches:
                    wait = cfg["rate"] - (time.time() - _state["last_send"])
                    if wait > 0:
                        time.sleep(min(wait, cfg["rate"]))
                    payload = {
                        "chat_id": cfg["chat"],
                        "text": text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    }
                    thread_id = _thread_id(group[0], cfg)
                    if thread_id:
                        payload["message_thread_id"] = int(thread_id)
                    if _post("sendMessage", payload):
                        continue
                    for item in group:
                        attempts = int(item.get("attempts", 0)) + 1
                        if attempts >= 3:
                            _report_failure(f"Telegram mesajı 3 denemede gönderilemedi: {item.get('text', '')[:90]}")
                            continue
                        item["attempts"] = attempts
                        item["next_at"] = time.time() + (2 ** attempts)
                        remaining.append(item)

                if locked:
                    _save_queue(remaining)
    except Exception as e:
        _state["last_error"] = str(e)[:160]
    finally:
        _flushing = False


def notify(event):
    """Olayı kuyruğa ekler; gönderim arka planda yapılır. İstisna fırlatmaz."""
    try:
        cfg = config()
        if not configured():
            return False
        if event.get("source") == "telegram":  # geri bildirim döngüsünü engelle
            return False
        if _LEVELS.get(event.get("level", "info"), 1) < _LEVELS.get(cfg["min_level"], 1):
            return False
        if cfg["sources"] and event.get("source") not in cfg["sources"]:
            return False
        stage = str(event.get("stage", "")).lower()
        if any(ignored in stage for ignored in cfg["ignore"]):
            return False

        text = format_event(event, html_mode=True)
        now = time.time()
        if now - _recent.get(text, 0) < 10:  # kısa dedupe
            return False
        _recent[text] = now
        if len(_recent) > 400:
            for key in list(_recent)[:100]:
                _recent.pop(key, None)

        quiet, quiet_end = _quiet_window()
        # Üretim hatırlatmaları sessiz saatlerde de anında gelmeli.
        critical = event.get("level") in ("warn", "error") or event.get("source") == "countdown"
        item = {
            "id": time.time_ns(),
            "text": text,
            "source": event.get("source"),
            "level": event.get("level"),
            "quiet": bool(quiet and not critical),
            "send_after": quiet_end if (quiet and not critical) else now,
            "next_at": now,
            "attempts": 0,
        }
        _enqueue(item)
        threading.Thread(target=flush, daemon=True).start()
        return True
    except Exception:
        return False


def keyboard_markup():
    """Sohbet satırında kalıcı tek-tuş klavye."""
    if not config()["keyboard"]:
        return None
    return {
        "keyboard": BUTTONS,
        "resize_keyboard": True,
        "one_time_keyboard": False,
        "is_persistent": True,
    }


def send_inline(chat_id, text, markup):
    """Inline klavyeli mesaj gönderir (açılır/kapanır panel için)."""
    return _post("sendMessage", {
        "chat_id": str(chat_id),
        "text": str(text),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": markup,
    })


def edit_markup(chat_id, message_id, markup):
    """Mesajın düğmelerini değiştirir; boş inline_keyboard paneli kapatır."""
    return _post("editMessageReplyMarkup", {
        "chat_id": str(chat_id),
        "message_id": int(message_id),
        "reply_markup": markup,
    })


def answer_callback(callback_id, text=None):
    payload = {"callback_query_id": str(callback_id)}
    if text:
        payload["text"] = str(text)
    return _post("answerCallbackQuery", payload)


def send_text(message, chat_id=None, keyboard=False):
    """Doğrudan metin (test / bot yanıtı).

    chat_id verilirse anında gönderilir (komut yanıtları gibi); verilmezse
    olay kuyruğundan geçer. keyboard=True ise tek-tuş klavyeyi de ekler.
    """
    if chat_id is not None:
        prefix = str(os.getenv("TELEGRAM_MESSAGE_PREFIX", "") or "")
        payload = {
            "chat_id": str(chat_id),
            "text": prefix + str(message) if prefix else str(message),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        markup = keyboard_markup() if keyboard else None
        if markup:
            payload["reply_markup"] = markup
        return _post("sendMessage", payload, timeout=10)

    event = {
        "time": datetime.now().strftime("%H:%M:%S"),
        "source": "test",
        "level": "info",
        "stage": "mesaj",
        "message": str(message),
    }
    return notify(event)


def send_video(path, caption=""):
    """Bitmiş videoyu Telegram'a gönderir (boyut limiti 45 MB)."""
    cfg = config()
    if not configured() or not cfg["send_video"]:
        return False
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > 45 * 1024 * 1024:
            return False
        text = html_lib.escape(str(caption))[:1000]
    except OSError:
        return False

    def worker():
        try:
            with open(path, "rb") as handle:
                _post(
                    "sendVideo",
                    {
                        "chat_id": cfg["chat"],
                        "caption": text,
                        "parse_mode": "HTML",
                        "supports_streaming": "true",
                    },
                    timeout=120,
                    files={"video": (os.path.basename(path), handle, "video/mp4")},
                )
        except OSError as e:
            _report_failure(f"Video gönderilemedi: {e}")

    threading.Thread(target=worker, daemon=True).start()
    return True


def status():
    queue = _load_queue()
    last = _state["last_send"]
    return {
        "enabled": config()["enabled"],
        "configured": configured(),
        "queued": len(queue),
        "sent": _state["sent"],
        "failures": _state["failures"],
        "last_send": datetime.fromtimestamp(last).strftime("%H:%M:%S") if last else None,
        "last_error": _state["last_error"],
    }


# --- CLI ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Telegram bildirim servisi")
    parser.add_argument("--check", action="store_true", help="Token doğrula")
    parser.add_argument("--test", action="store_true", help="Test mesajı gönder")
    parser.add_argument("--dry-run", action="store_true", help="Mesajı göndermeden yazdır")
    parser.add_argument("--flush", action="store_true", help="Kuyruğu şimdi boşalt")
    parser.add_argument("--status", action="store_true", help="Servis durumu")
    parser.add_argument("--commands", action="store_true",
                        help="BotFather /setcommands için metni yazdır")
    args = parser.parse_args()

    cfg = config()
    print(f"ENABLED={cfg['enabled']} · token={'var' if cfg['token'] else 'yok'} · chat={'var' if cfg['chat'] else 'yok'}")

    if args.commands:
        print("\nBotFather → /setcommands → botunu seç → şunu yapıştır:\n")
        print(botfather_commands_text())

    if args.check and cfg["token"]:
        try:
            response = requests.get(
                _API.format(token=cfg["token"], method="getMe"), timeout=8
            )
            data = response.json()
            print("GET_ME_OK=", data.get("ok"),
                  "BOT=", (data.get("result") or {}).get("username"))
        except Exception as e:
            print("GET_ME_ERROR=", e)

    if args.dry_run:
        sample = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "source": "pipeline", "level": "success", "stage": "render",
            "message": "Video hazır: short_test.mp4 <test>",
        }
        print(format_event(sample, html_mode=True))

    if args.test:
        print("SEND_QUEUED=", send_text("🧪 Telegram test mesajı — bağlantı doğrulandı."))
        time.sleep(3)

    if args.flush:
        flush()

    if args.status or args.test or args.flush:
        print("STATUS=", json.dumps(status(), ensure_ascii=False))
