"""FreeLLMAPI görsel katmanı — yalnızca doğrulanmış sahne alanlarından.

Prompt kaynağı: script[].visual_1 / visual_2 + kategori stili. LLM'in serbest
ürettiği metin/sayı ASLA kullanılmaz (uydurma yasağı). görsel başarısızsa
AssetManager mevcut stok/gradient yoluna döner (fail-open).

Model daima `auto` — provider kataloğu değişse de sabit ID bayatlamaz.
"""

import base64
import hashlib
import os
import shutil

from modules import media_client, quiet

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(PROJECT_ROOT, "assets", "image_cache")
CLIPS_DIR = os.path.join(PROJECT_ROOT, "assets", "video_clips")

STYLE_HINTS = {
    "parchment": "aged parchment manuscript illustration, sepia ink lines, antique paper texture",
    "blueprint": "technical blueprint illustration, precise blue schematic lines, dark drafting background",
    "newsprint": "vintage newspaper halftone illustration, monochrome ink, aged paper texture",
}
DEFAULT_HINT = "cinematic minimal editorial illustration, clean composition"


def enabled():
    return media_client.flag("AI_IMAGE_ENABLED")


def style_hint(style):
    if isinstance(style, dict):
        ident = str(style.get("style_id") or style.get("id") or "").lower()
    else:
        ident = str(style or "").lower()
    return STYLE_HINTS.get(ident, DEFAULT_HINT)


def prompt_for(query, style=None):
    """Sahne görsel anahtarı + stil; sayı/tarih/iddia içermez."""
    words = " ".join(str(query or "").split())[:240]
    if not words:
        words = "abstract editorial background"
    return (f"{words}. {style_hint(style)}. "
            "no text, no letters, no numbers, vertical portrait composition")


def generate(query, style=None):
    """1080x1920 görsel üretir ve hash ile önbelleğe alır; yol veya None."""
    if not enabled():
        return None
    prompt = prompt_for(query, style)
    digest = hashlib.md5(prompt.encode("utf-8")).hexdigest()[:16]
    os.makedirs(CACHE_DIR, exist_ok=True)
    target = os.path.join(CACHE_DIR, digest + ".png")
    if os.path.exists(target) and os.path.getsize(target) > 1000:
        return target
    try:
        data = media_client.post_json(
            "/v1/images/generations",
            {"model": "auto", "prompt": prompt, "n": 1, "size": "1080x1920"},
        )
        encoded = (data.get("data") or [{}])[0].get("b64_json")
        if not encoded:
            print("      ⚠️ AI görsel: response'da b64_json yok.")
            return None
        raw = base64.b64decode(encoded)
        if len(raw) < 1000:
            return None
        temp = target + ".tmp"
        with open(temp, "wb") as handle:
            handle.write(raw)
        os.replace(temp, target)
        print(f"      🎨 AI görsel hazır: {digest[:8]} · {data.get('model')}")
        return target
    except Exception as exc:
        print(f"      ⚠️ AI görsel başarısız: {str(exc)[:120]}")
        return None


def animate(image_path, filename, duration=6):
    """Still görseli deterministik zoompan ile 9:16 MP4 klibe çevirir."""
    if not image_path or not os.path.exists(image_path):
        return None
    os.makedirs(CLIPS_DIR, exist_ok=True)
    target = os.path.join(CLIPS_DIR, filename)
    if os.path.exists(target) and os.path.getsize(target) > 1000:
        return target
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    frames = max(1, int(duration * 25))
    zoom_filter = (
        "zoompan=z='min(zoom+0.0012,1.16)':"
        f"d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        "s=1080x1920:fps=25,format=yuv420p"
    )
    command = [
        ffmpeg, "-y", "-loop", "1", "-i", image_path,
        "-t", str(duration), "-vf", zoom_filter,
        "-c:v", "libx264", "-preset", "fast", "-crf", "26",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", target,
    ]
    try:
        result = quiet.run(command, capture_output=True, text=True, timeout=180)
        if (result.returncode == 0 and os.path.exists(target)
                and os.path.getsize(target) > 1000):
            return target
        if result.stderr:
            print(f"      ⚠️ FFmpeg zoompan: {str(result.stderr)[-180:]}")
    except Exception as exc:
        print(f"      ⚠️ AI görsel klip çevrimi başarısız: {str(exc)[:100]}")
    if os.path.exists(target):
        try:
            os.remove(target)
        except OSError:
            pass
    return None
