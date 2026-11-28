"""Otomatik bağımlılık kurulumu — OS'e göre (Windows / Linux / Docker).

Her giriş noktasında (webapp, main, scheduler) en başta çağrılır:
  - Python paketleri (requirements.txt)
  - ffmpeg (yoksa kurar / PATH'e ekler)
  - geckodriver (webdriver-manager zaten halleder, doğrular)
  - Firefox (yoksa uyarır / Docker'da Dockerfile kurar)

İdempotenttir: sadece eksikse kurar, her açılışta indirmez.
Çevrimdışı/izinsiz ortamda sessizce geçer, pipeline'ı çökertmez.
"""
import argparse
import os
import shutil
import subprocess
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IS_WINDOWS = os.name == "nt"
IS_DOCKER = os.path.exists("/.dockerenv")


def log(msg):
    print(f"[bootstrap] {msg}")


def _run(cmd, timeout=600):
    try:
        result = subprocess.run(cmd, shell=IS_WINDOWS, capture_output=True,
                                text=True, timeout=timeout)
        return result.returncode, (result.stdout or "")[:500], (result.stderr or "")[:500]
    except Exception as e:
        return 1, "", str(e)[:200]


def check_packages():
    """Eksik Python paketlerini pip ile kurar."""
    req = os.path.join(PROJECT_ROOT, "requirements.txt")
    if not os.path.exists(req):
        return "requirements.txt yok"
    with open(req, encoding="utf-8") as f:
        packages = [line.strip() for line in f
                    if line.strip() and not line.startswith("#")]
    missing = []
    for pkg in packages:
        name = pkg.split(">=")[0].split("==")[0].split("<")[0].strip()
        if not name:
            continue
        code, _, _ = _run([sys.executable, "-c", f"import {name.replace('-', '_')}"])
        if code != 0:
            missing.append(pkg)
    if not missing:
        return "Tüm paketler mevcut"
    log(f"Eksik paketler kuruluyor: {', '.join(missing)}")
    code, out, err = _run([sys.executable, "-m", "pip", "install", "-q"] + missing)
    return f"Paketler kuruldu (code={code})" if code == 0 else f"Paket kurulumu hatası: {err[:120]}"


def check_ffmpeg():
    """ffmpeg'i bulur, yoksa OS'e göre kurar."""
    from modules import paths

    found = paths.ensure_ffmpeg_on_path()
    if found:
        return f"ffmpeg mevcut: {found}"
    if IS_WINDOWS:
        log("ffmpeg winget ile kuruluyor...")
        code, out, err = _run(["winget", "install", "Gyan.FFmpeg", "--accept-package-agreements",
                               "--accept-source-agreements", "-e", "--silent"])
        if code == 0:
            paths.ensure_ffmpeg_on_path()
            return "ffmpeg winget ile kuruldu"
        return f"ffmpeg kurulamadı: {err[:120]}"
    if IS_DOCKER:
        return "ffmpeg Dockerfile icinde apt ile kurulmali"
    log("ffmpeg apt ile kuruluyor...")
    code, out, err = _run(["sudo", "apt-get", "install", "-y", "-qq", "ffmpeg"])
    return "ffmpeg apt ile kuruldu" if code == 0 else f"ffmpeg kurulamadi: {err[:120]}"


def check_firefox():
    """Firefox ve geckodriver'ı doğrular."""
    firefox = shutil.which("firefox") or shutil.which("firefox-esr")
    if not firefox and IS_WINDOWS:
        for candidate in (r"C:\Program Files\Mozilla Firefox\firefox.exe",
                          r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe"):
            if os.path.exists(candidate):
                firefox = candidate
                break
    if not firefox:
        if IS_DOCKER:
            return "Firefox Dockerfile icinde kurulmali"
        if IS_WINDOWS:
            log("Firefox winget ile kuruluyor...")
            code, _, err = _run(["winget", "install", "Mozilla.Firefox", "-e", "--silent"])
            return "Firefox kuruldu" if code == 0 else f"Firefox kurulamadi: {err[:120]}"
        return "Firefox eksik — apt install firefox-esr"
    driver = shutil.which("geckodriver")
    if not driver:
        try:
            from webdriver_manager.firefox import GeckoDriverManager

            driver = GeckoDriverManager().install()
        except Exception as e:
            return f"Firefox var, geckodriver hatasi: {str(e)[:100]}"
    return f"Firefox hazir: {firefox} / geckodriver: {driver}"


def check_all():
    return {
        "os": "docker" if IS_DOCKER else ("windows" if IS_WINDOWS else "linux"),
        "packages": check_packages(),
        "ffmpeg": check_ffmpeg(),
        "firefox": check_firefox(),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Otomatik bağımlılık kurulumu")
    parser.add_argument("--all", action="store_true", help="Tümünü kontrol/kur")
    args = parser.parse_args()

    import json

    print(json.dumps(check_all(), ensure_ascii=False, indent=2))
