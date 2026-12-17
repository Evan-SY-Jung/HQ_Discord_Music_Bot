"""노래 채널 패널: 화면 구성, 버튼, 검색·대기열·플레이리스트 화면을 가짜 디스코드 객체로 확인한다."""

import asyncio
import datetime
from types import SimpleNamespace

import discord
import pytest

from hqbot import ui
from hqbot.cogs import panel as panel_module
from hqbot.cogs.panel import (
    Panel, PanelLayout, PlaylistSaveModal, PlaylistView, QueueView, SearchModal, SeekModal, TrackPicker,
)
from hqbot.models import LoopMode, Track
from hqbot.sources.resolver import Resolved
from hqbot.store import PlaylistError

from .test_flow import FakeVoiceChannel, wait_playing, world  # noqa: F401  (world 는 픽스처)


# ---------------------------------------------------------------- 가짜 객체


class FakeResponse:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def is_done(self):
        return bool(self.calls)

    async def send_message(self, **kwargs):
        self.calls.append(("send_message", kwargs))

    async def edit_message(self, **kwargs):
        self.calls.append(("edit_message", kwargs))

    async def send_modal(self, modal):
        self.calls.append(("send_modal", {"modal": modal}))

    async def defer(self, **kwargs):
        self.calls.append(("defer", kwargs))


def interaction_for(world, member=None):  # noqa: F811
    sent: list[dict] = []

    async def followup_send(**kwargs):
        sent.append(kwargs)

    return SimpleNamespace(
        guild=world.guild, guild_id=world.guild.id, user=member or world.member, channel_id=555,
        response=FakeResponse(), followup=SimpleNamespace(send=followup_send), sent=sent,
    )


def long_songs(*numbers: int) -> list[Track]:
    return [
        Track(title=f"곡{n}", artist="가수", duration=200, video_id=f"id{n:09d}", thumbnail=f"https://i.ytimg.com/{n}.jpg")
        for n in numbers
    ]


@pytest.fixture
def stage(world):  # noqa: F811
    """패널 Cog 가 붙어 있는 가짜 봇."""
    world.bot.get_cog = lambda name: world.music
    world.bot.guilds = [world.guild]
    world.member.guild_permissions = discord.Permissions.none()
    world.panel = Panel(world.bot)
    return world


async def start_playing(stage, *numbers: int):
    stage.bot.resolver.result = Resolved(long_songs(*numbers))
    await stage.music.request_play(stage.guild, stage.member, "노래", 555)
    player = stage.bot.players.get(stage.guild.id)
    await wait_playing(player)
    return player


def texts(layout: PanelLayout) -> str:
    return "\n".join(item.content for item in layout.walk_children() if isinstance(item, discord.ui.TextDisplay))


def buttons(view) -> dict[str, discord.ui.Button]:
    return {item.label: item for item in view.walk_children() if isinstance(item, discord.ui.Button)}


def last_layout(interaction) -> PanelLayout:
    kind, kwargs = interaction.response.calls[-1]
    assert kind == "edit_message"
    return kwargs["view"]


def error_text(interaction) -> str:
    kind, kwargs = interaction.response.calls[-1]
    assert kind == "send_message" and kwargs["ephemeral"] is True
    return kwargs["embed"].description


# ---------------------------------------------------------------- 진행 바


def test_progress_bar_fills_in_proportion_to_the_position():
    assert ui.progress_bar(0, 200) == "`0:00` " + "▱" * 20 + " `3:20`"
    assert ui.progress_bar(100, 200) == "`1:40` " + "▰" * 10 + "▱" * 10 + " `3:20`"
    assert ui.progress_bar(200, 200) == "`3:20` " + "▰" * 20 + " `3:20`"
    assert ui.progress_bar(999, 200).count("▰") == 20  # 넘쳐도 막대는 가득 찬 상태까지만
    assert ui.progress_bar(None, 200).startswith("`--:--`")  # 불러오는 중
    assert "▰" not in ui.progress_bar(75, None) and "1:15" in ui.progress_bar(75, None)  # 길이를 모르는 방송


