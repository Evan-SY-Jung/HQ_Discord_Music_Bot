"""내려받은 음원 파일 보관함.

유튜브 스트림 주소를 ffmpeg 로 직접 열면 403 으로 거부되는 일이 잦다. 그래서 yt-dlp 로
파일을 먼저 내려받아 재생하고, 같은 곡을 다시 틀 때는 유튜브에 요청하지 않고 이 파일을 쓴다.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from .models import StreamInfo

log = logging.getLogger(__name__)

IN_USE_SECONDS = 15 * 60  # 최근에 쓴 파일은 재생 중일 수 있으니 지우지 않는다
STALE_PARTIAL_SECONDS = 60 * 60
DEGRADED_TTL_SECONDS = 30 * 60  # 저음질 우회 소스는 잠깐만 재사용한다(차단이 풀리면 원본으로 돌아가도록)
_META_FIELDS = (
    "acodec", "abr", "asr", "extractor", "format_id", "title", "uploader", "duration",
    "thumbnail", "video_id", "degraded", "premium_tried",
)


class AudioCache:
    def __init__(self, directory: Path, max_bytes: int) -> None:
        self.directory = Path(directory)
        self.max_bytes = max(0, max_bytes)
        self._lock = threading.Lock()
        self._premium_checks_since = 0.0
        self.directory.mkdir(parents=True, exist_ok=True)

    def reset_premium_checks(self) -> None:
        """로그인 파일을 교체하면 이전 계정에서 확인한 일반 음원의 포맷을 다시 확인한다."""
        with self._lock:
            self._premium_checks_since = time.time()

    def _meta_path(self, video_id: str) -> Path:
        return self.directory / f"{video_id}.json"

    def lookup(self, video_id: str | None, require_premium_tried: bool = False) -> StreamInfo | None:
        """보관된 파일이 있으면 그 정보를 돌려준다.

        require_premium_tried: 프리미엄 음원을 켜기 전에 받아 둔 파일은 건너뛰어 다시 받게 한다.
        """
        if not video_id:
            return None
        with self._lock:
            meta_path = self._meta_path(video_id)
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                audio = self.directory / meta["file"]
                if not audio.is_file() or audio.stat().st_size == 0:
                    raise FileNotFoundError(audio)
            except (OSError, ValueError, KeyError):
                meta_path.unlink(missing_ok=True)
                return None
            if meta.get("degraded") and time.time() - meta.get("saved_at", 0) > DEGRADED_TTL_SECONDS:
                audio.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                return None
            checked = bool(meta.get("premium_tried")) and meta.get("saved_at", 0) >= self._premium_checks_since
            if require_premium_tried and not checked:
                return None
            for path in (audio, meta_path):
                try:
                    path.touch()  # 최근에 쓴 것으로 표시
                except OSError:
                    pass
            skip = ("extractor", "degraded", "premium_tried")
            fields = {key: meta.get(key) for key in _META_FIELDS if key not in skip}
            return StreamInfo(
                url=str(audio),
                local=True,
                route="cache",
                size=audio.stat().st_size,
                extractor=meta.get("extractor") or "Youtube",
                degraded=bool(meta.get("degraded")),
                premium_tried=checked,
                **fields,
            )

    def store(self, info: StreamInfo) -> None:
        """방금 내려받은 파일을 다음에도 쓸 수 있게 기록한다."""
        if not info.local or not info.video_id:
            return
        audio = Path(info.url)
        if audio.parent != self.directory or not audio.is_file():
            return
        meta = {key: getattr(info, key) for key in _META_FIELDS}
        meta.update(file=audio.name, saved_at=time.time())
        with self._lock:
            self._meta_path(info.video_id).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    def discard(self, video_id: str | None) -> None:
        """깨진 파일 등 다시 쓰면 안 되는 항목을 지운다."""
        if not video_id:
            return
        with self._lock:
            meta_path = self._meta_path(video_id)
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                (self.directory / meta["file"]).unlink(missing_ok=True)
            except (OSError, ValueError, KeyError):
                pass
            meta_path.unlink(missing_ok=True)

    def evict(self) -> int:
        """용량 한도를 넘으면 오래 안 쓴 파일부터 지운다. 지운 파일 수를 돌려준다."""
        removed = 0
        now = time.time()
        with self._lock:
            entries: list[tuple[float, int, Path]] = []
            for path in self.directory.iterdir():
                if not path.is_file():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if path.suffix in (".part", ".ytdl"):
                    if now - stat.st_mtime > STALE_PARTIAL_SECONDS:
                        path.unlink(missing_ok=True)
                    continue
                if path.suffix == ".json":
                    continue
                entries.append((stat.st_mtime, stat.st_size, path))

            total = sum(size for _, size, _ in entries)
            for mtime, size, path in sorted(entries):
                if total <= self.max_bytes:
                    break
                if now - mtime < IN_USE_SECONDS:
                    continue
                path.unlink(missing_ok=True)
                total -= size
                removed += 1

            # 음원 파일이 없어진 기록은 함께 정리한다.
            for meta_path in self.directory.glob("*.json"):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if not (self.directory / meta["file"]).is_file():
                        meta_path.unlink(missing_ok=True)
                except (OSError, ValueError, KeyError):
                    meta_path.unlink(missing_ok=True)
        if removed:
            log.info("보관함 정리: 오래된 음원 %d개 삭제", removed)
        return removed
