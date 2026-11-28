# 🎨 ComfyUI ile AI video üretimi (opsiyonel)

> 💰 **Ücretsiz kullanım varsayılandır.** `COMFYUI_ENABLED` ve `COMFYUI_URL`
> boş bırakıldığında bu katman hiç yüklenmez; hiçbir GPU isteği yapılmaz ve
> proje eskisi gibi ücretsiz stok görsel hattıyla çalışır. Bu rehber yalnızca
> isteğe bağlı, ücretli bir alternatifi anlatır.

Bu rehber, hattın **ilk 5 saniyelik hook sahnesini** kiralık bir GPU üzerinde
ComfyUI + **Wan 2.2 TI2V 5B** ile üretmesini sağlar. Diğer sahneler normalde
olduğu gibi stok görsel (Coverr / Pexels / Pixabay) kullanır.

> Varsayılan davranış **hibrittir**: maliyet ve tutarlılık için sadece açılış
> klibi AI ile üretilir. `COMFYUI_HOOK_ONLY=false` yaparsan tüm sahneler AI'a
> geçer (maliyet ~5 kat artar).

Neden hibrit?
- AI video, ilk karede dikkat yakalamak için çok güçlüdür.
- Factual/edutainment içerikte uzun AI klipler bazen garip görseller üretir;
  stok görsel + anahtar kelime etiketi daha güvenilirdir.
- 5 sn'lik AI klip ≈ $0.01–0.03; tüm video ≈ $0.02–0.10 (GPU'ya göre).

---

## 1. Ne kurulur?

```
senin PC'n  ──HTTP──>  ComfyUI (kiralık GPU, :8188)  ──>  5 sn MP4 klip
   │                            │
   │                            ├─ Wan 2.2 TI2V 5B (diffusion model)
   │                            ├─ umt5_xxl (text encoder)
   │                            └─ wan2.2_vae
   ↓
FFmpeg: klip → sahneye montaj → altyazı → final Short
```

İstemci kodu: [`modules/comfyui_client.py`](../modules/comfyui_client.py).
ComfyUI'nin kendisini **bu depoya dahil etmiyoruz**; sadece HTTP API'sini
kullanıyoruz. Sunucuda ComfyUI + 3 model dosyası bulunmalı.

### Kullanılan workflow düğümleri
Resmî Comfy-Org şablonu `video_wan2_2_5B_ti2v.json` temel alınmıştır:

`UNETLoader → ModelSamplingSD3(shift=8) → KSampler(uni_pc, 20 step, CFG 5)
 ← CLIPTextEncode(±) ← CLIPLoader(umt5_xxl, type=wan)
 ← Wan22ImageToVideoLatent(480x832, 121 kare) ← VAELoader
 → VAEDecode → CreateVideo(24 fps) → SaveVideo`

Prompt metni sahnenin `visual_1` anahtar kelimesinden ve anlatım metninden
otomatik üretilir (`ComfyUIClient.build_text_prompt`). İstersen doğrudan
ham prompt da verebilirsin.

---

## 2. GPU seçenekleri (Kasım 2026 liste fiyatları)

| Sağlayıcı / GPU | VRAM | Community Cloud | Secure Cloud | Yorum |
|---|---|---|---|---|
| RunPod **RTX 4090** | 24 GB | **$0.34/saat** | $0.89/saat | En iyi denge — önerilen |
| RunPod RTX 3090 | 24 GB | $0.22/saat | $0.50/saat | Ucuz, biraz yavaş |
| RunPod RTX A5000 | 24 GB | $0.16/saat | $0.27/saat | En düşük maliyetli deneme |
| RunPod RTX 5090 | 32 GB | $0.69/saat | $1.19/saat | Blackwell — ayrı template gerekir |
| Yerel | — | — | — | Bu PC'de NVIDIA yok, mümkün değil |

Fiyatlar **saniye saniye** işler; deployment için hesapta en az 1 saatlik kredi
bulunmalı. RunPod'da ücretsiz plan yok, başlangıç için **$10 kredi** yeterli.

**Minimum:** 12 GB VRAM (offload ile). **Önerilen:** 24 GB (RTX 4090).
80 GB A100 gerekmez — 14B model için gerekir, bizim 5B hattımızda kullanmıyoruz.

> İlk açılışta 3 model dosyası (~17 GB) iner. Her açılışta tekrar inmesin
> diye **network volume** bağlaman önemle önerilir (~$7/ay, 100 GB).

---

## 3. RunPod'da ComfyUI kurulumu (sıfırdan)

### 3.1 Hesap ve kredi
1. <https://www.runpod.io> → **Sign Up** (e-posta doğrulaması).
2. **Billing → Add Credit** → $10 yükle. Kredi iade edilmez, dikkatli ol.
3. **Settings → Billing → Email alerts** → "$5 kaldı" uyarısını aç.

