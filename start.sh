#!/data/data/com.termux/files/usr/bin/bash
# Starts the subtitle server on this device (only this device's browser can reach it).
APP="$(cd "$(dirname "$0")" && pwd)"
cd "$APP/src" || exit 1
if pgrep -f realtime_subtitles.youtube_subs.server >/dev/null; then
  echo "자막 서버가 이미 켜져 있습니다. 다시 켜려면:  pkill -f youtube_subs.server  후  aria"
  exit 0
fi
termux-wake-lock 2>/dev/null     # keep the CPU awake while the screen is off
exec python -m realtime_subtitles.youtube_subs.server
