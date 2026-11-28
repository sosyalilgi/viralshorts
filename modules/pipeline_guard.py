"""Üretim hatalarını iyileştiren yerel AI ajanı.

Başarısız run'ları tarar, cooldown bekler, FreeLLMAPI'ye (task=optimizer)
hangi kurtarma stratejisinin uygulanacağını sorar ve deterministik korumalarla
uygular. LLM keyfi kod çalıştıramaz; sadece allowlist'ten strateji seçer.

Kurallar:
- TEK kilit: aynı anda birden fazla iyileştirme yapılmaz.
- Maksimum deneme sayısı aşılınca insan uyarısı gönderilir, durulur.
- Daha önce yayınlanmış video tekrar yüklenmez (duplicate publish yok).
- İyileştirme denemeleri varsayılan olarak PRIVATE kalır; ajan public yayın yapmaz.
"""

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
from dotenv import load_dotenv as _load_dotenv

_load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from modules import activity, quiet, run_log

LOCK_FILE = os.path.join(PROJECT_ROOT, ".mp", "pipeline_guard.lock")
STATE_FILE = os.path.join(PROJECT_ROOT, ".mp", "pipeline_guard_state.json")
# Healer YENİ video üretmez — sadece mevcut run'ı kurtarır.
# Yeni üretim scheduler'ın işidir (günlük kota orada yönetilir).
# Bu yüzden regenerate_script / retry_assets / full_restart allowlist'te YOK.
ALLOWED = ("resume_render", "retry_upload", "stop")
PYTHON = os.path.join(PROJECT_ROOT, "venv", "Scripts", "python.exe")
if os.name != "nt":
    PYTHON = sys.executable

# Eski run'lar (ör. Windows'tan taşınan kayıtlar) için iyileştirme yapma.
MAX_RUN_AGE_HOURS = 24


def _load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def config():
    def flag(name, default):
        raw = (os.getenv(name) or "").strip().lower()
        return default if not raw else raw in ("1", "true", "yes", "on")

    def number(name, default, cast=int):
        try:
            return cast((os.getenv(name) or "").strip())
        except (TypeError, ValueError):
            return default

    return {
        "enabled": flag("PIPELINE_HEALER_ENABLED", True),
        "cooldown": max(30, number("HEALER_COOLDOWN_SECONDS", 120)),
        "max_attempts": max(1, number("HEALER_MAX_ATTEMPTS", 3)),
        "interval": max(20, number("HEALER_INTERVAL_SECONDS", 60)),
        "privacy": (os.getenv("HEALER_PRIVACY") or "private").strip().lower(),
        "upload": flag("HEALER_UPLOAD", True),
    }


def _emit(level, stage, message, telegram=None):
    kwargs = {} if telegram is None else {"telegram": telegram}
    return activity.emit("healer", level, stage, message, **kwargs)


def _age_seconds(timestamp):
    try:
        when = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.astimezone()
        return max(0, (datetime.now().astimezone() - when).total_seconds())
    except Exception:
        return 10 ** 9


def _is_topic_failure(record):
    """Run konu doğrulama aşamasında mı başarısız oldu?"""
    stages = record.get("stages") or {}
    topic_stage = stages.get("konu")
    if isinstance(topic_stage, dict) and topic_stage.get("status") in ("failed", "warn", "error"):
        return True
    for err in (record.get("errors") or []):
        message = str(err.get("message") or "")
        if "Konu doğrulanamadı" in message or "Konu 3 denemede doğrulanamadı" in message:
            return True
    return False


