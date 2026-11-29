"""
Phase 4 — weekly long-context analyst.

Reads the full production history (and, when available, public view counts from
the channel RSS feed), asks a long-context FreeLLMAPI model what is working,
saves a readable report and writes lightweight weights back into the viral
playbook so future topic/hook selection improves over time.
"""

import json
import math
import os
import re
import statistics
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from dotenv import load_dotenv

from modules import intelligence, llm

load_dotenv()

PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))
REPORT_FILE = os.path.join(PROJECT_ROOT, "intelligence", "analytics_report.json")
WEIGHTS_FILE = os.path.join(PROJECT_ROOT, "intelligence", "playbook_weights.json")
HISTORY_FILE = os.path.join(PROJECT_ROOT, "intelligence", "analytics_history.json")
CHANNEL_ID = (os.getenv("YOUTUBE_CHANNEL_ID") or "").strip()

# Hint: yalnızca rapor dili. Üretilen video başlıkları İngilizce kalır.
ANALYSIS_LANGUAGE = "tr"
TOPIC_TITLE_LANGUAGE = "en"

VIEWS_FILE = os.path.join(PROJECT_ROOT, "intelligence", "view_stats.json")
SUGGESTIONS_FILE = os.path.join(PROJECT_ROOT, "intelligence", "topic_suggestions.json")
SLOT_VIEWS_FILE = os.path.join(PROJECT_ROOT, "intelligence", "slot_views.jsonl")
GROWTH_FILE = os.path.join(PROJECT_ROOT, "intelligence", "growth_metrics.json")

# Registry'deki uploaded_at naive +03 (Türkiye) saattir. VM TZ'sine bağlı kalmayalım.
try:
    ISTANBUL = ZoneInfo("Europe/Istanbul")
except Exception:  # tzdata olmayan ortamlar için sabit +03 (TR DST kullanmaz)
    ISTANBUL = timezone(timedelta(hours=3))
VIEW_WINDOWS_HOURS = {"24h": 24, "48h": 48, "7d": 168}
YPP_TARGETS = {"subscribers": 1000, "watch_hours": 4000,
               "shorts_views_90d": 10_000_000, "shorts_days": 90}


def _views_from_rss():
    """Channel RSS — video ID listesi için (view sayısı çoğu zaman yok)."""
    ids = []
    try:
        response = requests.get(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}",
            timeout=15,
        )
        if response.status_code != 200:
            return ids
        root = ET.fromstring(response.text)
        ns = {
            "a": "http://www.w3.org/2005/Atom",
            "yt": "http://www.youtube.com/xml/schemas/2015",
        }
        for entry in root.findall("a:entry", ns):
            video_id = entry.findtext("yt:videoId", "", ns)
            if video_id:
                ids.append(video_id)
    except Exception:
        pass
    return ids


