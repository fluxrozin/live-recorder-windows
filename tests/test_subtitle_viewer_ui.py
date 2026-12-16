"""字幕画面の整理（一覧→区間ビューワー、折りたたみツール、拡張ASS表示）の契約。"""

from __future__ import annotations

import io
import json
import re
import wave
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from starlette.testclient import TestClient

from live_recorder_windows.database import comments, segments, sessions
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
from live_recorder_windows.subtitles import save_transcript_overlaps
from test_extended_ass_stage2 import SAMPLE_SRT, _make_service, _seed_segment
from test_review_b_fixes import _serve
from test_voice_profiles import _add_streamer
from test_web import wait_for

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


def _render(comment_id: int = 1, **overrides) -> bytes:
    return render_extended_ass(
        meta=_meta(**overrides),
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
    assert [e["body"] for e in filter_events(events, speaker="target_sample")] == ["サンプル発話"]
    assert [e["body"] for e in filter_events(events, speaker="target_candidate")] == ["前半です"]
    assert [e["body"] for e in filter_events(events, speaker="unknown")] == ["うん"]
    assert [e["kind"] for e in filter_events(events, kind="comment")] == ["comment"]
    assert [e["kind"] for e in filter_events(events, kind="speech")] == ["speech", "speech", "speech", "speech"]
    assert [e["body"] for e in filter_events(events, tag="edited")] == ["前半です", "後半です", "うん"]
    assert [e["body"] for e in filter_events(events, tag="split")] == ["前半です", "後半です"]
    assert [e["body"] for e in filter_events(events, tag="new")] == ["うん"]
    assert [e["body"] for e in filter_events(events, tag="standard")] == ["サンプル発話"]
    assert [e["body"] for e in filter_events(events, tag="uncertain")] == ["後半です", "うん"]
    assert [e["body"] for e in filter_events(events, tag="speaker_uncertain")] == ["後半です"]
    assert [e["body"] for e in filter_events(events, tag="asr_uncertain")] == ["うん"]
    assert [e["body"] for e in filter_events(events, tag="overlap")] == ["うん"]
    assert [e["kind"] for e in filter_events(events, tag="received_fallback")] == ["comment"]
    assert filter_events(events, kind="comment", speaker="target") == []
    assert filter_events(events, kind="speech", tag="received_fallback") == []
    assert [e["body"] for e in filter_events(events, query="サンプル")] == ["サンプル発話"]


def test_gap_annotations_are_local_nonplaying_and_keep_milliseconds():
    def gap(job, reason, start=None, end=None):
        return dict(job_kind=job, gap_kind="confirmed", reason=reason, started_at=start, ended_at=end)

    begin, end = "2026-12-04T00:00:00+00:00", "2026-12-04T00:02:00+00:00"
    raw = _render(
        wall_started_at=begin, wall_ended_at=end,
        timeline_shifts=[dict(media_ms=5003, wall_gap_ms=2000, kind="pts_compressed")],
        collection_gaps=[
            gap("recording", "media_gap:segment_no=1:media_ms=1503-2778:track=video:audio=small"),
            gap("recording", "media_gap:segment_no=2:media_ms=500-1200:track=both"),
            gap("recording", "media_gap:segment_no=1:media_ms=119000-121000:track=audio"),
            gap("recording", "recording_reconnect", "2026-12-03T23:59:57+00:00", begin),
            gap("recording", "recording_reconnect:video", end, "2026-12-04T00:02:12+00:00"),
            gap("recording", "recording_reconnect", begin, end),
            gap("comment", "disconnect", "2026-12-04T00:00:08+00:00", "2026-12-04T00:00:11+00:00"),
            gap("comment", "disconnect", "2026-12-04T00:00:05+00:00", "2026-12-04T00:00:06+00:00"),
            gap("comment", "disconnect", begin, None),
            dict(gap("comment", "disconnect", begin, end), gap_kind="boundary_unknown"),
        ],
    ).decode("utf-8-sig")
    assert raw.count(",Speech,GAP,") == 5
    assert all(line.startswith("Comment:") for line in raw.splitlines() if ",Speech,GAP," in line)
    assert len(set(re.findall(r",Speech,GAP,0,0,0,id=(G\d+);", raw))) == 5
    assert [s for s in raw.splitlines() if s.startswith("Dialogue:")] == [
        s for s in _render().decode("utf-8-sig").splitlines() if s.startswith("Dialogue:")
    ]
    events = parse_extended_ass(raw)["events"]
    assert [e["start_ms"] for e in events] == sorted(e["start_ms"] for e in events)
    gaps = filter_events(events, kind="gap")
    assert [(e["gap_type"], e["start_ms"], e["end_ms"], e["duration_ms"]) for e in gaps] == [
        ("before", 0, 0, 3000), ("media", 1503, 2778, 1275), ("shift", 5003, 5003, 2000),
        ("comment", 6250, 9250, 3000), ("after", 120000, 120000, 12000),
    ]
    assert "音声異常の疑い（未確定）" in gaps[1]["body"]
    damaged = parse_extended_ass(raw.replace("end_ms=2778", "end_ms=1700"))["events"]
    assert len(filter_events(damaged, kind="gap")) == 4 and not any(e["kind"] == "note" for e in damaged)
    assert filter_events(events, kind="gap", speaker="target") == []
    assert len(filter_events(events, kind="comment")) == 1
    legacy = "\n".join(s for s in raw.splitlines() if ",Speech,GAP," not in s and not s.startswith("; gap_events="))
    old = filter_events(parse_extended_ass(legacy)["events"], kind="gap")
    assert [(e["gap_type"], e["start_ms"]) for e in old] == [("media", 1503), ("shift", 5003), ("comment", 6250)]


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


def test_srt_delete_requires_csrf_and_current_generation_for_the_selected_kind(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18265)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT, srt_state="unexported",
                      extra_seg={"speech_export_state": "failed"})
        seg = "b" * 32
        path = recording / f"{seg}_speech.srt"
        url = f"/api/v1/segments/{seg}/speech-srt"
        origin = "http://127.0.0.1:18265"
        client = TestClient(service.app, base_url=origin)
        headers = {"X-CSRF-Token": service.csrf, "Origin": origin}

        def generation():
            # SRT の出力・削除は右列の「区間Nのファイル」に置く（2026-12-15 AB-1 lite）
            html = client.get(f"{TLP}/status?seg={seg}&part=files").text
            assert 'data-delete-srt="comment"' not in html
            return re.search(r'data-delete-srt="speech"[^>]*data-generation="([0-9a-f]{64})"', html)[1]

        body = {"generation": generation()}
        assert client.request("DELETE", url, json=body, headers={"Origin": origin}).status_code == 403
        for bad in ({}, {"generation": 1}, {**body, "path": "other.srt"}):
            assert client.request("DELETE", url, json=bad, headers=headers).status_code == 422
        assert client.request("DELETE", url.replace("speech", "comment"), json=body, headers=headers).status_code == 409
        assert path.exists()
        assert client.post(url, json={}, headers=headers).json()["export_state"] == "valid"
        assert client.request("DELETE", url, json=body, headers=headers).status_code == 409
        assert path.exists()
        fresh = {"generation": generation()}
        result = client.request("DELETE", url, json=fresh, headers=headers)
        assert result.json() == {"segment_id": seg, "export_state": "unexported", "removed": True}
        assert not path.exists()
        assert client.request("DELETE", url, json=fresh, headers=headers).status_code == 409
    finally:
        service.voices.stop()
        engine.dispose()