def _decide(record, cfg):
    """LLM kararını alır; geçersizse deterministik fallback uygular."""
    stages = record.get("stages") or {}
    prompt = f"""
You are a recovery agent for a local YouTube Shorts automation.
A production run FAILED. Choose ONE recovery strategy from this exact list:
{', '.join(ALLOWED)}

Run record (JSON):
{json.dumps(record, ensure_ascii=False)[:3000]}

Rules:
- The healer must NEVER start a NEW video production. The scheduler owns new
  productions and the daily quota. Only choose from the list above.
- If audio and visuals are cached and the failure is in render/montage/publish,
  choose resume_render (continues the EXISTING run with cached assets).
- If only YouTube upload failed, choose retry_upload.
- CRITICAL: If the failure is TOPIC VALIDATION (konu doğrulanamadı / uydurma /
  kaynakta yok) or SCRIPT fact-check (senaryo doğrulanamadı), there is NO safe
  repair — reply with strategy "stop". A human/scheduler will pick a new topic.
- Never choose a strategy not in the list. Do not write code.
Return ONLY strict JSON: {{"strategy": "...", "reason_tr": "..."}}
"""
    try:
        from modules import llm

        report, response = llm.ask_json(task="optimizer", prompt=prompt, temperature=0.1)
        strategy = str(report.get("strategy") or "").strip()
        if strategy in ALLOWED:
            # Konu/senaryo doğrulama hatasında healer üretim yapmamalı — stop zorunlu.
            if _is_topic_failure(record) and strategy != "stop":
                strategy = "stop"
            return {
                "strategy": strategy,
                "reason": str(report.get("reason_tr") or "")[:220],
                "model": response.model,
            }
    except Exception as e:
        reason = f"LLM kullanılamadı: {str(e)[:90]}"
    else:
        reason = "LLM geçersiz strateji döndürdü"

    # Deterministik güvenli fallback — asla yeni üretim başlatma.
    if _is_topic_failure(record) or (
        "senaryo" in stages and stages["senaryo"].get("status") in ("failed", "warn", "error")
    ):
        # Uydurma konu / doğrulanamayan senaryo → kurtarılamaz, scheduler devralsın.
        strategy = "stop"
    elif "yayın" in stages and stages["yayın"].get("status") == "warn":
        strategy = "retry_upload"
    elif "görseller" in stages and stages["görseller"].get("status") == "ok":
        strategy = "resume_render"
    else:
        strategy = "stop"
    return {"strategy": strategy, "reason": reason, "model": "deterministic"}


def _already_published(record):
    from modules import intelligence

    output = record.get("output") or ""
    if not output:
        return False
    for entry in intelligence.load_registry():
        if entry.get("filename") == output and (entry.get("upload") or {}).get("url"):
            return True
    return False


def _command_for(strategy, record, cfg):
    """Sadece mevcut run'ı kurtaran komutlar üretir — YENİ üretim yok."""
    run_id = record.get("run_id", "")
    output = record.get("output") or ""

    if strategy == "resume_render":
        args = [PYTHON, os.path.join(PROJECT_ROOT, "main.py"), "--resume", run_id]
        if cfg["upload"]:
            args += ["--upload", "--privacy", cfg["privacy"]]
        return args

    if strategy == "retry_upload" and output and not _already_published(record):
        args = [PYTHON, os.path.join(PROJECT_ROOT, "main.py"),
                "--upload-existing", output,
                "--privacy", cfg["privacy"], "--upload-method", "browser"]
        return args

    # stop / bilinmeyen / kurtarılamaz → komut yok, sadece uyarı.
    return None


def _clean_tail(text):
    """Alakasız bilgi satırlarını süz — CEO/Telegram raporunu bozmasın."""
    skip = ("PEXELS_API_KEY not configured", "COVERR_API_KEY", "PIXABAY_API_KEY")
    lines = [line for line in str(text or "").splitlines()
             if not any(s in line for s in skip)]
    return "\n".join(lines)[-400:]


def _execute(args):
    try:
        result = quiet.run(args, cwd=PROJECT_ROOT, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=1200)
        return {
            "ok": result.returncode == 0,
            "code": result.returncode,
            "tail": _clean_tail(result.stdout or result.stderr or ""),
        }
    except Exception as e:
        return {"ok": False, "code": -1, "tail": str(e)[:200]}


