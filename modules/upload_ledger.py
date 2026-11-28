"""Yükleme defteri — bir videonun YouTube'a yüklenip yüklenmediğinin TEK kaynağı.

Amaç: testler, webapp tıklamaları, CEO/agent komutları veya gerçek üretimler
sırasında aynı videonun İKİ KEZ yüklenmesini engellemek.

Dosya adı/boyut/mtime yerine dosyanın İÇERİK ÖZETİ (sha256) kullanılır; böylece
kopyalanan, taşınan veya yeniden adlandırılan aynı dosya da tanınır. Eski
kayıtlar için fingerprint ve dosya adı da yedek eşleştirme anahtarıdır.

Birleştirilen kaynaklar:
  - youtube_uploads.json            (tarayıcı yükleyicisinin geçmişi)
  - assets/final/*.youtube.json     (video başına sidecar)
  - video_registry.json             (info pool içindeki upload kaydı)

Önemli: "durumu bilinen" = kayıtta GERÇEK bir video URL'si var.
`https://studio.youtube.com/` gibi yer tutucu URL'ler bilinmeyen durum sayılır
ve yeniden yüklemeye izin verir (aksi halde gerçekten yüklenmemiş bir video
ebediyen tekrar edilemez).

Kullanım:
    from modules import upload_ledger
    hit = upload_ledger.find(path)
    if hit and hit["uploaded"]:
        return hit["url"]          # ASLA tekrar yükleme
"""
import glob
import hashlib
import json
import os
import re
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

HISTORY_FILE = os.path.join(PROJECT_ROOT, "youtube_uploads.json")
FINAL_DIR = os.path.join(PROJECT_ROOT, "assets", "final")
REGISTRY_FILE = os.path.join(FINAL_DIR, "video_registry.json")

URL_PATTERN = re.compile(
    r"(?:shorts/|watch\?v=|/video/|youtu\.be/|embed/)([\w-]{11})"
)


def content_hash(path, block_size=1024 * 1024):
    """Dosya içeriğinin kararlı sha256 özeti (ilk 20 hex karakter)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(block_size), b""):
            digest.update(block)
    return digest.hexdigest()[:20]


def legacy_fingerprint(path):
    """Eski yükleyicinin dosya adı+ boyut+ mtime tabanlı parmak izi."""
    stat = os.stat(path)
    raw = (
        f"{os.path.basename(path)}:{stat.st_size}:{int(stat.st_mtime)}"
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def real_video_id(url):
    """Gerçek YouTube video kimliği döndürür; yer tutucu URL'lerde None."""
    match = URL_PATTERN.search(str(url or ""))
    return match.group(1) if match else None


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, default) else default()
    except (OSError, json.JSONDecodeError):
        return default()


def _all_records():
    """Tüm kaynaklardan (source, record) çiftleri üretir."""
    for record in _load_json(HISTORY_FILE, list):
        yield "youtube_uploads.json", record

    for sidecar in sorted(glob.glob(os.path.join(FINAL_DIR, "*.youtube.json"))):
        record = _load_json(sidecar, dict)
        if record:
            yield "sidecar:" + os.path.basename(sidecar), record

    for record in _load_json(REGISTRY_FILE, list):
        upload = record.get("upload") or {}
        if not upload:
            continue
        yield "video_registry.json", {
            "filename": record.get("filename"),
            "url": upload.get("url"),
            "privacy": upload.get("privacy"),
            "status": upload.get("status"),
            "verified": upload.get("verified"),
            "content_hash": upload.get("content_hash"),
            "fingerprint": upload.get("fingerprint"),
            "uploaded_at": upload.get("uploaded_at"),
        }


def find(path):
    """Video için bilinen yükleme kaydını döndürür veya None.

    Dönen sözlük:
      uploaded : gerçek URL var mı (tek karar anahtarı)
      url      : varsa gerçek Shorts URL'si
      privacy  : private/public/unlisted
      match    : eşleşme yöntemi (content / fingerprint / filename)
      matches  : bulunan tüm eşleşmeler (tanılama için)
    """
    if not os.path.isfile(path):
        return None

    name = os.path.basename(path)
    try:
        digest = content_hash(path)
        fingerprint = legacy_fingerprint(path)
    except OSError:
        return None

    matches = []
    for source, record in _all_records():
        reasons = []
        if record.get("content_hash") and record["content_hash"] == digest:
            reasons.append("content")
        if record.get("fingerprint") and record["fingerprint"] == fingerprint:
            reasons.append("fingerprint")
        if (record.get("filename") or "") == name:
            reasons.append("filename")
        if not reasons:
            continue

        url = record.get("url") or ""
        video_id = real_video_id(url)
        rank = 2 if "content" in reasons else 1 if "fingerprint" in reasons else 0
        matches.append({
            "uploaded": bool(video_id),
            "url": url if video_id else None,
            "video_id": video_id,
            "privacy": record.get("privacy"),
            "status": record.get("status"),
            "verified": record.get("verified"),
            "source": source,
            "match": "+".join(reasons),
            "uploaded_at": record.get("uploaded_at") or "",
            "rank": rank,
        })

    if not matches:
        return None

    # Önce gerçek URL, sonra en güçlü eşleşme, sonra en yeni kayıt.
    real = [item for item in matches if item["uploaded"]]
    pool = real or matches
    pool.sort(key=lambda item: (item["rank"], item["uploaded_at"]), reverse=True)
    best = dict(pool[0])
    best["matches"] = matches
    return best


def is_uploaded(path):
    hit = find(path)
    return bool(hit and hit["uploaded"])


def existing_url(path):
    hit = find(path)
    return hit["url"] if hit and hit["uploaded"] else None


