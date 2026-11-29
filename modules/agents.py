"""Ücretsiz FreeLLMAPI modelleriyle çalışan Telegram ajanları.

Kural: LLM YALNIZCA öneri/gerekçe/niyet üretir. Sayıları kod hesaplar,
yürütme safe_action allowlist'inden geçer. Prompt'larda "sayı uydurma" zorunlu.
"""

import json
import re

from modules import llm, safe_action


def interpret(text):
    """Doğal dil -> güvenli eylem niyeti (JSON)."""
    allowed = ", ".join(sorted(safe_action.ACTIONS))
    prompt = f"""
You are the command interpreter of a Telegram bot that controls an automated Shorts channel.
Return ONLY strict JSON. No markdown, no explanation outside JSON.

Allowed actions: {allowed}

Schema:
{{"action": "<one of allowed>", "params": {{}}, "confidence": 0.0, "ask": ""}}

Mapping examples:
- "saatleri 9 13 17 21 yap" -> action=slots_bulk, params={{"times":["09:00","13:00","17:00","21:00"]}}
- "şimdi video üret" -> action=run, params={{}}
- "Roman betonu hakkında video üret" -> action=run, params={{"topic":"Roman concrete"}}
- "otomatik üretimi kapat" -> action=auto, params={{"value":"off"}}
- "gizliliği public yap" -> action=privacy, params={{"value":"public"}}
- "bugünün trendleri ne" -> action=trend, params={{}}
- "youtube videolarını göster" -> action=videos, params={{}}
- "kanal büyüyor mu" -> action=analyze, params={{}}

Rules:
- Use ONLY values present in the user message. Never invent times, topics or numbers.
- Times MUST be HH:MM strings.
- If you cannot map confidently, set confidence < 0.7 and write a short TURKISH clarification in "ask".

User message: {text}
"""
    try:
        data, response = llm.ask_json(task="support", prompt=prompt,
                                      temperature=0.1, max_tokens=300)
    except Exception as exc:
        return {"ok": False, "ask": f"LLM kullanılamadı: {str(exc)[:80]}", "model": "fallback"}

    action = str(data.get("action") or "")
    params = data.get("params") or {}
    confidence = float(data.get("confidence") or 0)
    if action not in safe_action.ACTIONS or not isinstance(params, dict):
        return {"ok": False, "ask": "Ne demek istediğini anlamadım. /yardim yazabilirsin.",
                "model": response.model}
    # Parametreleri süz — LLM keyfi alanlar üretmesin
    clean = {}
    for key in ("times", "topic", "value", "index"):
        if key in params:
            clean[key] = params[key]
    if confidence < 0.7:
        return {"ok": False, "ask": str(data.get("ask") or "Biraz daha net yazabilir misin?"),
                "model": response.model}
    return {"ok": True, "action": action, "params": clean,
            "confidence": confidence, "model": response.model}


def creative(trend_title, niche=""):
    """Trend sinyalinden ORİJİNAL açılar önerir (kopya değil)."""
    prompt = f"""
You are the creative strategist of an English-language YouTube Shorts channel.
A trending video title was detected ONLY as a signal: "{trend_title[:160]}"
Niche hint: {niche or "general curiosity"}

Suggest 3 ORIGINAL angles for a 30-35 second Short about the same core subject.
Rules:
- Do NOT paraphrase or translate the title. Change the QUESTION or the ANGLE.
- Never invent numbers, dates, measurements or scientific claims.
- Every title must be English, catchy, under 80 characters.
- Write one short TURKISH reason per title.

Return ONLY strict JSON:
{{"titles": [{{"title":"...","why":"kısa Türkçe gerekçe"}}, ...]}}
"""
    try:
        data, response = llm.ask_json(task="creative", prompt=prompt,
                                      temperature=0.5, max_tokens=500)
        rows = data.get("titles") or []
        lines = ["🎨 <b>Orijinal açı önerileri</b>"]
        for row in rows[:3]:
            lines.append(f"  • {row.get('title','')[:90]}\n    <i>{row.get('why','')[:140]}</i>")
        lines.append(f"<i>kaynak: {response.model} · trend sinyali sadece ilham</i>")
        return "\n".join(lines) if rows else "🎨 Yaratıcı ajan öneri üretemedi."
    except Exception as exc:
        return f"🎨 Yaratıcı ajan hatası: {str(exc)[:120]}"


