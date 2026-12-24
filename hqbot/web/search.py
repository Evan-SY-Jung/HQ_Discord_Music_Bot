"""대시보드의 음악 검색: 연관 검색어, 곡, 가수, 앨범.

봇이 쓰는 유튜브 뮤직 연결을 그대로 쓴다. 같은 검색을 여러 번 보내지 않도록 결과를 잠깐 기억하고,
한꺼번에 나가는 요청 수를 제한한다.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict, deque
from dataclasses import replace
from typing import Any, Callable

from ..models import Track
from ..sources.ytmusic import track_from_item

log = logging.getLogger(__name__)

KINDS = ("songs", "artists", "albums")
QUERY_MAX = 100
RESULT_LIMIT = 20
SUGGEST_LIMIT = 8
RESULT_SECONDS = 10 * 60
SUGGEST_SECONDS = 30 * 60
CACHE_ENTRIES = 300
REMEMBERED_TRACKS = 4000
REQUEST_SECONDS = 15
PARALLEL = 4
PER_MINUTE = 90  # 한 사람이 1분에 보낼 수 있는 검색(연관 검색어 포함)

_SIZE = re.compile(r"=w\d+-h\d+")
_YEAR = re.compile(r"(?:19|20)\d{2}")


class SearchFailed(Exception):
    """유튜브 뮤직이 답하지 않았거나 읽을 수 없는 답을 줌."""


class TooManySearches(Exception):
    """한 사람이 짧은 시간에 너무 많이 검색함."""


def clean_query(text: str) -> str:
    """앞뒤와 겹친 공백을 정리한다. 쓸 수 없는 검색어면 빈 글자를 돌려준다."""
    text = " ".join(text.split())
    return text if len(text) <= QUERY_MAX else ""


def sized(url: str | None, pixels: int) -> str | None:
    """구글 이미지 주소를 원하는 크기로 바꾼다. 크기가 적혀 있지 않은 주소는 그대로 둔다."""
    return _SIZE.sub(f"=w{pixels}-h{pixels}", url) if url else None


def _picture(item: dict[str, Any], pixels: int) -> str | None:
    thumbs = item.get("thumbnails") or []
    return sized(thumbs[-1].get("url"), pixels) if thumbs else None


def _names(item: dict[str, Any]) -> str:
    return ", ".join(a["name"] for a in item.get("artists") or [] if a.get("name"))


class MusicSearch:
    def __init__(self, client: Callable[[], Any]) -> None:
        self._client = client  # 처음 쓸 때 연결하도록 함수로 받는다
        self._cache: OrderedDict[tuple[str, str], tuple[float, Any]] = OrderedDict()
        self._running: dict[tuple[str, str], asyncio.Task[Any]] = {}
        self._tracks: OrderedDict[str, Track] = OrderedDict()
        self._recent: dict[int, deque[float]] = {}
        self._slots = asyncio.Semaphore(PARALLEL)

    # ------------------------------------------------------------- 요청 관리

    def count(self, user_id: int) -> None:
        """검색 한 번을 센다. 1분에 PER_MINUTE 번을 넘으면 TooManySearches."""
        now = time.monotonic()
        times = self._recent.setdefault(user_id, deque())
        while times and now - times[0] > 60:
            times.popleft()
        if len(times) >= PER_MINUTE:
            raise TooManySearches
        times.append(now)

    async def _fetch(self, key: tuple[str, str], seconds: float, work: Callable[[], Any]) -> Any:
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            self._cache.move_to_end(key)
            return hit[1]
        task = self._running.get(key)
        if task is None:  # 같은 검색이 이미 나가 있으면 그 답을 같이 기다린다
            task = asyncio.create_task(self._run(key, seconds, work))
            self._running[key] = task
            task.add_done_callback(lambda done: self._finished(key, done))
        return await asyncio.shield(task)

    def _finished(self, key: tuple[str, str], task: asyncio.Task[Any]) -> None:
        self._running.pop(key, None)
        if not task.cancelled():
            task.exception()  # 기다리던 사람이 모두 떠났어도 경고가 남지 않게 한다

    async def _run(self, key: tuple[str, str], seconds: float, work: Callable[[], Any]) -> Any:
        async with self._slots:
            try:
                result = await asyncio.wait_for(asyncio.to_thread(work), REQUEST_SECONDS)
            except Exception as exc:  # ytmusicapi 는 여러 종류의 예외를 던진다
                log.warning("대시보드 검색 실패 (%s): %s", key[0], type(exc).__name__)
                raise SearchFailed from exc
        self._cache[key] = (time.monotonic() + seconds, result)
        while len(self._cache) > CACHE_ENTRIES:
            self._cache.popitem(last=False)
        return result

    # ----------------------------------------------------------------- 검색

    async def suggest(self, query: str) -> list[str]:
        def work() -> list[str]:
            found = self._client().get_search_suggestions(query)
            return [text for text in found if isinstance(text, str) and text.strip()][:SUGGEST_LIMIT]

        return await self._fetch(("suggest", query.casefold()), SUGGEST_SECONDS, work)

    async def search(self, kind: str, query: str) -> list[dict[str, Any]]:
        def work() -> list[tuple[dict[str, Any], Track | None]]:
            items = self._client().search(query, filter=kind, limit=RESULT_LIMIT)
            shaped = [getattr(self, f"_{kind}")(item) for item in items[:RESULT_LIMIT]]
            return [pair for pair in shaped if pair is not None]

        found = await self._fetch((kind, query.casefold()), RESULT_SECONDS, work)
        for _, track in found:
            if track is not None:
                self._remember(track)
        return [shown for shown, _ in found]

    @staticmethod
    def _songs(item: dict[str, Any]) -> tuple[dict[str, Any], Track | None] | None:
        track = track_from_item(item)
        if track is None or item.get("isAvailable") is False:
            return None
        track = replace(track, thumbnail=sized(track.thumbnail, 400))  # 플리 표지로도 쓰이므로 크게
        return (
            {
                "video_id": track.video_id,
                "title": track.title,
                "artist": track.artist or "",
                "album": (item.get("album") or {}).get("name") or "",
                "duration": track.duration,
                "thumbnail": sized(track.thumbnail, 120),
            },
            track,
        )

    @staticmethod
    def _artists(item: dict[str, Any]) -> tuple[dict[str, Any], None] | None:
        name = item.get("artist") or _names(item)
        if not name or not item.get("browseId"):
            return None
        return {"id": item["browseId"], "name": name, "thumbnail": _picture(item, 300)}, None

    @staticmethod
    def _albums(item: dict[str, Any]) -> tuple[dict[str, Any], None] | None:
        if not item.get("title") or not item.get("browseId"):
            return None
        # 한국어 결과에서는 발매 연도가 year 대신 views 칸에 "2026년" 으로 들어온다
        year = _YEAR.search(f"{item.get('year') or ''} {item.get('views') or ''}")
        return {
            "id": item["browseId"],
            "title": item["title"],
            "type": item.get("type") or "앨범",
            "year": year.group(0) if year else "",
            "artist": _names(item),
            "thumbnail": _picture(item, 400),
        }, None

    # ------------------------------------------------------------- 담을 곡

    def _remember(self, track: Track) -> None:
        assert track.video_id is not None
        self._tracks[track.video_id] = track
        self._tracks.move_to_end(track.video_id)
        while len(self._tracks) > REMEMBERED_TRACKS:
            self._tracks.popitem(last=False)

    async def track(self, video_id: str, query: str) -> Track | None:
        """담으려는 곡의 정보. 화면이 보낸 제목은 믿지 않고 검색 결과에서 찾는다.

        봇이 다시 시작해 기억이 사라졌으면 그 곡을 찾았던 검색어로 한 번 더 검색한다.
        """
        if video_id not in self._tracks and query:
            await self.search("songs", query)
        found = self._tracks.get(video_id)
        return replace(found) if found else None
