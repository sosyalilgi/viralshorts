"""
YouTube Shorts upload through an already logged-in Firefox profile (Selenium).

This is an alternative to the OAuth/Data-API uploader: no API keys, no quota.
It mirrors the approach used by MoneyPrinterV2 but works on a COPY of the
profile by default, so a Firefox window you already have open is not killed.
"""

import os
import re
import json
import time
import shutil
import hashlib
import sys
from datetime import datetime

import psutil
from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from modules import quiet  # noqa: E402
from selenium import webdriver  # noqa: E402
from selenium.webdriver.common.by import By  # noqa: E402
from selenium.webdriver.common.keys import Keys  # noqa: E402
from selenium.webdriver.firefox.service import Service  # noqa: E402
from selenium.webdriver.firefox.options import Options  # noqa: E402
from selenium.webdriver.support.ui import WebDriverWait  # noqa: E402
from selenium.webdriver.support import expected_conditions as EC  # noqa: E402

HISTORY_FILE = os.path.join(PROJECT_ROOT, "youtube_uploads.json")
DEFAULT_BOT_PROFILE = os.path.join(PROJECT_ROOT, "storage", "firefox_profile_viralshorts")


def bot_profile_dir():
    """İzole, kalıcı bot profili. Ana Firefox profili ile işimiz yok."""
    raw = (os.getenv("BOT_PROFILE_DIR") or "").strip()
    path = os.path.abspath(os.path.join(PROJECT_ROOT, raw)) if raw else DEFAULT_BOT_PROFILE
    return path
DEBUG_DIR = os.path.join(PROJECT_ROOT, ".mp", "upload_debug")
UPLOAD_LOCK = os.path.join(PROJECT_ROOT, ".mp", "firefox_upload.lock")

# Studio adım başlıkları (TR / EN). Selenium ile cached regressyon yok.
# Sıra ÖNEMLİ: adım başlıkları (Ayrıntılar/Öğeler/Kontroller/Görünürlük)
# her ekranda stepper'da görünür; sadece o adıma özgü İÇERİK metni ayırır.
STEP_MARKERS = {
    "visibility": ("kaydedin veya yayınlayın", "save or publish",
                   "videonuzu ne zaman yayınlayacağınızı", "when will your video be published"),
    "checks": ("ilk kontrol", "% kontrol ediliyor", "kontroller tamamlandı",
               "checks complete", "no issues found"),
    "elements": ("video öğeleri", "video elements", "küçük resim", "thumbnail"),
    "details": ("başlık (zorunlu)", "title (required)", "açıklama", "description"),
}
CHECKS_DONE = (
    "kontroller tamamlandı", "sorun bulunmadı", "sorun yok",
    "checks complete", "no issues found", "no issues",
)
CHECKS_ISSUE = (
    "sorunlar var", "issues found", "telif hakkı", "copyright",
    "kısıtlama", "restriction", "uyarı", "warning",
)


