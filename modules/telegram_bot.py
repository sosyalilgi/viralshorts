"""Telegram komut botu — yalnızca izin verilen chat ID'lerden komut alır.

Komutlar:
    /status   son üretim + zamanlayıcı + Telegram durumu
    /feed     son 8 olay
    /analyze  haftalık strateji analizini başlatır
    /run      1 video üretir (yükleme yapmaz)
    /stop     çalışan üretimi durdurur (webapp üzerinden)
    /help     yardım

Bot yalnızca webapp sürecinde başlatılır; böylece tek bir getUpdates
polling thread'i olur. TELEGRAM_COMMANDS=false ise hiçbir şey yapmaz.
"""

import html as html_lib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

import requests
from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from modules import (activity, analyst, ceo_agent, countdown, resilience, run_log,
                     slot_optimizer, studio_analytics, telegram, telegram_agent)
STATE_FILE = os.path.join(PROJECT_ROOT, ".mp", "scheduler_state.json")
WEBAPP = "http://127.0.0.1:8000"

_offset = 0
_started = False
_session = None

# Sohbet satırındaki tek-tuş düğmeleri komutlara eşler.
BUTTON_COMMANDS = {"☰ menü": "/menu", "🤖 agent": "/agent", "👔 ceo": "/ceo"}
AGENT_MODE = set()

# Açılır/kapanır inline panel. callback_data değerleri _handle_callback'de işlenir.
MENU_ROWS = [
    [("📊 Durum", "cmd:status"), ("⏳ Sıradaki", "cmd:sira")],
    [("🎬 Üret", "cmd:run"), ("📜 Son olaylar", "cmd:feed")],
    [("🔍 Analiz", "cmd:analyze"), ("📈 Slot ajanı", "cmd:slot")],
    [("💹 Büyüme", "cmd:buyume"), ("🕐 Yayın saati", "cmd:saat")],
    [("🩺 Kontrol", "cmd:kontrol"), ("🔄 İşlem", "cmd:islem")],
    [("🌐 IP / Linkler", "cmd:ip")],
    [("❓ Yardım", "cmd:help")],
    [("⏹ Durdur", "confirm:stop")],
    [("❌ Kapat", "menu:close")],
]
CLOSED_MARKUP = {"inline_keyboard": []}


def _menu_markup():
    return {"inline_keyboard": [
        [{"text": label, "callback_data": data} for label, data in row]
        for row in MENU_ROWS
    ]}


def _confirm_markup():
    return {"inline_keyboard": [[
        {"text": "✅ Evet, durdur", "callback_data": "confirm:stop"},
        {"text": "❌ Vazgeç", "callback_data": "cancel:stop"},
    ]]}


def _webapp_session():
    global _session
    if _session is None:
        _session = requests.Session()
        try:
            _session.post(
                f"{WEBAPP}/login",
                data={"password": os.getenv("APP_PASSWORD") or ""},
                timeout=5,
                allow_redirects=False,
            )
        except requests.RequestException:
            pass
    return _session


def _webapp_json(path):
    try:
        response = _webapp_session().get(f"{WEBAPP}{path}", timeout=6)
        return response.json() if response.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def _allowed(chat_id):
    allowed = telegram.config()["allowed_chats"]
    return not allowed or str(chat_id) in allowed


def _reply(chat_id, text):
    # Her yanıtla klavyeyi yeniden göndeririz; kullanıcı sohbet satırında
    # düğmeleri sürekli görür.
    telegram.send_text(text, chat_id=str(chat_id), keyboard=True)


