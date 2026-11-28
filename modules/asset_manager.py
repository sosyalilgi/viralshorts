import os
import requests
import random
import hashlib
import shutil
import subprocess
from dotenv import load_dotenv

from modules import image_gen, media_client, quiet, video_gen


class AssetManager:
    """
    Supplies two vertical clips per scene.

    Provider priority (auto mode): Pexels -> Pixabay -> Coverr -> local
    generator. Set STOCK_PROVIDER to force one of: pexels, pixabay, coverr,
    local. If a network provider returns nothing, that clip falls back to a
    locally generated gradient so a run never dies over stock footage.
    """

    PALETTES = [
        ("0x0f2027", "0x203a43", "0x2c5364"),
        ("0x141e30", "0x243b55", "0x2b4162"),
        ("0x1a2a6c", "0x6a11cb", "0x2575fc"),
        ("0x0f3443", "0x34e89e", "0x155799"),
        ("0x2b1055", "0x7597de", "0x512b81"),
        ("0x1d2b64", "0xf8c790", "0x16122c"),
        ("0x093028", "0x237a57", "0x123c3d"),
        ("0x3a1c71", "0xd76d77", "0xffaf7b"),
    ]

    PROVIDER_LABELS = {
        "pexels": "Pexels API",
        "pixabay": "Pixabay API",
        "coverr": "Coverr API",
        "local": "LOCAL (no API key needed) — animated gradient clips",
    }

    def __init__(self, style=None):
        load_dotenv()
        # Kategori stili (parchment / blueprint / newsprint) görsel prompt'una gider.
        self.style = style
        self.ai_image_enabled = media_client.flag("AI_IMAGE_ENABLED")
        self.ai_image_hook_only = media_client.flag("AI_IMAGE_HOOK_ONLY", True)
        self.ai_video_enabled = media_client.flag("AI_VIDEO_ENABLED")
        self.ai_video_hook_only = media_client.flag("AI_VIDEO_HOOK_ONLY", True)
        self._image_clips = set()
        self._video_clips = set()

        def valid(value):
            value = (value or "").strip()
            return bool(value) and not value.startswith("your_")

        self.keys = {
            "pexels": os.getenv("PEXELS_API_KEY"),
            "pixabay": os.getenv("PIXABAY_API_KEY"),
            "coverr": os.getenv("COVERR_API_KEY"),
        }
        preferred = (os.getenv("STOCK_PROVIDER") or "auto").strip().lower()

        if preferred == "local":
            self.provider = "local"
        elif preferred in self.keys and valid(self.keys[preferred]):
            self.provider = preferred
        elif preferred in ("auto", ""):
            self.provider = next(
                (name for name in ("pexels", "pixabay", "coverr") if valid(self.keys[name])),
                "local",
            )
        else:
            print(f"⚠️ Unknown STOCK_PROVIDER='{preferred}'. Falling back to local clips.")
            self.provider = "local"

        print(f"🎞️ Stock source: {self.PROVIDER_LABELS[self.provider]}")

        # Opsiyonel ComfyUI (Wan 2.2 5B) katmanı. Varsayılan KAPALI'dır.
        # COMFYUI_URL boşsa hiçbir GPU/sunucu çağrısı yapılmaz; ücretsiz
        # stok hattı (Pexels/Pixabay/Coverr veya yerel gradient) çalışır.
        self.comfy = None
        comfy_url = (os.getenv("COMFYUI_URL") or "").strip()
        comfy_flag = (os.getenv("COMFYUI_ENABLED") or "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        self.comfy_enabled = comfy_flag and bool(comfy_url)
        if comfy_flag and not comfy_url:
            print("ℹ️ COMFYUI_ENABLED=true ama COMFYUI_URL boş — normal stok modu kullanılıyor.")
        self.comfy_hook_only = (os.getenv("COMFYUI_HOOK_ONLY") or "").strip().lower() not in (
            "0", "false", "no", "off"
        )
        self.comfy_hook_clips = (os.getenv("COMFYUI_HOOK_CLIPS") or "a").strip().lower()
        self.comfy_scenes = {
            int(part) for part in (os.getenv("COMFYUI_SCENES") or "").split(",")
            if part.strip().isdigit()
        }
        if self.comfy_enabled:
            try:
                from modules.comfyui_client import ComfyUIClient

                self.comfy = ComfyUIClient()
                mode = "sadece hook sahnesi" if self.comfy_hook_only else "tüm sahneler"
                if self.comfy_scenes:
                    mode = f"sahne {sorted(self.comfy_scenes)}"
                print(f"🎨 ComfyUI: açık ({mode}) → {self.comfy.base_url}")
            except Exception as e:
                print(f"⚠️ ComfyUI istemcisi yüklenemedi ({e}); stok görsel kullanılacak.")
                self.comfy = None

        self.assets_dir = os.path.join(os.getcwd(), "assets", "video_clips")
        os.makedirs(self.assets_dir, exist_ok=True)
        self.last_manifest = []

    def _use_comfy(self, scene_id, suffix):
        """Bu sahne/klibin AI ile üretilip üretilmeyeceğine karar verir."""
        if not self.comfy:
            return False
        if self.comfy_scenes:
            return scene_id in self.comfy_scenes
        if self.comfy_hook_only:
            return scene_id == 1 and (
                self.comfy_hook_clips == "ab" or suffix == "a"
            )
        return True

    # ------------------------------------------------------------------
    # Local fallback
    # ------------------------------------------------------------------
    def generate_local_video(self, query, filename):
        """Create a deterministic 9:16 animated gradient clip with FFmpeg."""
        save_path = os.path.join(self.assets_dir, filename)
        if os.path.exists(save_path):
            return save_path

        digest = hashlib.md5(query.encode("utf-8")).hexdigest()
        c0, c1, c2 = self.PALETTES[int(digest[0], 16) % len(self.PALETTES)]
        speed = 0.012 + (int(digest[1], 16) % 5) * 0.004
        duration = 6

        ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
        filter_str = (
            f"gradients=s=1080x1920:c0={c0}:c1={c1}:c2={c2}"
            f":nb_colors=3:speed={speed:.3f}:d={duration}:r=25"
        )
        cmd = [
            ffmpeg_bin, "-y", "-f", "lavfi", "-i", filter_str,
            "-c:v", "libx264", "-preset", "fast", "-crf", "26",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            save_path,
        ]

        try:
            result = quiet.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                print(f"      ❌ Local video generation failed: {result.stderr[-300:]}")
                return None
            return save_path
        except Exception as e:
            print(f"      ❌ Local video generation failed: {e}")
            return None

    # ------------------------------------------------------------------
    # Network providers
    # ------------------------------------------------------------------
    def _search_pexels(self, query, duration_min=4):
        response = requests.get(
            "https://api.pexels.com/videos/search",
            headers={"Authorization": self.keys["pexels"]},
            params={"query": query, "per_page": 5, "orientation": "portrait", "size": "medium"},
            timeout=12,
        )
        if response.status_code != 200:
            print(f"      ⚠️ Pexels API error: {response.status_code}")
            return None

        videos = response.json().get("videos") or []
        valid = [v for v in videos if v.get("duration", 0) >= duration_min] or videos
        if not valid:
            return None

        chosen = random.choice(valid)
        files = sorted(
            chosen.get("video_files") or [],
            key=lambda x: x.get("width", 0) * x.get("height", 0),
            reverse=True,
        )
        return files[0].get("link") if files else None

    def _search_pixabay(self, query, duration_min=4):
        response = requests.get(
            "https://pixabay.com/api/videos/",
            params={
                "key": self.keys["pixabay"],
                "q": query,
                "per_page": 10,
                "safesearch": "true",
                "order": "popular",
            },
            timeout=12,
        )
        if response.status_code != 200:
            print(f"      ⚠️ Pixabay API error: {response.status_code} — {response.text[:120]}")
            return None

        vertical, horizontal = [], []
        for hit in response.json().get("hits") or []:
            if hit.get("duration", 0) < duration_min:
                continue
            medium = (hit.get("videos") or {}).get("medium") or {}
            url = medium.get("url")
            if not url:
                continue
            if medium.get("width", 0) < medium.get("height", 0):
                vertical.append(url)
            else:
                horizontal.append(url)

        pool = vertical or horizontal
        return random.choice(pool) if pool else None

    def _search_coverr(self, query, duration_min=4):
        base = "https://api.coverr.co/videos"
        common = {
            "api_key": self.keys["coverr"],
            "query": query,
            "page_size": 10,
            "urls": "true",
        }
        for extra in ({"filter": "is_vertical:true"}, {}):
            response = requests.get(base, params={**common, **extra}, timeout=12)
            if response.status_code != 200:
                print(f"      ⚠️ Coverr API error: {response.status_code}")
                return None
            payload = response.json()
            hits = payload.get("hits") if isinstance(payload, dict) else payload
            urls = []
            for hit in hits or []:
                mp4 = (hit.get("urls") or {}).get("mp4")
                if mp4:
                    urls.append(mp4)
            if urls:
                return random.choice(urls)
        return None

    def search_video(self, query, duration_min=4):
        """Search the active provider; simplify the query once if no results."""
        print(f"   🔍 Searching {self.provider} for: '{query}'...")
        searchers = {
            "pexels": self._search_pexels,
            "pixabay": self._search_pixabay,
            "coverr": self._search_coverr,
        }
        searcher = searchers.get(self.provider)
        if not searcher:
            return None

        result = searcher(query, duration_min)
        if not result and " " in query:
            simple = query.split()[-1]
            print(f"      ⚠️ No results. Retrying with '{simple}'...")
            result = searcher(simple, duration_min)
        return result

    # ------------------------------------------------------------------
    # Download and orchestration
    # ------------------------------------------------------------------
    def download_video(self, url, filename):
        """Downloads the video content to a local file."""
        save_path = os.path.join(self.assets_dir, filename)

        if os.path.exists(save_path):
            return save_path

        try:
            headers = {"User-Agent": "Mozilla/5.0 (AutoShorts-AI)"}
            with requests.get(url, stream=True, headers=headers, timeout=20) as r:
                r.raise_for_status()
                with open(save_path, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        f.write(chunk)
            return save_path
        except Exception as e:
            print(f"      ❌ Error downloading {filename}: {e}")
            return None

    def get_videos(self, script_data):
        """Returns [(path_a, path_b), ...] — two vertical clips per scene."""
        print("🎥 Starting Double-Feature Video Download...")
        video_pairs = []
        self.last_manifest = []
        self._image_clips.clear()
        self._video_clips.clear()

        ai_used = set()

        for scene in script_data:
            scene_id = scene['id']
            query_a = scene.get('visual_1', scene.get('keywords', 'abstract'))
            query_b = scene.get('visual_2', query_a)

            def fetch(query, suffix):
                # Cache key includes provider + query so a new script or a new
                # stock provider never reuses an unrelated cached clip.
                digest = hashlib.md5(
                    f"{self.provider}:{query}:{scene_id}:{suffix}".encode("utf-8")
                ).hexdigest()[:10]

                # 1) AI üretimi (opsiyonel). Başarısız olursa sessizce stoka düşer.
                if self._use_comfy(scene_id, suffix):
                    ai_name = f"ai_{digest}_scene_{scene_id}_{suffix}.mp4"
                    ai_path = os.path.join(self.assets_dir, ai_name)
                    prompt = self.comfy.build_text_prompt(query, scene.get("text", ""))
                    if os.path.exists(ai_path):
                        print(f"      ♻️ AI klip önbellekte: {ai_name}")
                        ai_used.add(suffix)
                        return ai_path
                    if self.comfy.generate_video(prompt, ai_path):
                        ai_used.add(suffix)
                        return ai_path
                    # AI klipi sağlanamadı: aynı isimle stok indirilecek.

                filename = f"{digest}_scene_{scene_id}_{suffix}.mp4"

                # 2) Stok provider (local seçiliyse atlanır)
                if self.provider != "local":
                    url = self.search_video(query)
                    if url:
                        path = self.download_video(url, filename)
                        if path:
                            return path

                # 3) AI video (opsiyonel) — önce video, kota dolarsa görsele düşer
                if self.ai_video_enabled and (
                    not self.ai_video_hook_only or scene_id == 1
                ):
                    video = video_gen.generate(query, self.style)
                    if video:
                        self._video_clips.add(os.path.basename(video))
                        return video

                # 4) AI görsel (opsiyonel) — stok boşsa, varsayılan sadece hook
                if self.ai_image_enabled and (
                    not self.ai_image_hook_only or scene_id == 1
                ):
                    image = image_gen.generate(query, self.style)
                    if image:
                        ai_name = f"ai_{digest}_scene_{scene_id}_{suffix}.mp4"
                        clip = image_gen.animate(image, ai_name)
                        if clip:
                            self._image_clips.add(os.path.basename(clip))
                            return clip

                # 5) Yerel gradient — hiçbir katman çalışmazsa garanti fallback
                print(f"      ⚠️ Clip {suffix} unavailable — using local gradient fallback.")
                return self.generate_local_video(
                    f"{query} {scene_id} {suffix}", filename
                )

            ai_used.clear()
            path_a = fetch(query_a, "a")
            path_b = fetch(query_b, "b")
            scene_ai = sorted(ai_used)

            if not path_a and path_b:
                path_a = path_b
                print(f"      ⚠️ Scene {scene_id} Clip A missing. Using Clip B for both.")
            if not path_b and path_a:
                path_b = path_a
                print(f"      ⚠️ Scene {scene_id} Clip B missing. Using Clip A for both.")

            if path_a and path_b:
                video_pairs.append((path_a, path_b))
                used_ai_image = any(
                    os.path.basename(clip) in self._image_clips
                    for clip in (path_a, path_b)
                )
                used_ai_video = any(
                    os.path.basename(clip) in self._video_clips
                    for clip in (path_a, path_b)
                )
                self.last_manifest.append({
                    "scene_id": scene_id,
                    "query_a": query_a,
                    "query_b": query_b,
                    "clip_a": os.path.basename(path_a),
                    "clip_b": os.path.basename(path_b),
                    "provider": self.provider,
                    "api_used": self.provider in ("pexels", "pixabay", "coverr"),
                    "ai_clips": scene_ai,
                    "ai_image": used_ai_image,
                    "ai_video": used_ai_video,
                    "ai_provider": (
                        "freellm/cogvideox-flash" if used_ai_video
                        else "freellm/flux" if used_ai_image
                        else "comfyui/wan2.2-5b" if scene_ai else None
                    ),
                })
                print(f"   ✅ Scene {scene_id} Ready (A + B).")
            else:
                print(f"   ❌ Scene {scene_id} Completely Failed (No videos found).")
                video_pairs.append(None)

        return video_pairs


# --- TESTING ---
if __name__ == "__main__":
    manager = AssetManager()
    test_script = [
        {
            "id": 1,
            "visual_1": "cyberpunk city neon",
            "visual_2": "hacker typing computer",
        }
    ]
    print("🎥 Assets Downloaded:", manager.get_videos(test_script))
