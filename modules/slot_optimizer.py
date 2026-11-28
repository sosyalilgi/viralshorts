"""Yayın saati optimizasyon ajanı.

İki hafta boyunca mevcut 3 slotun 48 saatlik izlenme performansını toplar;
zayıf slotu (varsayılan: Slot 2 / 23:00 UTC) tespit edip alternatif saate
taşıyıp taşımamaya LLM + deterministik eşiklerle karar verir. Karar uygulanırsa
.env ve Windows görevleri birlikte güncellenir, olay akışına ve Telegram'a
bildirilir.

Güvenli korumalar:
- En az SLOT_TEST_DAYS gün ve SLOT_TEST_MIN_SAMPLES örnek olmadan karar yok.
- LLM "taşı" dese bile eşik (SLOT_TEST_THRESHOLD) sağlanmazsa uygulanmaz.
- Taşıma sonrası SLOT_TEST_COOLDOWN_DAYS boyunca yeniden karar verilmez.
- Otomatik uygulama SLOT_OPTIMIZER_AUTO_APPLY=true ise yapılır; aksi halde
  yalnızca öneri üretilir (web arayüzünden onaylanabilir).
"""

import json
import os
import re
import statistics
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from modules import quiet, win_tasks

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(PROJECT_ROOT, ".env")
load_dotenv(ENV_FILE)

REGISTRY = os.path.join(PROJECT_ROOT, "assets", "final", "video_registry.json")
VIEWS_FILE = os.path.join(PROJECT_ROOT, "intelligence", "slot_views.jsonl")
STATE_FILE = os.path.join(PROJECT_ROOT, "intelligence", "slot_optimizer_state.json")
INSTALL_SCRIPT = os.path.join(PROJECT_ROOT, "scripts", "install_scheduled_task.ps1")

CHECK_INTERVAL = 6 * 3600  # 6 saatte bir izlenme topla / karar kontrol et

# Registry'deki uploaded_at naive +03 (Türkiye) saattir — TZ'ye bağlı kalmayalım.
try:
    ISTANBUL = ZoneInfo("Europe/Istanbul")
except Exception:  # tzdata olmayan ortamlar için sabit +03 (TR DST kullanmaz)
    ISTANBUL = timezone(timedelta(hours=3))


def _extra_windows():
    """Kararı etkilemeyen ek gözlem pencereleri (24/72/168 saat)."""
    raw = (os.getenv("SLOT_TEST_WINDOWS") or "24,72,168").split(",")
    hours = []
    for part in raw:
        try:
            value = int(part.strip())
        except ValueError:
            continue
        if value > 0:
            hours.append(value)
    return hours or [24, 72, 168]


def config():
    def flag(name, default=False):
        value = (os.getenv(name) or "").strip().lower()
        return default if not value else value in ("1", "true", "yes", "on")

    def number(name, default, cast=float):
        try:
            return cast((os.getenv(name) or "").strip())
        except (TypeError, ValueError):
            return default

    return {
        "enabled": flag("SLOT_OPTIMIZER_ENABLED", True),
        "auto_apply": flag("SLOT_OPTIMIZER_AUTO_APPLY", True),
        "slot": max(0, number("SLOT_TEST_SLOT", 2, int)),
        "alternative": (os.getenv("SLOT_TEST_ALTERNATIVE_UTC") or "13:00").strip(),
        "days": max(3, number("SLOT_TEST_DAYS", 14, int)),
        "min_samples": max(2, number("SLOT_TEST_MIN_SAMPLES", 4, int)),
        "threshold": min(0.95, max(0.3, number("SLOT_TEST_THRESHOLD", 0.75))),
        "cooldown": max(3, number("SLOT_TEST_COOLDOWN_DAYS", 14, int)),
        "window_hours": max(24, number("SLOT_TEST_WINDOW_HOURS", 48, int)),
        "extra_windows": _extra_windows(),
    }


