# viralshorts

Trend-aware **orijinal** İngilizce Shorts üretim hattı. Tamamen bağımsız bir projedir:
kendi GitHub repo'su, kendi `.env`'si, kendi container'ı (8001), kendi Telegram botu
(`@ViralCur_bot`), kendi kanalı (`Viral Curiosity`, `@ViralCur`) ve kendi Firefox profili vardır.
Yönetim tamamen Telegram üzerindendir.

## Mod A — kaynak videodan HIÇBİR piksel/ses alınmaz

```
YouTube'da viral Short ──► SADECE SİNYAL (konu / soru / açı)
                                  │
                    bağımsız kaynaklarla doğrulanmış
                    %100 ORİJİNAL 6 sahnelik senaryo
                                  │
                    orijinal görsel + ses + altyazı
                                  │
                         30-35 sn Short
```

Bu ayrım kritik. YouTube'un "reused content" politikası başkasının videosunu kesip
yüklemeyi yasaklar; izin olsa bile geçerlidir ve **kanalın tamamının monetizasyonunu**
kaldırabilir. Mod A'da kaynak video indirilmez, başlığı kopyalanmaz — sadece "hangi
konu patlıyor" bilgisi kullanılır.

## Bu projenin formatı

| Özellik | Değer |
|---|---|
| Konu kaynağı | **trend radarı** + playbook ağırlıkları |
| Sahne / süre | **6 sahne · 30-35 sn** |
| Slot | **4/gün** (6 saat arayla) |
| Kanal | **@ViralCur** |
| Container portu | **8001** |
| Firefox profili | **`storage/firefox_profile_viralshorts`** |
| Telegram botu | **@ViralCur_bot** — tek yönetim arayüzü |

## Yapı

- `modules/trend_discovery.py` — resmî YouTube Data API + view/velocity/outlier skoru + niş filtresi
- `modules/brain.py` — 6 sahne, 78-92 kelime, kaynak kilitli senaryo
- `modules/audio.py` — 34 sn'ye kadar atempo
- `modules/fact_check.py`, `verify_topic` — aynen korunur
- `modules/composer.py` — deterministik timeline, kategori stilleri
- `modules/browser_uploader.py` — ayrı profil, Studio doğrulaması
- `scheduler.py` — 4 slot, overlap kilidi, günlük kota

## Kurulum

```bash
# Windows: geliştirme
cp .env.example .env   # LLM_API_KEY, YOUTUBE_API_KEY, APP_PASSWORD, TELEGRAM_* doldur

# VM: üretim
git clone https://github.com/sosyalilgi/viralshorts.git /home/ubuntu/viralshorts
cd /home/ubuntu/viralshorts
docker compose -f deploy/docker-compose.yml up -d --build  # bootstrap + scheduler + webapp
# Firefox oturumunu ayrı profile aç: python modules/browser_uploader.py --setup-session
```

## Güvenlik kuralları

1. Kaynak video **indirilmez** — sadece metadata
2. Viral başlık **verbatim kopyalanmaz** — similarity guard
3. Çıktıda kaynak görüntü/ses **yok**
4. Uydurma sayı/iddia yasak — `verify_topic` + fact check
5. İlk turlar **private**, QA sonrası public
6. İki proje aynı Telegram bot token'ını kullanamaz (getUpdates çakışır)

## Durum

Üretim hattı çalışır durumda: resmî API trend radarı, kaynak kilitli 6 sahnelik
senaryo, fakt kontrolü, ses/görsel QA, FFmpeg montaj, iki yükleme yolu ve Telegram
kontrol merkezi aktif. Windows geliştirme / VM üretim ayrımı ve `.mp/` içindeki
runtime override'lar hazır.
