"""유튜브에 접속하는 경로(직접 / WARP / 사용자 프록시) 관리.

클라우드 서버의 IP는 유튜브가 봇으로 의심해 막는 일이 잦다. 경로를 여러 개 두고,
막힌 경로는 일정 시간 쉬게 한 뒤 다음 경로로 자동으로 넘어간다.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable
from urllib.parse import urlsplit, urlunsplit

ROUTE_LABELS = {
    "proxy": "사용자 프록시",
    "warp": "Cloudflare WARP",
    "direct": "직접 연결",
    "cache": "보관된 파일",
}

# 경로(IP) 때문에 생기는 오류. 이 경우 그 경로를 한동안 쉬게 한다.
_ROUTE_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "http error 403",
    "http error 429",
    "too many requests",
    "content isn't available, try again later",
    "content isn’t available, try again later",
    "unable to connect to proxy",
    "proxyerror",
    "tunnel connection failed",
    "connection refused",
    "connection reset",
    "timed out",
    "failed to resolve",
    "name or service not known",
    "temporary failure in name resolution",
)
# 영상 자체의 문제. 다른 경로로 바꿔도 소용없다.
_VIDEO_MARKERS = (
    "private video",
    "has been removed",
    "removed by the uploader",
    "has been terminated",
    "members-only",
    "join this channel",
    "confirm your age",
    "age-restricted",
    "not available in your country",
    "copyright",
    "premieres in",
    "live event will begin",
    "unsupported url",
    "is not a valid url",
)


# 프록시 자체에 연결이 안 되는 경우(예: WARP 컨테이너가 아직 뜨는 중). 금방 다시 시도한다.
_CONNECTIVITY_MARKERS = (
    "unable to connect to proxy",
    "proxyerror",
    "tunnel connection failed",
    "connection refused",
    "failed to resolve",
    "name or service not known",
    "temporary failure in name resolution",
)
CONNECTIVITY_COOLDOWN = 60.0


def is_connectivity_error(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _CONNECTIVITY_MARKERS)


def classify_error(text: str) -> str:
    """오류 문구를 'route'(경로 문제) / 'video'(영상 문제) / 'unknown' 으로 나눈다."""
    lowered = text.lower()
    if any(marker in lowered for marker in _ROUTE_MARKERS):
        return "route"
    if any(marker in lowered for marker in _VIDEO_MARKERS):
        return "video"
    return "unknown"


def mask_proxy(proxy: str | None) -> str:
    """로그에 찍을 때 프록시 주소의 비밀번호를 가린다."""
    if not proxy:
        return "-"
    parts = urlsplit(proxy)
    if parts.username or parts.password:
        host = parts.hostname or ""
        if parts.port:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, f"***@{host}", parts.path, "", ""))
    return proxy


@dataclass
class Route:
    name: str  # proxy | warp | direct
    proxy: str | None
    blocked_until: float = 0.0
    last_error: str | None = None

    @property
    def label(self) -> str:
        return ROUTE_LABELS.get(self.name, self.name)


class RouteBook:
    def __init__(
        self,
        routes: list[Route],
        cooldown: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not routes:
            routes = [Route("direct", None)]
        self._routes = routes
        self._cooldown = cooldown
        self._clock = clock
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._routes)

    @property
    def names(self) -> list[str]:
        return [route.name for route in self._routes]

    def get(self, name: str) -> Route | None:
        return next((route for route in self._routes if route.name == name), None)

    def ordered(self, avoid: Iterable[str] = ()) -> list[Route]:
        """시도할 순서. 쉬는 중인 경로는 맨 뒤로(곧 풀리는 것부터) 보낸다."""
        avoid = set(avoid)
        with self._lock:
            now = self._clock()
            usable = [r for r in self._routes if r.name not in avoid]
            ready = [r for r in usable if r.blocked_until <= now]
            cooling = sorted((r for r in usable if r.blocked_until > now), key=lambda r: r.blocked_until)
            return ready + cooling or list(self._routes)

    def mark_blocked(self, name: str, error: str | None = None) -> None:
        """경로를 쉬게 한다. 연결 자체가 안 된 경우는 차단이 아니므로 짧게만 쉰다."""
        cooldown = self._cooldown
        if error and is_connectivity_error(error):
            cooldown = min(cooldown, CONNECTIVITY_COOLDOWN)
        with self._lock:
            route = self.get(name)
            if route is not None:
                route.blocked_until = self._clock() + cooldown
                route.last_error = error

    def mark_ok(self, name: str) -> None:
        with self._lock:
            route = self.get(name)
            if route is not None:
                route.blocked_until = 0.0
                route.last_error = None

    def is_cooling(self, name: str) -> bool:
        with self._lock:
            route = self.get(name)
            return bool(route and route.blocked_until > self._clock())

    def describe(self) -> str:
        return " → ".join(
            f"{r.label}({mask_proxy(r.proxy)})" if r.proxy else r.label for r in self._routes
        )


def build_routes(order: list[str], proxy: str | None, warp_proxy: str | None, cooldown: float) -> RouteBook:
    """설정에서 경로 목록을 만든다. 주소가 없는 경로는 건너뛴다."""
    available = {"proxy": proxy, "warp": warp_proxy}
    routes: list[Route] = []
    for name in order:
        if name == "direct":
            routes.append(Route("direct", None))
        elif available.get(name):
            routes.append(Route(name, available[name]))
    return RouteBook(routes, cooldown)