def test_time_input_is_understood_in_common_forms():
    assert ui.parse_time("90") == 90
    assert ui.parse_time(" 1:30 ") == 90
    assert ui.parse_time("1:02:03") == 3723
    assert ui.parse_time("1：30") == 90  # 전각 콜론
    for bad in ("", "abc", "1:75", "-5", "1:2:3:4"):
        assert ui.parse_time(bad) is None


def test_album_art_is_requested_in_a_large_size():
    assert ui.large_thumbnail("https://lh3.googleusercontent.com/abc=w120-h120-l90-rj").endswith("=w544-h544-l90-rj")
    assert ui.large_thumbnail("https://i.ytimg.com/vi/x/hq720.jpg") == "https://i.ytimg.com/vi/x/hq720.jpg"
    assert ui.large_thumbnail(None) is None


# ---------------------------------------------------------------- 패널 구성


async def test_idle_panel_offers_search_playlists_and_recent(stage):
    layout = stage.panel.render(stage.guild.id)
    assert "이 채널에 입력하면 바로 재생" in texts(layout)
    assert set(buttons(layout)) == {"음악 검색하기", "플리 불러오기", "최근", "자동 재생: 끔"}
    assert layout.is_persistent()


async def test_playing_panel_shows_track_progress_and_controls(stage):
    player = await start_playing(stage, 1, 2, 3)
    layout = stage.panel.render(stage.guild.id)
    body = texts(layout)
    assert "### 음악 재생 중" in body and "[곡1](https://www.youtube.com/watch?v=id000000001)" in body
    assert "`0:00` ▱" in body and "`3:20`" in body
    assert "<@42>" in body and "<#10>" in body and "원본 그대로 전달" in body
    assert ":R> 끝" in body and "다음 곡: 가수 - 곡2 · 외 1곡" in body

    labels = buttons(layout)
    assert set(labels) == {
        "이전", "일시정지", "스킵", "반복: 끔", "정지",
        "대기열", "구간 이동", "셔플", "자동 재생: 끔", "음악 검색하기",
        "플리 저장", "플리 불러오기", "최근", "나가기",
    }
    assert labels["이전"].disabled  # 아직 들은 곡이 없다
    for unwanted in ("가사", "사용법", "인기차트", "빌보드", "매드무비"):
        assert not any(unwanted in label for label in labels)
    gallery = [item for item in layout.walk_children() if isinstance(item, discord.ui.MediaGallery)]
    assert gallery and gallery[0].items[0].media.url == "https://i.ytimg.com/1.jpg"
    assert layout.is_persistent() and layout.total_children_count <= 40
    await stage.bot.players.destroy(stage.guild.id)
    assert player.current is None


async def test_progress_bar_on_the_panel_follows_the_playback_position(stage):
    player = await start_playing(stage, 1)
    player._position_base = 100.0  # 1분 40초 지점을 재생 중인 것처럼
    assert "`1:40` " + "▰" * 10 + "▱" * 10 + " `3:20`" in texts(stage.panel.render(stage.guild.id))
    await stage.bot.players.destroy(stage.guild.id)


async def test_registered_layout_covers_every_panel_button(stage):
    """재시작 후에도 버튼이 동작하려면 등록용 화면에 모든 버튼이 들어 있어야 한다."""
    await start_playing(stage, 1, 2)
    registered = {b.custom_id for b in buttons(PanelLayout(stage.panel, everything=True)).values()}
    playing = {b.custom_id for b in buttons(stage.panel.render(stage.guild.id)).values()}
    await stage.bot.players.destroy(stage.guild.id)
    idle = {b.custom_id for b in buttons(stage.panel.render(stage.guild.id)).values()}
    assert playing | idle <= registered and len(registered) == 14
    assert not any(b.disabled for b in buttons(PanelLayout(stage.panel, everything=True)).values())


# ---------------------------------------------------------------- 패널 버튼


