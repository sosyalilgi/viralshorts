"""YouTube Studio -> gerçek kitle coğrafyası ve veriye dayalı slot önerisi.

Firefox oturumu (storage/firefox_profile) ile Studio Analytics "Kitle" sekmesi
okunur; `Popüler olduğu bölgeler` listesi ve ısı haritası durumu kaydedilir.
Sayıların tamamı Studio'dan gelir — LLM yorum yazmaz, tahmin üretmez.

Otomatik pipeline içinde çağrılmaz: Firefox profili yükleme ile çakışmaması
için sadece CLI ile çalıştırılır:

    python -m modules.studio_analytics --refresh
    python -m modules.studio_analytics --report
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GEO_FILE = os.path.join(PROJECT_ROOT, "intelligence", "geography.json")
ADVICE_FILE = os.path.join(PROJECT_ROOT, "intelligence", "slot_recommendation.json")
CHANNEL_ID = (os.getenv("YOUTUBE_CHANNEL_ID") or "").strip()

# Ülke adı -> IANA timezone (Türkçe ve İngilizce Studio etiketleri).
REGION_TZ = {
    "amerika birleşik devletleri": "America/New_York", "united states": "America/New_York", "abd": "America/New_York",
    "hindistan": "Asia/Kolkata", "india": "Asia/Kolkata",
    "sri lanka": "Asia/Colombo", "seylan": "Asia/Colombo",
    "türkiye": "Europe/Istanbul", "turkey": "Europe/Istanbul",
    "birleşik krallık": "Europe/London", "united kingdom": "Europe/London", "uk": "Europe/London",
    "almanya": "Europe/Berlin", "germany": "Europe/Berlin",
    "brezilya": "America/Sao_Paulo", "brazil": "America/Sao_Paulo",
    "japonya": "Asia/Tokyo", "japan": "Asia/Tokyo",
    "endonezya": "Asia/Jakarta", "indonesia": "Asia/Jakarta",
    "filipinler": "Asia/Manila", "philippines": "Asia/Manila",
    "kanada": "America/Toronto", "canada": "America/Toronto",
    "avustralya": "Australia/Sydney", "australia": "Australia/Sydney",
    "fransa": "Europe/Paris", "france": "Europe/Paris",
    "meksika": "America/Mexico_City", "mexico": "America/Mexico_City",
    "nijerya": "Africa/Lagos", "nigeria": "Africa/Lagos",
    "pakistan": "Asia/Karachi", "mısır": "Africa/Cairo", "egypt": "Africa/Cairo",
    "güney afrika": "Africa/Johannesburg", "south africa": "Africa/Johannesburg",
    "singapur": "Asia/Singapore", "singapore": "Asia/Singapore",
    "malezya": "Asia/Kuala_Lumpur", "malaysia": "Asia/Kuala_Lumpur",
    "ispanya": "Europe/Madrid", "spain": "Europe/Madrid",
    "italya": "Europe/Rome", "italy": "Europe/Rome",
    "hollanda": "Europe/Amsterdam", "netherlands": "Europe/Amsterdam",
    "polonya": "Europe/Warsaw", "poland": "Europe/Warsaw",
    "rusya": "Europe/Moscow", "russia": "Europe/Moscow",
    "ukrayna": "Europe/Kyiv", "ukraine": "Europe/Kyiv",
    "arjantin": "America/Argentina/Buenos_Aires", "argentina": "America/Argentina/Buenos_Aires",
    "kolombiya": "America/Bogota", "colombia": "America/Bogota",
    "şili": "America/Santiago", "chile": "America/Santiago",
    "peru": "America/Lima", "tayland": "Asia/Bangkok", "thailand": "Asia/Bangkok",
    "vietnam": "Asia/Ho_Chi_Minh", "güney kore": "Asia/Seoul", "south korea": "Asia/Seoul",
    "tayvan": "Asia/Taipei", "taiwan": "Asia/Taipei",
    "yeni Zelanda": "Pacific/Auckland", "new zealand": "Pacific/Auckland",
}

# FeedHive (8K Short, 2026): 08-12 ve 14-16 yerel saat en iyi; gece en kötü.
# YouTube'un 1-2 saat önce yayın kuralıyla birleştirildi.
GOOD_LOCAL_HOURS = set(range(7, 13)) | set(range(13, 17)) | {17, 18, 19}

_WALK_JS = r"""
function walk(root, out) {
  try {
    if (root.shadowRoot) walk(root.shadowRoot, out);
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) walk(el.shadowRoot, out);
      if (el.children.length === 0 && el.textContent) out.push(el.textContent.trim());
    }
  } catch (e) {}
}
const out = []; walk(document, out);
return out.filter(t => t && t.length < 120).join('\n');
"""

_CLICK_JS = r"""
function deep(root) {
  let all = [];
  try {
    if (root.shadowRoot) all = all.concat(deep(root.shadowRoot));
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) all = all.concat(deep(el.shadowRoot));
      all.push(el);
    }
  } catch (e) {}
  return all;
}
const target = deep(document).find(
  e => e.textContent && e.textContent.trim() === arguments[0] && e.children.length === 0
);
if (target) { target.click(); return true; }
return false;
"""


def _read(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def _write(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(temp, path)
    except OSError:
        pass


def _pct(value):
    match = re.search(r"([\d.,]+)", str(value or ""))
    if not match:
        return None
    try:
        return float(match.group(1).replace(".", "").replace(",", "."))
    except ValueError:
        return None


def _parse_regions(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    starts = [i for i, line in enumerate(lines)
              if "Popüler olduğu bölgeler" in line or "Top geographies" in line]
    if not starts:
        return []
    start = starts[0]
    stop = len(lines)
    for i in range(start + 1, min(start + 40, len(lines))):
        if lines[i] in ("Yaş", "Age", "Cinsiyet", "Gender"):
            stop = i
            break
    regions = []
    for i in range(start + 1, stop - 1):
        share = _pct(lines[i + 1])
        name = lines[i]
        if share is None or not name or name.startswith("%"):
            continue
        if name in ("Tümü", "Shorts videoları", "All", "Shorts"):
            continue
        tz = REGION_TZ.get(name.lower())
        if tz:
            regions.append({"name": name, "share": round(share, 1), "tz": tz})
    return regions[:10]


def refresh():
    """Studio'yu Firefox oturumuyla açar ve coğrafyayı kaydeder."""
    try:
        from modules.browser_uploader import FirefoxBrowserUploader
    except Exception as exc:
        return {"ok": False, "reason": f"Firefox modülü yok: {exc}"}
    up = FirefoxBrowserUploader(headless=True)
    driver = up._driver()
    try:
        base = (f"https://studio.youtube.com/channel/{CHANNEL_ID}/analytics/hub_overview"
                if CHANNEL_ID else "https://studio.youtube.com/analytics/hub_overview")
        driver.get(base)
        time.sleep(10)
        driver.execute_script(_CLICK_JS, "Kitle")
        time.sleep(12)
        text = driver.execute_script(_WALK_JS) or ""
        regions = _parse_regions(text)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        heatmap = False
        for i, line in enumerate(lines):
            low = line.lower()
            if "aktif olduğu zamanlar" in low or "when your viewers are on youtube" in low:
                nearby = " ".join(lines[i + 1:i + 6])
                heatmap = ("Yeterli veri yok" not in nearby
                           and "Insufficient data" not in nearby)
                break
        data = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "window_days": 28,
            "regions": regions,
            "heatmap_available": bool(regions) and heatmap,
            "note": ("Isı haritası küçük kanalda boş; öneri ülke dağılımı + "
                     "08-12 / 14-16 yerel penceresinden hesaplanır."),
        }
        _write(GEO_FILE, data)
        return {"ok": bool(regions), "regions": regions,
                "heatmap_available": data["heatmap_available"],
                "reason": "" if regions else "Bölge listesi okunamadı"}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:200]}
    finally:
        try:
            driver.quit()
        except Exception:
            pass


