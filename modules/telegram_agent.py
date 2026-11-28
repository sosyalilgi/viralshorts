"""Telegram üzerinden doğal dille üretim emri veren proje ajanı.

Yerel FreeLLMAPI (task=agent) niyeti ayrıştırır; allowlist ve doğruluk
kuralları uygulanır. Ajan keyfi komut çalıştıramaz, .env okuyamaz, kullanıcı
onayı olmadan public yayın yapamaz ve uydurma içerik üretemez.
"""

import json
import os
import threading
import uuid

from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from modules import activity, quiet, run_log  # noqa: E402

STATE_FILE = os.path.join(PROJECT_ROOT, ".mp", "telegram_agent_state.json")
PYTHON = os.path.join(PROJECT_ROOT, "venv", "Scripts", "python.exe")
MAIN = os.path.join(PROJECT_ROOT, "main.py")

ACTIONS = ("generate", "status", "retry", "publish_existing", "analyze", "help", "refuse")
PRIVACIES = ("private", "unlisted", "public")

SYSTEM_PROMPT = """
You are the command parser of AutoShorts AI, a local YouTube Shorts automation.

Pipeline you control: verified topic → fact-checked 6-scene script (fusion + judge, 30-35 sn)
→ edge-tts voice → Coverr vertical stock → FFmpeg montage → truth guard →
Firefox upload to YouTube Studio.

Allowed actions ONLY: generate, status, retry, publish_existing, analyze, help, refuse.
Rules:
- Default: privacy=private, runs=1, upload=true.
- NEVER invent facts, fake dates or fictional events. If the user asks for a made-up
  story, return action=refuse with a Turkish reason and offer a verified alternative.
- Never read or reveal .env, tokens, passwords, API keys.
- Never run shell commands or arbitrary code.
- Public upload requires explicit user confirmation outside this parser.
- Turkish or English user input is fine.

Return ONLY strict JSON:
{"action":"...", "topic":"...", "privacy":"private|unlisted|public",
 "runs":1, "upload":true, "reason_tr":"..."}
Unused fields may be empty.
"""


def _load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"last_run": None, "pending": {}, "mode": {}}


def _save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        temp = STATE_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(temp, STATE_FILE)
    except OSError:
        pass


def parse_intent(text):
    """Doğal dili güvenli, doğrulanmış bir niyet nesnesine çevirir."""
    try:
        from modules import llm

        report, response = llm.ask_json(
            task="agent",
            prompt=SYSTEM_PROMPT + "\nUser message: " + str(text)[:800],
            temperature=0.1,
        )
    except Exception as e:
        return {
            "action": "refuse",
            "reason_tr": f"Yerel LLM kullanılamadı: {str(e)[:120]}",
            "model": "unavailable",
        }

    action = str(report.get("action") or "").strip().lower()
    if action not in ACTIONS:
        action = "refuse"
    privacy = str(report.get("privacy") or "private").strip().lower()
    if privacy not in PRIVACIES:
        privacy = "private"
    try:
        runs = int(report.get("runs") or 1)
    except (TypeError, ValueError):
        runs = 1
    max_runs = int(os.getenv("AGENT_MAX_RUNS") or "3")
    runs = max(1, min(max_runs, runs))

    intent = {
        "action": action,
        "topic": str(report.get("topic") or "").strip()[:200],
        "privacy": privacy,
        "runs": runs,
        "upload": bool(report.get("upload", True)),
        "reason_tr": str(report.get("reason_tr") or "")[:260],
        "model": response.model,
    }
    activity.emit("agent", "info", "niyet",
                  f"Telegram ajanı: {action} · {intent['topic'][:80]} · {privacy}",
                  telegram=False)
    return intent


def command_for(intent):
    """Niyetten güvenli CLI komutu üretir (keyfi komut yok)."""
    action = intent.get("action")
    if action != "generate":
        return None
    args = [PYTHON, MAIN, "--runs", str(intent.get("runs", 1))]
    if intent.get("topic"):
        args += ["--topic", intent["topic"]]
    if intent.get("upload", True):
        args += ["--upload", "--privacy", intent.get("privacy", "private")]
    return args


def start_generation(intent, chat_id, on_done=None):
    """Üretimi arka planda başlatır; bitince geri çağrı yapar."""
    args = command_for(intent)
    if not args:
        return False

    activity.emit("agent", "info", "başlatma",
                  f"Telegram'dan üretim başlatıldı: {intent.get('topic', 'AI seçer')}",
                  telegram=False)

    def worker():
        before = {r.get("run_id") for r in run_log.latest(limit=10)}
        result = quiet.run(args, cwd=PROJECT_ROOT, capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=1800)
        after = run_log.latest(limit=10)
        new_run = next((r for r in after if r.get("run_id") not in before), None)
        state = _load_state()
        state["last_run"] = new_run.get("run_id") if new_run else None
        _save_state(state)
        tail = (result.stdout or result.stderr or "")[-500:]
        if on_done:
            on_done({
                "ok": result.returncode == 0,
                "run_id": new_run.get("run_id") if new_run else None,
                "tail": tail,
            })

    threading.Thread(target=worker, daemon=True, name="telegram-agent-run").start()
    return True


def status_text(run_id=None):
    runs = run_log.latest(limit=5)
    if not runs:
        return "🤖 Henüz run kaydı yok."
    selected = next((r for r in runs if r.get("run_id") == run_id), runs[0])
    stages = selected.get("stages") or {}
    lines = [
        f"🤖 <b>Run {selected['run_id']}</b> · {selected.get('status', '?')}",
        "Aşamalar: " + (" → ".join(
            f"{name}:{info.get('status', '?')}" for name, info in stages.items()
        ) or "yok"),
    ]
    if selected.get("output"):
        lines.append(f"Çıktı: {selected['output']}")
    if selected.get("publish"):
        lines.append(f"Yayın: {selected['publish']}")
    if selected.get("errors"):
        lines.append("Hata: " + str(selected["errors"][-1].get("message", ""))[:160])
    if selected.get("healing"):
        lines.append("İyileştirme: " + ", ".join(
            h.get("strategy", "?") for h in selected["healing"]
        ))
    return "\n".join(lines)


def help_text():
    return (
        "🤖 <b>Agent modu</b>\n"
        "Doğal dille emir verebilirsin:\n"
        "• “video üret, konu: köpekbalıkları, özel yayınla”\n"
        "• “son üretimin durumunu göster”\n\n"
        "Kurallar: gerçek ve belgelenmiş konular, uydurma yok; "
        "varsayılan özel yayın; herkese açık yayın için onay gerekir. "
        "Kod, .env veya token erişimi yok."
    )


def create_pending(intent):
    token = uuid.uuid4().hex[:8]
    state = _load_state()
    state.setdefault("pending", {})[token] = intent
    _save_state(state)
    return token


def consume_pending(token):
    state = _load_state()
    intent = state.get("pending", {}).pop(token, None)
    _save_state(state)
    return intent
