"""Viral Curiosity — Telegram kontrol merkezi.

Tüm yönetim (üretim, slotlar, gizlilik, analiz, loglar) buradan yapılır.
LLM doğrudan çalıştırılmaz: her işlem modules.safe_action üzerinden geçer.
"""

import json
import os
import re
import sys
import threading
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from modules import agents, safe_action, telegram  # noqa: E402

MENU_ROWS = [
    [("📊 Durum", "cmd:status"), ("⏰ Slotlar", "cmd:slots")],
    [("🎬 Üret", "cmd:uret"), ("🎞 Videolar", "cmd:videolar"), ("📈 Trend", "cmd:trend")],
    [("🧠 Analiz", "cmd:analiz"), ("🕐 Ülkeler", "cmd:ulke")],
    [("🔒 Gizlilik", "cmd:privacy"), ("▶️ Otomatik", "cmd:otomatik")],
    [("🚨 Hatalar", "cmd:hatalar"), ("🔁 Yükle", "cmd:yukele")],
    [("🎨 Öneri", "cmd:oner"), ("🧠 Yorum", "cmd:yorum"), ("🕐 Öneri-saat", "cmd:saatozeri")],
    [("❓ Yardım", "cmd:yardim")],
]
# Eski tuş etiketleri de aynı komutlara eşlenir (client reply-keyboard cache'i).
BUTTON_COMMANDS = {
    "☰ menü": "/menu", "menü": "/menu", "☰ menu": "/menu",
    "🎬 üret": "/uret", "🎞 videolar": "/videolar", "📈 trend": "/trend", "📊 durum": "/status",
    "🤖 agent": "/oner", "👔 ceo": "/yorum",
}
CLOSED_MARKUP = {"inline_keyboard": []}
_offset = 0
_started = False


def _markup():
    return {"inline_keyboard": [
        [{"text": label, "callback_data": data} for label, data in row]
        for row in MENU_ROWS
    ]}


def _confirm_markup(token):
    return {"inline_keyboard": [[
        {"text": "✅ ONAY", "callback_data": "confirm:" + token},
        {"text": "❌ İPTAL", "callback_data": "cancel:" + token},
    ]]}


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}


def _reply(chat_id, text, markup=None):
    if markup is not None:
        return telegram.send_inline(str(chat_id), text, markup)
    return telegram.send_text(text, chat_id=str(chat_id))


