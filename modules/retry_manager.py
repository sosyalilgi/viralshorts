"""Automatic retry / re-verification for failed YouTube uploads.

Scans the info pool for videos whose upload is missing, failed, or unverified,
then retries publishing with the original metadata. Public reachability is
re-checked with oEmbed after every attempt. Everything is recorded.
"""

import argparse
import os
import time
from datetime import datetime

from modules import intelligence, upload_verify

MAX_ATTEMPTS = 3
INTERVAL_MINUTES = 30


def _parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _due(entry, interval_minutes):
    attempts = entry.get("upload_attempts") or []
    last = _parse_ts(attempts[-1].get("at")) if attempts else None
    if not last:
        return True
    elapsed = (datetime.now() - last.replace(tzinfo=None)).total_seconds()
    return elapsed >= interval_minutes * 60


def pending(interval_minutes=INTERVAL_MINUTES, max_attempts=MAX_ATTEMPTS):
    """Entries eligible for a retry right now."""
    result = []
    from modules import upload_ledger

    for entry in intelligence.load_registry():
        upload = entry.get("upload") or {}
        if upload.get("privacy") not in ("public", "unlisted"):
            continue  # private uploads cannot be checked with oEmbed
        # Gerçek bir URL varsa video zaten YouTube'da demektir. oEmbed bazen
        # 403 döndürüp "unverified" işaretlese bile ASLA tekrar yükleme yapma.
        if upload_ledger.real_video_id(upload.get("url")):
            continue
        filename = entry.get("filename") or ""
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                            "assets", "final", filename)
        hit = upload_ledger.find(path) if filename and os.path.isfile(path) else None
        if hit and hit.get("uploaded"):
            continue
        # Only retry videos produced by the current guarded pipeline. Legacy
        # test uploads must never be republished automatically.
        if not entry.get("creative") or (entry.get("guard") or {}).get("ok") is False:
            continue

        attempts = entry.get("upload_attempts") or []
        if len(attempts) >= max_attempts and upload.get("status") != "published":
            continue

        needs_retry = (
            not upload.get("url")
            or upload.get("status") in ("failed", "unverified", None)
            or (upload.get("status") == "published" and not upload.get("verified"))
        )
        if needs_retry and _due(entry, interval_minutes):
            result.append(entry)
    return result


def verify_all():
    """Re-check already-published entries without uploading anything again."""
    checked = fixed = 0
    records = intelligence.load_registry()
    for entry in records:
        upload = entry.get("upload") or {}
        url = upload.get("url")
        if not url or upload.get("privacy") not in ("public", "unlisted"):
            continue
        if not entry.get("creative"):
            continue
        checked += 1
        result = upload_verify.verify_public(url, (upload.get("metadata") or {}).get("title"))
        upload["verified"] = bool(result.get("ok"))
        upload["verification"] = result
        if result.get("ok"):
            upload["status"] = "published"
            fixed += 1
        elif upload.get("status") == "published":
            upload["status"] = "unverified"
        entry["upload"] = upload
    intelligence.save_registry(records)
    return {"checked": checked, "confirmed": fixed}


def retry_one(entry):
    """Retry publishing one video. Returns a short result dict."""
    from types import SimpleNamespace

    from main import publish

    name = entry.get("filename")
    video_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                              "assets", "final", name)
    if not os.path.isfile(video_path):
        return {"filename": name, "ok": False, "error": "file missing"}

    upload = entry.get("upload") or {}
    metadata = upload.get("metadata")
    if not metadata:
        try:
            from modules.brain import ContentBrain

            script = entry.get("script") or []
            metadata = ContentBrain().generate_metadata(
                entry.get("topic") or name,
                script if script else [{"text": entry.get("topic") or name}],
                lang=entry.get("language") or "en",
            )
        except Exception as e:
            return {"filename": name, "ok": False, "error": f"metadata: {e}"}

    args = SimpleNamespace(
        privacy=upload.get("privacy") or "public",
        upload_method=upload.get("method") or os.getenv("SCHEDULE_UPLOAD_METHOD") or "browser",
        lang=entry.get("language") or "en",
        llm_profile=os.getenv("LLM_PROFILE") or "auto",
    )
    script_text = " ".join(s.get("text", "") for s in (entry.get("script") or [])
                           if isinstance(s, dict))
    print(f"🔁 Retrying upload: {name}")
    url = publish(video_path, metadata, args, script_text=script_text)
    ok = bool(url)
    return {"filename": name, "ok": ok, "url": url}


def run_retries(interval_minutes=INTERVAL_MINUTES, max_attempts=MAX_ATTEMPTS,
                verify_first=True):
    summary = {"checked": 0, "retried": 0, "succeeded": 0, "failed": 0}

    if verify_first:
        summary["checked"] = verify_all()["checked"]

    for entry in pending(interval_minutes, max_attempts):
        result = retry_one(entry)
        # Record the attempt regardless of outcome.
        records = intelligence.load_registry()
        for record in records:
            if record.get("filename") == entry.get("filename"):
                attempts = record.setdefault("upload_attempts", [])
                attempts.append({
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "ok": result.get("ok", False),
                    "url": result.get("url"),
                    "error": result.get("error"),
                })
                if result.get("ok"):
                    upload = record.setdefault("upload", {})
                    upload["status"] = "published"
                    upload["verified"] = True
                    upload["url"] = result.get("url")
                break
        intelligence.save_registry(records)

        summary["retried"] += 1
        if result.get("ok"):
            summary["succeeded"] += 1
        else:
            summary["failed"] += 1
            print(f"   ⚠️ Retry failed: {result.get('error') or result.get('url')}")

    return summary