def describe(path):
    """İnsan okunabilir kısa açıklama (webapp/API hata mesajı için)."""
    hit = find(path)
    if not hit:
        return "Bu video için yükleme kaydı yok."
    if not hit["uploaded"]:
        return "Bu video için kesin bir YouTube URL'si yok; yüklemeye izin veriliyor."
    return (
        f"Bu video zaten YouTube'a yüklendi "
        f"({hit.get('privacy') or 'durum bilinmiyor'}) — tekrar yüklenmedi. "
        f"{hit['url']}"
    )


def uploaded_topics():
    """Gerçek URL'ye sahip kayıtların (konu, url, dosya) üçlülerini döndürür."""
    out = []
    for record in _load_json(REGISTRY_FILE, list):
        upload = record.get("upload") or {}
        url = upload.get("url")
        topic = (record.get("topic") or "").strip()
        if topic and real_video_id(url):
            out.append((topic, url, record.get("filename")))
    return out


def topic_already_uploaded(topic, threshold=0.4):
    """Bu konu daha önce üretilip YouTube'a yüklenmişse en yakın kaydı döndürür.

    Dosya farklı olsa bile aynı/çok yakın konunun tekrar üretilmesini engeller.
    Eşik `intelligence.topic_similarity` ile ölçülür (0.4 ≈ aynı olay).
    """
    from modules import intelligence

    best = None
    for old_topic, url, filename in uploaded_topics():
        score = intelligence.topic_similarity(topic, old_topic)
        if best is None or score > best["similarity"]:
            best = {
                "similarity": round(score, 3),
                "topic": old_topic,
                "url": url,
                "filename": filename,
            }
    if best and best["similarity"] >= threshold:
        return best
    return None


def backfill():
    """Eski kayıtlara içerik özeti ekler; hiçbir kaydı silmez/değiştirmez."""
    changed = 0

    history = _load_json(HISTORY_FILE, list)
    for record in history:
        if record.get("content_hash"):
            continue
        filename = record.get("filename")
        if not filename:
            continue
        path = os.path.join(FINAL_DIR, filename)
        if os.path.isfile(path):
            try:
                record["content_hash"] = content_hash(path)
                changed += 1
            except OSError:
                pass
    if changed:
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as handle:
                json.dump(history, handle, ensure_ascii=False, indent=2)
        except OSError:
            pass

    registry = _load_json(REGISTRY_FILE, list)
    reg_changed = 0
    for record in registry:
        upload = record.get("upload") or {}
        if not upload or upload.get("content_hash"):
            continue
        filename = record.get("filename")
        path = os.path.join(FINAL_DIR, filename or "")
        if filename and os.path.isfile(path):
            try:
                upload["content_hash"] = content_hash(path)
                record["upload"] = upload
                reg_changed += 1
            except OSError:
                pass
    if reg_changed:
        try:
            with open(REGISTRY_FILE, "w", encoding="utf-8") as handle:
                json.dump(registry, handle, ensure_ascii=False, indent=2)
        except OSError:
            pass

    return {"history": changed, "registry": reg_changed}


# --- CLI -----------------------------------------------------------------
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Yükleme defteri / tekrar yükleme kontrolü")
    parser.add_argument("--backfill", action="store_true", help="Eski kayıtlara içerik özeti ekle")
    parser.add_argument("--mark", nargs=2, metavar=("DOSYA", "URL"),
                        help="Gerçek URL'si eksik bir kaydı doğrulanmış olarak işaretle")
    parser.add_argument("--json", action="store_true", help="JSON çıktı")
    args = parser.parse_args()

    if args.backfill:
        print(json.dumps(backfill(), ensure_ascii=False))
        raise SystemExit(0)

    if args.mark:
        filename, url = args.mark
        if not real_video_id(url):
            print("HATA: URL gerçek bir YouTube videosunu göstermiyor.")
            raise SystemExit(2)
        history = _load_json(HISTORY_FILE, list)
        for record in history:
            if record.get("filename") == filename:
                record["url"] = url
                record["visibility_check"] = {"ok": True, "state": "manual", "verified_manually": True}
                break
        else:
            print("HATA: Bu dosya için yükleme kaydı yok.")
            raise SystemExit(2)
        with open(HISTORY_FILE, "w", encoding="utf-8") as handle:
            json.dump(history, handle, ensure_ascii=False, indent=2)
        sidecar = os.path.join(FINAL_DIR, os.path.splitext(filename)[0] + ".youtube.json")
        if os.path.isfile(sidecar):
            meta = _load_json(sidecar, dict)
            if meta:
                meta["url"] = url
                meta["visibility_check"] = {"ok": True, "state": "manual", "verified_manually": True}
                with open(sidecar, "w", encoding="utf-8") as handle:
                    json.dump(meta, handle, ensure_ascii=False, indent=2)
        print(f"✅ {filename} -> {url} olarak işaretlendi.")
        raise SystemExit(0)

    rows = []
    pattern = os.path.join(FINAL_DIR, "*.mp4")
    for path in sorted(glob.glob(pattern)):
        hit = find(path)
        rows.append({
            "filename": os.path.basename(path),
            "uploaded": bool(hit and hit["uploaded"]),
            "url": (hit or {}).get("url"),
            "privacy": (hit or {}).get("privacy"),
            "match": (hit or {}).get("match"),
        })

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print(f"{'video':<42} {'durum':<10} {'eşleşme':<20} url")
        for row in rows:
            state = "YÜKLENDİ" if row["uploaded"] else "—"
            print(f"{row['filename']:<42} {state:<10} "
                  f"{(row['match'] or ''):<20} {row['url'] or ''}")
        print(f"\nToplam {len(rows)} video, "
              f"{sum(1 for r in rows if r['uploaded'])} tanesi yüklendi.")
