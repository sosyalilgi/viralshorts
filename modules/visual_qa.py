"""
Visual quality assurance with FreeLLMAPI vision models.

- Picks a thumbnail frame from a non-avatar scene using a vision model instead
  of the old fixed 65% timestamp.
- Reads the visible text of a frame with a vision/OCR model to verify that the
  hook/captions actually rendered.

Everything is logged through modules.llm, so the info pool can show which
model made the visual decision.
"""

import os
import re
import shutil
import subprocess

from modules import quiet
from modules.paths import ensure_ffmpeg_on_path

PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))
THUMB_DIR = os.path.join(PROJECT_ROOT, ".mp", "thumbnails")


def _video_info(video_path):
    """Return (duration, scene_durations, avatar_scenes) from the info pool."""
    duration = 0.0
    scene_durations, avatar_scenes = [], set()
    try:
        ensure_ffmpeg_on_path()
        probe = shutil.which("ffprobe") or "ffprobe"
        raw = quiet.check_output(
            [probe, "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", video_path], text=True, timeout=20
        ).strip()
        duration = float(raw)
    except Exception:
        pass

    try:
        from modules import intelligence

        name = os.path.basename(video_path)
        for record in intelligence.load_registry():
            if record.get("filename") != name:
                continue
            scene_durations = [float(s.get("duration") or 0) for s in record.get("script", [])]
            avatar_scenes = set(
                int(x) for x in (record.get("render", {})
                                 .get("details", {})
                                 .get("avatar_scenes") or [])
                if str(x).isdigit()
            )
            break
    except Exception:
        pass
    return duration, scene_durations, avatar_scenes


def candidate_frames(video_path, count=3):
    """Extract up to `count` frames from different non-avatar scenes."""
    duration, durations, avatar_scenes = _video_info(video_path)
    os.makedirs(THUMB_DIR, exist_ok=True)
    stem = os.path.splitext(os.path.basename(video_path))[0]

    timestamps = []
    if durations and sum(durations) > 0:
        start = 0.0
        for index, length in enumerate(durations):
            if (index + 1) not in avatar_scenes and length > 0:
                timestamps.append(start + length * 0.45)
            start += length
    if not timestamps:
        timestamps = [min(2.0, max(0.5, duration * 0.15))]
    timestamps = sorted(set(round(t, 2) for t in timestamps if 0 < t < max(duration, 0.5)))[:count]

    ensure_ffmpeg_on_path()
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    frames = []
    for index, at in enumerate(timestamps, 1):
        out = os.path.join(THUMB_DIR, f"{stem}_cand{index}.jpg")
        try:
            quiet.run(
                [ffmpeg_bin, "-y", "-ss", f"{at:.2f}", "-i", video_path,
                 "-frames:v", "1", "-q:v", "3", out],
                capture_output=True, timeout=30,
            )
            if os.path.exists(out) and os.path.getsize(out) > 1000:
                frames.append(out)
        except Exception:
            continue
    return frames


def score_frame(image_path, topic):
    """Ask a vision model to score one frame for a topic. Returns dict."""
    from modules import llm

    prompt = (
        f"This is a candidate thumbnail for a YouTube Short about: {topic}\n"
        "Answer ONLY in this exact format: SCORE=<1-10> AVATAR=<yes|no>\n"
        "SCORE = how well the frame visually represents the topic and stops a scroll.\n"
        "AVATAR = yes if a generic talking-head/person avatar is visible, no otherwise."
    )
    response = llm.ask_vision(task="vision", prompt=prompt, image_path=image_path, timeout=90)
    text = response.text or ""
    score_match = re.search(r"SCORE\s*[=:]?\s*(\d{1,2})", text, re.I)
    score = int(score_match.group(1)) if score_match else 5
    score = max(1, min(10, score))
    has_avatar = bool(re.search(r"AVATAR\s*[=:]?\s*yes", text, re.I))
    return {"path": image_path, "score": score, "has_avatar": has_avatar,
            "model": response.model, "raw": text.strip()[:200]}


def pick_thumbnail(video_path, topic):
    """Choose the best non-avatar frame and save it as the final thumbnail."""
    stem = os.path.splitext(os.path.basename(video_path))[0]
    final = os.path.join(THUMB_DIR, f"{stem}.jpg")
    frames = candidate_frames(video_path)
    if not frames:
        return None

    scores = []
    for frame in frames:
        try:
            scores.append(score_frame(frame, topic))
        except Exception as e:
            scores.append({"path": frame, "score": 0, "has_avatar": False,
                           "model": "failed", "raw": str(e)[:100]})

    clean = [s for s in scores if not s["has_avatar"]] or scores
    best = max(clean, key=lambda s: s["score"])
    try:
        if os.path.exists(final):
            os.remove(final)
        shutil.copyfile(best["path"], final)
    except OSError:
        return None

    return {
        "path": final,
        "chosen_index": scores.index(best) + 1,
        "model": best["model"],
        "scores": [{"index": i + 1, "score": s["score"],
                    "avatar": s["has_avatar"], "model": s["model"]}
                   for i, s in enumerate(scores)],
    }


def verify_captions(video_path, expected_texts, at=None):
    """Read visible text from a frame and compare it with the expected hook."""
    from modules import llm

    duration, _, _ = _video_info(video_path)
    if at is None:
        at = min(2.5, max(0.6, duration * 0.12))

    os.makedirs(THUMB_DIR, exist_ok=True)
    stem = os.path.splitext(os.path.basename(video_path))[0]
    frame = os.path.join(THUMB_DIR, f"{stem}_caption_check.jpg")
    ensure_ffmpeg_on_path()
    ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
    try:
        quiet.run(
            [ffmpeg_bin, "-y", "-ss", f"{at:.2f}", "-i", video_path,
             "-frames:v", "1", "-q:v", "3", frame],
            capture_output=True, timeout=30,
        )
    except Exception:
        return {"ok": False, "error": "frame extraction failed"}

    try:
        response = llm.ask_vision(
            task="vision",
            prompt="Read ALL text visible in this video frame. Return only the text, nothing else.",
            image_path=frame, timeout=90,
        )
        observed = re.sub(r"\s+", " ", (response.text or "").lower())
        expected = " ".join(str(t) for t in (expected_texts or [])).lower()
        words = [w for w in re.findall(r"[a-z0-9]+", expected) if len(w) > 3][:12]
        hits = sum(1 for w in words if w in observed)
        ratio = round(hits / len(words), 2) if words else 0.0
        return {"ok": ratio >= 0.4, "ratio": ratio, "model": response.model,
                "observed": observed[:240], "checked_at": round(at, 2)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:150]}
