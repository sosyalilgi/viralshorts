"""YouTube Shorts trend radarı — SADECE METADATA (video indirilmez).

Viral videoyu izlemek/kopyalamak için değil; "hangi konu şu an patlıyor" sorusunu
cevaplamak için kullanılır. Mod A'nın ilk katmanı.

Kaynak: YouTube arama sayfasındaki ytInitialData JSON'u (ek API key gerekmez).
Çıktı: intelligence/trend_candidates.json + Telegram/açıklama için report_text().
"""

import json
import math
import os
import re
import time
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

from modules import intelligence

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
CANDIDATES_FILE = os.path.join(PROJECT_ROOT, "intelligence", "trend_candidates.json")

DEFAULT_NICHES = [
    "ancient shorts", "weird facts shorts", "history shorts", "ocean shorts",
    "animal shorts", "space shorts", "invention shorts", "food history shorts",
]


def config():
    def num(name, default, cast=int):
        try:
            return cast((os.getenv(name) or "").strip())
        except (TypeError, ValueError):
            return default

    raw = os.getenv("TREND_NICHE_ALLOWLIST") or ""
    niches = [x.strip() for x in raw.split(",") if x.strip()] or DEFAULT_NICHES
    return {
        "enabled": (os.getenv("TREND_ENABLED") or "true").lower() not in ("0", "false", "no"),
        "min_views": num("TREND_MIN_VIEWS", 1000),
        "min_velocity": num("TREND_MIN_VELOCITY", 10, float),
        "max_age_hours": num("TREND_MAX_AGE_HOURS", 168),
        "niches": niches,
        "evergreen": (os.getenv("TREND_EVERGREEN_FALLBACK") or "true").lower() not in ("0", "false", "no"),
    }


def _parse_count(text):
    """'1,2 Mn görüntüleme' / '12K views' / '985' -> int."""
    if not text:
        return None
    text = str(text).lower().replace("\xa0", " ")
    multiplier = 1
    if re.search(r"\b(mn|m|milyon|million)\b", text):
        multiplier = 1_000_000
    elif re.search(r"\b(b|mr|milyar|billion)\b", text):
        multiplier = 1_000_000_000
    elif re.search(r"\b(bin|k|thousand)\b", text):
        multiplier = 1_000
    match = re.search(r"([\d.,]+)", text)
    if not match:
        return None
    raw = match.group(1)
    if not re.search(r"\d", raw):
        return None
    value = float(raw.replace(".", "").replace(",", ".")) if raw.count(",") == 1 else float(raw.replace(",", ""))
    return int(value * multiplier)


def _parse_age_hours(text):
    """'3 gün önce' / '5 hours ago' / '20 dakika önce' -> saat."""
    if not text:
        return None
    low = str(text).lower()
    match = re.search(r"(\d+[\d.,]*)\s*(saniye|dakika|saat|gün|hafta|ay|second|minute|hour|day|week|month)", low)
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    unit = match.group(2)
    if unit.startswith(("saniye", "second")):
        return value / 3600
    if unit.startswith(("dakika", "minute")):
        return value / 60
    if unit.startswith(("saat", "hour")):
        return value
    if unit.startswith(("gün", "day")):
        return value * 24
    if unit.startswith(("hafta", "week")):
        return value * 24 * 7
    if unit.startswith(("ay", "month")):
        return value * 24 * 30
    return None


def _parse_duration(text):
    if not text:
        return None
    parts = [int(x) for x in re.findall(r"\d+", str(text))]
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return parts[0] * 60 + parts[1]


def _walk(node, out):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("videoRenderer", "reelItemRenderer", "shortsLockupViewModel"):
                out.append(value)
            _walk(value, out)
    elif isinstance(node, list):
        for item in node:
            _walk(item, out)


def _extract(item):
    video_id = item.get("videoId") or ""
    acc = str(item.get("accessibilityText") or "")
    if not video_id:
        # Yeni Shorts arama yapısı: shortsLockupViewModel.entityId
        entity = str(item.get("entityId") or "")
        match = re.search(r"shorts-shelf-item-([\w-]{11})", entity)
        if match:
            video_id = match.group(1)
        else:
            tap = item.get("onTap") or {}
            command = (tap.get("innertubeCommand") or {}).get("reelWatchEndpoint") or {}
            video_id = command.get("videoId") or ""
    if not video_id:
        return None

    # accessibilityText: "Başlık, 143 million views - play Short"
    if acc:
        match = re.search(r",\s*([\d.,]+\s*\w+)\s*(?:views?|görüntüleme)", acc, re.I)
        acc_title = acc[:match.start()] if match else acc.split(", play")[0]
        acc_views = _parse_count(match.group(1)) if match else None
    else:
        acc_title, acc_views = "", None

    title = ""
    title_obj = item.get("title") or {}
    if isinstance(title_obj, dict):
        title = (title_obj.get("simpleText") or "")
        if not title:
            runs = title_obj.get("runs") or []
            title = "".join(r.get("text", "") for r in runs)
    if not title:
        meta = ((item.get("metadata") or {}).get("lockupMetadataViewModel") or {})
        title_obj = meta.get("title") or {}
        title = title_obj.get("content", "") if isinstance(title_obj, dict) else ""
    if not title:
        title = acc_title

    views = _parse_count(
        (item.get("viewCountText") or {}).get("simpleText")
        or (item.get("viewCountText") or {}).get("accessibleText")
    )
    if views is None:
        meta = ((item.get("metadata") or {}).get("lockupMetadataViewModel") or {})
        views = _parse_count((meta.get("metadata") or {}).get("viewCountText"))
    if views is None:
        views = acc_views

    age_text = ((item.get("publishedTimeText") or {}).get("simpleText")
                or (item.get("publishedTimeText") or {}).get("accessibleText"))
    age_hours = _parse_age_hours(age_text)
    duration = _parse_duration((item.get("lengthText") or {}).get("simpleText"))

    channel = ""
    owner = item.get("ownerText") or {}
    runs = owner.get("runs") or [] if isinstance(owner, dict) else []
    if runs:
        channel = runs[0].get("text", "")

    return {
        "video_id": video_id,
        "title": str(title or "").strip(),
        "views": views,
        "age_hours": age_hours,
        "duration_sec": duration,
        "channel": channel,
        "url": f"https://www.youtube.com/shorts/{video_id}",
    }