def test_extended_view_shows_the_generation_result_and_work_panel_keeps_only_operations(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18269)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        seg = "b" * 32
        client = TestClient(service.app, base_url="http://127.0.0.1:18269")
        reason = "コメント未収録（収集状態=失敗）"
        path = _publish_extended(engine, recording, render_extended_ass(
            meta=_meta(
                result_kind="partial", partial_reasons=[reason], sample_issues_excluded=True,
                sample_quality_issues=[{"cue_id": 3, "reason": "声の一致度が低い"}],
            ),
            speech_events=[ExtendedSpeechEvent("E0001", 1000, 2000, "本文", standard_cue_id=1, speaker_role="target_candidate", speaker_id="T01")],
            note_events=[], comment_events=[], width=1920, height=1080, ass_settings=ASS_SETTINGS,
        ), ass_partial=True, ass_state="partial", ass_published_snapshot_json=json.dumps({"cue_ids": [3]}))

        viewer = client.get(f"{TL}?seg={seg}&view=extended").text
        summary = viewer.split('class="kv2 ext-summary"')[1].split("</dl>")[0]
        for text in ("<strong>部分版</strong>", "cue#3", "cue#3：声の一致度が低い", reason, "生成時の最新版",
                     '生成時 <span class="num">250</span> ms', "対象話者（T01）", "1 件 · 100.0%", "話者不明"):
            assert text in summary
        assert "T01(n=" not in summary  # 集計行は項目に分けて示す

        # 作業パネルは版の条件と生成結果を繰り返さない
        panel_url = f"{TLP}/status?seg={seg}&part=ext"
        panel = client.get(panel_url).text
        for moved in ("公開済み拡張ASS：", "生成時の最新版", "対象話者（T01）", reason, 'data-ext-result="attempt"'):
            assert moved not in panel
        # 削除は作業パネルではなく右列の「…」に置く
        assert "最新試行：" in panel and "data-delete-extended-ass" not in panel
        assert "data-delete-extended-ass" in client.get(f"{TLP}/status?seg={seg}&part=files").text
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == seg).values(ass_partial=False, ass_state="completed"))
        assert "最新試行：" not in client.get(panel_url).text
        # 公開に至っていない試行は、その入力条件を公開版と別に示す
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.id == seg).values(
                ass_state="failed", ass_error="失敗の理由",
                ass_attempt_snapshot_json=json.dumps({"speech_from_last_good": True, "sync_offset_ms": -40, "cue_ids": [3]}),
            ))
        panel = client.get(panel_url).text
        attempt = panel.split('data-ext-result="attempt"')[1].split("</dl>")[0]
        assert "前回正常版" in attempt and '<span class="num">-40</span> ms' in attempt

        path.unlink()  # 所有を照合できないときは内容を出さず、その旨を示す
        viewer = client.get(f"{TL}?seg={seg}&view=extended").text
        summary = viewer.split('class="kv2 ext-summary"')[1].split("</dl>")[0]
        assert "cue#3" in summary and "生成時の最新版" not in summary and reason not in summary
        assert "拡張ASSファイルを確認できません" in viewer
    finally:
        engine.dispose()


def test_viewer_extended_view_reads_owned_file_and_filters(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18261)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        client = TestClient(service.app, base_url="http://127.0.0.1:18261")
        seg = "b" * 32

        # 公開版が無い間は拡張ASSへの切替を無効にし、直接開いても理由を示す
        # （切替は両方を置いて hidden で示し、状態欄の部分更新 data-ext-published に合わせて JS が切り替える）
        html = client.get(f"{TL}?seg={seg}").text
        # 表示の切替は「標準／拡張」の2つ（アクセス可能名は標準タイムライン／拡張タイムライン）。
        # よく使う条件は件数付きのセグメント、残りの種別・タグは「…」から選ぶ（2026-12-15 AB-1 lite）。
        assert '<nav class="seg seg-view" aria-label="表示する字幕">' in html
        assert f'<a href="{TL}?seg={seg}" aria-current="page" aria-label="標準タイムライン">標準</a>' in html
        assert '<h2 id="cues-title">標準</h2>' in html
        assert '<nav class="seg seg-quick" aria-label="よく使う条件">' in html
        assert re.search(r'aria-current="true">すべて <span class="n num">\d+</span></a>', html)
        assert '<label for="cue-kind">種別</label>' in html and '<select class="select select-sm" id="cue-kind" name="kind">' in html
        speech_only = client.get(f"{TL}?seg={seg}&kind=speech").text
        assert '<option value="speech" selected>発話</option>' in speech_only and "条件を解除" in speech_only
        assert re.search(r'aria-current="true">発話 <span class="n num">\d+</span></a>', speech_only)
        assert '<span class="seg-off" data-ext-nav="off" aria-disabled="true" aria-label="拡張タイムライン" title="公開済みの拡張ASSはありません">拡張</span>' in html
        assert re.search(r'<a [^>]*data-ext-nav="on"[^>]* hidden>拡張</a>', html)
        assert 'data-ext-published="false"' in client.get(f"{TLP}/status?seg={seg}&part=ext").text
        assert "公開済みの拡張ASSはありません" in client.get(f"{TL}?seg={seg}&view=extended").text

        with engine.begin() as conn:
            comment_id = int(conn.execute(comments.insert().values(
                session_id="a" * 32, event_id="ev-1", body="こんにちは", author="花子", author_id="hanako",
                received_at=datetime(2026, 12, 4, 0, 0, 5, tzinfo=UTC).isoformat(),
            )).inserted_primary_key[0])
        _publish_extended(engine, recording, _render(comment_id, collection_gaps=[{
            "job_kind": "recording", "gap_kind": "confirmed", "reason": "media_gap:segment_no=1:media_ms=3200-4567:track=both",
        }]))
        gaps = client.get(f"{TLP}?seg={seg}&view=extended&kind=gap").text
        assert "映像・音声の欠落（1.367秒）" in gaps and "00:00:04.567" in gaps
        assert "data-speech-preview" not in gaps and "こんにちは" not in gaps
        assert "前半です" not in gaps and "発話 4 · コメント 1 · 欠損 1" in gaps
        html = client.get(f"{TL}?seg={seg}").text
        assert f'<a href="{TL}?seg={seg}&amp;view=extended" data-ext-nav="on" aria-label="拡張タイムライン">拡張</a>' in html
        assert re.search(r'<span class="seg-off" data-ext-nav="off"[^>]* hidden>', html)
        # 生成直後は状態欄の部分更新だけが届く（ページは再読込しない）。ここが公開ありを伝える
        assert 'data-ext-published="true"' in client.get(f"{TLP}/status?seg={seg}&part=ext").text

        ext = client.get(f"{TL}?seg={seg}&view=extended").text
        # 補正の操作は標準タイムラインだけ。拡張ASSはファイルの固定値なので出さない
        assert 'class="sync-bar' not in ext and 'class="sync-bar work-only"' in client.get(f"{TL}?seg={seg}").text
        assert '<h2 id="cues-title">拡張</h2>' in ext
        assert "T01 候補" in ext and "S02 候補" in ext and "T01 サンプル" in ext and "話者不明" in ext
        assert "元の標準cue#1：前半です後半です" in ext
        assert "新規補完" in ext and "認識不確実" in ext and "受信時刻を代用" in ext
        assert "@hanako" in ext
        assert "生成時 <span class=\"num\">250</span> ms" in ext
        # 拡張ASS表示中は補正の入力欄を出さず、種別・話者・タグの3軸フィルターを並べる
        assert "data-sync-offset" not in ext and 'id="cue-kind"' in ext and 'id="cue-speaker"' in ext and 'id="cue-tag"' in ext
        assert 'id="cue-op"' not in ext

        target = client.get(f"{TLP}?seg={seg}&view=extended&speaker=target").text
        rows = target.split("<tbody>")[1]  # 時系列の上の要約は絞り込みに依らない
        assert "T01 候補" in rows and "S02 候補" not in rows and "話者不明" not in rows
        edited = client.get(f"{TLP}?seg={seg}&view=extended&tag=edited").text
        assert "サンプル発話" not in edited and "うん" in edited
        only_comments = client.get(f"{TLP}?seg={seg}&view=extended&kind=comment&tag=received_fallback").text
        assert "こんにちは" in only_comments and "前半です" not in only_comments
        empty_and = client.get(f"{TLP}?seg={seg}&view=extended&kind=comment&speaker=target").text
        assert "条件に一致するイベントはありません" in empty_and

        # 拡張ASS表示でも「条件を解除」は本文検索の直後（spacerより前）に出る
        ext_filtered = client.get(f"{TL}?seg={seg}&view=extended&speaker=target_sample").text
        ext_bar = re.search(r'<form class="toolbar filters viewer-filter".*?</form>', ext_filtered, re.S)
        assert ext_bar is not None
        assert ext_bar.group(0).index('id="cue-q"') < ext_bar.group(0).index("条件を解除") < ext_bar.group(0).index('<span class="spacer"></span>')
        assert "speaker=target_sample" in ext_filtered

        # 所有世代が一致しない（置換された）ファイルは解析しない
        (recording / "b_extended.ass").unlink()
        (recording / "b_extended.ass").write_bytes(_render(comment_id))
        stale = client.get(f"{TL}?seg={seg}&view=extended").text
        assert "拡張ASSファイルを確認できません" in stale and "前半です" not in stale

        assert client.get(f"{TL}?seg={seg}&view=bogus").status_code == 422
        assert client.get(f"{TL}?seg={'z' * 32}").status_code == 404  # 別の録画の区間・存在しない区間
        assert client.get(f"/subtitles/{seg}").status_code == 404  # 旧URLは転送せずに廃止
        assert client.get(f"{TLP}?seg={seg}&view=extended&speaker=x").status_code == 422
        assert client.get(f"{TLP}?seg={seg}&view=extended&speaker=comment").status_code == 422
        assert client.get(f"{TLP}?seg={seg}&view=extended&tag=bogus").status_code == 422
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


