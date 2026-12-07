#!/usr/bin/env bash
# Üretim sunucusunda (Ubuntu VM) çalıştırılır.
# Windows/repo'dan GitHub'a push edilen değişiklikleri çeker ve container'ı yeniler.
# KORUNANLAR: .env (gizli), .mp/, storage/ (cookies), youtube_uploads.json,
#             video_registry.json, docker-compose.yml (VM'e özel yol ayarları).
set -euo pipefail
cd /home/ubuntu/viralshorts

echo "=== 1) Değişiklikleri çek ==="
git fetch origin main --quiet

echo "=== 2) Kod dosyalarını güncelle (gizli/runtime dosyalar korunur) ==="
# Sadece kaynak kodu ve dokümanları güncelle; .env, .mp, storage, compose'a dokunma.
# Head'i de ilerlet: path-checkout HEAD'ı geride bırakıyordu ("4 commit arkasında").
# .env / .mp / storage / youtube_uploads.json / video_registry.json tracked DEĞİL — korunur.
git reset --hard origin/main
echo "CHECKOUT_OK $(git rev-parse --short HEAD)"

echo "=== 3) Dockerfile'ı deploy/ sürümüyle eşitle ==="
cp -f deploy/Dockerfile Dockerfile
# VM'de cron watchdog'u doğrudan çalıştırılıyor; reset --hard executable bit'i düşürüyor.
chmod +x scripts/vm_llm_watchdog.sh

echo "=== 4) Image yeniden build + container yenile ==="
docker compose -f deploy/docker-compose.yml build
docker compose -f deploy/docker-compose.yml up -d --force-recreate

echo "=== 5) Sağlık kontrolü ==="
sleep 10
code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8001/health || true)
echo "HEALTH=$code"
if [ "$code" != "200" ]; then
  echo "UYARI: /health 200 dönmedi — docker logs viralshorts ile kontrol et."
fi
echo "SYNC_OK $(git rev-parse --short origin/main)"