def _offset_hours(tz_name):
    try:
        zone = ZoneInfo(tz_name)
        now = datetime.now(timezone.utc) + timedelta(days=1)
        return round(zone.utcoffset(now).total_seconds() / 3600, 2)
    except Exception:
        return 0.0


def recommend():
    """Coğrafya + yerel saat pencerelerinden 3 UTC slot önerir (yayın saati değişmez)."""
    geo = _read(GEO_FILE, {})
    regions = [r for r in geo.get("regions", []) if r.get("tz") and r.get("share")]
    if not regions:
        return {"ok": False, "reason": "Coğrafya verisi yok — önce --refresh"}
    scores = {}
    for hour in range(24):
        total = 0.0
        for region in regions:
            local = (hour + _offset_hours(region["tz"])) % 24
            base_hour = int(local)
            if (base_hour in GOOD_LOCAL_HOURS
                    or (local - base_hour >= 0.5 and base_hour + 1 in GOOD_LOCAL_HOURS)):
                total += float(region["share"])
        scores[hour] = round(total, 1)

    ranked = sorted(scores, key=lambda h: (-scores[h], h))
    chosen = []
    for hour in ranked:
        if all(min((hour - c) % 24, (c - hour) % 24) >= 2 for c in chosen):
            chosen.append(hour)
        if len(chosen) == 3:
            break

    current_raw = (os.getenv("SCHEDULE_TIMES") or "").split(",")
    current = [t.strip() for t in current_raw if t.strip()]
    advice = {
        "ok": True,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": GEO_FILE,
        "top_regions": regions[:5],
        "heatmap_available": geo.get("heatmap_available", False),
        "current_slots": current,
        "current_scores": [{"utc": value,
                            "score": scores.get(int(value.split(":")[0]), 0)}
                           for value in current if ":" in value],
        "recommended": [{"utc": f"{hour:02d}:00", "score": scores[hour]} for hour in chosen],
        "note": ("Saatler DEĞİŞTİRİLMEDİ; öneri rapordur. FeedHive 8K Short (2026): "
                 "yerel 08-12 ve 14-16'da +18/+24% 7. gün izlenme; gece en zayıf."),
    }
    _write(ADVICE_FILE, advice)
    return advice


