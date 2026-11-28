"""viralshorts operasyonel yönetici ajanı (CEO).

Yetki seviyesi: rapor + güvenli onarım.
- Okur/özetler, soruları yanıtlar, güvenli onarım ve üretim komutlarını çalıştırır.
- PUBLIC yayın, video silme, .env/token değişikliği, para harcama: ASLA.
- Telegram üzerinden 6 saatte bir rapor + kritik olaylarda anında uyarı gönderir.

Tüm kararlar yerel FreeLLMAPI üzerinden alınır; LLM sadece dil/özet içindir,
eylem allowlist kodda belirlenir.
"""

import json
import os
import subprocess
import time
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys

sys.path.insert(0, PROJECT_ROOT)
from dotenv import load_dotenv

load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from modules import (activity, analyst, countdown, resilience, run_log,
                     slot_optimizer, telegram, win_tasks)

STATE_FILE = os.path.join(PROJECT_ROOT, ".mp", "ceo_state.json")
SAFE_ACTIONS = ("status", "repair", "generate", "analyze", "retry", "report")


def _launch(script_name, args):
    """Eski telegram_bot._spawn yoktu — shell'siz, allowlist'li süreç başlatma."""
    log_path = os.path.join(PROJECT_ROOT, ".mp", "ceo_agent.log")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        handle = open(log_path, "a", encoding="utf-8")
        subprocess.Popen(
            [sys.executable, os.path.join(PROJECT_ROOT, script_name), *args],
            cwd=PROJECT_ROOT, stdout=handle, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        return True
    except Exception as exc:
        activity.emit("ceo", "error", "başlatma", str(exc)[:160], telegram=False)
        return False


def _load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"last_report": None, "alerts": {}}


def _save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        temp = STATE_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(temp, STATE_FILE)
    except OSError:
        pass


def config():
    try:
        hours = max(1, int((os.getenv("CEO_REPORT_HOURS") or "6").strip()))
    except ValueError:
        hours = 6
    raw = (os.getenv("CEO_ENABLED") or "true").strip().lower()
    return {
        "enabled": raw not in ("0", "false", "no", "off"),
        "interval": hours * 3600,
    }


