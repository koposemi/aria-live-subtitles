# ARIA live subtitles

일본어 영상을 재생하면 소리를 [Groq](https://groq.com)로 인식·번역해 **영상 위에 한국어 자막**을 띄웁니다.
서버가 안드로이드 Termux 안에서 돌아가서 PC가 필요 없습니다.

```
Firefox + Tampermonkey 스크립트  ──127.0.0.1:8765──▶  Termux 안의 자막 서버 (Groq 인식·번역)
```

## 설치

필요한 것: Termux(F-Droid/GitHub 버전), Firefox + Tampermonkey, [Groq API 키](https://console.groq.com/keys)(무료).

1. 다운로드 폴더에 `groq_key.txt`(한 줄에 키 하나)를 넣어 둡니다.
2. Termux에서:
   ```bash
   termux-setup-storage
   pkg install -y git
   git clone https://github.com/koposemi/aria-live-subtitles ~/aria-live
   cd ~/aria-live && bash setup.sh
   ```
3. `aria`로 서버를 켜고, Firefox에서 `http://127.0.0.1:8765/aria.user.js`를 열어 스크립트를 설치합니다.

## 사용

- 켜기: Termux에서 `aria` / 끄기: Ctrl+C (Termux를 닫아도 꺼짐)
- 영상을 재생하면 자막이 나옵니다. 화면의 동그란 버튼으로 자막을 켜고 끕니다.
- 일본어가 아닌 유튜브 영상은 건너뜁니다. 그래도 만들려면 자막 버튼을 껐다 켭니다.
- Tampermonkey 메뉴에서 자막 크기를 바꾸거나 일본어를 같이 볼 수 있습니다.
- 기본은 유튜브만. 다른 사이트는 스크립트에 `// @match https://사이트주소/*` 줄을 추가합니다.

## 설정 (환경 변수)

| 이름 | 기본 | 뜻 |
|---|---|---|
| `ARIA_EXTRA_MATCH` | | 스크립트가 동작할 사이트 추가 (공백으로 구분) |
| `ARIA_GLOSSARY_FILE` | `~/.config/realtime-subtitles/glossary.json` | 용어집 `[[["日本語", ...], "한국어"], ...]` |
| `ARIA_GLOSSARY` | match | 용어집 사용: `match`(나온 단어만) / 숫자 N(앞 N개) / `off` |
| `ARIA_PLUGINS` | | 확장 모듈 (`package.module,...`) |
| `ARIA_CACHE_DIR` | `cache/youtube` | 자막 기록 위치 (7일 보관) |
| `ARIA_PORT` | 8765 | 서버 포트 |
| `ARIA_LAN` | 0 | 1이면 같은 Wi-Fi의 다른 기기도 접속 (토큰 필요) |
| `ARIA_VERBOSE` | 0 | 1이면 처리 기록을 화면에도 표시 (기록은 항상 `logs/`) |

## 확장 모듈

`ARIA_PLUGINS`로 불러온 모듈이 쓸 수 있는 연결점 (`hooks.py`, `groq_client.py`):
`SUBS_HOOKS`(자막 요청 대신 처리), `ROUTES`(GET 경로 추가), `CLEANUP_HOOKS`(오래된 파일 정리),
`SOUND_WORDS`(자막을 만들지 않을 효과음), `LOW_VARIANTS`(사이트별 저용량 재생목록),
`PROMPT_EXTRAS`(번역 지시문 추가), `GLOSSARY_ENTRIES`(용어집 직접 지정).

## 업데이트 / 되돌리기

```bash
cd ~/aria-live && git pull          # 최신으로
git checkout v3.5.5                 # 특정 버전으로 (목록: git tag), 돌아오기: git checkout main
```

## 라이선스

MIT
