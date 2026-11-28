"""Ortak, append-only olay akışı (web + Telegram + zamanlayıcı).

Her üretim, zamanlayıcı ve analiz adımı buraya tek satırlık JSON yazar.
Web arayüzü `since=<seq>` ile sadece yeni satırları okur; sayfa yenilendığında
geçmiş olaylar da dahil olmak üzere tüm akış gösterilir. Dosya Türk tutulur
(MAX_LINES), böylece disk ve tarayıcı yükü sabit kalır.

Çoklu süreç güvenliği: `seq` olarak mikrosaniye damgası kullanılır; süreçler
arası sıra numarası koordinasyonu gerekmez ve JavaScript Number sınırı aşılmaz.
"""

import json
import os
import re
import threading
import time
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEED_FILE = os.path.join(PROJECT_ROOT, "intelligence", "activity_feed.jsonl")
MAX_LINES = 2000
KEEP_LINES = 1500

_LOCK = threading.Lock()

_LEVELS = ("info", "success", "warn", "error", "debug")

# JavaScript Number güvenli tamsayı sınırı (2^53). seq değerleri bunun altında
# kalmalı; aksi halde tarayıcı seq'leri yuvarlar ve aynı olayları tekrar çeker.
_JS_SAFE_MAX = 9_000_000_000_000_000


_last_seq = 0


def _seq():
    """Mikrosaniye cinsinden, JS için güvenli ve süreç içinde tekil sıra no."""
    global _last_seq
    value = time.time_ns() // 1000
    if value <= _last_seq:
        value = _last_seq + 1
    _last_seq = value
    return value


def _migrate_seq_scale():
    """Eski nanosaniye seq'leri mikrosaniyeye indirger ve tekilliği sağlar."""
    try:
        with open(FEED_FILE, "r", encoding="utf-8") as f:
            events = [json.loads(line) for line in f if line.strip()]
        if not events:
            return

        needs_scale = any(int(e.get("seq", 0)) > _JS_SAFE_MAX for e in events)
        last_seq = 0
        changed = needs_scale
        for event in events:
            seq = int(event.get("seq", 0))
            if needs_scale:
                seq //= 1000
            if seq <= last_seq:
                seq = last_seq + 1
                changed = True
            event["seq"] = seq
            last_seq = seq

        if not changed:
            return
        with open(FEED_FILE, "w", encoding="utf-8") as f:
            for event in events:
                f.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
    except (OSError, json.JSONDecodeError, ValueError):
        pass


_migrate_seq_scale()


def _ensure():
    os.makedirs(os.path.dirname(FEED_FILE), exist_ok=True)