def _view_count_for(video_id):
    """Herkese açık video sayfasındaki görüntülenme sayısını oku.

    Yalnızca kendi kanalımızın videoları, günde birkaç istek, normal tarayıcı
    davranışı — kitlesel/yoğun tarama yok.
    """
    try:
        page = requests.get(
            f"https://www.youtube.com/watch?v={video_id}",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=12,
        ).text
        # ytInitialPlayerResponse içinde videoDetails.viewCount
        m = re.search(r'"viewCount":"(\d+)"', page)
        if m:
            return int(m.group(1))
        # alternatif: meta itemprop="interactionCount"
        m = re.search(r'itemprop="interactionCount"[^>]*content="(\d+)"', page)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def _views_from_pages(limit=30):
    """Registry'deki son videoların gerçek view sayılarını topla + önbelleğe yaz."""
    cache = {}
    if os.path.exists(VIEWS_FILE):
        try:
            with open(VIEWS_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except (OSError, json.JSONDecodeError):
            cache = {}

    ids = []
    for record in intelligence.load_registry()[:limit]:
        url = (record.get("upload") or {}).get("url") or ""
        m = re.search(r"([\w-]{11})", url)
        if m:
            ids.append(m.group(1))
    # RSS'den de gelen varsa ekle ( Registry'de olmayan eski videolar )
    for vid in _views_from_rss():
        if vid not in ids:
            ids.append(vid)

    for vid in ids[:limit]:
        count = _view_count_for(vid)
        if count is not None:
            cache[vid] = {"views": count, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S")}

    try:
        with open(VIEWS_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except OSError:
        pass
    return {vid: item["views"] for vid, item in cache.items()}


# ----------------------------------------------------------------------
# Büyüme metrikleri — sayıları YALNIZCA kod + gerçek kaynak üretir.
# LLM bu bloktan gerekçe yazar; asla sayı üretmez (uydurma yasağı).
# ----------------------------------------------------------------------
def _to_utc(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ISTANBUL)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _video_id(record):
    url = str((record.get("upload") or {}).get("url") or "")
    match = re.search(r"([\w-]{11})", url)
    return match.group(1) if match else ""


def _duration_sec(record):
    """Gerçek video süresi: deterministik timeline, yoksa sahne ses süreleri."""
    timeline = ((record.get("render") or {}).get("details") or {}).get("timeline") or []
    ends = []
    for scene in timeline:
        try:
            ends.append(float(scene.get("start_sec", 0)) + float(scene.get("duration_sec", 0)))
        except (TypeError, ValueError):
            continue
    if ends:
        return round(max(ends), 2)
    durations = []
    for scene in (record.get("script") or []):
        try:
            durations.append(float(scene.get("duration", 0)))
        except (TypeError, ValueError):
            continue
    return round(sum(durations), 2) if durations else None


def _parse_count(raw):
    text = str(raw).strip().lower()
    suffix = re.search(r"\b(b|bin|k|m|mn)\b", text)
    multiplier = (1_000_000 if suffix and suffix.group(1) in ("m", "mn")
                  else 1000 if suffix else 1)
    number = re.search(r"([\d.,]+)", text)
    if not number:
        return None
    try:
        value = float(number.group(1).replace(".", "").replace(",", "."))
    except ValueError:
        return None
    return int(value * multiplier)


def _subscriber_count():
    """Herkese açık kanal sayfasından abone sayısı (günde bir istek)."""
    handle = (os.getenv("YOUTUBE_CHANNEL_HANDLE") or "@socialcuriosityone").strip()
    try:
        response = requests.get(
            f"https://www.youtube.com/{handle}",
            timeout=15, headers={"User-Agent": "Mozilla/5.0"},
        )
        if response.status_code != 200:
            return None
        for pattern in (
            r'"accessibilityLabel":"([\d.,\s]+)\s*(abone|subscribers?)"',
            r'"content":"([\d.,\s]+)\s*(abone|subscribers?)"',
        ):
            match = re.search(pattern, response.text, re.IGNORECASE)
            if match:
                return _parse_count(match.group(1))
    except Exception:
        pass
    return None


def _view_snapshots():
    """video_id -> [(UTC an, kümülatif görüntülenme), ...] (slot_views.jsonl)."""
    result = {}
    try:
        with open(SLOT_VIEWS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                item = json.loads(line)
                at = _to_utc(item.get("at"))
                video_id = item.get("video_id")
                if video_id and at:
                    result.setdefault(video_id, []).append(
                        (at, int(item.get("views", 0) or 0)))
    except (OSError, json.JSONDecodeError):
        pass
    for samples in result.values():
        samples.sort(key=lambda pair: pair[0])
    return result


def _window_view(samples, published, hours):
    """Yayından N saat sonraki ilk gerçek ölçüm — yaş yanlılığını bitirir."""
    if not samples or not published:
        return None
    target = published + timedelta(hours=hours)
    for at, views in samples:
        if at >= target:
            return views
    return None


def _read_growth_file():
    try:
        with open(GROWTH_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _write_growth_file(data):
    try:
        os.makedirs(os.path.dirname(GROWTH_FILE), exist_ok=True)
        temp = GROWTH_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(temp, GROWTH_FILE)
    except OSError:
        pass


def growth_metrics(persist=True):
    """Tur-1 büyüme metrikleri: sabit pencere, hit oranı, velocity, abone, YPP."""
    registry = intelligence.load_registry()
    snapshots = _view_snapshots()
    try:
        with open(VIEWS_FILE, "r", encoding="utf-8") as f:
            current = json.load(f)
    except (OSError, json.JSONDecodeError):
        current = {}

    rows = []
    for record in registry:
        if not isinstance(record, dict):
            continue
        video_id = _video_id(record)
        if not video_id:
            continue
        published = _to_utc((record.get("upload") or {}).get("uploaded_at"))
        direction = record.get("creative_direction") or {}
        row = {
            "filename": record.get("filename"),
            "video_id": video_id,
            "topic": record.get("topic"),
            "hook": direction.get("hook_id") or direction.get("hook"),
            "niche": direction.get("niche_id") or direction.get("niche"),
            "published_at": published.isoformat(timespec="seconds") if published else None,
            "age_hours": (round((datetime.now(timezone.utc) - published).total_seconds() / 3600, 1)
                          if published else None),
            "views": (current.get(video_id) or {}).get("views"),
            "duration_sec": _duration_sec(record),
        }
        for label, hours in VIEW_WINDOWS_HOURS.items():
            row[f"views_{label}"] = _window_view(snapshots.get(video_id, []), published, hours)
        row["velocity_24_48"] = (
            round(row["views_24h"] / row["views_48h"], 3)
            if row["views_24h"] is not None and row["views_48h"] else None
        )
        rows.append(row)

    values = [r["views_48h"] for r in rows if r["views_48h"] is not None]
    median = int(statistics.median(values)) if values else 0
    threshold = max(1, median * 3)
    hits = sum(1 for value in values if value >= threshold)
    top_count = max(1, math.ceil(len(values) * 0.1)) if values else 0
    total = sum(values)
    top_share = round(sum(sorted(values, reverse=True)[:top_count]) / total, 3) if total else 0.0
    velocities = [r["velocity_24_48"] for r in rows if r["velocity_24_48"] is not None]

    # Abone geçmişi: günde bir nokta, 90 gün tutulur.
    history = _read_growth_file().get("subscriber_history", [])
    subscribers = _subscriber_count()
    total_views = sum(int((item or {}).get("views", 0) or 0) for item in current.values())
    today = time.strftime("%Y-%m-%d")
    if not history or history[0].get("date") != today:
        history.insert(0, {"date": today, "subscribers": subscribers,
                           "total_views": total_views})
        history = history[:90]

    def _change(field, days):
        if len(history) < 2:
            return None
        past = history[min(days, len(history) - 1)]
        a, b = past.get(field), history[0].get(field)
        if a is None or b is None:
            return None
        return b - a

    subs_7d = _change("subscribers", 7)
    views_7d = _change("total_views", 7)
    per_1k = (round(subs_7d / (views_7d / 1000), 2)
              if subs_7d is not None and views_7d and views_7d > 0 else None)

    cutoff = datetime.now(timezone.utc) - timedelta(days=YPP_TARGETS["shorts_days"])
    recent = [row for row in rows
              if row.get("published_at") and _to_utc(row["published_at"]) and
              _to_utc(row["published_at"]) >= cutoff]
    shorts_90d = sum(int(row.get("views") or 0) for row in recent)
    # Gerçek watch time Studio'da (P1). Bu değer üst sınır: görüntülenme × süre.
    watch_upper = round(
        sum(int(row.get("views") or 0) * (row.get("duration_sec") or 0)
            for row in rows) / 3600, 2)

    def _pct(value, target):
        return round(100 * value / target, 2) if value is not None else None

    result = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "videos": len(rows),
        "windowed_samples": len(values),
        "windowed_median": {
            label: (int(statistics.median(
                [r[f"views_{label}"] for r in rows if r.get(f"views_{label}") is not None]))
                if any(r.get(f"views_{label}") is not None for r in rows) else None)
            for label in VIEW_WINDOWS_HOURS
        },
        "hit_rate": {
            "threshold": threshold, "hits": hits, "total": len(values),
            "rate": round(hits / len(values), 3) if values else 0.0,
            "top_decile_share": top_share,
        },
        "velocity_24_48_median": (round(statistics.median(velocities), 3)
                                  if velocities else None),
        "subscribers": {"current": subscribers, "change_7d": subs_7d,
                        "per_1k_views_7d": per_1k},
        "subscriber_history": history,
        "ypp": {
            "subscribers": {"current": subscribers, "target": YPP_TARGETS["subscribers"],
                            "pct": _pct(subscribers, YPP_TARGETS["subscribers"])},
            "watch_hours": {
                "upper_bound": watch_upper, "actual": None,
                "target": YPP_TARGETS["watch_hours"],
                "pct_upper": _pct(watch_upper, YPP_TARGETS["watch_hours"]),
                "note": "Gerçek izlenme saati Studio verisi gerektirir (P1); "
                        "üst sınır = görüntülenme × video süresi.",
            },
            "shorts_views_90d": {
                "current": shorts_90d, "target": YPP_TARGETS["shorts_views_90d"],
                "pct": _pct(shorts_90d, YPP_TARGETS["shorts_views_90d"]),
            },
        },
        "rows": rows[:60],
    }
    if persist:
        _write_growth_file(result)
    return result


def growth_context():
    """CEO/Telegram için dosyadan okunan salt-okunur özet (ağ isteği yapmaz)."""
    data = _read_growth_file()
    if not data:
        return None
    return {
        "generated_at": data.get("generated_at"),
        "hit_rate": data.get("hit_rate"),
        "windowed_median": data.get("windowed_median"),
        "velocity_24_48_median": data.get("velocity_24_48_median"),
        "subscribers": data.get("subscribers"),
        "ypp": data.get("ypp"),
    }


def growth_report_text():
    """Telegram /buyume — tüm sayılar growth_metrics.json'dan (uydurma yok)."""
    data = growth_context()
    if not data:
        return ("📈 <b>Büyüme metrikleri</b>\n"
                "Henüz veri yok — günlük analiz çalıştığında üretilecek.")
    hit = data.get("hit_rate") or {}
    med = data.get("windowed_median") or {}
    subs = data.get("subscribers") or {}
    ypp = data.get("ypp") or {}
    lines = ["📈 <b>Büyüme metrikleri</b>"]
    lines.append(
        f"Sabit pencere medyan: 24s {med.get('24h')} · 48s {med.get('48h')} · 7g {med.get('7d')}"
    )
    lines.append(
        f"Hit oranı (≥3× medyan): {hit.get('hits')}/{hit.get('total')} "
        f"(%{round(100 * (hit.get('rate') or 0), 1)}) · "
        f"üst %10 payı %{round(100 * (hit.get('top_decile_share') or 0), 1)}"
    )
    lines.append(f"Velocity (24s/48s): {data.get('velocity_24_48_median')}")
    lines.append(
        f"Abone: {subs.get('current')} (7g {subs.get('change_7d')} · "
        f"1k görüntüleme başına {subs.get('per_1k_views_7d')})"
    )
    sh = ypp.get("shorts_views_90d") or {}
    su = ypp.get("subscribers") or {}
    wh = ypp.get("watch_hours") or {}
    lines.append(
        f"YPP: abone %{su.get('pct')} · Shorts 90g %{sh.get('pct')} · "
        f"izlenme saati üst sınır {wh.get('upper_bound')}s (gerçek: Studio gerekir)"
    )
    lines.append(f"⏱ {data.get('generated_at')}")
    return "\n".join(lines)


def build_snapshot(limit=30):
    """Compact, model-friendly history with real view counts when available."""
    views = _views_from_pages(limit)
    records = intelligence.load_registry()[:limit]
    rows = []
    for record in records:
        url = (record.get("upload") or {}).get("url") or ""
        match = re.search(r"([\w-]{11})", url)
        video_id = match.group(1) if match else ""
        direction = record.get("creative_direction") or {}
        rows.append({
            "filename": record.get("filename"),
            "topic": record.get("topic"),
            # ID alanlarını kullan (Türkçe görünen adlar ağırlık anahtarı olamaz).
            "hook": direction.get("hook_id") or direction.get("hook"),
            "niche": direction.get("niche_id") or direction.get("niche"),
            "storyline": direction.get("storyline"),
            "privacy": (record.get("upload") or {}).get("privacy"),
            "views": views.get(video_id),
            "originality": ((record.get("originality") or {}).get("worst") or {}).get("similarity"),
            "llm": (record.get("script_source") or {}).get("model"),
            "published_at": (record.get("upload") or {}).get("uploaded_at"),
        })
    return {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "channel_id": CHANNEL_ID,
            "videos_analyzed": len(rows),
            "view_data_available": bool(views),
            "rows": rows}


def _prompt(snapshot, playbook, growth=None):
    produced = [
        (row.get("topic") or "").strip()
        for row in snapshot.get("rows", [])
        if (row.get("topic") or "").strip()
    ]
    growth_block = ""
    if growth:
        growth_block = (
            "\nGrowth metrics (computed from real data — NEVER invent or recompute numbers):\n"
            + json.dumps(growth, ensure_ascii=False) + "\n"
        )
    return f"""
You are the weekly strategist of an English-language YouTube Shorts channel.

LANGUAGE RULE (critical):
- ALL analytical text MUST be written in TURKISH: "summary", every "why" field,
  and every "recommendations" item.
- ONLY "next_topics[].topic" MUST be an English, catchy YouTube Shorts title.

Here is the COMPLETE production history of this channel (JSON):
{json.dumps(snapshot, ensure_ascii=False)[:12000]}

ALREADY PRODUCED TOPICS — never repeat, reword, sequel or make a close variant of these:
{json.dumps(produced, ensure_ascii=False)}

Here is the current viral playbook configuration:
{json.dumps({
    "hooks": [h["id"] for h in playbook["hook_archetypes"]],
    "niches": [n["id"] for n in playbook["niches"]],
    "storylines": [s["id"] for s in playbook["storylines"]],
}, ensure_ascii=False)}

{growth_block}
Note: 'originality' is the worst 3-gram similarity to any older script — LOWER is better
(0.0 means fully original). 'views' is the 48h-after-publish view count when that fixed
window is available (age-normalized); never compare raw cumulative views of videos with
different ages. 'hit_rate' counts videos at >=3x the channel median — the goal is to raise
this rate, not the median. Do NOT invent or recalculate any number above.

Analyze it and return ONLY strict JSON with this shape:
{{
  "summary": "2-3 Türkçe cümle: ne işe yarıyor, ne işe yaramıyor",
  "top_hooks": [{{"id": "hook_id", "why": "kısa Türkçe gerekçe"}}],
  "weak_hooks": [{{"id": "hook_id", "why": "kısa Türkçe gerekçe"}}],
  "top_niches": [{{"id": "niche_id", "why": "kısa Türkçe gerekçe"}}],
  "weak_niches": [{{"id": "niche_id", "why": "kısa Türkçe gerekçe"}}],
  "recommendations": ["kısa ve uygulanabilir Türkçe öneri"],
  "next_topics": [
     {{"topic": "English Shorts title", "hook": "hook_id",
       "niche": "niche_id", "why": "Türkçe: mevcut videolardan nasıl farklı olduğunu açıkla"}}
  ]
}}

Rules:
- Use only hook/niche IDs that exist in the playbook lists above.
- If view counts are missing, reason from structure/originality and say so in TURKISH in summary.
- Give 6 candidate next topics in English. Each must introduce a NEW core subject or
  a NEW core question — not a paraphrase, sequel, or near-duplicate of ALREADY PRODUCED
  TOPICS. Change the entity or the angle, not merely the wording.
- Every "why" and every recommendation is Turkish. Only "topic" is English.
""".strip()


def _load_weights():
    if not os.path.exists(WEIGHTS_FILE):
        return {"hooks": {}, "niches": {}}
    try:
        with open(WEIGHTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {"hooks": data.get("hooks", {}), "niches": data.get("niches", {})}
    except (OSError, json.JSONDecodeError):
        return {"hooks": {}, "niches": {}}


def _save_weights(weights, note=""):
    data = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "note": note or "İzlenme verisine göre EMA ile güncellendi (LLM yorumu ayrı)",
        "hooks": weights.get("hooks", {}),
        "niches": weights.get("niches", {}),
    }
    with open(WEIGHTS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _ema_update(old, ratio, alpha=0.3, lo=0.3, hi=3.0):
    """Kademeli ağırlık: eski ağırlık + yeni izlenme oranı (üstel hareketli ortalama)."""
    base = float(old or 1.0)
    new = base * (1 - alpha) + max(0.1, min(3.0, ratio)) * alpha
    return round(max(lo, min(hi, new)), 3)


def quick_update(telegram_notify=True):
    """Günlük mikro-analiz: son videoların izlenmesine göre ağırlıkları EMA ile günceller.

    LLM kullanılmaz — sayıları kod hesaplar (subjektif karar yok).

    ÖNEMLİ: kümülatif görüntülenme kullanılmaz — 2 saatlik video ile 3 günlük
    video kıyaslanamaz. Yayından 48 saat sonraki gerçek ölçüm kullanılır.
    """
    growth = growth_metrics()
    snapshot = build_snapshot(limit=10)
    windowed = {r.get("filename"): r.get("views_48h")
                for r in growth.get("rows", [])}
    rows = [r for r in snapshot.get("rows", [])
            if windowed.get(r.get("filename")) is not None]
    windowed_used = bool(rows)
    if not rows:
        # Sabit pencere verisi yoksa eski davranış — ama sonuç açıkça işaretlenir.
        rows = [r for r in snapshot.get("rows", []) if r.get("views") is not None]
    else:
        for row in rows:
            row["views"] = windowed[row["filename"]]
    if not rows:
        return {"ok": False, "reason": "yeni izlenme verisi yok"}

    values = [int(r["views"]) for r in rows]
    median = sorted(values)[len(values) // 2] or 1

    weights = _load_weights()
    changes = []
    for row in rows:
        ratio = int(row["views"]) / median
        for key in ("hook", "niche"):
            ident = row.get(key)
            if not ident:
                continue
            bucket = "hooks" if key == "hook" else "niches"
            old = weights[bucket].get(ident, 1.0)
            new = _ema_update(old, ratio)
            if abs(new - float(old)) > 0.01:
                weights[bucket][ident] = new
                changes.append({"id": ident, "type": key, "from": old,
                                "to": new, "views": row["views"]})

    note = ("Günlük mikro-analiz (48s sabit pencere, EMA alpha=0.3)" if windowed_used
            else "Günlük mikro-analiz (kümülatif izlenme — sabit pencere verisi yok)")
    _save_weights(weights, note)
    result = {"ok": True, "videos": len(rows), "median": median,
              "windowed": windowed_used, "growth": growth_context(),
              "changes": changes[:10], "weights": weights}

    if telegram_notify and changes:
        try:
            from modules import telegram
            top = sorted(changes, key=lambda c: abs(c["to"] - c["from"]), reverse=True)[:3]
            label = "48s sabit pencere" if windowed_used else "kümülatif izlenme"
            lines = [f"🧠 <b>Günlük öğrenme</b> (gerçek izlenme, {label})"]
            for c in top:
                arrow = "↑" if c["to"] > c["from"] else "↓"
                lines.append(f"  {c['id']}: {c['from']} → {c['to']} {arrow} ({c['views']} izlenme)")
            telegram.send_text("\n".join(lines), chat_id=int(telegram.config()["chat"]))
        except Exception:
            pass
    return result


def run_report():
    """Generate and persist the weekly report + playbook weights."""
    playbook = intelligence.load_playbook()
    snapshot = build_snapshot()
    if not snapshot["rows"]:
        return {"ok": False, "reason": "no production history yet"}
    growth = growth_metrics()

    prompt = _prompt(snapshot, playbook, growth)
    try:
        report, response = llm.ask_json(task="analyst", prompt=prompt, temperature=0.3)
    except Exception as e:
        return {"ok": False, "reason": str(e)[:200]}

    report["generated_at"] = snapshot["generated_at"]
    report["model"] = response.model
    report["snapshot"] = snapshot
    report["growth"] = growth_context()
    report["language"] = {
        "analysis": ANALYSIS_LANGUAGE,
        "topic_titles": TOPIC_TITLE_LANGUAGE,
    }

    # İngilizce başlıklar üretilmiş videolara benzememeli: model 6 aday verir,
    # biz geçmişteki konularla sözcük benzerliği yüksek olanları eleyelim.
    produced_topics = [
        (row.get("topic") or "").strip()
        for row in snapshot.get("rows", [])
        if (row.get("topic") or "").strip()
    ]
    fresh_topics = []
    for item in report.get("next_topics", []):
        title = (item.get("topic") or "").strip()
        if not title:
            continue
        worst = max((intelligence.topic_similarity(title, old) for old in produced_topics), default=0.0)
        if worst >= 0.4:
            print(f"   ♻️ Öneri atlandı (eski videoya benziyor, {worst:.2f}): {title}")
            continue
        item["topic"] = title
        item["novelty"] = round(1.0 - worst, 2)
        fresh_topics.append(item)
    report["next_topics"] = fresh_topics[:3]

    # Kanal içeriğiyle eşleşen güncel trend sinyalleri (sayıları kod üretir).
    try:
        from modules import channel_fit

        ranked = channel_fit.rank(limit=3)
        report["channel_fit"] = ranked
        channel_fit.save_suggestions(ranked)
    except Exception:
        report["channel_fit"] = []

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    try:
        history = []
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                history = json.load(f)
        history.insert(0, {k: report.get(k) for k in
                           ("generated_at", "model", "summary", "recommendations")})
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history[:20], f, ensure_ascii=False, indent=2)
    except (json.JSONDecodeError, OSError):
        pass

    # LLM sayıları belirlemez — sadece hangi hook/niche'ın iyi/kötü olduğunu yorumlar.
    # Ağırlıklar mevcut değerlerin ÜSTÜNE EMA ile uygulanır (birikerek öğrenir).
    weights = _load_weights()
    for item in report.get("top_hooks", []):
        ident = item.get("id")
        if ident:
            weights["hooks"][ident] = _ema_update(weights["hooks"].get(ident, 1.0), 2.0)
    for item in report.get("weak_hooks", []):
        ident = item.get("id")
        if ident:
            weights["hooks"][ident] = _ema_update(weights["hooks"].get(ident, 1.0), 0.4)
    for item in report.get("top_niches", []):
        ident = item.get("id")
        if ident:
            weights["niches"][ident] = _ema_update(weights["niches"].get(ident, 1.0), 2.0)
    for item in report.get("weak_niches", []):
        ident = item.get("id")
        if ident:
            weights["niches"][ident] = _ema_update(weights["niches"].get(ident, 1.0), 0.4)
    _save_weights(weights, "Haftalık rapor + günlük EMA birikimi")

    # LLM'in gerçek konu önerileri üretime bağlansın (scheduler bunları öncelikli kullanır).
    suggestions = {
        "generated_at": report["generated_at"],
        "model": response.model,
        "topics": report.get("next_topics", []),
        "channel_fit": report.get("channel_fit", []),
        "view_data_available": snapshot.get("view_data_available"),
    }
    with open(SUGGESTIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(suggestions, f, ensure_ascii=False, indent=2)

    report["weights_written"] = weights
    return {"ok": True, "model": response.model, "report": REPORT_FILE,
            "weights": WEIGHTS_FILE, "suggestions": SUGGESTIONS_FILE,
            "summary": report.get("summary", "")[:300]}


def latest_report():
    if not os.path.exists(REPORT_FILE):
        return None
    try:
        with open(REPORT_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
