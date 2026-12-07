#!/usr/bin/env python3
"""Fully automatic daily YouTube Shorts scheduler.

Publishes at most SCHEDULE_MAX_PER_DAY English Shorts, split across several
UTC time slots that match the strongest English-speaking audience windows
(midday and early evening in US Eastern time).

    python scheduler.py --status              # plan + state
    python scheduler.py --dry-run             # show what would run
    python scheduler.py --once --slot 0       # run one slot now (Task Scheduler)
    python scheduler.py --loop                # resident loop, all slots
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

from modules.paths import ensure_ffmpeg_on_path
from modules import activity, llm_guard, quiet, retry_manager

load_dotenv()
ensure_ffmpeg_on_path()

STATE_FILE = os.path.join(PROJECT_ROOT, ".mp", "scheduler_state.json")
# Telegram'dan yazılan runtime ayarları — container restart gerektirmez.
SLOT_OVERRIDE = os.path.join(PROJECT_ROOT, ".mp", "slot_override.json")
AUTO_FLAG = os.path.join(PROJECT_ROOT, ".mp", "auto_enabled.json")
LOG_FILE = os.path.join(PROJECT_ROOT, ".mp", "scheduler.log")
RUN_LOCK = os.path.join(PROJECT_ROOT, ".mp", "scheduler_run.lock")


def llm_ready(attempts=3, delay=5):
    """Canlı LLM gateway kontrolü — diskteki model listesine güvenmez."""
    from modules import llm

    for attempt in range(attempts):
        if llm.endpoint_alive():
            return True, attempt + 1
        if attempt + 1 < attempts:
            time.sleep(delay)
    return False, attempts


@contextmanager
def run_guard():
    """Tek seferde yalnızca bir slot çalışsın — önceki bitmeden yeni başlamasın."""
    acquired = False
    try:
        fd = os.open(RUN_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("utf-8"))
        os.close(fd)
        acquired = True
    except FileExistsError:
        try:
            age = time.time() - os.path.getmtime(RUN_LOCK)
        except OSError:
            age = 0
        if age > 3600:  # 1 saatten eski kilit = bayat
            try:
                os.remove(RUN_LOCK)
                fd = os.open(RUN_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("utf-8"))
                os.close(fd)
                acquired = True
            except OSError:
                pass
    try:
        yield acquired
    finally:
        if acquired:
            try:
                os.remove(RUN_LOCK)
            except OSError:
                pass


def env(name, default=""):
    return (os.getenv(name) or default).strip()


# ---------------------------------------------------------------- state ----
def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except OSError as e:
        log(f"⚠️ Could not save scheduler state: {e}")


def fresh_state(today):
    return {"day": today, "published": 0, "slots": {}}


def normalize_state(state, today):
    if state.get("day") != today:
        return fresh_state(today)
    state.setdefault("published", 0)
    state.setdefault("slots", {})
    return state


# ---------------------------------------------------------------- config ----
def privacy_mode():
    """Telegram /privacy komutunun yazdığı override, yoksa .env."""
    try:
        with open(os.path.join(PROJECT_ROOT, ".mp", "privacy_override.json"),
                  "r", encoding="utf-8") as handle:
            value = str(json.load(handle).get("privacy", "")).strip()
        if value in ("private", "unlisted", "public"):
            return value
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return env("SCHEDULE_PRIVACY", "private")


def auto_enabled():
    """Telegram /otomatik komutunun yazdığı bayrak."""
    try:
        with open(AUTO_FLAG, "r", encoding="utf-8") as handle:
            return bool(json.load(handle).get("enabled", True))
    except (OSError, json.JSONDecodeError, ValueError):
        return True


def slots():
    """Return [(utc 'HH:MM', runs), ...] — önce Telegram override, sonra env."""
    try:
        with open(SLOT_OVERRIDE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        override_times = data.get("times") or []
        if (isinstance(override_times, list) and 1 <= len(override_times) <= 4
                and all(isinstance(t, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t)
                        for t in override_times)):
            override_runs = data.get("runs") or [1] * len(override_times)
            runs_override = []
            for index in range(len(override_times)):
                try:
                    value = int(override_runs[index]) if index < len(override_runs) else 1
                except (TypeError, ValueError):
                    value = 1
                runs_override.append(max(1, value))
            return list(zip(override_times, runs_override))
    except (OSError, json.JSONDecodeError, TypeError):
        pass

    times = [t.strip() for t in env("SCHEDULE_TIMES", "00:00,06:00,12:00,18:00").split(",") if t.strip()]
    if not times:
        times = ["00:00", "06:00", "12:00", "18:00"]

    runs_raw = [r.strip() for r in env("SCHEDULE_RUNS_PER_SLOT", "1,1,1,1").split(",") if r.strip()]
    runs = []
    for i, t in enumerate(times):
        try:
            value = int(runs_raw[i]) if i < len(runs_raw) else 1
        except ValueError:
            value = 1
        runs.append(max(1, value))
    return list(zip(times, runs))


def max_per_day():
    try:
        return max(1, int(env("SCHEDULE_MAX_PER_DAY", "4")))
    except ValueError:
        return 4


def local_time(utc_hhmm):
    """Slot'u Türkiye yerel saatinde göster (UTC+3).

    Container'da TZ env var olsa bile Python tzset() çağrılmadığı için
    astimezone() UTC döndürebiliyor — zoneinfo ile açıkça çöz.
    """
    hh, mm = [int(x) for x in utc_hhmm.split(":")]
    now = datetime.now(timezone.utc)
    utc_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    # Slot bugün geçtiyse yarınkini göster — next_slot() mantığıyla uyumlu.
    if utc_dt <= now:
        utc_dt += timedelta(days=1)
    try:
        from zoneinfo import ZoneInfo

        local = utc_dt.astimezone(ZoneInfo(os.getenv("TZ") or "Europe/Istanbul"))
    except Exception:
        local = utc_dt.astimezone()
    return local.strftime("%Y-%m-%d %H:%M %Z")


def next_slot():
    """Index of the next future UTC slot, and its datetime."""
    now = datetime.now(timezone.utc)
    best_index, best_dt = 0, None
    for index, (utc_hhmm, _runs) in enumerate(slots()):
        hh, mm = [int(x) for x in utc_hhmm.split(":")]
        candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        if best_dt is None or candidate < best_dt:
            best_index, best_dt = index, candidate
    return best_index, best_dt


def log(message):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass

    # Aynı satır ortak olay akışına da gider (web + Telegram).
    low = message.lower()
    if "freellmapi" in low or "router" in low:
        source = "watchdog"
    elif any(word in low for word in ("upload", "yükleme", "retry", "tekrar")):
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

    activity.emit(source, level, "zamanlayıcı", message.strip(),
                  telegram=not message.startswith("   "))


def _next_suggestion(slot_index=0):
    """Haftalık analizin önerdiği gerçek konulardan tüketilmemiş olanı al.

    Öneriler yine de main.py'deki doğrulama katmanından geçer — uydurma reddedilir.
    """
    path = os.path.join(PROJECT_ROOT, "intelligence", "topic_suggestions.json")
    state_path = os.path.join(PROJECT_ROOT, ".mp", "used_suggestions.json")
    if not os.path.exists(path):
        return None
    try:
        data = json.load(open(path, "r", encoding="utf-8"))
        topics = data.get("topics") or []
        used = []
        if os.path.exists(state_path):
            used = json.load(open(state_path, "r", encoding="utf-8"))
        available = [t for t in topics if (t.get("topic") or "") not in used]
        if not available:
            return None
        # Slot index'e göre farklı öneri seç (aynı gün 3 slot aynı öneriyi almasın).
        item = available[slot_index % len(available)]
        title = str(item.get("topic") or "").strip()
        if not title:
            return None
        used.append(title)
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(used[-30:], f, ensure_ascii=False, indent=2)
        log(f"💡 Analiz önerisi kullanıldı: {title[:70]} ({item.get('niche')}/{item.get('hook')})")
        return title
    except Exception:
        return None


def _next_channel_trend():
    """Kanal-uyum skorlu trend önerisinden tüketilmemiş olanı al (LLM uygulamaz)."""
    path = os.path.join(PROJECT_ROOT, "intelligence", "channel_trend_suggestions.json")
    if not os.path.exists(path):
        return None
    if env("CHANNEL_FIT_ENABLED", "true").lower() in ("0", "false", "no", "off"):
        return None
    try:
        data = json.load(open(path, "r", encoding="utf-8"))
        try:
            threshold = float(env("CHANNEL_FIT_MIN_SCORE", "0.55"))
        except ValueError:
            threshold = 0.55
        topics = [t for t in (data.get("topics") or [])
                  if float(t.get("score") or 0) >= threshold]
        used_path = os.path.join(PROJECT_ROOT, ".mp", "used_suggestions.json")
        used = []
        if os.path.exists(used_path):
            used = json.load(open(used_path, "r", encoding="utf-8"))
        available = [t for t in topics if (t.get("topic") or "") not in used]
        if not available:
            return None
        item = available[0]
        title = str(item.get("topic") or "").strip()
        if not title:
            return None
        used.append(title)
        os.makedirs(os.path.dirname(used_path), exist_ok=True)
        with open(used_path, "w", encoding="utf-8") as f:
            json.dump(used[-30:], f, ensure_ascii=False, indent=2)
        log(f"🎯 Kanal-uyum önerisi kullanıldı: {title[:70]} ({item.get('niche')}/{item.get('score')})")
        return title
    except Exception:
        return None


def pick_topic(slot_index=0):
    single = env("SCHEDULE_TOPIC")
    if single:
        return single
    # Önce haftalık analizin önerdiği gerçek konular (doğrulama yine geçer).
    suggested = _next_suggestion(slot_index)
    if suggested:
        return suggested
    channel_trend = _next_channel_trend()
    if channel_trend:
        return channel_trend
    topics_file = env("SCHEDULE_TOPICS_FILE")
    if topics_file and os.path.isfile(topics_file):
        with open(topics_file, "r", encoding="utf-8") as f:
            topics = [line.strip() for line in f if line.strip() and not line.startswith("#")]
        if topics:
            # Slot index'i de ekle — aynı günün 3 slot'u aynı konuyu seçmesin.
            day = datetime.now(timezone.utc).timetuple().tm_yday
            return topics[(day * len(slots()) + slot_index) % len(topics)]
    return None  # viral playbook picks a fresh niche every run


def build_command(runs, topic=None, force=False):
    cmd = [sys.executable, os.path.join(PROJECT_ROOT, "main.py")]
    if topic:
        cmd += ["--topic", topic]
    cmd += [
        "--runs", str(runs),
        "--lang", env("SCHEDULE_LANG", "en"),
        "--privacy", privacy_mode(),
        "--upload-method", env("SCHEDULE_UPLOAD_METHOD", "browser"),
    ]
    if env("SCHEDULE_UPLOAD", "true").lower() in ("1", "true", "yes"):
        cmd.append("--upload")
    if force:
        cmd.append("--keep-cache")
    return cmd


# ------------------------------------------------------------------ run -----
def run_once(slot_index=0, force=False, dry_run=False):
    """Slot'u yalnızca başka bir slot çalışmıyorsa çalıştır (overlap yok)."""
    with run_guard() as acquired:
        if not acquired:
            log(f"⏭️ Slot {slot_index} atlandı — başka bir slot hâlâ çalışıyor.")
            return 0
        return _run_once_inner(slot_index, force, dry_run)


