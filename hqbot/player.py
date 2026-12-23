"""서버(길드)별 플레이어: 대기열, 반복, 셔플, 자동 재생, 실제 재생 루프."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import sqlite3
import time
from collections import deque
from typing import TYPE_CHECKING

import discord

from .models import LoopMode, StreamInfo, Track
from .quality import PlaybackPlan, ffmpeg_kwargs, plan_playback
from .sources import SessionUnavailableError, SourceError
from .incident import report, request_failure, token
from .voice_recovery import ObservedVoice, VoiceRecovery

if TYPE_CHECKING:
    from .bot import HQBot

log = logging.getLogger(__name__)

STREAM_CACHE_SECONDS = 30 * 60  # 유튜브 스트림 주소를 재사용하는 시간
QUICK_FAIL_SECONDS = 3.0  # 이보다 빨리 끝나면 재생 실패로 본다
MAX_CONSECUTIVE_FAILURES = 3
FAILURE_BACKOFF_SECONDS = 10.0
SESSION_POLL_SECONDS = 5.0  # 인증 중단 시 로컬 상태만 확인한다
HISTORY_LIMIT = 50
SESSION_LIMIT = 500  # '방금 들은 곡'으로 저장할 수 있는 최대 곡 수
VOICE_CONNECT_TIMEOUT = 30.0


def track_key(track: Track) -> tuple:
    """같은 곡인지 판단하는 기준."""
    return ("id", track.video_id) if track.video_id else ("name", track.title, track.artist)


def humans_in(channel: discord.abc.Connectable | None) -> int:
    members = getattr(channel, "members", None) or []
    return sum(1 for m in members if not m.bot)


class GuildPlayer:
    def __init__(self, bot: "HQBot", guild: discord.Guild) -> None:
        self.bot = bot
        self.guild = guild
        self.queue: list[Track] = []
        self.current: Track | None = None
        self.current_plan: PlaybackPlan | None = None
        self.current_info: StreamInfo | None = None
        self.loop_mode: LoopMode = LoopMode.OFF
        self.autoplay: bool = bot.store.get_autoplay(guild.id)
        self.voice: discord.VoiceClient | None = None
        self.text_channel_id: int | None = None

        self.history: list[Track] = []  # 이미 재생한 곡(이전 곡 버튼용), 최근 것이 뒤
        self.session: list[Track] = []  # 이번에 들어와서 들은 곡(중복 없이, 들은 순서대로). 플리 저장용
        self._recent_ids: deque[str] = deque(maxlen=100)
        self._last_played: Track | None = None
        self._going_back = False
        self._seek_to: float | None = None
        # 재생 위치 계산용: ffmpeg 를 시작한 위치 + 그 뒤로 실제 재생된 시간
        self._position_base = 0.0
        self._position_accum = 0.0
        self._position_resumed: float | None = None
        self._wake = asyncio.Event()
        self._finished = asyncio.Event()
        self._skip_requested = False
        self._stop_requested = False
        self._after_error: Exception | None = None
        self._failures = 0
        self._task: asyncio.Task | None = None
        self._alone_task: asyncio.Task | None = None
        self._prefetch_task: asyncio.Task | None = None
        self._closed = False
        self._auth_wait = False
        self._voice_wait = False
        self._last_snapshot = None
        self._attempt_serial = 0
        self.incident_id = token()
        self.link = VoiceRecovery(self)
        self._prefetch_notice: Track | None = None

    # ------------------------------------------------------------ properties

    @property
    def is_playing(self) -> bool:
        return bool(self.voice and (self.voice.is_playing() or self.voice.is_paused()))

    @property
    def is_paused(self) -> bool:
        return bool(self.voice and self.voice.is_paused())

    @property
    def channel(self) -> discord.VoiceChannel | discord.StageChannel | None:
        return self.voice.channel if self.voice else None  # type: ignore[return-value]

    # --------------------------------------------------------------- control

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"player-{self.guild.id}")

    def restore_queue(self, tracks: list[Track]) -> None:
        """중단 당시의 현재 곡 1개와 대기 목록을 빈 플레이어에 한 번에 돌려놓는다."""
        if self.current or self.queue or self._closed or not tracks:
            raise SourceError("빈 플레이어에서만 중단된 대기열을 복구할 수 있습니다.")
        if len(tracks) > self.bot.config.max_queue_size + 1:
            raise SourceError("대기열 한도가 줄었습니다. 전체 목록을 유지합니다.")
        self.bot.store.save_interrupted(self.guild.id, [])
        self.queue.extend(tracks)
        self._failures = 0
        self._wake.set()
        self._notify()

    def add(self, tracks: list[Track], *, front: bool = False) -> int:
        """대기열에 곡을 넣고 실제로 들어간 곡 수를 돌려준다."""
        room = self.bot.config.max_queue_size - len(self.queue)
        accepted = tracks[: max(0, room)]
        for item in accepted:
            if item.origin == "playlist" and item.video_id:
                item.extra["youtube_playlist"] = True
        if not accepted:
            return 0
        if front:
            self.queue[0:0] = accepted
        else:
            self.queue.extend(accepted)
        self._failures = 0
        self._wake.set()
        self._notify()
        if self.is_playing:
            self._start_prefetch()
        return len(accepted)

    def skip(self) -> bool:
        """현재 곡을 넘긴다. 곡을 불러오는 중이어도 동작한다."""
        if self.current is None:
            return False
        self._skip_requested = True
        if self.link.pending and self.queue:
            self._auth_wait = False
            self._voice_wait = True
            self._save_auth_wait()
        else:
            self._finish_auth_wait()
        self._wake.set()
        if self.is_playing:
            self.voice.stop()  # type: ignore[union-attr]
        return True

    def stop(self) -> None:
        """대기열을 비우고 재생을 멈춘다(음성 채널에는 남는다)."""
        self.queue.clear()
        self._finish_auth_wait()
        if self.link.pending:
            report(self, "cancel", "control", "manual")
            self.link.veto = "manual"
        self._stop_requested = True
        self._skip_requested = True
        self._wake.set()
        if self.is_playing:
            self.voice.stop()  # type: ignore[union-attr]
        self._notify()

    def pause(self) -> bool:
        if self.voice and self.voice.is_playing():
            self.voice.pause()
            if self._position_resumed is not None:
                self._position_accum += time.monotonic() - self._position_resumed
                self._position_resumed = None
            self._notify()
            return True
        return False

    def resume(self) -> bool:
        if self.voice and self.voice.is_paused():
            self.voice.resume()
            self._position_resumed = time.monotonic()
            self._notify()
            return True
        return False

    @property
    def position(self) -> float | None:
        """지금 재생 중인 위치(초). 재생 중인 곡이 없거나 아직 불러오는 중이면 None."""
        if self.current is None or self.current_plan is None:
            return None
        elapsed = self._position_accum
        if self._position_resumed is not None:
            elapsed += time.monotonic() - self._position_resumed
        position = self._position_base + elapsed
        if self.current.duration:
            position = min(position, float(self.current.duration))
        return max(0.0, position)

    def seek(self, seconds: float) -> bool:
        """지금 곡의 재생 위치를 옮긴다."""
        if self.current is None or self.current_plan is None or not self.is_playing:
            return False
        if self.current_info is not None and self.current_info.is_live:
            return False
        if self.current.duration:
            seconds = min(seconds, max(0.0, self.current.duration - 1))
        self._seek_to = max(0.0, seconds)
        self.voice.stop()  # type: ignore[union-attr]
        return True

    def previous(self) -> bool:
        """이전 곡으로 돌아간다. 지금 곡은 대기열 맨 앞으로 되돌린다."""
        if not self.history:
            return False
        previous = self.history.pop()
        previous.extra.pop("retried", None)
        if self.current is not None:
            self.queue.insert(0, self.current)
            self._going_back = True
        self.queue.insert(0, previous)
        if self.current is not None:
            self.skip()
        else:
            self._wake.set()
        self._notify()
        return True

    def play_now(self, position: int) -> Track | None:
        """대기열의 곡(1부터 시작하는 번호)을 지금 바로 재생한다."""
        if not 1 <= position <= len(self.queue):
            return None
        track = self.queue.pop(position - 1)
        self.queue.insert(0, track)
        if self.current is not None:
            self.skip()
        else:
            self._wake.set()
        self._notify()
        return track

    def clear_queue(self) -> int:
        """기다리는 곡을 모두 뺀다(지금 곡은 계속 재생)."""
        count = len(self.queue)
        self.queue.clear()
        self._notify()
        return count

    def toggle_pause(self) -> bool | None:
        """일시정지면 True, 다시 재생이면 False, 재생 중인 곡이 없으면 None."""
        if self.pause():
            return True
        if self.resume():
            return False
        return None

    def shuffle(self) -> int:
        random.shuffle(self.queue)
        self._notify()
        return len(self.queue)

    def remove(self, position: int) -> Track | None:
        """1부터 시작하는 번호의 곡을 대기열에서 뺀다."""
        if 1 <= position <= len(self.queue):
            track = self.queue.pop(position - 1)
            self._notify()
            return track
        return None

    def set_loop(self, mode: LoopMode) -> None:
        self.loop_mode = mode
        self._notify()

    def set_autoplay(self, enabled: bool) -> None:
        self.autoplay = enabled
        self.bot.store.set_autoplay(self.guild.id, enabled)
        if enabled:
            self._wake.set()
        self._notify()

    async def close(self) -> None:
        """재생을 끝내고 음성 채널에서 나간다."""
        if self._closed:
            return
        self._closed = True
        self.link.cancel()
        self.queue.clear()
        for task in (self._task, self._alone_task, self._prefetch_task):
            if task and not task.done() and task is not asyncio.current_task():
                task.cancel()
        voice, self.voice = self.voice, None
        if voice is not None:
            try:
                voice.stop()
                await voice.disconnect(force=True)
            except Exception:  # 이미 끊긴 연결일 수 있다
                log.debug("음성 연결 해제 중 오류", exc_info=True)
        self.current = None
        self.current_plan = None
        self.current_info = None
        self._notify()

    # ------------------------------------------------------- alone handling

    def on_listeners_changed(self) -> None:
        """채널에 사람이 없으면 일정 시간 뒤 나가고, 돌아오면 취소한다."""
        alone = humans_in(self.channel) == 0
        if alone and (self._alone_task is None or self._alone_task.done()):
            self._alone_task = asyncio.create_task(self._leave_when_alone())
        elif not alone and self._alone_task and not self._alone_task.done():
            self._alone_task.cancel()
            self._alone_task = None

    async def _leave_when_alone(self) -> None:
        await asyncio.sleep(self.bot.config.idle_timeout)
        if humans_in(self.channel) == 0:
            log.info("[%s] 채널에 아무도 없어 나갑니다", self.guild.name)
            await self.bot.players.destroy(self.guild.id, reason="alone")

    # ------------------------------------------------------------- main loop

    async def _run(self) -> None:
        try:
            while not self._closed:
                track = await self._next_track()
                if track is None:
                    log.info("[%s] 대기열이 비어 있어 나갑니다", self.guild.name)
                    self.bot.players.schedule_destroy(self.guild.id, reason="idle")
                    return
                await self._play(track)
        except SessionUnavailableError:
            log.info("[%s] 음원 복구 대기 시간이 지나 나갑니다", self.guild.name)
            self.bot.players.schedule_destroy(self.guild.id, reason="idle")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("[%s] 플레이어 루프가 예기치 않게 종료되었습니다", self.guild.name)
            self.bot.players.schedule_destroy(self.guild.id, reason="error")

    async def _next_track(self) -> Track | None:
        while True:
            if self.queue:
                return self.queue.pop(0)

            if (
                self.autoplay
                and self._failures < MAX_CONSECUTIVE_FAILURES
                and not self._stop_requested
                and humans_in(self.channel) > 0
            ):
                await self._fill_autoplay()
                if self.queue:
                    continue

            # 여기부터 wait 까지는 await 가 없어야 추가 알림을 놓치지 않는다.
            self._stop_requested = False
            self._wake.clear()
            if self.current is not None:
                self.current = None
                self.current_plan = None
                self.current_info = None
                self._notify()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.bot.config.idle_timeout)
            except asyncio.TimeoutError:
                if not self.queue:
                    return None

    async def _fill_autoplay(self) -> None:
        seed = self._last_played
        if seed is None or not seed.video_id:
            return
        candidates = await asyncio.to_thread(self.bot.ytmusic.radio, seed.video_id)
        for candidate in candidates:
            if candidate.video_id and candidate.video_id not in self._recent_ids:
                candidate.requester_name = "자동 재생"
                self.queue.append(candidate)
                self._notify()
                return

    async def _replace_unavailable(self, track: Track) -> StreamInfo:
        """Already inside the per-track lock. Try one other ID without enqueuing a second item."""
        def canceled():
            return self._closed or (self.current is track and self._skip_requested)

        if canceled():
            raise SourceError("곡을 건너뛰었습니다.")
        from .sources import playlist_match  # part of the installed Chrome runtime
        candidate = playlist_match.confirmed(track)
        if candidate is None:
            candidate = await self._request(track, "search", self.bot.youtube.search_alternative, track)
        if candidate is None:
            log.info("플리 대체 result=no_match")
            raise SourceError("원본을 재생할 수 없고 가수·제목·길이가 일치하는 음원을 찾지 못했습니다.")
        if canceled():
            raise SourceError("곡을 건너뛰었습니다.")
        info = await self._request(track, "replacement", self.bot.youtube.fetch_alternative, candidate.video_id)
        if canceled() or not playlist_match.accepts(track, candidate, info):
            log.info("플리 대체 result=not_verified")
            raise SourceError("대체 음원이 원곡과 일치하는지 확인할 수 없습니다.")
        # Only change the in-memory entry after both catalogue and actual media checks.
        # The original YouTube playlist and the saved playlist in SQLite stay intact.
        track.extra["replaced_from"] = track.video_id
        track.video_id = info.video_id
        track.duration = info.duration
        track.thumbnail = info.thumbnail
        log.info("플리 대체 result=ok method=%s format=%s", candidate.method, info.format_id)
        return info

    async def _request(self, track, stage, func, *args):
        before = getattr(self.bot.youtube, "hq_hold", None)
        try:
            return await asyncio.to_thread(func, *args)
        except SessionUnavailableError as exc:
            hold = getattr(self.bot.youtube, "hq_hold", None)
            if isinstance(hold, tuple) and len(hold) == 3 and hold[0] == "network" and hold != before:
                track.extra["network_origin"] = (hold[1], stage)
                track.extra["network_why"] = request_failure(exc, stage)
            raise

    def _network_hold(self, track, count, remaining, *, prefetch=False):
        hold = getattr(self.bot.youtube, "hq_hold", None)
        if not self.link.enabled or not isinstance(hold, tuple) or len(hold) != 3 or hold[0] != "network":
            return 0.0
        _, stamp, gate = hold
        now = time.monotonic()
        origin = track.extra.get("network_origin")
        stage = origin[1] if origin and origin[0] == stamp else "gate"
        # The desktop owns its minimum wait. A longer bot backoff is per track,
        # never a way to bypass that shared wait or extend the session deadline.
        delay = max(0, gate - now)
        if count > 1:
            delay = max(delay, (90, 180, 300)[min(count - 2, 2)])
        delay = min(delay, max(0, remaining))
        if track.extra.get("network_seen") != stamp:
            track.extra["network_seen"] = stamp
            why = track.extra.get("network_why", "network") if stage != "gate" else "network"
            phase = "prefetch" if prefetch else "network" if count <= 1 else "retry"
            report(self, phase, stage, why,
                   attempt=count, wait_s=math.ceil(delay))
            monitor = getattr(self.bot, "hq_incidents", None)
            if monitor:
                monitor.check(self)
        return now + delay

    async def _resolve(self, track: Track) -> StreamInfo:
        """곡의 음원을 준비한다(유튜브에서 찾기 → 내려받기). 미리 받기와 재생이 겹쳐도 한 번만 받는다."""
        lock = track.extra.setdefault("lock", asyncio.Lock())
        async with lock:
            if not track.video_id and not track.page_url:
                # 스포티파이 곡: 유튜브 뮤직에서 같은 곡을 찾는다.
                match = await asyncio.to_thread(
                    self.bot.ytmusic.find_match, track.title, track.artist, track.duration
                )
                if match is None:
                    match = await asyncio.to_thread(self.bot.youtube.search_first, track.search_query)
                if match is None or not match.video_id:
                    raise SourceError(f"유튜브에서 '{track.display}' 을(를) 찾지 못했습니다.")
                track.video_id = match.video_id
                track.thumbnail = track.thumbnail or match.thumbnail
                track.duration = track.duration or match.duration

            info: StreamInfo | None = None
            cached = track.extra.get("stream")
            if cached and time.monotonic() - cached[1] < STREAM_CACHE_SECONDS:
                info = cached[0]
                if info.local and not os.path.isfile(info.url):
                    info = None  # 보관함에서 정리된 파일
            if info is None:
                avoid = tuple(track.extra.get("avoid_routes", ()))
                # A failed prefetch may be followed immediately by the real play.
                # Reuse a definitive miss briefly, never a login or network hold.
                failed = track.extra.get("playlist_miss")
                if failed and time.monotonic() < failed[0]:
                    raise SourceError(failed[1])
                track.extra.pop("playlist_miss", None)
                try:
                    info = await self._request(track, "audio", self.bot.youtube.fetch, track.playback_url, avoid)
                except SessionUnavailableError:
                    raise
                except SourceError as miss:
                    if not getattr(self.bot.config, "youtube_chrome_audio", False):
                        raise
                    from .sources import playlist_match
                    if not isinstance(miss, playlist_match.CatalogMiss) or not playlist_match.eligible(track):
                        raise
                    try:
                        info = await self._replace_unavailable(track)
                    except SessionUnavailableError:
                        raise
                    except SourceError as exc:
                        track.extra["playlist_miss"] = (time.monotonic() + 300, str(exc))
                        raise
                track.extra["stream"] = (info, time.monotonic())

            if info.title and (not track.title or track.title == track.video_id):
                track.title = info.title
                track.artist = track.artist or info.uploader
            track.duration = track.duration or info.duration
            track.thumbnail = track.thumbnail or info.thumbnail
            return info

    async def _prepare(self, track: Track) -> tuple[StreamInfo, PlaybackPlan]:
        if self.voice is None or not self.voice.is_connected():
            raise SourceError("음성 채널에 연결되어 있지 않습니다.")
        info = await self._resolve(track)
        plan = plan_playback(
            info,
            channel_bitrate_bps=self.voice.channel.bitrate,  # type: ignore[union-attr]
            max_kbps=self.bot.config.max_bitrate_kbps,
        )
        return info, plan

    @staticmethod
    def _make_source(info: StreamInfo, plan: PlaybackPlan, start: float = 0.0) -> discord.AudioSource:
        # 스트리밍하는 경우 주소가 추출한 경로의 IP에 묶여 있으므로 같은 경로(프록시)로 받는다.
        return discord.FFmpegOpusAudio(info.url, **ffmpeg_kwargs(info, plan, info.proxy, start))

    def _start_prefetch(self) -> None:
        """다음 곡을 미리 받아 두어 곡 사이의 기다림을 줄인다."""
        if self._prefetch_task and not self._prefetch_task.done():
            return
        if not self.queue:
            return
        track = self.queue[0]
        if track.extra.get("stream"):
            return
        self._prefetch_task = asyncio.create_task(self._prefetch(track))

    async def _prefetch(self, track: Track) -> None:
        try:
            await self._resolve(track)
        except asyncio.CancelledError:
            raise
        except SessionUnavailableError:
            if (self.bot.config.youtube_recovery_seconds and not self._closed and self.is_playing
                    and self.queue and self.queue[0] is track and self._prefetch_notice is not track):
                self._prefetch_notice = track
                delay = self._network_hold(track, 1, self.bot.config.youtube_recovery_seconds, prefetch=True)
                issue = "네트워크 응답 실패" if delay else "인증 또는 요청 제한"
                log.warning("[%s] 다음 곡 준비 대기 · %s", self.guild.name, issue)
                self.bot.dispatch("hq_track_error", self, track,
                                  f"다음 곡 준비 중 {issue} 문제가 감지됐습니다. "
                                  "현재 곡은 계속 재생합니다.")
        except Exception as exc:  # 재생 차례가 오면 다시 시도하고 그때 알린다
            log.debug("[%s] 미리 받기 실패: %s — %s", self.guild.name, track.display, exc)

    def _save_auth_wait(self) -> None:
        if not (self._auth_wait or self._voice_wait) or self._closed:
            return
        tracks = ([self.current] if self.current and not self._skip_requested else []) + list(self.queue)
        if not tracks:
            return
        try:
            saved = self.bot.store.save_interrupted(self.guild.id, tracks)
            if self.link.enabled and self._last_snapshot != (saved, len(tracks)):
                report(self, "saved" if saved == len(tracks) else "partial", "queue", saved=saved)
                self._last_snapshot = (saved, len(tracks))
            if saved != len(tracks):
                log.warning("[%s] 인증 복구 목록에서 지원하지 않는 항목 %d개 제외", self.guild.name, len(tracks) - saved)
        except (sqlite3.Error, TypeError, ValueError):
            report(self, "save_error", "queue")
            log.warning("[%s] 인증 복구 목록 저장 실패. 메모리에서 계속 대기합니다.", self.guild.name)

    def _voice_restored(self):
        if self._auth_wait:
            self._voice_wait = False
        else:
            self._finish_auth_wait()

    def _finish_auth_wait(self) -> None:
        if self._auth_wait or self._voice_wait:
            self._voice_wait = False
            self._last_snapshot = None
            self._auth_wait = False
            try:
                self.bot.store.save_interrupted(self.guild.id, [])
            except sqlite3.Error:
                log.warning("[%s] 인증 복구 목록 정리 실패", self.guild.name)

    async def _wait_for_session(self, not_before=0.0) -> None:
        """재생을 건너뛰거나 로컬 쿠키가 교체될 때까지 네트워크 요청 없이 기다린다."""
        while not self._skip_requested and not self._closed:
            self._wake.clear()
            try:
                interval = 1.0 if self._auth_wait else SESSION_POLL_SECONDS
                await asyncio.wait_for(self._wake.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self._skip_requested or self._closed or not await self.link.ready():
                return
            if time.monotonic() >= not_before and await asyncio.to_thread(self.bot.youtube.session_ready):
                return

    async def _play(self, track: Track) -> None:
        self.current = track
        self.current_plan = None
        self.current_info = None
        self._skip_requested = False
        self._stop_requested = False
        self._going_back = False
        self._seek_to = None
        self._notify()

        deadline = None
        failures = 0
        while not self._skip_requested and not self._closed:
            try:
                if not await self.link.ready() or self._skip_requested:
                    return
                info, plan = await self._prepare(track)
                break
            except SessionUnavailableError as exc:
                if self._skip_requested or self._closed:
                    return
                if deadline is None:
                    recovery = self.bot.config.youtube_recovery_seconds
                    timeout = recovery or self.bot.config.idle_timeout
                    if recovery:
                        self._auth_wait = True
                        self._save_auth_wait()
                    deadline = asyncio.get_running_loop().time() + timeout
                    hold = getattr(self.bot.youtube, "hq_hold", None)
                    network = isinstance(hold, tuple) and hold and hold[0] == "network"
                    message = "네트워크 응답을 받지 못해 같은 곡을 다시 시도합니다." if network else str(exc)
                    log.warning("[%s] 음원 복구 대기 · %s", self.guild.name, message)
                    message += f"\n최대 {timeout}초 동안 현재 곡과 대기열을 유지합니다."
                    if self.link.enabled:
                        message += "\n음성 연결도 끊기면 최대 120초 동안 연결 복구를 시도합니다."
                    if recovery:
                        message += "\n퇴장 후에는 서버 관리자가 /대기열복구 로 저장된 곡을 확인할 수 있습니다."
                    self.bot.dispatch("hq_track_error", self, track, message)
                hold = getattr(self.bot.youtube, "hq_hold", None)
                failures = failures + 1 if isinstance(hold, tuple) and hold and hold[0] == "network" else 0
                not_before = self._network_hold(track, failures, deadline - asyncio.get_running_loop().time())
                try:
                    async with asyncio.timeout_at(deadline):
                        await self._wait_for_session(not_before)
                except asyncio.TimeoutError:
                    raise exc from None  # 일반 곡 실패와 구분하여 재생 루프를 끝낸다
            except SourceError as exc:
                if self.link.pending and not await self.link.ready():
                    return
                self._finish_auth_wait()
                await self._on_failure(track, str(exc))
                return
            except Exception as exc:
                self._finish_auth_wait()
                log.exception("[%s] 곡 준비 중 오류: %s", self.guild.name, track.display)
                await self._on_failure(track, f"곡을 준비하는 중 오류가 발생했습니다: {exc}")
                return
        else:
            return

        if not await self.link.ready() or self._skip_requested or self.voice is None or not self.voice.is_connected():
            return

        self.current_info = info
        self._prefetch_notice = None
        self.current_plan = plan
        loop = asyncio.get_running_loop()

        def complete(serial, error):
            if self._attempt_serial == serial and not self._closed:
                self._after_error = error
                self._finished.set()

        start_at = 0.0
        announced = False
        resume_paused = False
        while True:
            self._finished.clear()
            self._after_error = None
            self._position_base = start_at
            self._position_accum = 0.0
            self._position_resumed = time.monotonic()
            started = time.monotonic()
            try:
                source = self._make_source(info, plan, start_at)
                self._attempt_serial += 1
                serial = self._attempt_serial
                self.voice.play(source, after=lambda error, s=serial: loop.call_soon_threadsafe(complete, s, error))
                if resume_paused:
                    self.pause()
                if self._voice_wait and not self._auth_wait:
                    self._voice_restored()
                    report(self, "continued", why="paused" if resume_paused else "restored", position=int(start_at))
                resume_paused = False
                if self._auth_wait:
                    if failures and self.link.enabled:
                        report(self, "resumed", "audio", "restored", attempt=failures)
                    self._finish_auth_wait()
                    log.info("[%s] 음원 복구 대기 종료 후 재생 시작", self.guild.name)
            except Exception as exc:  # ffmpeg 를 못 찾았거나 연결이 끊긴 경우
                if self._voice_wait and self.link.enabled:
                    report(self, "failed", "queue", "error")
                    self.bot.players.schedule_destroy(self.guild.id, reason="error")
                    return
                self._finish_auth_wait()
                await self._on_failure(track, f"재생을 시작하지 못했습니다: {exc}")
                return

            if not announced:
                announced = True
                log.info(
                    "[%s] 재생: %s | %s (채널 %dkbps, 포맷 %s, 경로 %s%s)",
                    self.guild.name, track.display, plan.describe(), plan.channel_kbps, info.format_id,
                    info.route, ", 우회 소스" if info.degraded else "",
                )
                self.bot.dispatch("hq_track_start", self, track, plan)
                self._start_prefetch()
            self._notify()

            await self._finished.wait()
            if not self._skip_requested and not self._closed and not await self.link.ready():
                return
            if self.link.restart:
                restart, pos, paused = self.link.restart
                self.link.restart = None
                if restart is track and not self._skip_requested and not self._closed:
                    start_at = 0 if info.is_live else max(0, min(pos, track.duration - 1 if track.duration else pos))
                    resume_paused = paused
                    continue
            elapsed = time.monotonic() - started

            # 구간 이동: 같은 곡을 새 위치에서 다시 시작한다.
            if self._seek_to is not None and not (self._skip_requested or self._stop_requested):
                start_at, self._seek_to = self._seek_to, None
                continue
            break

        if track.video_id:
            self._recent_ids.append(track.video_id)
        self._last_played = track

        interrupted = self._skip_requested or self._stop_requested
        # 원래 몇 초짜리인 짧은 곡은 금방 끝나는 것이 정상이다. 구간 이동으로 끝부분에서 시작한 경우도 같다.
        expected_longer = start_at == 0 and (track.duration is None or track.duration > QUICK_FAIL_SECONDS * 2)
        failed_early = elapsed < QUICK_FAIL_SECONDS and expected_longer
        if not interrupted and (self._after_error or failed_early):
            track.extra.pop("stream", None)  # 만료된 주소일 수 있으니 다음엔 새로 받는다
            if info.local:
                self.bot.youtube.cache.discard(info.video_id)  # 깨진 파일일 수 있다
            routes = self.bot.youtube.routes
            can_reroute = info.route in routes.names and len(routes) > 1
            if info.local and not track.extra.get("retried"):
                track.extra["retried"] = True
                log.warning("[%s] 보관된 파일을 재생하지 못해 다시 받습니다: %s", self.guild.name, track.display)
                self.queue.insert(0, track)
                return
            if not info.local and can_reroute and not track.extra.get("retried"):
                # 추출은 됐는데 스트림이 막힌 경우: 이 경로를 쉬게 하고 다른 경로로 한 번 더 시도한다.
                routes.mark_blocked(info.route, "스트림이 바로 끊김")
                track.extra["retried"] = True
                track.extra["avoid_routes"] = {info.route}
                log.warning("[%s] '%s' 경로에서 스트림이 끊겨 다른 경로로 다시 시도합니다", self.guild.name, info.route)
                self.queue.insert(0, track)
                return
            detail = str(self._after_error) if self._after_error else "스트림이 바로 끊겼습니다"
            await self._on_failure(track, f"재생 중 문제가 발생했습니다: {detail}")
            return

        self._failures = 0
        track.extra.pop("retried", None)
        track.extra.pop("avoid_routes", None)
        if self._going_back:
            # 이전 곡으로 돌아가는 중: 지금 곡은 이미 대기열 맨 앞에 되돌려 놓았다.
            self._going_back = False
            return
        self.history.append(track)
        del self.history[:-HISTORY_LIMIT]
        self._remember(track)
        if self._stop_requested:
            return
        if self.loop_mode is LoopMode.ONE and not self._skip_requested:
            self.history.pop()  # 같은 곡을 반복할 때는 '이전 곡'으로 쌓지 않는다
            self.queue.insert(0, track)
        elif self.loop_mode is LoopMode.ALL:
            self.queue.append(track)

    def _remember(self, track: Track) -> None:
        key = track_key(track)
        if len(self.session) < SESSION_LIMIT and all(track_key(t) != key for t in self.session):
            self.session.append(track)

    def played_tracks(self) -> list[Track]:
        """이번에 들은 곡. 듣다가 나간 곡도 포함한다."""
        tracks = list(self.session)
        if self.current is not None and all(track_key(t) != track_key(self.current) for t in tracks):
            tracks.append(self.current)
        return tracks

    async def _on_failure(self, track: Track, message: str) -> None:
        self._failures += 1
        track.extra.pop("retried", None)
        track.extra.pop("avoid_routes", None)
        log.warning("[%s] 재생 실패 (%d회 연속): %s — %s", self.guild.name, self._failures, track.display, message)
        slow = self._failures >= MAX_CONSECUTIVE_FAILURES and bool(self.queue)
        if slow:
            message += f"\n대기열 {len(self.queue)}곡을 유지하고 {FAILURE_BACKOFF_SECONDS:g}초 뒤 다음 곡을 시도합니다."
        elif self._failures >= MAX_CONSECUTIVE_FAILURES and self.autoplay:
            message += "\n자동 재생을 잠시 멈췄습니다. 곡을 직접 추가하면 다시 시도합니다."
        if self._failures <= MAX_CONSECUTIVE_FAILURES or not self.queue or self._failures % 10 == 0:
            self.bot.dispatch("hq_track_error", self, track, message)
        self._notify()
        if not self._skip_requested and not self._closed:
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=FAILURE_BACKOFF_SECONDS if slow else 1.0)
            except asyncio.TimeoutError:
                pass

    def _notify(self) -> None:
        self._save_auth_wait()
        self.bot.dispatch("hq_player_update", self)


class PlayerManager:
    def __init__(self, bot: "HQBot") -> None:
        self.bot = bot
        self._players: dict[int, GuildPlayer] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._background: set[asyncio.Task] = set()
        self._last_session: dict[int, list[Track]] = {}  # 음성 채널에서 나간 뒤에도 저장할 수 있게 남겨 둔다

    def get(self, guild_id: int) -> GuildPlayer | None:
        return self._players.get(guild_id)

    def played_tracks(self, guild_id: int) -> list[Track]:
        """이 서버에서 가장 최근에 들은 곡들(지금 연결 중이면 이번 연결, 아니면 지난 연결)."""
        player = self._players.get(guild_id)
        if player is not None and player.played_tracks():
            return player.played_tracks()
        return list(self._last_session.get(guild_id, []))

    def lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    async def ensure(
        self,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
        text_channel_id: int | None,
    ) -> GuildPlayer:
        """플레이어를 만들고 음성 채널에 연결한다. 이미 있으면 그대로 돌려준다."""
        async with self.lock(guild.id):
            player = self._players.get(guild.id)
            if player and player.link.enabled and (player.link.pending or
                    (player.voice and not player.voice.is_connected() and (player.current or player.queue))):
                if player.channel != voice_channel:
                    raise SourceError("원래 채널에서 연결을 복구하고 있어요.")
                if not player.link.pending:
                    player.link.loss()
                return player
            if player and player.voice and player.voice.is_connected():
                if text_channel_id:
                    player.text_channel_id = text_channel_id
                return player
            if player:
                await player.close()
                self._players.pop(guild.id, None)

            stale = guild.voice_client
            if stale is not None:
                await stale.disconnect(force=True)

            await self._maybe_raise_bitrate(guild, voice_channel)
            try:
                options = {}
                if getattr(self.bot.config, "youtube_chrome_audio", False) and self.bot.config.youtube_recovery_seconds:
                    options["cls"] = ObservedVoice
                voice = await voice_channel.connect(
                    timeout=VOICE_CONNECT_TIMEOUT, reconnect=True, self_deaf=True, **options
                )
            except asyncio.TimeoutError as exc:
                raise SourceError("음성 채널 연결 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.") from exc
            except discord.ClientException as exc:
                raise SourceError(f"음성 채널에 연결하지 못했습니다: {exc}") from exc

            if isinstance(voice_channel, discord.StageChannel):
                try:
                    await guild.me.edit(suppress=False)
                except discord.HTTPException:
                    log.info("[%s] 스테이지에서 발언 권한을 얻지 못했습니다", guild.name)

            player = GuildPlayer(self.bot, guild)
            player.voice = voice
            player.text_channel_id = text_channel_id
            self._players[guild.id] = player
            player.start()
            return player

    async def _maybe_raise_bitrate(
        self, guild: discord.Guild, channel: discord.VoiceChannel | discord.StageChannel
    ) -> None:
        if not self.bot.config.auto_raise_channel_bitrate:
            return
        limit = int(guild.bitrate_limit)
        if channel.bitrate >= limit or not channel.permissions_for(guild.me).manage_channels:
            return
        try:
            await channel.edit(bitrate=limit, reason="HQ 뮤직봇: 채널 비트레이트를 서버 최대치로 설정")
            log.info("[%s] #%s 비트레이트를 %dkbps 로 올렸습니다", guild.name, channel.name, limit // 1000)
        except discord.HTTPException:
            log.warning("[%s] 채널 비트레이트를 올리지 못했습니다", guild.name, exc_info=True)

    async def destroy(self, guild_id: int, *, reason: str = "manual") -> None:
        player = self._players.pop(guild_id, None)
        if player is None:
            return
        if player.link.enabled:
            cause = "hold_end" if reason == "idle" and player._auth_wait else reason
            if cause != "idle" or player.link.pending:
                report(player, "closed", "control", cause)
        if reason == "manual":
            player._finish_auth_wait()
        played = player.played_tracks()
        if played:
            self._last_session[guild_id] = played
        await player.close()
        self.bot.dispatch("hq_player_closed", player, reason)

    def schedule_destroy(self, guild_id: int, *, reason: str) -> None:
        """플레이어 자신의 루프 안에서 정리를 요청할 때 쓴다(자기 자신을 기다리지 않도록 따로 실행)."""
        task = asyncio.create_task(self.destroy(guild_id, reason=reason))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def close_all(self) -> None:
        for guild_id in list(self._players):
            await self.destroy(guild_id, reason="shutdown")
