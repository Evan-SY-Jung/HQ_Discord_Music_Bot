import shlex

from hqbot.models import StreamInfo
from hqbot.quality import effective_ceiling, ffmpeg_kwargs, plan_playback


def stream(**overrides) -> StreamInfo:
    base = dict(url="https://example.com/a.webm", acodec="opus", abr=141.0, asr=48000, extractor="Youtube")
    base.update(overrides)
    return StreamInfo(**base)


def test_opus_source_is_passed_through_on_384_channel():
    plan = plan_playback(stream(), channel_bitrate_bps=384_000, max_kbps=384)
    assert plan.is_passthrough
    assert plan.source_kbps == 141
    assert plan.channel_kbps == 384


def test_aac_source_is_encoded_at_channel_ceiling():
    plan = plan_playback(stream(acodec="aac", abr=256.0, asr=44100), channel_bitrate_bps=384_000, max_kbps=384)
    assert plan.mode == "encode"
    assert plan.bitrate_kbps == 384


def test_encode_never_exceeds_channel_bitrate():
    plan = plan_playback(stream(acodec="aac", abr=256.0), channel_bitrate_bps=96_000, max_kbps=384)
    assert plan.mode == "encode"
    assert plan.bitrate_kbps == 96


def test_config_ceiling_caps_a_higher_channel():
    plan = plan_playback(stream(acodec="aac", abr=256.0), channel_bitrate_bps=384_000, max_kbps=256)
    assert plan.bitrate_kbps == 256


def test_opus_above_channel_bitrate_is_reencoded_to_fit():
    plan = plan_playback(stream(abr=160.0), channel_bitrate_bps=64_000, max_kbps=384)
    assert plan.mode == "encode"
    assert plan.bitrate_kbps == 64


def test_opus_slightly_above_channel_is_still_passed_through():
    # VBR 평균값이 채널 값을 조금 넘는 정도는 허용한다.
    plan = plan_playback(stream(abr=135.0), channel_bitrate_bps=128_000, max_kbps=384)
    assert plan.is_passthrough


def test_unknown_bitrate_opus_is_passed_through():
    assert plan_playback(stream(abr=None), channel_bitrate_bps=384_000, max_kbps=384).is_passthrough


def test_non_youtube_and_live_and_odd_samplerate_are_encoded():
    assert plan_playback(stream(extractor="Soundcloud"), channel_bitrate_bps=384_000, max_kbps=384).mode == "encode"
    assert plan_playback(stream(is_live=True), channel_bitrate_bps=384_000, max_kbps=384).mode == "encode"
    assert plan_playback(stream(asr=44100), channel_bitrate_bps=384_000, max_kbps=384).mode == "encode"


def test_effective_ceiling_bounds():
    assert effective_ceiling(384_000, 384) == 384
    assert effective_ceiling(64_000, 384) == 64
    assert effective_ceiling(0, 384) == 8


def test_ffmpeg_kwargs_passthrough_uses_copy_and_no_encoder_options():
    info = stream(http_headers={"User-Agent": "UA/1.0", "Accept": "*/*"})
    plan = plan_playback(info, channel_bitrate_bps=384_000, max_kbps=384)
    kwargs = ffmpeg_kwargs(info, plan)
    assert kwargs["codec"] == "copy"
    assert "-application" not in kwargs["options"]
    before = shlex.split(kwargs["before_options"])
    assert before[before.index("-user_agent") + 1] == "UA/1.0"
    assert before[before.index("-headers") + 1] == "Accept: */*\r\n"
    assert "-reconnect" in before


def test_ffmpeg_kwargs_encode_requests_libopus_at_target_bitrate():
    info = stream(acodec="aac", abr=256.0)
    plan = plan_playback(info, channel_bitrate_bps=384_000, max_kbps=384)
    kwargs = ffmpeg_kwargs(info, plan)
    # discord.py 는 codec 이 opus/libopus/copy 가 아닐 때만 libopus 로 인코딩한다.
    assert kwargs["codec"] is None
    assert kwargs["bitrate"] == 384
    options = shlex.split(kwargs["options"])
    assert options[options.index("-packet_loss") + 1] == "0"
    assert options[options.index("-fec") + 1] == "false"
    assert options[options.index("-vbr") + 1] == "constrained"


def test_local_file_gets_no_network_options():
    info = stream(url="/tmp/a.webm")
    plan = plan_playback(info, channel_bitrate_bps=384_000, max_kbps=384)
    assert "-reconnect" not in ffmpeg_kwargs(info, plan)["before_options"]


def test_proxy_is_passed_to_ffmpeg_for_network_streams_only():
    info = stream()
    plan = plan_playback(info, channel_bitrate_bps=384_000, max_kbps=384)
    before = shlex.split(ffmpeg_kwargs(info, plan, "http://user:pw@10.0.0.1:8080")["before_options"])
    assert before[before.index("-http_proxy") + 1] == "http://user:pw@10.0.0.1:8080"
    local = stream(url="/tmp/a.webm")
    assert "-http_proxy" not in ffmpeg_kwargs(local, plan, "http://10.0.0.1:8080")["before_options"]
