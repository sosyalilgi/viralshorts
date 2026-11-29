"""Trend sinyalini Viral Curiosity kanalının içeriğiyle eşleştirir.

Kural: sayıları kod üretir; LLM yalnızca Türkçe gerekçe / orijinal açı yazar.
Bu modül otomatik yayın yapmaz — sadece skorlu adaylar üretir ve öneri dosyası yazar.
Mod A korunur: trend başlığı sinyaldir, kopyalanmaz; kaynak video indirilmez.
"""

import json
import os
import re
import time

from modules import fact_check, intelligence

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TREND_FILE = os.path.join(PROJECT_ROOT, "intelligence", "trend_candidates.json")
WEIGHTS_FILE = os.path.join(PROJECT_ROOT, "intelligence", "playbook_weights.json")
SUGGESTIONS_FILE = os.path.join(PROJECT_ROOT, "intelligence", "channel_trend_suggestions.json")

SOURCE_SEEDS = {
    "ancient": "ancient history", "weird_facts": "science", "history": "history",
    "ocean": "ocean", "animals": "animal behavior", "space": "NASA",
    "invention": "invention", "food_history": "spice trade",
}
MEME_MARKERS = ("funniest", "moments", "😂", "😭", "🤣", "🙄", "guess which",
                "dressed up", "costume", "thanksgiving", "#shorts", "#fun",
                "#relatable", "#facts")

CHANNEL_IDENTITY = (
    "Viral Curiosity — English, fact-locked edutainment Shorts. "
    "6 scenes, 30-35 s, 3rd person narration. Real verified subjects only; "
    "no celebrity gossip, no meme compilations, no fabricated numbers."
)

NICHE_KEYWORDS = {
    "ancient": ("ancient", "egypt", "rome", "roman", "greek", "tomb", "ruin",
                "archae", "mohenjo", "viking", "pharaoh", "pyramid"),
    "weird_facts": ("weird", "strange", "odd", "bizarre", "surprising", "unexpected",
                    "did you know", "facts"),
    "history": ("history", "historical", "century", "empire", "war", "oldest",
                "past", "medieval", "ancient city"),
    "ocean": ("ocean", "sea", "shark", "whale", "coral", "reef", "fish",
              "underwater", "dolphin", "octopus", "deep sea"),
    "animals": ("animal", "pet", "dog", "cat", "wildlife", "zoo", "lion",
                "tiger", "horse", "bird", "costume"),
    "space": ("nasa", "space", "planet", "mars", "star", "galaxy", "moon",
              "astronaut", "orbit", "rocket", "universe", "light day"),
    "invention": ("gadget", "invention", "invent", "machine", "technology",
                  "appliance", "device", "tool", "engine", "robot", "smart"),
    "food_history": ("food", "spice", "recipe", "coffee", "cinnamon", "bread",
                     "cooking", "chocolate", "salt", "thanksgiving"),
}


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def min_score():
    try:
        return max(0.0, min(1.0, float(os.getenv("CHANNEL_FIT_MIN_SCORE") or "0.55")))
    except ValueError:
        return 0.55


