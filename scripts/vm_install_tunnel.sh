#!/usr/bin/env bash
# Cloudflare tünelini VM'e kalici olarak kurar (reboot'a dayanikli).
# Token /home/ubuntu/.cloudflared/token icinde olmali (gizli, repoya girmez).
set -euo pipefail
sudo mkdir -p /opt/cloudflared
sudo curl -sL -o /opt/cloudflared/cloudflared \
  https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
sudo chmod +x /opt/cloudflared/cloudflared
sudo cp /home/ubuntu/shortstube/deploy/cf-tunnel.service /etc/systemd/system/cf-tunnel.service
sudo systemctl daemon-reload
sudo systemctl enable cf-tunnel.service
sudo systemctl restart cf-tunnel.service
sleep 5
systemctl is-active cf-tunnel.service
echo "TUNNEL_OK"
