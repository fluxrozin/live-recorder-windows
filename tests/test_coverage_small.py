"""小規模モジュール (media_ops, streamlink_child, files) の未実行分岐テスト。"""

from __future__ import annotations

import io
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_recorder_windows import files, media_ops, streamlink_child
from live_recorder_windows.database import app_state, broadcasts, open_database, segments, sessions


def _seed_segment(tmp_path: Path):
    engine = open_database(tmp_path / "ops.sqlite3", 5000)
    now = datetime.now(UTC).isoformat()
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"mp4")
    with engine.begin() as conn:
        bid = int(conn.execute(broadcasts.insert().values(
            platform="fixture", external_id="m1", account="demo", title="live",
        )).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id="s1", broadcast_id=bid, started_at=now, ended_at=now,
            recording_state="valid", comment_state="complete", mode="instant",
        ))
        conn.execute(segments.insert().values(
            id="seg1", session_id="s1", state="valid", segment_no=1,
            temporary_path=str(tmp_path / "clip.part"), path=str(video),
            raw_retained=False,
        ))
    return engine, video


def test_media_ops_initial_publish_cleanup_and_reconcile_edge_cases(tmp_path, monkeypatch):
    engine, video = _seed_segment(tmp_path)
    try:
        target = video.with_name("clip_comment.srt")

        # Failure during reserve cleans up the temporary file
        monkeypatch.setattr(
            media_ops,
            "reserve_subtitle_replacement",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("db fail")),
        )
        with pytest.raises(RuntimeError, match="db fail"):
            media_ops.publish_initial_subtitle(engine, "seg1", "srt", target, b"1\n00:00:00,000 --> 00:00:01,000\nhi\n")
        assert list(tmp_path.glob(".subtitle-*.part")) == []
        monkeypatch.undo()

        # 1) Initial publish without DB commit is rolled back by reconcile
        new_id = media_ops.publish_initial_subtitle(engine, "seg1", "srt", target, b"hello")
        assert target.exists()
        assert media_ops.reconcile_subtitle_replacements(engine, session_id="s1") is True
        assert not target.exists()

        # 2) Invalid target parent is held (complete=False)
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        media_ops.reserve_subtitle_replacement(
            engine, "seg1", "srt", other_dir / "clip_comment.srt",
            tmp_path / ".tmp.part", None, new_id, content=b"hello",
        )
        assert media_ops.reconcile_subtitle_replacements(engine, session_id="s1") is False
        with engine.begin() as conn:
            conn.execute(app_state.delete())

        # 3) recorded == new, current == new, parked exists, old is None -> held
        target.write_bytes(b"new-content")
        cur_id = files.file_identity(target)
        parked = media_ops.reserve_subtitle_replacement(
            engine, "seg1", "srt", target, tmp_path / ".t2.part", None, cur_id, content=b"new-content",
        )
        parked.write_bytes(b"stray-parked")
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                srt_volume_id=str(cur_id[0]), srt_file_id=str(cur_id[1]),
            ))
        assert media_ops.reconcile_subtitle_replacements(engine, session_id="s1") is False
        parked.unlink()
        with engine.begin() as conn:
            conn.execute(app_state.delete())

        # 4) recorded == old, current is absent, parked == old -> restored to target
        old_target = video.with_name("clip.ass")
        old_target.write_bytes(b"old-ass")
        old_id = files.file_identity(old_target)
        tmp_new = tmp_path / ".new-ass.part"
        tmp_new.write_bytes(b"new-ass")
        new_ass_id = files.file_identity(tmp_new)
        parked_ass = media_ops.reserve_subtitle_replacement(
            engine, "seg1", "ass", old_target, tmp_new, old_id, new_ass_id, content=b"new-ass",
        )
        files.publish_new(old_target, parked_ass, expected_id=old_id)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(
                ass_path=str(tmp_path / "other.ass"), ass_volume_id=str(old_id[0]), ass_file_id=str(old_id[1]),
            ))
        assert not media_ops.reconcile_subtitle_replacements(engine, session_id="s1")
        assert not old_target.exists() and parked_ass.read_bytes() == b"old-ass" and tmp_new.read_bytes() == b"new-ass"
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "seg1").values(ass_path=str(old_target)))
        assert media_ops.reconcile_subtitle_replacements(engine, session_id="s1") is True
        assert old_target.read_bytes() == b"old-ass"
        assert not tmp_new.exists()

        # 5) recorded == old, current != old and parked is missing -> held
        media_ops.reserve_subtitle_replacement(
            engine, "seg1", "ass", old_target, tmp_path / ".t3.part", old_id, new_ass_id, content=b"new-ass",
        )
        old_target.rename(tmp_path / "moved.ass")
        old_target.write_bytes(b"foreign")
        assert media_ops.reconcile_subtitle_replacements(engine, session_id="s1") is False
        with engine.begin() as conn:
            conn.execute(app_state.delete())

        # 6) recorded matches neither old nor new -> held
        media_ops.reserve_subtitle_replacement(
            engine, "seg1", "ass", old_target, tmp_path / ".t4.part", files.file_identity(old_target), (3, 4), content=b"new-ass",
        )
        assert media_ops.reconcile_subtitle_replacements(engine, session_id="s1") is False
        with engine.begin() as conn:
            conn.execute(app_state.delete())
    finally:
        engine.dispose()