async def test_buttons_control_playback_and_update_the_panel_in_place(stage):
    player = await start_playing(stage, 1, 2, 3)

    click = interaction_for(stage)
    await stage.panel.on_panel_button("pause", click)
    assert player.is_paused
    layout = last_layout(click)
    assert "### 일시정지됨" in texts(layout) and "재개" in buttons(layout)

    click = interaction_for(stage)
    await stage.panel.on_panel_button("pause", click)
    assert not player.is_paused and "일시정지" in buttons(last_layout(click))

    click = interaction_for(stage)
    await stage.panel.on_panel_button("loop", click)
    expected = LoopMode.OFF.next()
    assert player.loop_mode is expected and f"반복: {expected.label}" in buttons(last_layout(click))

    player.set_loop(LoopMode.OFF)
    click = interaction_for(stage)
    await stage.panel.on_panel_button("skip", click)
    async with asyncio.timeout(3):
        while player.current is None or player.current.title != "곡2" or player.current_plan is None:
            await asyncio.sleep(0.01)
    assert [t.title for t in player.history] == ["곡1"]
    assert not buttons(stage.panel.render(stage.guild.id))["이전"].disabled

    click = interaction_for(stage)
    await stage.panel.on_panel_button("prev", click)
    async with asyncio.timeout(3):
        while player.current is None or player.current.title != "곡1":
            await asyncio.sleep(0.01)
    assert [t.title for t in player.queue] == ["곡2", "곡3"]

    click = interaction_for(stage)
    await stage.panel.on_panel_button("autoplay", click)
    assert player.autoplay and stage.bot.store.get_autoplay(stage.guild.id)
    assert "자동 재생: 켬" in buttons(last_layout(click))

    click = interaction_for(stage)
    await stage.panel.on_panel_button("stop", click)
    assert player.queue == []
    await stage.bot.players.destroy(stage.guild.id)


async def test_people_outside_the_voice_channel_cannot_control(stage):
    player = await start_playing(stage, 1, 2)
    outsider = SimpleNamespace(
        id=7, display_name="다른 사람", voice=SimpleNamespace(channel=FakeVoiceChannel(20)),
        guild_permissions=discord.Permissions.none(),
    )
    for key in ("pause", "skip", "stop", "shuffle", "loop", "prev", "leave", "seek", "plsave", "autoplay"):
        click = interaction_for(stage, outsider)
        await stage.panel.on_panel_button(key, click)
        assert "들어와 있어야" in error_text(click), key
    assert not player.is_paused and len(player.queue) == 1 and player.current.title == "곡1"
    assert stage.bot.players.get(stage.guild.id) is player
    await stage.bot.players.destroy(stage.guild.id)


async def test_buttons_explain_when_there_is_nothing_to_do(stage):
    click = interaction_for(stage)
    await stage.panel.on_panel_button("skip", click)
    assert "재생 중인 곡이 없습니다" in error_text(click)

    click = interaction_for(stage)
    await stage.panel.on_panel_button("recent", click)
    assert "아직 재생한 곡이 없어요" in error_text(click)

    await start_playing(stage, 1)
    click = interaction_for(stage)
    await stage.panel.on_panel_button("shuffle", click)
    assert "2곡 이상" in error_text(click)
    click = interaction_for(stage)
    await stage.panel.on_panel_button("prev", click)
    assert "이전에 재생한 곡이 없습니다" in error_text(click)
    await stage.bot.players.destroy(stage.guild.id)


async def test_autoplay_can_be_set_before_anything_plays(stage):
    click = interaction_for(stage)
    await stage.panel.on_panel_button("autoplay", click)
    assert stage.bot.store.get_autoplay(stage.guild.id) is True
    assert "자동 재생: 켬" in buttons(last_layout(click))


async def test_leave_button_disconnects(stage):
    await start_playing(stage, 1)
    click = interaction_for(stage)
    await stage.panel.on_panel_button("leave", click)
    assert stage.bot.players.get(stage.guild.id) is None
    assert click.response.calls[0][0] == "defer"


# ---------------------------------------------------------------- 검색


