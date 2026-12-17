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
