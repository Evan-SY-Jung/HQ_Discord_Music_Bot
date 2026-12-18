"""서버에서 유튜브 재생이 실제로 되는지 경로별로 점검한다.

    python -m hqbot.doctor
    docker compose run --rm bot python -m hqbot.doctor

봇을 켜기 전에, 그리고 재생이 안 될 때 실행한다. 디스코드 토큰은 필요 없다.
"""

from __future__ import annotations

import logging
import shutil
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass, replace
from importlib import metadata
from pathlib import Path

import discord

from .config import Config
from .models import StreamInfo
from .quality import ffmpeg_kwargs, plan_playback
from .sources import SourceError
from .sources.routes import Route, RouteBook, mask_proxy
from .sources.youtube import PREMIUM_FORMAT_IDS, YouTube
from .sources.ytmusic import YouTubeMusic

TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
SEARCHES = ["아이유 좋은 날", "NewJeans Hype Boy", "Bruno Mars Die With A Smile"]
FALLBACK_VIDEO_IDS = ["jNQXAC9IVRw"]
SAMPLE_PACKETS = 150  # 20ms × 150 = 3초


def _version(package: str) -> str:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return "없음"


def check_environment(config: Config) -> bool:
    ffmpeg = shutil.which("ffmpeg") is not None
    runtime = "deno" if shutil.which("deno") else ("node" if shutil.which("node") else None)
    print("[환경]")
    print(f"  ffmpeg: {'있음' if ffmpeg else '없음 → 설치 필요'}")
    print(f"  JavaScript 런타임: {runtime or '없음 → Deno 설치 필요'}")
    print(f"  yt-dlp {_version('yt-dlp')} · discord.py {_version('discord.py')} · davey {_version('davey')}")
    print(f"  쿠키: {config.ytdlp_cookies_file + ' 사용' if config.ytdlp_cookies_file else '사용 안 함'}")
    if config.ytmusic_premium:
        note = "" if config.ytdlp_cookies_file else " (쿠키가 없어 적용되지 않음)"
        print(f"  프리미엄 음원: 켬{note}")
    return ffmpeg and runtime is not None


