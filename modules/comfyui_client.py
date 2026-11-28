"""ComfyUI (Wan 2.2 TI2V 5B) istemcisi — opsiyonel AI video üretimi.

Bu modül harici bir ComfyUI sunucusuna (yerel veya kiralık GPU pod'u)
HTTP üzerinden bağlanır, Wan 2.2 5B iş akışını kuyruğa alır, bitişi bekler
ve üretilen klibi indirip FFmpeg ile projeye uygun MP4'e çevirir.

Güvenlik:
- URL, token ve başlıklar SADECE ortam değişkenlerinden okunur; kodda sabit
  değer yoktur.
- Bağlantı kurulamazsa veya üretim başarısız olursa hata fırlatılmaz;
  AssetManager stok görsele (veya yerel gradyana) düşer. Yani AI kapalıyken
  hat çalışmaya devam eder.

Referans workflow: Comfy-Org/workflow_templates → video_wan2_2_5B_ti2v.json
"""

import hashlib
import json
import os
import random
import shutil
import subprocess
import time

import requests
from dotenv import load_dotenv

from modules import quiet

DEFAULT_NEGATIVE = (
    "overexposed, low quality, worst quality, blurry, static, still image, "
    "watermark, text, subtitles, captions, logo, deformed hands, extra fingers, "
    "bad face, distorted anatomy, jpeg artifacts, cluttered background, ugly"
)

MODEL_DEFAULTS = {
    "unet": "wan2.2_ti2v_5B_fp16.safetensors",
    "clip": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
    "vae": "wan2.2_vae.safetensors",
}


def _env_int(name, default):
    try:
        value = int((os.getenv(name) or "").strip())
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