def _run_once_inner(slot_index=0, force=False, dry_run=False):
    configured = slots()
    if slot_index < 0 or slot_index >= len(configured):
        log(f"❌ Slot {slot_index} does not exist (have {len(configured)}).")
        return 1

    utc_hhmm, slot_runs = configured[slot_index]
    today = datetime.now(timezone.utc).date().isoformat()
    state = normalize_state(load_state(), today)

    # Yalnızca BAŞARILI slot'lar "bugün çalıştı" sayılır. Başarısız slot
    # kotayı tüketmez ve bir sonraki kontrol turunda yeniden denenebilir.
    prior = state["slots"].get(str(slot_index)) or {}
    if not force and prior.get("exit_code") == 0:
        log(f"⏭️ Slot {slot_index} ({utc_hhmm} UTC) already ran today.")
        return 0
    # Başarısız slot hemen tekrar denenmesin — en az 5 dk cooldown.
    if not force and prior.get("exit_code") not in (None, 0):
        finished = prior.get("finished_at") or ""
        try:
            when = datetime.fromisoformat(finished)
            if (datetime.now() - when).total_seconds() < 300:
                return 0
        except ValueError:
            pass

    # LLM erişimi: Docker'da harici (host/tunnel), yerel router başlatma yok.
    # Sadece erişilebilirliği kontrol et — Windows kısayolu çalıştırma.
    if os.path.exists("/.dockerenv"):
        # .mp/llm_models.json eski model listesini sakladığı için gateway kapalıyken
        # discover_models() yine dolu dönerdi. Yalnızca canlı yanıta güveniyoruz.
        ready, tries = llm_ready()
        if not ready:
            log(f"❌ FreeLLMAPI erişilemiyor ({tries} canlı deneme) — slot kilitli kalacak.")
            return 1
        if tries > 1:
            log(f"✅ FreeLLMAPI {tries}. denemede erişilebilir oldu.")
    else:
        health = llm_guard.ensure()
        if not health.get("ok"):
            log(f"❌ FreeLLMAPI is not available ({health.get('action')}). "
                f"Slot {slot_index} will stay unlocked for a retry.")
            log(f"   {health.get('detail', '')}")
            return 1
        if health.get("action") == "started":
            log("✅ FreeLLMAPI was down — relaunched automatically.")

    remaining = max_per_day() - int(state["published"])
    if remaining <= 0:
        log("⏭️ Daily cap reached — no more Shorts today.")
        return 0

    runs = min(slot_runs, remaining)
    cmd = build_command(runs, pick_topic(slot_index), force)
    topic = cmd[cmd.index("--topic") + 1] if "--topic" in cmd else "(AI picks a fresh niche)"

    log(f"🚀 Slot {slot_index} · {utc_hhmm} UTC ({local_time(utc_hhmm)} local) · "
        f"{runs} Short(s) · topic: {topic}")
    log("   " + " ".join(f'"{a}"' if " " in a else a for a in cmd))

    if dry_run:
        log("🧪 Dry run — nothing executed.")
        return 0

    result = quiet.run(cmd, cwd=PROJECT_ROOT)
    if result.returncode == 0:
        log(f"✅ Slot {slot_index} finished successfully ({runs} Short(s)).")
        # Kota yalnızca gerçekten yayınlanan video kadar artar.
        state["published"] = int(state["published"]) + runs
    else:
        log(f"❌ Slot {slot_index} exited with code {result.returncode} — "
            f"kota tüketilmedi, slot yeniden denenecek.")

    state["slots"][str(slot_index)] = {
        "utc": utc_hhmm,
        "runs": runs,
        "exit_code": result.returncode,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
    }
    save_state(state)
    maybe_weekly_analyst(state)
    return result.returncode


