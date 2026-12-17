"""실제 ffmpeg 를 돌려서 봇이 디스코드로 보낼 Opus 패킷을 검사한다."""

import json
import shutil
import subprocess
from pathlib import Path

import discord
import pytest

from hqbot.models import StreamInfo
from hqbot.quality import ffmpeg_kwargs, plan_playback

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg 가 필요합니다"
)

DURATION = 10
# 순음은 너무 쉽게 압축되어 비트레이트 검증에 쓸 수 없으므로 잡음을 섞는다.
LAVFI = [
    "-f", "lavfi", "-i", f"anoisesrc=d={DURATION}:c=pink:r=48000:a=0.4",
    "-f", "lavfi", "-i", f"sine=f=440:d={DURATION}:r=48000",
    "-filter_complex", "amix=inputs=2,aformat=channel_layouts=stereo",
]
_FRAME_MS = {  # Opus TOC config → 프레임 길이(ms)
    **{c: (10, 20, 40, 60)[c % 4] for c in range(0, 12)},
    **{c: (10, 20)[c % 2] for c in range(12, 16)},
    **{c: (2.5, 5, 10, 20)[c % 4] for c in range(16, 32)},
}


def run(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def source_packet_sizes(path: Path) -> list[int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=size", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return [int(p["size"]) for p in json.loads(out)["packets"]]


def read_packets(info: StreamInfo, channel_bps: int) -> tuple[list[bytes], str]:
    plan = plan_playback(info, channel_bitrate_bps=channel_bps, max_kbps=384)
    source = discord.FFmpegOpusAudio(info.url, **ffmpeg_kwargs(info, plan))
    packets = []
    try:
        while True:
            data = source.read()
            if not data:
                break
            packets.append(data)
    finally:
        source.cleanup()
    # 앞의 OpusHead / OpusTags 는 소리가 아닌 머리말 패킷이다.
    audio = [p for p in packets if not p.startswith((b"OpusHead", b"OpusTags"))]
    return audio, plan.mode


def packet_ms(packet: bytes) -> float:
    toc = packet[0]
    frames = {0: 1, 1: 2, 2: 2}.get(toc & 0x3) or (packet[1] & 0x3F)
    return _FRAME_MS[toc >> 3] * frames


def kbps(packets: list[bytes]) -> float:
    return sum(len(p) for p in packets) * 8 / DURATION / 1000


@pytest.fixture(scope="module")
def opus_source(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("audio") / "youtube_like.webm"
    run(*LAVFI, "-c:a", "libopus", "-b:a", "140k", "-vbr", "off", "-frame_duration", "20", str(path))
    return path


@pytest.fixture(scope="module")
def aac_source(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("audio") / "aac_256.m4a"
    run(*LAVFI, "-ar", "44100", "-c:a", "aac", "-b:a", "256k", str(path))
    return path


def test_opus_passthrough_sends_the_original_packets_untouched(opus_source: Path):
    info = StreamInfo(url=str(opus_source), acodec="opus", abr=140.0, asr=48000, extractor="Youtube")
    packets, mode = read_packets(info, channel_bps=384_000)
    assert mode == "passthrough"
    # 원본 파일의 패킷과 크기가 하나하나 같으면 재인코딩되지 않은 것이다.
    assert [len(p) for p in packets] == source_packet_sizes(opus_source)
    assert all(packet_ms(p) == 20 for p in packets)
    assert 130 <= kbps(packets) <= 150, kbps(packets)


def test_aac_is_encoded_once_at_384kbps_in_20ms_frames(aac_source: Path):
    info = StreamInfo(url=str(aac_source), acodec="aac", abr=256.0, asr=44100, extractor="Youtube")
    packets, mode = read_packets(info, channel_bps=384_000)
    assert mode == "encode"
    assert all(packet_ms(p) == 20 for p in packets)
    assert abs(len(packets) - DURATION * 50) <= 5
    assert 370 <= kbps(packets) <= 392, kbps(packets)


def test_opus_is_reencoded_down_when_channel_is_lower(opus_source: Path):
    info = StreamInfo(url=str(opus_source), acodec="opus", abr=140.0, asr=48000, extractor="Youtube")
    packets, mode = read_packets(info, channel_bps=64_000)
    assert mode == "encode"
    assert 58 <= kbps(packets) <= 67, kbps(packets)
