#!/usr/bin/env bash
# VM IP'si / host gateway'i değiştiğinde .env'i güncelle.
# İki tetikleyici:
#   1) shortstube-autofix.service  — boot'ta bir kez (systemd oneshot)
#   2) ubuntu crontab             — her 10 dakikada (VM reboot OLMADAN IP değişebilir)
# Sadece değerler gerçekten değiştiyse container yenilenir; aksi halde hiçbir şey yapmaz.
set -euo pipefail
cd /home/ubuntu/viralshorts

HOST_IP=$(ip route | awk '/^default / {print $3; exit}')
VM_IP=$(hostname -I | awk '{print $1}')
if [ -z "$HOST_IP" ] || [ -z "$VM_IP" ]; then
  echo "[autofix] IP bulunamadi (gateway=$HOST_IP vm=$VM_IP)"
  exit 1
fi
# LLM endpoint'i host gateway IP'sidir — container'dan da erişilebilir (VM IP'si değil).
LLM_URL="http://${HOST_IP}:31415/v1"

get_env() { grep -m1 "^$1=" .env | cut -d= -f2- || true; }
old_host=$(get_env HOST_IP)
old_vm=$(get_env VM_IP)
old_llm=$(get_env LLM_BASE_URL)

if [ "$old_host" = "$HOST_IP" ] && [ "$old_vm" = "$VM_IP" ] && [ "$old_llm" = "$LLM_URL" ]; then
  echo "[autofix] degisiklik yok (VM=$VM_IP GW=$HOST_IP)"
  exit 0
fi

echo "[autofix] DEGISTI: VM=$old_vm -> $VM_IP | GW=$old_host -> $HOST_IP"
set_value() {
  key="$1"; value="$2"
  if grep -q "^${key}=" .env; then
    sed -i "s|^${key}=.*|${key}=${value}|" .env
  else
    printf '%s=%s\n' "$key" "$value" >> .env
  fi
}
set_value LLM_BASE_URL "$LLM_URL"
set_value VM_IP "$VM_IP"
set_value HOST_IP "$HOST_IP"
grep -E 'LLM_BASE_URL|^VM_IP|^HOST_IP' .env

echo "[autofix] container yenileniyor..."
sudo -n docker compose up -d --force-recreate >/dev/null 2>&1 \
  || docker compose up -d --force-recreate >/dev/null 2>&1 \
  || echo "[autofix] UYARI: container yenilenemedi"
echo "[autofix] done"