def _fetch_age_hours(video_id):
    """Yeni Shorts arama sonucunda tarih yok — watch sayfasından oku."""
    try:
        response = requests.get(
            "https://www.youtube.com/watch", params={"v": video_id}, timeout=12,
            headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9"},
        )
        for pattern in (r'"uploadDate":"([^"]+)"', r'"publishDate":"([^"]+)"'):
            match = re.search(pattern, response.text)
            if match:
                published = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
                return max(0.1, (datetime.now(timezone.utc) - published).total_seconds() / 3600)
    except Exception:
        pass
    return None


def _search(query):
    url = "https://www.youtube.com/results"
    try:
        response = requests.get(
            url, params={"search_query": query,
                         "sp": os.getenv("TREND_SEARCH_SP", "EgQIAxAB")}, timeout=20,
            headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9"},
        )
        if response.status_code != 200:
            return []
        match = re.search(r"var ytInitialData = (\{.*?\});</script>", response.text)
        if not match:
            return []
        data = json.loads(match.group(1))
    except Exception:
        return []
    found = []
    _walk(data, found)
    seen = set()
    rows = []
    for item in found:
        row = _extract(item)
        if row and row["video_id"] not in seen:
            seen.add(row["video_id"])
            rows.append(row)
    return rows


def discover():
    cfg = config()
    if not cfg["enabled"]:
        return {"ok": False, "reason": "TREND_ENABLED=false"}
    rows = []
    for niche in cfg["niches"]:
        rows.extend(_search(niche if "short" in niche.lower() else f"{niche} shorts"))
        time.sleep(0.4)

    # Mevcut registry ile aynı konuyu tekrar üretme
    try:
        produced = [(r.get("topic") or "") for r in intelligence.load_registry()]
    except Exception:
        produced = []

    unique = {}
    for row in rows:
        existing = unique.get(row["video_id"])
        if existing and (existing.get("views") or 0) >= (row.get("views") or 0):
            continue
        unique[row["video_id"]] = row

    # Shorts arama kartlarında yayın tarihi yok: ilk 15 aday için watch sayfasından al.
    if not any(row.get("age_hours") for row in unique.values()):
        top = sorted(unique.values(), key=lambda r: -(r.get("views") or 0))[:15]
        for row in top:
            row["age_hours"] = _fetch_age_hours(row["video_id"])
            time.sleep(0.2)

    scored = []
    for row in unique.values():
        views, age = row.get("views"), row.get("age_hours")
        if not views or not age or age <= 0:
            continue
        if views < cfg["min_views"] or age > cfg["max_age_hours"]:
            continue
        if row.get("duration_sec") and row["duration_sec"] > 60:
            continue
        velocity = views / max(1.0, age)
        if velocity < cfg["min_velocity"]:
            continue
        similar = max((intelligence.topic_similarity(row["title"], old) for old in produced),
                      default=0.0)
        if similar >= 0.55:
            continue
        score = round(0.45 * math.log10(views) + 0.35 * math.log10(velocity) + 0.20, 3)
        row["velocity"] = round(velocity, 1)
        row["score"] = score
        row["similarity"] = round(similar, 2)
        scored.append(row)

    scored.sort(key=lambda r: -r["score"])

    # Aynı seri/tek bir kanal trendi tek sıraya yayılmasın — çeşitlilik koru.
    diversified = []
    for row in scored:
        if any(intelligence.topic_similarity(row["title"], picked["title"]) >= 0.5
               for picked in diversified):
            continue
        diversified.append(row)
        if len(diversified) == 10:
            break

    result = {
        "ok": True,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "config": cfg,
        "candidates": diversified,
        "evergreen_fallback": cfg["evergreen"],
        "note": "Sinyal amaçlıdır. Kaynak video indirilmez; başlık kopyalanmaz.",
    }
    try:
        os.makedirs(os.path.dirname(CANDIDATES_FILE), exist_ok=True)
        with open(CANDIDATES_FILE, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
    except OSError:
        pass
    return result


def report_text():
    try:
        with open(CANDIDATES_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return "📈 <b>Trend radarı</b>\nHenüz tarama yok — <code>--discover</code> çalıştır."
    lines = ["📈 <b>Trend radarı</b> (sinyal, kaynak indirilmez)"]
    for row in (data.get("candidates") or [])[:5]:
        lines.append(
            f"  {row['score']} · {row['title'][:70]} · "
            f"{row['views']:,} view / {row['velocity']:,.0f} sn"
        )
    if not data.get("candidates"):
        lines.append("  Eşik geçen trend yok — evergreen konu kullanılacak.")
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Shorts trend radarı")
    parser.add_argument("--discover", action="store_true", help="Tara ve kaydet")
    parser.add_argument("--report", action="store_true", help="Telegram metni")
    args = parser.parse_args()
    if args.discover:
        print(json.dumps(discover(), ensure_ascii=False, indent=2)[:8000])
    if args.report or not (args.discover or args.report):
        print(report_text())