def exit_address(route: Route) -> str:
    """이 경로로 나갔을 때 바깥에서 보이는 IP."""
    handlers = []
    if route.proxy:
        handlers.append(urllib.request.ProxyHandler({"http": route.proxy, "https": route.proxy}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(TRACE_URL, timeout=10) as response:
            fields = dict(
                line.split("=", 1) for line in response.read().decode().splitlines() if "=" in line
            )
    except Exception as exc:
        return f"확인 실패 ({type(exc).__name__}: {str(exc)[:80]})"
    text = f"{fields.get('ip', '?')} ({fields.get('loc', '?')}/{fields.get('colo', '?')}"
    if route.name == "warp":
        text += ", WARP 켜짐" if fields.get("warp") in ("on", "plus") else ", ⚠ WARP 꺼짐"
    return text + ")"


def sample_playback(info: StreamInfo, *, max_kbps: int = 384) -> str:
    """봇이 재생할 때와 같은 옵션으로 ffmpeg 를 돌려 3초 분량의 패킷을 받아 본다."""
    plan = plan_playback(info, channel_bitrate_bps=384_000, max_kbps=max_kbps)
    source = discord.FFmpegOpusAudio(info.url, **ffmpeg_kwargs(info, plan, info.proxy))
    packets = 0
    size = 0
    started = time.monotonic()
    try:
        while packets < SAMPLE_PACKETS and time.monotonic() - started < 30:
            data = source.read()
            if not data:
                break
            if data.startswith((b"OpusHead", b"OpusTags")):
                continue
            packets += 1
            size += len(data)
    finally:
        source.cleanup()
    if packets < SAMPLE_PACKETS // 2:
        return f"실패 (패킷 {packets}개만 수신)"
    kbps = size * 8 / (packets * 0.02) / 1000
    return f"정상 · {plan.describe()} · FFmpeg 출력 평균 {kbps:.0f}kbps"


def test_tracks(config: Config) -> list[tuple[str, str]]:
    """점검에 쓸 (이름, 주소) 목록. 봇이 실제로 재생하는 유튜브 뮤직 '노래'를 쓴다."""
    tracks: list[tuple[str, str]] = []
    music = YouTubeMusic(config)
    for query in SEARCHES:
        found = music.search_songs(query, limit=1)
        if found and found[0].playback_url:
            tracks.append((found[0].display, found[0].playback_url))
    if not tracks:
        print("  (유튜브 뮤직 검색이 되지 않아 기본 영상으로 점검합니다)")
        tracks = [(vid, f"https://www.youtube.com/watch?v={vid}") for vid in FALLBACK_VIDEO_IDS]
    return tracks


@dataclass(frozen=True)
class RouteResult:
    passed: int  # 고음질 소스로 추출된 곡 수
    degraded: int  # 우회 소스로만 된 곡 수
    stream_ok: bool
    total: int

    @property
    def state(self) -> str:
        if self.passed == self.total and self.stream_ok:
            return "정상"
        if self.passed and self.stream_ok:
            return f"일부 차단 (고음질 {self.passed}/{self.total}곡)"
        if self.degraded and self.stream_ok:
            return f"차단됨 · 우회 소스로만 재생 가능 ({self.degraded}/{self.total}곡, 음질 낮음)"
        return "사용 불가"


def check_route(config: Config, route: Route, tracks: list[tuple[str, str]]) -> RouteResult:
    print(f"\n[경로: {route.label}]" + (f" {mask_proxy(route.proxy)}" if route.proxy else ""))
    print(f"  출구 IP: {exit_address(route)}")

    passed = 0
    degraded = 0
    premium_hits = 0
    first: StreamInfo | None = None
    fallback: StreamInfo | None = None
    stream_ok = False
    # 보관함에 있는 파일이 결과를 가리지 않도록 경로마다 빈 임시 폴더에 받는다.
    with tempfile.TemporaryDirectory(prefix="hq-doctor-") as folder:
        # 점검 프로세스가 실행 중인 봇의 로그인 파일을 덮어쓰지 않도록 한다.
        youtube = YouTube(replace(config, data_dir=Path(folder)), persist_cookies=False)
        youtube.routes = RouteBook([Route(route.name, route.proxy)])  # 다른 경로로 넘어가지 않게 고정
        for name, url in tracks:
            started = time.monotonic()
            try:
                info = youtube.fetch(url)
            except SourceError as exc:
                print(f"  ✘ {name}: {str(exc)[:90]}")
                continue
            took = time.monotonic() - started
            how = f"{(info.size or 0) / 1e6:.1f}MB 내려받기 {took:.1f}초" if info.local else "스트리밍"
            if info.degraded:
                degraded += 1
                print(f"  △ {name}: 차단됨 → 우회 소스로만 가능 ({(info.acodec or '?').upper()}, 포맷 {info.format_id}, 음질 낮음, {how})")
                fallback = fallback or info
                continue
            passed += 1
            first = first or info
            rate = f"{info.abr:.0f}kbps" if info.abr else "?"
            tier = "프리미엄 " if str(info.format_id) in PREMIUM_FORMAT_IDS else ""
            premium_hits += bool(tier)
            print(f"  ✔ {name}: {tier}{(info.acodec or '?').upper()} {rate} (포맷 {info.format_id}, {how})")

        target = first or fallback
        if target is not None:
            try:
                result = sample_playback(target, max_kbps=config.max_bitrate_kbps)
            except Exception as exc:
                result = f"실패 ({type(exc).__name__}: {str(exc)[:80]})"
            stream_ok = result.startswith("정상")
            print(f"  로컬 재생 시험(채널 384kbps 가정, 봇 상한 {config.max_bitrate_kbps}kbps) · {result}")
            print("  실제 음성 채널 설정과 곡별 변환 여부는 디스코드 /음질에서 확인하세요.")
        if youtube.cookies_expired:
            print("  ⚠ 쿠키가 만료되었습니다. 새로 내보내서 교체해 주세요.")
        if youtube.premium_enabled and passed and not premium_hits:
            print("  ⚠ 프리미엄 음원(256kbps)을 받지 못했습니다. 계정이 유튜브 프리미엄인지 확인해 주세요.")
    return RouteResult(passed, degraded, stream_ok, len(tracks))


def main() -> int:
    try:
        config = Config.from_env(require_token=False)
    except (RuntimeError, ValueError) as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        return 1

    logging.basicConfig(level=logging.ERROR)  # 경로별 경고는 아래 표로 대신 보여준다
    print("HQ 뮤직봇 점검\n")
    environment_ok = check_environment(config)

    routes = YouTube(config).routes.ordered()
    print(f"\n[점검할 곡] 경로 순서: {' → '.join(r.label for r in routes)}")
    tracks = test_tracks(config)
    for name, _ in tracks:
        print(f"  - {name}")

    results = {route.name: check_route(config, route, tracks) for route in routes}

    print("\n[결과]")
    for route in routes:
        print(f"  {route.label}: {results[route.name].state}")

    if not environment_ok:
        print("\n환경에 빠진 것이 있습니다. 위 [환경] 항목을 먼저 해결해 주세요.")
        return 1
    working = [route for route in routes if results[route.name].state == "정상"]
    if working:
        print(f"\n'{working[0].label}' 경로로 고음질 재생이 됩니다. 막히면 다음 경로로 자동 전환됩니다.")
        return 0
    if any(r.passed and r.stream_ok for r in results.values()):
        print("\n일부 곡만 고음질로 재생됩니다. README 의 '유튜브 차단 대응'에서 경로를 추가해 주세요.")
        return 2
    if any(r.degraded and r.stream_ok for r in results.values()):
        print("\n고음질 소스는 모든 경로에서 막혀 있고, 음질이 낮은 우회 소스로만 재생됩니다.")
        print("README 의 '유튜브 차단 대응'에서 WARP 나 프록시 경로를 추가해 주세요.")
        return 2
    print("\n모든 경로가 막혀 있습니다. 아래 중 하나가 필요합니다. (README 의 '유튜브 차단 대응' 참고)")
    if config.ytdlp_cookies_file:
        print("  - 쿠키를 새로 내보내 교체 (만료되었거나 계정이 제한되었을 수 있음)")
    else:
        print("  - 쿠키 파일 설정: 별도 구글 계정의 유튜브 쿠키를 data/cookies.txt 로 저장하고")
        print("    .env 에 YTDLP_COOKIES_FILE=data/cookies.txt 추가")
    print("  - 가정용 회선을 거치는 HTTP 프록시를 .env 의 YTDLP_PROXY 에 설정")
    return 3


if __name__ == "__main__":
    sys.exit(main())