async def test_search_shows_results_and_the_chosen_song_is_queued(stage):
    found = long_songs(11, 12, 13)
    asked: list[tuple[str, int]] = []
    stage.bot.ytmusic.search_songs = lambda query, limit=5: asked.append((query, limit)) or found

    click = interaction_for(stage)
    await stage.panel.on_panel_button("search", click)
    modal = click.response.calls[0][1]["modal"]
    assert isinstance(modal, SearchModal)

    submit = interaction_for(stage)
    modal.query._value = "  아이유  "
    await modal.on_submit(submit)
    assert asked == [("아이유", 5)]
    picker = submit.sent[0]["view"]
    assert isinstance(picker, TrackPicker) and submit.sent[0]["ephemeral"] is True
    options = picker.children[0].options
    assert [o.label for o in options] == ["곡11", "곡12", "곡13"] and options[0].description == "가수 · 3:20"

    choose = interaction_for(stage)
    await picker.chosen(choose, "1")
    assert choose.sent[0]["embed"].title == "바로 재생"
    player = stage.bot.players.get(stage.guild.id)
    await wait_playing(player)
    assert player.current.title == "곡12" and player.current.requester_id == 42

    again = interaction_for(stage)
    await picker.chosen(again, "1")  # 같은 결과에서 한 번 더 골라도 따로 들어간다
    assert again.sent[0]["embed"].title == "대기열에 추가"
    assert player.queue[0].title == "곡12" and player.queue[0] is not player.current
    await stage.bot.players.destroy(stage.guild.id)


async def test_search_box_plays_links_directly_and_reports_problems(stage):
    stage.bot.ytmusic.search_songs = lambda query, limit=5: pytest.fail("링크는 검색하지 않는다")
    stage.bot.resolver.result = Resolved(long_songs(1, 2), title="내 플리")
    submit = interaction_for(stage)
    await stage.panel.handle_search(submit, "https://music.youtube.com/playlist?list=PLabc")
    assert stage.bot.resolver.queries == ["https://music.youtube.com/playlist?list=PLabc"]
    assert "view" not in submit.sent[0] and "2곡" in submit.sent[0]["embed"].description
    await stage.bot.players.destroy(stage.guild.id)

    nobody = SimpleNamespace(id=9, display_name="x", voice=None, guild_permissions=discord.Permissions.none())
    submit = interaction_for(stage, nobody)
    await stage.panel.handle_search(submit, "노래")
    assert "먼저 음성 채널에" in submit.sent[0]["embed"].description


async def test_search_without_results_falls_back_to_a_plain_request(stage):
    stage.bot.ytmusic.search_songs = lambda query, limit=5: []
    stage.bot.resolver.result = Resolved(long_songs(5))
    submit = interaction_for(stage)
    await stage.panel.handle_search(submit, "희귀한 노래")
    assert stage.bot.resolver.queries == ["희귀한 노래"] and submit.sent[0]["embed"].title == "바로 재생"
    await stage.bot.players.destroy(stage.guild.id)


# ---------------------------------------------------------------- 구간 이동


async def test_seek_box_moves_the_position(stage):
    player = await start_playing(stage, 1)
    click = interaction_for(stage)
    await stage.panel.on_panel_button("seek", click)
    modal = click.response.calls[0][1]["modal"]
    assert isinstance(modal, SeekModal)

    submit = interaction_for(stage)
    modal.when._value = "1:30"
    await modal.on_submit(submit)
    assert "1:30" in submit.response.calls[0][1]["embed"].description
    async with asyncio.timeout(3):
        while len(player.voice.played) < 2:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert 90 <= player.position < 92 and player.current.title == "곡1"

    submit = interaction_for(stage)
    modal.when._value = "한참 뒤"
    await modal.on_submit(submit)
    assert "1:30" in error_text(submit) and len(player.voice.played) == 2
    await stage.bot.players.destroy(stage.guild.id)


# ---------------------------------------------------------------- 대기열 화면


