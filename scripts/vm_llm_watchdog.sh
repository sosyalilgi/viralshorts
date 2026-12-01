#!/usr/bin/env bash
# viralshorts — VM'deki LLM relay sağlık kontrolü (cron: 5 dk).
# Relay dinliyor ama bağlantıları kapatıyorsa yeniden başlatır.
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1

KEY="$(grep -m1 '^LLM_API_KEY=' .env 2>/dev/null | cut -d= -f2-)"
if [ -z "$KEY" ]; then
  echo "LLM_API_KEY yok — kontrol atlandı."
  exit 0
fi

CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 \
  -H "Authorization: Bearer $KEY" http://127.0.0.1:31415/v1/models)"
if [ "$CODE" = "200" ]; then
  echo "relay OK"
  exit 0
fi

echo "relay sagliksiz (HTTP=$CODE) — yeniden baslatiliyor"
for pid in $(pgrep -f '[v]m_llm_relay.py'); do
  kill "$pid" 2>/dev/null || true
done
# TIME_WAIT sonlanmadan yeniden bind edilemiyor.
sleep 65
nohup /usr/bin/python3 /home/ubuntu/shortstube/scripts/vm_llm_relay.py \
  >> /home/ubuntu/shortstube/.mp/vm_llm_relay.log 2>&1 &
echo "relay restarted"
