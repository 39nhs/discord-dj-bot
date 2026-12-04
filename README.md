# 🎧 DJ 디스코드 노래봇

유튜브·스포티파이 노래를 틀고, DJ처럼 **실시간으로 소리를 만지는** 디스코드 봇.

- **유튜브**: 검색어, 영상 링크, 재생목록, 라이브
- **스포티파이**: 곡 / 앨범 / 플레이리스트 / 아티스트 링크 (곡 정보를 읽어 유튜브에서 같은 곡을 찾아 재생)
- **DJ 믹싱**: 곡 사이 크로스페이드(0~12초), 갭리스 재생, 볼륨 부드럽게 변경
- **이펙트 23종 동시 적용**: 나이트코어, 베이퍼웨이브, 슬로우드, 8D, 노래방(보컬 줄이기), 리버브, 에코, 로파이, 전화기, 물속, 코러스, 페이저, 플랜저, 디스토션, 서브우퍼 등
- **속도 / 피치 따로 조절**, **베이스·트레블**, **10밴드 EQ** + EQ 프리셋
- **원클릭 씬 24종**: 클럽, 파티, 칠, 슬로우+리버브, 콘서트홀, 차 안 우퍼, 우주, 라디오, 힙합, K-POP, 록, 재즈 바, 페스티벌, 새벽 감성, 나이트코어 8D, 스피드업, 몽환, 동굴, LP판, 다람쥐 목소리, 굵은 목소리, 공포 영화, 운동할 때, 공부할 때
- **🎛️ 런치패드**: 4×4 패드 키트 8종(128개 소리)을 노래 위에 바로 겹쳐 연주. 내 소리 파일로 키트 만들기, USB MIDI 패드 컨트롤러 지원
- **내 프리셋 저장**: 마음에 드는 조합을 이름 붙여 저장하고 불러오기
- **효과음 겹치기**: 에어혼, 사이렌, 빌드업 라이저, 붐, 레이저, 되감기. `sfx` 폴더에 mp3를 넣으면 효과음이 추가돼요
- **FFmpeg 필터 직접 입력** (관리자 전용, 허용된 오디오 필터만)
- **DJ 패널**: 버튼과 메뉴로 재생 조작, 이펙트, 씬, 효과음까지 전부 다룰 수 있어요
- 이펙트를 바꿔도 곡이 **처음부터 다시 나오지 않아요**. 같은 위치에서 0.25초 크로스페이드로 바로 바뀌어요
- **🌐 웹 DJ 컨트롤러**: 브라우저에서 봇을 켜고 끄고, DJ 패드·믹서·EQ·대기열을 실시간으로 조작 (아래 참고)

---

## 🌐 웹 DJ 컨트롤러

`run.bat`을 실행하면 브라우저에 **DJ 컨트롤러**가 자동으로 열려요 (기본 `http://localhost:8080`).

- **봇 켜기/끄기**: 위쪽 버튼으로 디스코드 봇을 켜고 꺼요. 토큰은 ⚙ 설정에 붙여넣으면 `.env`에 저장돼요.
- **실시간**: WebSocket으로 연결돼서 디스코드에서 `/play` 한 것도, 웹에서 누른 것도 바로 양쪽에 반영돼요.
- **DJ 패드**: 이펙트 23종 / 런치패드 / 씬 24종 / 효과음 / 내 프리셋 패드
  - **토글 모드**: 누를 때마다 켜고 꺼요
  - **홀드 모드**: 누르고 있는 동안만 이펙트가 걸리고, 손을 떼면 원래 소리로 돌아와요 (드랍 직전 에코 같은 연출)
  - 키보드 `1`~`0`, `Q`~`P`, `A`~`L`… 로 패드를 칠 수 있어요. `Space`는 재생/일시정지
  - 패드 크기 S / M / L