async def test_queue_screen_plays_removes_and_clears(stage):
    player = await start_playing(stage, 1, 2, 3, 4)
    click = interaction_for(stage)
    await stage.panel.on_panel_button("queue", click)
    sent = click.response.calls[0][1]
    view = sent["view"]
    assert isinstance(view, QueueView) and sent["ephemeral"] is True
    assert "3곡 기다리는 중" in sent["embed"].description and "`3.`" in sent["embed"].fields[0].value
    select = view.children[0]
    assert [o.label for o in select.options] == ["1. 곡2", "2. 곡3", "3. 곡4"]
    assert {"비우기", "새로고침"} <= set(buttons(view))

    # 곡3 을 골라서 뺀다
    step = interaction_for(stage)
    await view.chosen(step, select.options[1].value)
    assert step.response.calls[0][1]["embed"].title == "고른 곡"
    assert set(buttons(view)) == {"바로 재생", "빼기", "돌아가기"}
    step = interaction_for(stage)
    await view.remove(step)
    assert "곡3** 곡을 뺐어요" in step.response.calls[0][1]["embed"].description
    assert [t.title for t in player.queue] == ["곡2", "곡4"]

    # 곡4 를 골라 바로 재생한다
    step = interaction_for(stage)
    await view.chosen(step, view.children[0].options[1].value)
    step = interaction_for(stage)
    await view.play_now(step)
    async with asyncio.timeout(3):
        while player.current is None or player.current.title != "곡4":
            await asyncio.sleep(0.01)
    assert [t.title for t in player.queue] == ["곡2"]

    # 고르는 사이에 대기열에서 사라진 곡
    step = interaction_for(stage)
    stale_value = view.children[0].options[0].value
    player.clear_queue()
    await view.chosen(step, stale_value)
    assert "이미 대기열에 없어요" in step.response.calls[0][1]["embed"].description

    player.add(long_songs(7, 8))
    view.build()
    step = interaction_for(stage)
    await view.clear(step)
    assert player.queue == [] and "2곡을 모두 뺐어요" in step.response.calls[0][1]["embed"].description
    assert set(buttons(view)) == {"새로고침"}
    await stage.bot.players.destroy(stage.guild.id)


async def test_queue_screen_refuses_changes_from_outside_the_voice_channel(stage):
    player = await start_playing(stage, 1, 2)
    view = QueueView(stage.panel, stage.guild.id)
    outsider = SimpleNamespace(id=7, display_name="다른 사람", voice=None, guild_permissions=discord.Permissions.none())
    with pytest.raises(Exception, match="들어와 있어야"):
        await view.clear(interaction_for(stage, outsider))
    assert len(player.queue) == 1
    await stage.bot.players.destroy(stage.guild.id)


# ---------------------------------------------------------------- 플레이리스트


async def test_playlist_is_saved_from_the_panel_and_loaded_back(stage):
    player = await start_playing(stage, 1, 2, 3)
    click = interaction_for(stage)
    await stage.panel.on_panel_button("plsave", click)
    modal = click.response.calls[0][1]["modal"]
    assert isinstance(modal, PlaylistSaveModal)
    submit = interaction_for(stage)
    modal.name._value = "드라이브"
    await modal.on_submit(submit)
    assert "드라이브" in submit.response.calls[0][1]["embed"].description

    saved = stage.bot.store.get_playlist(stage.guild.id, "드라이브")
    assert saved.track_count == 3 and saved.owner_id == 42  # 지금 곡 + 대기열
    await stage.bot.players.destroy(stage.guild.id)

    click = interaction_for(stage)
    await stage.panel.on_panel_button("plload", click)
    view = click.response.calls[0][1]["view"]
    assert isinstance(view, PlaylistView)
    option = view.children[0].options[0]
    assert option.label == "드라이브" and option.description == "3곡 · 에반"

    step = interaction_for(stage)
    await view.chosen(step, option.value)
    detail = step.response.calls[0][1]["embed"]
    assert "드라이브" in detail.description and "곡2" in detail.description
    assert set(buttons(view)) == {"대기열에 추가", "섞어서 추가", "삭제", "돌아가기"}
    assert not buttons(view)["삭제"].disabled

    step = interaction_for(stage)
    await view.load(step, shuffle=False)
    assert "3곡" in step.sent[0]["embed"].description
    player = stage.bot.players.get(stage.guild.id)
    await wait_playing(player)
    assert player.current.title == "곡1" and [t.title for t in player.queue] == ["곡2", "곡3"]
    assert player.current.requester_id == 42

    step = interaction_for(stage)
    await view.delete(step)
    assert stage.bot.store.list_playlists(stage.guild.id) == []
    assert "지웠어요" in step.response.calls[0][1]["embed"].description
    await stage.bot.players.destroy(stage.guild.id)