### 3.2 (Önerilen) Kalıcı depolama
**Storage → New Network Volume** → 100 GB → bir bölge seç (örn. `US-CA-2`,
`EU-RO-1`). Pod ile **aynı bölgede** olmak zorunda. Modeller burada yaşar;
pod kapanıp açılsa da silinmez.

### 3.3 Pod oluştur
**Deploy → GPU → Community Cloud** ve şunları seç:

| Alan | Değer |
|---|---|
| GPU | RTX 4090 (24 GB) |
| Template | Resmî **ComfyUI - CUDA 12.8** (`cw3nka7d08`) |
| Volume | 3.2'de oluşturduğun volume (`/workspace`) |
| Deployment | **On-Demand** |
| SSH terminal access | Açık (Jupyter zaten gelir) |

> RTX 5090 / Blackwell seçersen **ComfyUI - CUDA 13** (`2lv7ev3wfp`)
> template'i şart. Yanlış CUDA sürümü en sık yapılan ilk açılış hatasıdır.

**Deploy On-Demand** → Pods sayfasında pod'u bekle. İlk açılışta ComfyUI
servisi 4–30 dakika "Not Ready" / "Bad Gateway" verebilir; normaldir.

⚠️ Resmî template ComfyUI'yu **zaten otomatik başlatır**
(`main.py --listen 0.0.0.0 --port 8188 --enable-cors-header`).
Elle `python main.py` çalıştırma — ikinci process portu meşgul eder.

### 3.4 Bağlan ve URL'yi al
Pods → pod'u genişlet → **Connect** → **Connect to HTTP Service [Port 8188]**.

Açılan adres şu biçimdedir:

```
https://<POD_ID>-8188.proxy.runpod.net
```

Bu adresi sonraki adımda `COMFYUI_URL` olarak kullanacaksın.

> 🔒 RunPod proxy'si **şifresiz gelir**; URL'yi bilen herkes ComfyUI'nu
> kullanabilir. Kimseyle paylaşma, iş bitince pod'u durdur. Daha fazla koruma
> istersen Cloudflare Access'i öne koy (istemci `COMFYUI_EXTRA_HEADERS`'ı
> destekliyor).

### 3.5 Modelleri indir
Pod **Connect** menüsünden **JupyterLab [Port 8888]** → **Terminal → New
Terminal** aç, şunu yapıştır (yol otomatik bulunur; farklı template'lerde
`/workspace/ComfyUI` veya `/workspace/runpod-slim/ComfyUI` olabilir):

```bash
cd /workspace
ROOT=$(find . -maxdepth 4 -type d -name ComfyUI | head -1)
echo "ROOT=$ROOT"
cd "$ROOT"
mkdir -p models/diffusion_models models/text_encoders models/vae
python - <<'PY'
import os, requests
files = {
 "models/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors":
   "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors",
 "models/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors":
   "https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors",
 "models/vae/wan2.2_vae.safetensors":
   "https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files/vae/wan2.2_vae.safetensors",
}
for path, url in files.items():
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        print("exists:", path); continue
    print("downloading:", path, flush=True)
    with requests.get(url, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(path + ".part", "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    os.replace(path + ".part", path)
    print("done:", path, flush=True)
PY
```

Beklenen yapı:

```
ComfyUI/models/
├── diffusion_models/wan2.2_ti2v_5B_fp16.safetensors    (~9.3 GB)
├── text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors (~6.3 GB)
└── vae/wan2.2_vae.safetensors                           (~1.3 GB)
```

Model listesi startup'ta okunduğu için indirme bitince pod'u **Restart** et.
Dosya adları farklıysa `.env`'deki `COMFYUI_UNET / COMFYUI_CLIP / COMFYUI_VAE`
değerlerini güncelle.

### 3.6 (Opsiyonel) Tarayıcıda manuel test
ComfyUI sekmesinde **Workflow → Browse Templates → Video → Wan 2.2 TI2V 5B**
şablonunu açıp **Queue Prompt** ile tek kare üret. Veya resmî JSON'u arayüze
sürükle:
<https://github.com/Comfy-Org/workflow_templates/blob/main/templates/video_wan2_2_5B_ti2v.json>

---

## 4. Projeyi bağla

`.env` dosyasına ekle:

```ini
COMFYUI_ENABLED=true
COMFYUI_URL=https://<POD_ID>-8188.proxy.runpod.net
COMFYUI_API_KEY=                 # resmî template'de kimlik doğrulama yok; boş bırak

COMFYUI_HOOK_ONLY=true           # sadece 1. sahne
COMFYUI_HOOK_CLIPS=a             # 'ab' = hook'un iki yarısı da AI
COMFYUI_WIDTH=480
COMFYUI_HEIGHT=832
COMFYUI_FRAMES=121
```

### Kimlik doğrulama varyasyonları

