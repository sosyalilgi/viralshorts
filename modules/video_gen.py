"""FreeLLMAPI video katmanı — CogVideoX Flash (5 sn, 16:9) → 9:16 dikey klip.

Ücretsiz kotada çıktının sağ altında "AI生成" filigranı var; **merkezden 9:16
kırpma** ile filigran kare dışında kalır (vision model ile doğrulandı).
Prompt yalnızca `visual_*` + stil token'ı — sayı/yazı/iddia yok.

Kota: ücretsiz 5 video/gün (shared). Günlük üst sınır `AI_VIDEO_MAX_PER_DAY`
varsayılan 3 = günlük slot sayısı. Kota dolunca sessizce None döner, zincir
AI görsel / gradient'e düşer (fail-open).
"""

import hashlib
import json
import os
import shutil
from datetime import datetime, timezone

from modules import media_client, quiet

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(PROJECT_ROOT, "assets", "video_gen_cache")
USAGE_FILE = os.path.join(PROJECT_ROOT, ".mp", "video_gen_usage.json")

MODEL = "cogvideox-flash"
STYLE_HINTS = {
    "parchment": "aged parchment atmosphere, warm sepia tones, antique manuscript mood",
    "blueprint": "blue technical atmosphere, cool schematic tones, scientific mood",
    "newsprint": "vintage newsreel atmosphere, monochrome ink tones, documentary mood",
}
DEFAULT_HINT = "cinematic minimal editorial style, clean composition"


def enabled():
    return media_client.flag("AI_VIDEO_ENABLED")


def _style_hint(style):
    if isinstance(style, dict):
        ident = str(style.get("style_id") or style.get("id") or "").lower()
    else:
        ident = str(style or "").lower()
    return STYLE_HINTS.get(ident, DEFAULT_HINT)


def prompt_for(query, style=None):
    words = " ".join(str(query or "").split())[:200]
    if not words:
        words = "abstract editorial scene"
    return (f"{words}. {_style_hint(style)}. "
            "centered subject, vertical-safe composition, "
            "no text, no letters, no numbers")


def _read_usage():
    try:
        with open(USAGE_FILE, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}


def _can_generate():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    limit = media_client.number("AI_VIDEO_MAX_PER_DAY", 3)
    return int(_read_usage().get(today, 0)) < limit


def _bump_usage():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    usage = _read_usage()
    usage[today] = int(usage.get(today, 0)) + 1
    # sadece son 7 gün
    for day in sorted(usage)[:-7]:
        usage.pop(day, None)
    try:
        os.makedirs(os.path.dirname(USAGE_FILE), exist_ok=True)
        temp = USAGE_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(usage, handle, indent=2)
        os.replace(temp, USAGE_FILE)
    except OSError:
        pass


def to_vertical(source, target):
    """16:9 kaynağı merkezden 9:16 kırpar (filigran dışarıda kalır)."""
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    command = [
        ffmpeg, "-y", "-i", source,
        "-vf", "crop=ih*9/16:ih:(iw-ih*9/16)/2:0,"
               "scale=1080:1920,fps=30,format=yuv420p",
        "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "24",
        "-movflags", "+faststart", target,
    ]
    try:
        result = quiet.run(command, capture_output=True, text=True, timeout=240)
        if (result.returncode == 0 and os.path.exists(target)
                and os.path.getsize(target) > 1000):
            return target
        if result.stderr:
            print(f"      ⚠️ video dikey çevrim: {str(result.stderr)[-160:]}")
    except Exception as exc:
        print(f"      ⚠️ video dikey çevrim başarısız: {str(exc)[:100]}")
    if os.path.exists(target):
        try:
            os.remove(target)
        except OSError:
            pass
    return None


def generate(query, style=None):
    """5 sn 1080x1920 klip yolu veya None (fail-open)."""
    if not enabled() or not _can_generate():
        return None
    prompt = prompt_for(query, style)
    digest = hashlib.md5(prompt.encode("utf-8")).hexdigest()[:16]
    os.makedirs(CACHE_DIR, exist_ok=True)
    vertical = os.path.join(CACHE_DIR, digest + "_9x16.mp4")
    if os.path.exists(vertical) and os.path.getsize(vertical) > 1000:
        return vertical
    raw_path = os.path.join(CACHE_DIR, digest + "_raw.mp4")
    try:
        if not (os.path.exists(raw_path) and os.path.getsize(raw_path) > 10000):
            raw = media_client.post_binary(
                "/v1/videos/generations",
                {"model": MODEL, "prompt": prompt,
                 "duration": 5, "aspect_ratio": "16:9"},
                attempts=1,
            )
            if len(raw) < 10000 or raw[4:8] != b"ftyp":
                print(f"      ⚠️ AI video: beklenmeyen çıktı ({len(raw)} byte)")
                return None
            temp = raw_path + ".tmp"
            with open(temp, "wb") as handle:
                handle.write(raw)
            os.replace(temp, raw_path)
            _bump_usage()
            print(f"      🎬 AI video üretildi: {digest[:8]} · {MODEL}")
        return to_vertical(raw_path, vertical)
    except Exception as exc:
        print(f"      ⚠️ AI video başarısız: {str(exc)[:130]}")
        return None