def test_single_segment_can_switch_to_all_comments_and_back(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18262)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        client = TestClient(service.app, base_url="http://127.0.0.1:18262")
        segment = f"{TL}?seg={'b' * 32}"
        for url in (TL, segment):
            html = client.get(url).text
            assert f'href="{TL}?seg=all">全体のコメント</a>' in html
            assert f'href="{segment}" aria-current="page">区間1</a>' in html
        original = client.get(f"{TL}?seg=all").text
        assert f'href="{TL}?seg=all" aria-current="page">全体のコメント</a>' in original
        assert f'href="{segment}">区間1</a>' in original
        assert 'aria-label="コメントの絞り込み"' in original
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
        assert 'class="is-gap"' not in html
        # 録画詳細のタブの中で、同じ録画の区間を切り替える（全体のコメントも選べる）
        assert 'aria-current="page">タイムライン' in html
        assert f'href="{TL}?seg={"c" * 32}">区間2</a>' in html
        assert f'href="{TL}?seg={"b" * 32}" aria-current="page">区間1</a>' in html
        assert f'href="{TL}?seg=all">全体のコメント</a>' in html
        # 既定は閲覧。時刻補正のバー（1行・折りたたまない）と作業パネルは作業モードだけに出す。
        # 右列は閲覧では選んだ行の詳細と区間のファイル（2026-12-15 AB-1 lite）
        assert 'data-viewer-mode="browse" aria-pressed="true"' in html
        assert '<form class="sync-bar work-only" id="sync-form-' in html and 'data-tool="sync"' not in html
        assert 'class="card insp work-panel work-only" data-sample-panel=' in html
        assert 'class="card insp insp-browse"' in html and "data-row-detail" in html and 'data-region="subtitle-files"' in html
        assert 'data-insp-toggle aria-expanded="false" aria-controls="insp-' in html
        assert 'data-work-tab="ass"' in html and 'data-work-tab="voice"' in html
        assert 'data-sample-list="ass"' in html and 'data-sample-list="voice"' in html
        # 発話行のチェックは作業モードの列だけ。コメント行には置かない
        assert html.count('<input type="checkbox" data-sample-toggle=') == 6
        # タイムバーは位置の移動だけで、再生はしない
        assert f'href="{TL}?seg={"b" * 32}&amp;page_size=100&amp;at=1000#at"' in html
        assert "<video" not in html
        for part, marker in (("", "status-chips"), ("sync", "sync-basis"), ("ext", "ext-ass-status-box"),
                             ("voice", "voice-box"), ("candidates", "voice-box"), ("files", "filegrid")):
            response = client.get(f"{TLP}/status?seg={'b' * 32}&part={part}")
            assert response.status_code == 200 and marker in response.text
        assert client.get(f"{TLP}/status?seg={'b' * 32}&part=x").status_code == 422
        assert client.get(f"{TLP}/status?seg=all").status_code == 404
        second = client.get(f"{TL}?seg={'c' * 32}").text
        assert f'href="{TL}?seg={"c" * 32}" aria-current="page">区間2</a>' in second
    finally:
        engine.dispose()


def test_unified_timeline_offers_no_checkbox_for_cues_attributed_only_to_other_speakers(tmp_path):
    """別話者（S0x）の推定は拡張ASSにだけあるため、現在の発話と同じ世代の公開版からだけ使う。"""
    service, engine, recording = _make_service(tmp_path, 18265)
    try:
        _, generation, _ = _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        seg = "b" * 32
        client = TestClient(service.app, base_url="http://127.0.0.1:18265")
        events = [
            ExtendedSpeechEvent("E0001", 1000, 3000, "重なる発話A", standard_cue_id=1, speaker_role="other", speaker_id="S01"),
            # 分割の片側が対象話者の cue は候補に残す
            ExtendedSpeechEvent("E0002", 4000, 5000, "前", standard_cue_id=3, merge_op="split", speaker_role="other", speaker_id="S01"),
            ExtendedSpeechEvent("E0003", 5000, 6000, "後", standard_cue_id=3, merge_op="split", speaker_role="target_candidate", speaker_id="T01"),
        ]

        def publish(speech_generation):
            _publish_extended(engine, recording, render_extended_ass(
                meta=_meta(speech_generation=speech_generation), speech_events=events, note_events=[], comment_events=[],
                width=1920, height=1080, ass_settings=ASS_SETTINGS,
            ))

        def pickable(html):
            return re.findall(r'<input type="checkbox" data-sample-toggle="b{32}" data-cue="(\d+)"', html)

        publish(generation)
        html = client.get(f"{TL}?seg={seg}").text
        assert pickable(html) == ["2", "3", "4", "5", "6"]
        assert "別の話者（S01）" in html and 'class="other"' in html
        assert "このバーはマウス操作用です" in html

        # 別の世代の拡張ASSは cue 番号が対応しないため使わない
        publish("1-1")
        html = client.get(f"{TL}?seg={seg}").text
        assert pickable(html) == ["1", "2", "3", "4", "5", "6"] and "別の話者（" not in html
    finally:
        engine.dispose()