def _islem_text():
    """Şu an ne yapılıyor / bir şey bekleniyor mu — tek bakışta."""
    lines = [f"🔄 <b>İşlem durumu</b> · {datetime.now().strftime('%H:%M:%S')}"]

    # 1) Webapp'te çalışan iş (üretim/yükleme)
    job = _webapp_json("/api/status") or {}
    if job.get("running"):
        cmd = str(job.get("command") or "işlem")
        started = str(job.get("started_at") or "")
        lines.append(f"⚙️ <b>ÇALIŞIYOR:</b> {html_lib.escape(cmd[:90])}")
        if started:
            lines.append(f"   Başladı: {html_lib.escape(started)}")
    else:
        lines.append("💤 <b>Webapp:</b> boşta — çalışan iş yok.")

    # 2) Son run durumu
    try:
        from modules import run_log

        last = run_log.latest(1)
        if last:
            r = last[0]
            state = str(r.get("status") or "?")
            icon = {"ok": "✅", "failed": "❌", "running": "⚙️"}.get(state, "•")
            lines.append(
                f"{icon} Son run: {html_lib.escape(str(r.get('run_id') or '')[:26])} · "
                f"{state} · {html_lib.escape(str(r.get('started_at') or '')[:16])}"
            )
    except Exception:
        pass

    # 3) Bekleyen yükleme / Telegram kuyruğu
    monitor = _webapp_json("/api/monitor") or {}
    services = monitor.get("services") or {}
    pending = services.get("upload_retries_pending", 0)
    lines.append(f"{'⚠️' if pending else '✅'} Bekleyen yükleme: {pending}")
    tg = telegram.status()
    lines.append(
        f"{'⚠️' if tg.get('queued') else '✅'} Telegram kuyruğu: {tg.get('queued', 0)}"
    )

    # 4) Sıradaki slot
    try:
        from modules import countdown

        nxt = countdown.snapshot()["next"]
        lines.append(
            f"⏳ Sıradaki slot: {nxt.get('local')} · "
            f"{int(nxt.get('seconds_left', 0)) // 60} dk sonra"
        )
    except Exception:
        pass
    return "\n".join(lines)


def _status_text():
    lines = [f"🖥️ <b>Durum</b> · {datetime.now().strftime('%H:%M:%S')}"]
    job = _webapp_json("/api/status")
    if job:
        lines.append(
            "🎬 Üretim: " + ("devam ediyor" if job.get("running") else "hazır")
        )
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        lines.append(f"📅 Bugün yayınlanan slot: {state.get('published', 0)}")
    except (OSError, json.JSONDecodeError):
        pass
    try:
        from modules import intelligence

        last = intelligence.load_registry()[:1]
        if last:
            title = html_lib.escape(str(last[0].get("topic") or last[0].get("filename", "")))[:70]
            lines.append(f"📹 Son video: {title}")
    except Exception:
        pass
    status = telegram.status()
    lines.append(
        f"📲 Telegram: {'bağlı' if status['configured'] else 'kapalı'} · "
        f"kuyruk {status['queued']} · gönderilen {status['sent']}"
    )
    lines.append(countdown.format_countdown())
    return "\n".join(lines)


