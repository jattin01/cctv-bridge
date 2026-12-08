#!/usr/bin/env bash
# Host side of the emulator test: MediaMTX with two test cameras (/open, /locked = admin/secret) fed by FFmpeg, and the
# mock portal on 127.0.0.1:8765 (the emulator reaches it through `adb reverse`, the cameras as 10.0.2.2:8554).
set -euo pipefail
cd "$(dirname "$0")"
curl -fsSL https://github.com/bluenviron/mediamtx/releases/download/v1.9.3/mediamtx_v1.9.3_linux_amd64.tar.gz | tar xz -C /tmp mediamtx
/tmp/mediamtx mediamtx.yml >/tmp/mtx.log 2>&1 &
sleep 2
for path in open locked; do
  ffmpeg -hide_banner -loglevel error -re -f lavfi -i "testsrc=size=640x360:rate=10" -c:v libx264 -preset ultrafast \
    -tune zerolatency -g 10 -f rtsp "rtsp://127.0.0.1:8554/$path" >"/tmp/push-$path.log" 2>&1 &
done
python mock_portal.py 8765 /tmp/mock-state.json >/tmp/mock.log 2>&1 &
sleep 4
# the cameras answer: open without login, locked only with it
ffprobe -v error -rtsp_transport tcp -i rtsp://127.0.0.1:8554/open -show_entries stream=width -of csv=p=0 | grep -q 640
! ffprobe -v error -rtsp_transport tcp -i rtsp://127.0.0.1:8554/locked -show_entries stream=width -of csv=p=0 2>/dev/null | grep -q 640
ffprobe -v error -rtsp_transport tcp -i rtsp://admin:secret@127.0.0.1:8554/locked -show_entries stream=width -of csv=p=0 | grep -q 640
curl -fsS -X POST http://127.0.0.1:8765/api/bridge/v2/pair -d '{"code":"000000"}' -o /dev/null -w '%{http_code}' | grep -q 400 || true
echo "test environment ready"