- **런치패드 탭**: 4×4 패드를 치면 노래 위에 소리가 겹쳐 나와요
  - 키트 8종: 붐뱁 힙합 · 트랩 · EDM 페스티벌 · 하우스 · 8비트 게임 · 로파이 칠 · 퍼커션 · DJ 효과음
  - 키보드 `1234` / `QWER` / `ASDF` / `ZXCV` 가 4×4 패드에 그대로 대응
  - 소리는 미리 만들어 메모리에 들고 있어서, 누르는 즉시 나가요 (최대 12개 동시)
  - **내 키트**: `sfx/launchpad/키트이름/` 폴더에 wav·mp3를 넣고 "📁 내 키트 찾기" (자세한 건 그 폴더의 README.txt)
  - **🎹 MIDI**: USB 패드 컨트롤러를 꽂고 버튼을 누르면 실제 패드로 칠 수 있어요 (크롬/엣지). 노트 36~51(드럼 모드 4×4)이 패드 16개에 맞춰지고, 다른 노트는 순서대로 나눠져요
- **스타일 5종**: 네온 클럽 · CDJ 프로 · 레트로 웨이브 · 파스텔 · 미니멀 (오른쪽 위 동그라미)
- **믹서**: 볼륨, 크로스페이드, 속도, 피치, 베이스, 트레블, 10밴드 EQ + EQ 프리셋
- **대기열**: 끌어서 순서 바꾸기, 바로 재생, 빼기, 섞기, 반복, 자동재생
- **음성 채널**: 서버의 음성 채널 목록에서 골라 들어가게 하기 (안 고르면 사람이 제일 많은 채널로)
- **봇 로그**: 맨 아래에서 봇 상태와 오류를 볼 수 있어요

**접속 키**: 아무나 조작하지 못하도록, 콘솔에 나온 주소의 `?key=` 값이 있어야 들어갈 수 있어요.
**폰에서 쓰기**: `.env`에 `WEB_HOST=0.0.0.0`을 넣으면 콘솔에 폰용 주소가 나와요 (같은 와이파이에서). 이때는 `WEB_PASSWORD`도 정해 두세요.

## 1. 봇 만들기 (디스코드)

1. https://discord.com/developers/applications 에서 **New Application**을 누릅니다.
2. 왼쪽 **Bot** 메뉴에서 **Reset Token**을 누르고, 나온 토큰을 복사해 둡니다 (남에게 보여주면 안 돼요).
3. 특권 인텐트(Privileged Intents)는 **켤 필요 없어요**.
4. 봇을 처음 실행하면 콘솔에 **서버 초대 링크**가 출력돼요. 그 링크로 서버에 초대하면 됩니다.

## 2. 실행 (Windows)

