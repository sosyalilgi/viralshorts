"""Tek kaynaklı üretim formatı — viralshorts long-short.

6 sahne, 78-92 kelime ve 30-35 saniye değerleri burada tanımlanır; prompt'lar,
doğrulayıcılar ve registry kaydı aynı sabitleri kullanır. Bir yerde değiştirmek
yeterli; aksi halde prompt "6 sahne" derken doğrulayıcı "5 sahne" bekler.
"""

import re

SCENES = 6
WORDS_MIN = 78
WORDS_MAX = 92
# 78 kelime gerçek TTS hızında ~26 sn veriyor; hedefe ulaşmak için prompt üst bandı ister.
TARGET_WORDS_MIN = 88
# LLM bazen 72-76 kelimede kalıyor; bu aralıkta reddetmek yerine sahneleri uzatıyoruz.
ACCEPT_MIN = 72
EXTEND_TARGET = 88
WORDS_PER_SCENE_MIN = 13
WORDS_PER_SCENE_MAX = 16
SECONDS_MIN = 30
SECONDS_MAX = 35
FLOW = "Hook -> Context -> Mechanism -> Twist -> Consequence -> Outro"

_WORD_RE = re.compile(r"[A-Za-zÀ-ÿ']+")


def prompt_lines():
    """Brain/fusion prompt'larına girecek format satırları."""
    return [
        f"    - **Structure:** EXACTLY {SCENES} scenes total (viralshorts long-short format).",
        f"    - **Length:** Each scene text is ONE short sentence of "
        f"{WORDS_PER_SCENE_MIN}-{WORDS_PER_SCENE_MAX} words. Aim for "
        f"{TARGET_WORDS_MIN}-{WORDS_MAX} words (hard range {WORDS_MIN}-{WORDS_MAX}) "
        f"so the final video lands at {SECONDS_MIN}-{SECONDS_MAX} seconds.",
        f"    - **Flow:** {FLOW}.",
    ]


def word_count(text):
    return len(_WORD_RE.findall(str(text or "")))


def validate_script(script):
    """Return (ok, reason). Format ihlali varsa üretim tekrar denemeli."""
    if not isinstance(script, list):
        return False, "script bir sahne listesi değil"
    if len(script) != SCENES:
        return False, f"{SCENES} sahne bekleniyor, {len(script)} sahne geldi"

    texts = []
    for index, scene in enumerate(script, 1):
        text = str((scene or {}).get("text") or "").strip() if isinstance(scene, dict) else ""
        if not text:
            return False, f"sahne {index} boş"
        texts.append(text)

    counts = [word_count(text) for text in texts]
    total = sum(counts)
    if not WORDS_MIN <= total <= WORDS_MAX:
        return False, (f"toplam {total} kelime, {WORDS_MIN}-{WORDS_MAX} aralığı gerekli "
                       f"(sahneler: {counts})")
    return True, f"format OK — {SCENES} sahne, {total} kelime"


def target_seconds():
    return f"{SECONDS_MIN}-{SECONDS_MAX}"