def check_once():
    cfg = config()
    if not cfg["enabled"]:
        return {"ok": True, "reason": "devre dışı"}

    # Günlük kota doluysa healer YENİ video üretmemeli — scheduler zaten durdurdu.
    try:
        from modules import countdown

        snap = countdown.snapshot()
        state_path = os.path.join(PROJECT_ROOT, ".mp", "scheduler_state.json")
        if os.path.exists(state_path):
            with open(state_path, "r", encoding="utf-8") as f:
                s = json.load(f)
            from datetime import datetime, timezone

            if s.get("day") == datetime.now(timezone.utc).date().isoformat():
                cap = max(1, int((os.getenv("SCHEDULE_MAX_PER_DAY") or "3").strip() or 3))
                if int(s.get("published", 0)) >= cap:
                    return {"ok": True, "reason": "günlük kota dolu — healer bekliyor"}
    except Exception:
        pass

    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(LOCK_FILE) < 600:
                return {"ok": True, "reason": "başka ajan çalışıyor"}
            os.remove(LOCK_FILE)
        except OSError:
            return {"ok": True, "reason": "kilit okunamadı"}
    except OSError:
        return {"ok": True, "reason": "kilit oluşturulamadı"}

    state = _load_state()
    warned = state.setdefault("warned_runs", {})
    signatures = state.setdefault("error_signatures", {})

    def _signature(rec):
        """Aynı hata sınıfını run kimliğinden bağımsız tanımla."""
        errs = rec.get("errors") or []
        msg = str(errs[-1].get("message") or "") if errs else ""
        # Sayı/id/uid'leri süz — aynı hata her run'da farklı görünmesin.
        import re

        msg = re.sub(r"\d{6,}", "#", msg)
        return msg[:100]

    try:
        for record in run_log.find_failed(limit=6):
            # Windows'tan taşınan / çok eski başarısız run'ları iyileştirmeye çalışma.
            if _age_seconds(record.get("started_at")) > MAX_RUN_AGE_HOURS * 3600:
                continue

            run_id = record.get("run_id", "")
            attempts = len(record.get("healing") or [])
            sig = _signature(record)
            sig_attempts = int(signatures.get(sig, 0))
            # Run bazlı VE global hata sınıfı bazlı sınır — aynı uydurma konu
            # farklı run_id'lerle sonsuz kez yeniden denenmesin.
            if attempts >= cfg["max_attempts"] or sig_attempts >= cfg["max_attempts"]:
                # Aynı run için uyarıyı TEK kez gönder — her 60 sn'de spam yapma.
                warn_key = f"{sig[:40]}:{run_id}"
                if warn_key not in warned:
                    warned[warn_key] = time.time()
                    _save_state(state)
                    _emit("error", "durdu",
                          f"Aynı hata ({sig[:70]}) {sig_attempts or attempts} kez "
                          "iyileştirilemedi; insan müdahalesi gerekiyor.", telegram=True)
                continue

            last_error = (record.get("errors") or [{}])[-1].get("at")
            if _age_seconds(last_error) < cfg["cooldown"]:
                continue

            decision = _decide(record, cfg)
            command = _command_for(decision["strategy"], record, cfg)
            if not command:
                # stop / kurtarılamaz — üretim yapma, sadece bir kez uyar.
                reason = decision["strategy"]
                warn_key = f"stop:{sig}"
                if warn_key not in warned:
                    warned[warn_key] = time.time()
                    _save_state(state)
                    _emit("warn", "durdu",
                          f"Run {record['run_id']} kurtarılamadı ({reason}): "
                          f"{decision['reason'][:90]} — yeni konu scheduler'a bırakıldı.",
                          telegram=True)
                continue

            _emit("warn", "karar",
                  f"Run {record['run_id']} → {decision['strategy']} "
                  f"({decision['model']}): {decision['reason']}", telegram=True)
            result = _execute(command)
            run_log.heal(record["run_id"], decision["strategy"],
                         "ok" if result["ok"] else "failed",
                         detail=result["tail"][:200])
            # Global hata sınıfı sayacını güncelle (run kimliğinden bağımsız).
            if result["ok"]:
                signatures.pop(sig, None)
            else:
                signatures[sig] = sig_attempts + 1
            _save_state(state)
            _emit("success" if result["ok"] else "error", "sonuç",
                  f"{record['run_id']} / {decision['strategy']}: "
                  f"{'başarılı' if result['ok'] else 'başarısız'} · {result['tail'][:160]}",
                  telegram=True)
        return {"ok": True}
    finally:
        try:
            os.remove(LOCK_FILE)
        except OSError:
            pass


def loop():
    while True:
        try:
            check_once()
        except Exception:
            pass
        time.sleep(config()["interval"])


# --- CLI ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Üretim hata iyileştirme ajanı")
    parser.add_argument("--check", action="store_true", help="Tek kontrol turu")
    parser.add_argument("--loop", action="store_true", help="Sürekli çalış")
    args = parser.parse_args()

    if args.loop:
        loop()
    else:
        print(json.dumps(check_once(), indent=2, ensure_ascii=False))