async def test_only_the_owner_or_a_manager_may_delete_a_playlist(stage):
    stage.bot.store.save_playlist(stage.guild.id, 42, "에반", "내 플리", long_songs(1, 2))
    playlist = stage.bot.store.get_playlist(stage.guild.id, "내 플리")
    other = SimpleNamespace(
        id=7, display_name="다른 사람", voice=SimpleNamespace(channel=stage.channel),
        guild_permissions=discord.Permissions.none(),
    )
    view = PlaylistView(stage.panel, stage.guild.id)
    await view.chosen(interaction_for(stage, other), str(playlist.id))
    assert buttons(view)["삭제"].disabled
    with pytest.raises(PlaylistError, match="만든 사람"):
        await view.delete(interaction_for(stage, other))
    assert stage.bot.store.get_playlist(stage.guild.id, "내 플리") is not None

    step = interaction_for(stage, other)  # 불러오기는 누구나 할 수 있다
    await view.load(step, shuffle=True)
    assert "2곡" in step.sent[0]["embed"].description

    manager = SimpleNamespace(
        id=8, display_name="관리자", voice=None, guild_permissions=discord.Permissions(manage_guild=True),
    )
    view = PlaylistView(stage.panel, stage.guild.id)
    await view.chosen(interaction_for(stage, manager), str(playlist.id))
    assert not buttons(view)["삭제"].disabled
    await view.delete(interaction_for(stage, manager))
    assert stage.bot.store.list_playlists(stage.guild.id) == []
    await stage.bot.players.destroy(stage.guild.id)


async def test_playlist_cannot_be_saved_over_someone_elses(stage):
    stage.bot.store.save_playlist(stage.guild.id, 7, "다른 사람", "모두의 플리", long_songs(9))
    await start_playing(stage, 1)
    modal = PlaylistSaveModal(stage.panel)
    modal.name._value = "모두의 플리"
    submit = interaction_for(stage)
    await modal.on_submit(submit)
    assert "덮어쓸 수 없습니다" in error_text(submit)
    assert stage.bot.store.get_playlist(stage.guild.id, "모두의 플리").track_count == 1
    await stage.bot.players.destroy(stage.guild.id)


async def test_recent_button_lists_played_songs(stage):
    for track in long_songs(1, 2):
        stage.bot.store.add_recent(stage.guild.id, track)
    click = interaction_for(stage)
    await stage.panel.on_panel_button("recent", click)
    picker = click.response.calls[0][1]["view"]
    assert isinstance(picker, TrackPicker)
    assert [o.label for o in picker.children[0].options] == ["곡2", "곡1"]  # 최근에 들은 곡이 먼저


# ---------------------------------------------------------------- 패널 메시지 갱신


class FakePanelMessage:
    def __init__(self, channel, message_id):
        self.channel, self.id = channel, message_id

    async def edit(self, **kwargs):
        self.channel.log.append(("edit", self.id))
        if self.channel.edit_error is not None:
            raise self.channel.edit_error
        self.channel.last_view = kwargs["view"]

    async def delete(self):
        self.channel.log.append(("delete", self.id))


class FakeTextChannel(discord.TextChannel):
    """isinstance 검사를 통과하는 가짜 텍스트 채널."""

    def __init__(self, channel_id=100):  # noqa: D107 — 부모 초기화는 쓰지 않는다
        self.id = channel_id
        self.log: list[tuple] = []
        self.edit_error: Exception | None = None
        self.last_view = None
        self.next_id = message_id_aged(seconds=0)

    def get_partial_message(self, message_id):
        return FakePanelMessage(self, message_id)

    async def send(self, **kwargs):
        self.log.append(("send", kwargs.get("silent")))
        self.last_view = kwargs["view"]
        return SimpleNamespace(id=self.next_id)


def message_id_aged(*, seconds: float) -> int:
    when = discord.utils.utcnow() - datetime.timedelta(seconds=seconds)
    return discord.utils.time_snowflake(when)


def http_error(status: int, cls=discord.HTTPException):
    return cls(SimpleNamespace(status=status, reason="x"), "x")


