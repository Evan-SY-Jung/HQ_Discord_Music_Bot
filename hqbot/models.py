"""대기열에 들어가는 곡과 재생 상태 모델."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field


class LoopMode(enum.Enum):
    OFF = "off"
    ONE = "one"
    ALL = "all"

    @property
    def label(self) -> str:
        return {"off": "끔", "one": "한 곡", "all": "전체"}[self.value]

    def next(self) -> "LoopMode":
        order = [LoopMode.OFF, LoopMode.ALL, LoopMode.ONE]
        return order[(order.index(self) + 1) % len(order)]


@dataclass
class Track:
    """재생할 곡 하나.

    ``video_id`` 가 있으면 유튜브 영상으로 바로 재생한다.
    스포티파이에서 온 곡은 제목/아티스트만 있으므로 ``video_id`` 없이 들어오고,
    재생 직전에 유튜브 뮤직에서 같은 곡을 찾아 채운다.
    유튜브가 아닌 일반 링크는 ``page_url`` 로 재생한다.
    """

    title: str
    artist: str | None = None
    duration: int | None = None  # 초
    video_id: str | None = None
    page_url: str | None = None
    thumbnail: str | None = None
    origin: str = "youtube"  # youtube | ytmusic | spotify | autoplay | url
    requester_id: int | None = None
    requester_name: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def url(self) -> str | None:
        """사람이 열어볼 수 있는 링크."""
        if self.video_id:
            return f"https://www.youtube.com/watch?v={self.video_id}"
        return self.page_url

    @property
    def playback_url(self) -> str | None:
        """yt-dlp 에 넘길 주소."""
        if self.video_id:
            return f"https://www.youtube.com/watch?v={self.video_id}"
        return self.page_url

    @property
    def search_query(self) -> str:
        return f"{self.artist} {self.title}".strip() if self.artist else self.title

    @property
    def display(self) -> str:
        return f"{self.artist} - {self.title}" if self.artist else self.title


@dataclass(frozen=True)
class StreamInfo:
    """yt-dlp 가 돌려준 실제 오디오 스트림 정보."""

    url: str
    acodec: str | None
    abr: float | None  # kbps
    asr: int | None  # Hz
    extractor: str
    format_id: str | None = None
    http_headers: dict[str, str] = field(default_factory=dict)
    is_live: bool = False
    title: str | None = None
    uploader: str | None = None
    duration: int | None = None
    thumbnail: str | None = None
    video_id: str | None = None
    route: str = "direct"  # 이 스트림을 얻은 경로
    proxy: str | None = None  # 스트림을 받을 때도 같은 경로를 써야 한다
    degraded: bool = False  # 차단을 피하려고 음질이 낮은 우회 소스를 쓴 경우
    local: bool = False  # url 이 내려받은 파일 경로인 경우
    size: int | None = None  # 내려받은 파일 크기(바이트)
    premium_tried: bool = False  # 프리미엄 음원을 먼저 시도한 결과인지(보관함 재사용 판단용)


def format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "--:--"
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"
