# HQ Discord Music Bot

음질을 최우선으로 만든 개인 서버용 디스코드 뮤직봇입니다.
유튜브·유튜브 뮤직·스포티파이 링크와 플레이리스트를 재생하고, 노래 전용 채널과 버튼 패널로 조작합니다.

## 음질을 높이는 방법

공용 뮤직봇의 음질이 나쁜 주된 이유는 낮은 비트레이트 인코딩과 여러 번의 재인코딩입니다. 이 봇은 곡마다 아래 규칙으로 처리합니다.

| 원본 상태 | 처리 | 결과 |
|---|---|---|
| Opus 48kHz이고 채널 비트레이트 이내 (유튜브 음원 대부분) | 재인코딩 없이 그대로 전달 | 유튜브가 가진 원본과 동일 |
| AAC 등 Opus가 아닌 음원 | 채널 비트레이트(최대 384kbps)로 한 번만 Opus 인코딩 | 추가 손실 최소화 |
| 원본이 채널 비트레이트보다 높음 | 채널 비트레이트에 맞춰 한 번만 인코딩 | 채널 한도 준수 |

알아둘 점:

- 유튜브 음원은 보통 100~160kbps Opus입니다. 384kbps로 다시 인코딩해도 원본보다 좋아지지 않으므로, 그대로 전달하는 것이 가장 좋은 음질입니다.
- 실제 상한은 **음성 채널의 비트레이트 설정**입니다. 새 채널은 64kbps로 만들어지므로 꼭 올려주세요. `/음질` 명령어에서 확인하고 버튼으로 올릴 수 있습니다.
- 그대로 전달하는 동안에는 봇 쪽 볼륨 조절이 없습니다. 음량은 디스코드에서 봇을 우클릭해 각자 조절합니다.
- 검색은 유튜브 뮤직의 "노래" 결과를 우선합니다. 뮤직비디오가 아닌 음원이 재생되어 인트로나 효과음이 없습니다.

## 명령어

| 명령어 | 설명 |
|---|---|
| `/재생 검색어` | 제목 검색, 또는 유튜브·유튜브 뮤직·스포티파이의 곡/앨범/플레이리스트 링크 재생 |
| `/스킵` `/일시정지` `/정지` `/나가기` | 재생 조작 (`/정지`는 대기열도 비움) |
| `/대기열 [쪽]` `/삭제 번호` `/셔플` | 대기열 보기, 곡 빼기, 섞기 |
| `/반복 방식` | 끔 / 한 곡 / 전체 |
| `/자동재생` | 대기열이 끝나면 비슷한 곡을 이어서 재생 (켬/끔) |
| `/지금곡` | 재생 중인 곡과 음질 처리 방식 |
| `/음질` | 채널 비트레이트, 서버 한도, 지금 곡의 원본 포맷 확인 및 비트레이트 올리기 |
| `/셋업 [채널]` `/셋업해제` | 노래 전용 채널과 버튼 패널 만들기/해제 (서버 관리 권한 필요) |

**노래 전용 채널**: `/셋업`을 실행하면 `🎵노래-신청` 채널이 생기고 패널이 고정됩니다. 이 채널에 제목이나 링크를 입력하면 바로 재생되고, 입력한 메시지는 자동으로 지워집니다. 패널 버튼으로 일시정지, 스킵, 정지, 셔플, 반복, 자동 재생, 대기열 보기, 나가기를 할 수 있습니다.

## 설치 (OVHcloud VPS + Docker)

### 1. 디스코드 봇 만들기