준비물은 [Python 3.10 이상](https://www.python.org/downloads/)이고, 설치할 때 "Add to PATH"를 체크하세요.
유튜브 재생에는 JS 런타임도 하나 필요해요. [Deno](https://deno.com)를 추천하고, 이미 설치된 Node.js도 됩니다.

```powershell
.\run.bat
```

- 실행하면 웹 컨트롤러가 열리고 설정 창이 떠요. 봇 토큰을 붙여넣고 **저장하고 켜기**를 누르세요. (`.env`의 `DISCORD_TOKEN=`에 직접 넣어도 돼요)
- 필요한 패키지와 FFmpeg는 자동으로 설치돼요 (FFmpeg는 `imageio-ffmpeg`에 포함된 버전).
- `DEV_GUILD_ID`에 내 서버 ID를 넣으면 슬래시 명령이 바로 등록돼요. 비워 두면 전체 서버에 등록되는데, 반영까지 몇 분 걸릴 수 있어요.

수동으로 설치·실행하려면:

```powershell
python -m venv .venv
```
```powershell
.venv\Scripts\python -m pip install -r requirements.txt
```
```powershell
.venv\Scripts\python bot.py
```

## 🍓 라즈베리파이에 올리기 (자동 배포)

라즈베리파이 4 / 5 (64비트 Raspberry Pi OS Bookworm 권장, 메모리 2GB 이상)에서 24시간 돌릴 수 있어요.

### 처음 한 번
```bash
git clone https://github.com/<내아이디>/discord-dj-bot.git ~/discord-dj-bot
cd ~/discord-dj-bot
bash deploy/install.sh
```
저장소가 **비공개**라면 먼저 `sudo apt install gh && gh auth login` 으로 로그인한 뒤 `gh repo clone <내아이디>/discord-dj-bot ~/discord-dj-bot` 로 받으세요.

`install.sh`가 해 주는 것:
1. ffmpeg, git, 파이썬, Deno(유튜브용) 설치
2. 가상환경 + 패키지 설치
3. `.env` 준비: 외부 접속 허용(`WEB_HOST=0.0.0.0`), 브라우저 자동 열기 끔, **긴 무작위 접속 비밀번호(`WEB_PASSWORD`) 생성**
4. systemd 서비스 등록 → **부팅하면 자동 실행, 꺼지면 5초 뒤 자동 재시작**
5. 자동 업데이트 타이머 등록 → **5분마다 GitHub을 확인해서 새 커밋이 있으면 받아서 재시작**, yt-dlp는 하루 한 번 최신으로

끝나면 컨트롤러 주소(`http://라즈베리파이IP:8080/?key=...`)가 출력돼요. 봇 토큰은 라즈베리파이에서 직접 넣으세요:
```bash
nano ~/discord-dj-bot/.env        # DISCORD_TOKEN= 뒤에 붙여넣기
sudo systemctl restart djbot
```

### 자동 배포 흐름
```
PC에서 코드 수정 → git push → (최대 5분) → 라즈베리파이가 git pull → 패키지 갱신 → 봇 재시작
```
라즈베리파이는 GitHub에 **나가는 연결만** 쓰므로, 자동 배포를 위해 포트를 열 필요는 없어요.

| 할 일 | 명령 |
|---|---|
| 봇 로그 보기 | `journalctl -u djbot -f` |
| 재시작 / 정지 | `sudo systemctl restart djbot` / `sudo systemctl stop djbot` |
| 업데이트 기록 | `journalctl -u djbot-update` |
| 지금 바로 업데이트 | `sudo systemctl start djbot-update` |
| 자동 업데이트 끄기 | `sudo systemctl disable --now djbot-update.timer` |

### 포트포워딩으로 밖에서 접속할 때 ⚠️
- 공유기에서 **외부 포트 → 라즈베리파이IP:8080(TCP)** 으로 포워딩하면 `http://집IP:포트/?key=비밀번호` 로 접속돼요.
- 디스코드 봇 자체는 포트포워딩이 **필요 없어요** (봇이 디스코드로 나가서 연결함). 포트는 **웹 컨트롤러용**이에요.
- 그냥 HTTP는 암호화가 안 돼서, 공용 와이파이 등에서는 비밀번호가 엿보일 수 있어요. 그래서:
  - 틀린 비밀번호는 IP당 10분에 10번까지만 받아요.
  - 밖에서(HTTP) 접속하면 **봇 토큰 변경은 막혀 있어요** (라즈베리파이의 `.env`에서만).
  - 가능하면 **HTTPS**를 쓰세요. 무료 도메인(예: DuckDNS)이 있다면 Caddy 한 줄로 돼요:
    ```bash
    sudo apt install caddy
    echo 'mydj.duckdns.org {
      reverse_proxy 127.0.0.1:8080
    }' | sudo tee /etc/caddy/Caddyfile && sudo systemctl reload caddy
    ```
    이때는 `.env`를 `WEB_HOST=127.0.0.1` 로 바꾸고, 공유기는 80·443 포트를 포워딩하세요.
  - 포트를 아예 안 열고 싶으면 Tailscale(무료 VPN)로 폰과 라즈베리파이를 연결하는 방법이 제일 안전해요.

## 🔗 구글 · 유튜브 · 스포티파이 계정은 어떻게 연결돼요?

**결론: 봇은 어떤 계정에도 로그인하지 않아요.** 디스코드 봇 토큰 하나만 있으면 돼요.

| 서비스 | 연결 방식 | 계정 필요? |
|---|---|---|
| **유튜브** | yt-dlp가 공개 영상을 **로그인 없이** 받아서 재생 | ❌ 필요 없음 |
| **스포티파이** | 링크에서 **곡 제목·가수만** 읽고, 같은 곡을 유튜브에서 찾아 재생 | ❌ 필요 없음 (프리미엄도 X) |
| **구글 계정** | 쓰지 않음. 유튜브가 막을 때만 **쿠키**를 쓸 수 있음 (아래) | ❌ 기본은 필요 없음 |

### 스포티파이
- 스포티파이 음원은 복사 방지(DRM)가 걸려 있어서 어떤 봇도 직접 틀 수 없어요. 그래서 곡 정보만 읽고 유튜브에서 틀어요.
- 기본은 키 없이 스포티파이 공개 페이지에서 곡 목록을 읽어요. 아주 긴 재생목록은 일부만 읽힐 수 있어요.
- 큰 재생목록을 다 읽고 싶으면 **API 키(무료)**를 넣으세요. 내 스포티파이 계정에 로그인하는 게 아니라, 앱 등록 키예요:
  1. https://developer.spotify.com/dashboard → 로그인 → **Create app** (Redirect URI는 아무거나, 예: `http://127.0.0.1:8888/callback`, API는 Web API 체크)
  2. **Client ID** 와 **Client secret** 을 `.env`의 `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`에 넣고 재시작
- 내 **비공개** 재생목록은 못 읽어요. 공개로 바꾸거나 링크 공유가 되는 재생목록을 쓰세요.

### 유튜브 / 구글 (쿠키는 필요할 때만)
보통은 아무 설정 없이 돼요. 그런데 유튜브가 **"봇이 아닌지 확인하세요(Sign in to confirm)"** 를 띄우면, 브라우저 쿠키를 빌려 로그인한 척할 수 있어요.

1. ⚠️ **본계정 말고 새 구글 계정(부계정)** 을 만드세요. 봇 사용으로 계정이 제한될 수 있어요.
2. PC 크롬에서 부계정으로 youtube.com 에 로그인 → 확장 프로그램 **"Get cookies.txt LOCALLY"** 로 `cookies.txt` 내보내기
3. 그 파일을 라즈베리파이로 복사: `scp cookies.txt pi@라즈베리파이IP:~/discord-dj-bot/`
4. `.env`에 `YTDLP_COOKIES=/home/pi/discord-dj-bot/cookies.txt` → `sudo systemctl restart djbot`
5. 쿠키 파일은 **비밀번호나 마찬가지**예요. GitHub에 올라가지 않게 `.gitignore`에 들어가 있어요. 남에게 주지 마세요.

> 라즈베리파이처럼 **집 인터넷**에서 돌리면 유튜브에 막힐 일이 클라우드 서버보다 훨씬 적어요.

## 3. 명령어

| 분류 | 명령 |
|---|---|
| 재생 | `/play` `/playnext` `/search` `/skip` `/previous` `/pause` `/resume` `/stop` `/seek 1:23` `/join` `/leave` |
| 대기열 | `/queue` `/remove` `/move` `/shuffle` `/clear` `/repeat` `/autoplay` |
| 믹싱 | `/volume` `/crossfade 6` `/speed 1.2` `/pitch -3` `/tone bass:8 treble:-2` |
| EQ | `/eq band` `/eq preset` `/eq show` |
| 이펙트 | `/fx toggle` `/fx clear` `/fx list` `/scene` `/reset` |
| 프리셋 | `/preset save` `/preset load` `/preset list` `/preset delete` |
| 효과음 | `/sfx play` `/sfx volume` |
| 고급 | `/customfx set aecho=0.8:0.9:500:0.3,bass=g=6` `/customfx clear` (서버 관리 권한 필요) |
| 기타 | `/panel` `/nowplaying` `/help` |

### DJ처럼 쓰는 예시

```
/crossfade 6                     ← 곡이 끝날 때 6초 동안 다음 곡과 섞이며 넘어감
/play https://open.spotify.com/playlist/...
/scene 클럽                      ← 베이스 + 와이드 스테레오 + 음량 평준화
/sfx play airhorn                ← 드랍 직전에 에어혼!
/fx toggle nightcore             ← 지금 곡에 즉시 나이트코어
/eq band 62Hz 6                  ← 킥 강조
/preset save 우리방 파티          ← 지금 조합 저장 → 다음엔 패널 메뉴에서 바로 선택
```

## 4. 구조

```
bot.py              진입점 (웹 컨트롤러를 띄우고 봇을 켬)
run.bat / run.sh    윈도우 / 맥·리눅스 실행
deploy/             라즈베리파이 설치·자동 업데이트 (install.sh, update.sh, systemd 서비스)
web/                웹 DJ 컨트롤러 화면 (index.html, style.css, app.js)
djbot/
  client.py         디스코드 봇 (슬래시 명령 동기화, 혼자 남으면 퇴장)
  web.py            웹 서버 (봇 켜기/끄기, WebSocket 실시간 조작)
  launchpad.py      런치패드 키트 (소리 합성 + 메모리 캐시)
  audio.py          FFmpeg PCM 스트림 + 실시간 믹서 (크로스페이드, 위치 정렬 교체, 효과음 오버레이)
  effects.py        이펙트/EQ/속도/피치 → FFmpeg 필터 체인, 씬·EQ 프리셋
  sources.py        yt-dlp(유튜브 등) / 스포티파이(API 또는 공개 임베드) 해석
  player.py         서버별 대기열·반복·자동재생·다음 곡 미리 준비
  panel.py          DJ 패널 (임베드, 버튼, 선택 메뉴)
  commands.py       슬래시 명령
  storage.py        서버별 프리셋·볼륨·크로스페이드 저장 (data/guilds.json)
sfx/                내 효과음 파일 넣는 곳
  launchpad/        내 런치패드 키트 폴더
```

동작 방식: 곡마다 FFmpeg 프로세스가 오디오를 받아 필터를 걸고, 최대 15초 분량까지 미리 디코딩해 둡니다.
믹서가 20ms 단위로 여러 스트림(지금 곡, 끝나가는 이전 곡, 효과음)을 섞어 디스코드로 보내요.
이펙트를 바꾸면 새 필터로 같은 위치에서 스트림을 하나 더 띄우고, 준비되면 위치를 맞춘 뒤 짧게 크로스페이드해요.

## 5. 문제 해결

- **유튜브가 갑자기 안 나와요**: `run.bat`은 실행할 때마다 yt-dlp를 최신으로 올려요. 직접 실행 중이면 `.venv\Scripts\python -m pip install -U yt-dlp`를 실행하세요. 그래도 안 되면 Deno를 설치해 보세요.
- **"봇 확인(Sign in to confirm)" 오류**: 브라우저 확장으로 유튜브 `cookies.txt`를 내보낸 뒤 `.env`의 `YTDLP_COOKIES`에 경로를 넣으세요.
- **스포티파이 곡이 다른 버전으로 나와요**: 스포티파이 음원은 DRM 때문에 직접 재생할 수 없어서, 유튜브에서 "가수 - 제목 audio"로 찾아 틀어요. 정확한 곡이 필요하면 `/search`로 골라 주세요.
- **웹 컨트롤러가 안 열려요**: 콘솔 창에 나온 주소(`http://localhost:8080/?key=...`)를 브라우저에 직접 붙여넣으세요. 포트가 이미 쓰이고 있으면 `.env`의 `WEB_PORT`를 바꾸세요.
- **슬래시 명령이 안 보여요**: `.env`에 `DEV_GUILD_ID`를 넣고 봇을 재시작하세요.