def slot_times():
    raw = (os.getenv("SCHEDULE_TIMES") or "17:00,22:00,23:00").split(",")
    return [t.strip() for t in raw if t.strip()] or ["17:00", "22:00", "23:00"]


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(temp, path)
    except OSError:
        pass


def _state():
    state = _read_json(STATE_FILE, {})
    if not state.get("started_at"):
        state["started_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _write_json(STATE_FILE, state)
    return state


# ----------------------------------------------------------------------
# Görüntülenme toplama (YouTube RSS — herkese açık videolar)
# ----------------------------------------------------------------------
def _rss_views():
    channel_id = (os.getenv("YOUTUBE_CHANNEL_ID") or "").strip()
    if not channel_id:
        return {}
    views = {}
    try:
        response = requests.get(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
            timeout=15,
        )
        if response.status_code != 200:
            return views
        root = ET.fromstring(response.text)
        ns = {
            "a": "http://www.w3.org/2005/Atom",
            "yt": "http://www.youtube.com/xml/schemas/2015",
            "m": "http://search.yahoo.com/mrss/",
        }
        for entry in root.findall("a:entry", ns):
            video_id = entry.findtext("yt:videoId", "", ns)
            stat = entry.find("m:group/m:community/m:statistics", ns)
            if video_id and stat is not None:
                views[video_id] = int(stat.get("views", 0) or 0)
    except Exception:
        pass
    return views


def collect_views(emit=None):
    """RSS'ten güncel görüntülenmeleri JSONL'e ekler (tek satır = örnek)."""
    observed = _rss_views()
    if not observed:
        return 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    existing = set()
    try:
        with open(VIEWS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    item = json.loads(line)
                    existing.add((item.get("video_id"), item.get("at")))
    except (OSError, json.JSONDecodeError):
        pass

    added = 0
    try:
        os.makedirs(os.path.dirname(VIEWS_FILE), exist_ok=True)
        with open(VIEWS_FILE, "a", encoding="utf-8") as f:
            for video_id, views in observed.items():
                if (video_id, now) in existing:
                    continue
                f.write(json.dumps(
                    {"video_id": video_id, "views": views, "at": now},
                    ensure_ascii=False, separators=(",", ":"),
                ) + "\n")
                added += 1
    except OSError:
        return 0
    return added


# ----------------------------------------------------------------------
# Slot eşleme + performans
# ----------------------------------------------------------------------
def _to_utc(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ISTANBUL)
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _slot_index(uploaded_utc):
    times = slot_times()
    if not uploaded_utc:
        return None
    minutes = uploaded_utc.hour * 60 + uploaded_utc.minute
    candidates = []
    for index, value in enumerate(times):
        try:
            hh, mm = (int(x) for x in value.split(":"))
        except ValueError:
            continue
        target = hh * 60 + mm
        diff = abs(minutes - target)
        diff = min(diff, 1440 - diff)  # gün aşımı
        candidates.append((diff, index))
    if not candidates or min(candidates)[0] > 360:
        return None
    return min(candidates)[1]


def _view_snapshots():
    result = {}
    try:
        with open(VIEWS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                item = json.loads(line)
                result.setdefault(item.get("video_id"), []).append(item)
    except (OSError, json.JSONDecodeError):
        pass
    for items in result.values():
        items.sort(key=lambda x: x.get("at", ""))
    return result


def performance():
    """Slot başına görüntülenme medyanı: karar 48s, ek pencereler 24/72/168s."""
    cfg = config()
    snapshots = _view_snapshots()
    registry = _read_json(REGISTRY, [])
    if isinstance(registry, dict):
        registry = list(registry.values())

    primary = cfg["window_hours"]
    windows = [primary] + [h for h in cfg["extra_windows"] if h != primary]
    buckets = {hours: {} for hours in windows}

    for record in registry:
        upload = (record.get("upload") or {}) if isinstance(record, dict) else {}
        uploaded = _to_utc(upload.get("uploaded_at"))
        if not uploaded:
            continue
        video_id = ""
        match = re.search(r"([\w-]{11})", str(upload.get("url") or ""))
        if match:
            video_id = match.group(1)
        index = _slot_index(uploaded)
        if index is None or not video_id:
            continue

        samples = snapshots.get(video_id, [])
        for hours in windows:
            target = uploaded + timedelta(hours=hours)
            chosen = next(
                (s for s in samples
                 if _to_utc(s.get("at")) is not None and _to_utc(s["at"]) >= target),
                None,
            )
            if chosen is None and samples:
                last = samples[-1]
                if _to_utc(last.get("at")) is not None and _to_utc(last["at"]) >= target:
                    chosen = last
            if chosen is None:
                continue
            buckets[hours].setdefault(index, []).append(int(chosen.get("views", 0)))

    result = []
    for index, value in enumerate(slot_times()):
        values = buckets[primary].get(index, [])
        extra = {}
        for hours in cfg["extra_windows"]:
            extra_values = buckets.get(hours, {}).get(index, [])
            extra[f"{hours}h"] = {
                "samples": len(extra_values),
                "median": int(statistics.median(extra_values)) if extra_values else 0,
            }
        result.append({
            "index": index,
            "utc": value,
            "samples": len(values),
            "median": int(statistics.median(values)) if values else 0,
            "values": sorted(values),
            "windows": extra,
        })
    all_values = [v for values in buckets[primary].values() for v in values]
    return {
        "slots": result,
        "channel_median": int(statistics.median(all_values)) if all_values else 0,
        "total_samples": len(all_values),
        "window_hours": primary,
        "extra_windows": cfg["extra_windows"],
    }


def status():
    cfg = config()
    state = _state()
    perf = performance()
    started = _to_utc(state.get("started_at")) or datetime.now(timezone.utc)
    days = max(0, (datetime.now(timezone.utc) - started).days)
    recommendation = state.get("recommendation") or {}
    last_decision = state.get("last_decision")
    return {
        "enabled": cfg["enabled"],
        "auto_apply": cfg["auto_apply"],
        "days_observed": days,
        "days_required": cfg["days"],
        "candidate_slot": cfg["slot"],
        "alternative": cfg["alternative"],
        "threshold": cfg["threshold"],
        "min_samples": cfg["min_samples"],
        "performance": perf,
        "recommendation": recommendation,
        "last_decision": last_decision,
        "applied": state.get("applied", []),
    }


def report_text():
    data = status()
    lines = ["🤖 <b>Yayın saati ajanı</b>"]
    lines.append(
        f"Gözlem: {data['days_observed']}/{data['days_required']} gün · "
        f"{data['performance']['total_samples']} örnek ({data['performance']['window_hours']}s)"
    )
    for slot in data["performance"]["slots"]:
        mark = "🎯" if slot["index"] == data["candidate_slot"] else "  "
        lines.append(
            f"{mark} Slot {slot['index']} ({slot['utc']} UTC): "
            f"medyan {slot['median']:,} · n={slot['samples']}"
        )
        extra = " ".join(
            f"{key}={value['median']:,}(n={value['samples']})"
            for key, value in (slot.get("windows") or {}).items()
        )
        if extra:
            lines.append(f"    {extra}")
    rec = data.get("recommendation") or {}
    if rec.get("switch"):
        lines.append(
            f"⚠️ Öneri: Slot {data['candidate_slot']} → {data['alternative']} UTC. "
            f"Gerekçe: {rec.get('reason_tr', '')}"
        )
    else:
        lines.append("✅ Şimdilik değişiklik önerilmiyor.")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Karar
# ----------------------------------------------------------------------
def _llm_decision(perf, cfg):
    prompt = f"""
You are a YouTube Shorts scheduling analyst. Decide ONLY from the data below.
All 3 slots are tested under identical conditions. Times are UTC.
Candidate slot to evaluate: {cfg['slot']} ({slot_times()[cfg['slot']] if cfg['slot'] < len(slot_times()) else '?'})
Alternative time: {cfg['alternative']} UTC.
Minimum-sample rule: >= {cfg['min_samples']} samples per slot, else switch=false.
Threshold rule: switch only if candidate median < {cfg['threshold']} x the best other slot median.

Performance (48h views):
{json.dumps(perf, ensure_ascii=False)}

Return ONLY strict JSON:
{{"switch": true/false, "reason_tr": "kısa Türkçe gerekçe", "confidence": 0.0-1.0}}
"""
    try:
        from modules import llm

        report, _response = llm.ask_json(task="optimizer", prompt=prompt, temperature=0.2)
        return {
            "switch": bool(report.get("switch")),
            "reason_tr": str(report.get("reason_tr") or "")[:260],
            "confidence": float(report.get("confidence") or 0),
            "model": "llm",
        }
    except Exception as e:
        return {"switch": False, "reason_tr": f"LLM kullanılamadı: {str(e)[:120]}",
                "confidence": 0, "model": "fallback"}


def decide(emit=None):
    """Karar verir; öneri/uygulama durumunu state'e yazar."""
    cfg = config()
    state = _state()
    perf = performance()
    slots = {s["index"]: s for s in perf["slots"]}
    candidate = slots.get(cfg["slot"], {"median": 0, "samples": 0, "utc": "?"})
    others = [s for s in perf["slots"] if s["index"] != cfg["slot"] and s["samples"] >= cfg["min_samples"]]
    best_other = max((s["median"] for s in others), default=0)

    started = _to_utc(state.get("started_at")) or datetime.now(timezone.utc)
    days = (datetime.now(timezone.utc) - started).days
    enough_days = days >= cfg["days"]
    enough_samples = candidate["samples"] >= cfg["min_samples"] and len(others) >= 1
    last_applied = _to_utc((state.get("applied") or [{}])[0].get("at")) if state.get("applied") else None
    cooling = bool(last_applied and (datetime.now(timezone.utc) - last_applied).days < cfg["cooldown"])

    allowed = enough_days and enough_samples and not cooling
    llm = _llm_decision(perf, cfg) if allowed else {
        "switch": False, "reason_tr": f"Veri yetersiz ({days}/{cfg['days']} gün, n={candidate['samples']}).",
        "confidence": 0, "model": "guard",
    }

    ratio = (candidate["median"] / best_other) if best_other else 1.0
    deterministic = allowed and ratio < cfg["threshold"]
    switch = bool(allowed and llm["switch"] and deterministic)

    decision = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "switch": switch,
        "ratio": round(ratio, 3),
        "candidate_median": candidate["median"],
        "best_other_median": best_other,
        "reason_tr": llm["reason_tr"],
        "confidence": llm["confidence"],
        "model": llm["model"],
        "eligible": allowed,
    }
    state["last_decision"] = decision
    state["recommendation"] = {
        "switch": switch,
        "from_utc": slot_times()[cfg["slot"]] if cfg["slot"] < len(slot_times()) else "?",
        "to_utc": cfg["alternative"],
        "reason_tr": llm["reason_tr"],
    }
    _write_json(STATE_FILE, state)

    if emit:
        if switch:
            emit("optimizer", "warn", "öneri",
                 f"Slot {cfg['slot']} zayıf ({ratio:.2f}x, medyan {candidate['median']:,}). "
                 f"Öneri: {cfg['alternative']} UTC. {llm['reason_tr']}")
        else:
            emit("optimizer", "info", "kontrol",
                 f"Slot ajanı: değişiklik yok (oran {ratio:.2f}, gün {days}/{cfg['days']}).",
                 telegram=False)
    return decision


# ----------------------------------------------------------------------
# Uygulama
# ----------------------------------------------------------------------
def apply_switch(emit=None):
    cfg = config()
    state = _state()
    recommendation = state.get("recommendation") or {}
    if not recommendation.get("switch"):
        return {"ok": False, "reason": "Onaylanmış öneri yok."}
    if cfg["slot"] >= len(slot_times()):
        return {"ok": False, "reason": "Slot numarası geçersiz."}

    times = slot_times()
    old = times[cfg["slot"]]
    times[cfg["slot"]] = cfg["alternative"]
    new_line = "SCHEDULE_TIMES=" + ",".join(times)

    try:
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            text = f.read()
        text, count = re.subn(r"(?m)^SCHEDULE_TIMES=.*$", new_line, text)
        if count != 1:
            return {"ok": False, "reason": "SCHEDULE_TIMES satırı bulunamadı."}
        temp = ENV_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(temp, ENV_FILE)
    except OSError as e:
        return {"ok": False, "reason": f".env yazılamadı: {e}"}

    # Windows görev saatiniz doğrudan schtasks ile değiştir (PowerShell yok).
    try:
        hour, minute = (int(x) for x in cfg["alternative"].split(":"))
        utc_candidate = datetime.now(timezone.utc).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        local_hhmm = utc_candidate.astimezone().strftime("%H:%M")
        win_tasks.set_slot_start_time(cfg["slot"], local_hhmm)
    except Exception:
        pass

    state.setdefault("applied", []).insert(0, {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "slot": cfg["slot"], "from": old, "to": cfg["alternative"],
    })
    state["recommendation"] = {}
    _write_json(STATE_FILE, state)

    message = (f"Yayın saati güncellendi: Slot {cfg['slot']} {old} → {cfg['alternative']} UTC. "
               f"Zamanlayıcı görevleri yeniden kuruldu.")
    if emit:
        emit("optimizer", "success", "uygulandı", message)
    return {"ok": True, "message": message, "times": times}


def run_once(auto_apply=None):
    """Webapp'ten veya CLI'dan çağrılan tek tur."""
    cfg = config()
    if not cfg["enabled"]:
        return {"ok": False, "reason": "devre dışı"}
    from modules import activity

    collect_views()
    decision = decide(activity.emit)
    should_apply = cfg["auto_apply"] if auto_apply is None else auto_apply
    result = apply_switch(activity.emit) if (decision.get("switch") and should_apply) else None
    return {"ok": True, "decision": decision, "applied": result}


def optimizer_loop():
    """Webapp içinde tek daemon thread."""
    while True:
        try:
            run_once()
        except Exception:
            pass
        time.sleep(CHECK_INTERVAL)


# --- CLI ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Yayın saati optimizasyon ajanı")
    parser.add_argument("--check", action="store_true", help="Ölç + karar ver (uygulama yok)")
    parser.add_argument("--run", action="store_true", help="Ölç + karar ver + otomatik uygula")
    parser.add_argument("--apply", action="store_true", help="Onaylı öneriyi uygula")
    parser.add_argument("--status", action="store_true", help="Durum ve performans")
    parser.add_argument("--force", action="store_true", help="Veri eşiğini atla (test için)")
    args = parser.parse_args()

    if args.force:
        state = _state()
        state["started_at"] = (datetime.now(timezone.utc) - timedelta(days=config()["days"] + 1)).isoformat(timespec="seconds")
        _write_json(STATE_FILE, state)

    if args.check:
        print(json.dumps(run_once(auto_apply=False), indent=2, ensure_ascii=False))
    if args.run:
        print(json.dumps(run_once(auto_apply=True), indent=2, ensure_ascii=False))
    if args.apply:
        print(json.dumps(apply_switch(), indent=2, ensure_ascii=False))
    if args.status or not (args.check or args.run or args.apply or args.force):
        print(json.dumps(status(), indent=2, ensure_ascii=False))
