#!/usr/bin/env bash
# Cloudflare tünelini VM'e kalici olarak kurar (reboot'a dayanikli).
# Token /home/ubuntu/.cloudflared/token icinde olmali (gizli, repoya girmez).
set -euo pipefail
sudo mkdir -p /opt/cloudflared
sudo curl -sL -o /opt/cloudflared/cloudflared \
  https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
sudo chmod +x /opt/cloudflared/cloudflared
# viralshorts ayrı tünel KULLANMAZ — VM'deki mevcut cf-tunnel.service
# hem autoshort hem freellm hostnamelerini zaten sunar. Bu script yalnızca
# yeni bir VM kurulurken opsiyonel referans içindir ve çalıştırılmaz.
if [ -f /home/ubuntu/viralshorts/deploy/cf-tunnel.service ]; then
  sudo cp /home/ubuntu/viralshorts/deploy/cf-tunnel.service /etc/systemd/system/cf-tunnel.service
else
  echo "[tunnel] Ayrı tünel gerekmiyor — mevcut cf-tunnel.service kullanılıyor."
  exit 0
fi
sudo systemctl daemon-reload
sudo systemctl enable cf-tunnel.service
sudo systemctl restart cf-tunnel.service
sleep 5
systemctl is-active cf-tunnel.service
echo "TUNNEL_OK"