def test_streamlink_child_loopback_fixture_and_tiktok_hooks(monkeypatch):
    # LoopbackAdapter allows matching loopback port
    adapter = streamlink_child.LoopbackAdapter(18888)
    monkeypatch.setattr(
        streamlink_child.HTTPAdapter,
        "send",
        lambda self, req, **kw: ("ok", req.url),
    )
    assert adapter.send(SimpleNamespace(url="http://127.0.0.1:18888/live.m3u8")) == (
        "ok",
        "http://127.0.0.1:18888/live.m3u8",
    )

    # copy_local_fixture copies bytes from HLSStream to stdout.buffer
    out = io.BytesIO()
    monkeypatch.setattr(streamlink_child.sys, "stdout", SimpleNamespace(buffer=out))

    class _FakeHls:
        def __init__(self, _session, _url):
            pass

        def open(self):
            return nullcontext(io.BytesIO(b"fixture-ts-data"))

    monkeypatch.setattr(streamlink_child, "HLSStream", _FakeHls)
    streamlink_child.copy_local_fixture("http://127.0.0.1:18888/playlist.m3u8", 5)
    assert out.getvalue() == b"fixture-ts-data"

    # copy_tiktok: observe_room hook + quality fallback + mismatch + missing quality
    class _FakeSession:
        def __init__(self, *_a, **_k):
            self.http = SimpleNamespace(trust_env=True, headers={}, hooks={"response": []})

        def resolve_url(self, url, follow_redirect=False):
            return "tiktok", _FakePlugin, url

    class _FakeStream:
        def __init__(self, payload: bytes):
            self.payload = payload

        def open(self):
            return nullcontext(io.BytesIO(self.payload))

    class _FakePlugin:
        __module__ = "streamlink.plugins.tiktok"
        id = "stream-1"
        available = {"720p": _FakeStream(b"video-bytes")}
        responses: list = []

        def __init__(self, session, _url):
            self.session = session

        def streams(self):
            for resp in self.responses:
                for hook in self.session.http.hooks["response"]:
                    hook(resp)
            return self.available

    monkeypatch.setattr(streamlink_child, "Streamlink", _FakeSession)

    # Case A: observe_room sees invalid JSON, non-room URL, then valid room payload; 2nd quality matches
    _FakePlugin.responses = [
        SimpleNamespace(url="https://www.tiktok.com/other", json=lambda: {}),
        SimpleNamespace(url="https://www.tiktok.com/api-live/user/room", json=lambda: (_ for _ in ()).throw(ValueError("bad"))),
        SimpleNamespace(
            url="https://www.tiktok.com/api-live/user/room",
            json=lambda: {"statusCode": 0, "data": {"liveRoom": {"roomId": "room-1", "streamId": "stream-1"}}},
        ),
    ]
    out2 = io.BytesIO()
    monkeypatch.setattr(streamlink_child.sys, "stdout", SimpleNamespace(buffer=out2))
    streamlink_child.copy_tiktok(
        "https://www.tiktok.com/@alice/live", "best,720p", 5, stream_id="stream-1", room_id="room-1",
    )
    assert out2.getvalue() == b"video-bytes"

    # Case B: observed_stream mismatches plugin.id
    _FakePlugin.responses = [
        SimpleNamespace(
            url="https://www.tiktok.com/api-live/user/room",
            json=lambda: {"statusCode": 0, "data": {"liveRoom": {"roomId": "room-1", "streamId": "other-stream"}}},
        ),
    ]
    with pytest.raises(ValueError, match="identity mismatch"):
        streamlink_child.copy_tiktok(
            "https://www.tiktok.com/@alice/live", "720p", 5, stream_id="stream-1", room_id="room-1",
        )

    # Case C: available streams do not contain requested quality
    _FakePlugin.responses = [
        SimpleNamespace(
            url="https://www.tiktok.com/api-live/user/room",
            json=lambda: {"statusCode": 1, "data": {}},
        ),
    ]
    with pytest.raises(ValueError, match="No allowed Streamlink quality"):
        streamlink_child.copy_tiktok(
            "https://www.tiktok.com/@alice/live", "best", 5, stream_id="stream-1",
        )


def test_files_identity_and_error_guards(tmp_path):
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_bytes(b"hello")
    dst.write_bytes(b"world!")
    src_id = files.file_identity(src)
    dst_id = files.file_identity(dst)

    assert files.owned_file_size(src, src_id) == 5
    assert files.owned_file_size(src, dst_id) == 0

    with pytest.raises(ValueError, match="入力メディアの所有を確認できません"):
        with files.pin_media_input(src, dst_id):
            pass

    with pytest.raises(ValueError, match="公開前にファイル実体が変更されました"):
        files.publish_new(src, tmp_path / "new.txt", expected_id=dst_id)

    with pytest.raises(ValueError, match="退避先は同一ディレクトリ内の別名"):
        files.replace_owned(src, dst, dst_id, parked_path=src)

    # replace_owned rolls back destination when source_id mismatches
    with pytest.raises(ValueError, match="同一ボリューム上の一時ファイルが必要"):
        files.replace_owned(src, dst, dst_id, source_id=(src_id[0], src_id[1] + 1))
    assert dst.read_bytes() == b"world!"
    assert src.read_bytes() == b"hello"

    with pytest.raises(ValueError, match="移動元と移動先が同じ"):
        files.move_owned(src, src, src_id)

    with pytest.raises(ValueError, match="移動前にファイル実体が変更されました"):
        files.move_owned(src, tmp_path / "moved.txt", dst_id)

    # write_new cleans up temporary file if destination already exists
    with pytest.raises(OSError):
        files.write_new(dst, b"cannot-overwrite")
    assert list(tmp_path.glob(".pending-*")) == []
