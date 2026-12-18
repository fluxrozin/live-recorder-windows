"""録画一覧の字幕3種のマトリクス：「コメ」は区間ごとのコメントの処理状態（2026-12-13 利用者決定）。

コメントSRTを出力したか（srt_state）は見ない。収集状態（sessions.comment_state）、その区間にコメントが
入るか、同期基準があるかで決め、「すべて／問題あり／処理中」の切替も同じ意味にそろえる。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from live_recorder_windows import recorder as recorder_module
from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.recorder import CommentSegmentCache, Recorder
from live_recorder_windows.web import COMMENT_SEGMENT_LABEL, Web, history_flow, subtitle_cell, subtitle_matrix
from live_recorder_windows.webui import status

BASE = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def test_comment_cell_states_follow_matrix_rules():
    cell = lambda *states: subtitle_cell(list(states), COMMENT_SEGMENT_LABEL)  # noqa: E731
    assert cell("active") == {"cls": "run", "text": "収集中"}
    assert cell("assigned") == {"cls": "ok", "text": "収録済み"}
    # コメント0件の区間は処理済みだが、収録した区間数には含めない。
    assert cell("empty") == {"cls": "none", "text": "対象なし"}
    assert cell("empty", "empty") == {"cls": "none", "text": "対象なし"}
    assert cell("assigned", "empty") == {"cls": "ok", "text": "収録済み 1/2（対象なし 1）"}
    assert cell("failed") == {"cls": "fail", "text": "収集失敗"}
    assert cell("failed", "failed") == {"cls": "fail", "text": "収集失敗 0/2"}
    assert cell("partial") == {"cls": "part", "text": "一部のみ"}
    assert cell("restricted")["cls"] == "part"
    assert cell("assigned", "unsynced") == {"cls": "part", "text": "同期不能 1/2"}
    # 区間が複数なら最も悪い状態：失敗＞保留・部分＞処理中
    assert cell("active", "unsynced")["cls"] == "part"
    matrix = subtitle_matrix({"comment_list": "assigned,empty", "speech_list": "completed,completed", "ass_list": "-,-"})
    assert [(item["name"], item["cls"]) for item in matrix] == [("コメント", "ok"), ("文字起こし", "ok"), ("ASS", "none")]


def test_recorded_sources_are_distinct_from_ass_output_and_silence():
    for n in (1, 2):
        cols = subtitle_matrix({
            "comment_list": ",".join(["assigned"] * n),
            "speech_list": ",".join(["completed"] * n),
            "ass_list": ",".join(["completed"] * n),
        })
        suffix = "" if n == 1 else " 2/2"
        assert [cell["text"] for cell in cols] == ["収録済み" + suffix, "収録済み" + suffix, "完了" + suffix]
    assert subtitle_matrix({"speech_list": "empty,empty"})[1]["text"] == "発話なし"
    assert subtitle_matrix({"speech_list": "empty,completed"})[1]["text"] == "収録済み 1/2（発話なし 1）"
    assert subtitle_matrix({"speech_list": "completed,failed"})[1]["text"] == "失敗 1/2"
    assert subtitle_matrix({"speech_list": "completed,running"})[1]["text"] == "処理中 1/2"


@pytest.fixture
def recorder(tmp_path):
    engine = open_database(tmp_path / "matrix.sqlite3", 5000)
    item = Recorder.__new__(Recorder)
    item.engine = engine  # history・history_need_counts はDBと区間判定のキャッシュだけを使う
    item._comment_segments = CommentSegmentCache()
    yield item
    engine.dispose()


def _session(conn, sid: str, *, comment_state: str, parts: list[dict], posted: list[datetime] = (), ended: bool = True):
    bid = conn.execute(broadcasts.insert().values(
        platform="fixture", external_id=f"x-{sid}", account=f"acct_{sid[:4]}", title=sid,
    )).inserted_primary_key[0]
    conn.execute(sessions.insert().values(
        id=sid, broadcast_id=bid, started_at=_iso(BASE), ended_at=_iso(BASE + timedelta(hours=2)) if ended else None,
        recording_state="valid", comment_state=comment_state, mode="instant",
    ))
    for no, part in enumerate(parts, start=1):
        conn.execute(segments.insert().values(
            id=f"{sid}_{no}", session_id=sid, segment_no=no, state="valid", temporary_path=f"{sid}_{no}.part",
            srt_state="unexported", speech_state="completed", ass_state="completed", **part,
        ))
    for index, moment in enumerate(posted):
        conn.execute(comments.insert().values(
            session_id=sid, event_id=f"e{index}", posted_at=_iso(moment), received_at=_iso(moment),
            author="viewer", body="hello",
        ))


def _flow(row: dict) -> dict:
    """録画一覧・ホームの行の処理の流れ（新しい画面の status.pipeline・5段）を段の key で引く。
    区間は _history_for_table が読んだもの（_segments）をそのまま使う。"""
    return {stage["key"]: stage for stage in status.pipeline(row, None, row["_segments"])}


def _part(start_minutes: int, minutes: int = 30) -> dict:
    return {"started_at": _iso(BASE + timedelta(minutes=start_minutes)), "duration_ms": minutes * 60_000}


@pytest.mark.parametrize("count", [1, 2])
def test_history_shows_why_completed_extended_ass_needs_regeneration(recorder, count):
    parts = [dict(_part(30 * i), ass_kind="extended", ass_path=f"{i}.ass", ass_needs_regen=i == count - 1)
             for i in range(count)]
    with recorder.engine.begin() as conn:
        _session(conn, "a" * 32, comment_state="complete", parts=parts)
    recorder.active_rows = lambda: []
    web = Web.__new__(Web)
    web.service = SimpleNamespace(recorder=recorder, engine=recorder.engine)
    assert recorder.history_need_counts(None, None)["attention"] == 1
    for filters in ({}, {"need": "attention"}, {"quality": "subtitle"}):
        rows, total = web._history_for_table(1, 5, None, None, **filters)
        assert total == 1
        flow = _flow(rows[0])
        assert list(flow) == ["video", "comment", "speech", "ass", "srt"]
        cell = flow["ass"]
        assert cell["code"] == "part" and "再生成必要" in cell["word"]
        assert "ASS：再生成必要" in cell["tip"]
        if count == 2:
            assert "区間1 完了" in cell["tip"] and "区間2 再生成必要" in cell["tip"]
        # 5段目の SRT：どの区間もコメントSRT・音声SRTを出していない
        assert flow["srt"]["label"] == flow["srt"]["word"] == "未出力" and flow["srt"]["tip"] == "SRT：未出力"
    with recorder.engine.begin() as conn:
        conn.execute(segments.update().values(ass_needs_regen=False))
    assert recorder.history_need_counts(None, None)["attention"] == 0
    row = web._history_for_table(1, 5, None, None)[0][0]
    assert _flow(row)["ass"]["code"] == "ext" and not _flow(row)["ass"]["notes"]
    # 両SRTを出力し終えると SRT は完了（記号だけで語を出さない）
    with recorder.engine.begin() as conn:
        conn.execute(segments.update().values(srt_state="valid", speech_export_state="valid"))
    srt = _flow(web._history_for_table(1, 5, None, None)[0][0])["srt"]
    assert srt["code"] == "ok" and srt["label"] == "完了" and srt["word"] == ""


@pytest.mark.parametrize("state, word", [("active", "収集中"), ("partial", "一部のみ"), ("failed", "収集失敗")])
def test_comment_collection_without_valid_video(state, word):
    flow = history_flow({"comment_state": state, "comments": 1}, None)
    assert flow[1]["word"] == word
    assert flow[2]["word"] == flow[3]["word"] == ""


@pytest.mark.parametrize("states", ["partial,unsynced", "unsynced,partial"])
def test_comment_gap_and_unsynced_are_both_visible_once(states):
    comment = history_flow({"comment_state": "partial", "comment_list": states, "comment_gap": True}, None)[1]
    assert comment["tip"].count("一部のみ") == comment["tip"].count("同期不能") == 1
    assert len(comment["notes"]) == 1


def test_history_keeps_output_issues_separate_from_sources(recorder):
    with recorder.engine.begin() as conn:
        _session(conn, "a" * 32, comment_state="complete", posted=[BASE], parts=[
            dict(_part(0), ass_kind="extended", ass_path="1.ass"),
            dict(_part(30), ass_kind="standard", ass_path="2.ass"),
        ])
        conn.execute(segments.update().where(segments.c.segment_no == 2).values(
            srt_state="held", speech_export_state="failed",
        ))
    recorder.active_rows = lambda: []
    web = Web.__new__(Web)
    web.service = SimpleNamespace(recorder=recorder, engine=recorder.engine)
    rows, total = web._history_for_table(1, 5, None, None, need="attention")
    assert total == 1
    flow = _flow(rows[0])
    comment, speech, ass, srt = flow["comment"], flow["speech"], flow["ass"], flow["srt"]
    assert comment["code"] == speech["code"] == "ok"
    assert "SRT出力保留" in comment["tip"] and "SRT出力失敗" in speech["tip"]
    assert "区間2は拡張ASSなし" in ass["tip"]
    # 5段目の SRT は区間2の音声SRTの失敗を代表に出す（失敗＞保留＞未出力）
    assert srt["code"] == "fail" and srt["tip"] == f"SRT：{srt['label']}" and srt["word"] == srt["label"]


def test_history_comment_list_and_need_views(recorder):
    sids = {name: (name * 32)[:32] for name in ("a", "b", "c", "d", "e", "f")}
    with recorder.engine.begin() as conn:
        # 完了・2区間：1区間目だけにコメント（2区間目は対象なし）。録画前のコメントはどの区間にも入らない。
        _session(conn, sids["a"], comment_state="complete", parts=[_part(0), _part(40)],
                 posted=[BASE - timedelta(minutes=5), BASE + timedelta(minutes=3), BASE + timedelta(minutes=10)])
        # 収集中（録画は確定済み）
        _session(conn, sids["b"], comment_state="active", parts=[_part(0)], posted=[BASE + timedelta(minutes=1)])
        # 収集失敗
        _session(conn, sids["c"], comment_state="failed", parts=[_part(0)])
        # 収集完了・0件
        _session(conn, sids["d"], comment_state="complete", parts=[_part(0)])
        # 同期基準なし（長さ不明）でコメントあり
        _session(conn, sids["e"], comment_state="complete", parts=[_part(0), {"started_at": None, "duration_ms": None}],
                 posted=[BASE + timedelta(minutes=2)])
        # 一部のみ（収集の欠損あり）でコメントあり
        _session(conn, sids["f"], comment_state="partial", parts=[_part(0)], posted=[BASE + timedelta(minutes=2)])

    rows, total = recorder.history(1, 50, None, None)
    assert total == 6
    lists = {row["id"]: row["comment_list"] for row in rows}
    assert lists[sids["a"]] == "assigned,empty"
    assert lists[sids["b"]] == "active"
    assert lists[sids["c"]] == "failed"
    assert lists[sids["d"]] == "empty"
    assert lists[sids["e"]] == "assigned,unsynced"
    assert lists[sids["f"]] == "partial"
    assert all("srt_list" not in row for row in rows)  # コメントSRTの出力状態は一覧に出さない
    cells = {row["id"]: subtitle_matrix(row)[0] for row in rows}
    assert cells[sids["a"]] == {"cls": "ok", "text": "収録済み 1/2（対象なし 1）", "name": "コメント"}
    assert cells[sids["b"]]["cls"] == "run"
    assert cells[sids["c"]]["cls"] == "fail"
    assert cells[sids["d"]]["text"] == "対象なし"
    assert cells[sids["e"]]["text"] == "同期不能 1/2"

    attention = {row["id"] for row in recorder.history(1, 50, None, None, need="attention")[0]}
    active = {row["id"] for row in recorder.history(1, 50, None, None, need="active")[0]}
    assert attention == {sids["c"], sids["e"], sids["f"]}
    assert active == {sids["b"]}
    counts = recorder.history_need_counts(None, None)
    assert counts == {"": 6, "attention": 3, "active": 1}

    # コメントSRTの未出力は「問題あり」「処理中」に含めない。失敗・保留は元データの状態を変えず「問題あり」に含める。
    with recorder.engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.session_id == sids["d"]).values(srt_state="held"))
    attention = {row["id"] for row in recorder.history(1, 50, None, None, need="attention")[0]}
    assert sids["d"] in attention
    assert subtitle_matrix(next(row for row in recorder.history(1, 50, None, None)[0] if row["id"] == sids["d"]))[0]["text"] == "対象なし"


def test_comment_segment_lookup_is_cached_until_inputs_change(recorder, monkeypatch):
    calls: list[int] = []
    original = recorder_module.segments_with_comments

    def counting(rows, clocks):
        calls.append(len(clocks))
        return original(rows, clocks)

    monkeypatch.setattr(recorder_module, "segments_with_comments", counting)
    sid = "a" * 32
    with recorder.engine.begin() as conn:
        # 2区間目にコメントが無いので、覚えていなければ毎回全件を読む
        _session(conn, sid, comment_state="complete", parts=[_part(0), _part(40)], posted=[BASE + timedelta(minutes=3)])
        # 収集中は覚える対象にも読む対象にもしない
        _session(conn, "b" * 32, comment_state="active", parts=[_part(0)], posted=[BASE + timedelta(minutes=1)])

    def listed() -> str:
        return next(row for row in recorder.history(1, 5, None, None)[0] if row["id"] == sid)["comment_list"]

    assert listed() == "assigned,empty"
    assert listed() == "assigned,empty"
    assert len(calls) == 1

    # 同期補正の変更（1区間目のコメントが2区間目へ移る）
    with recorder.engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == f"{sid}_2").values(sync_offset_ms=40 * 60_000))
        conn.execute(segments.update().where(segments.c.id == f"{sid}_1").values(sync_offset_ms=-10 * 60_000))
    assert listed() == "empty,assigned"
    assert listed() == "empty,assigned"
    assert len(calls) == 2

    # ずれ補正の有効・無効
    with recorder.engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == f"{sid}_1").values(timeline_shift_enabled=False))
    listed()
    assert len(calls) == 3

    # 区間の追加
    with recorder.engine.begin() as conn:
        conn.execute(segments.insert().values(
            id=f"{sid}_3", session_id=sid, segment_no=3, state="valid", temporary_path=f"{sid}_3.part",
            **_part(80),
        ))
    assert listed() == "empty,assigned,empty"
    assert len(calls) == 4

    # コメントの追加（件数と最大id）
    with recorder.engine.begin() as conn:
        conn.execute(comments.insert().values(
            session_id=sid, event_id="late", posted_at=_iso(BASE + timedelta(minutes=85)),
            received_at=_iso(BASE + timedelta(minutes=85)), author="viewer", body="late",
        ))
    assert listed() == "empty,assigned,assigned"
    assert listed() == "empty,assigned,assigned"
    assert len(calls) == 5


def test_comment_segment_cache_is_bounded_lru():
    cache = CommentSegmentCache(size=2)
    cache.put(("a",), frozenset())
    cache.put(("b",), frozenset({"b1"}))
    assert cache.get(("a",)) == frozenset()  # 空の結果も「覚えている」
    cache.put(("c",), frozenset({"c1"}))
    assert cache.get(("b",)) is None
    assert cache.get(("a",)) == frozenset()
    assert cache.get(("c",)) == frozenset({"c1"})


def test_unexpected_comment_state_is_shown_and_counted_alike(recorder):
    sid = "u" * 32
    with recorder.engine.begin() as conn:
        _session(conn, sid, comment_state="no_such_state", parts=[_part(0)])
    row = recorder.history(1, 50, None, None)[0][0]
    assert row["comment_list"] == "unknown"
    assert subtitle_matrix(row)[0] == {"cls": "part", "text": "状態不明", "name": "コメント"}
    assert [item["id"] for item in recorder.history(1, 50, None, None, need="attention")[0]] == [sid]
    assert recorder.history_need_counts(None, None)["attention"] == 1
    # NULL は列の制約で保存できないため、「問題あり」のSQLは NULL を扱わない
    with pytest.raises(IntegrityError), recorder.engine.begin() as conn:
        conn.execute(sessions.update().where(sessions.c.id == sid).values(comment_state=None))