def _dispatch(chat_id, command, rest=""):
    if not safe_action.is_allowed(chat_id):
        return _reply(chat_id, "⛔ Bu sohbet yetkili değil.")

    actions = {
        "status": ("status", {}),
        "slots": ("slots", {}),
        "sira": ("status", {}),
        "trend": ("trend", {}),
        "videolar": ("videos", {}),
        "trendtara": ("trend", {}),
        "analiz": ("analyze", {}),
        "ulke": ("geo", {}),
        "log": ("logs", {}),
        "hatalar": ("errors", {}),
        "yukele": ("retry", {}),
    }
    if command in actions:
        action, params = actions[command]
        result = safe_action.request(action, params, chat_id)
        return _reply(chat_id, result["message"])

    if command in ("oner", "yorum", "saatozeri"):
        try:
            if command == "oner":
                mode = rest.strip().lower()
                if mode in ("trend", "trendler", "ham"):
                    from modules import trend_discovery

                    data = _read_json(os.path.join(PROJECT_ROOT, "intelligence", "trend_candidates.json"))
                    titles = [c.get("title", "") for c in (data.get("candidates") or [])[:3]]
                    text = agents.creative(titles[0] if titles else rest.strip(), rest.strip())
                else:
                    # Varsayılan: kanalın kendi içeriği/eşleşmesiyle öneri.
                    from modules import channel_fit

                    ranked = channel_fit.rank(limit=3)
                    if ranked:
                        text = agents.channel_creative(ranked)
                        channel_fit.save_suggestions(ranked)
                    else:
                        text = ("🎯 Eşik geçen kanal uyumlu trend yok — "
                                "mevcut plan/analiz önerileri kullanılacak.")
            elif command == "yorum":
                from modules import analyst

                text = agents.analyst(analyst.growth_context() or {})
            else:
                from modules import scheduler, studio_analytics

                advice = _read_json(os.path.join(PROJECT_ROOT, "intelligence", "slot_recommendation.json"))
                geo = (advice.get("top_regions") if advice else []) or []
                text = agents.scheduler_advice(geo, [t for t, _r in scheduler.slots()])
            return _reply(chat_id, text)
        except Exception as exc:
            return _reply(chat_id, f"⚠️ Ajan hatası: {str(exc)[:140]}")

    if command == "start":
        telegram.send_text(
            "🦊 <b>Viral Curiosity</b> kontrol merkezi hazır. "
            "Yeni tuşlar aşağıda güncellendi — /yardim tüm komutları gösterir.",
            chat_id=str(chat_id), keyboard=True,
        )
        return _reply(chat_id, "⚡ Hızlı menü:", _markup())
    if command == "menu":
        return _reply(chat_id, "🦊 <b>Viral Curiosity</b> kontrol paneli", _markup())
    if command in ("yardim", "help"):
        return _reply(chat_id, HELP_TEXT)
    if command == "uret":
        topic = rest.strip()
        result = safe_action.request("run", {"topic": topic}, chat_id)
        return _reply(chat_id, result["message"],
                      _confirm_markup(result["token"]) if result.get("needs_confirmation") else None)
    if command == "otomatik":
        value = (rest.strip().lower() or "toggle")
        if value == "toggle":
            import scheduler

            value = "off" if scheduler.auto_enabled() else "on"
        result = safe_action.request("auto", {"value": value}, chat_id)
        return _reply(chat_id, result["message"],
                      _confirm_markup(result["token"]) if result.get("needs_confirmation") else None)
    if command == "privacy":
        result = safe_action.request("privacy", {"value": rest.strip().lower()}, chat_id)
        return _reply(chat_id, result["message"],
                      _confirm_markup(result["token"]) if result.get("needs_confirmation") else None)
    if command == "saat":
        parts = rest.split()
        if len(parts) != 2 or not parts[0].isdigit():
            return _reply(chat_id, "Kullanım: <code>/saat 2 13:30</code>")
        result = safe_action.request("slot_set", {"index": int(parts[0]), "value": parts[1]}, chat_id)
        return _reply(chat_id, result["message"],
                      _confirm_markup(result["token"]) if result.get("needs_confirmation") else None)
    if command == "saatekle":
        result = safe_action.request("slot_add", {"value": rest.strip()}, chat_id)
        return _reply(chat_id, result["message"],
                      _confirm_markup(result["token"]) if result.get("needs_confirmation") else None)
    if command == "saatsil":
        if not rest.strip().isdigit():
            return _reply(chat_id, "Kullanım: <code>/saatsil 2</code>")
        result = safe_action.request("slot_remove", {"index": int(rest.strip())}, chat_id)
        return _reply(chat_id, result["message"],
                      _confirm_markup(result["token"]) if result.get("needs_confirmation") else None)
    return _reply(chat_id, f"Bilinmeyen komut: /{command} · /yardim")


HELP_TEXT = (
    "🦊 <b>Viral Curiosity — Telegram kontrol</b>\n"
    "/status · /slots · /sira\n"
    "/uret [konu] · /otomatik [on|off] · /privacy [private|public]\n"
    "/saat 2 13:30 · /saatekle 21:00 · /saatsil 3\n"
    "/trend · /videolar · /analiz · /ulke · /log · /hatalar · /yukele\n"
    "/oner [kanal|trend] · /yorum · /saatozeri  <i>(ücretsiz LLM ajanları)</i>\n"
    "/menu · /yardim\n\n"
    "Doğal dil de çalışır: <i>\"saatleri 9 13 17 21 yap\"</i>, "
    "<i>\"şimdi video üret\"</i>, <i>\"bugünün trendleri ne?\"</i>"
)


