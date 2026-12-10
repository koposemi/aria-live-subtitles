# ARIA live subtitles

일본어 영상을 재생하면 그 소리를 [Groq](https://groq.com)의 Whisper로 인식하고 LLM으로 한국어로 번역해,
**재생 중인 영상 위에 자막**을 띄웁니다. 서버가 안드로이드 기기(Termux) 안에서 돌아서 PC가 필요 없습니다.

```
Firefox + Tampermonkey 스크립트  ──127.0.0.1:8765──▶  Termux 안의 자막 서버
   (영상 위 자막 표시)                                  (yt-dlp/ffmpeg로 소리만 받음 → Groq 인식·번역)
```

## 특징

- 소리만 받고, 보는 위치부터 30초 단위로 인식·번역 (긴 영상도 바로 시작)
- 자막 시간은 Whisper **단어 시간**으로 잡음 (Groq의 문장 시간은 구간에 따라 2초 단위 가짜 값이 와서)
- 짧게 나눈 자막 줄, 신음·맞장구(うん)·효과음은 자막/번역 안 함
- Groq 키 여러 개를 돌려 쓰고, 한도에 걸리면 다음 키/모델로 넘어감
- 선택: 용어집(JSON), 확장 모듈(`ARIA_PLUGINS`)

## 설치 (안드로이드 Termux)

필요한 것: Termux(F-Droid/GitHub 버전), Firefox + Tampermonkey, [Groq API 키](https://console.groq.com/keys)(무료).

```bash
termux-setup-storage
pkg install -y git
git clone https://github.com/koposemi/aria-live-subtitles ~/aria-live
cd ~/aria-live && bash setup.sh
```

키는 `groq_key.txt`(한 줄에 키 하나)를 다운로드 폴더에 두고 `setup.sh`를 돌리면 복사됩니다.
직접 넣으려면 `~/.config/realtime-subtitles/groq_key.txt`.

Termux를 다시 열면 서버가 켜집니다. Firefox에서 `http://127.0.0.1:8765/aria.user.js`를 열어 스크립트를 설치하세요.
기본은 유튜브에서 동작하고, 다른 사이트는 스크립트의 `// @match` 줄을 추가하거나 서버 실행 시
`ARIA_EXTRA_MATCH="https://site.example/*"`를 주면 됩니다.

## 설정 (환경 변수)

| 이름 | 기본 | 뜻 |
|---|---|---|
| `ARIA_PORT` | 8765 | 서버 포트 |
| `ARIA_LAN` | 0 (start.sh) | 1이면 같은 Wi-Fi의 다른 기기도 접속 (토큰 필요) |
| `ARIA_TARGET_LANG` | kor_Hang | 번역 대상 언어 |
| `ARIA_GLOSSARY_FILE` | `~/.config/realtime-subtitles/glossary.json` | 용어집 `[[["日本語", ...], "한국어"], ...]` |
| `ARIA_GLOSSARY` | match | 용어집 사용: `match`(나온 단어만) / 숫자 N(앞 N개) / `off` |
| `ARIA_EXTRA_MATCH` | | 스크립트가 동작할 사이트 추가 (공백으로 구분) |
| `ARIA_PLUGINS` | | 확장 모듈 (`package.module,...`) |
| `ARIA_USERSCRIPT` | | 다른 브라우저 스크립트 파일을 제공 |
| `ARIA_CACHE_DIR` | `cache/youtube` | 자막 캐시 위치 (3일 보관) |

## 원격으로 쓰기 (Tailscale)

멀리 있는 친구도 내 폰의 서버를 쓰게 할 수 있습니다. 서버를 인터넷에 직접 열지 않고 [Tailscale](https://tailscale.com)(사설 네트워크)로만 연결합니다.

1. **내 폰**: Tailscale 앱을 설치하고 로그인합니다. 앱에 표시되는 `100.x.x.x` 주소를 적어 둡니다.
2. **친구**: Tailscale 앱을 설치하고 로그인한 뒤, 내가 Tailscale 관리 화면에서 내 폰을 친구에게 공유(Share)합니다. 공유하면 친구에게는 내 폰만 보이고 내 다른 기기는 보이지 않습니다.
3. **내 폰의 Termux**: 서버를 원격 허용으로 켭니다.
   ```
   ARIA_LAN=1 aria
   ```
4. 친구마다 접속 주소를 만듭니다.
   ```
   bash ~/aria-live/guest.sh 친구이름 100.x.x.x
   ```
   출력된 주소를 그 친구에게 보내면, 친구가 Firefox로 열어 Tampermonkey에 설치합니다. 토큰이 들어 있으므로 그 친구에게만 보내세요.
5. 막고 싶으면 `~/.config/realtime-subtitles/guest_tokens.txt`에서 그 친구 줄을 지웁니다. 서버를 다시 켤 필요 없이 바로 차단됩니다.

주의: 음성 인식과 번역은 서버 주인의 Groq 키를 함께 씁니다. 사람이 늘면 무료 한도가 빨리 찹니다. 친구가 보는 영상은 내 폰이 내려받아 처리하므로, 믿는 사람에게만 주세요.

## 확장 모듈

`ARIA_PLUGINS`로 불러온 모듈은 다음에 연결할 수 있습니다 (`hooks.py` 참고).

- `hooks.SUBS_HOOKS`: `/subs` 요청을 대신 처리
- `hooks.ROUTES`: GET 경로 추가
- `groq_client.PROMPT_EXTRAS`: 번역 지시문에 문장 추가
- `groq_client.GLOSSARY_ENTRIES`: 용어집 직접 지정

## 업데이트

```bash
cd ~/aria-live && git pull
```

## 이전 버전으로 되돌리기

버전마다 태그가 있습니다 (`v3.3.0` → `v3.3.1` → `v3.4.0` → `v3.5.0` → `v3.5.1` → `v3.5.2` → `v3.5.3` → `v3.5.4` → `v3.6.0`).

```bash
cd ~/aria-live
git tag                  # 버전 목록
git checkout v3.5.0      # 그 버전으로 (서버 재시작 필요, 브라우저 스크립트는 다시 설치)
git checkout main        # 최신으로 복귀
```

## 라이선스

MIT
