"""Sıradaki otomatik üretim geri sayımı ve Telegram hatırlatmaları.

SCHEDULE_TIMES (UTC) değerlerinden slotları hesaplar; webapp'e `/api/countdown`
ve Telegram'a "/sira" komutuyla kalan süreyi verir. Ayrıca üretimden 10 dk ve
1 dk önce tek seferlik hatırlatma gönderir; slottan sonra sayım yeniden başlar.
"""

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

STATE_FILE = os.path.join(PROJECT_ROOT, ".mp", "scheduler_state.json")
_ACTIVE_WINDOW_MINUTES = 35


def _local_tz():
    """Container'da TZ env var olsa bile Python tzset() çağrılmadığı için
    astimezone() UTC döndürebiliyor — saat dilimini açıkça çöz."""
    name = (os.getenv("TZ") or "").strip()
    if ZoneInfo and name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    if ZoneInfo:
        try:
            return ZoneInfo("Europe/Istanbul")
        except Exception:
            pass
    return None


def _to_local(dt_utc):
    tz = _local_tz()
    if tz:
        return dt_utc.astimezone(tz)
    return dt_utc.astimezone()  # son çare: sistem saati


def slots():
    raw = (os.getenv("SCHEDULE_TIMES") or "00:00,06:00,12:00,18:00").split(",")
    times = [t.strip() for t in raw if t.strip()] or ["00:00", "06:00", "12:00", "18:00"]
    runs_raw = (os.getenv("SCHEDULE_RUNS_PER_SLOT") or "1,1,1,1").split(",")
    result = []
    for index, value in enumerate(times):
        try:
            runs = int(runs_raw[index]) if index < len(runs_raw) else 1
        except ValueError:
            runs = 1
        result.append({"index": index, "utc": value, "runs": max(1, runs)})
    return result


def _candidate(now_utc, utc_hhmm):
    hour, minute = (int(x) for x in utc_hhmm.split(":"))
    value = now_utc.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if value <= now_utc:
        value += timedelta(days=1)
    return value


def _same_day_candidate(now_utc, utc_hhmm):
    hour, minute = (int(x) for x in utc_hhmm.split(":"))
    return now_utc.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def snapshot(now=None):
    """Web ve Telegram için tek, hafif durum görüntüsü."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    state = _state()
    today = now_utc.date().isoformat()
    day_matches = state.get("day") == today
    finished = state.get("slots", {}) if day_matches else {}

    all_slots = []
    for item in slots():
        same_day = _same_day_candidate(now_utc, item["utc"])
        following = _candidate(now_utc, item["utc"])
        local = _to_local(same_day).strftime("%H:%M")
        entry = finished.get(str(item["index"]), {})
        recorded = "exit_code" in entry
        done = int(entry.get("exit_code", -1)) == 0
        # Slot kaydı yazıldıysa üretim bitti demektir; pencere içinde olsa bile
        # "ÜRETİLİYOR" gösterme, hemen sonraki sayıma geç.
        active = (
            not recorded
            and timedelta(0) <= now_utc - same_day < timedelta(minutes=_ACTIVE_WINDOW_MINUTES)
        )
        all_slots.append({
            "index": item["index"],
            "utc": item["utc"],
            "local": local,
            "runs": item["runs"],
            "done_today": done,
            "active": active,
            "epoch_ms": int(following.timestamp() * 1000),
        })

    next_slot = min(all_slots, key=lambda s: s["epoch_ms"])
    seconds = max(0, int((next_slot["epoch_ms"] / 1000 - time.time())))
    active_slot = next((s for s in all_slots if s["active"]), None)

    return {
        "now": _to_local(now_utc).strftime("%Y-%m-%d %H:%M:%S"),
        "now_epoch_ms": int(time.time() * 1000),
        "next_index": next_slot["index"],
        "next": dict(next_slot, seconds_left=seconds),
        "active": active_slot["index"] if active_slot else None,
        "slots": all_slots,
    }


def format_countdown(data=None):
    data = data or snapshot()
    seconds = data["next"]["seconds_left"]
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    clock = f"{hours:02d}:{minutes:02d}:{secs:02d}"
    next_slot = data["next"]
    lines = [
        f"⏳ <b>Sıradaki üretim</b>: Slot {next_slot['index']} · "
        f"{next_slot['local']} · {next_slot['runs']} video",
        f"🕐 Kalan: <code>{clock}</code>",
    ]
    if data.get("active") is not None:
        lines.append(f"🎬 Şu an üretim çalışıyor: Slot {data['active']}")
    lines.append("Bugünkü slotlar: " + " · ".join(
        f"{s['index']}:{'✅' if s['done_today'] else ('🔄' if s['active'] else '⏳')}"
        for s in data["slots"]
    ))
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Proaktif hatırlatmalar
# ----------------------------------------------------------------------
_sent = {}
_last_next = None
_completed = set()  # gerçekten biten slot'lar (done_today=True)


def reminder_loop(emit):
    """Webapp içinde tek daemon thread olarak çalışır."""
    global _last_next
    while True:
        try:
            data = snapshot()
            index = data["next_index"]
            seconds = data["next"]["seconds_left"]
            day = datetime.now().strftime("%Y-%m-%d")

            for lead in (600, 60):
                if lead <= seconds < lead + 25:
                    key = (day, index, lead)
                    if key not in _sent:
                        _sent[key] = True
                        emit(
                            "countdown", "info", "hatırlatma",
                            f"⏰ Slot {index} için {lead // 60} dakika kaldı "
                            f"({data['next']['local']}, {data['next']['runs']} video).",
                        )

            # "Tamamlandı" mesajı yalnızca slot GERÇEKTEN bittiğinde (state'de
            # exit_code yazıldığında) gönderilir. next_index değişimi slot'un
            # BAŞLADIĞI anlamına gelir — eskiden o anda yanlış mesaj gidiyordu.
            for slot in data.get("slots", []):
                if slot.get("done_today") and slot["index"] not in _completed:
                    _completed.add(slot["index"])
                    emit(
                        "countdown", "success", "sıra",
                        f"✅ Slot {slot['index']} tamamlandı ve yayınlandı.",
                    )
            _last_next = index
            if len(_sent) > 200:
                _sent.clear()
        except Exception:
            pass
        time.sleep(20)
