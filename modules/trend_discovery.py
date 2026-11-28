"""YouTube Shorts trend radarı — SADECE METADATA (video indirilmez).

Viral videoyu izlemek/kopyalamak için değil; "hangi konu şu an patlıyor" sorusunu
cevaplamak için kullanılır. Mod A'nın ilk katmanı.

Kaynak: resmî YouTube Data API v3 — search.list + videos.list. YouTube arama
sayfasını otomatik okumak (HTML scraping) ToS açısından riskli olduğu için
kaldırıldı. API key sadece herkese açık metadata için kullanılır; video indirilmez,
başlık kopyalanmaz, transcript okunmaz.

Kota: 1 niche = 1 search.list (günlük 100 çağrı) + 1 videos.list (10.000 unit
havuzundan 1 unit/50 video). Varsayılan 8 niche ≈ 16 çağrı/gün.

Çıktı: intelligence/trend_candidates.json + Telegram/açıklama için report_text().
"""

import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv

from modules import intelligence

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
CANDIDATES_FILE = os.path.join(PROJECT_ROOT, "intelligence", "trend_candidates.json")
API_BASE = "https://www.googleapis.com/youtube/v3"

DEFAULT_NICHES = [
    "ancient shorts", "weird facts shorts", "history shorts", "ocean shorts",
    "animal shorts", "space shorts", "invention shorts", "food history shorts",
]

_api_error = ""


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
        "api_key": (os.getenv("YOUTUBE_API_KEY") or os.getenv("YOUTUBE_DATA_API_KEY") or "").strip(),
        "min_views": num("TREND_MIN_VIEWS", 1000),
        "min_velocity": num("TREND_MIN_VELOCITY", 10, float),
        "max_age_hours": num("TREND_MAX_AGE_HOURS", 168),
        "niches": niches,
        "evergreen": (os.getenv("TREND_EVERGREEN_FALLBACK") or "true").lower() not in ("0", "false", "no"),
    }


def _duration_seconds(value):
    """ISO 8601 süre (PT1M30S) -> saniye."""
    match = re.search(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", str(value or ""))
    if not match:
        return None
    hours, minutes, seconds = (int(x or 0) for x in match.groups())
    return hours * 3600 + minutes * 60 + seconds or None


def _age_hours(published_at):
    """RFC 3339 yayın tarihi -> şimdiye kadar geçen saat."""
    try:
        published = datetime.fromisoformat(str(published_at).replace("Z", "+00:00"))
        return max(0.1, (datetime.now(timezone.utc) - published).total_seconds() / 3600)
    except (TypeError, ValueError):
        return None


def _api_get(path, params):
    """Resmî API'den JSON döndürür; hata durumunda None (asla HTML scraping yapmaz)."""
    global _api_error
    try:
        response = requests.get(f"{API_BASE}/{path}", params=params, timeout=20,
                                headers={"Accept": "application/json"})
        if response.status_code == 200:
            return response.json()
        try:
            reason = (response.json().get("error") or {}).get("message", "")
        except ValueError:
            reason = response.text[:120]
        _api_error = f"{path} → HTTP {response.status_code}: {reason[:160]}"
    except Exception as exc:
        _api_error = f"{path} → {type(exc).__name__}: {exc}"[:200]
    print(f"⚠️ YouTube Data API: {_api_error}")
    return None


def _search(api_key, query, published_after):
    """search.list — yalnızca video id'leri; skor için detaylar videos.list'ten."""
    data = _api_get("search", {
        "part": "snippet",
        "q": query,
        "type": "video",
        "videoDuration": "short",
        "order": "viewCount",
        "publishedAfter": published_after,
        "maxResults": 50,
        "key": api_key,
    })
    if not data:
        return None
    return [item["id"]["videoId"] for item in data.get("items", [])
            if (item.get("id") or {}).get("videoId")]


def _details(api_key, video_ids):
    """videos.list — görüntülenme, yayın tarihi ve süre (metadata)."""
    rows = []
    for start in range(0, len(video_ids), 50):
        chunk = video_ids[start:start + 50]
        data = _api_get("videos", {
            "part": "snippet,statistics,contentDetails",
            "id": ",".join(chunk),
            "maxResults": 50,
            "key": api_key,
        })
        if not data:
            continue
        for item in data.get("items", []):
            video_id = item.get("id") or ""
            snippet = item.get("snippet") or {}
            stats = item.get("statistics") or {}
            details = item.get("contentDetails") or {}
            try:
                views = int(stats.get("viewCount") or 0)
            except (TypeError, ValueError):
                views = 0
            rows.append({
                "video_id": video_id,
                "title": str(snippet.get("title") or "").strip(),
                "views": views,
                "age_hours": _age_hours(snippet.get("publishedAt")),
                "duration_sec": _duration_seconds(details.get("duration")),
                "channel": str(snippet.get("channelTitle") or ""),
                "url": f"https://www.youtube.com/shorts/{video_id}",
            })
    return rows


def _save(result):
    try:
        os.makedirs(os.path.dirname(CANDIDATES_FILE), exist_ok=True)
        with open(CANDIDATES_FILE, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
    except OSError:
        pass
    return result


def discover():
    cfg = config()
    if not cfg["enabled"]:
        return _save({"ok": False, "reason": "TREND_ENABLED=false", "candidates": []})
    if not cfg["api_key"]:
        return _save({
            "ok": False,
            "reason": "YOUTUBE_API_KEY is not set — trend radar kapalı, evergreen fallback kullanılacak.",
            "candidates": [],
        })

    published_after = (
        datetime.now(timezone.utc) - timedelta(hours=cfg["max_age_hours"])
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    rows = []
    for niche in cfg["niches"]:
        query = niche if "short" in niche.lower() else f"{niche} shorts"
        ids = _search(cfg["api_key"], query, published_after)
        if ids:
            rows.extend(_details(cfg["api_key"], ids))
        time.sleep(0.2)

    if not rows:
        reason = _api_error or "YouTube Data API'den trend verisi gelmedi."
        return _save({"ok": False, "reason": reason, "candidates": []})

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

    # API key asla sonuç dosyasına / log'a / Telegram'a yazılmaz.
    safe_config = {k: v for k, v in cfg.items() if k != "api_key"}
    return _save({
        "ok": True,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": "youtube_data_api_v3",
        "config": safe_config,
        "candidates": diversified,
        "evergreen_fallback": cfg["evergreen"],
        "note": "Sinyal amaçlıdır. Kaynak video indirilmez; başlık kopyalanmaz.",
    })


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
        lines.append(f"  {data.get('reason') or 'Eşik geçen trend yok — evergreen konu kullanılacak.'}")
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Shorts trend radarı (resmî YouTube Data API)")
    parser.add_argument("--discover", action="store_true", help="Tara ve kaydet")
    parser.add_argument("--report", action="store_true", help="Telegram metni")
    args = parser.parse_args()
    if args.discover:
        print(json.dumps(discover(), ensure_ascii=False, indent=2)[:8000])
    if args.report or not (args.discover or args.report):
        print(report_text())
