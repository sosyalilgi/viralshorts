# viralshorts — Proje Hafızası

## Kritik kural (asla değiştirme)

**Mod A:** Viral Short'lar sadece **konu sinyali**dir. Kaynak video indirilmez,
başlığı kopyalanmaz, transcript'i çalınmaz, görüntüsü/sesi çıktıya girmez.
YouTube "reused content" politikası kesip yapıştırılan videolarda **kanalın tamamının**
monetizasyonunu kaldırır — izin olsa bile.

## Kimlik

- Kanal: **Viral Curiosity** (`@ViralCur`), ID `UCDH6kXHfLC4KRyv4oze7Axg`
- Aynı Gmail altında Brand Account; bağımsız kanal
- VM: `/home/ubuntu/viralshorts`, container `viralshorts`, port **8001**
- Firefox profili: `storage/firefox_profile_viralshorts` (başka profillerle karışmaz)
- GitHub: `https://github.com/sosyalilgi/viralshorts`

## Üretim parametreleri

- 6 sahne · 78-92 kelime · **30-35 sn** · 1080x1920/30fps
- 4 slot/gün: 00:00, 06:00, 12:00, 18:00 UTC
- `SCHEDULE_PRIVACY=private` — ilk QA sonrası public
- `AUDIO_QA_ENABLED` ve STT doğrulaması bu projenin kendi modülünde çalışır

## Roller

| Ortam | Rol | AUTOMATION_ENABLED |
|---|---|---|
| Ubuntu VM | üretim | `true` |
| Windows | geliştirme / repo | `false` |

**Bu proje bağımsızdır.** Tüm kod, modül, script ve doküman değişiklikleri yalnızca
`viralshorts` repo'sunda yapılır; başka projeden dosya kopyalanmaz, başka repo'ya
commit atılmaz. Paylaşılan tek şeyler altyapıdır (VM, LLM gateway, SSH key), onlar da
bu projenin kendi `.env`/script'leri üzerinden erişilir.

Değişiklik akışı: Windows (`viralshorts` klasörü) → `sosyalilgi/viralshorts` push →
VM `/home/ubuntu/viralshorts` → `scripts/vm_sync.sh` → container `viralshorts` yenile.
`.env`, token, cookie, runtime JSONL asla repoya girmez.

## Telegram

**Bot: `@ViralCur_bot`** — ayrı token, tamamen bu projeye ait; mesajlar `[viral]` öneklidir.
`TELEGRAM_COMMANDS=true` — getUpdates çakışması yok. Tüm mesajlar
`TELEGRAM_MESSAGE_PREFIX=[viral] ` ile başlar, iki proje akışı karışmaz.
Token yalnızca `.env`'de (Windows + VM), repoya asla girmez.

## Telegram kontrol merkezi (tek yönetim arayüzü)
- Tüm yönetim `@ViralCur_bot` üzerinden: üretim, otomatik aç/kapat, gizlilik, slotlar,
  trend, analiz, coğrafya, log/hatalar, retry. Webapp sadece `/health` backend'i.
- **Yetki:** `TELEGRAM_ALLOWED_CHAT_IDS=1071722387` — diğer chat'ler sessizce reddedilir.
- **Güvenlik:** LLM doğrudan komut çalıştıramaz; her işlem `modules/safe_action.py`
  allowlist'inden geçer. `public yayın`, slot değişikliği, gizlilik, otomatik aç/kapat
  iki adımlı onay gerektirir (`[✅ ONAY]` butonu veya `ONAY <token>`).
- **Runtime override'lar** (restart gerektirmez, `.mp/` içinde, git'e girmez):
  `slot_override.json`, `auto_enabled.json`, `privacy_override.json`.
  `scheduler.py` bunları her çağrıda okur.
- **Ücretsiz LLM ajanları (`modules/agents.py`):** support (doğal dil → niyet JSON),
  creative (trend'den orijinal açı), analyst (hazır sayıyı Türkçe yorumlar), scheduler
  (ülke verisinden saat önerisi). Komutlar: `/oner /yorum /saatozeri`.
  LLM çıktısı **asla doğrudan yürütülmez**, `safe_action` allowlist'inden geçer;
  sayı üretmez, sadece gerekçe/niyet yazar. Modeller `auto` fallback zinciriyle ücretsiz.
- **Üretim aşamaları (bu projeye özel):** `trend → konu → senaryo(6) → fakt_kontrol →
  ses → ses_qa → görseller → montaj → render → kayıt → yayın`. Registry'de `pipeline`
  alanı (`mode:A`, `format:long-short`, `target_seconds:30-35`) kaydedilir.

## Doğrulama katmanı

`verify_topic`, `fact_check`, `upload_ledger`, `originality` bu projenin de
zayıflatılmayan kurallarıdır. Trend skoru sadece **hangi gerçek konunun seçileceğini** belirler;
senaryoya uydurma rakam eklenmez.