@pytest.fixture
def channel(stage):
    channel = FakeTextChannel()
    stage.guild.unavailable = False
    stage.guild.get_channel = lambda channel_id: channel if channel_id == channel.id else None
    stage.bot.get_guild = lambda guild_id: stage.guild
    return channel


async def test_refresh_edits_the_existing_panel_message(stage, channel):
    fresh = message_id_aged(seconds=60)
    stage.bot.store.set_panel(stage.guild.id, channel.id, fresh)
    await stage.panel._refresh(stage.guild.id)
    assert channel.log == [("edit", fresh)] and isinstance(channel.last_view, PanelLayout)


async def test_refresh_recreates_a_missing_or_old_format_panel(stage, channel):
    old = message_id_aged(seconds=60)
    stage.bot.store.set_panel(stage.guild.id, channel.id, old)
    channel.edit_error = http_error(404, discord.NotFound)
    await stage.panel._refresh(stage.guild.id)
    assert channel.log == [("edit", old), ("send", True)]
    assert stage.bot.store.get_panel(stage.guild.id).message_id == channel.next_id

    # 예전(임베드) 형식의 패널은 고칠 수 없으니 지우고 새로 보낸다
    channel.log.clear()
    stage.bot.store.set_panel(stage.guild.id, channel.id, old)
    channel.edit_error = http_error(400)
    await stage.panel._refresh(stage.guild.id)
    assert channel.log == [("edit", old), ("delete", old), ("send", True)]

    # 권한이 없으면 건드리지 않는다
    channel.log.clear()
    stage.bot.store.set_panel(stage.guild.id, channel.id, old)
    channel.edit_error = http_error(403, discord.Forbidden)
    await stage.panel._refresh(stage.guild.id)
    assert channel.log == [("edit", old)] and stage.bot.store.get_panel(stage.guild.id).message_id == old

    # 일시적인 서버 오류로는 패널을 지우지 않는다
    channel.log.clear()
    channel.edit_error = http_error(503)
    with pytest.raises(discord.HTTPException):
        await stage.panel._refresh(stage.guild.id)
    assert channel.log == [("edit", old)]


async def test_old_panel_message_is_replaced_only_while_music_plays(stage, channel):
    old = message_id_aged(seconds=panel_module.PANEL_MAX_AGE + 60)
    stage.bot.store.set_panel(stage.guild.id, channel.id, old)
    await stage.panel._refresh(stage.guild.id)
    assert channel.log == [("edit", old)]  # 아무것도 재생하지 않을 때는 그대로 고친다

    await start_playing(stage, 1)
    channel.log.clear()
    await stage.panel._refresh(stage.guild.id)
    assert channel.log == [("delete", old), ("send", True)]
    assert stage.bot.store.get_panel(stage.guild.id).message_id == channel.next_id
    await stage.bot.players.destroy(stage.guild.id)


async def test_deleted_channel_clears_the_setting(stage, channel):
    stage.bot.store.set_panel(stage.guild.id, 999, message_id_aged(seconds=5))
    stage.panel._channel_ids.add(999)
    await stage.panel._refresh(stage.guild.id)
    assert stage.bot.store.get_panel(stage.guild.id) is None and 999 not in stage.panel._channel_ids


async def test_progress_tick_refreshes_only_panels_that_are_playing(stage, channel, monkeypatch):
    scheduled: list[int] = []
    monkeypatch.setattr(stage.panel, "schedule_refresh", scheduled.append)
    stage.bot.store.set_panel(stage.guild.id, channel.id, message_id_aged(seconds=5))

    await stage.panel.progress_tick.coro(stage.panel)
    assert scheduled == []  # 재생 중이 아니다

    player = await start_playing(stage, 1)
    await stage.panel.progress_tick.coro(stage.panel)
    assert scheduled == [stage.guild.id]

    player.pause()
    await stage.panel.progress_tick.coro(stage.panel)
    assert scheduled == [stage.guild.id]  # 일시정지 중에는 바가 움직이지 않으니 고치지 않는다
    player.resume()

    stage.channel.members = [SimpleNamespace(bot=True)]  # 듣는 사람이 없다
    await stage.panel.progress_tick.coro(stage.panel)
    assert scheduled == [stage.guild.id]
    await stage.bot.players.destroy(stage.guild.id)
