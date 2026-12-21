from hqbot.store import PanelLocation, Store


def test_panel_and_autoplay_roundtrip(tmp_path):
    path = tmp_path / "sub" / "bot.sqlite3"
    store = Store(path)
    assert store.get_panel(1) is None
    assert store.get_autoplay(1) is False

    store.set_autoplay(1, True)
    store.set_panel(1, 100, 200)
    store.set_panel(2, 300, None)
    assert store.get_panel(1) == PanelLocation(100, 200)
    assert store.get_autoplay(1) is True  # 패널을 저장해도 자동 재생 설정은 유지된다
    assert store.panel_channel_ids() == {100, 300}
    store.close()

    reopened = Store(path)
    assert reopened.get_panel(1) == PanelLocation(100, 200)
    reopened.clear_panel(1)
    assert reopened.get_panel(1) is None
    assert reopened.get_autoplay(1) is True
    assert reopened.panel_channel_ids() == {300}
    reopened.close()


# ---------------------------------------------------------------- 플레이리스트 · 최근 곡

import pytest  # noqa: E402

from hqbot.models import Track  # noqa: E402
from hqbot.store import PlaylistError  # noqa: E402


def tracks(count: int, start: int = 1) -> list[Track]:
    return [
        Track(title=f"곡{n}", artist="가수", duration=100 + n, video_id=f"v{n}", thumbnail=f"https://img/{n}")
        for n in range(start, start + count)
    ]


def test_playlist_is_saved_listed_and_loaded_in_order(tmp_path):
    path = tmp_path / "bot.sqlite3"
    store = Store(path)
    playlist, replaced = store.save_playlist(1, 42, "에반", "  출근길   노래 ", tracks(3))
    assert not replaced and playlist.name == "출근길 노래"  # 이름의 공백은 정리된다
    assert playlist.track_count == 3 and playlist.total_seconds == 101 + 102 + 103
    assert playlist.owner_id == 42 and playlist.owner_name == "에반"
    store.close()

    store = Store(path)  # 재시작해도 남아 있다
    assert [p.name for p in store.list_playlists(1)] == ["출근길 노래"]
    assert store.list_playlists(2) == []  # 다른 서버에는 보이지 않는다
    loaded = store.playlist_tracks(playlist.id)
    assert [t.title for t in loaded] == ["곡1", "곡2", "곡3"]
    assert loaded[0].video_id == "v1" and loaded[0].artist == "가수" and loaded[0].thumbnail == "https://img/1"
    assert store.get_playlist(1, "출근길 노래").id == playlist.id
    assert store.get_playlist_by_id(2, playlist.id) is None
    store.close()


