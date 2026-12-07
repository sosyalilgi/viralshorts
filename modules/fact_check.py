"""Gerçek-bilgi doğrulama katmanı.

Kural: ilginç anlatım EVET, uydurma olay HAYIR. Konu ve senaryo, erişilebilir
bir kaynakla (önce Wikipedia, yoksa LLM'in yüksek güvenilirlikli bilgisi)
karşılaştırılır. Doğrulanmayan iddialar severity=block üretir.

Bu modül hiçbir zaman "yine de yayınla" demez.
"""

import os
import re
from urllib.parse import quote

import requests
from dotenv import load_dotenv

from modules import format_spec

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

MIN_CONFIDENCE = float(os.getenv("FACT_MIN_CONFIDENCE") or "0.75")


def _wikipedia(query):
    """Gerçek bir kaynak özeti ve URL döndürür (yoksa None)."""
    try:
        search = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query", "list": "search", "format": "json",
                "srsearch": query[:120], "srlimit": 3,
            },
            headers={"User-Agent": "AutoShortsAI/1.0 (fact-check)"},
            timeout=12,
        )
        if search.status_code != 200:
            return None
        hits = (search.json().get("query") or {}).get("search") or []
        if not hits:
            return None

        # Başlık konuyla gerçekten ilgili olmalı; aksi halde yanlış kaynak
        # (ör. Pompeii için Kleopatra) doğrulamayı bozuyordu.
        stop = {"that", "with", "from", "this", "that", "into", "about", "were", "that"}
        query_words = {
            w for w in re.findall(r"[a-z]{4,}", query.lower()) if w not in stop
        }
        ranked = []
        for hit in hits[:3]:
            title = hit.get("title", "")
            title_words = set(re.findall(r"[a-z]{4,}", title.lower()))
            ranked.append((len(query_words & title_words), title))
        best_overlap, title = max(ranked, key=lambda item: item[0])
        if best_overlap == 0:
            return None
        detail = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query", "prop": "extracts", "explaintext": 1,
                "exintro": 0, "exlimit": 1, "format": "json", "titles": title,
            },
            headers={"User-Agent": "AutoShortsAI/1.0 (fact-check)"},
            timeout=12,
        )
        if detail.status_code != 200:
            return None
        pages = (detail.json().get("query") or {}).get("pages") or {}
        page = next(iter(pages.values()), {})
        extract = (page.get("extract") or "").strip()
        if len(extract) < 120:
            return None
        return {
            "title": title,
            "url": "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_")),
            "text": extract[:6000],
        }
    except Exception:
        return None


def verify_topic(topic, seed=""):
    """Konunun gerçek ve belgelenmiş olup olmadığını kontrol eder."""
    source = _wikipedia(f"{topic} {seed}".strip())
    source_section = (
        f"Source excerpt:\n{source['text'][:2200]}\n"
        "The excerpt may be incomplete; use it only as supporting evidence.\n"
        if source else "No web excerpt available; rely only on high-confidence established knowledge.\n"
    )
    source_url = source["url"] if source else ""
    source_title = source["title"] if source else ""
    source_text = source["text"] if source else ""

    prompt = f"""
You are a strict factuality gate for an educational YouTube Shorts channel.
Topic: {topic}
{source_section}

Decide whether the TOPIC describes a real, documented event/subject.
Reject fabricated dates, invented catastrophes, exaggerated claims, and topics
that present a disputed or legendary story as established fact.

CRITICAL — TITLE CLAIM CHECK:
The topic TITLE itself may contain a number, distance, duration, date, count,
place or cause that is NOT in the source excerpt (e.g. "4000 miles from shore",
"6000 meters deep", "12500-year-old map"). If the title contains ANY specific
number/date/distance/cause that the source excerpt does NOT confirm, you MUST
return verified=false. A true subject with a fabricated title must be rejected,
because the script will otherwise repeat the fabricated title claim.
When a source excerpt is present, prefer it; otherwise use only claims you are
highly confident are established knowledge.

Return ONLY strict JSON:
{{"verified": true/false, "confidence": 0.0-1.0, "fact": "one sentence real fact",
  "reason_tr": "short Turkish reason"}}
"""
    from modules import llm

    verdicts = []
    for task in ("guard", "analyst"):
        try:
            report, response = llm.ask_json(
                task=task, prompt=prompt, temperature=0.1,
                required_keys=("verified", "confidence"),
            )
            verdicts.append({
                "verified": bool(report.get("verified")),
                "confidence": float(report.get("confidence") or 0),
                "fact": str(report.get("fact") or "")[:300],
                "reason_tr": str(report.get("reason_tr") or "")[:220],
                "model": response.model,
            })
        except Exception as e:
            verdicts.append({
                "verified": False, "confidence": 0.0, "fact": "",
                "reason_tr": f"Doğrulama hatası: {str(e)[:300]}",
                "model": "unavailable",
            })

    # Altyapı hatası, "konu uydurma" ile karıştırılmamalı: iki oy da LLM
    # erişilemediği için düştüyse sorun konu değil gateway'dir.
    infra_error = all(
        v.get("model") == "unavailable"
        and v.get("reason_tr", "").startswith("Doğrulama hatası:")
        for v in verdicts
    )
    positives = [v for v in verdicts if v["verified"]
                 and v["confidence"] >= MIN_CONFIDENCE]
    verified = len(positives) >= 1
    chosen = positives[0] if positives else verdicts[0]
    brief = chosen["fact"]
    if verified:
        try:
            brief_report, _ = llm.ask_json(
                task="analyst", required_keys=("brief",),
                prompt=(
                    "Write a factual brief (6-8 short sentences) about this VERIFIED topic. "
                    "Use only established facts; no speculation, no invented details, "
                    "no dramatic claims. The brief will be the ONLY source allowed for "
                    f"a {format_spec.SCENES}-scene educational script.\n"
                    f"Topic: {topic}\nVerified fact: {chosen['fact']}\n"
                    f"Source excerpt: {source_text[:1500]}\n\n"
                    'Return ONLY JSON: {"brief": "..."}'
                ),
                temperature=0.2,
            )
            brief = str(brief_report.get("brief") or chosen["fact"])[:2500]
        except Exception:
            pass

    source_map = build_source_map(topic, chosen["fact"], brief, source_text) if verified else None

    result = {
        "verified": verified,
        "infra_error": infra_error,
        "confidence": chosen["confidence"],
        "fact": chosen["fact"],
        "brief": brief,
        "source_map": source_map,
        "source_url": source_url,
        "source_title": source_title,
        "source_text": source_text,
        "reason_tr": chosen["reason_tr"],
        "votes": [{"model": v["model"], "verified": v["verified"],
                   "confidence": v["confidence"]} for v in verdicts],
    }
    try:
        from modules import activity

        activity.emit("pipeline", "info", "doğrulama",
                      f"Konu doğrulama oyları: "
                      + ", ".join(f"{v['model']}={v['verified']}" for v in result["votes"]),
                      telegram=False)
    except Exception:
        pass
    return result