def enabled():
    raw = (os.getenv("CHANNEL_FIT_ENABLED") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def niche_match(title):
    """Trend başlığından kanal nişlerine eşleme — (niche_id, strength) listesi."""
    text = " ".join(str(title or "").lower().split())
    found = []
    for niche, words in NICHE_KEYWORDS.items():
        hits = [word for word in words if word in text]
        if hits:
            found.append((niche, min(1.0, 0.6 + 0.2 * len(hits))))
    found.sort(key=lambda item: -item[1])
    return found


def performance(niche_id):
    """Geçmişte bu niş/hook işe yaramış mı (playbook EMA ağırlığı)."""
    weights = _read_json(WEIGHTS_FILE, {}) or {}
    value = (weights.get("niches") or {}).get(niche_id, 1.0)
    try:
        return max(0.0, min(1.0, float(value) / 2.0))
    except (TypeError, ValueError):
        return 0.5


def novelty(title):
    produced = [(r.get("topic") or "") for r in intelligence.load_registry()[:20]]
    worst = max((intelligence.topic_similarity(title, old) for old in produced),
                default=0.0)
    return round(1.0 - worst, 3)


def meme_score(title):
    """Meme/kompilasyon kokusu — kanal formatında cezalandırılır."""
    text = str(title or "")
    return 1.0 if any(marker in text for marker in MEME_MARKERS) else 0.0


_SOURCE_CACHE = {}


def _source(title, niche):
    """Başlıktan/nişten doğrulanabilir Wikipedia kaynağı bul (kısa önbellek)."""
    cleaned = re.sub(r"#\w+|[^\w\s]", " ", str(title or ""))
    cleaned = " ".join(cleaned.split()[:5]).strip()
    key = (cleaned, niche)
    if key in _SOURCE_CACHE:
        return _SOURCE_CACHE[key]
    source = fact_check._wikipedia(cleaned) if cleaned else None
    if not source and niche:
        seed = SOURCE_SEEDS.get(niche, niche)
        source = fact_check._wikipedia(seed)
        if not source:  # Wikipedia ara sıra geçici olarak boş dönüyor
            time.sleep(0.3)
            source = fact_check._wikipedia(seed)
    if source:
        _SOURCE_CACHE[key] = source
    return source


def score(row):
    """Deterministik kanal-uyum skoru + döküm."""
    title = str(row.get("title") or "")
    matches = niche_match(title)
    niche, strength = matches[0] if matches else ("", 0.0)
    source = _source(title, niche)
    excerpt = (source.get("text") or "")[:500] if source else ""
    components = {
        "niche_fit": round(strength, 3),
        "channel_performance": round(performance(niche), 3),
        "novelty": novelty(title),
        "source_available": 1.0 if source else 0.0,
        "trend_signal": round(min(1.0, float(row.get("score") or 0) / 6.0), 3),
        "meme_penalty": meme_score(title),
    }
    total = round(
        0.28 * components["niche_fit"]
        + 0.20 * components["channel_performance"]
        + 0.18 * components["novelty"]
        + 0.22 * components["source_available"]
        + 0.07 * components["trend_signal"]
        - 0.30 * components["meme_penalty"], 3,
    )
    return {
        "title": title,
        "niche": niche,
        "score": total,
        "components": components,
        "source_url": (source or {}).get("url", ""),
        "source_excerpt": excerpt,
        "views": row.get("views"),
        "velocity": row.get("velocity"),
    }


def rank(limit=5):
    """Trend radarından kanalımıza en uygun adayları döndürür."""
    if not enabled():
        return []
    data = _read_json(TREND_FILE, {}) or {}
    rows = sorted(data.get("candidates") or [],
                  key=lambda r: -(float(r.get("score") or 0)))[:8]
    scored = []
    for row in rows:
        title = row.get("title")
        if not niche_match(title) or meme_score(title):
            # Meme/kompilasyon başlıkları kanal formatına uymuyor; ceza değil, eleme.
            continue
        item = score(row)
        if item["score"] >= min_score():
            scored.append(item)
        time.sleep(0.25)  # Wikipedia API nazik kullanımı
    scored.sort(key=lambda item: -item["score"])
    return scored[:limit]


def save_suggestions(rows):
    """Skorlu adayları scheduler'ın tüketebileceği dosyaya yazar."""
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": "channel_fit",
        "min_score": min_score(),
        "topics": [
            {"topic": r["title"], "niche": r["niche"], "hook": "channel_fit",
             "score": r["score"]}
            for r in rows
        ],
    }
    try:
        os.makedirs(os.path.dirname(SUGGESTIONS_FILE), exist_ok=True)
        with open(SUGGESTIONS_FILE, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    except OSError:
        pass
    return payload
