"""配信者入力の検証（攻撃的入力を含む）と登録・更新・削除・並び替えの整合性。"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from live_recorder_windows import streamers as svc
from live_recorder_windows.database import app_state, open_database, streamers
from live_recorder_windows.streamers import StreamerError


@pytest.fixture
def engine(tmp_path):
    return open_database(tmp_path / "s.sqlite3", 5000)


# ---------- 入力検証 ----------

@pytest.mark.parametrize(
    ("platform", "raw", "expected"),
    [
        ("tiktok", "@Alice.Demo", ("tiktok", "alice.demo")),
        ("tiktok", "alice_1", ("tiktok", "alice_1")),
        ("tiktok", "https://www.tiktok.com/@Alice", ("tiktok", "alice")),
        ("tiktok", "https://m.tiktok.com/@alice/live/", ("tiktok", "alice")),
        ("twitcasting", "user_1", ("twitcasting", "user_1")),
        ("twitcasting", "c:user.name-1", ("twitcasting", "c:user.name-1")),
        ("twitcasting", "https://twitcasting.tv/user_1/", ("twitcasting", "user_1")),
    ],
)
def test_valid_inputs_are_normalized(platform, raw, expected):
    assert svc.parse_streamer_input(platform, raw) == expected


@pytest.mark.parametrize(
    ("platform", "raw"),
    [
        ("tiktok", ""),
        ("tiktok", "   "),
        ("tiktok", "a"),  # 短すぎる
        ("tiktok", "x" * 25),
        ("tiktok", "a..b"),  # 連続ドット
        ("tiktok", "a b"),
        ("tiktok", "ali\x00ce"),
        ("tiktok", "..\\..\\evil"),
        ("tiktok", "x" * (svc.MAX_INPUT_LEN + 1)),
        ("tiktok", "http://www.tiktok.com/@alice"),  # HTTP
        ("tiktok", "https://www.tiktok.com.evil.example/@alice"),
        ("tiktok", "https://user:pw@www.tiktok.com/@alice"),
        ("tiktok", "https://www.tiktok.com:8443/@alice"),
        ("tiktok", "https://www.tiktok.com/@alice?x=1"),
        ("tiktok", "https://www.tiktok.com/@alice#frag"),
        ("tiktok", "https://www.tiktok.com/video/123"),
        ("tiktok", "https://www.tiktok.com/@alice%2F..%2Fevil"),
        ("tiktok", "https://www.tiktok.com/@alice%zz"),
        ("twitcasting", "bad id"),
        ("twitcasting", "c:" + "x" * 51),
        ("twitcasting", "a..b:c"),
        ("twitcasting", "https://twitcasting.tv/a/b"),
        ("twitcasting", "https://twitcasting.tv.evil.example/a"),
        ("mystery", "alice"),
    ],
)
def test_malicious_or_malformed_inputs_are_rejected(platform, raw):
    with pytest.raises(StreamerError) as caught:
        svc.parse_streamer_input(platform, raw)
    assert caught.value.status == 422


def test_non_string_input_is_rejected():
    with pytest.raises(StreamerError, match="文字列"):
        svc.parse_streamer_input("tiktok", 123)  # type: ignore[arg-type]


def test_url_of_the_other_platform_points_at_the_platform_field():
    with pytest.raises(StreamerError) as caught:
        svc.parse_streamer_input("tiktok", "https://twitcasting.tv/alice")
    assert "platform" in caught.value.fields
    with pytest.raises(StreamerError) as caught:
        svc.parse_streamer_input("twitcasting", "https://www.tiktok.com/@alice")
    assert "TikTok" in caught.value.fields["platform"]


def test_validate_account_rejects_unknown_platform_and_dot_ids():
    with pytest.raises(StreamerError):
        svc.validate_account("youtube", "abc")
    with pytest.raises(StreamerError):
        svc._validate_tiktok_id("..")


def test_instant_url_drops_query_and_builds_canonical_url():
    assert svc.parse_instant_url("https://www.tiktok.com/@Alice/live?utm=1", dedicated=False) == (
        "tiktok", "alice", "https://www.tiktok.com/@alice/live")
    assert svc.parse_instant_url("https://twitcasting.tv/user_1?x=1", dedicated=False) == (
        "twitcasting", "user_1", "https://twitcasting.tv/user_1")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "ftp://twitcasting.tv/a",
        "https://example.com/live",
        "https://twitcasting.tv/a#frag",
        "http://twitcasting.tv/a",
        "https://twitcasting.tv/a\\b",
    ],
)
def test_instant_url_rejects_unsupported_input(raw):
    with pytest.raises(StreamerError):
        svc.parse_instant_url(raw, dedicated=False)
    with pytest.raises(StreamerError):
        svc.parse_instant_url(5, dedicated=True)  # type: ignore[arg-type]


def test_loopback_fixture_url_is_only_accepted_for_dedicated_targets():
    url = "hls://http://127.0.0.1:8765/path/live.m3u8"
    assert svc.parse_instant_url(url, dedicated=True) == ("fixture", "loopback", url)
    with pytest.raises(StreamerError, match="専用試験"):
        svc.parse_instant_url(url, dedicated=False)
    # ループバック以外・ポート0・https偽装は専用でも拒否
    for bad in ("hls://http://10.0.0.1:8765/a.m3u8", "hls://http://127.0.0.1:0/a.m3u8", "hls://https://127.0.0.1:1/a.m3u8"):
        with pytest.raises(StreamerError):
            svc.parse_instant_url(bad, dedicated=True)


def test_canonical_watch_url_by_platform():
    assert svc.canonical_watch_url("tiktok", "a") == "https://www.tiktok.com/@a/live"
    assert svc.canonical_watch_url("twitcasting", "a") == "https://twitcasting.tv/a"
    with pytest.raises(ValueError):
        svc.canonical_watch_url("other", "a")


def test_display_name_validation():
    assert svc.validate_display_name(None, "fb") == "fb"
    assert svc.validate_display_name("   ", "fb") == "fb"
    assert svc.validate_display_name("  名前  ", "fb") == "名前"
    assert svc.validate_display_name("x" * svc.MAX_DISPLAY_NAME, "fb") == "x" * svc.MAX_DISPLAY_NAME
    for bad in ("x" * (svc.MAX_DISPLAY_NAME + 1), "a\nb", "a\x7fb"):
        with pytest.raises(StreamerError) as caught:
            svc.validate_display_name(bad, "fb")
        assert "display_name" in caught.value.fields
    with pytest.raises(StreamerError):
        svc.validate_display_name(5, "fb")  # type: ignore[arg-type]


def test_search_key_folds_width_and_case():
    assert svc.make_search_key("abc", "ＡＢＣ　Ｄｅｆ") == "abc abc def"


def test_avatar_mark_is_stable_and_grapheme_aware():
    first = svc.avatar_mark("alice", "tiktok:alice")
    assert first == svc.avatar_mark("alice", "tiktok:alice")
    assert first["mark"] == "A" and first["color"] in svc.AVATAR_COLORS
    assert svc.avatar_mark("@bob", "x")["mark"] == "B"
    assert svc.avatar_mark("", "twitcasting:c:zed")["mark"] == "Z"
    assert svc.avatar_mark(None, "")["mark"] == "?"
    assert svc.avatar_mark("👩‍💻dev", "i")["mark"] == "👩‍💻"
    assert svc.avatar_mark("👍🏽ok", "i")["mark"] == "👍🏽"
    assert svc.avatar_mark("🇯🇵日本", "i")["mark"] == "🇯🇵"
    assert svc.avatar_mark("é́x", "i")["mark"] == "é́"


# ---------- 永続化 ----------

def test_create_enforces_flags_and_uniqueness_and_restores_archived(engine):
    with pytest.raises(StreamerError, match="真偽値"):
        svc.create_streamer(engine, platform="tiktok", identifier="alice", monitoring_enabled="yes")  # type: ignore[arg-type]
    created = svc.create_streamer(engine, platform="tiktok", identifier="@Alice", display_name="  ありす ")
    assert (created["normalized_id"], created["display_name"], created["sort_order"]) == ("alice", "ありす", 1)
    assert created["monitor_state"] == "OFFLINE" and created["order_revision"] == 1
    assert not created["reactivated"]
    with pytest.raises(StreamerError) as dup:
        svc.create_streamer(engine, platform="tiktok", identifier="alice")
    assert dup.value.status == 409
    off = svc.create_streamer(engine, platform="twitcasting", identifier="bob", monitoring_enabled=False)
    assert off["monitor_state"] == "DISABLED" and off["sort_order"] == 2

    svc.archive_streamer(engine, created["id"])
    again = svc.create_streamer(engine, platform="tiktok", identifier="alice", display_name="new")
    assert again["id"] == created["id"] and again["archived_at"] is None
    assert again["reactivated"]
    assert again["display_name"] == "new" and again["sort_order"] == 3


def test_update_rules_for_monitoring_and_auto_recording(engine):
    row = svc.create_streamer(engine, platform="tiktok", identifier="alice")
    sid = row["id"]
    updated, stop_auto = svc.update_streamer(engine, sid, monitoring_enabled=False)
    assert updated["monitor_state"] == "DISABLED" and stop_auto is True
    with pytest.raises(StreamerError) as blocked:
        svc.update_streamer(engine, sid, recording_enabled=False)
    assert blocked.value.status == 409
    # 同値なら監視OFFでも許可され、監視ONに戻せばOFFLINEへ復帰する
    svc.update_streamer(engine, sid, recording_enabled=True)
    updated, stop_auto = svc.update_streamer(engine, sid, monitoring_enabled=True, recording_enabled=False, display_name="Ａ")
    assert updated["monitor_state"] == "OFFLINE" and updated["search_key"] == "alice a" and stop_auto is False
    for kwargs in ({"monitoring_enabled": 1}, {"recording_enabled": "x"}):
        with pytest.raises(StreamerError, match="真偽値"):
            svc.update_streamer(engine, sid, **kwargs)  # type: ignore[arg-type]
    with pytest.raises(StreamerError) as missing:
        svc.update_streamer(engine, 9999, display_name="x")
    assert missing.value.status == 404


def test_archive_keeps_history_and_clears_order(engine):
    row = svc.create_streamer(engine, platform="tiktok", identifier="alice")
    archived, revision = svc.archive_streamer(engine, row["id"])
    assert archived["archived_at"] and archived["sort_order"] is None and archived["monitoring_enabled"] is False
    assert revision == 2
    assert svc.list_streamers(engine)[0] == []
    for action in (svc.archive_streamer, lambda e, i: svc.update_streamer(e, i, display_name="x")):
        with pytest.raises(StreamerError) as caught:
            action(engine, row["id"])
        assert caught.value.status == 404


def test_reorder_requires_exact_set_and_current_revision(engine):
    ids = [svc.create_streamer(engine, platform="tiktok", identifier=f"user{i}")["id"] for i in range(3)]
    _, revision = svc.list_streamers(engine)
    new_revision = svc.reorder_streamers(engine, list(reversed(ids)), revision)
    assert new_revision == revision + 1
    rows, _ = svc.list_streamers(engine, order_mode="custom")
    assert [r["id"] for r in rows] == list(reversed(ids))
    for stale, ordered in ((revision, ids), (new_revision, ids[:2]), (new_revision, [*ids, 9999]), (new_revision, [ids[0]] * 3)):
        with pytest.raises(StreamerError) as caught:
            svc.reorder_streamers(engine, ordered, stale)
        assert caught.value.status == 409
    for ordered, rev in (("x", 1), ([True], 1), ([1], "1")):
        with pytest.raises(StreamerError) as caught:
            svc.reorder_streamers(engine, ordered, rev)  # type: ignore[arg-type]
        assert caught.value.status == 422
    # 失敗した並び替えは順序も版も変えない
    rows_after, rev_after = svc.list_streamers(engine, order_mode="custom")
    assert [r["id"] for r in rows_after] == list(reversed(ids)) and rev_after == new_revision


def test_sort_order_is_compacted_before_the_32bit_ceiling(engine):
    ids = [svc.create_streamer(engine, platform="tiktok", identifier=f"user{i}")["id"] for i in range(3)]
    with engine.begin() as conn:
        conn.execute(streamers.update().where(streamers.c.id == ids[0]).values(sort_order=2_000_000_000))
        conn.execute(streamers.update().where(streamers.c.id == ids[1]).values(sort_order=5))
        conn.execute(streamers.update().where(streamers.c.id == ids[2]).values(sort_order=9))
    new = svc.create_streamer(engine, platform="tiktok", identifier="newcomer")
    assert new["sort_order"] == 4
    rows, _ = svc.list_streamers(engine, order_mode="custom")
    # 圧縮は既存の相対順(5, 9, 2e9)を保つ
    assert [r["id"] for r in rows] == [ids[1], ids[2], ids[0], new["id"]]
    assert [r["sort_order"] for r in rows] == [1, 2, 3, 4]


def test_list_filters_search_and_default_ordering(engine):
    a = svc.create_streamer(engine, platform="tiktok", identifier="alpha", display_name="Alpha")
    b = svc.create_streamer(engine, platform="twitcasting", identifier="beta", monitoring_enabled=False)
    c = svc.create_streamer(engine, platform="tiktok", identifier="gamma", display_name="Ｇａｍｍａ")
    with engine.begin() as conn:
        conn.execute(streamers.update().where(streamers.c.id == c["id"]).values(monitor_state="LIVE"))
    default, _ = svc.list_streamers(engine)
    # 監視ON優先 → LIVE優先 → 監視OFFは最後
    assert [r["id"] for r in default] == [c["id"], a["id"], b["id"]]
    assert [r["id"] for r in svc.list_streamers(engine, monitoring="off")[0]] == [b["id"]]
    assert {r["id"] for r in svc.list_streamers(engine, monitoring="on")[0]} == {a["id"], c["id"]}
    assert [r["id"] for r in svc.list_streamers(engine, platform="twitcasting")[0]] == [b["id"]]
    assert [r["id"] for r in svc.list_streamers(engine, query="ＧＡＭＭＡ")[0]] == [c["id"]]
    assert len(svc.list_streamers(engine, query="   ")[0]) == 3
    # LIKEのワイルドカードはリテラルとして扱う
    assert svc.list_streamers(engine, query="%")[0] == []
    assert svc.list_streamers(engine, query="_")[0] == []
    assert len(svc.list_streamers(engine, platform="bogus")[0]) == 3


def test_ensure_unregistered_streamer_never_changes_existing_rows(engine):
    registered = svc.create_streamer(engine, platform="tiktok", identifier="alice")
    assert svc.ensure_unregistered_streamer(engine, "tiktok", "alice") == registered["id"]
    new_id = svc.ensure_unregistered_streamer(engine, "twitcasting", "temp")
    assert svc.ensure_unregistered_streamer(engine, "twitcasting", "temp") == new_id
    with engine.connect() as conn:
        row = conn.execute(sa.select(streamers).where(streamers.c.id == new_id)).first()
        unchanged = conn.execute(sa.select(streamers).where(streamers.c.id == registered["id"])).first()
    assert (row.registered, row.sort_order, row.monitoring_enabled, row.recording_enabled) == (False, None, False, False)
    assert unchanged.sort_order == 1 and unchanged.registered is True
    assert svc.list_streamers(engine)[0][0]["id"] == registered["id"] and len(svc.list_streamers(engine)[0]) == 1


def test_order_revision_defaults_to_zero_and_only_advances_on_mutation(engine):
    with engine.connect() as conn:
        assert svc.get_order_revision(conn) == 0
    row = svc.create_streamer(engine, platform="tiktok", identifier="alice")
    svc.update_streamer(engine, row["id"], display_name="x")
    with engine.connect() as conn:
        assert svc.get_order_revision(conn) == 1
        assert conn.scalar(sa.select(app_state.c.value).where(app_state.c.key == svc.ORDER_REV_KEY)) == "1"