def test_gap_jump_keeps_unsaved_preview_after_interactive_change(tmp_path, browser_port):
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import expect, sync_playwright

    from live_recorder_windows.retry_budget import record_gap

    service, engine, recording = _make_service(tmp_path, browser_port)
    _seed_segment(engine, recording, srt_text=SAMPLE_SRT, extra_seg={
        "timeline_shifts_json": '[{"media_ms":5000,"wall_gap_ms":2300,"kind":"pts_compressed"}]',
        "timeline_shift_enabled": True,
    })
    record_gap(engine, session_id="a" * 32, job_kind="recording", gap_kind="confirmed",
               reason="media_gap:segment_no=1:media_ms=18000-23000:track=video",
               started_at="2026-12-04T00:00:18+00:00", ended_at="2026-12-04T00:00:23+00:00")
    server, thread = _serve(service)
    try:
        with sync_playwright() as p:
            for options in ({"channel": "chrome"}, {"channel": "msedge"}, {}):
                try:
                    browser = p.chromium.launch(**options)
                    break
                except Exception:
                    continue
            else:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                page.set_default_timeout(6000)
                page.goto(f"http://127.0.0.1:{browser_port}{TL}?seg={'b' * 32}&page_size=50")
                page.locator('[data-viewer-mode="work"]').click()
                # 時刻補正は作業モードの1行のバー。時間の飛びの補正は「…」の中（2026-12-15 AB-1 lite）
                page.locator("[data-sync-offset]").fill("-1200")
                page.locator(".sync-more > summary").click()
                page.locator("[data-use-timeline-shifts] + .track").click()
                page.locator("[data-preview-offset]").click()
                status = page.locator('[data-region="subtitle-status"]')
                expect(status).to_have_attribute("data-src", re.compile("use_timeline_shifts=0"))
                gaps = page.locator("tr.is-gap")
                expect(gaps).to_have_count(2)
                link = gaps.filter(has_text="映像の欠落").locator("a")
                expect(link).to_have_attribute("href", re.compile("use_timeline_shifts=0"))
                preview_params = parse_qs(urlsplit(link.get_attribute("href")).query)
                link.focus()
                record_gap(engine, session_id="a" * 32, job_kind="recording", gap_kind="confirmed",
                           reason="media_gap:segment_no=1:media_ms=38000-40000:track=audio",
                           started_at="2026-12-04T00:00:38+00:00", ended_at="2026-12-04T00:00:40+00:00")
                service.events.notify("history")
                expect(gaps).to_have_count(3)
                expect(link).to_be_focused()
                page.keyboard.press("Enter")
                page.wait_for_url("**#at")
                params = parse_qs(urlsplit(page.url).query)
                assert params == preview_params
                assert params == {"seg": ["b" * 32], "page_size": ["50"], "at": ["13000"],
                                  "sync_offset_ms": ["-1200"], "use_timeline_shifts": ["0"]}
                expect(page.locator("[data-sync-offset]")).to_have_value("-1200")
                expect(page.locator("[data-use-timeline-shifts]")).not_to_be_checked()
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()


def test_work_panel_puts_each_exclusion_reason_on_its_sample_card(tmp_path, browser_port):
    from playwright.sync_api import expect, sync_playwright

    service, engine, recording = _make_service(tmp_path, browser_port)
    _, generation, _ = _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
    _publish_extended(engine, recording, render_extended_ass(
        meta=_meta(
            speech_generation=generation, sample_issues_excluded=True,
            sample_quality_issues=[
                {"cue_id": 3, "reason": "声の変化; 混線が疑われます"},
                {"cue_id": 4, "segment_no": 2, "reason": "別区間の理由"},
            ],
        ),
        speech_events=[ExtendedSpeechEvent("E0001", 1000, 2000, "本文", standard_cue_id=1, speaker_role="target_candidate", speaker_id="T01")],
        note_events=[], comment_events=[], width=1920, height=1080, ass_settings=ASS_SETTINGS,
    ), ass_attempt_snapshot_json=json.dumps({"speech_generation": generation, "cue_ids": [3]}))
    server, thread = _serve(service)
    try:
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in ({"channel": "chrome", "args": ["--no-sandbox"]}, {"channel": "msedge", "args": ["--no-sandbox"]}, {}):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                errors: list[str] = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(f"http://127.0.0.1:{browser_port}{TL}?seg={'b' * 32}")
                page.locator('[data-viewer-mode="work"]').click()
                card = page.locator('[data-sample-list="ass"] [data-sample-cue="3"]')
                expect(card.locator(".sample-issue")).to_have_text("公開版で除外：声の変化; 混線が疑われます")
                expect(page.locator('[data-sample-list="voice"] .sample-issue')).to_have_count(0)
                expect(page.locator("[data-region='subtitle-ext-status']")).not_to_contain_text("別区間の理由")
                page.goto(f"http://127.0.0.1:{browser_port}{TL}?seg={'b' * 32}&view=extended")
                expect(page.locator(".ext-summary")).to_contain_text("区間2 cue#4：別区間の理由")

                assert errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()


