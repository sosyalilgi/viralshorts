"""Seslendirme QA — FreeLLMAPI STT ile metin/ses doğrulaması.

Varsayılan olarak log-only: yayını engellemez. `AUDIO_QA_BLOCK=true` ise
"mismatch" seviyesindeki sahneler üretimi durdurur. STT erişilemezse
"unavailable" kaydedilir ve engelleme yapılmaz — altyapı hatası içerik
hatası sayılmaz. Sayıları kod hesaplar; LLM yorum yazmaz (uydurma yasağı).
"""

import difflib
import os
import re

from modules import activity, media_client

_WORD = re.compile(r"[^\w\s]", re.UNICODE)


def enabled():
    return media_client.flag("AUDIO_QA_ENABLED", True)


def block_on_mismatch():
    return media_client.flag("AUDIO_QA_BLOCK", False)


def normalize(text):
    return " ".join(_WORD.sub(" ", str(text or "").lower()).split())


def check_scene(text, audio_path):
    """Tek sahnenin transkriptini script metniyle karşılaştırır."""
    if not enabled() or not audio_path or not os.path.exists(audio_path):
        return None
    size = os.path.getsize(audio_path)
    if size == 0 or size > 25 * 1024 * 1024:  # STT üst sınırı
        return None
    with open(audio_path, "rb") as handle:
        raw = handle.read()
    try:
        result = media_client.post_multipart(
            "/v1/audio/transcriptions",
            {"model": "auto", "language": "en", "response_format": "json"},
            [("file", os.path.basename(audio_path), "audio/mpeg", raw)],
        )
        transcript = str(result.get("text") or "")
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:120], "transcript": "",
                "similarity": None, "level": "unavailable"}

    expected = normalize(text)
    actual = normalize(transcript)
    ratio = (round(difflib.SequenceMatcher(None, expected, actual).ratio(), 3)
             if expected else 1.0)
    warn_at = media_client.number("AUDIO_QA_WARN", 60) / 100.0
    fail_at = media_client.number("AUDIO_QA_FAIL", 40) / 100.0
    level = "ok" if ratio >= warn_at else ("warn" if ratio >= fail_at else "mismatch")
    return {"ok": True, "similarity": ratio, "level": level,
            "transcript": transcript[:300]}


def check_script(script, run_id=None):
    """Tüm sahneleri kontrol eder; özet döndürür (varsayılan fail-open)."""
    if not enabled():
        return {"enabled": False, "scenes": 0}
    results = []
    for scene in script or []:
        item = check_scene(scene.get("text"), scene.get("audio_path"))
        if not item:
            continue
        item["scene"] = scene.get("id")
        results.append(item)

    mismatches = [r for r in results if r.get("level") == "mismatch"]
    warns = [r for r in results if r.get("level") == "warn"]
    unavailable = [r for r in results if r.get("level") == "unavailable"]
    similarities = [r.get("similarity") for r in results
                    if isinstance(r.get("similarity"), (int, float))]
    severity = "block" if mismatches else ("warn" if (warns or unavailable) else "ok")
    summary = {
        "enabled": True,
        "scenes": len(results),
        "avg_similarity": (round(sum(similarities) / len(similarities), 3)
                           if similarities else None),
        "warn": len(warns),
        "mismatch": len(mismatches),
        "unavailable": len(unavailable),
        "severity": severity,
        "blocking": severity == "block" and block_on_mismatch(),
        "details": results[:5],
    }
    if mismatches:
        suffix = "ENGELLEYİCİ" if summary["blocking"] else "log-only"
        activity.emit(
            "audio_qa", "warn", "ses-doğrulama",
            f"{len(mismatches)} sahnede ses/metin uyuşmazlığı ({suffix})",
            telegram=True, run_id=run_id, details=summary["details"],
        )
    elif unavailable:
        activity.emit(
            "audio_qa", "warn", "ses-doğrulama",
            f"{len(unavailable)} sahnede STT erişilemedi; içerik engellenmedi.",
            telegram=False, run_id=run_id,
        )
    elif warns:
        activity.emit(
            "audio_qa", "info", "ses-doğrulama",
            f"{len(warns)} sahnede hafif sapma", telegram=False, run_id=run_id,
        )
    return summary