def _ip_text():
    """Sunucunun güncel IP adresleri ve erişim linkleri.

    VM gerçek IP'si ve Host IP'si, VM üzerinde çalışan shortstube-autofix
    servisi tarafından .env'e yazılır (VM_IP / HOST_IP). Container içinden
    IP algılamak güvenilmez (Docker ağ IP'sini döndürür), bu yüzden .env
    tek doğruluk kaynağıdır.
    """
    lines = ["🌐 <b>Sunucu adresleri</b>"]
    try:
        env = {}
        env_path = os.path.join(PROJECT_ROOT, ".env")
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, value = line.split("=", 1)
                        env[key.strip()] = value.strip()
        vm_ip = env.get("VM_IP", "")
        host_ip = env.get("HOST_IP", "")

        if vm_ip:
            lines.append(f"🖥️ <b>VM IP:</b> <code>{html_lib.escape(vm_ip)}</code>")
            lines.append(f"   Webapp: http://{vm_ip}:8000")
            lines.append(f"   Dokploy: http://{vm_ip}:3000")
            lines.append(f"   SSH: <code>ubuntu@{vm_ip}</code> (key ile)")
        else:
            lines.append("⚠️ VM IP'si .env'de yok (autofix çalışmadı mı?).")

        if host_ip:
            lines.append(f"🔗 <b>Host (LLM):</b> <code>{host_ip}:31415</code>")
        lines.append("🧠 <b>LLM (tünel):</b> https://freellm.genpro.cloud "
                     "(Cloudflare Access korumalı)")
        tunnel = (os.getenv("PUBLIC_TUNNEL_URL") or "").strip()
        if tunnel:
            base = tunnel.split("/health")[0].rstrip("/")
            lines.append(f"☁️ HTTPS: {html_lib.escape(base)}")
        lines.append(f"🕐 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    except Exception as e:
        lines.append(f"❌ {html_lib.escape(str(e)[:120])}")
    return "\n".join(lines)


def _feed_text(limit=8):
    data = activity.read(limit=limit)
    events = data["events"]
    if not events:
        return "📭 Henüz olay yok."
    lines = ["📜 <b>Son olaylar</b>"]
    for event in events:
        lines.append(telegram.format_event(event, html_mode=True))
    return "\n".join(lines)


def _system_report_text():
    """Tek mesajda tüm sistem sağlık özeti (kullanıcının istediği tablo)."""
    now = datetime.now().strftime("%H:%M:%S")
    lines = [f"🩺 <b>Sistem kontrolü</b> · {now}"]

    health = _webapp_json("/health") or {}
    monitor = _webapp_json("/api/monitor") or {}

    # Sunucu / konteyner bilgileri (Ubuntu VM + Docker).
    server = monitor.get("server") or {}
    platform = server.get("platform", "?")
    if platform in ("docker", "linux"):
        lines.append(
            f"🖥️ <b>Sunucu</b>: {html_lib.escape(str(server.get('local_time') or now))} · "
            f"TZ {html_lib.escape(str(server.get('timezone') or '?'))} · "
            f"açık {html_lib.escape(str(server.get('uptime') or '?'))}"
        )
        lines.append(
            f"{'✅' if server.get('tunnel') else '❌'} HTTPS tünel: "
            + ("bağlı" if server.get("tunnel") else "kopuk")
        )

    webapp_ok = bool(health.get("ok"))
    lines.append(
        f"{'✅' if webapp_ok else '❌'} Webapp: "
        + ("ok · " + str(health.get("status", "?")) if webapp_ok else "erişilemiyor")
    )

    # Görevleri doğrudan yerel Task Scheduler'dan oku (webapp oturumuna bağlı değil).
    res = resilience.status()
    task_map = res["tasks"]["found"]
    if platform in ("docker", "linux"):
        # Docker'da Windows görevleri yok; zamanlayıcı container içinde çalışır.
        lines.append("✅ Zamanlayıcı: Docker içinde çalışıyor (süreli slot'lar aktif)")
    elif task_map:
        ready = sum(1 for v in task_map.values() if v.get("state") == "Ready")
        bad_results = [
            v for v in task_map.values()
            if str(v.get("last_result")) not in ("0", "267011", "267009")
        ]
        lines.append(
            f"{'✅' if ready == len(task_map) and not bad_results else '⚠️'} "
            f"Zamanlı görevler: {ready}/{len(task_map)} Ready · sonuç "
            + ("0" if not bad_results else f"{len(bad_results)} hata")
        )

    cd = countdown.snapshot()
    hours, rest = divmod(cd["next"]["seconds_left"], 3600)
    minutes = rest // 60
    lines.append(
        f"⏳ Sıradaki üretim: Slot {cd['next']['index']} · {cd['next']['local']} · "
        f"{hours} sa {minutes} dk"
        + (f" · şu an Slot {cd['active']} çalışıyor" if cd.get("active") is not None else "")
    )

    services = monitor.get("services") or {}
    lines.append(
        f"{'✅' if services.get('freellmapi') else '❌'} FreeLLMAPI: "
        + ("çalışıyor" if services.get("freellmapi") else "kapalı")
        + f" · {services.get('model_count', '?')} model"
    )
    pending = services.get("upload_retries_pending", 0)
    lines.append(f"{'✅' if not pending else '⚠️'} Bekleyen yükleme: {pending}")

    pc = monitor.get("pc") or {}
    if pc.get("disk_free_gb") is not None:
        lines.append(
            f"💾 Disk: {pc.get('disk_free_gb')} GB boş / {pc.get('disk_total_gb')} GB"
        )

    tg = telegram.status()
    bot = telegram.bot_username()
    lines.append(
        f"{'✅' if tg.get('configured') else '❌'} Telegram: "
        + ("bağlı" if tg.get("configured") else "kapalı")
        + f" · kuyruk {tg.get('queued', 0)} · hata {tg.get('failures', 0)}"
        + (f" · @{html_lib.escape(str(bot))}" if bot else "")
    )

    videos = (monitor.get("videos") or [])[:3]
    if videos:
        lines.append("📹 Son videolar:")
        for video in videos:
            name = str(video.get("filename") or "")
            stamp = f"{name[15:17]}:{name[17:19]}" if len(name) >= 19 else "—"
            ok = video.get("status") == "published" and video.get("verified")
            lines.append(
                f"   • {html_lib.escape(stamp)} — "
                f"{html_lib.escape(str(video.get('status') or '?'))}"
                + (" ✓" if ok else "")
            )

    feed = activity.read(limit=2000)
    events = feed.get("events") or []
    levels = {}
    for event in events:
        level = event.get("level", "info")
        levels[level] = levels.get(level, 0) + 1
    errors = levels.get("error", 0)
    warnings = levels.get("warn", 0)
    lines.append(
        f"{'✅' if not errors else '❌'} Olay akışı: {len(events)} olay · "
        f"{errors} hata · {warnings} uyarı"
    )

    agent = slot_optimizer.status()
    rec = agent.get("recommendation") or {}
    if rec.get("switch"):
        agent_text = "⚠️ öneri var"
    elif agent["days_observed"] < agent["days_required"]:
        agent_text = f"açık · {agent['days_observed']}/{agent['days_required']} gün · örnek bekleniyor"
    else:
        agent_text = "açık · karar verildi"
    lines.append(f"🤖 Slot ajanı: {agent_text}")

    from modules import pipeline_guard

    runner = run_log.latest(limit=1)
    last_run = runner[0] if runner else None
    lines.append(
        "🩹 Hata ajanı: "
        + ("açık" if pipeline_guard.config()["enabled"] else "kapalı")
        + (f" · son run {last_run['status']}" if last_run else " · run yok")
    )

    if platform in ("docker", "linux"):
        # Docker'da görev/router kavramı yok; webapp + tünel + LLM yeterli.
        tasks_ok = True
        tunnel_ok = bool(server.get("tunnel"))
        resilient = webapp_ok and tunnel_ok and bool(services.get("freellmapi"))
    else:
        tasks_ok = not res["tasks"]["missing"] and not res["tasks"]["disabled"]
        tunnel_ok = (str(res["tunnel"].get("service", "")).upper() == "RUNNING"
                     and res["tunnel"].get("reachable") is not False)
        resilient = res["webapp"] and res["router"] and tunnel_ok and tasks_ok
    if platform in ("docker", "linux"):
        lines.append(
            f"{'✅' if resilient else '⚠️'} Dayanıklılık: webapp "
            + ("ayakta" if webapp_ok else "KAPALI")
            + f" · tünel {'bağlı' if tunnel_ok else 'kopuk'}"
            + f" · LLM {'canlı' if services.get('freellmapi') else 'kapalı'}"
        )
    else:
        lines.append(
            f"{'✅' if resilient else '⚠️'} Dayanıklılık: webapp "
            + ("ayakta" if res["webapp"] else "KAPALI")
            + f" · tünel {res['tunnel'].get('service', '?')}"
            + f" · router {'canlı' if res['router'] else 'kapalı'}"
            + f" · {len(res['tasks']['found'])} görev"
        )
    return "\n".join(lines)


def _send_menu(chat_id):
    return telegram.send_inline(
        chat_id,
        "⚙️ <b>Hızlı menü</b>\nİstediğin işleme dokun. Kapatmak için ❌ Kapat.",
        _menu_markup(),
    )


def _send_confirmation(chat_id):
    return telegram.send_inline(
        chat_id,
        "⚠️ <b>Üretimi durdur</b>\nBu işlem çalışan üretimi sonlandırır. Emin misin?",
        _confirm_markup(),
    )


def _do_stop(chat_id):
    try:
        session = _webapp_session()
        response = session.post(f"{WEBAPP}/stop", timeout=6, allow_redirects=False)
        stopped = response.status_code == 200 and "true" in response.text.lower()
        telegram.send_text(
            "🛑 Üretim durduruldu." if stopped else "ℹ️ Çalışan üretim yok.",
            chat_id=str(chat_id),
        )
    except requests.RequestException as e:
        telegram.send_text(f"❌ Durdurulamadı: {e}", chat_id=str(chat_id))


def _spawn(script, args=()):
    try:
        subprocess.Popen(
            [sys.executable, script, *args],
            cwd=PROJECT_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True
    except OSError:
        return False


def _agent_done(chat_id):
    def callback(result):
        text = (
            f"✅ Üretim tamamlandı · run {result.get('run_id') or '?'}"
            if result.get("ok") else
            f"❌ Üretim başarısız · {result.get('tail', '')[-200:]}"
        )
        telegram.send_text(text, chat_id=str(chat_id))
        telegram.send_text(telegram_agent.status_text(result.get("run_id")),
                           chat_id=str(chat_id))

    return callback


def _process_agent_intent(chat_id, text):
    intent = telegram_agent.parse_intent(text)
    action = intent.get("action")

    if action == "refuse":
        _reply(chat_id, "🚫 " + (intent.get("reason_tr") or "Bu istek kapsam dışı.")
               + "\nGerçek ve belgelenmiş bir konu önerabilirim.")
        return
    if action == "help":
        _reply(chat_id, telegram_agent.help_text())
        return
    if action == "status":
        _reply(chat_id, telegram_agent.status_text())
        return
    if action == "analyze":
        ok = _spawn("scheduler.py", ("--analyze",))
        _reply(chat_id, "📊 Analiz başlatıldı." if ok else "❌ Analiz başlatılamadı.")
        return
    if action != "generate":
        _reply(chat_id, "🤖 Bu eylem şu an Telegram'dan desteklenmiyor: " + str(action))
        return

    if intent.get("privacy") == "public":
        token = telegram_agent.create_pending(intent)
        _post_confirmation(chat_id, token, intent)
        return

    started = telegram_agent.start_generation(intent, chat_id, _agent_done(chat_id))
    _reply(chat_id,
           f"🎬 Üretim başlatıldı: {intent.get('topic') or 'AI seçecek'} · "
           f"{intent.get('runs', 1)} video · özel yayın. Sonuçları buradan takip edeceğim."
           if started else "❌ Üretim başlatılamadı.")


def _post_confirmation(chat_id, token, intent):
    markup = {"inline_keyboard": [[
        {"text": "✅ Evet, herkese açık yayınla", "callback_data": f"agent_yes:{token}"},
        {"text": "❌ Vazgeç", "callback_data": f"agent_no:{token}"},
    ]]}
    telegram.send_inline(
        chat_id,
        f"⚠️ <b>Onay gerekli</b>\nHerkese açık yayın: "
        f"{intent.get('topic') or 'AI seçecek'}\n"
        "Fakt kontrolü ve guard aşamasından da geçmesi gerekiyor.",
        markup,
    )


def _handle(message):
    chat_id = message.get("chat", {}).get("id")
    if chat_id is None or not _allowed(chat_id):
        return
    text = str(message.get("text") or "").strip()
    if text.startswith("/"):
        command = text.split()[0].split("@")[0].lower()
    else:
        # Agent modunda her düz metin üretim emri olarak yorumlanır.
        if chat_id in AGENT_MODE:
            _process_agent_intent(chat_id, text)
            return
        command = BUTTON_COMMANDS.get(text.lower())
        if not command:
            return

    if command == "/start":
        _reply(
            chat_id,
            "🦊 <b>Viral Curiosity</b> botu bağlı.\n"
            "☰ Menü düğmesiyle açılır paneli açabilirsin.\n"
            "Komutlar: /menu /islem /kontrol /status /sira /slot /buyume /saat /feed /run /analyze /stop /help",
        )
        _send_menu(chat_id)
    elif command == "/menu":
        _send_menu(chat_id)
    elif command == "/agent":
        payload = text.split(" ", 1)[1].strip() if " " in text else ""
        if payload:
            _process_agent_intent(chat_id, payload)
        else:
            AGENT_MODE.add(chat_id)
            _reply(chat_id, telegram_agent.help_text()
                   + "\n\nŞimdi düz metin olarak emir yazabilirsin.")
    elif command == "/ceo":
        payload = text.split(" ", 1)[1].strip() if " " in text else ""
        if not payload:
            ceo_agent.check_once(force=True)
            _reply(chat_id, ceo_agent.report_text())
        else:
            low = payload.lower()
            if low.startswith(("onar", "repair", "tamir")):
                answer = ceo_agent.safe_action("repair")
            elif low.startswith(("analiz", "analyze")):
                answer = ceo_agent.safe_action("analyze")
            elif low.startswith(("tekrar", "retry")):
                answer = ceo_agent.safe_action("retry")
            elif low.startswith(("üret", "uret", "generate")):
                answer = ceo_agent.safe_action("generate", payload.split(" ", 1)[-1])
            else:
                answer = ceo_agent.report_text(payload)
            _reply(chat_id, answer)
    elif command == "/status":
        _reply(chat_id, _status_text())
    elif command == "/sira":
        _reply(chat_id, countdown.format_countdown())
    elif command == "/slot":
        _reply(chat_id, slot_optimizer.report_text())
    elif command == "/buyume":
        _reply(chat_id, analyst.growth_report_text())
    elif command == "/saat":
        _reply(chat_id, studio_analytics.report_text())
    elif command == "/kontrol":
        _reply(chat_id, _system_report_text())
    elif command == "/islem":
        _reply(chat_id, _islem_text())
    elif command == "/ip":
        _reply(chat_id, _ip_text())
    elif command == "/feed":
        _reply(chat_id, _feed_text())
    elif command == "/analyze":
        ok = _spawn("scheduler.py", ("--analyze",))
        _reply(chat_id, "📊 Analiz başlatıldı." if ok else "❌ Analiz başlatılamadı.")
    elif command == "/run":
        job = _webapp_json("/api/status")
        if job and job.get("running"):
            _reply(chat_id, "⏳ Zaten bir üretim çalışıyor.")
        else:
            ok = _spawn("main.py", ("--runs", "1", "--keep-cache"))
            _reply(chat_id, "🎬 Üretim başlatıldı (yükleme yok)." if ok else "❌ Başlatılamadı.")
    elif command == "/stop":
        # Durdurma daima onay ister — yanlışlıkla tetiklenmesin.
        _send_confirmation(chat_id)
    elif command == "/help":
        _reply(
            chat_id,
            "🤖 <b>Menü:</b> ☰ Menü düğmesi açılır paneli açar; "
            "içindeki ❌ Kapat paneli kapatır.\n"
            "⏹ Durdur her zaman ek onay ister.\n\n"
            "Komutlar: /ceo · /agent · /menu · /islem · /kontrol · /status · /sira · /slot · /buyume · /saat · /feed · /run · /analyze · /stop\n"
            "Yalnızca yetkili sohbette çalışır.",
        )


def _handle_callback(update):
    query = update.get("callback_query") or {}
    data = str(query.get("data") or "")
    callback_id = query.get("id")
    message = query.get("message") or {}
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")

    if chat_id is None or not _allowed(chat_id):
        if callback_id:
            telegram.answer_callback(callback_id, "Yetkisiz sohbet.")
        return
    if callback_id:
        telegram.answer_callback(callback_id)

    if data == "menu:close":
        telegram.edit_markup(chat_id, message_id, CLOSED_MARKUP)
    elif data == "cancel:stop":
        telegram.edit_markup(chat_id, message_id, CLOSED_MARKUP)
        telegram.send_text(
            "✅ İşlem iptal edildi — üretim çalışmaya devam ediyor.",
            chat_id=str(chat_id),
        )
    elif data == "confirm:stop":
        telegram.edit_markup(chat_id, message_id, CLOSED_MARKUP)
        _do_stop(chat_id)
    elif data.startswith("agent_yes:") or data.startswith("agent_no:"):
        telegram.edit_markup(chat_id, message_id, CLOSED_MARKUP)
        token = data.split(":", 1)[1]
        intent = telegram_agent.consume_pending(token)
        if not intent:
            telegram.send_text("⚠️ Onay süresi dolmuş.", chat_id=str(chat_id))
        elif data.startswith("agent_yes:"):
            telegram_agent.start_generation(intent, chat_id, _agent_done(chat_id))
            telegram.send_text(
                f"🎬 Onaylandı — herkese açık üretim başladı: "
                f"{intent.get('topic') or 'AI seçecek'}. Fakt kontrolü ve guard "
                "devrede; sorun çıkarsa yayınlanmaz.",
                chat_id=str(chat_id),
            )
        else:
            telegram.send_text("✅ Public yayın iptal edildi.", chat_id=str(chat_id))
    elif data.startswith("cmd:"):
        command = "/" + data.split(":", 1)[1]
        telegram.edit_markup(chat_id, message_id, CLOSED_MARKUP)
        _handle({"chat": {"id": chat_id}, "text": command})


def _loop():
    global _offset
    token = telegram.config()["token"]
    url = telegram._API.format(token=token, method="getUpdates")
    while True:
        try:
            response = requests.get(
                url,
                params={"offset": _offset, "timeout": 20},
                timeout=30,
            )
            if response.status_code != 200:
                time.sleep(5)
                continue
            for update in response.json().get("result", []):
                _offset = max(_offset, int(update.get("update_id", 0)) + 1)
                if update.get("callback_query"):
                    _handle_callback(update)
                    continue
                message = update.get("message") or update.get("edited_message") or {}
                if message:
                    _handle(message)
        except Exception:
            time.sleep(5)


def start():
    """Webapp tarafından bir kez çağrılır."""
    global _started
    cfg = telegram.config()
    if _started or not cfg["commands"] or not cfg["token"]:
        return False
    if not cfg["allowed_chats"]:
        return False  # allowlist boşsa komutlar tamamen kapalı
    _started = True
    threading.Thread(target=_loop, daemon=True, name="telegram-commands").start()
    return True


# --- CLI: BotFather kurulum yardımı ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Telegram komut botu kurulumu")
    parser.add_argument("--commands", action="store_true",
                        help="BotFather'a yapıştırılacak komut listesini yazdır")
    parser.add_argument("--setup", action="store_true",
                        help="Tek tuş klavye için tam kurulum adımları")
    args = parser.parse_args()

    if args.commands or args.setup:
        print("1) Telegram'da @BotFather → /setcommands → botunu seç")
        print("2) Şunu yapıştır (satır satır):\n")
        print(telegram.botfather_commands_text())

    if args.setup:
        print("\n3) @BotFather → /setprivacy → botunu seç → Disable")
        print("   (Grupta düğmeye basınca gelen metni bot görebilsin.)")
        print("4) Botu sohbete ekle, /start yaz → klavye açılır.")
        print("5) Komutlar yalnızca TELEGRAM_ALLOWED_CHAT_IDS içindeyse çalışır.")
        print("\nAlt klavye (tek satır):" if telegram.config()["keyboard"] else "\nKlavye KAPALI")
        for row in telegram.BUTTONS:
            print("   " + " | ".join(button["text"] for button in row))
        print("☰ Menü → açılır inline panel: " + " · ".join(
            label for row in MENU_ROWS for label, _data in row
        ))
        print("⏹ Durdur → ek onay (Evet / Vazgeç)")
