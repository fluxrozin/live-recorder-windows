"""字幕画面の整理（一覧→区間ビューワー、折りたたみツール、拡張ASS表示）の契約。"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import sqlalchemy as sa
from starlette.testclient import TestClient

from live_recorder_windows.database import comments, segments
from live_recorder_windows.extended_ass_render import (
    ExtendedAssMeta,
    ExtendedCommentEvent,
    ExtendedNoteEvent,
    ExtendedSpeechEvent,
    render_extended_ass,
)
from live_recorder_windows.extended_ass_view import filter_events, parse_extended_ass
from live_recorder_windows.files import file_identity
from live_recorder_windows.media import MediaTools
from test_extended_ass_stage2 import SAMPLE_SRT, _make_service, _seed_segment

ASS_SETTINGS = {"speech_font_size": 48, "comment_font_size": 36, "outline_width": 2, "shadow_width": 0, "font_name": "Noto Sans JP"}

TL = "/recordings/" + "a" * 32 + "/timeline"
TLP = "/partials/recordings/" + "a" * 32 + "/timeline"


def _meta(**overrides) -> ExtendedAssMeta:
    values = dict(
        session_id="a" * 32, segment_id="b" * 32, segment_no=1, duration_ms=120_000,
        started_at="2026-12-04T00:00:00+00:00", sync_method="first_write_observed",
        speech_generation="1-1", speech_from_last_good=False,
        samples=[{"cue_id": 3, "start_ms": 4000, "end_ms": 6000}], srt_state="valid",
        sync_offset_ms=250, timeline_shift_enabled=True, timeline_shifts=[], media_write_delta_ms=None,
        received_fallback_count=1, outside_comment_count=0, gap_excluded_comment_count=0, collection_gaps=[],
        result_kind="completed", partial_reasons=[], sample_quality_issues=[],
        models_used={"seg": "pyannote"}, speech_language="ja", speech_device="cpu",
    )
    values.update(overrides)
    return ExtendedAssMeta(**values)


def _render(comment_id: int = 1) -> bytes:
    return render_extended_ass(
        meta=_meta(),
        speech_events=[
            ExtendedSpeechEvent("E0001", 1000, 2000, "前半です", standard_cue_id=1, merge_op="split", speaker_role="target_candidate", speaker_id="T01"),
            ExtendedSpeechEvent("E0002", 2000, 3000, "後半です", standard_cue_id=1, merge_op="split", speaker_role="other", speaker_id="S02", speaker_quality="uncertain"),
            ExtendedSpeechEvent("E0003", 4000, 6000, "サンプル発話", standard_cue_id=3, speaker_role="target_sample", speaker_id="T01"),
            ExtendedSpeechEvent("E0004", 6500, 7000, "うん", merge_op="new", asr_quality="uncertain", overlap=True),
        ],
        note_events=[ExtendedNoteEvent("N0001", 1000, 3000, "前半です後半です", note_kind="orig", standard_cue_id=1)],
        comment_events=[ExtendedCommentEvent("C0001", comment_id, 5000, 8000, "こんにちは 花子", time_basis="received_fallback")],
        width=1920, height=1080, ass_settings=ASS_SETTINGS,
    )


def test_parse_extended_ass_round_trips_renderer_output():
    parsed = parse_extended_ass(_render().decode("utf-8-sig"))
    assert parsed["header"]["result_kind"] == "completed"
    assert parsed["header"]["sync_offset_ms"] == "250"
    assert parsed["header"]["timeline_shift_enabled"] == "true"
    events = parsed["events"]
    speech = [e for e in events if e["kind"] == "speech"]
    assert [e["role"] for e in speech] == ["target_candidate", "other", "target_sample", "unknown"]
    assert speech[0]["op"] == "split" and speech[0]["cue_id"] == 1
    assert speech[1]["speaker_id"] == "S02" and speech[1]["speaker_uncertain"] is True
    assert speech[3]["op"] == "new" and speech[3]["asr_uncertain"] and speech[3]["overlap"] and speech[3]["cue_id"] is None
    # ORIG注記は同じ標準cueの最初の発話に添え、単独行にしない（二重計上しない）
    assert [n["body"] for n in speech[0]["notes"]] == ["前半です後半です"]
    assert not [e for e in events if e["kind"] == "note"]
    comment = next(e for e in events if e["kind"] == "comment")
    assert comment["comment_id"] == 1 and comment["received_fallback"] is True
    assert [e["start_ms"] for e in events] == sorted(e["start_ms"] for e in events)

    assert [e["body"] for e in filter_events(events, speaker="target")] == ["前半です", "サンプル発話"]
    assert [e["body"] for e in filter_events(events, speaker="unknown")] == ["うん"]
    assert [e["kind"] for e in filter_events(events, speaker="comment")] == ["comment"]
    assert [e["body"] for e in filter_events(events, op="edited")] == ["前半です", "後半です", "うん"]
    assert [e["body"] for e in filter_events(events, op="uncertain")] == ["後半です", "うん"]
    assert [e["body"] for e in filter_events(events, query="サンプル")] == ["サンプル発話"]


def test_parse_extended_ass_keeps_orphan_notes_and_skips_malformed_lines():
    text = (
        "[Script Info]\n; result_kind=partial partial_reasons=sample_mismatch\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Comment: 0,0:00:01.00,0:00:02.00,Speech,NOTE,0,0,0,id=N1;cue=9;op=amb,判定不能\n"
        "Dialogue: broken line\n"
        "Dialogue: 1,0:00:03.00,0:00:04.00,Speech,UNK,0,0,0,id=E1;cue=2,本文,カンマ入り\n"
    )
    parsed = parse_extended_ass(text)
    assert parsed["header"]["result_kind"] == "partial"
    assert parsed["header"]["partial_reasons"] == "sample_mismatch"
    kinds = [(e["kind"], e["body"]) for e in parsed["events"]]
    assert kinds == [("note", "判定不能"), ("speech", "本文,カンマ入り")]


def _publish_extended(engine, recording, body: bytes, **extra):
    path = recording / "b_extended.ass"
    path.write_bytes(body)
    vol, fid = file_identity(path)
    values = {
        "ass_kind": "extended", "ass_attempt_kind": "extended",
        "ass_path": str(path), "ass_volume_id": str(vol), "ass_file_id": str(fid),
        "ass_partial": False, "ass_state": "completed",
        "ass_last_good_path": str(path),
        "ass_last_good_at": datetime(2026, 12, 4, 0, 5, tzinfo=UTC).isoformat(),
        **extra,
    }
    with engine.begin() as conn:
        conn.execute(segments.update().where(segments.c.id == "b" * 32).values(**values))
    return path


def test_viewer_extended_view_reads_owned_file_and_filters(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18261)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        client = TestClient(service.app, base_url="http://127.0.0.1:18261")
        seg = "b" * 32

        # 公開版が無い間は拡張ASSへの切替を無効にし、直接開いても理由を示す
        # （切替は両方を置いて hidden で示し、状態欄の部分更新 data-ext-published に合わせて JS が切り替える）
        html = client.get(f"{TL}?seg={seg}").text
        # 表示の切替は「統合タイムライン／拡張ASS」の2つ。種別（コメント・発話）は統合タイムラインの絞り込みの選択肢に置く
        assert '<nav class="seg" aria-label="表示する字幕">' in html
        assert f'<a href="{TL}?seg={seg}" aria-current="page">統合タイムライン</a>' in html
        assert '<select class="select select-sm" id="cue-kind" name="kind" aria-label="種別">' in html
        assert ">すべて</a>" not in html and ">発話</a>" not in html and "「すべて」の表示" not in html
        speech_only = client.get(f"{TL}?seg={seg}&kind=speech").text
        assert '<option value="speech" selected>発話</option>' in speech_only and "条件を解除" in speech_only
        assert '<span class="seg-off" data-ext-nav="off" aria-disabled="true" title="公開済みの拡張ASSはありません">拡張ASS</span>' in html
        assert re.search(r'<a [^>]*data-ext-nav="on"[^>]* hidden>拡張ASS</a>', html)
        assert 'data-ext-published="false"' in client.get(f"{TLP}/status?seg={seg}&part=ext").text
        assert "公開済みの拡張ASSはありません" in client.get(f"{TL}?seg={seg}&view=extended").text

        with engine.begin() as conn:
            comment_id = int(conn.execute(comments.insert().values(
                session_id="a" * 32, event_id="ev-1", body="こんにちは", author="花子", author_id="hanako",
                received_at=datetime(2026, 12, 4, 0, 0, 5, tzinfo=UTC).isoformat(),
            )).inserted_primary_key[0])
        _publish_extended(engine, recording, _render(comment_id))
        html = client.get(f"{TL}?seg={seg}").text
        assert f'<a href="{TL}?seg={seg}&amp;view=extended" data-ext-nav="on">拡張ASS</a>' in html
        assert re.search(r'<span class="seg-off" data-ext-nav="off"[^>]* hidden>', html)
        # 生成直後は状態欄の部分更新だけが届く（ページは再読込しない）。ここが公開ありを伝える
        assert 'data-ext-published="true"' in client.get(f"{TLP}/status?seg={seg}&part=ext").text

        ext = client.get(f"{TL}?seg={seg}&view=extended").text
        assert "時系列（拡張ASS）" in ext
        assert "T01 候補" in ext and "S02 候補" in ext and "T01 サンプル" in ext and "話者不明" in ext
        assert "元の標準cue#1：前半です後半です" in ext
        assert "新規補完" in ext and "認識不確実" in ext and "受信時刻を代用" in ext
        assert "@hanako" in ext
        assert "生成時 <span class=\"num\">250</span> ms" in ext
        # 拡張ASS表示中は補正の入力欄を出さない（ファイル固定値のため）
        assert "data-sync-offset" not in ext and 'id="cue-speaker"' in ext

        target = client.get(f"{TLP}?seg={seg}&view=extended&speaker=target").text
        assert "T01 候補" in target and "S02 候補" not in target and "話者不明" not in target
        edited = client.get(f"{TLP}?seg={seg}&view=extended&op=edited").text
        assert "サンプル発話" not in edited and "うん" in edited

        # 所有世代が一致しない（置換された）ファイルは解析しない
        (recording / "b_extended.ass").unlink()
        (recording / "b_extended.ass").write_bytes(_render(comment_id))
        stale = client.get(f"{TL}?seg={seg}&view=extended").text
        assert "拡張ASSファイルを確認できません" in stale and "前半です" not in stale

        assert client.get(f"{TL}?seg={seg}&view=bogus").status_code == 422
        assert client.get(f"{TL}?seg={'z' * 32}").status_code == 404  # 別の録画の区間・存在しない区間
        assert client.get(f"/subtitles/{seg}").status_code == 404  # 旧URLは転送せずに廃止
        assert client.get(f"{TLP}?seg={seg}&view=extended&speaker=x").status_code == 422
    finally:
        engine.dispose()


def test_extended_event_preview_plays_only_published_event_ranges(tmp_path, monkeypatch):
    service, engine, recording = _make_service(tmp_path, 18264)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        seg = "b" * 32
        path = _publish_extended(engine, recording, _render())
        vol, fid = file_identity(path)
        gen = f"{vol}-{fid}"
        client = TestClient(service.app, base_url="http://127.0.0.1:18264")

        html = client.get(f"{TL}?seg={seg}&view=extended").text
        # 発話行（新規補完を含む）だけに試聴ボタン。コメント行には置かない
        assert html.count("data-ext-event=") == 4
        assert f'data-ext-event="E0004" data-gen="{gen}"' in html
        comment_row = html.split('data-key="c1"', 1)[1].split("</tr>", 1)[0]
        assert "data-speech-preview" not in comment_row

        seen = {"calls": 0}

        def fake_clip(self, source, destination, start_ms, end_ms, timeout):
            seen["calls"] += 1
            seen["range"] = (start_ms, end_ms)
            destination.write_bytes(b"RIFF")
            return destination

        monkeypatch.setattr(MediaTools, "extract_clip", fake_clip)
        base = f"/api/v1/segments/{seg}/ass/events"
        # 分割の後半だけ：前は分割の前半（〜2.0秒）、後ろは次の発話（4.0秒〜）の手前まで
        response = client.get(f"{base}/E0002/preview?generation={gen}")
        assert response.status_code == 200 and response.headers["content-type"] == "audio/wav"
        assert response.headers["cache-control"] == "no-store" and response.headers["accept-ranges"] == "none"
        assert seen["range"] == (2000, 4000)
        # 標準cueを持たない新規補完も、そのイベントの範囲だけを切り出す
        assert client.get(f"{base}/E0004/preview?generation={gen}").status_code == 200
        assert seen["range"] == (6000, 8000)
        calls = seen["calls"]
        assert client.get(f"{base}/E0004/preview?generation={gen}", headers={"Accept": "application/json"}).status_code == 204
        assert seen["calls"] == calls

        assert client.get(f"{base}/E0099/preview?generation={gen}").status_code == 422
        assert client.get(f"{base}/C0001/preview?generation={gen}").status_code == 422
        assert client.get(f"{base}/N0001/preview?generation={gen}").status_code == 422
        assert client.get(f"{base}/E0002/preview").status_code == 422
        stale = client.get(f"{base}/E0002/preview?generation=1-2")
        assert stale.status_code == 409 and "更新されました" in stale.json()["error"]["message"]
        assert client.get(f"/api/v1/segments/{'z' * 32}/ass/events/E0002/preview?generation={gen}").status_code == 404
        assert client.get(f"{base}/E0002/preview?generation={gen}", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403

        # 所有世代が一致しないファイルは解析せず、試聴もしない
        path.unlink()
        path.write_bytes(_render())
        refused = client.get(f"{base}/E0002/preview?generation={gen}")
        assert refused.status_code == 409 and "読み取れません" in refused.json()["error"]["message"]
    finally:
        engine.dispose()


def test_viewer_layout_tools_and_sibling_navigation(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18262)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        with engine.begin() as conn:
            row = dict(conn.execute(sa.select(segments).where(segments.c.id == "b" * 32)).mappings().one())
            row.update(id="c" * 32, segment_no=2, temporary_path=row["temporary_path"] + "2", path=row["path"] + "2", speech_path=None,
                       speech_volume_id=None, speech_file_id=None, transcript_json=None, transcript_generation=None)
            conn.execute(segments.insert().values(**row))
        client = TestClient(service.app, base_url="http://127.0.0.1:18262")
        html = client.get(TL).text  # 区間を指定しなければ最初の区間
        # 録画詳細のタブの中で、同じ録画の区間を切り替える（全体のコメントも選べる）
        assert 'aria-current="page">タイムライン' in html
        assert f'href="{TL}?seg={"c" * 32}">区間2</a>' in html
        assert f'href="{TL}?seg={"b" * 32}" aria-current="page">区間1</a>' in html
        assert f'href="{TL}?seg=all">全体のコメント</a>' in html
        # 補正と拡張ASS作成は折りたたみ（既定は閉じる）
        assert '<details class="tool" data-tool="sync">' in html
        assert 'data-tool="extended-ass" data-sample-panel=' in html
        for part, marker in (("", "status-chips"), ("sync", "sync-basis"), ("ext", "ext-ass-status-box")):
            response = client.get(f"{TLP}/status?seg={'b' * 32}&part={part}")
            assert response.status_code == 200 and marker in response.text
        assert client.get(f"{TLP}/status?seg={'b' * 32}&part=x").status_code == 422
        assert client.get(f"{TLP}/status?seg=all").status_code == 404
        second = client.get(f"{TL}?seg={'c' * 32}").text
        assert f'href="{TL}?seg={"c" * 32}" aria-current="page">区間2</a>' in second
    finally:
        engine.dispose()


def test_recordings_need_filter_regen_actions_and_timeline_links(tmp_path):
    """旧字幕一覧の役割：要対応・処理中の絞り込みは録画一覧、区間ごとの再生成は録画詳細のファイル表。"""
    service, engine, recording = _make_service(tmp_path, 18263)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        client = TestClient(service.app, base_url="http://127.0.0.1:18263")
        row = f'data-session="{"a" * 32}"'
        detail = client.get(f"/recordings/{'a' * 32}").text
        assert f'data-regen-speech="{"b" * 32}"' in detail and f'data-regen-ass="{"b" * 32}"' in detail
        assert f'href="{TL}?seg={"b" * 32}">タイムライン</a>' in detail
        assert client.get("/subtitles").status_code == 404

        assert row not in client.get("/recordings?need=attention").text
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(ass_state="failed"))
        assert row in client.get("/recordings?need=attention").text
        assert row not in client.get("/recordings?need=active").text
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == "b" * 32).values(ass_state="completed", speech_state="running"))
        assert row in client.get("/recordings?need=active").text
        assert client.get("/recordings?need=bogus").status_code == 422
    finally:
        engine.dispose()


def test_ui_page_size_persists_in_app_state_and_applies_across_lists(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18264)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        client = TestClient(service.app, base_url="http://127.0.0.1:18264")
        headers = {"X-CSRF-Token": service.csrf}

        # CSRF 必須・バリデーション
        assert client.put("/api/v1/ui/page-size", json={"page_size": 200}).status_code == 403
        for bad in ({"page_size": 0}, {"page_size": 201}, {"page_size": "200"}, {"page_size": True}, {"page_size": 50, "x": 1}):
            assert client.put("/api/v1/ui/page-size", json=bad, headers=headers).status_code == 422

        # 保存後はURL省略時に200件が既定として効き、明示URL指定は優先される
        res = client.put("/api/v1/ui/page-size", json={"page_size": 200}, headers=headers)
        assert res.status_code == 200 and res.json() == {"page_size": 200}
        assert 'value="200" selected' in client.get("/recordings").text
        assert 'value="200" selected' in client.get(f"{TL}?seg={'b' * 32}").text
        assert 'value="50" selected' in client.get(f"{TL}?seg={'b' * 32}&page_size=50").text
        # API 応答も省略時は保存値を使う
        assert client.get("/api/v1/sessions").json()["page_size"] == 200
        assert client.get("/api/v1/sessions?page_size=50").json()["page_size"] == 50
    finally:
        engine.dispose()