def report_text():
    advice = _read(ADVICE_FILE, {})
    if not advice.get("ok"):
        return "🕐 <b>Yayın saati önerisi</b>\nVeri yok — önce <code>--refresh</code> çalıştır."
    lines = ["🕐 <b>Yayın saati önerisi</b> (gerçek kitle verisi)"]
    lines.append("Ülkeler: " + " · ".join(
        f"{r['name']} %{r['share']}" for r in advice["top_regions"]))
    cur = ", ".join(f"{s['utc']}({s['score']})" for s in advice["current_scores"])
    rec = ", ".join(f"{s['utc']}({s['score']})" for s in advice["recommended"])
    lines.append(f"Şu an: {cur}")
    lines.append(f"Öneri: {rec}  <i>(saatler değişmedi)</i>")
    lines.append("Isı haritası: " + ("var" if advice.get("heatmap_available") else "yok (küçük kanal)"))
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Studio kitle coğrafyası + slot önerisi")
    parser.add_argument("--refresh", action="store_true", help="Studio'dan veriyi çek")
    parser.add_argument("--report", action="store_true", help="Öneriyi hesapla + yazdır")
    args = parser.parse_args()
    if args.refresh:
        result = refresh()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.report or not (args.refresh or args.report):
        result = recommend()
        print(json.dumps(result, ensure_ascii=False, indent=2)[:6000])