def _write_event(event, telegram=True):
    try:
        _ensure()
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with _LOCK:
            with open(FEED_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        _rotate_if_needed()
    except Exception:
        pass

    if telegram:
        try:
            from modules import telegram as tg

            tg.notify(event)
        except Exception:
            pass
    return event


def emit(source, level, stage, message, telegram=True, **meta):
    """Akışa bir olay ekler. Asla istisna fırlatmaz (pipeline'ı durdurmaz)."""
    level = level if level in _LEVELS else "info"
    now = datetime.now()
    event = {
        "seq": _seq(),
        "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
        "time": now.strftime("%H:%M:%S"),
        "source": str(source or "pipeline"),
        "level": level,
        "stage": str(stage or ""),
        "message": str(message or "")[:400],
    }
    if meta:
        event["meta"] = meta
    return _write_event(event, telegram)


def backfill():
    """İlk açılışta eski üretim + zamanlayıcı loglarını akışa ekler."""
    marker = {"source": "system", "stage": "backfill-complete"}
    existing = set()
    try:
        if os.path.exists(FEED_FILE):
            with open(FEED_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        old = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if old.get("stage") == "backfill-complete":
                        return 0
                    existing.add((old.get("source"), old.get("message")))
    except OSError:
        pass

    events = []
    try:
        from modules import intelligence

        for record in reversed(intelligence.load_registry()[-30:]):
            created = str(record.get("created_at") or "")
            try:
                stamp = datetime.strptime(created, "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                stamp = datetime.now()
            events.append({
                "seq": int(stamp.timestamp() * 1_000_000),
                "ts": stamp.strftime("%Y-%m-%d %H:%M:%S"),
                "time": stamp.strftime("%H:%M:%S"),
                "source": "pipeline",
                "level": "success",
                "stage": "geçmiş",
                "message": f"{created} · {record.get('topic') or record.get('filename') or 'eski üretim'}",
            })
    except Exception:
        pass

    # Zamanlayıcının kendi log dosyası (slot başla/bit, watchdog, retry).
    scheduler_log = os.path.join(PROJECT_ROOT, ".mp", "scheduler.log")
    try:
        with open(scheduler_log, "r", encoding="utf-8") as f:
            lines = f.readlines()[-60:]
        for index, raw in enumerate(lines):
            match = re.match(r"^\[([\d\-]+ [\d:]+)\]\s*(.+)$", raw.strip())
            if not match:
                continue
            stamp_text, message = match.group(1), match.group(2)
            try:
                stamp = datetime.strptime(stamp_text, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            low = message.lower()
            if "freellmapi" in low or "router" in low:
                source = "watchdog"
            elif any(w in low for w in ("upload", "yükleme", "retry", "tekrar")):
                source = "retry"
            elif "analyst" in low or "analiz" in low:
                source = "analyst"
            else:
                source = "scheduler"
            if message.startswith("✅"):
                level = "success"
            elif message.startswith(("❌", "🛑")):
                level = "error"
            elif message.startswith(("⚠️", "⏭️", "🧪")):
                level = "warn"
            else:
                level = "info"
            if message.startswith("   "):
                continue
            events.append({
                "seq": int(stamp.timestamp() * 1_000_000) + index,
                "ts": stamp_text,
                "time": stamp.strftime("%H:%M:%S"),
                "source": source,
                "level": level,
                "stage": "geçmiş",
                "message": message.strip(),
            })
    except (OSError, re.error):
        pass

    events.sort(key=lambda e: e["seq"])
    added = 0
    for event in events:
        key = (event.get("source"), event.get("message"))
        if key in existing:
            continue
        existing.add(key)
        _write_event(event, telegram=False)
        added += 1
    marker["seq"] = _seq()
    marker["ts"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    marker["time"] = datetime.now().strftime("%H:%M:%S")
    marker["level"] = "info"
    marker["message"] = "Geçmiş olaylar yüklendi."
    _write_event(marker, telegram=False)
    return added


def backfill_from_registry():
    """Geriye dönük uyumluluk için eski çağrı."""
    return backfill()


def _rotate_if_needed():
    try:
        with open(FEED_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) <= MAX_LINES:
            return
        with open(FEED_FILE, "w", encoding="utf-8") as f:
            f.writelines(lines[-KEEP_LINES:])
    except Exception:
        pass


def read(since=0, limit=None, source=None, level=None):
    """`since` seq'sinden sonraki olayları döndürür (artımlı, hafif)."""
    events = []
    try:
        with open(FEED_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                seq = event.get("seq", 0)
                if seq <= since:
                    continue
                if source and event.get("source") not in source:
                    continue
                if level and event.get("level") not in level:
                    continue
                events.append(event)
    except (OSError, TypeError):
        pass

    events.sort(key=lambda e: e.get("seq", 0))
    if limit:
        events = events[-int(limit):]
    last_seq = max((e.get("seq", 0) for e in events), default=int(since or 0))
    return {"seq": last_seq, "events": events, "total": len(events)}


def latest_seq():
    try:
        with open(FEED_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if not size:
                return 0
            step = min(4096, size)
            f.seek(size - step)
            tail = f.read().decode("utf-8", "ignore").strip().split("\n")
            for line in reversed(tail):
                try:
                    return json.loads(line).get("seq", 0)
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    return 0


# --- CLI: hızlı test ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Olay akışı testi")
    parser.add_argument("--emit", help="Test olayı mesajı")
    parser.add_argument("--tail", type=int, default=10, help="Son N olay")
    args = parser.parse_args()

    if args.emit:
        emit("cli", "info", "test", args.emit, telegram=False)
    data = read(limit=args.tail)
    for event in data["events"]:
        print(f"[{event['time']}] {event['level']:7} {event['source']}/{event['stage']}: {event['message']}")
    print(f"seq={data['seq']} · {FEED_FILE}")