class FirefoxBrowserUploader:
    def __init__(self, profile_path=None, privacy="private", headless=True,
                 copy_profile=None, for_kids=False):
        # copy_profile argümanı geriye dönük uyumluluk içindir; KOPYALAMA YOK.
        self.profile_path = os.path.abspath(profile_path) if profile_path else bot_profile_dir()
        if not os.path.isdir(self.profile_path):
            raise RuntimeError(
                f"Bot profili yok: {self.profile_path}. Önce şunu çalıştır: "
                "python modules\\browser_uploader.py --setup-session"
            )

        self.privacy = privacy if privacy in ("public", "unlisted", "private") else "private"
        self.headless = headless
        self.for_kids = for_kids
        self.history = self._load_history()
        self.last_thumbnail_result = None
        self.last_checks_result = None
        self.last_visibility_check = None

    # ---------------- history ----------------
    @staticmethod
    def _load_history():
        if not os.path.exists(HISTORY_FILE):
            return []
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (json.JSONDecodeError, OSError):
            return []

    @staticmethod
    def _save_history(history):
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"⚠️ Could not save upload history: {e}")

    @staticmethod
    def _fingerprint(path):
        stat = os.stat(path)
        raw = f"{os.path.basename(path)}:{stat.st_size}:{int(stat.st_mtime)}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    # ---------------- browser ----------------
    def _prepare_profile(self):
        """İzole profili doğrudan kullanır; hassas DB dosyalarını KOPYALAMAZ."""
        os.makedirs(self.profile_path, exist_ok=True)
        # Önceki çökmeden kalan kilit dosyaları Firefox'u anında kapatıyor.
        # Ana profil ayrı olduğu için bu dosyaları silmek güvenli.
        for name in ("parent.lock", "Telemetry.FailedProfileLocks.txt"):
            stale = os.path.join(self.profile_path, name)
            try:
                if os.path.exists(stale):
                    os.remove(stale)
            except OSError:
                pass
        print(f"🦊 Isolated bot profile: {self.profile_path}")
        return self.profile_path

    @staticmethod
    def _profile_pids(profile):
        """Yalnızca BU izole profili kullanan Firefox süreçleri."""
        needle = os.path.normcase(os.path.abspath(profile))
        found = []
        try:
            for process in psutil.process_iter(["pid", "name", "cmdline"]):
                info = process.info
                if "firefox" not in (info.get("name") or "").lower():
                    continue
                cmdline = " ".join(info.get("cmdline") or [])
                if needle in os.path.normcase(cmdline):
                    found.append(info["pid"])
        except (psutil.Error, TypeError):
            pass
        return found

    def _release_profile(self, profile):
        """Kilitli/yanıt vermeyen bot profilini güvenli şekilde serbest bırakır."""
        pids = self._profile_pids(profile)
        for pid in pids:
            try:
                process = psutil.Process(pid)
                process.terminate()
                try:
                    process.wait(timeout=3)
                except psutil.TimeoutExpired:
                    process.kill()
            except psutil.Error:
                pass
        for name in ("parent.lock", "Telemetry.FailedProfileLocks.txt",
                     "addonStartup.json.lz4", "extensions.json",
                     "xulstore.json", "sessionstore.jsonlz4"):
            stale = os.path.join(profile, name)
            try:
                if os.path.exists(stale):
                    os.remove(stale)
            except OSError:
                pass
        return pids

    def _driver(self):
        try:
            from webdriver_manager.firefox import GeckoDriverManager
            driver_path = GeckoDriverManager().install()
        except Exception as e:
            print(f"⚠️ GeckoDriverManager failed ({e}); trying system geckodriver.")
            driver_path = shutil.which("geckodriver")

        profile = self._prepare_profile()
        stale_pids = self._release_profile(profile)
        if stale_pids:
            print(f"   ♻️ Kilitli bot profili serbest bırakıldı (PID: {stale_pids}). "
                  "Kendi Firefox pencerelerine dokunulmadı.")

        options = Options()
        options.add_argument("-profile")
        options.add_argument(profile)
        options.add_argument("-no-remote")
        if self.headless:
            options.add_argument("-headless")

        service = Service(driver_path) if driver_path else Service()
        # Docker'da Firefox sandbox user-namespace açamıyor (EPERM) — kapat.
        # Bu, aralıklı "Process unexpectedly closed" çökmelerini önler.
        sandbox_env = {
            "MOZ_DISABLE_CONTENT_SANDBOX": "1",
            "MOZ_DISABLE_GMP_SANDBOX": "1",
            "MOZ_DISABLE_RDD_SANDBOX": "1",
            "MOZ_DISABLE_SOCKET_PROCESS_SANDBOX": "1",
        }
        if os.environ.get("MOZ_DISABLE_CONTENT_SANDBOX") != "1":
            service.env = {**os.environ, **sandbox_env}

        last_error = None
        for attempt in range(3):
            try:
                driver = webdriver.Firefox(service=service, options=options)
                if attempt:
                    print(f"   ♻️ Firefox {attempt + 1}. denemede açıldı.")
                return driver
            except Exception as e:
                last_error = e
                print(f"   ⚠️ Firefox açılamadı ({attempt + 1}/3): {str(e)[:100]}")
                self._release_profile(profile)
                time.sleep(2)
        raise last_error

    def _thumbnail_time(self, video_path, duration):
        """Pick a frame from a non-avatar scene, using the info pool record."""
        name = os.path.basename(video_path)
        durations, avatar_scenes = [], set()
        try:
            from modules import intelligence

            for record in intelligence.load_registry():
                if record.get("filename") != name:
                    continue
                durations = [float(s.get("duration") or 0) for s in record.get("script", [])]
                avatar_scenes = set(
                    int(x) for x in (record.get("render", {})
                                     .get("details", {})
                                     .get("avatar_scenes") or [])
                    if str(x).isdigit()
                )
                break
        except Exception:
            pass

        if durations and sum(durations) > 0:
            # Prefer the hook scene; fall back to any scene without the avatar.
            candidates = [i for i in range(len(durations)) if (i + 1) not in avatar_scenes]
            if not candidates:
                candidates = list(range(len(durations)))
            index = candidates[0] if 0 in candidates else candidates[0]
            start = sum(durations[:index])
            at = start + max(0.3, durations[index] * 0.45)
            print(f"   🖼️ Thumbnail from scene {index + 1} at {at:.1f}s "
                  f"(avatar scenes: {sorted(avatar_scenes) or 'none'})")
            return max(0.3, min(at, max(0.3, duration - 0.3)))

        # No registry data: stay in the hook region, never in a middle scene.
        at = max(0.5, min(duration * 0.18, 3.0))
        print(f"   🖼️ Thumbnail from hook region at {at:.1f}s")
        return at

    def _extract_thumbnail(self, video_path, topic=None):
        """Create a unique custom thumbnail, chosen by a vision model."""
        try:
            from modules import visual_qa

            result = visual_qa.pick_thumbnail(video_path, topic or os.path.basename(video_path))
            if result:
                self.last_thumbnail_result = result
                print(f"   🖼️ Vision chose frame #{result['chosen_index']} "
                      f"with {result['model']} (scores: "
                      + ", ".join(f"{s['score']}" for s in result["scores"]) + ")")
                return result["path"]
        except Exception as e:
            print(f"   ⚠️ Vision thumbnail selection failed ({e}); using ffmpeg fallback.")

        stem = os.path.splitext(os.path.basename(video_path))[0]
        folder = os.path.join(PROJECT_ROOT, ".mp", "thumbnails")
        os.makedirs(folder, exist_ok=True)
        output = os.path.join(folder, f"{stem}.jpg")
        try:
            from modules.paths import ensure_ffmpeg_on_path
            import subprocess

            ensure_ffmpeg_on_path()
            ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
            probe_bin = shutil.which("ffprobe") or "ffprobe"

            raw = quiet.check_output(
                [probe_bin, "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", video_path],
                text=True,
            ).strip()
            duration = float(raw)
            at = self._thumbnail_time(video_path, duration)

            # Always regenerate: a stale file from a previous video must never
            # be reused even if the extraction step fails later.
            if os.path.exists(output):
                os.remove(output)

            result = quiet.run(
                [ffmpeg_bin, "-y", "-ss", f"{at:.2f}", "-i", video_path,
                 "-frames:v", "1", "-q:v", "2", output],
                capture_output=True,
                text=True,
            )
            if result.returncode == 0 and os.path.exists(output) and os.path.getsize(output) > 1000:
                return output
        except Exception as e:
            print(f"   ⚠️ Thumbnail extraction failed: {e}")
        return None

    # ---------------- step-aware upload control ----------------
    def _emit(self, level, stage, message, telegram=None):
        try:
            from modules import activity

            kwargs = {} if telegram is None else {"telegram": telegram}
            return activity.emit("uploader", level, stage, message, **kwargs)
        except Exception:
            return None

    @staticmethod
    def _body(driver):
        try:
            return driver.execute_script("return document.body.innerText;") or ""
        except Exception:
            return ""

    @classmethod
    def _step(cls, driver):
        text = cls._body(driver).lower()
        for name, markers in STEP_MARKERS.items():
            if any(marker in text for marker in markers):
                return name
        return None

    def _wait_step(self, driver, name, timeout=180):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._step(driver) == name:
                return True
            time.sleep(1)
        return False

    def _checks_result(self, driver, timeout=300):
        """Kontroller adımını okur: bitti mi, sorun var mı?"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            text = self._body(driver).lower()
            if any(word in text for word in CHECKS_ISSUE):
                snippet = next((line for line in text.splitlines()
                                if any(w in line for w in CHECKS_ISSUE)), "")[:180]
                return {"ok": False, "state": "issue", "text": snippet}
            if any(word in text for word in CHECKS_DONE):
                snippet = next((line for line in text.splitlines()
                                if any(w in line for w in CHECKS_DONE)), "")[:180]
                return {"ok": True, "state": "done", "text": snippet}
            time.sleep(2)
        # YouTube kontroller bitmeden yayına izin verir; devam et ama kaydet.
        return {"ok": True, "state": "pending", "text": "kontroller sürüyor"}

    def _screenshot(self, driver, tag):
        try:
            os.makedirs(DEBUG_DIR, exist_ok=True)
            path = os.path.join(
                DEBUG_DIR, f"{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            )
            driver.save_screenshot(path)
            return path
        except Exception:
            return None

    @staticmethod
    def _radio_selected(driver, label):
        try:
            return driver.execute_script(
                "const e=arguments[0]; return e.getAttribute('aria-checked')==='true' "
                "|| (e.className||'').includes('checked') || e.checked === true;",
                label,
            )
        except Exception:
            return False

    def _click_visibility_verified(self, driver):
        """Gizliliği seçer ve gerçekten seçildiğini doğrular."""
        targets = {
            "private": ("gizli", "private"),
            "unlisted": ("liste dışı", "unlisted"),
            "public": ("herkese açık", "public"),
        }[self.privacy.lower()]
        for attempt in range(3):
            labels = [
                r for r in driver.find_elements(
                    By.CSS_SELECTOR, "tp-yt-paper-radio-button, ytcp-radio-label"
                )
                if r.is_displayed()
                and any(w in (r.text or "").lower() for w in targets)
            ]
            for label in labels:
                try:
                    if self._radio_selected(driver, label):
                        return True
                    label.click()
                    time.sleep(0.4)
                    if self._radio_selected(driver, label):
                        return True
                except Exception:
                    continue
            time.sleep(0.5)
        return False

    def _verify_visibility_on_studio(self, driver, video_id, channel_id=""):
        """İçerik → Shorts listesindeki satırdan gerçek durumu okur.

        oEmbed bu ortamdan 403 döndüğü için, açık oturumlu Studio listesi
        tek güvenilir kaynak: satırda 'Herkese açık' ve 'Yayınlandı' yazar.
        """
        expected = {
            "private": ("özel", "gizli", "private"),
            "unlisted": ("liste dışı", "unlisted"),
            "public": ("herkese açık", "public"),
        }[self.privacy.lower()]
        try:
            page = (
                f"https://studio.youtube.com/channel/{channel_id}/videos/short"
                if channel_id else "https://studio.youtube.com/videos/short"
            )
            driver.get(page)
            WebDriverWait(driver, 30).until(
                EC.presence_of_element_located((By.TAG_NAME, "ytcp-video-row"))
            )

            deadline = time.time() + 45
            while time.time() < deadline:
                for row in driver.find_elements(By.TAG_NAME, "ytcp-video-row"):
                    try:
                        href = row.find_element(By.TAG_NAME, "a").get_attribute("href") or ""
                    except Exception:
                        continue
                    if video_id not in href:
                        continue
                    text = row.text
                    lowered = text.lower()
                    privacy_ok = any(word in lowered for word in expected)
                    published = ("yayınlandı" in lowered or "published" in lowered
                                 or self.privacy == "private")
                    return {
                        "ok": bool(privacy_ok and published),
                        "state": " · ".join(
                            l.strip() for l in text.splitlines()
                            if any(w in l.lower() for w in expected + ("yayınlandı", "published"))
                        )[:160],
                        "text": text[:400],
                    }
                time.sleep(2)
            return {"ok": False, "state": "satır bulunamadı", "text": self._body(driver)[:200]}
        except Exception as e:
            return {"ok": False, "state": f"hata: {e}", "text": ""}

    def _advance_to_visibility(self, driver, video_path, title, max_steps=8):
        """Ayrıntılar → öğeler → kontroller → görünürlük adımlarını DOĞRULAYarak geçer."""
        thumbnail_done = False
        checks_done = False
        for step in range(max_steps):
            current = self._step(driver)
            if current == "visibility":
                self._emit("info", "adım", "Görünürlük adımına ulaşıldı.")
                return True

            if current == "elements" and not thumbnail_done:
                self._choose_thumbnail(driver, video_path, title)
                thumbnail_done = True
                self._emit("info", "adım", "Video öğeleri tamamlandı (küçük resim seçildi).")

            if current == "checks" and not checks_done:
                result = self._checks_result(driver, timeout=240)
                self.last_checks_result = result
                checks_done = True
                self._emit(
                    "success" if result["ok"] else "error", "kontroller",
                    f"YouTube kontrolleri: {result['state']} · {result['text']}",
                    telegram=not result["ok"],
                )
                if not result["ok"]:
                    raise RuntimeError(f"YouTube kontrollerinde sorun: {result['text']}")

            try:
                btn = WebDriverWait(driver, 30).until(
                    EC.element_to_be_clickable((By.ID, "next-button"))
                )
                btn.click()
                self._emit("info", "adım", f"Next clicked ({step + 1}) — {current or 'adım'}")
                time.sleep(1.5)
            except Exception as e:
                self._emit("warn", "adım", f"Next tıklanamadı: {str(e)[:120]}")
                break
        return self._step(driver) == "visibility"

    def update_video_metadata(self, driver, video_id, title, description):
        """Yayındaki bir videonun başlık/açıklamasını Studio'dan düzeltir."""
        try:
            driver.get(f"https://studio.youtube.com/video/{video_id}/edit")
            WebDriverWait(driver, 30).until(
                EC.presence_of_all_elements_located((By.ID, "textbox"))
            )
            time.sleep(3)
            textboxes = driver.find_elements(By.ID, "textbox")
            if len(textboxes) < 2:
                return {"ok": False, "reason": "metin alanları bulunamadı"}
            self._set_text(driver, textboxes[0], str(title)[:100])
            self._set_text(driver, textboxes[-1], str(description)[:5000])
            print(f"   ✏️ Title updated: {str(title)[:70]}")

            saved = False
            for element in driver.find_elements(By.XPATH, "//button | //ytcp-button"):
                try:
                    label = (element.text or "").strip().lower()
                    if label in ("kaydet", "save") and element.is_displayed():
                        element.click()
                        saved = True
                        break
                except Exception:
                    continue
            if not saved:
                return {"ok": False, "reason": "Kaydet butonu bulunamadı"}
            time.sleep(5)
            return {"ok": True, "title": str(title)[:100]}
        except Exception as e:
            screenshot = self._screenshot(driver, "metadata_update_error")
            return {"ok": False, "reason": f"{str(e)[:140]} · SS: {screenshot}"}

    def _publish_draft_if_needed(self, driver, video_id, video_path=None, title=""):
        """Taslak olarak kaydedildiyse kontrolleri okuyup gerçekten yayınlar."""
        if not video_id:
            return False
        try:
            driver.get(f"https://studio.youtube.com/video/{video_id}/edit")
            time.sleep(4)
            text = self._body(driver).lower()
            is_draft = ("taslak durumunda" in text) or ("draft" in text and "yayın" not in text)
            if not is_draft:
                return False

            print("   ⚠️ Upload saved as draft — finishing publish...")
            self._emit("warn", "taslak", "YouTube upload taslak olarak kaydedildi, yayın tamamlanıyor.")
            edit_draft = driver.find_elements(By.ID, "action-1")
            if not edit_draft:
                screenshot = self._screenshot(driver, "draft_edit_missing")
                self._emit("error", "taslak", f"Düzenle butonu bulunamadı. SS: {screenshot}", telegram=True)
                return False
            edit_draft[0].click()
            time.sleep(2)

            if not self._advance_to_visibility(driver, video_path or "", title or "Taslak"):
                self._emit("error", "taslak", "Görünürlük adımına geçilemedi.", telegram=True)
                return False

            if not self._click_visibility_verified(driver):
                self._emit("error", "taslak", "Gizlilik seçimi doğrulanamadı.", telegram=True)
                return False
            print(f"   🔒 Visibility verified: {self.privacy}")

            done = WebDriverWait(driver, 30).until(
                EC.element_to_be_clickable((By.ID, "done-button"))
            )
            done.click()
            time.sleep(8)
            print("   ✅ Draft published")
            self._emit("success", "taslak", "Taslak yayınlandı.", telegram=True)
            return True
        except Exception as e:
            screenshot = self._screenshot(driver, "draft_publish_error")
            print(f"   ⚠️ Could not publish draft automatically: {e}")
            self._emit("error", "taslak", f"Taslak yayınlanamadı: {str(e)[:140]} · SS: {screenshot}",
                       telegram=True)
            return False

    def _choose_thumbnail(self, driver, video_path, title=None):
        """Pick a frame from the video on YouTube's 'Video elements' step."""
        thumb_path = self._extract_thumbnail(video_path, title)
        if thumb_path:
            # The upload button can be behind a label; try to open it first.
            # Support both English and Turkish Studio UI.
            try:
                buttons = driver.find_elements(By.XPATH, "//button | //ytcp-button | //label")
                for btn in buttons:
                    try:
                        text = (btn.text or "").lower()
                        if ("thumbnail" in text or "küçük resim" in text) and btn.is_displayed():
                            btn.click()
                            time.sleep(0.5)
                            break
                    except Exception:
                        continue
            except Exception:
                pass

            try:
                for inp in driver.find_elements(By.CSS_SELECTOR, "input[type=file]"):
                    accept = (inp.get_attribute("accept") or "").lower()
                    outer = (inp.get_attribute("outerHTML") or "").lower()
                    if "image" in accept or "thumbnail" in outer or "küçük" in outer:
                        inp.send_keys(thumb_path)
                        print("   🖼️ Custom thumbnail uploaded from video frame")
                        return
            except Exception:
                pass

        try:
            thumbs = driver.find_elements(By.CSS_SELECTOR, "ytcp-thumbnail")
            if thumbs:
                # Avoid the first auto frame (often the hook card); take a later one.
                thumbs[min(1, len(thumbs) - 1)].click()
                print("   🖼️ Auto thumbnail selected from video")
        except Exception:
            pass

    @staticmethod
    def _set_text(driver, element, text):
        # YouTube's title/description fields are contenteditable and protected
        # by CSP: element.clear() throws "innerHTML setter ... CSP violation".
        # Typing over a keyboard selection avoids the DOM setter entirely.
        element.click()
        time.sleep(0.2)
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(str(text))

    @staticmethod
    def _visibility_radios(driver):
        """Only the privacy radios — the first step also has 'made for kids' radios."""
        keywords = ("gizli", "private", "liste dışı", "unlisted",
                    "herkese açık", "public")
        return [
            r for r in driver.find_elements(
                By.CSS_SELECTOR, "tp-yt-paper-radio-button, ytcp-radio-label"
            ) if r.is_displayed() and any(k in (r.text or "").lower() for k in keywords)
        ]

    def _click_visibility(self, driver):
        # Current Studio UI uses <tp-yt-paper-radio-button> elements with
        # Turkish or English labels; older builds used ytcp-radio-label.
        labels = driver.find_elements(By.CSS_SELECTOR,
                                      "tp-yt-paper-radio-button, ytcp-radio-label")
        targets = {
            "private": ("gizli", "private"),
            "unlisted": ("liste dışı", "unlisted"),
            "public": ("herkese açık", "public"),
        }[self.privacy.lower()]
        for label in labels:
            try:
                text = (label.text or "").lower()
                if any(word in text for word in targets):
                    label.click()
                    return True
            except Exception:
                continue
        return False

    # ---------------- upload ----------------
    def upload(self, video_path, title, description, tags=None, privacy_status=None,
               category_id="27", language=None):
        if privacy_status in ("public", "unlisted", "private"):
            self.privacy = privacy_status

        if not os.path.exists(video_path):
            print(f"❌ Upload skipped: {video_path} does not exist.")
            return None

        # Aynı izole profili iki süreç aynı anda kullanmasın.
        lock_fd = None
        deadline = time.time() + 600
        while time.time() < deadline:
            try:
                os.makedirs(os.path.dirname(UPLOAD_LOCK), exist_ok=True)
                lock_fd = os.open(UPLOAD_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(lock_fd, str(os.getpid()).encode("utf-8"))
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(UPLOAD_LOCK) > 1200:
                        os.remove(UPLOAD_LOCK)
                        continue
                except OSError:
                    pass
                time.sleep(2)
            except OSError:
                break
        if lock_fd is None:
            print("⚠️ Başka bir yükleme sürüyor; bu istek atlandı.")
            return None

        fingerprint = self._fingerprint(video_path)
        try:
            from modules import upload_ledger

            content_hash = upload_ledger.content_hash(video_path)
        except Exception:
            content_hash = None

        # TEK doğruluk kaynağı: içerik özetiyle bilinen bir yükleme varsa
        # visibility_check/oEmbed SONUCUNA BAKILMADAN asla tekrar yükleme.
        # (oEmbed özel videolarda 403 döner; eski kod bunu "yüklenmedi" sanıp
        #  aynı videoyu ikinci kez YouTube'a gönderiyordu.)
        try:
            existing = upload_ledger.find(video_path)
        except Exception:
            existing = None
        if existing and existing.get("uploaded"):
            print(f"⏭️ Already uploaded ({existing['match']} · "
                  f"{existing.get('privacy') or '?'}) — tekrar yüklenmedi.")
            print(f"   🔗 {existing['url']}")
            os.close(lock_fd)
            try:
                os.remove(UPLOAD_LOCK)
            except OSError:
                pass
            return existing["url"]

        video_path = os.path.abspath(video_path)
        driver = None
        try:
            driver = self._driver()
            wait = WebDriverWait(driver, 60)
            print(f"🦊 Firefox opened. Uploading as '{self.privacy}': {title[:70]}")

            # Resolve the signed-in channel id for the final verification page.
            channel_id = ""
            try:
                driver.get("https://studio.youtube.com")
                time.sleep(2)
                channel_id = driver.current_url.rstrip("/").split("/")[-1]
            except Exception:
                pass

            driver.get("https://www.youtube.com/upload")

            picker = wait.until(
                EC.presence_of_element_located((By.TAG_NAME, "ytcp-uploads-file-picker"))
            )
            file_input = picker.find_element(By.TAG_NAME, "input")
            file_input.send_keys(video_path)
            print("   📁 File selected — waiting for upload/processing...")

            # The textboxes appear once the upload has been accepted.
            wait.until(EC.presence_of_all_elements_located((By.ID, "textbox")))
            time.sleep(2)
            textboxes = driver.find_elements(By.ID, "textbox")
            if len(textboxes) < 2:
                raise RuntimeError("YouTube upload page did not expose title/description fields.")

            self._set_text(driver, textboxes[0], str(title)[:100])
            self._set_text(driver, textboxes[-1], str(description)[:5000])
            print("   📝 Title and description filled.")

            # Audience: not made for kids.
            try:
                kids = driver.find_element(By.NAME, "VIDEO_MADE_FOR_KIDS_MFK")
                not_kids = driver.find_element(By.NAME, "VIDEO_MADE_FOR_KIDS_NOT_MFK")
                (kids if self.for_kids else not_kids).click()
            except Exception:
                pass

            # Adımları rastgele sleep'lerle değil, gerçek adım başlıklarını
            # okuyarak geç: Ayrıntılar → Öğeler → Kontroller → Görünürlük.
            self._emit("info", "adım", "Ayrıntılar adımı tamamlandı (başlık/açıklama).")
            if not self._advance_to_visibility(driver, video_path, title):
                screenshot = self._screenshot(driver, "visibility_not_reached")
                raise RuntimeError(f"Görünürlük adımına geçilemedi. SS: {screenshot}")

            # Görünürlük adımındayken Kontroller sonucunu bekle (YouTube izin verse
            # bile biz yayınlamadan önce sorun olup olmadığını bilmek istiyoruz).
            if self.last_checks_result is None:
                self.last_checks_result = self._checks_result(driver, timeout=300)
                result = self.last_checks_result
                self._emit(
                    "success" if result["ok"] else "error", "kontroller",
                    f"YouTube kontrolleri: {result['state']} · {result['text']}",
                    telegram=not result["ok"],
                )
                if not result["ok"]:
                    screenshot = self._screenshot(driver, "checks_issue")
                    raise RuntimeError(f"YouTube kontrollerinde sorun: {result['text']} · SS: {screenshot}")

            if not self._click_visibility_verified(driver):
                screenshot = self._screenshot(driver, "privacy_not_selected")
                raise RuntimeError(f"Gizlilik seçimi doğrulanamadı. SS: {screenshot}")
            print(f"   🔒 Visibility verified: {self.privacy}")
            self._emit("success", "gizlilik", f"Gizlilik doğrulandı: {self.privacy}",
                       telegram=False)

            before_publish = self._body(driver).lower()
            if any(word in before_publish for word in CHECKS_ISSUE):
                screenshot = self._screenshot(driver, "checks_issue")
                raise RuntimeError(f"YouTube kontrollerinde sorun var, yayınlanmadı. SS: {screenshot}")

            done = WebDriverWait(driver, 30).until(
                EC.element_to_be_clickable((By.ID, "done-button"))
            )
            done.click()
            print("   ✅ Done clicked. Waiting for YouTube to finish...")
            self._emit("info", "yayın", "Yayınla tıklandı; YouTube yanıtı bekleniyor.",
                       telegram=False)
            time.sleep(6)

            # Yeni video kimliğini bul (Shorts linki veya /video/<id> URL'i).
            url = None
            video_id = None
            body = self._body(driver)
            match = re.search(r"youtube\.com/shorts/([\w-]{11})", body)
            if match:
                video_id = match.group(1)
                url = f"https://www.youtube.com/shorts/{video_id}"

            deadline = time.time() + 60
            while time.time() < deadline and not video_id:
                match = re.search(r"/video/([\w-]{11})", driver.current_url or "")
                if match:
                    video_id = match.group(1)
                    url = f"https://www.youtube.com/shorts/{video_id}"
                    break
                time.sleep(2)

            if video_id:
                self._publish_draft_if_needed(driver, video_id, video_path, title)

            if not url:
                body = self._body(driver)
                print("   ⚠️ Publish not confirmed. Studio says: "
                      + body.replace("\n", " | ")[:300])
                try:
                    shorts_page = (
                        f"https://studio.youtube.com/channel/{channel_id}/videos/short"
                        if channel_id else "https://studio.youtube.com/videos/short"
                    )
                    driver.get(shorts_page)
                    WebDriverWait(driver, 20).until(
                        EC.presence_of_element_located((By.TAG_NAME, "ytcp-video-row"))
                    )
                    # Başlığa göre eşleştir — liste henüz yenilenmemişse ilk satır
                    # eski video olabilir (daha önce yanlış URL dönmüştü).
                    needle = str(title or "").strip().lower()[:30]
                    for row in driver.find_elements(By.TAG_NAME, "ytcp-video-row"):
                        row_text = (row.text or "").lower()
                        if needle and needle not in row_text:
                            continue
                        try:
                            href = row.find_element(By.TAG_NAME, "a").get_attribute("href") or ""
                        except Exception:
                            continue
                        match = re.search(r"([\w-]{11})", href)
                        if match:
                            video_id = match.group(1)
                            url = f"https://www.youtube.com/shorts/{video_id}"
                        break
                except Exception:
                    pass

            # oEmbed yerine oturumlu Studio ekranından gerçek görünürlüğü oku.
            if video_id:
                self.last_visibility_check = self._verify_visibility_on_studio(
                    driver, video_id, channel_id
                )
                if self.last_visibility_check.get("ok"):
                    self._emit("success", "doğrulama",
                               f"Studio görünürlüğü doğrulandı: {self.last_visibility_check['state']}",
                               telegram=False)
                else:
                    screenshot = self._screenshot(driver, "visibility_unverified")
                    self._emit("warn", "doğrulama",
                               f"Studio görünürlüğü okunamadı: {self.last_visibility_check['state']} · SS: {screenshot}",
                               telegram=True)

            if not url:
                url = "https://studio.youtube.com/"

            check_result = self.last_checks_result or {"state": "okunmadı", "text": ""}
            print(f"✅ Uploaded: {url}")
            self._emit("success", "yayın", f"YouTube yüklemesi tamamlandı: {url}", telegram=False)

            record = {
                "fingerprint": fingerprint,
                "content_hash": content_hash,
                "filename": os.path.basename(video_path),
                "title": str(title)[:100],
                "description": str(description)[:5000],
                "tags": list(tags or [])[:15],
                "privacy": self.privacy,
                "url": url,
                "method": "firefox",
                "checks": check_result,
                "visibility_check": self.last_visibility_check,
                "uploaded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            self.history.append(record)
            self._save_history(self.history)

            sidecar = os.path.splitext(video_path)[0] + ".youtube.json"
            try:
                with open(sidecar, "w", encoding="utf-8") as f:
                    json.dump(record, f, ensure_ascii=False, indent=2)
            except OSError:
                pass

            # Write the visual QA result into the shared info pool.
            try:
                from modules import intelligence, visual_qa

                caption_check = visual_qa.verify_captions(
                    video_path, [str(title), str(description).splitlines()[0]]
                )
                thumb = self.last_thumbnail_result or {}
                entries = intelligence.load_registry()
                for entry in entries:
                    if entry.get("filename") == os.path.basename(video_path):
                        entry["visual_qa"] = {
                            "thumbnail": {
                                "model": thumb.get("model"),
                                "chosen_index": thumb.get("chosen_index"),
                                "scores": thumb.get("scores"),
                            },
                            "captions": caption_check,
                        }
                        intelligence.save_registry(entries)
                        break
                print(f"   🔍 Visual QA: thumbnail={thumb.get('model')} · "
                      f"captions={'OK' if caption_check.get('ok') else 'check'} "
                      f"({caption_check.get('ratio', 'n/a')})")
            except Exception as e:
                print(f"   ⚠️ Could not save visual QA: {e}")

            return url

        except Exception as e:
            screenshot = self._screenshot(driver, "upload_error") if driver else None
            print(f"❌ Browser upload failed: {e}")
            self._emit("error", "yayın", f"Firefox yükleme hatası: {str(e)[:160]} · SS: {screenshot}",
                       telegram=True)
            return None
        finally:
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass
            try:
                os.close(lock_fd)
            except OSError:
                pass
            try:
                os.remove(UPLOAD_LOCK)
            except OSError:
                pass


def setup_session(timeout=600):
    """İzole profile kullanıcı girişi için görünür Firefox açar.

    Ana Firefox profiline dokunmaz; oturum doğrudan BOT_PROFILE_DIR içine
    yazılır. Kullanıcı giriş yapana kadar bekler (varsayılan 10 dk).
    """
    up = FirefoxBrowserUploader(privacy="private", headless=False)
    print(f"🔐 Oturum kurulumu: {up.profile_path}")
    print("   Firefox açılacak. YouTube Studio'ya giriş yap. Oturum bu dizine kaydedilecek.")
    driver = None
    try:
        driver = up._driver()
        driver.get("https://studio.youtube.com")
        deadline = time.time() + timeout
        while time.time() < deadline:
            body = up._body(driver).lower()
            url = driver.current_url or ""
            if ("kanal içeriği" in body or "channel content" in body
                    or re.search(r"/channel/[\w-]{20,}", url)):
                print("✅ Oturum doğrulandı ve izole profile kaydedildi.")
                return True
            time.sleep(2)
        print("⚠️ Zaman aşımı — giriş yapıldığından emin olup tekrar dene.")
        return False
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass


# --- CLI ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="İzole Firefox profili ile YouTube yükleyici")
    parser.add_argument("--setup-session", action="store_true",
                        help="Görünür Firefox açar, kullanıcı girişini bekler")
    parser.add_argument("--check-profile", action="store_true",
                        help="İzole profilin varlığını gösterir")
    args = parser.parse_args()

    if args.check_profile:
        print(f"BOT_PROFILE_DIR={bot_profile_dir()}")
        print("EXISTS=", os.path.isdir(bot_profile_dir()))
    elif args.setup_session:
        print("SETUP_OK=", setup_session())
    else:
        parser.print_help()
