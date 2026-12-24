#!/usr/bin/env bash
set -u
sleep 12
LOG=/home/ubuntu/ops/snowluma_migrate.log
exec >> "$LOG" 2>&1
echo "=== $(date '+%F %T') migration run start ==="
if ! sudo -n systemctl stop astrbot; then
  echo "stop astrbot failed"
  exit 1
fi
for _ in $(seq 1 20); do
  systemctl is-active --quiet astrbot || break
  sleep 0.5
done
echo "astrbot stopped"
python3 /home/ubuntu/ops/migrate_snowluma_identity.py
rc=$?
sudo -n systemctl start astrbot
echo "start astrbot rc=${rc} at $(date '+%F %T')"
