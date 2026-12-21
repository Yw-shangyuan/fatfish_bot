#!/usr/bin/env bash
# SnowLuma login-QR grabber: dismiss the expired-session warning, refresh the
# QR, screenshot the virtual display and crop the code out of it.
PY=/home/ubuntu/AstrBot/.venv/bin/python
CLICK=/home/ubuntu/ops/vnc_click.py

# On-screen positions inside the QQ login window on the virtual display.
# The warning dialog is absent on a clean login page; the extra click then
# lands on empty window background and changes nothing.
DISMISS_X=762
DISMISS_Y=395
REFRESH_X=841
REFRESH_Y=325
CROP=158:160:761:232
SCALE=632:640

timeout 8 "$PY" "$CLICK" $DISMISS_X $DISMISS_Y >/dev/null 2>&1 || true
sleep 1
timeout 8 "$PY" "$CLICK" $REFRESH_X $REFRESH_Y >/dev/null 2>&1 || true
sleep 4
docker exec snowluma ffmpeg -y -loglevel error -f x11grab -video_size 1280x720 -i :1 -frames:v 1 /tmp/s.png \
  || { echo "ERR: screenshot failed"; exit 1; }
docker exec snowluma ffmpeg -y -loglevel error -i /tmp/s.png -vf crop=$CROP,scale=$SCALE /tmp/q.png
docker cp snowluma:/tmp/q.png /tmp/fish_qr.png
stat -c %y /tmp/fish_qr.png | cut -c1-19
base64 /tmp/fish_qr.png