def maybe_weekly_analyst(state):
    """Günlük mikro-analiz + haftalık derinlemesine rapor."""
    if env("ANALYST_ENABLED", "true").lower() in ("0", "false", "no"):
        return
    now = datetime.now(timezone.utc)

    # Günlük mikro-analiz: gerçek izlenme ile ağırlıkları EMA ile güncelle.
    day_key = now.date().isoformat()
    if state.get("micro_day") != day_key:
        try:
            from modules import analyst

            result = analyst.quick_update(telegram_notify=True)
            state["micro_day"] = day_key
            save_state(state)
            if result.get("ok"):
                log(f"🧠 Günlük öğrenme: {result['videos']} video, medyan {result['median']}, "
                    f"{len(result.get('changes') or [])} ağırlık güncellendi.")
            else:
                log(f"🧠 Günlük öğrenme atlandı: {result.get('reason', '')[:80]}")
        except Exception as e:
            log(f"⚠️ Günlük analiz hatası: {str(e)[:100]}")
    try:
        target_day = int(env("ANALYST_WEEKDAY", "6"))
    except ValueError:
        target_day = 6
    if now.weekday() != target_day:
        return

    week_key = now.strftime("%G-W%V")
    if state.get("analyst_week") == week_key:
        return

    log("📊 Running weekly long-context analyst...")
    try:
        from modules import analyst

        result = analyst.run_report()
        if result.get("ok"):
            log(f"✅ Analyst report saved: {result.get('report')}")
            log(f"   {result.get('summary', '')[:220]}")
        else:
            log(f"⚠️ Analyst skipped: {result.get('reason')}")
    except Exception as e:
        log(f"⚠️ Analyst failed: {e}")
    state["analyst_week"] = week_key
    state["analyst_at"] = now.isoformat(timespec="seconds")
    save_state(state)


