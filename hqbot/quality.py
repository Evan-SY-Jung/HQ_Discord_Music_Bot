"""음질 결정 로직.

핵심 원칙:

1. 원본이 이미 Opus(48kHz)이고 채널 비트레이트 안에 들어오면 **재인코딩 없이 그대로 전달**한다.
   손실 압축을 한 번 더 거치지 않으므로 이것이 가장 좋은 음질이다.
2. 그 외(AAC 등, 또는 원본이 채널 비트레이트보다 높을 때)에는 채널이 허용하는 최대치
   (설정 상한 384kbps)로 **한 번만** Opus 인코딩한다.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Literal

from .models import StreamInfo

# VBR 원본의 평균 비트레이트가 채널 값을 살짝 넘는 정도는 허용한다.
PASSTHROUGH_TOLERANCE = 1.10
# 디스코드가 요구하는 Opus 규격.
OPUS_SAMPLE_RATE = 48000
MIN_KBPS = 8


@dataclass(frozen=True)
class PlaybackPlan:
    mode: Literal["passthrough", "encode"]
    bitrate_kbps: int  # 인코딩 목표값, 무변환 전달일 때는 원본 비트레이트(모르면 0)
    channel_kbps: int
    source_codec: str | None
    source_kbps: int | None
    reason: str

    @property
    def is_passthrough(self) -> bool:
        return self.mode == "passthrough"

    def describe(self) -> str:
        """패널과 /음질 에 보여줄 한 줄 설명."""
        src = (self.source_codec or "알 수 없음").upper()
        src_rate = f" {self.source_kbps}kbps" if self.source_kbps else ""
        if self.is_passthrough:
            return f"원본 그대로 전달 · {src}{src_rate}"
        return f"Opus {self.bitrate_kbps}kbps 인코딩 · 원본 {src}{src_rate}"


def effective_ceiling(channel_bitrate_bps: int, max_kbps: int) -> int:
    """채널 비트레이트와 설정 상한 중 낮은 값(kbps)."""
    channel_kbps = max(MIN_KBPS, int(channel_bitrate_bps) // 1000)
    return max(MIN_KBPS, min(channel_kbps, max_kbps))


def plan_playback(
    info: StreamInfo,
    *,
    channel_bitrate_bps: int,
    max_kbps: int,
) -> PlaybackPlan:
    ceiling = effective_ceiling(channel_bitrate_bps, max_kbps)
    codec = (info.acodec or "").lower() or None
    source_kbps = int(round(info.abr)) if info.abr else None

    def encode(reason: str) -> PlaybackPlan:
        return PlaybackPlan("encode", ceiling, ceiling, codec, source_kbps, reason)

    if codec != "opus":
        return encode("원본이 Opus 가 아니어서 변환이 필요합니다")
    if not info.extractor.lower().startswith("youtube"):
        # 유튜브 Opus 는 20ms 프레임이라 그대로 보낼 수 있다. 다른 출처는 보장되지 않는다.
        return encode("유튜브 외 출처는 프레임 규격을 보장할 수 없어 변환합니다")
    if info.asr not in (None, OPUS_SAMPLE_RATE):
        return encode("샘플레이트가 48kHz 가 아니어서 변환이 필요합니다")
    if info.is_live:
        return encode("실시간 방송은 변환해서 보냅니다")
    if source_kbps is not None and source_kbps > ceiling * PASSTHROUGH_TOLERANCE:
        return encode("원본 비트레이트가 채널 비트레이트보다 높아 맞춰서 변환합니다")

    return PlaybackPlan(
        "passthrough",
        source_kbps or 0,
        ceiling,
        codec,
        source_kbps,
        "원본 Opus 를 재인코딩 없이 그대로 전달합니다",
    )


def _header_blob(headers: dict[str, str]) -> str:
    return "".join(f"{key}: {value}\r\n" for key, value in headers.items())


def ffmpeg_before_options(info: StreamInfo, proxy: str | None = None, start: float = 0.0) -> str:
    """``-i`` 앞에 들어가는 입력 옵션(재접속, 요청 헤더, 프록시, 시작 위치)."""
    args: list[str] = ["-nostdin"]
    if start > 0:
        args += ["-ss", f"{start:.3f}"]  # 구간 이동: 이 위치부터 읽는다
    if info.url.startswith(("http://", "https://")):
        if proxy:
            # 스트림 주소는 추출할 때 쓴 IP에서만 열리므로 같은 프록시로 받아야 한다.
            args += ["-http_proxy", proxy]
        args += [
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_on_network_error", "1",
            "-reconnect_delay_max", "5",
        ]
        headers = dict(info.http_headers)
        user_agent = headers.pop("User-Agent", None)
        if user_agent:
            args += ["-user_agent", user_agent]
        if headers:
            args += ["-headers", _header_blob(headers)]
    return shlex.join(args)


def ffmpeg_options(plan: PlaybackPlan) -> str:
    """``-i`` 뒤에 들어가는 출력 옵션.

    discord.py 는 항상 ``-fec true -packet_loss 15`` 를 붙이는데, 이 값은 음성 통화용이라
    음악에서는 비트 일부를 손실 대비에 쓰게 된다. 같은 옵션을 뒤에 다시 주면 뒤의 값이
    적용되므로 음악에 맞는 값으로 덮어쓴다.
    """
    args: list[str] = ["-vn"]
    if plan.is_passthrough:
        # 복사 모드에서는 discord.py 가 붙인 인코더 옵션이 쓰이지 않는다는 경고가 곡마다 찍힌다.
        args += ["-loglevel", "error"]
    else:
        args += [
            "-application", "audio",
            # constrained: 목표 비트레이트를 거의 그대로 채우면서 채널 한도를 넘지 않는다.
            # (일반 VBR 은 곡에 따라 목표보다 15~30% 낮게 나오거나 순간적으로 넘칠 수 있다.)
            "-vbr", "constrained",
            "-compression_level", "10",
            "-frame_duration", "20",
            "-fec", "false",
            "-packet_loss", "0",
        ]
    return shlex.join(args)


def ffmpeg_kwargs(
    info: StreamInfo, plan: PlaybackPlan, proxy: str | None = None, start: float = 0.0
) -> dict:
    """``discord.FFmpegOpusAudio`` 에 그대로 넘길 인자.

    주의: discord.py 의 ``codec`` 인자는 "입력의 코덱"을 뜻한다. ``opus``/``libopus``/``copy`` 를
    주면 모두 무변환(copy)으로 처리되고, 그 외 값(None 포함)일 때만 libopus 로 인코딩한다.
    """
    return {
        "codec": "copy" if plan.is_passthrough else None,
        "bitrate": plan.bitrate_kbps if not plan.is_passthrough else (plan.bitrate_kbps or 128),
        "before_options": ffmpeg_before_options(info, proxy, start),
        "options": ffmpeg_options(plan),
    }