def test_work_panel_tabs_choose_cues_independently_and_register_only_heard_ones(tmp_path, browser_port, monkeypatch):
    """発話の候補は2つの用途で共通だが、使うかどうかはタブごとに選ぶ。登録は試聴した発話だけ。"""
    from playwright.sync_api import expect, sync_playwright

    service, engine, recording = _make_service(tmp_path, browser_port)
    _, generation, _ = _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
    streamer_id = _add_streamer(engine)
    monkeypatch.setattr(service.models, "is_ready", lambda name: True)
    created = TestClient(service.app, base_url=f"http://127.0.0.1:{browser_port}").post(
        "/api/v1/voice-profiles", json={"streamer_id": streamer_id}, headers={"X-CSRF-Token": service.csrf},
    )
    assert created.status_code == 201
    sound = io.BytesIO()
    with wave.open(sound, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8_000)
        writer.writeframes(bytes(8_000 * 4))
    seg = "b" * 32
    assert save_transcript_overlaps(engine, seg, generation, {1: 0.51, 3: 0.45}, "timeline_overlap_ratio")
    assert save_transcript_overlaps(engine, seg, generation, {3: 0.72}, "clip_overlap_ratio")
    server, thread = _serve(service)
    try:
        with sync_playwright() as p:
            browser = None
            for launch_kwargs in ({"channel": "chrome", "args": ["--no-sandbox"]}, {"channel": "msedge", "args": ["--no-sandbox"]}, {}):
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page()
                errors: list[str] = []
                posted = {}
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.route("**/preview?*", lambda route: route.fulfill(body=sound.getvalue(), content_type="audio/wav"))

                def capture(route):
                    name = route.request.url.rsplit("/", 1)[-1]
                    posted[name] = route.request.post_data_json
                    route.fulfill(json={"accepted": [], "rejected": []})

                page.route(f"**/api/v1/segments/{seg}/voice-samples", capture)
                page.route(f"**/api/v1/segments/{seg}/ass", capture)
                page.goto(f"http://127.0.0.1:{browser_port}{TL}?seg={seg}", wait_until="domcontentloaded")

                def row(cue):

                    return page.locator(f'.table-cues input[data-sample-toggle][data-cue="{cue}"]')
                def use(tab, cue):
                    return page.locator(f'[data-sample-list="{tab}"] input[data-use-toggle="{tab}"][data-cue="{cue}"]')
                def count(tab):
                    return page.locator(f'[data-tab-count="{tab}"]')
                register = page.locator("[data-voice-register]")

                expect(row(3)).to_be_hidden()
                page.get_by_role("button", name="作業", exact=True).click()
                row(3).check()
                row(4).check()
                expect(count("ass")).to_have_text("2")
                # 表を通らずに作業パネルへ移り、最後にチェックした行へ戻れる
                page.locator("[data-work-skip]").press("Enter")
                expect(page.locator('[data-work-tab="ass"]')).to_be_focused()
                page.locator("[data-work-return]").press("Enter")
                expect(row(4)).to_be_focused()
                expect(page.locator('[data-sample-list="ass"] [data-sample-remove="4"]')).to_have_attribute("aria-label", "候補 区間1 cue#4 を取り消し")
                expect(page.locator('[data-sample-list="ass"] [data-sample-cue="3"]')).not_to_contain_text("未試聴")
                expect(page.locator('[data-sample-list="ass"] [data-sample-cue="3"]')).not_to_contain_text("試聴済み")
                expect(count("voice")).to_have_text("0")
                expect(page.locator('[data-sample-list="voice"] [data-sample-cue]')).to_have_count(0)

                # プロファイル登録タブへ移ると、タイムラインのチェックも独立した選択状態（最初は空）へ切り替わる
                page.locator('[data-work-tab="voice"]').click()
                expect(row(3)).not_to_be_checked()
                expect(row(4)).not_to_be_checked()
                row(1).check()
                row(3).check()
                expect(count("voice")).to_have_text("2")
                expect(count("ass")).to_have_text("2")
                expect(register).to_be_disabled()
                expect(page.locator('[data-sample-list="voice"] [data-sample-cue="1"]')).to_contain_text("未試聴")
                expect(page.locator('[data-sample-list="voice"] [data-sample-cue="1"]')).to_contain_text("自動・区間全体：声の混線の疑い（51%）")
                expect(page.locator('[data-sample-list="voice"] [data-sample-cue="3"]')).to_contain_text("手動・発話別：声の混線の疑い（72%）")

                # プロファイル登録タブで cue#3 のチェックを外しても拡張ASS用タブの cue#3 は消えない
                row(3).uncheck()
                expect(count("voice")).to_have_text("1")
                expect(count("ass")).to_have_text("2")
                row(3).check()
                expect(count("voice")).to_have_text("2")

                page.locator('[data-sample-list="voice"] [data-speech-preview][data-cue="1"]').click()
                # 登録の条件（試聴済みだけ）はボタンの件数で示す。アクセス可能名は節の名前のまま
                expect(register).to_have_text("1件を配信者Aに登録")
                expect(register).to_have_attribute("aria-label", "選択中のサンプルを配信者プロファイルに登録")
                expect(page.locator('[data-sample-list="voice"] [data-sample-cue="1"]')).to_contain_text("試聴済み")
                expect(page.locator('.table-cues tr[data-key="s1"]')).not_to_contain_text("試聴済み")
                register.click()
                expect(page.locator("#vc-body")).to_contain_text("配信者A")
                page.get_by_role("button", name="確認して登録する").click()
                # 登録ボタンが使えなくなってもフォーカスは作業パネルに残る
                expect(page.locator('[data-work-tab="voice"]')).to_be_focused()

                # 「すべて外す」も開いているタブだけを外し、もう一方のタブには影響しない
                page.locator('[data-work-pane="voice"] [data-sample-clear]').click()
                expect(count("voice")).to_have_text("0")
                expect(count("ass")).to_have_text("2")
                expect(row(1)).not_to_be_checked()
                expect(row(3)).not_to_be_checked()

                # 拡張ASS用タブへ戻すと、タイムラインのチェックも拡張ASS用の選択（cue#3・cue#4）へ同期する
                page.locator('[data-work-tab="ass"]').click()
                expect(row(3)).to_be_checked()
                expect(row(4)).to_be_checked()
                expect(row(1)).not_to_be_checked()
                expect(page.locator('[data-sample-list="ass"] [data-sample-cue="1"]')).to_have_count(0)
                # パネル側でチェックを外すとカードが消え、タイムライン側のチェックも即座に外れる
                use("ass", 4).click()
                expect(use("ass", 4)).to_have_count(0)
                expect(count("ass")).to_have_text("1")
                expect(row(4)).not_to_be_checked()
                expect(count("voice")).to_have_text("0")
                page.locator("[data-generate-extended-ass]").first.click()
                wait_for(lambda: len(posted) == 2, 5, "requests were not sent")
                assert posted["voice-samples"] == {
                    "profile_id": created.json()["id"], "speech_generation": generation, "cue_ids": [1],
                }
                assert posted["ass"]["samples"] == [{"segment_id": seg, "cue_id": 3, "speech_generation": generation}]

                # 登録先を別の配信者に変更したら、登録用の選択だけを外す。
                page.locator('[data-work-tab="voice"]').click()
                row(1).check()
                expect(count("voice")).to_have_text("1")
                page.reload()
                expect(count("voice")).to_have_text("1")
                service.voices.unlink(streamer_id)
                service.voices.create("配信者B", streamer_id)
                expect(page.locator("[data-voice-profile]")).to_contain_text("配信者B", timeout=10_000)
                expect(count("voice")).to_have_text("0")
                expect(count("ass")).to_have_text("1")
                expect(register).to_be_disabled()
                expect(page.locator("[data-sample-warnings]")).to_contain_text("登録先")
                assert errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(5)
        service.voices.stop()
        engine.dispose()

def test_recordings_need_filter_regen_actions_and_timeline_links(tmp_path):
    """旧字幕一覧の役割：問題あり・処理中の絞り込みは録画一覧、区間ごとの再生成は録画詳細のファイル表。"""
    service, engine, recording = _make_service(tmp_path, 18263)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        client = TestClient(service.app, base_url="http://127.0.0.1:18263")
        row = f'data-session="{"a" * 32}"'
        detail = client.get(f"/recordings/{'a' * 32}").text
        assert f'data-regen-speech="{"b" * 32}"' in detail and f'data-regen-ass="{"b" * 32}"' in detail
        assert f'href="{TL}?seg={"b" * 32}" aria-label="区間1のタイムラインを開く">タイムライン</a>' in detail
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


