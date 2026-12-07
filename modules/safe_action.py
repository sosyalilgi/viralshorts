"""Telegram -> güvenli eylem katmanı.

LLM (doğal dil ajanı) SADECE buradaki action adlarını ÜRETEBİLİR; doğrudan
komut çalıştıramaz. Tehlikeli eylemler iki adımlı onay gerektirir.
Yalnızca TELEGRAM_ALLOWED_CHAT_IDS içindeki chat'ler işlem yapabilir.
"""

import html
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MP = os.path.join(PROJECT_ROOT, ".mp")
SLOT_OVERRIDE = os.path.join(MP, "slot_override.json")
AUTO_FLAG = os.path.join(MP, "auto_enabled.json")
PRIVACY_OVERRIDE = os.path.join(MP, "privacy_override.json")
RUN_LOCK = os.path.join(MP, "manual_run.lock")

# action -> (tehlike, açıklama)
ACTIONS = {
    "status": (False, "sistem durumu"),
    "slots": (False, "slot listesi"),
    "trend": (False, "bugünün trend sinyalleri"),
    "videos": (False, "YouTube videoları ve durumları"),
    "analyze": (False, "büyüme analizi"),
    "geo": (False, "kanal coğrafyası"),
    "logs": (False, "son olaylar"),
    "errors": (False, "son hatalar"),
    "slots": (False, "slot listesi"),
    "retry": (False, "bekleyen yüklemeyi tekrar dene"),
    "run": (False, "1 video üret"),
    "auto": (True, "otomatik üretimi aç/kapat"),
    "privacy": (True, "yayın gizliliğini değiştir"),
    "slot_set": (True, "slot saatini değiştir"),
    "slot_add": (True, "yeni slot ekle"),
    "slot_remove": (True, "slot kaldır"),
    "slots_bulk": (True, "tüm slot saatlerini değiştir"),
}

_pending = {}


def allowed_chats():
    raw = (os.getenv("TELEGRAM_ALLOWED_CHAT_IDS") or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    return {str(x).strip() for x in raw.split(",") if x.strip()}


def is_allowed(chat_id):
    # Fail-closed: liste boşsa HİÇ kimse yetkili değil. Eski davranış (boş liste =
    # herkes yetkili) yanlışlıkla `.env` okunmadığında botu herkese açıyordu.
    allowed = allowed_chats()
    return bool(allowed) and str(chat_id) in allowed


def _write(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(temp, path)
    except OSError:
        pass


def _read(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def _slots():
    try:
        import scheduler

        return [t for t, _runs in scheduler.slots()]
    except Exception:
        return [t.strip() for t in (os.getenv("SCHEDULE_TIMES") or "").split(",") if t.strip()]


def _validate(params):
    """Parametreleri doğrula — LLM çıktısı asla doğrudan kullanılmaz."""
    action = params.get("action")
    value = params.get("value", "")
    result = {"ok": True, "error": ""}

    if action == "slot_set":
        index = int(params.get("index", -1))
        times = _slots()
        if not (0 <= index < len(times)) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(value)):
            return {"ok": False, "error": "Slot index veya saat geçersiz (HH:MM)."}
        new = list(times)
        new[index] = str(value)
        def minutes(t):
            h, m = (int(x) for x in t.split(":"))
            return h * 60 + m
        for i, other in enumerate(new):
            if i == index:
                continue
            diff = abs(minutes(new[index]) - minutes(other))
            diff = min(diff, 1440 - diff)
            if diff < 120:
                return {"ok": False, "error": f"Slot {i} ile aralık {diff} dk — en az 120 dk gerekli."}
        result["new_times"] = new
    elif action == "slot_add":
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(value)):
            return {"ok": False, "error": "Saat HH:MM formatında olmalı."}
        if len(_slots()) >= 4:
            return {"ok": False, "error": "En fazla 4 slot var."}
        result["new_times"] = _slots() + [str(value)]
    elif action == "slot_remove":
        index = int(params.get("index", -1))
        times = _slots()
        if not (0 <= index < len(times)) or len(times) <= 1:
            return {"ok": False, "error": "Geçersiz slot index."}
        new = list(times)
        removed = new.pop(index)
        result["new_times"] = new
        result["removed"] = removed
    elif action == "slots_bulk":
        times = [str(t).strip() for t in (params.get("times") or [])]
        if not (2 <= len(times) <= 4) or not all(
                re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) for t in times):
            return {"ok": False, "error": "2-4 arası HH:MM saati gerekli."}
        def minutes(t):
            h, m = (int(x) for x in t.split(":"))
            return h * 60 + m
        ordered = sorted(times, key=minutes)
        for i in range(len(ordered)):
            diff = abs(minutes(ordered[(i + 1) % len(ordered)]) - minutes(ordered[i]))
            diff = min(diff, 1440 - diff)
            if diff < 120:
                return {"ok": False, "error": "Slotlar arası en az 120 dk olmalı."}
        result["new_times"] = ordered
    elif action == "privacy":
        if str(value) not in ("private", "unlisted", "public"):
            return {"ok": False, "error": "privacy | unlisted | public değerlerinden biri olmalı."}
    elif action == "auto":
        if str(value).lower() not in ("on", "off", "true", "false", "acik", "kapali"):
            return {"ok": False, "error": "on / off veya açık / kapalı yaz."}
    elif action == "run":
        mode = str(params.get("privacy") or _read(PRIVACY_OVERRIDE, {}).get("privacy")
                   or os.getenv("SCHEDULE_PRIVACY") or "private")
        if mode not in ("private", "unlisted", "public"):
            mode = "private"
        result["privacy"] = mode
    return result