1. [디스코드 개발자 포털](https://discord.com/developers/applications)에서 **New Application**을 만듭니다.
2. **Bot** 탭에서 **Reset Token**으로 토큰을 복사합니다.
3. 같은 탭에서 **Message Content Intent**를 켭니다. (노래 채널에 제목을 입력해 재생하는 기능에 필요)
4. **OAuth2 → URL Generator**에서 `bot`, `applications.commands`를 선택하고 아래 권한을 체크해 만든 링크로 서버에 초대합니다.
   - 채널 보기, 메시지 보내기, 링크 첨부, 메시지 기록 보기, 메시지 관리, 연결, 말하기
   - 채널 관리 (선택: `/셋업`의 채널 생성과 비트레이트 올리기에 사용)

   봇을 한 번 실행하면 로그에 같은 권한이 담긴 초대 링크가 출력되므로 그것을 써도 됩니다.

### 2. 서버에서 실행

```bash
git clone https://github.com/Evan-SY-Jung/HQ_Discord_Music_Bot.git
cd HQ_Discord_Music_Bot
cp .env.example .env
nano .env                      # DISCORD_TOKEN, DEV_GUILD_ID 입력
docker compose build
docker compose run --rm bot python -m hqbot.doctor   # 유튜브 접속 점검 (아래 참고)
docker compose up -d
docker compose logs -f         # "로그인: ..." 이 보이면 성공
```

점검에서 한 경로라도 "정상"이 나오면 준비된 것입니다. 결과 해석은 [유튜브 차단 대응](#유튜브-차단-대응)을 보세요.

`DEV_GUILD_ID`에 서버 ID를 넣으면 슬래시 명령어가 즉시 등록됩니다. (디스코드 설정 → 고급 → 개발자 모드를 켠 뒤 서버 아이콘 우클릭 → 서버 ID 복사)

### 3. 디스코드에서

1. `/셋업`으로 노래 채널을 만듭니다.
2. 음성 채널에 들어가 `/음질`을 실행하고, 채널 비트레이트가 서버 한도보다 낮으면 버튼으로 올립니다.
3. 노래 채널에 제목을 입력합니다.

### Docker 없이 실행

Python 3.11 이상, [ffmpeg](https://ffmpeg.org/), [Deno](https://deno.com/)가 필요합니다.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env           # 토큰 입력
python -m hqbot.doctor         # 유튜브 접속 점검
python -m hqbot
```

Docker 없이 실행할 때는 `.env`의 `COMPOSE_PROFILES`, `WARP_PROXY` 두 줄을 지우거나, WARP를 직접 설치해 `WARP_PROXY`에 그 HTTP 프록시 주소를 넣으세요.

## 설정 (.env)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `DISCORD_TOKEN` | (필수) | 봇 토큰 |
| `DEV_GUILD_ID` | 없음 | 넣으면 그 서버에 명령어 즉시 등록 |
| `MAX_BITRATE_KBPS` | `384` | 인코딩 상한. 실제 값은 채널 비트레이트와 이 값 중 낮은 쪽 |
| `AUTO_RAISE_CHANNEL_BITRATE` | `false` | 봇이 들어갈 때 채널 비트레이트를 서버 한도까지 자동으로 올림 |
| `YTDLP_FORMAT` | `bestaudio[acodec=opus]/bestaudio/best` | yt-dlp 포맷 선택 |
| `WARP_PROXY` | `http://warp:1080` | Cloudflare WARP 경로의 프록시 주소. `COMPOSE_PROFILES=warp`와 함께 사용 |
| `YTDLP_PROXY` | 없음 | 직접 준비한 HTTP 프록시 (가정용 회선 등) |
| `YOUTUBE_ROUTE_ORDER` | `proxy,warp,direct` | 경로 시도 순서 |
| `ROUTE_COOLDOWN_SECONDS` | `1800` | 막힌 경로를 쉬게 하는 시간 |
| `YTDLP_FALLBACK_CLIENTS` | `web_music,web_embedded,mweb` | 모든 경로가 막혔을 때의 마지막 수단(저음질). `off`로 끔 |
| `YTDLP_COOKIES_FILE` | 없음 | 유튜브 쿠키 파일 경로 |
| `MESSAGE_CONTENT_INTENT` | `true` | 노래 채널 입력 기능. 포털에서 인텐트를 켜지 않을 거면 `false` |
| `IDLE_TIMEOUT_SECONDS` | `300` | 대기열이 비었거나 채널에 아무도 없을 때 나가기까지의 시간 |
| `MAX_PLAYLIST_TRACKS` | `500` | 플레이리스트 하나에서 가져오는 최대 곡 수 |
| `MAX_QUEUE_SIZE` | `1000` | 대기열 최대 길이 |
| `YTMUSIC_LANGUAGE` | `ko` | 유튜브 뮤직 검색 결과 언어 |
| `YTDLP_AUTO_UPDATE` | `true` | (Docker) 시작할 때 yt-dlp를 최신으로 올림 |

## 유튜브 차단 대응

**클라우드 서버에서 가장 큰 변수입니다.** 유튜브는 OVHcloud 같은 데이터센터 IP를 봇으로 의심해 `Sign in to confirm you're not a bot` 오류를 냅니다. 개발 중 클라우드 환경에서 점검했을 때, 실제 음악 3곡 중 0~1곡만 직접 연결로 통과했습니다. 그래서 이 봇은 접속 경로를 여러 개 두고 자동으로 전환합니다.

### 동작 방식

곡마다 아래 순서로 시도합니다. (`YOUTUBE_ROUTE_ORDER`로 변경 가능)

| 순서 | 경로 | 준비 | 음질 |
|---|---|---|---|
| 1 | 사용자 프록시 (`YTDLP_PROXY`) | 직접 준비 (선택) | 원본 |
| 2 | Cloudflare WARP (`WARP_PROXY`) | 기본으로 켜져 있음, 무료 | 원본 |
| 3 | 직접 연결 | 없음 | 원본 |
| 마지막 | 우회 소스 (다른 유튜브 클라이언트) | 없음 | 낮음 (보통 AAC 96kbps 안팎) |

- 유튜브가 막은 경로는 30분 쉬게 하고 다음 경로로 넘어갑니다. 쉬는 시간이 지나면 다시 시도합니다.
- 추출은 됐는데 스트림이 바로 끊기면 그 곡을 다른 경로로 한 번 더 시도합니다.
- 스트림 주소는 추출한 IP에 묶여 있어서, ffmpeg도 추출과 같은 경로로 받습니다.
- 모든 경로가 막히면 우회 소스로 재생하고, 패널과 `/음질`에 음질이 낮다는 경고를 표시합니다.
- 곡마다 어느 경로를 썼는지 로그와 `/음질`에 나옵니다.

### 점검하기

```bash
docker compose run --rm bot python -m hqbot.doctor
```

실제 음악 3곡을 경로별로 추출하고, 봇과 같은 방식으로 스트림을 3초 받아 봅니다. 결과는 이렇게 읽습니다.

| 결과 | 의미 |
|---|---|
| 정상 | 이 경로로 고음질 재생 가능 |
| 일부 차단 | 곡에 따라 막힘. 다른 경로가 정상이라면 문제없음 |
| 차단됨 · 우회 소스로만 재생 가능 | 이 경로는 저음질로만 재생됨 |
| 사용 불가 | 프록시에 연결이 안 되거나 전부 막힘 |

WARP 경로의 "출구 IP"에 `WARP 켜짐`이 보여야 WARP를 거치고 있는 것입니다.

### WARP가 막히거나 켜지지 않을 때

- **새 IP로 다시 등록**: `docker compose stop warp && sudo rm -rf data/warp && docker compose up -d warp`
- **`open tun: Operation not permitted`**: 서버에서 `sudo modprobe tun` 후 다시 시작합니다.
- **끄기**: `.env`에서 `COMPOSE_PROFILES`와 `WARP_PROXY` 줄을 지웁니다.

WARP 컨테이너는 Cloudflare 공식 WARP 클라이언트를 담은 [caomingjun/warp](https://github.com/cmj2002/warp-docker) 이미지를 씁니다. 포트를 바깥에 열지 않아 봇 컨테이너에서만 접근할 수 있습니다. WARP IP도 유튜브가 막을 수 있으므로 확실한 보장은 아닙니다.

### 가장 확실한 방법: 가정용 회선

유튜브는 가정용 IP를 가장 신뢰합니다. WARP로 부족하면 `YTDLP_PROXY`에 가정용 회선을 거치는 HTTP 프록시를 넣으세요. 이 경로가 가장 먼저 쓰입니다.

- **유료 주거용(residential) 프록시**: 사용량(GB)만큼 과금됩니다. 음악은 1시간에 약 60~70MB를 씁니다. 재생 도중 IP가 바뀌면 끊기므로 "고정(sticky) 세션"을 지원하는 상품이어야 합니다.
- **집 PC/공유기를 프록시로**: 집에 항상 켜 둔 기기에 HTTP 프록시를 띄우고 VPN(Tailscale, WireGuard 등)으로 서버와 연결하면 무료입니다.
- 데이터센터 프록시는 서버 IP와 같은 종류라 효과가 없습니다.
- SOCKS 프록시는 지원하지 않습니다. (ffmpeg가 HTTP 프록시만 쓸 수 있음)

### 쿠키 (보조 수단)

연령 제한 영상에는 쿠키가 필요합니다. 차단 대응으로는 효과가 일정하지 않고, 데이터센터 IP에서 쓰인 계정은 유튜브가 제한할 수 있어 본 계정이 아닌 별도 계정을 써야 합니다.

1. 브라우저 시크릿 창에서 유튜브에 로그인합니다.
2. 쿠키 내보내기 확장 프로그램으로 `youtube.com` 쿠키를 Netscape 형식 `cookies.txt`로 저장하고 시크릿 창을 닫습니다.
3. 파일을 서버의 `data/cookies.txt`에 두고 `.env`에 `YTDLP_COOKIES_FILE=data/cookies.txt`를 넣은 뒤 재시작합니다.

### yt-dlp 최신 유지

유튜브가 바뀌면 오래된 yt-dlp는 동작하지 않습니다. Docker 구성은 시작할 때마다 최신으로 올리므로, 갑자기 재생이 안 되면 `docker compose restart bot`을 먼저 해보세요.

## 스포티파이

스포티파이는 음원 자체를 외부에 제공하지 않습니다. 이 봇은 링크에서 **곡 목록(제목·아티스트·길이)만** 읽고, 재생 직전에 유튜브 뮤직에서 같은 곡을 찾아 재생합니다. 길이와 제목을 비교해 라이브·리믹스 버전이 아닌 원곡을 고릅니다.

- 곡, 앨범, 플레이리스트 링크와 `spotify.link` 단축 링크를 지원합니다.
- 공개된 링크만 읽을 수 있습니다. 비공개 플레이리스트는 공개로 바꿔야 합니다.
- 긴 플레이리스트는 앞부분(보통 100곡 이내)만 읽힙니다.
- 로그인 없이 볼 수 있는 공개 임베드 페이지를 읽는 비공식 방식입니다. 스포티파이가 페이지 구조를 바꾸면 동작하지 않을 수 있습니다. (공식 API는 2026년 2월 개편 이후 본인이 만든 플레이리스트의 곡만 제공하고 프리미엄 계정이 필요해 쓰지 않았습니다)

## 알아둘 점

- **유튜브 약관**: 유튜브 음원을 봇으로 추출해 재생하는 것은 유튜브 서비스 약관에 어긋납니다. 개인 서버에서 쓰는 용도로 만들었으며, 공개 서비스로 운영하는 것은 권하지 않습니다.
- **davey 버전 고정**: 디스코드는 2026년 3월부터 모든 음성 연결에 종단간 암호화(DAVE)를 요구합니다. discord.py 2.7.1은 `davey` 0.2와 맞지 않아 재생 도중 들어온 사람에게 소리가 들리지 않는 문제가 있어 0.1.x로 고정했습니다. discord.py가 0.2를 지원하면 `requirements.txt`의 두 줄을 함께 올리면 됩니다.

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| 슬래시 명령어가 안 보임 | `DEV_GUILD_ID` 설정 후 재시작. 초대할 때 `applications.commands`를 선택했는지 확인 |
| 시작하자마자 종료되며 인텐트 오류 | 포털에서 Message Content Intent를 켜거나 `.env`에 `MESSAGE_CONTENT_INTENT=false` |
| "유튜브가 이 서버의 IP를 봇으로 의심해 차단" | `python -m hqbot.doctor`로 경로 점검 후 "유튜브 차단 대응" |
| 패널에 "음질이 낮은 우회 소스" 경고 | 모든 경로가 막힌 상태. WARP 재등록 또는 `YTDLP_PROXY` 추가 |
| 음질이 여전히 나쁨 | `/음질`에서 채널 비트레이트 확인. 듣는 쪽이 블루투스 헤드셋 마이크를 쓰면 통화 모드로 바뀌어 음질이 크게 떨어지므로 입력 장치를 다른 마이크로 변경 |
| 나중에 들어온 사람만 소리가 안 들림 | `pip show davey`가 0.1.x인지 확인 |
| 노래 채널에 입력해도 반응 없음 | Message Content Intent, 봇의 채널 권한(메시지 보내기·관리) 확인 |

로그는 `docker compose logs -f bot`으로 봅니다. 곡마다 `재생: 곡 제목 | 원본 그대로 전달 · OPUS 141kbps (채널 384kbps, 포맷 251, 경로 warp)` 같은 줄이 남아 실제 처리 방식과 경로를 확인할 수 있습니다.

## 개발

```bash
pip install -r requirements-dev.txt
python -m pytest
```

테스트에는 실제 ffmpeg를 돌려 봇이 디스코드로 보낼 패킷을 검사하는 항목이 포함됩니다. Opus 원본은 패킷이 원본과 하나하나 같은지(재인코딩 없음), AAC 원본은 20ms 프레임으로 약 384kbps가 나오는지 확인합니다.

```
hqbot/
  quality.py      음질 결정(그대로 전달 / 인코딩)과 ffmpeg 옵션
  player.py       서버별 대기열, 반복, 자동 재생, 재생 루프
  sources/        유튜브(yt-dlp), 접속 경로 전환, 유튜브 뮤직 검색·라디오, 스포티파이 링크, 링크 분류
  doctor.py       유튜브 접속 점검 도구
  cogs/music.py   슬래시 명령어
  cogs/panel.py   노래 전용 채널과 버튼 패널
  store.py        서버별 설정(SQLite)
```