| Durum | Ayar |
|---|---|
| RunPod resmî template | `COMFYUI_API_KEY=` boş (proxy URL gizli tutulur) |
| Kendi koyduğun Bearer token | `COMFYUI_API_KEY=xxx` (varsayılan `Authorization: Bearer xxx`) |
| Farklı header | `COMFYUI_AUTH_HEADER=X-API-Key`, `COMFYUI_AUTH_PREFIX=` |
| Cloudflare Access | `COMFYUI_EXTRA_HEADERS={"CF-Access-Client-Id":"...","CF-Access-Client-Secret":"..."}` |

> ⚠️ Token'ı asla README, kod veya commit içine yazma. Sadece `.env` (gitignore
> ile dışlanır) içinde tut.

### Test

```powershell
# 1) Prompt yapısını doğrula (sunucu gerekmez)
python modules\comfyui_client.py --dry-run --prompt "octopus with three hearts"

# 2) Sunucuya erişim
python modules\comfyui_client.py --check

# 3) Küçük üretim
python main.py --topic "Why octopuses have three hearts" --runs 1 --keep-cache
```

Log'da şunları görmelisin:

```
🎨 ComfyUI: açık (sadece hook sahnesi) → http://...
   🎨 ComfyUI üretimi başlatıldı (480x832, 121 kare)…
      ✅ AI klip hazır: ai_xxxxxxxx_scene_1_a.mp4
   ✅ Scene 1 Ready (A + B).
```

Son üretilen videonun `video_registry.json` kaydında
`assets.comfyui` ve sahne 1 için `ai_clips: ["a"]` görünür.

---

## 5. Maliyet ve süre (gerçekçi tahmin)

RTX 4090, 480x832, 121 kare, 20 step:

| İş | Süre | Maliyet |
|---|---|---|
| Tek 5 sn klip (soğuk model yükleme hariç) | ~2–4 dk | ~$0.01–0.03 |
| Hibrit Short (1 AI klip + stok) | ~3 dk | ~$0.02 |
| Tam AI Short (5 sahne × 2 klip) | ~25–40 dk | ~$0.15–0.25 |

Model indirme (~17 GB) ve pod'un boşta çalışması ayrıdır. GPU ücreti
saniye saniye işler; 10 dakikalık bir test ≈ **$0.06**. Network volume
kapalıyken de ~$7/ay ücretlendirilir. İşi bitirince pod'u **Stop** etmeyi
unutma — sürpriz faturaların tamamı boşta bırakılan GPU'dan gelir.

---

## 6. Sorun giderme

| Belirti | Sebep | Çözüm |
|---|---|---|
| `ComfyUI sunucusuna ulaşılamadı` | Pod kapalı / servis henüz hazır değil | Pod'u aç, 2–3 dk bekle; `COMFYUI_URL` proxy adresiyle (`https://<POD_ID>-8188.proxy.runpod.net`) doğru mu bak |
| `Bad Gateway` / `Not Ready` | İlk açılışta ComfyUI henüz başlamadı | 2–3 dk bekle, yenile; pod loglarına bak |
| `prompt_id dönmedi` / model bulunamadı | Model adı yanlış veya indirme sonrası restart yapılmadı | `COMFYUI_UNET/CLIP/VAE` değerlerini `models/` ile eşleştir, pod'u **Restart** et |
| `ComfyUI üretim hatası` | VRAM yetersiz | `COMFYUI_WIDTH=480 COMFYUI_HEIGHT=832` kullan veya 12+ GB GPU |
| Çok yavaş (>10 dk/klip) | CPU offload | Daha büyük VRAM'lı GPU veya `COMFYUI_STEPS=10` (Lightning ile 4) |
| `video çıktısı bulunamadı` | SaveVideo node sürümü | ComfyUI'yi güncelle (`git pull`), çıktı `gifs` key'i okunuyor |
| Klip sessiz | CreateVideo audio almıyor | Normal — ses sahne audio'sundan FFmpeg ile ekleniyor |

**Güvenlik notu:** Prompt metni ve seçilen stok görsel anahtar kelimeleri
kiralık GPU'ya gönderilir. Kanal analitiği, çerezler, Firefox profili veya
kişisel veriler asla gönderilmez. Üretilen klipler yalnızca `assets/video_clips`
altına kaydedilir ve sonraki `clean_cache()` ile silinir.

---

## 7. Kaynaklar

- [ComfyUI](https://github.com/comfyanonymous/ComfyUI) (GPL-3.0)
- [Wan 2.2](https://github.com/Wan-Video/Wan2.2) (Apache 2.0)
- [Comfy-Org workflow templates](https://github.com/Comfy-Org/workflow_templates) — `video_wan2_2_5B_ti2v.json`
- [ComfyUI Wan 2.2 dokümanı](https://docs.comfy.org/tutorials/video/wan/wan2_2)
- [RunPod — Generate images with ComfyUI](https://docs.runpod.io/tutorials/pods/comfyui)
- [RunPod — Expose ports](https://docs.runpod.io/pods/configuration/expose-ports)
- [RunPod fiyat listesi](https://www.runpod.io/pricing)

Teşekkür listesi için [`CREDITS.md`](../CREDITS.md) dosyasına bak.