def test_timeline_kind_and_tag_filters_are_split_and_combined_with_and(tmp_path, monkeypatch):
    """標準タイムラインの種別（3択）とタグ（全データタグ網羅）の分離およびAND絞り込み。"""
    service, engine, recording = _make_service(tmp_path, 18265)
    try:
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
        seg_id = "b" * 32
        # 各種タグを持つ発話cue群とコメント群を仕込む
        cues = [
            # cue#1: サンプル向き (4秒・非重複・別話者なし)
            {"index": 1, "start_ms": 1_000, "end_ms": 5_000, "text": "きれいな単独発話です"},
            # cue#2: 低確信 + 時刻未対応 + 無音の疑い + 異常あり
            {
                "index": 2, "start_ms": 6_000, "end_ms": 8_000, "text": "聞き直しが必要な発話",
                "avg_logprob": -1.5, "timing_source": "segment", "no_speech_prob": 0.9, "quality_flags": ["repeat_cue"],
            },
            # cue#3: 極短 (1.0秒) + 声の混線の疑い
            {"index": 3, "start_ms": 9_000, "end_ms": 10_000, "text": "うん"},
            # cue#4: 30秒超 (32秒)
            {"index": 4, "start_ms": 12_000, "end_ms": 44_000, "text": "とても長い発話です"},
            # cue#5 & cue#6: 他発話と重複 (46s-51s と 49s-53s)
            {"index": 5, "start_ms": 46_000, "end_ms": 51_000, "text": "重なる発話A"},
            {"index": 6, "start_ms": 49_000, "end_ms": 53_000, "text": "重なる発話B"},
            # cue#7: 公開済み拡張ASSで別話者(S02)のみ帰属 -> サンプル向きには入らない
            {"index": 7, "start_ms": 55_000, "end_ms": 60_000, "text": "別話者の単独発話です"},
            # cue#8: 5秒・時刻非重複だが重なり分析で高重なり(50%) -> サンプル向きから外れる
            {"index": 8, "start_ms": 62_000, "end_ms": 67_000, "text": "重なりが多い発話です", "overlap_ratio": 0.50},
        ]
        # 10s地点に20秒の壁時計ギャップを置いて in_gap コメントも作る
        shifts_json = json.dumps([{"media_ms": 10_000, "wall_gap_ms": 20_000, "kind": "pts_compressed"}])
        with engine.begin() as conn:
            conn.execute(
                segments.update().where(segments.c.id == seg_id).values(
                    transcript_json=json.dumps(cues, ensure_ascii=False),
                    transcript_generation="1-1",
                    speech_cue_count=len(cues), srt_state="unexported", speech_export_state="unexported",
                    timeline_shifts_json=shifts_json,
                    timeline_shift_enabled=True,
                )
            )
            conn.execute(comments.insert().values([
                # 通常のコメント (media 2s)
                {
                    "session_id": "a" * 32, "event_id": "ev-normal", "author": "alice", "author_name": "アリス",
                    "body": "通常コメント", "posted_at": "2026-12-04T00:00:02+00:00", "received_at": "2026-12-04T00:00:02+00:00",
                },
                # 受信時刻代用 (posted_at なし, media 4s)
                {
                    "session_id": "a" * 32, "event_id": "ev-received", "author": "bob", "author_name": "ボブ",
                    "body": "受信代用コメント", "posted_at": None, "received_at": "2026-12-04T00:00:04+00:00",
                },
                # 欠落区間内 (wall 15s -> gap [10s, 30s))
                {
                    "session_id": "a" * 32, "event_id": "ev-gap", "author": "carol", "author_name": "キャロル",
                    "body": "欠落区間コメント", "posted_at": "2026-12-04T00:00:15+00:00", "received_at": "2026-12-04T00:00:15+00:00",
                },
                # 媒体範囲外 (開始より前, -5s)
                {
                    "session_id": "a" * 32, "event_id": "ev-outside", "author": "dave", "author_name": "デイブ",
                    "body": "範囲外コメント", "posted_at": "2026-12-03T23:59:55+00:00", "received_at": "2026-12-03T23:59:55+00:00",
                },
            ]))
        # cue#7 だけ別話者(S02)とする公開済み拡張ASSを配置
        ext_body = render_extended_ass(
            meta=_meta(speech_generation="1-1"),
            speech_events=[
                ExtendedSpeechEvent("E0001", 55_000, 60_000, "別話者の単独発話です", standard_cue_id=7, speaker_role="other", speaker_id="S02"),
            ],
            note_events=[], comment_events=[], width=1920, height=1080, ass_settings=ASS_SETTINGS,
        )
        _publish_extended(engine, recording, ext_body)
        # 経路の記録がない値にも注意を表示し、経路は推定しない
        streamer_id = _add_streamer(engine)
        monkeypatch.setattr(service.models, "is_ready", lambda name: True)
        client = TestClient(service.app, base_url="http://127.0.0.1:18265")
        created = client.post("/api/v1/voice-profiles", json={"streamer_id": streamer_id}, headers={"X-CSRF-Token": service.csrf})
        assert created.status_code == 201
        monkeypatch.setattr(
            service.voices, "overlap_state",
            lambda segment_id, generation: {"state": "done", "ratios": {3: 0.72, 8: 0.50}},
        )

        # 種別は3択だけ、旧種別値は422、不正なタグも422
        assert client.get(f"{TL}?seg={seg_id}&kind=sample_recommended").status_code == 422
        assert client.get(f"{TL}?seg={seg_id}&kind=review").status_code == 422
        assert client.get(f"{TL}?seg={seg_id}&tag=bogus").status_code == 422

        page_html = client.get(f"{TL}?seg={seg_id}").text
        kind_select = re.search(r'<select[^>]*id="cue-kind"[^>]*>(.*?)</select>', page_html, re.S)
        assert kind_select is not None
        assert re.findall(r'value="([^"]+)"', kind_select.group(1)) == ["all", "comment", "speech", "gap"]
        tag_select = re.search(r'<select[^>]*id="cue-tag"[^>]*>(.*?)</select>', page_html, re.S)
        assert tag_select is not None
        assert "sample_recommended" in tag_select.group(1) and "low_confidence" in tag_select.group(1) and "in_gap" in tag_select.group(1)

        def bodies(params: str) -> str:
            res = client.get(f"{TLP}?seg={seg_id}&{params}")
            assert res.status_code == 200
            return res.text

        # 各発話タグの絞り込み（別話者cue#7・重なり分析で高重なりのcue#8はサンプル向きに含まれない）
        rec_html = bodies("tag=sample_recommended")
        assert "きれいな単独発話です" in rec_html
        assert "別話者の単独発話です" not in rec_html
        assert "重なりが多い発話です" not in rec_html
        assert "通常コメント" not in rec_html
        # cue#8 の本文列に「声の混線の疑い（50%）」が付き、種別列には「サンプル向き」も「声の混線」も付かない
        cue8_row = re.search(r'<tr data-key="s8".*?</tr>', bodies("kind=speech"), re.S)
        assert cue8_row is not None
        cue8_cells = re.findall(r"<td\b.*?</td>", cue8_row.group(0), re.S)
        assert len(cue8_cells) == 4
        assert "声の混線" not in cue8_cells[2] and "サンプル向き" not in cue8_cells[2]
        assert "経路不明：声の混線の疑い（50%）" in cue8_cells[3]

        for review_tag in ("review", "low_confidence", "unaligned", "no_speech", "anomaly"):
            html = bodies(f"tag={review_tag}")
            assert "聞き直しが必要な発話" in html
            assert "きれいな単独発話です" not in html

        assert "別話者の単独発話です" in bodies("tag=other_speaker")
        assert "きれいな単独発話です" not in bodies("tag=other_speaker")

        blocked_html = bodies("tag=voice_blocked")
        assert "cue#3" in blocked_html and "cue#1" not in blocked_html

        assert "とても長い発話です" in bodies("tag=too_long") and "きれいな単独発話です" not in bodies("tag=too_long")
        assert "cue#3" in bodies("tag=short") and "cue#1" not in bodies("tag=short")
        ovl_html = bodies("tag=overlaps")
        assert "重なる発話A" in ovl_html and "重なる発話B" in ovl_html and "きれいな単独発話です" not in ovl_html

        # 各コメントタグの絞り込み
        gap_html = bodies("tag=in_gap")
        assert "欠落区間コメント" in gap_html and "範囲外コメント" not in gap_html and "通常コメント" not in gap_html
        rcv_html = bodies("tag=used_received")
        assert "受信代用コメント" in rcv_html and "通常コメント" not in rcv_html
        out_html = bodies("tag=outside")
        assert "範囲外コメント" in out_html and "欠落区間コメント" not in out_html and "通常コメント" not in out_html

        # AND 条件：コメント＋発話タグ、発話＋コメントタグは0件。発話＋発話タグは一致。
        assert "条件に一致する字幕はありません" in bodies("kind=comment&tag=low_confidence")
        assert "条件に一致する字幕はありません" in bodies("kind=speech&tag=in_gap")
        assert "聞き直しが必要な発話" in bodies("kind=speech&tag=low_confidence")

        # タグのみ指定時も「条件を解除」が本文検索の直後（spacerより前）に出て、部分更新URL(data-src)に tag が反映される
        filtered_page = client.get(f"{TL}?seg={seg_id}&tag=low_confidence").text
        toolbar = re.search(r'<form class="toolbar filters viewer-filter".*?</form>', filtered_page, re.S)
        assert toolbar is not None
        bar_html = toolbar.group(0)
        assert bar_html.index('id="cue-q"') < bar_html.index("条件を解除") < bar_html.index('<span class="spacer"></span>')
        assert "tag=low_confidence" in filtered_page

        # 件数は絞り込み前の区間内コメントと確定発話に付き、未出力の両SRTには付かない。
        for url in (
            f"{TL}?seg={seg_id}",
            f"{TL}?seg={seg_id}&kind=speech",
            f"{TL}?seg={seg_id}&view=extended",
            f"{TLP}/status?seg={seg_id}",
        ):
            status_html = client.get(url).text
            # 状態の印は1列（区間の切替と同じ行の右）。収録済みは色だけで示し、それ以外は語を添える（2026-12-15 AB-1 lite）
            groups = re.findall(r'<ul class="status-chips".*?</ul>', status_html, re.S)
            assert len(groups) == 1
            chips = " ".join(re.sub(r"<[^>]+>", " ", groups[0]).split())
            assert chips.startswith(
                "コメント 2 （収録済み） 発話 8 （文字起こし：収録済み） コメントSRT 未出力 （未出力） 音声SRT 未出力 （未出力） 拡張ASS"
            ), url
            assert groups[0].count('<li class="pill ok"') == 2

    finally:
        service.voices.stop()
        engine.dispose()


