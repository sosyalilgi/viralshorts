"""Viral-pattern intelligence + originality guard.

Uses intelligence/viral_playbook.json (compiled from public 2026 Shorts
research) to choose a fresh niche / hook / storyline for every run, and checks
generated scripts against the video registry so repeats never ship.

Optionally refreshes the topic bank from Firecrawl's REST API when
FIRECRAWL_API_KEY is set. The MCP OAuth connection used by the assistant is
not available to the Python pipeline, so without an API key we use the local
playbook — which is enough for varied, original output.
"""

import json
import os
import random
import re
import time
import hashlib

from dotenv import load_dotenv

from modules import format_spec

load_dotenv()

PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))
PLAYBOOK = os.path.join(PROJECT_ROOT, "intelligence", "viral_playbook.json")
REGISTRY = os.path.join(PROJECT_ROOT, "assets", "final", "video_registry.json")
SIMILARITY_LIMIT = 0.34


def load_playbook():
    with open(PLAYBOOK, "r", encoding="utf-8") as f:
        return json.load(f)


def load_registry():
    if not os.path.exists(REGISTRY):
        return []
    try:
        with open(REGISTRY, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_registry(entries):
    os.makedirs(os.path.dirname(REGISTRY), exist_ok=True)
    with open(REGISTRY, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)


def upsert_registry(entry):
    """Insert or replace one video record, keeping newest first."""
    entries = load_registry()
    name = entry.get("filename")
    entries = [e for e in entries if e.get("filename") != name]
    entries.insert(0, entry)
    save_registry(entries)
    return entry


def _ngrams(text, n=3):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return set(tuple(words[i:i + n]) for i in range(max(0, len(words) - n + 1)))


def script_similarity(text_a, text_b):
    a, b = _ngrams(text_a), _ngrams(text_b)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


_TOPIC_STOPWORDS = {
    "this", "that", "with", "from", "your", "they", "their", "what", "when",
    "where", "why", "how", "does", "do", "are", "was", "were", "has", "have",
    "the", "and", "for", "into", "about", "things", "thing", "secret", "secrets",
}


def _stem_word(word):
    """Hafif İngilizce kökleme: octopuses→octopus, hearts→heart."""
    if word.endswith(("us", "ss", "is")):  # octopus, glass, analysis
        return word
    for suffix in ("ies", "ing", "es", "ed", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


def topic_similarity(topic_a, topic_b):
    """İki konu başlığının benzerliği (0.0 = tamamen farklı)."""
    def tokens(text):
        return {
            _stem_word(w) for w in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(w) > 3 and w not in _TOPIC_STOPWORDS
        }
    a, b = tokens(topic_a), tokens(topic_b)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def originality_report(script, exclude=None):
    """Compare a new script against every script stored in the registry."""
    narration = " ".join(
        s.get("text", "") for s in (script or []) if isinstance(s, dict)
    )
    scores = []
    for entry in load_registry():
        if exclude and entry.get("filename") == exclude:
            continue
        old = entry.get("script") or []
        old_text = " ".join(s.get("text", "") for s in old if isinstance(s, dict))
        if old_text:
            scores.append({
                "filename": entry.get("filename"),
                "similarity": round(script_similarity(narration, old_text), 3),
            })
    worst = max(scores, key=lambda x: x["similarity"]) if scores else None
    return {
        "ok": not worst or worst["similarity"] < SIMILARITY_LIMIT,
        "limit": SIMILARITY_LIMIT,
        "worst": worst,
        "all": scores,
    }


def _weights():
    path = os.path.join(os.path.dirname(PLAYBOOK), "playbook_weights.json")
    if not os.path.exists(path):
        return {"hooks": {}, "niches": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {"hooks": data.get("hooks", {}), "niches": data.get("niches", {})}
    except (json.JSONDecodeError, OSError):
        return {"hooks": {}, "niches": {}}


def _weighted_choice(items, weights):
    if not items:
        return None
    values = [float(weights.get(item["id"], 1.0)) for item in items]
    total = sum(max(0.01, v) for v in values)
    pick = random.uniform(0, total)
    cursor = 0.0
    for item, value in zip(items, values):
        cursor += max(0.01, value)
        if pick <= cursor:
            return item
    return items[-1]


def select_creative_direction(direction=None):
    """Pick niche + hook + storyline, avoiding the most recent combination."""
    pb = load_playbook()
    history = load_registry()
    recent = history[:4]
    weights = _weights()

    used_niches = [h.get("niche_id") for h in recent]
    used_hooks = [h.get("hook_id") for h in recent]

    if direction and isinstance(direction, dict):
        niche = next((n for n in pb["niches"] if n["id"] == direction.get("niche")), None)
        hook = next((h for h in pb["hook_archetypes"] if h["id"] == direction.get("hook")), None)
        story = next((s for s in pb["storylines"] if s["id"] == direction.get("storyline")), None)
        if niche and hook and story:
            return {"niche": niche, "hook": hook, "storyline": story}

    niche_pool = [n for n in pb["niches"] if n["id"] not in used_niches] or pb["niches"]
    hook_pool = [h for h in pb["hook_archetypes"] if h["id"] not in used_hooks] or pb["hook_archetypes"]

    niche = _weighted_choice(niche_pool, weights["niches"])
    hook = _weighted_choice(hook_pool, weights["hooks"])
    story = random.choice(pb["storylines"])

    recent_topics = [h.get("topic", "") for h in recent]
    seeds = [s for s in niche["seeds"] if not any(
        s.lower() in t.lower() or t.lower() in s.lower() for t in recent_topics if t
    )] or niche["seeds"]

    style_id, style = style_for_niche(niche["id"])

    return {
        "niche": niche,
        "hook": hook,
        "storyline": story,
        "topic_seed": random.choice(seeds),
        "style_id": style_id,
        "style": style,
    }


def load_video_styles():
    path = os.path.join(os.path.dirname(PLAYBOOK), "video_styles.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"default": "parchment", "styles": {}}


def style_for_niche(niche_id):
    """Niche'e göre görsel stil seç (stil dosyası yoksa varsayılan)."""
    data = load_video_styles()
    styles = data.get("styles") or {}
    for key, style in styles.items():
        if niche_id in (style.get("niches") or []):
            return key, style
    fallback = data.get("default") or "parchment"
    return fallback, styles.get(fallback, {})


def prompt_block(direction):
    """The exact guidance injected into the Gemini script prompt."""
    if not direction:
        return ""
    niche = direction["niche"]
    hook = direction["hook"]
    story = direction["storyline"]
    pb = load_playbook()
    rules_text = "\n".join(f"- {r}" for r in pb["originality_rules"])
    recent = [h.get("topic") for h in load_registry()[:6] if h.get("topic")]
    avoid = "\n".join(f"- {t}" for t in recent) or "- (none)"

    return f"""
### VIRAL DIRECTION (study-based, not a script to copy)
- Niche: {niche['name']}
- Hook archetype: {hook['name']} — {hook['instruction']}
- Storyline: {story['name']} — {story['instruction']}
- Seed idea (use only as inspiration, never as final wording): {direction.get('topic_seed', 'pick within the niche')}
- Benchmarks: first 3 seconds decide ~68% of viewers; captions appear in ~80% of viral clips; 15-60s is the strongest view band. Our {format_spec.SCENES}-scene / {format_spec.target_seconds()}s format already fits.

### ORIGINALITY — HARD RULES
{rules_text}
- Topics already used recently — do NOT repeat or reword these:
{avoid}
- Select a fresh, specific angle that is FULLY SUPPORTED by verified source facts. Never invent a detail, number, date or cause — and never copy a sentence from any example article or from the seed idea above.
"""


def refresh_topics_from_firecrawl():
    """Optional: fetch fresh trend signals if a Firecrawl API key is present."""
    api_key = (os.getenv("FIRECRAWL_API_KEY") or "").strip()
    if not api_key:
        return {"refreshed": False, "reason": "FIRECRAWL_API_KEY not set"}

    try:
        import requests

        response = requests.post(
            "https://api.firecrawl.dev/v2/search",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "query": "most viewed YouTube Shorts this week viral topics hooks",
                "limit": 5,
            },
            timeout=25,
        )
        if response.status_code != 200:
            return {"refreshed": False, "reason": f"HTTP {response.status_code}"}
        data = response.json().get("data") or []
        topics = []
        for item in data:
            title = item.get("title") or ""
            if title:
                topics.append(title[:120])
        if topics:
            out = os.path.join(PROJECT_ROOT, "intelligence", "firecrawl_topics.json")
            with open(out, "w", encoding="utf-8") as f:
                json.dump({"fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "topics": topics},
                          f, ensure_ascii=False, indent=2)
            return {"refreshed": True, "topics": topics}
        return {"refreshed": False, "reason": "no results"}
    except Exception as e:
        return {"refreshed": False, "reason": str(e)}


def direction_summary(direction):
    if not direction:
        return {}
    return {
        "niche_id": direction["niche"]["id"],
        "niche": direction["niche"]["name"],
        "hook_id": direction["hook"]["id"],
        "hook": direction["hook"]["name"],
        "storyline_id": direction["storyline"]["id"],
        "storyline": direction["storyline"]["name"],
        "topic_seed": direction.get("topic_seed"),
        "style_id": direction.get("style_id"),
        "style": direction.get("style", {}).get("name") if direction.get("style") else None,
    }