def test_only_the_owner_or_a_manager_can_overwrite_or_delete(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    playlist, _ = store.save_playlist(1, 42, "에반", "플리", tracks(3))

    with pytest.raises(PlaylistError, match="덮어쓸 수 없습니다"):
        store.save_playlist(1, 7, "다른 사람", "플리", tracks(1))
    assert store.get_playlist(1, "플리").track_count == 3

    again, replaced = store.save_playlist(1, 42, "에반", "플리", tracks(2, start=10))
    assert replaced and again.id == playlist.id and again.track_count == 2
    assert [t.title for t in store.playlist_tracks(playlist.id)] == ["곡10", "곡11"]

    managed, replaced = store.save_playlist(1, 7, "관리자", "플리", tracks(1), can_manage=True)
    assert replaced and managed.owner_id == 42  # 관리자가 고쳐도 만든 사람은 그대로

    with pytest.raises(PlaylistError, match="만든 사람"):
        store.delete_playlist(1, playlist.id, 7)
    assert store.delete_playlist(1, playlist.id, 42).name == "플리"
    assert store.list_playlists(1) == [] and store.playlist_tracks(playlist.id) == []
    with pytest.raises(PlaylistError, match="찾을 수 없습니다"):
        store.delete_playlist(1, playlist.id, 42)
    store.close()


def test_playlist_input_is_validated(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    with pytest.raises(PlaylistError, match="이름"):
        store.save_playlist(1, 42, "에반", "   ", tracks(1))
    with pytest.raises(PlaylistError, match="자까지"):
        store.save_playlist(1, 42, "에반", "가" * 41, tracks(1))
    with pytest.raises(PlaylistError, match="저장할 곡"):
        store.save_playlist(1, 42, "에반", "빈 플리", [])
    store.close()


def test_recent_tracks_keep_the_latest_25_without_duplicates(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    for track in tracks(30):
        store.add_recent(1, track)
    store.add_recent(1, tracks(1, start=10)[0])  # 다시 들은 곡은 맨 위로
    store.add_recent(1, Track(title="주소 없는 곡"))  # 다시 틀 수 없는 곡은 남기지 않는다
    recent = store.recent(1)
    assert len(recent) == 25 and recent[0].title == "곡10"
    assert len({t.video_id for t in recent}) == 25
    assert "곡1" not in [t.title for t in recent]  # 오래된 곡은 밀려난다
    assert store.recent(2) == []
    store.close()


# ---------------------------------------------------------------- 대시보드에서 만들고 고치기

from hqbot.store import (  # noqa: E402
    PlaylistConflict,
    PlaylistForbidden,
    PlaylistNameTaken,
    PlaylistNotFound,
)


def test_empty_playlist_is_created_edited_and_keeps_its_songs(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    made = store.create_playlist(1, 10, "에반", "  여름밤   산책 ", " 밤에 걸으면서\n  듣기 좋은  노래 ")
    assert (made.name, made.description, made.track_count) == ("여름밤 산책", "밤에 걸으면서\n듣기 좋은 노래", 0)
    assert store.get_playlist(1, "여름밤 산책").id == made.id  # 디스코드에서 이름으로 불러올 수 있다

    # 디스코드에서 같은 이름으로 저장하면 곡이 채워지고 설명은 남는다
    filled, replaced = store.save_playlist(1, 10, "에반", "여름밤 산책", tracks(3))
    assert replaced and filled.id == made.id and filled.description == "밤에 걸으면서\n듣기 좋은 노래"

    edited = store.update_playlist(1, made.id, 10, name="여름밤", description="")
    assert (edited.name, edited.description, edited.track_count) == ("여름밤", "", 3)
    assert store.get_playlist(1, "여름밤 산책") is None
    store.close()


def test_playlist_names_are_unique_per_server_and_only_the_owner_can_edit(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    mine = store.create_playlist(1, 10, "에반", "드라이브")
    theirs = store.create_playlist(1, 20, "친구", "새벽")
    store.create_playlist(2, 10, "에반", "드라이브")  # 다른 서버에서는 같은 이름을 쓸 수 있다

    with pytest.raises(PlaylistNameTaken):
        store.create_playlist(1, 20, "친구", "드라이브")
    with pytest.raises(PlaylistNameTaken):
        store.update_playlist(1, mine.id, 10, name="새벽", description="")
    store.update_playlist(1, mine.id, 10, name="드라이브", description="같은 이름으로 설명만 고침")

    with pytest.raises(PlaylistForbidden):
        store.update_playlist(1, theirs.id, 10, name="내 것", description="")
    with pytest.raises(PlaylistForbidden):
        store.remove_playlist_track(1, theirs.id, 10, 1)
    with pytest.raises(PlaylistForbidden):
        store.delete_playlist(1, theirs.id, 10)
    with pytest.raises(PlaylistNotFound):
        store.update_playlist(2, mine.id, 10, name="다른 서버", description="")
    with pytest.raises(PlaylistNotFound):
        store.delete_playlist(1, 999, 10)
    assert store.get_playlist_by_id(1, theirs.id).name == "새벽"

    for name, description in (("", ""), ("가" * 41, ""), ("이름", "가" * 201)):
        with pytest.raises(PlaylistError):
            store.create_playlist(1, 10, "에반", name, description)
        with pytest.raises(PlaylistError):
            store.update_playlist(1, mine.id, 10, name=name, description=description)
    store.close()


def test_removing_a_song_closes_the_gap(tmp_path):
    store = Store(tmp_path / "bot.sqlite3")
    playlist, _ = store.save_playlist(1, 10, "에반", "드라이브", tracks(5))

    after = store.remove_playlist_track(1, playlist.id, 10, 2, video_id="v2")
    assert after.track_count == 4
    assert [t.title for t in store.playlist_tracks(playlist.id)] == ["곡1", "곡3", "곡4", "곡5"]
    positions = [row[0] for row in store._db.execute(
        "SELECT position FROM playlist_tracks WHERE playlist_id = ? ORDER BY position", (playlist.id,))]
    assert positions == [1, 2, 3, 4]

    # 화면이 낡아서 그 자리에 다른 곡이 있으면 빼지 않는다
    with pytest.raises(PlaylistConflict):
        store.remove_playlist_track(1, playlist.id, 10, 2, video_id="v2")
    with pytest.raises(PlaylistNotFound):
        store.remove_playlist_track(1, playlist.id, 10, 9)
    store.remove_playlist_track(1, playlist.id, 10, 4)
    store.remove_playlist_track(1, playlist.id, 10, 1)
    assert [t.title for t in store.playlist_tracks(playlist.id)] == ["곡3", "곡4"]

    # 곡을 새로 저장해도 번호가 꼬이지 않는다
    store.save_playlist(1, 10, "에반", "드라이브", tracks(2, start=7))
    assert [t.title for t in store.playlist_tracks(playlist.id)] == ["곡7", "곡8"]
    store.close()


def test_playlist_limit_applies_to_the_dashboard_too(tmp_path, monkeypatch):
    import hqbot.store as store_module

    monkeypatch.setattr(store_module, "PLAYLISTS_PER_GUILD_MAX", 2)
    store = Store(tmp_path / "bot.sqlite3")
    store.create_playlist(1, 10, "에반", "하나")
    store.create_playlist(1, 10, "에반", "둘")
    with pytest.raises(PlaylistError):
        store.create_playlist(1, 10, "에반", "셋")
    store.close()