def test_recordings_and_home_label_sources_independently_of_srt_output(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18265)
    try:
        sid = "a" * 32
        _seed_segment(engine, recording, srt_state="unexported", srt_text=SAMPLE_SRT)
        with engine.begin() as conn:
            conn.execute(comments.insert().values(
                session_id=sid, event_id="c1", author="viewer", body="test", received_at="2026-12-04T00:00:01+00:00",
            ))
        client = TestClient(service.app, base_url="http://127.0.0.1:18265")
        for url in ("/recordings", "/partials/recordings", "/", "/partials/dashboard/history"):
            page = client.get(url).text
            row = page.split(f'data-session="{sid}"', 1)[1].split("</tr>", 1)[0]
            # 処理の流れ（2026-12-15 AB 共通）：正常な段は記号と名前だけ、状態は title と読み上げで示す
            for label in ("コメント：収録済み", "音声：収録済み", "ASS：完了"):
                assert f'class="fst fst-ok" title="{label}">' in row and f'<span class="sr-only">{label}</span>' in row, url
    finally:
        engine.dispose()


def _matrix(html):
    """録画概要の「区間と成果物」の表：行ラベル（動画・コメントSRT・音声SRT・ASS）→ 区間ごとのセル。"""
    table = re.search(r'<table class="t matrix">(.*?)</table>', html, re.S).group(1)
    rows = {}
    for row in re.findall(r'<tr><th scope="row">.*?</tr>', table, re.S):
        label = re.search(r'<th scope="row">(.*?)</th>', row).group(1)
        rows[label] = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)
    return table, rows


def _cell_part(cell, part):
    """セルの段（state・proc・file・acts）の表示文字列。無ければ空文字。"""
    for chunk in cell.split('<div class="mcell-')[1:]:
        if chunk.startswith(part):
            return " ".join(re.sub(r"<[^>]+>", " ", chunk.split(">", 1)[1]).split())
    return ""


