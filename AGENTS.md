# viralshorts — Proje Hafızası

## Kritik kural (asla değiştirme)

**Mod A:** Viral Short'lar sadece **konu sinyali**dir. Kaynak video indirilmez,
başlığı kopyalanmaz, transcript'i çalınmaz, görüntüsü/sesi çıktıya girmez.
YouTube "reused content" politikası kesip yapıştırılan videolarda **kanalın tamamının**
monetizasyonunu kaldırır — izin olsa bile.

## Kimlik

- Kanal: **Viral Curiosity** (`@ViralCur`), ID `UCDH6kXHfLC4KRyv4oze7Axg`
- Aynı Gmail altında Brand Account; ShortStube kanalından ayrı
- VM: `/home/ubuntu/viralshorts`, container `viralshorts`, port **8001**
- Firefox profili: `storage/firefox_profile_viralshorts` (ShortStube profiliyle karışmaz)
- GitHub: `https://github.com/sosyalilgi/viralshorts`

## Üretim parametreleri

- 6 sahne · 78-92 kelime · **30-35 sn** · 1080x1920/30fps
- 4 slot/gün: 00:00, 06:00, 12:00, 18:00 UTC
- `SCHEDULE_PRIVACY=private` — ilk QA sonrası public
- `AUDIO_QA_ENABLED` ve STT doğrulaması ShortStube'dan aynen gelir

## Roller

| Ortam | Rol | AUTOMATION_ENABLED |
|---|---|---|
| Ubuntu VM | üretim | `true` |
| Windows | geliştirme / repo | `false` |

Değişiklik akışı: Windows → public repo push → VM `scripts/vm_sync.sh` → container yenile.
`.env`, token, cookie, runtime JSONL asla repoya girmez.

## Telegram

**Ayrı bot kuruldu: `@ViralCur_bot`** (ShortStube botu ile aynı sohbet, ayrı token).
`TELEGRAM_COMMANDS=true` — getUpdates çakışması yok. Tüm mesajlar
`TELEGRAM_MESSAGE_PREFIX=[viral] ` ile başlar, iki proje akışı karışmaz.
Token yalnızca `.env`'de (Windows + VM), repoya asla girmez.

## Doğrulama katmanı

`verify_topic`, `fact_check`, `upload_ledger`, `originality` ShortStube ile aynı —
zayıflatılmaz. Trend skoru sadece **hangi gerçek konunun seçileceğini** belirler;
senaryoya uydurma rakam eklenmez.