def _natural_language(chat_id, text):
    """Basit, deterministik niyet tanıma — LLM katmanı daha sonra eklenecek."""
    low = text.lower().strip()
    if re.search(r"(trend|viral|popüler).*(ne|göster|listele)", low) or low in ("trend", "trendler"):
        return _dispatch(chat_id, "trend")
    if re.search(r"(video|short).*(üret|uret|başlat|baslat)", low) or low in ("üret", "uret"):
        return _dispatch(chat_id, "uret")
    if "saatleri" in low or "saatler" in low:
        numbers = re.findall(r"\b([01]?\d|2[0-3])(?::(\d{2}))?\b", low)
        times = [f"{int(h):02d}:{m or '00'}" for h, m in numbers[:4]]
        if 2 <= len(times) <= 4:
            result = safe_action.request("slots_bulk", {"times": times}, chat_id)
            return _reply(chat_id, result["message"],
                          _confirm_markup(result["token"]) if result.get("needs_confirmation") else None)
    if "büyüyor" in low or "analiz" in low or "performans" in low:
        return _dispatch(chat_id, "analiz")

    # Kurallı eşleşme yoksa ücretsiz LLM niyet ajanı devreye girer.
    intent = agents.interpret(text)
    if not intent.get("ok"):
        return _reply(chat_id, "🤖 " + str(intent.get("ask") or "Ne demek istediğini anlamadım."))
    result = safe_action.request(intent["action"], intent.get("params") or {}, chat_id)
    return _reply(chat_id, result["message"],
                  _confirm_markup(result["token"]) if result.get("needs_confirmation") else None)


def _handle(update):
    global _offset
    try:
        if "message" in update:
            message = update["message"]
            chat_id = message.get("chat", {}).get("id")
            text = (message.get("text") or "").strip()
            if not chat_id or not text:
                return
            button = BUTTON_COMMANDS.get(text.lower().strip())
            if button:
                command, _, rest = button[1:].partition(" ")
                return _dispatch(chat_id, command, rest.strip())
            if text.startswith("/"):
                command, _, rest = text[1:].partition(" ")
                return _dispatch(chat_id, command.lower(), rest.strip())
            if text.upper().startswith("ONAY "):
                result = safe_action.confirm(text.split(None, 1)[1].strip(), chat_id)
                return _reply(chat_id, result["message"])
            return _natural_language(chat_id, text)

        if "callback_query" in update:
            query = update["callback_query"]
            chat_id = query.get("message", {}).get("chat", {}).get("id")
            data = query.get("data") or ""
            telegram.answer_callback(query.get("id"))
            if data == "menu:close":
                return telegram.edit_markup(chat_id, query.get("message", {}).get("message_id"),
                                            CLOSED_MARKUP)
            if data.startswith("cmd:"):
                telegram.edit_markup(chat_id, query.get("message", {}).get("message_id"),
                                     CLOSED_MARKUP)
                return _dispatch(chat_id, data.split(":", 1)[1])
            if data.startswith("confirm:"):
                telegram.edit_markup(chat_id, query.get("message", {}).get("message_id"),
                                     CLOSED_MARKUP)
                result = safe_action.confirm(data.split(":", 1)[1], chat_id)
                return _reply(chat_id, result["message"])
            if data.startswith("cancel:"):
                telegram.edit_markup(chat_id, query.get("message", {}).get("message_id"),
                                     CLOSED_MARKUP)
                return _reply(chat_id, "❌ İşlem iptal edildi.")
    except Exception as exc:
        try:
            _reply(chat_id, f"⚠️ Bot hatası: {str(exc)[:160]}")
        except Exception:
            pass


def _loop():
    global _offset
    token = telegram.config().get("token")
    url = telegram._API.format(token=token, method="getUpdates")
    while True:
        try:
            params = {"offset": _offset, "timeout": 20, "allowed_updates": ["message", "callback_query"]}
            response = telegram.requests.get(url, params=params, timeout=30)
            data = response.json() if response.status_code == 200 else {}
            for update in data.get("result") or []:
                _offset = max(_offset, int(update.get("update_id", 0)) + 1)
                _handle(update)
        except Exception:
            time.sleep(3)


def start():
    global _started
    cfg = telegram.config()
    if _started or not cfg.get("commands") or not cfg.get("token"):
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="viral-telegram-commands").start()


if __name__ == "__main__":
    parser_args = sys.argv[1:]
    if parser_args and parser_args[0] == "--setup":
        print("1) @BotFather → /setcommands → ViralCur_bot")
        print(telegram.botfather_commands_text())
    else:
        start()
        while True:
            time.sleep(60)
