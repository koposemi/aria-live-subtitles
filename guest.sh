#!/data/data/com.termux/files/usr/bin/bash
# 친구용 접속 주소를 만듭니다 (서버는 ARIA_LAN=1 로 켜 두어야 합니다).
#   bash guest.sh 친구이름 100.x.y.z        <- 100.x.y.z 는 내 폰의 Tailscale 주소
# 친구마다 따로 만들어 두면, 한 명만 막고 싶을 때 그 줄만 지우면 됩니다:
#   ~/.config/realtime-subtitles/guest_tokens.txt   (줄을 지우면 바로 차단, 서버 재시작 불필요)
set -e
NAME="${1:?사용법: bash guest.sh 친구이름 [내 Tailscale 주소]}"
ADDR="${2:-<내 Tailscale 주소>}"
PORT="${ARIA_PORT:-8765}"
FILE="$HOME/.config/realtime-subtitles/guest_tokens.txt"
mkdir -p "$(dirname "$FILE")"
touch "$FILE"; chmod 600 "$FILE"
TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(12))')"
printf '%s  # %s\n' "$TOKEN" "${NAME//[$'\r\n#']/ }" >> "$FILE"
echo
echo "$NAME 님에게 보낼 주소 (친구가 Tailscale에 연결된 상태에서 Firefox로 열면 스크립트가 설치됩니다):"
echo "  http://$ADDR:$PORT/aria.user.js?k=$TOKEN"
echo "이 주소에는 접속 토큰이 들어 있으니 그 친구에게만 보내세요."