def test_file_table_shows_only_owned_saves_and_keeps_previous_times(tmp_path, monkeypatch):
    service, engine, recording = _make_service(tmp_path, 18265)
    try:
        sid, seg_id = "a" * 32, "b" * 32
        video, _, _ = _seed_segment(engine, recording, srt_state="unexported", extra_seg={
            "wall_started_at": "2026-12-14T11:32:21+00:00", "wall_ended_at": "2026-12-14T11:56:56+00:00",
            "duration_ms": 1_475_000, "size_bytes": 1_288_490_189,
            "speech_duration_ms": 132_000, "speech_last_good_at": "2026-12-14T11:59:08+00:00",
            "transcript_json": '[{"index":1,"start_ms":100,"end_ms":900,"text":"発話"}]',
            "transcript_generation": "1-1",
        })
        client = TestClient(service.app, base_url="http://127.0.0.1:18265")
        url = f"/recordings/{sid}"
        legacy = client.get(url).text
        assert "最終更新</div>" in legacy and "20:56:56 保存" not in legacy
        assert "20:59:08 保存" not in legacy and "20:59:08 更新" in legacy
        assert "対象なし" in legacy and legacy.count(">収録済み</span>") == 1

        with engine.begin() as conn:
            conn.execute(comments.insert().values(
                session_id=sid, event_id="c1", author="viewer", body="test", received_at="2026-12-04T00:00:01+00:00",
                saved_at="2026-12-14T11:55:32+00:00",
            ))
        for prefix in ("", "/partials"):
            _, rows = _matrix(client.get(prefix + url).text)
            for label, expected in (
                ("コメントSRT", "2026/12/14 20:55:32 更新"), ("音声SRT", "文字起こし 2分12秒 2026/12/14 20:59:08 更新"),
            ):
                [cell] = rows[label]
                assert _cell_part(cell, "file") == "未出力"
                assert '<span class="pill ok">収録済み</span>' in cell
                assert _cell_part(cell, "proc") == expected
        assert "segment_comment_saved_at" not in client.get(f"/api/v1/sessions/{sid}").json()["segments"][0]
        assert service.subtitles.regenerate_comment_srt(seg_id)["srt_state"] == "valid"
        assert service.subtitles.export_speech_srt(seg_id)["export_state"] == "valid"
        monkeypatch.setattr(MediaTools, "probe_geometry", lambda *_: (1920, 1080, 0))
        assert service.subtitles.run_ass_for_segment(seg_id)["ass_state"] == "completed"
        with engine.begin() as conn:
            row = conn.execute(sa.select(segments)).one()
            assert row.srt_saved_at and row.speech_srt_saved_at and row.ass_last_good_at
            conn.execute(segments.update().values(
                video_saved_at="2026-12-14T11:56:57+00:00", srt_saved_at="2026-12-14T11:57:02+00:00",
                speech_srt_saved_at="2026-12-14T11:59:09+00:00", ass_last_good_at="2026-12-14T12:01:55+00:00",
            ))
        for prefix in ("", "/partials"):
            page = client.get(prefix + url).text
            # 列が区間、行が成果物。区間の見出しに取得時間帯・長さ・サイズ、セルの下段にファイル名（2026-12-15 AB 共通）
            table, rows = _matrix(page)
            headers = re.search(r"<thead>(.*?)</thead>", table, re.S).group(1)
            assert " ".join(re.sub(r"<[^>]+>", " ", headers).split()) == "区間1 20:32:21 – 20:56:56 · 00:24:35 · 1.20 GiB"
            assert list(rows) == ["動画", "コメントSRT", "音声SRT", "ASS"] and all(len(r) == 1 for r in rows.values())
            assert _cell_part(rows["動画"][0], "file") == video.name
            assert [_cell_part(r[0], "proc") for r in rows.values()] == [
                "取得 20:32:21–20:56:56 2026/12/14 20:56:57 保存",
                "2026/12/14 20:57:02 保存",
                "文字起こし 2分12秒 2026/12/14 20:59:09 保存",
                "2026/12/14 21:01:55 保存",
            ]
            assert table.count(">完了</span>") == 3 and table.count(">保存済み</span>") == 1
            assert "収録済み" not in table and "未出力" not in table

        with engine.begin() as conn:
            conn.execute(segments.update().values(ass_omitted_comments=3, size_bytes=None))
        standard = client.get("/partials" + url).text
        assert "· 00:24:35</span>" in standard
        processing_cell = _cell_part(_matrix(standard)[1]["ASS"][0], "proc")
        assert "コメント 3 件を省略" in processing_cell and "21:01:55 保存" in processing_cell

        with engine.begin() as conn:
            conn.execute(segments.update().values(
                srt_state="failed", srt_updated_at="2026-12-14T12:30:00+00:00", speech_export_state="failed",
                ass_kind="extended", ass_attempt_kind="extended", ass_duration_ms=166_000,
                ass_state="partial", ass_partial=False, ass_updated_at="2026-12-14T12:31:00+00:00",
            ))
        retry = client.get("/partials" + url).text
        assert "コメント 3 件を省略" not in retry
        assert retry.count("再出力が必要") == 2
        chips = client.get(f"{TLP}/status?seg={seg_id}").text
        for label in ("コメントSRT", "音声SRT"):
            assert re.search(label + r'<span class="pill-word">再出力が必要</span>', chips), label
        for stamp in ("20:57:02", "20:59:09", "21:01:55"):
            assert f"2026/12/14 {stamp} 前回保存" in retry
        assert "話者推定 2分46秒" in retry
        assert "21:30:00 保存" not in retry and "21:31:00 保存" not in retry
        with engine.begin() as conn:
            conn.execute(segments.update().values(
                srt_state="none", speech_export_state="valid", speech_last_good_at="2026-12-14T12:32:00+00:00",
            ))
        for page in (client.get(url).text, client.get(f"{TLP}/status?seg={seg_id}").text):
            assert "前回版を保持" in page and "再出力が必要" in page
        video.rename(video.with_suffix(".old"))
        video.write_bytes(b"foreign")
        replaced = client.get(url).text
        assert "ファイル未確認" in replaced and "20:56:57 保存" not in replaced
    finally:
        engine.dispose()


def test_unexported_srt_updates_are_scoped_to_the_segment_and_successful_source(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18265)
    try:
        sid = "a" * 32
        _, _, bid = _seed_segment(engine, recording, srt_state="unexported", speech_state="failed", extra_seg={
            "duration_ms": 10_000, "speech_last_good_at": "2026-12-04T00:00:50+00:00",
        })
        _seed_segment(engine, recording, broadcast_id=bid, segment_id="c" * 32, segment_no=2,
                      srt_state="unexported", speech_state="pending", extra_seg={
                          "started_at": "2026-12-04T00:00:10+00:00", "duration_ms": 10_000,
                      })
        with engine.begin() as conn:
            for second, saved in [(1, 25), (2, 24), (11, 30), (23, 45)]:
                conn.execute(comments.insert().values(
                    session_id=sid, event_id=str(second), author="viewer", body="test",
                    received_at=f"2026-12-04T00:00:{second:02}+00:00", saved_at=f"2026-12-04T00:00:{saved}+00:00",
                ))
        client = TestClient(service.app, base_url="http://127.0.0.1:18265")
        url = f"/partials/recordings/{sid}"
        page = client.get(url).text
        assert re.findall(r"09:00:(\d+) 更新", page) == ["25", "30"]
        assert page.count(">収録済み</span>") == 2
        assert "失敗" in page and "待機中" in page
        with engine.begin() as conn:
            conn.execute(sessions.update().where(sessions.c.id == sid).values(comment_state="partial"))
        partial = client.get(url).text
        assert "一部のみ" in partial and "収録済み" not in partial and "09:00:25 更新" not in partial
    finally:
        engine.dispose()


def test_recording_and_timeline_separate_processing_from_srt_exports(tmp_path):
    service, engine, recording = _make_service(tmp_path, 18265)
    try:
        sid, seg_id = "a" * 32, "b" * 32
        _seed_segment(engine, recording, srt_text=SAMPLE_SRT, extra_seg={"speech_export_state": "failed"})
        with engine.begin() as conn:
            conn.execute(sessions.update().where(sessions.c.id == sid).values(comment_state="partial"))
        client = TestClient(service.app, base_url="http://127.0.0.1:18265")
        assert "segment_comment_state" not in client.get(f"/api/v1/sessions/{sid}").json()["segments"][0]
        status = client.get(f"{TLP}/status?seg={seg_id}").text
        # 状態の印：完了は色だけ、それ以外は語を添える（2026-12-15 AB-1 lite）
        assert 'title="コメント：一部のみ">コメント <span class="num">' in status and '<span class="pill-word">一部のみ</span>' in status
        assert '<li class="pill ok" title="コメントSRT：完了">コメントSRT<span class="sr-only">（完了）</span></li>' in status
        assert re.search(r'<li class="pill err" title="音声SRT：失敗[^"]*">音声SRT<span class="pill-word">', status)
        for prefix in ("", "/partials"):
            detail = client.get(f"{prefix}/recordings/{sid}").text
            _, rows = _matrix(detail)
            comment, speech = [" ".join(re.sub(r"<[^>]+>", " ", rows[label][0]).split()) for label in ("コメントSRT", "音声SRT")]
            assert "完了" in comment and "元データ：コメント 一部のみ" in comment
            assert "失敗" in speech and "文字起こし 完了" not in speech and "文字起こしを再実行" in speech
    finally:
        service.voices.stop()
        engine.dispose()