def _run_recent(record, hours=6):
    """Run son 6 saatte başladıysa True — eski hatalar raporu kirletmesin.

    Healer olay filtresiyle (2 saat) uyumlu, çok eski kayıtlar CEO'yu yanıltmasın.
    """
    started = str(record.get("started_at") or "")
    if not started:
        return False
    try:
        when = datetime.fromisoformat(started.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.astimezone()
        return (datetime.now().astimezone() - when).total_seconds() <= hours * 3600
    except ValueError:
        return False


def gather():
    """Tüm sistem durumunu tek, LLM'e verilebilir bir nesnede toplar."""
    from modules import runtime

    is_docker = runtime.platform_name() in ("docker", "linux")
    tasks = [] if is_docker else win_tasks.task_list()
    runs = run_log.latest(limit=12)
    registry = []
    try:
        from modules import intelligence

        registry = intelligence.load_registry()[:5]
    except Exception:
        pass

    feed = activity.read(limit=400).get("events", [])
    # Sadece son 2 saatteki hatalar rapora girsin.
    # KRİTİK: event["time"] yalnızca "HH:MM:SS" (tarih YOK) — dünün 10:49'u
    # bugünün 10:49'u sanılıyordu. event["ts"] tam tarihli ("2026-11-25 10:49:11").
    # Her zaman ts kullan; yoksa olayı "doğrulanamadı" olarak işaretle.
    def _recent(event, hours=2):
        raw = str(event.get("ts") or "")
        if not raw:
            return False
        try:
            when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.astimezone()
            return (datetime.now().astimezone() - when).total_seconds() <= hours * 3600
        except ValueError:
            try:
                when = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").astimezone()
                return (datetime.now().astimezone() - when).total_seconds() <= hours * 3600
            except ValueError:
                return False

    errors = [e for e in feed if e.get("level") == "error" and _recent(e)][-8:]
    healer_events = [e for e in feed if e.get("source") == "healer" and _recent(e)][-8:]
    guard_blocks = [
        e for e in feed
        if e.get("level") == "error" and "doğrula" in (e.get("stage") or "")
    ][-8:]

    # Docker'da Windows servis/görev kavramı yok — gerçek durumu webapp'ten al.
    platform = runtime.platform_name()
    if is_docker:
        from modules import telegram_bot as _tb

        mon = (_tb._webapp_json("/api/monitor") or {})
        server = mon.get("server") or {}
        pc = mon.get("pc") or {}
        services = {
            "platform": platform,
            "local_time": server.get("local_time"),
            "uptime": server.get("uptime"),
            "tunnel": "bağlı" if server.get("tunnel") else "kopuk",
            "webapp": bool((_tb._webapp_json("/health") or {}).get("ok")),
            "llm_models": (mon.get("services") or {}).get("model_count"),
            "disk_free_gb": pc.get("disk_free_gb"),
        }
    else:
        services = resilience.status()

    return {
        "now": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "platform": platform,
        "tasks": [
            {"name": t.get("name"), "state": t.get("state"),
             "result": t.get("result"), "next": t.get("next"),
             "last": t.get("last")}
            for t in tasks
        ],
        "services": services,
        "countdown": countdown.snapshot()["next"],
        # Sadece son 24 saatteki run'lar rapora girsin — eski/chözülmüş
        # başarısızlıklar CEO'yu yanıltmasın.
        "runs": [
            {"run_id": r.get("run_id"), "status": r.get("status"),
             "output": r.get("output"), "publish": r.get("publish"),
             "errors": len(r.get("errors") or []),
             "healing": len(r.get("healing") or [])}
            for r in runs if _run_recent(r)
        ],
        "videos": [
            {"filename": v.get("filename"), "status": (v.get("upload") or {}).get("status"),
             "topic": (v.get("topic") or "")[:90]}
            for v in registry
        ],
        "errors": [{"ts": e.get("ts"), "message": str(e.get("message"))[:180]} for e in errors],
        "healer": [{"ts": e.get("ts"), "message": str(e.get("message"))[:160]} for e in healer_events],
        "guard_blocks": len(guard_blocks),
        "slot_agent": slot_optimizer.status()["recommendation"],
        "growth": analyst.growth_context(),
        "telegram": telegram.status(),
        # Proje mantığı — CEO LLM bunları bilerek yorum yapar (hayali öneri yok).
        "project_rules": _project_context(),
    }


def _project_context():
    """CEO LLM'e projeyi ve kuralları anlatan yapılandırılmış bağlam."""
    ctx = {
        "what": "viralshorts: trend sinyalinden orijinal İngilizce Shorts üreten "
                "bağımsız sistem. Üretim kendi Docker container'ında (8001) çalışır.",
        "production": {
            "owner": "sadece scheduler.py --loop yeni video üretir (4 slot/gün)",
            "slots_utc": "00:00 / 06:00 / 12:00 / 18:00 = TR 03:00 / 09:00 / 15:00 / 21:00",
            "daily_cap": 4,
            "privacy": "slot'lar PUBLIC yayınlar (kusursuz üretim + doğrulamadan geçerse); "
                       "healer/manuel üretimler PRIVATE kalır",
        },
        "truth_rules": [
            "Uydurma YOK: konu başlığında kaynakta olmayan sayı/idddia varsa verify_topic reddeder",
            "Senaryo 5 sahnelik fakt haritasıyla yazılır; cümle cümle fact_check yapılır",
            "Guard uyarısı varsa GUARD_BLOCK ile yayın iptal edilir",
            "Tekrar yükleme yok: upload_ledger içerik sha256 ile aynı videoyu engeller",
        ],
        "healer_rules": [
            "Healer ASLA yeni video üretmez — sadece resume_render veya retry_upload yapar",
            "Konu/senaryo doğrulama hatasında strateji 'stop'tur (yeni konuyu scheduler seçer)",
            "Aynı hata sınıfı en fazla 3 kez denenir (global error_signatures sayacı)",
            "Eski healing kayıtları (regenerate_script/full_restart) GEÇMİŞTİR, bugün geçerli değildir",
        ],
        "learning": [
            "Gerçek izlenme herkese açık video sayfasından okunur (view_stats.json)",
            "Günlük EMA alpha=0.3 ile hook/niche ağırlıkları güncellenir (kod hesaplar, LLM yorumlamaz)",
            "Haftalık analiz Türkçe gerekçe yazar ve next_topics önerir; "
            "scheduler bu önerileriöncelikli kullanır (yine doğrulamadan geçer)",
            "İstatistik sadece HANGİ GERÇEK KONUNUN seçileceğini belirler; "
            "uydurma/rakam ekleme amacıyla kullanılmaz",
        ],
        "time_rule": "event.ts tam tarihli, event.time yalnızca saat — 'son 1 saatte' derken ts'ye bak. "
                     "run_id ilk 8 hanesi tarih (örn 20261125 = 25 Kas). "
                     "Dünkü olay BUGÜN sanılmasın.",
    }
    try:
        from modules import countdown

        snap = countdown.snapshot()
        ctx["countdown"] = {
            "next_utc": snap["next"].get("utc"),
            "next_local": snap["next"].get("local"),
            "seconds_left": snap["next"].get("seconds_left"),
        }
    except Exception:
        pass
    return ctx


def summarize(data, question=None):
    """Yerel LLM ile Türkçe, kısa ve karar odaklı özet üretir."""
    prompt = f"""
You are the operations manager (CEO) of viralshorts — an independent original Shorts
system. You are given a STRUCTURED system state AND the project's own rules
(`project_rules`). Read BOTH before writing anything.

== YOUR ROLE ==
- Report operations in TURKISH, maximum 8 short lines.
- Be factual: use ONLY the given data + project_rules. No invented numbers.
- One concrete, project-AWARE recommendation at most.

== HOW TO READ THE DATA (project_rules is the source of truth) ==
- `project_rules.production`: ONLY scheduler starts new videos (3 slots/day).
  If "runs" is empty, say "bugün üretim yok" — do NOT contradict it with old errors.
- `project_rules.truth_rules`: no fabricated content. Validation rejections are
  CORRECT behavior, not a bug — do NOT recommend weakening validation or adding
  shocking numbers to scripts.
- `project_rules.healer_rules`: the healer never starts new productions. Old
  `regenerate_script` / `full_restart` healing entries are HISTORIC and must NOT
  be described as current capability. Current strategies: resume_render / retry_upload / stop.
- `project_rules.learning`: views drive TOPIC SELECTION only — never script claims.
  Do not recommend "approved topic pool" as an alternative to the learning system;
  it already selects verified topics from weighted seeds + weekly suggestions.
- TIME: `event.ts` is full date-time; `event.time` is hours only. run_id starts
  with YYYYMMDD. A YESTERDAY event is NOT "son 1 saatte". Trust `runs` (filtered
  to 6h) over raw event messages. If runs is empty, there were no runs today.
- TIMEZONES: slots in UTC; `countdown.local` is Turkish local (UTC+3).
  When saying "next production", use `local` (e.g. 20:00), NEVER `utc` (17:00).
- DOCKER: no Windows tasks, no router service, no local cloudflared service in
  container. `tasks: []` and missing `services.router` are NORMAL — do not report
  as missing. Judge health ONLY from services.webapp / tunnel / llm_models and countdown.
- Never suggest public upload, deleting videos, spending money, or changing .env/tokens.

== OUTPUT ==
Return ONLY strict JSON: {{"report": "..."}}

{f'User question: {question}' if question else ''}

== PROJECT RULES (JSON) ==
{json.dumps(data.get('project_rules', {}), ensure_ascii=False)[:3000]}

== SYSTEM STATE (JSON) ==
{json.dumps({k: v for k, v in data.items() if k != 'project_rules'}, ensure_ascii=False)[:4000]}
"""
    try:
        from modules import llm

        report, response = llm.ask_json(
            task="ceo", prompt=prompt, temperature=0.2,
        )
        text = str(report.get("report") or report.get("summary") or "").strip()
        return text[:1600] or "Özet üretilemedi.", response.model
    except Exception as e:
        return f"⚠️ Özet alınamadı: {str(e)[:140]}", "unavailable"


def report_text(question=None):
    data = gather()
    text, model = summarize(data, question)
    head = "👔 <b>CEO raporu</b>" if not question else "👔 <b>CEO yanıtı</b>"
    lines = [f"{head} · {data['now']} · {model}", text]
    if data["errors"]:
        lines.append("Son hatalar: " + " | ".join(
            f"{e['time']} {e['message'][:70]}" for e in data["errors"][-3:]
        ))
    return "\n".join(lines)


def send_report(message):
    chat = int(telegram.config()["chat"])
    telegram.send_text(message, chat_id=chat, keyboard=True)
    activity.emit("ceo", "info", "rapor", message[:300], telegram=False)


def safe_action(action, detail=""):
    """Allowlist dışı hiçbir eylem yapılmaz."""
    action = str(action or "").strip().lower()
    if action not in SAFE_ACTIONS:
        return f"🚫 Bu eylem yetki dışı: {action}"
    if action == "status":
        return report_text()
    if action == "repair":
        result = resilience.repair()
        return "🛠️ Onarım tamamlandı: " + (
            "sorun yok" if result.get("ok") else ", ".join(result.get("problems") or [])
        )
    if action == "analyze":
        ok = _launch("scheduler.py", ("--analyze",))
        return "📊 Analiz başlatıldı." if ok else "❌ Analiz başlatılamadı."
    if action == "retry":
        ok = _launch("scheduler.py", ("--retry-uploads",))
        return "🔁 Yükleme tekrarı başlatıldı." if ok else "❌ Başlatılamadı."
    if action == "generate":
        # YALNIZCA özel yayın. Topic LLM'den değil, kullanıcı mesajından alınır.
        topic = str(detail or "").strip()[:120]
        if not topic:
            return "⚠️ Üretim için konu gerekli. Örn: /ceo üret ahtapotların üç kalbi"
        ok = _launch("main.py", (
            "--topic", topic, "--runs", "1",
            "--upload", "--privacy", "private",
        ))
        return ("🎬 Özel üretim başlatıldı: " + topic) if ok else "❌ Başlatılamadı."
    return "⚠️ Eylem desteklenmiyor."


def check_once(force=False):
    cfg = config()
    if not cfg["enabled"]:
        return {"ok": True, "reason": "devre dışı"}
    state = _load_state()
    now = time.time()
    last = state.get("last_report") or 0

    data = gather()
    is_docker = data.get("platform") in ("docker", "linux")
    svc = data["services"]
    critical = []
    if not svc.get("webapp"):
        critical.append("webapp kapalı")
    if is_docker:
        # Docker'da router/görev yok; tünel metin, LLM model sayısı önemli.
        if svc.get("tunnel") == "kopuk":
            critical.append("tünel kapalı")
        if not svc.get("llm_models"):
            critical.append("LLM erişilemiyor")
    else:
        if str(svc.get("tunnel", {}).get("service", "")).upper() != "RUNNING":
            critical.append("tünel kapalı")
        if not svc.get("router"):
            critical.append("router kapalı")
    # Eski bir hata kodu (ör. test sırasında kalan) sürekli alarm üretmesin.
    bad_tasks = []
    for task in data["tasks"]:
        last = str(task.get("last") or "")
        if "1999" in last or not last:
            continue
        if task.get("result") in (None, "0", "267011", "267009", ""):
            continue
        try:
            ran_at = datetime.strptime(last, "%d.%m.%Y %H:%M:%S")
            if (datetime.now() - ran_at).total_seconds() > 3 * 3600:
                continue
        except ValueError:
            pass
        bad_tasks.append(task["name"])
    if bad_tasks:
        critical.append("görev hatası: " + ", ".join(bad_tasks[:3]))
    failed_runs = [r for r in data["runs"] if r.get("status") == "failed"]
    if len(failed_runs) >= 2:
        critical.append(f"{len(failed_runs)} başarısız run")

    # Aynı kritik uyarıyı 6 saatte birden fazla tekrarlama.
    seen = state.setdefault("alerts", {})
    fresh = []
    for item in critical:
        key = item.split(":")[0]
        last_alert = seen.get(key, 0)
        if now - last_alert >= cfg["interval"]:
            fresh.append(item)
            seen[key] = now
    critical = fresh

    if critical:
        repair_result = resilience.repair()
        fixed = not repair_result.get("problems")
        alert = "🚨 CEO uyarısı: " + ", ".join(critical)
        alert += "\n🛠️ Onarım: " + ("başarılı" if fixed else ", ".join(repair_result["problems"]))
        send_report(alert)
        activity.emit("ceo", "warn", "uyarı", alert[:300], telegram=True)
        state["last_report"] = now
        _save_state(state)
        return {"ok": fixed, "critical": critical}

    if force or (now - last) >= cfg["interval"]:
        send_report(report_text())
        state["last_report"] = now
        _save_state(state)
        return {"ok": True, "reported": True}

    _save_state(state)
    return {"ok": True, "reason": "henüz vakti değil"}


def loop():
    while True:
        try:
            check_once()
        except Exception:
            pass
        time.sleep(300)


# --- CLI ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="CEO operasyon ajanı")
    parser.add_argument("--report", action="store_true", help="Raporu şimdi gönder")
    parser.add_argument("--preview", action="store_true", help="Raporu yazdır, gönderme")
    parser.add_argument("--ask", help="Bir soru sor")
    parser.add_argument("--check", action="store_true", help="Tek kontrol turu")
    parser.add_argument("--loop", action="store_true", help="Sürekli çalış")
    args = parser.parse_args()

    if args.preview:
        print(report_text())
    elif args.ask:
        print(report_text(args.ask))
    elif args.report:
        print(json.dumps(check_once(force=True), ensure_ascii=False))
    elif args.loop:
        loop()
    else:
        print(json.dumps(check_once(), ensure_ascii=False))
