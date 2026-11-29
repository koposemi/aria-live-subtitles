#!/data/data/com.termux/files/usr/bin/bash
# Starts the subtitle server on this device (only this device's browser can reach it).
APP="$(cd "$(dirname "$0")" && pwd)"
cd "$APP/src" || exit 1
termux-wake-lock 2>/dev/null     # keep the CPU awake while the screen is off
export ARIA_LAN="${ARIA_LAN:-0}" ARIA_NO_ADB="${ARIA_NO_ADB:-1}"
echo "ARIA 자막 서버를 시작합니다 (끄려면 Ctrl+C)"
exec python -m realtime_subtitles.youtube_subs.server