def preview(action, params):
    validated = _validate(params)
    if not validated["ok"]:
        return {"ok": False, "message": validated["error"]}
    danger, label = ACTIONS.get(action, (False, action))
    lines = [f"🛡️ <b>{label}</b>"]
    if action in ("slot_set", "slot_add", "slot_remove", "slots_bulk"):
        lines.append(f"Saatler: {' / '.join(validated['new_times'])}")
    elif action == "privacy":
        lines.append(f"Yeni gizlilik: <code>{params.get('value')}</code>")
    elif action == "auto":
        lines.append(f"Otomatik üretim: <b>{str(params.get('value')).upper()}</b>")
    elif action == "run":
        lines.append(f"Konu: {str(params.get('topic') or 'trend radarı seçecek')[:90]}")
        lines.append(f"Gizlilik: <code>{validated.get('privacy')}</code>")
    if danger:
        lines.append("\nOnaylıyor musun?  [✅ ONAY] [❌ İPTAL]")
    return {"ok": True, "danger": danger, "message": "\n".join(lines)}


def request(action, params, chat_id):
    """Komut talebini işler. Tehlikiyse confirm token döndürür."""
    if not is_allowed(chat_id):
        return {"ok": False, "message": "⛔ Bu sohbet yetkili değil."}
    if action not in ACTIONS:
        return {"ok": False, "message": f"Bilinmeyen eylem: {action}"}
    params = dict(params or {})
    params["action"] = action
    p = preview(action, params)
    if not p["ok"]:
        return p
    if not p["danger"]:
        return execute(action, params)

    token = uuid.uuid4().hex[:8]
    _pending[token] = {"chat": str(chat_id), "action": action,
                       "params": params, "expires": time.time() + 120}
    return {"ok": True, "needs_confirmation": True, "token": token,
            "message": p["message"]}


def confirm(token, chat_id):
    item = _pending.pop(token, None)
    if not item:
        return {"ok": False, "message": "Onay süresi doldu veya bulunamadı."}
    if item["chat"] != str(chat_id) or item["expires"] < time.time():
        return {"ok": False, "message": "Yetkisiz veya süresi geçmiş onay."}
    return execute(item["action"], item["params"])


