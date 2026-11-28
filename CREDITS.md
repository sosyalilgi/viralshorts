# 🙏 Teşekkürler ve Kaynaklar

Bu proje birçok açık kaynak çalışmanın üzerine inşa edildi. Katkılarından dolayı tüm geliştiricilere teşekkür ederiz.

## Temel aldığımız depo

- **[SaarD00 / AI-Youtube-Shorts-Generator](https://github.com/SaarD00/AI-Youtube-Shorts-Generator)** — MIT License, Copyright (c) 2025 Saar.  
  Orijinal üretim hattı (senaryo → ses → stok görsel → FFmpeg montaj → avatar) bu depodan türetilmiştir. Telif bildirimi `LICENSE` dosyasında aynen korunmaktadır.

## İlham alınan çalışmalar

- **[FujiwaraChoki / MoneyPrinter](https://github.com/FujiwaraChoki/MoneyPrinter)** ve türevi MoneyPrinterV2 — giriş yapılmış Firefox profiliyle YouTube yükleme yaklaşımı için referans alınmıştır. Kodu doğrudan kopyalanmamış, kendi `browser_uploader.py` implémentasyonumuz yazılmıştır.
- **[firecrawl / firecrawl](https://github.com/firecrawl/firecrawl)** — 2026 Shorts hook kalıpları ve yayın zamanı araştırması Firecrawl MCP ile yapılmıştır; bulgular `intelligence/viral_playbook.json` içinde özgün metinlerle derlenmiştir.
- **[anomalyco / opencode](https://github.com/anomalyco/opencode)** — geliştirme ortamı ve MCP entegrasyonları için kullanılmıştır.
- **[heygen-com / hyperframes](https://github.com/heygen-com/hyperframes)** (Apache 2.0) — "aynı girdi → aynı frame → aynı çıktı" deterministik render fikrinden ilham alınmıştır; **kod kopyalanmamıştır**, `composer.py` içindeki timeline kaydı kendi implementasyonumuzdur.
- **[lemomo-ai / lemo-opuscar](https://github.com/lemomo-ai/lemo-opuscar)** — "kategoriye göre görsel stil" fikrinden ilham alınmıştır; **kod/stil dosyası kopyalanmamıştır**, `intelligence/video_styles.json` ve ASS renk/font token'ları kendi implementasyonumuzdur.

## AI video üretimi (opsiyonel ComfyUI katmanı)

- **[comfyanonymous / ComfyUI](https://github.com/comfyanonymous/ComfyUI)** (GPL-3.0) — kiralık GPU'da çalışan üretim sunucusu. Bu depoya dahil değildir; `modules/comfyui_client.py` yalnızca HTTP API'sini kullanır.
- **[Wan-Video / Wan2.2](https://github.com/Wan-Video/Wan2.2)** (Apache 2.0) — `wan2.2_ti2v_5B_fp16` modeli ile 5 sn'lik klipler üretilir.
- **[Comfy-Org / workflow_templates](https://github.com/Comfy-Org/workflow_templates)** — `video_wan2_2_5B_ti2v.json` şablonundaki düğüm isimleri ve bağlantılar referans alınmıştır; istemci bu grafiği API formatında yeniden kurar.
- **[Comfy-Org / Wan_2.2_ComfyUI_Repackaged](https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged)** ve **Wan_2.1_ComfyUI_repackaged** — FP16 diffusion model, text encoder ve VAE ağırlıkları.

Kurulum ve kullanım: [docs/COMFYUI.md](docs/COMFYUI.md).

## Kullanılan açık kaynak kütüphaneler

| Kütüphane | Amaç |
|---|---|
| [FFmpeg](https://ffmpeg.org/) | Video render, geçişler, altyazı yakma |
| [Flask](https://palletsprojects.com/p/flask/) | Web arayüzü ve durum sayfası |
| [Selenium](https://www.selenium.dev/) | Firefox ile YouTube yükleme otomasyonu |
| [edge-tts](https://github.com/rany2/edge-tts) | Seslendirme |
| [google-genai](https://github.com/googleapis/python-genai) | Gemini erişimi (opsiyonel) |
| [webdriver-manager](https://github.com/SergeyPirogov/webdriver_manager) | Geckodriver yönetimi |
| [python-dotenv](https://github.com/theskumar/python-dotenv) | `.env` yapılandırması |
| [requests](https://requests.readthedocs.io/) | HTTP çağrıları |
| [mutagen](https://mutagen.readthedocs.io/) | Ses süresi okuma |

## Dış servisler

- **FreeLLMAPI / free.ai** — 336 modellik OpenAI-uyumlu router (senaryo, jüri, vision, analiz)
- **Coverr**, **Pixabay**, **Pexels** — dikey stok video kaynakları
- **YouTube** — yayın hedefi

Bu servislerin API'leri kullanılmış olup kaynak kodları bu depoya dahil değildir.

## Kullanılmayan ama değerlendirilen

- **[ManuOtel / opencode-mcp-bridge](https://github.com/ManuOtel/opencode-mcp-bridge)** — uzak worker orkestrasyonu için değerlendirildi; bu hatta gerekmediği için entegre edilmedi.

---

Yeni bir katkıda bulunursanız lütfen uygun atfı buraya ekleyin. 🌱
