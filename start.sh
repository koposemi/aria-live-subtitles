#!/data/data/com.termux/files/usr/bin/bash
# Starts the subtitle server on this device (only this device's browser can reach it).
APP="$(cd "$(dirname "$0")" && pwd)"
cd "$APP/src" || exit 1
termux-wake-lock 2>/dev/null     # keep the CPU awake while the screen is off
exec python -m realtime_subtitles.youtube_subs.server