def build_source_map(topic, fact, brief, source_text=""):
    """Doğrulanmış konudan 6 sahnelik 'sadece bunları yaz' fakt haritası çıkarır.

    Bu harita hem yazara (prompt) hem hakeme (kontrol) aynı anda verilir;
    böylece konu ile senaryo aynı gerçek kaynağa bağlı kalır.
    """
    fallback_scenes = [
        {"id": i + 1, "fact": line.strip()[:240], "visual_hint": ""}
        for i, line in enumerate(
            [p for p in brief.split(".") if p.strip()][:format_spec.SCENES]
        )
    ]
    while len(fallback_scenes) < format_spec.SCENES:
        fallback_scenes.append({
            "id": len(fallback_scenes) + 1,
            "fact": (fact or topic)[:240], "visual_hint": "",
        })

    prompt = f"""
You are preparing a FACT-LOCKED outline for a {format_spec.SCENES}-scene educational YouTube Shorts script.

Verified topic: {topic}
Verified fact: {fact or '-'}
Verified source brief: {brief[:2200]}
Source excerpt: {source_text[:1200]}

Rules:
- Produce EXACTLY {format_spec.SCENES} scenes.
- Each scene must contain ONE concrete, real fact taken from the verified brief/source.
- Never invent dates, numbers, places, causes, studies, comparisons or mechanisms.
- Do not convert the topic into a different event. If the topic is about X, all scenes stay about X.
- visual_hint must describe a literal visual for that scene's fact, nothing imaginary.

Return ONLY strict JSON:
{{"topic_claim":"one sentence restating the verified topic",
  "scenes":[{{"id":1,"fact":"...","visual_hint":"..."}}, ... {format_spec.SCENES} items],
  "forbidden":["claim that must not appear", ...]}}
"""
    try:
        from modules import llm

        report, _ = llm.ask_json(task="analyst", prompt=prompt, temperature=0.1,
                                 required_keys=("scenes",))
        scenes = report.get("scenes") or []
        cleaned = []
        for item in scenes[:format_spec.SCENES]:
            cleaned.append({
                "id": len(cleaned) + 1,
                "fact": str(item.get("fact") or "")[:300],
                "visual_hint": str(item.get("visual_hint") or "")[:160],
            })
        if len(cleaned) < format_spec.SCENES:
            cleaned = fallback_scenes
        return {
            "topic_claim": str(report.get("topic_claim") or fact or topic)[:240],
            "scenes": cleaned,
            "forbidden": [str(x)[:160] for x in (report.get("forbidden") or [])[:6]],
        }
    except Exception:
        return {
            "topic_claim": fact or topic,
            "scenes": fallback_scenes,
            "forbidden": [],
        }


def verify_script(script, source_text):
    """Senaryodaki her somut iddiayı kaynakla karşılaştırır."""
    narration = " ".join(
        str(s.get("text") or "") for s in (script or []) if isinstance(s, dict)
    )
    if not narration.strip() or not source_text.strip():
        return {
            "severity": "block", "ok": False,
            "unsupported": ["kaynak veya anlatım boş"],
            "reason_tr": "Doğrulama için kaynak/anlatım yok.",
        }

    prompt = f"""
You are a strict factuality judge. Compare EVERY factual claim in the narration
with the source below. Do not judge style — judge truth only.

Source:
{source_text[:3000]}

Narration:
{narration[:3000]}

List sentences that state a date, number, event, cause or discovery NOT supported
by the source. If all claims are supported, return an empty list.

Return ONLY strict JSON:
{{"ok": true/false, "unsupported": ["short quoted claim", ...],
  "reason_tr": "short Turkish explanation"}}
"""
    try:
        from modules import llm

        report, response = llm.ask_json(task="guard", prompt=prompt, temperature=0.1,
                                        required_keys=("ok",))
        unsupported = [str(x)[:160] for x in (report.get("unsupported") or [])][:10]
        ok = bool(report.get("ok")) and not unsupported
        return {
            "ok": ok,
            "severity": "ok" if ok else "block",
            "unsupported": unsupported,
            "reason_tr": str(report.get("reason_tr") or "")[:220],
            "model": response.model,
        }
    except Exception as e:
        # Doğrulama yapılamadıysa yayın yok — fail-safe.
        return {
            "ok": False, "severity": "block", "unsupported": [],
            "reason_tr": f"Fakt kontrolü çalışmadı: {str(e)[:300]}",
            "model": "unavailable",
        }