def execute(action, params):
    params = dict(params or {})
    params["action"] = action
    validated = _validate(params)
    if not validated["ok"]:
        return {"ok": False, "message": validated["error"]}
    try:
        if action == "status":
            import scheduler
            state = scheduler.normalize_state(
                scheduler.load_state(), datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            slots = scheduler.slots()
            remaining = max(0, scheduler.max_per_day() - int(state.get("published", 0)))
            lines = ["📊 <b>Viral Curiosity durumu</b>"]
            lines.append(f"Otomatik: <b>{'AÇIK' if scheduler.auto_enabled() else 'KAPALI'}</b> · "
                         f"Gizlilik: <code>{scheduler.privacy_mode()}</code>")
            lines.append("Slotlar: " + " / ".join(f"{i}={t}" for i, (t, _r) in enumerate(slots)))
            lines.append(f"Bugün üretilen: {state.get('published', 0)} · kalan: {remaining}")
            lines.append("Son: " + (state.get("slots") or {}).__str__()[:180])
            return {"ok": True, "message": "\n".join(lines)}

        if action == "slots":
            import scheduler
            from zoneinfo import ZoneInfo

            lines = ["⏰ <b>Slotlar</b>"]
            for index, (value, runs) in enumerate(scheduler.slots()):
                hour, minute = (int(x) for x in value.split(":"))
                utc_time = datetime.now(timezone.utc).replace(
                    hour=hour, minute=minute, second=0, microsecond=0)
                local_time = utc_time.astimezone(ZoneInfo("Europe/Istanbul"))
                lines.append(f"  {index}: {value} UTC → {local_time.strftime('%H:%M')} TR · x{runs}")
            return {"ok": True, "message": "\n".join(lines)}

        if action in ("slot_set", "slot_add", "slot_remove", "slots_bulk"):
            times = validated["new_times"]
            runs = [1] * len(times)
            _write(SLOT_OVERRIDE, {"times": times, "runs": runs,
                                   "set_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
            return {"ok": True, "message": "✅ Slotlar güncellendi: " + " / ".join(times)}

        if action == "auto":
            enabled = str(params.get("value")).lower() in ("on", "true", "acik", "açık")
            _write(AUTO_FLAG, {"enabled": enabled})
            return {"ok": True, "message": "✅ Otomatik üretim " + ("açıldı" if enabled else "kapatıldı")}

        if action == "privacy":
            _write(PRIVACY_OVERRIDE, {"privacy": str(params.get("value"))})
            return {"ok": True, "message": "✅ Gizlilik: " + str(params.get("value"))}

        if action == "run":
            if os.path.exists(RUN_LOCK):
                return {"ok": False, "message": "⏳ Zaten bir manuel üretim çalışıyor."}
            with open(RUN_LOCK, "w", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            topic = str(params.get("topic") or "").strip()
            command = [sys.executable, os.path.join(PROJECT_ROOT, "main.py"),
                       "--runs", "1", "--privacy", validated.get("privacy", "private"), "--upload"]
            if topic:
                command.extend(["--topic", topic[:200]])
            inner = " ".join(shlex.quote(part) for part in command)
            command = ["sh", "-c", inner + "; rm -f " + shlex.quote(RUN_LOCK)]
            log_path = os.path.join(MP, "manual_run.log")
            handle = open(log_path, "a", encoding="utf-8")
            subprocess.Popen(command, cwd=PROJECT_ROOT, stdout=handle,
                             stderr=subprocess.STDOUT, start_new_session=True)
            return {"ok": True, "message": (f"🎬 Üretim başlatıldı · gizlilik "
                                            f"<code>{validated.get('privacy')}</code> · log: {log_path}")}

        if action == "trend":
            from modules import trend_discovery

            return {"ok": True, "message": trend_discovery.report_text()}

        if action == "videos":
            from modules import intelligence

            rows = intelligence.load_registry()[:8]
            lines = ["🎬 <b>YouTube videoları</b>"]
            if not rows:
                lines.append("  Henüz kayıtlı video yok.")
            for row in rows:
                upload = row.get("upload") or {}
                topic = html.escape(str(row.get("topic") or "")[:48])
                lines.append(
                    f"  {str(row.get('created_at') or '')[:16]} · "
                    f"<code>{html.escape(str(upload.get('privacy') or '?'))}</code> · "
                    f"{html.escape(str(upload.get('status') or '?'))} · {topic}"
                )
                url = str(upload.get("url") or "")
                if url and url.startswith("https://"):
                    lines.append(f"    {html.escape(url)}")
            return {"ok": True, "message": "\n".join(lines)}

        if action in ("analyze", "geo"):
            from modules import analyst, studio_analytics

            return {"ok": True, "message": (analyst.growth_report_text()
                                            if action == "analyze"
                                            else studio_analytics.report_text())}

        if action in ("logs", "errors"):
            path = os.path.join(PROJECT_ROOT, "intelligence", "activity_feed.jsonl")
            rows = []
            if os.path.exists(path):
                for line in open(path, encoding="utf-8"):
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if action == "errors" and str(row.get("level", "")).lower() not in ("error", "warn"):
                        continue
                    rows.append(row)
            lines = [("🚨 " if action == "errors" else "📜 ") + f"<b>{'Hatalar' if action == 'errors' else 'Son olaylar'}</b>"]
            for row in rows[-12:]:
                text = str(row.get("message", ""))
                infra = ("Doğrulama hatası" in text or "All 4 models failed" in text
                         or "LLM erişilemiyor" in text)
                lines.append(f"  {row.get('ts','')} · {row.get('source','')} · "
                             f"{text[:400] if infra else text[:110]}")
            return {"ok": True, "message": "\n".join(lines)}

        if action == "retry":
            from modules import retry_manager

            result = retry_manager.run_retries(verify_first=False)
            return {"ok": True, "message": f"🔁 Retry: {result.get('retried')} deneme, "
                                           f"{result.get('succeeded')} başarılı"}
    except Exception as exc:
        return {"ok": False, "message": f"⚠️ Eylem hatası: {str(exc)[:160]}"}
    return {"ok": False, "message": "Eylem uygulanamadı."}