def channel_creative(candidates):
    """Kanal hafızası+puan dökümüyle trend'den ORİJİNAL açılar önerir."""
    from modules import channel_fit

    listing = "\n".join(
        f"- {c.get('title','')} | niş: {c.get('niche','')} | "
        f"kaynak: {c.get('source_url') or 'yok'} | "
        f"özet: {(c.get('source_excerpt') or '')[:220]}"
        for c in candidates[:3]
    )
    prompt = f"""
You are the creative strategist of Viral Curiosity.
{channel_fit.CHANNEL_IDENTITY}

Below are trend signals that were ALREADY scored by code for this channel:
{listing}

Suggest 3 ORIGINAL angles for 30-35 second Shorts.
Rules:
- Do NOT paraphrase or translate any trend title. Change the QUESTION or the ANGLE.
- Use ONLY the supplied source excerpt as factual material. Never invent numbers,
  dates, measurements, names or mechanisms.
- Every title must be English, catchy, under 80 characters, 3rd-person curiosity framing.
- Write one short TURKISH reason per title explaining why it fits THIS channel.
- No meme compilations, no celebrity gossip, no costume/reaction formats.

Return ONLY strict JSON:
{{"titles": [{{"title":"...","why":"kısa Türkçe gerekçe"}}, ...]}}
"""
    try:
        data, response = llm.ask_json(task="creative", prompt=prompt,
                                      temperature=0.5, max_tokens=600)
        rows = (data.get("titles") or [])[:3]
        if not rows:
            return "🎯 Kanal uyumlu öneri üretilemedi."
        lines = ["🎯 <b>Kanal uyumlu öneriler</b>",
                 f"<i>{channel_fit.CHANNEL_IDENTITY}</i>"]
        for row, candidate in zip(rows, candidates):
            comp = candidate.get("components") or {}
            lines.append(
                f"  • {str(row.get('title',''))[:90]}\n"
                f"    <i>{str(row.get('why',''))[:160]}</i>\n"
                f"    <code>niş {comp.get('niche_fit')} · kanal {comp.get('channel_performance')} "
                f"· yenilik {comp.get('novelty')} · kaynak {comp.get('source_available')} "
                f"· toplam {candidate.get('score')}</code>"
            )
        lines.append(f"<i>kaynak: {response.model} · sayıları kod hesapladı, trend sadece sinyal</i>")
        return "\n".join(lines)
    except Exception as exc:
        return f"🎯 Kanal öneri ajanı hatası: {str(exc)[:120]}"


def analyst(metrics):
    """Hazır sayıları Türkçe yorumlar — sayı üretmez."""
    prompt = f"""
You are the analyst of a YouTube Shorts channel. Below are REAL metrics computed by code.
{json.dumps(metrics, ensure_ascii=False)[:2500]}

Write 2-3 short TURKISH sentences: what is working, what is not, one concrete next step.
RULES:
- Output ONLY the final answer. Do NOT explain your process or repeat the instructions.
- Never invent or recalculate any number. Never mention numbers not present above.
- No advice about copyright, .env, spending money or deleting videos.
Return ONLY strict JSON: {{"comment": "2-3 Türkçe cümle"}}
"""
    try:
        data, response = llm.ask_json(task="analyst", prompt=prompt,
                                      temperature=0.25, max_tokens=250)
        text = re.sub(r"\s+", " ", str(data.get("comment") or "")).strip()
        if not text:
            return "🧠 Analist yorum üretemedi."
        return f"🧠 <b>Analist yorumu</b> <i>({response.model})</i>\n{text[:700]}"
    except Exception as exc:
        return f"🧠 Analist hatası: {str(exc)[:120]}"


def scheduler_advice(geography, current_slots):
    """Coğrafya + mevcut slotlardan öneri üretir — UYGULAMAZ."""
    prompt = f"""
You are a scheduling advisor for an English Shorts channel. Times are UTC.
Real audience geography (view share): {json.dumps(geography, ensure_ascii=False)[:1200]}
Current slots: {json.dumps(current_slots, ensure_ascii=False)}

Research baseline (2026, FeedHive 8K Shorts): local 08-12 and 14-16 get the most views;
publish 1-2 hours before the audience peak. Suggest 3 UTC times with at least 2h gaps.
Write short TURKISH reasoning. This is ADVICE ONLY — never claim times were changed.
Return ONLY strict JSON: {{"times":["HH:MM",...],"why":"Türkçe gerekçe"}}
"""
    try:
        data, response = llm.ask_json(task="sched", prompt=prompt,
                                      temperature=0.25, max_tokens=300)
        times = data.get("times") or []
        if not all(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(t)) for t in times):
            return "🕐 Zamanlayıcı ajanı geçerli saat üretemedi."
        return (f"🕐 <b>Zamanlayıcı önerisi</b> <i>({response.model})</i>\n"
                f"Saatler: {' / '.join(times[:3])}\n{str(data.get('why',''))[:400]}\n"
                "<i>Sadece öneri — saatler değiştirilmedi.</i>")
    except Exception as exc:
        return f"🕐 Zamanlayıcı hatası: {str(exc)[:120]}"