def run_loop():
    log("🕒 Resident scheduler started.")
    log(f"   Slots (UTC): {', '.join(f'{i}: {t} UTC x{r}' for i, (t, r) in enumerate(slots()))}")
    log(f"   Daily cap: {max_per_day()} Short(s)")
    was_enabled = True
    while True:
        if not auto_enabled():
            if was_enabled:
                log("⏸️ Otomatik üretim Telegram'dan durduruldu; slotlar bekliyor.")
                was_enabled = False
            time.sleep(60)
            continue
        if not was_enabled:
            log("▶️ Otomatik üretim Telegram'dan yeniden açıldı.")
            was_enabled = True
        index, when = next_slot()
        wait = (when - datetime.now(timezone.utc)).total_seconds()
        log(f"💤 Next: slot {index} at {when.strftime('%Y-%m-%d %H:%M UTC')} "
            f"({local_time(slots()[index][0])} local) — {wait / 3600:.1f} h")
        while wait > 0:
            time.sleep(min(30, wait))
            wait = (when - datetime.now(timezone.utc)).total_seconds()
        run_once(index)


# ------------------------------------------------------------------- cli ----
def main():
    parser = argparse.ArgumentParser(description="Automatic English YouTube Shorts scheduler.")
    parser.add_argument("--once", action="store_true", help="Run one slot now.")
    parser.add_argument("--slot", type=int, default=0, help="Slot index for --once (default: 0).")
    parser.add_argument("--loop", action="store_true", help="Run continuously at all UTC slots.")
    parser.add_argument("--force", action="store_true", help="Ignore the same-day slot guard.")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan without executing.")
    parser.add_argument("--status", action="store_true", help="Show schedule + state.")
    parser.add_argument("--analyze", action="store_true", help="Run the weekly analyst now.")
    parser.add_argument("--ensure-llm", action="store_true",
                        help="Only check/relaunch FreeLLMAPI (watchdog task).")
    parser.add_argument("--retry-uploads", action="store_true",
                        help="Retry failed/unverified YouTube uploads.")
    args = parser.parse_args()

    if args.retry_uploads:
        result = retry_manager.run_retries()
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result.get("failed", 0) == 0 else 1

    if args.ensure_llm:
        result = llm_guard.ensure()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if args.analyze:
        from modules import analyst

        result = analyst.run_report()
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if args.status:
        print("Schedule (UTC → this PC):")
        for i, (t, r) in enumerate(slots()):
            print(f"  slot {i}: {t} UTC → {local_time(t)}  · {r} Short(s)")
        print(f"Daily cap: {max_per_day()}")
        print(f"FreeLLMAPI: {'OK' if llm_guard.is_alive() else 'DOWN'}")
        print(f"Upload retries pending: {len(retry_manager.pending())}")
        index, when = next_slot()
        print(f"Next: slot {index} at {when.strftime('%Y-%m-%d %H:%M UTC')}")
        print("State:")
        print(json.dumps(normalize_state(load_state(),
                                         datetime.now(timezone.utc).date().isoformat()),
                         indent=2, ensure_ascii=False))
        return 0

    if args.loop:
        run_loop()
        return 0

    return run_once(args.slot, force=args.force, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