class ComfyUIClient:
    """Wan 2.2 5B TI2V üretimi için minimal, bağımlılıksız HTTP istemcisi."""

    def __init__(self):
        load_dotenv()
        # Boş bir COMFYUI_URL, "sunucu yok" anlamına gelir; varsayılan yerel
        # adrese düşülmez. Böylece hiçbir ek isteği/ücreti tetiklenmez.
        raw_url = os.getenv("COMFYUI_URL")
        default_url = "http://127.0.0.1:8188" if raw_url is None else ""
        self.base_url = (raw_url or default_url).strip().rstrip("/")
        self.api_key = (os.getenv("COMFYUI_API_KEY") or "").strip()
        self.auth_header = (os.getenv("COMFYUI_AUTH_HEADER") or "Authorization").strip()
        self.auth_prefix = (os.getenv("COMFYUI_AUTH_PREFIX") or "Bearer").strip()

        self.width = _env_int("COMFYUI_WIDTH", 480)
        self.height = _env_int("COMFYUI_HEIGHT", 832)
        self.frames = _env_int("COMFYUI_FRAMES", 121)
        self.fps = _env_int("COMFYUI_FPS", 24)
        self.steps = _env_int("COMFYUI_STEPS", 20)
        self.cfg = float(os.getenv("COMFYUI_CFG") or 5)
        self.shift = float(os.getenv("COMFYUI_SHIFT") or 8)
        self.timeout = _env_int("COMFYUI_TIMEOUT", 1800)
        self.poll_interval = _env_int("COMFYUI_POLL_INTERVAL", 2)
        self.seed = _env_int("COMFYUI_SEED", 0)  # 0 = her klip için rastgele

        self.unet = (os.getenv("COMFYUI_UNET") or MODEL_DEFAULTS["unet"]).strip()
        self.clip = (os.getenv("COMFYUI_CLIP") or MODEL_DEFAULTS["clip"]).strip()
        self.vae = (os.getenv("COMFYUI_VAE") or MODEL_DEFAULTS["vae"]).strip()
        self.negative = (os.getenv("COMFYUI_NEGATIVE_PROMPT") or DEFAULT_NEGATIVE).strip()
        self.filename_prefix = (os.getenv("COMFYUI_FILENAME_PREFIX") or "autoshorts/hook").strip()

        # Cloudflare Access gibi ek başlıklar (JSON string):
        # {"CF-Access-Client-Id":"...","CF-Access-Client-Secret":"..."}
        self.extra_headers = {}
        raw_headers = (os.getenv("COMFYUI_EXTRA_HEADERS") or "").strip()
        if raw_headers:
            try:
                parsed = json.loads(raw_headers)
                if isinstance(parsed, dict):
                    self.extra_headers = {str(k): str(v) for k, v in parsed.items()}
            except (json.JSONDecodeError, TypeError):
                print("⚠️ COMFYUI_EXTRA_HEADERS geçersiz JSON — yok sayıldı.")

        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "AutoShorts-AI/ComfyUI-Client"})
        self.session.headers.update(self.extra_headers)
        if self.api_key:
            prefix = f"{self.auth_prefix} " if self.auth_prefix else ""
            self.session.headers[self.auth_header] = f"{prefix}{self.api_key}"

    # ------------------------------------------------------------------
    # Yapılandırma / yardımcı
    # ------------------------------------------------------------------
    def config_summary(self):
        return {
            "url": self.base_url,
            "model": self.unet,
            "resolution": f"{self.width}x{self.height}",
            "frames": self.frames,
            "fps": self.fps,
            "steps": self.steps,
            "authenticated": bool(self.api_key or self.extra_headers),
        }

    def _settings_fingerprint(self):
        """Aynı ayarlarla aynı klibi tekrar üretmemek için cache anahtarı."""
        payload = {
            "unet": self.unet, "clip": self.clip, "vae": self.vae,
            "size": [self.width, self.height, self.frames, self.fps],
            "sampler": [self.steps, self.cfg, self.shift],
        }
        return hashlib.md5(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:8]

    def build_prompt(self, prompt_text, seed=None):
        """ComfyUI API-format prompt (POST /prompt) sözlüğünü üretir.

        Düğüm isimleri ve bağlantılar Comfy-Org'un resmî
        video_wan2_2_5B_ti2v.json şablonundan alınmıştır. UI'daki
        widget değerleri API input isimlerine çevrilmiştir.
        """
        chosen_seed = int(seed or self.seed or random.randint(1, 2_147_483_647))
        return {
            "1": {
                "class_type": "UNETLoader",
                "inputs": {"unet_name": self.unet, "weight_dtype": "default"},
            },
            "2": {
                "class_type": "CLIPLoader",
                "inputs": {"clip_name": self.clip, "type": "wan", "device": "default"},
            },
            "3": {
                "class_type": "VAELoader",
                "inputs": {"vae_name": self.vae},
            },
            "4": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": prompt_text, "clip": ["2", 0]},
            },
            "5": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": self.negative, "clip": ["2", 0]},
            },
            "6": {
                "class_type": "ModelSamplingSD3",
                "inputs": {"model": ["1", 0], "shift": self.shift},
            },
            "7": {
                "class_type": "Wan22ImageToVideoLatent",
                "inputs": {
                    "width": self.width,
                    "height": self.height,
                    "length": self.frames,
                    "batch_size": 1,
                    "vae": ["3", 0],
                },
            },
            "8": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": chosen_seed,
                    "steps": self.steps,
                    "cfg": self.cfg,
                    "sampler_name": "uni_pc",
                    "scheduler": "simple",
                    "positive": ["4", 0],
                    "negative": ["5", 0],
                    "latent_image": ["7", 0],
                    "denoise": 1.0,
                },
            },
            "9": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["8", 0], "vae": ["3", 0]},
            },
            "10": {
                "class_type": "CreateVideo",
                "inputs": {"images": ["9", 0], "fps": self.fps},
            },
            "11": {
                "class_type": "SaveVideo",
                "inputs": {
                    "video": ["10", 0],
                    "filename_prefix": self.filename_prefix,
                    "format": "auto",
                    "codec": "auto",
                },
            },
        }

    @staticmethod
    def build_text_prompt(visual, narration=""):
        """Görsel anahtar kelimesini ve sahne metnini sinematik bir prompt'a çevirir."""
        visual = " ".join(str(visual or "abstract science concept").split())
        narration = " ".join(str(narration or "").split())
        context = f" The scene illustrates: {narration[:220]}" if narration else ""
        return (
            f"Vertical 9:16 photorealistic cinematic shot of {visual}.{context} "
            "Natural lighting, subtle camera motion, rich detail, shallow depth of field, "
            "clean composition, documentary style, smooth fluid movement. "
            "No text, no captions, no watermark."
        )

    # ------------------------------------------------------------------
    # Sunucu iletişimi
    # ------------------------------------------------------------------
    def is_available(self, timeout=6):
        if not self.base_url:
            return False
        try:
            response = self.session.get(f"{self.base_url}/system_stats", timeout=timeout)
            return response.status_code == 200
        except requests.RequestException:
            return False

    def _queue_prompt(self, prompt):
        response = self.session.post(
            f"{self.base_url}/prompt",
            json={"prompt": prompt, "client_id": "autoshorts-ai"},
            timeout=30,
        )
        if response.status_code >= 400:
            detail = response.text[:600]
            try:
                payload = response.json()
                if payload.get("error"):
                    detail = f"{payload['error'].get('message')} · {payload.get('node_errors', {})}"
            except ValueError:
                pass
            raise RuntimeError(f"ComfyUI /prompt hatası ({response.status_code}): {detail}")
        payload = response.json()
        prompt_id = payload.get("prompt_id")
        if not prompt_id:
            raise RuntimeError(f"ComfyUI prompt_id dönmedi: {payload}")
        return prompt_id

    def _wait_for_result(self, prompt_id):
        deadline = time.time() + self.timeout
        last_status = ""
        while time.time() < deadline:
            try:
                response = self.session.get(
                    f"{self.base_url}/history/{prompt_id}", timeout=20
                )
                if response.status_code == 200:
                    history = response.json().get(prompt_id)
                    if history:
                        status = history.get("status") or {}
                        state = status.get("status_str") or ""
                        if state == "error":
                            messages = status.get("messages") or []
                            raise RuntimeError(f"ComfyUI üretim hatası: {messages[-3:] or state}")
                        if status.get("completed") or state == "success":
                            output = self._extract_output(history.get("outputs") or {})
                            if output:
                                return output
                            # Tamamlandı ama dosya bulunamadı — tekrar denemeye gerek yok.
                            raise RuntimeError("ComfyUI tamamlandı ancak video çıktısı bulunamadı.")
                        last_status = state or "running"
            except (requests.RequestException, ValueError) as e:
                last_status = f"polling: {e}"
            time.sleep(self.poll_interval)
        raise RuntimeError(f"ComfyUI zaman aşımı ({self.timeout}s). Son durum: {last_status}")

    @staticmethod
    def _extract_output(outputs):
        for node_output in outputs.values():
            for key in ("gifs", "images", "videos"):
                items = node_output.get(key) or []
                for item in items:
                    filename = item.get("filename")
                    if filename and filename.lower().endswith(
                        (".mp4", ".webm", ".mkv", ".mov", ".gif")
                    ):
                        return item
        return None

    def _download(self, item, destination):
        params = {
            "filename": item["filename"],
            "subfolder": item.get("subfolder", ""),
            "type": item.get("type", "output"),
        }
        with self.session.get(
            f"{self.base_url}/view", params=params, stream=True, timeout=120
        ) as response:
            response.raise_for_status()
            extension = os.path.splitext(item["filename"])[1] or ".mp4"
            raw_path = destination + ".raw" + extension
            with open(raw_path, "wb") as handle:
                for chunk in response.iter_content(chunk_size=65536):
                    if chunk:
                        handle.write(chunk)
        return raw_path

    @staticmethod
    def _to_mp4(raw_path, destination):
        """ComfyUI mp4 döndürdüyse kopyala, aksi halde FFmpeg ile çevir."""
        if raw_path.lower().endswith(".mp4"):
            shutil.move(raw_path, destination)
            return destination

        ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
        command = [
            ffmpeg_bin, "-y", "-i", raw_path,
            "-vf", "fps=30",
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart",
            destination,
        ]
        try:
            result = quiet.run(command, capture_output=True, text=True)
            if result.returncode != 0:
                print(f"      ❌ AI klip MP4'e çevrilemedi: {result.stderr[-300:]}")
                return None
            return destination
        except Exception as e:
            print(f"      ❌ AI klip MP4'e çevrilemedi: {e}")
            return None
        finally:
            if os.path.exists(raw_path):
                try:
                    os.remove(raw_path)
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Ana API
    # ------------------------------------------------------------------
    def generate_video(self, prompt_text, output_path, seed=None):
        """Tek bir 5 sn'lik klip üretir; başarılıysa output_path'i döndürür.

        prompt_text, ComfyUI'ya gönderilecek nihai metindir. Sahne anahtar
        kelimesinden prompt üretimi AssetManager tarafında yapılır; burada
        tekrar sarma yapılmaz.
        """
        if os.path.exists(output_path):
            print(f"      ♻️ AI klip önbellekte: {os.path.basename(output_path)}")
            return output_path

        if not self.is_available():
            print("      ⚠️ ComfyUI sunucusuna ulaşılamadı — stok görsele düşülüyor.")
            return None

        print(f"   🎨 ComfyUI üretimi başlatıldı ({self.width}x{self.height}, {self.frames} kare)…")
        try:
            prompt_id = self._queue_prompt(self.build_prompt(prompt_text, seed=seed))
            item = self._wait_for_result(prompt_id)
            raw_path = self._download(item, output_path)
            result = self._to_mp4(raw_path, output_path)
            if result and os.path.exists(result) and os.path.getsize(result) > 1024:
                print(f"      ✅ AI klip hazır: {os.path.basename(result)}")
                return result
            print("      ⚠️ AI klip boş/hatalı — stok görsele düşülüyor.")
        except Exception as e:
            print(f"      ⚠️ ComfyUI üretimi başarısız: {str(e)[:220]}")
        return None


# --- CLI: sunucu olmadan prompt'u doğrulamak için ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="ComfyUI Wan 2.2 5B istemci testi")
    parser.add_argument("--dry-run", action="store_true", help="Prompt'u yazdır, sunucuya gönderme")
    parser.add_argument("--prompt", default="octopus with three hearts swimming in blue ocean")
    parser.add_argument("--check", action="store_true", help="Sunucuya erişilebilirliği kontrol et")
    args = parser.parse_args()

    client = ComfyUIClient()
    print("⚙️ Config:", json.dumps(client.config_summary(), ensure_ascii=False))
    if args.check:
        print("🟢 ComfyUI erişilebilir" if client.is_available() else "🔴 ComfyUI erişilemiyor")
    if args.dry_run:
        built = client.build_prompt(ComfyUIClient.build_text_prompt(args.prompt), seed=12345)
        print(json.dumps(built, indent=2, ensure_ascii=False))
