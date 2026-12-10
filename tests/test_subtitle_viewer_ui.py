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
        assert "最新試行：" in panel and "data-delete-extended-ass" in panel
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
        # 補正の操作は統合タイムラインだけ。拡張ASSはファイルの固定値なので出さない
        assert 'data-tool="sync"' not in ext and 'data-tool="sync"' in client.get(f"{TL}?seg={seg}").text
        assert "時系列（拡張ASS）" in ext
        assert "T01 候補" in ext and "S02 候補" in ext and "T01 サンプル" in ext and "話者不明" in ext
        assert "元の標準cue#1：前半です後半です" in ext
        assert "新規補完" in ext and "認識不確実" in ext and "受信時刻を代用" in ext
        assert "@hanako" in ext
        assert "生成時 <span class=\"num\">250</span> ms" in ext
        # 拡張ASS表示中は補正の入力欄を出さない（ファイル固定値のため）
        assert "data-sync-offset" not in ext and 'id="cue-speaker"' in ext

        target = client.get(f"{TLP}?seg={seg}&view=extended&speaker=target").text
        rows = target.split("<tbody>")[1]  # 時系列の上の要約は絞り込みに依らない
        assert "T01 候補" in rows and "S02 候補" not in rows and "話者不明" not in rows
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
        # 既定は閲覧。補正（折りたたみ・既定は閉じる）と作業パネルは作業モードだけに出す
        assert 'data-viewer-mode="browse" aria-pressed="true"' in html
        assert '<div class="viewer-tools work-only">' in html and '<details class="tool" data-tool="sync">' in html
        assert 'class="card work-panel work-only" data-sample-panel=' in html
        assert 'data-work-tab="ass"' in html and 'data-work-tab="voice"' in html
        assert 'data-sample-list="ass"' in html and 'data-sample-list="voice"' in html
        # 発話行のチェックは作業モードの列だけ。コメント行には置かない
        assert html.count('<input type="checkbox" data-sample-toggle=') == 6
        # タイムバーは位置の移動だけで、再生はしない
        assert f'href="{TL}?seg={"b" * 32}&amp;page_size=100&amp;at=1000#at"' in html
        assert "<video" not in html
        for part, marker in (("", "status-chips"), ("sync", "sync-basis"), ("ext", "ext-ass-status-box"),
                             ("voice", "voice-box"), ("candidates", "voice-box")):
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
        assert "対象外（別話者 S01）" in html and 'class="other"' in html
        assert "このバーはマウス操作用です" in html

        # 別の世代の拡張ASSは cue 番号が対応しないため使わない
        publish("1-1")
        html = client.get(f"{TL}?seg={seg}").text
        assert pickable(html) == ["1", "2", "3", "4", "5", "6"] and "対象外（別話者" not in html
    finally:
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
    _seed_segment(engine, recording, srt_text=SAMPLE_SRT)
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
                posted: dict[str, list[int]] = {}
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.route("**/preview?*", lambda route: route.fulfill(body=sound.getvalue(), content_type="audio/wav"))

                def capture(route):
                    posted[route.request.url.rsplit("/", 1)[-1]] = route.request.post_data_json["cue_ids"]
                    route.fulfill(json={"accepted": [], "rejected": []})

                page.route(f"**/api/v1/segments/{seg}/voice-samples", capture)
                page.route(f"**/api/v1/segments/{seg}/ass", capture)
                page.goto(f"http://127.0.0.1:{browser_port}{TL}?seg={seg}", wait_until="domcontentloaded")

                row = lambda cue: page.locator(f'.table-cues input[data-sample-toggle][data-cue="{cue}"]')
                use = lambda tab, cue: page.locator(f'[data-sample-list="{tab}"] input[data-use-toggle="{tab}"][data-cue="{cue}"]')
                count = lambda tab: page.locator(f'[data-tab-count="{tab}"]')
                register = page.locator("[data-voice-register]")

                expect(row(3)).to_be_hidden()
                page.get_by_role("button", name="作業する").click()
                row(3).check()
                row(4).check()
                expect(count("ass")).to_have_text("2")
                # 表を通らずに作業パネルへ移り、最後にチェックした行へ戻れる
                page.locator("[data-work-skip]").press("Enter")
                expect(page.locator('[data-work-tab="ass"]')).to_be_focused()
                page.locator("[data-work-return]").press("Enter")
                expect(row(4)).to_be_focused()
                expect(page.locator('[data-sample-list="ass"] [data-sample-remove="4"]')).to_have_attribute("aria-label", "候補 cue#4 を取り消し")
                expect(count("voice")).to_have_text("0")

                page.locator('[data-work-tab="voice"]').click()
                row(1).check()
                use("voice", 3).check()
                expect(count("voice")).to_have_text("2")
                expect(count("ass")).to_have_text("2")
                expect(register).to_be_disabled()

                page.locator('[data-sample-list="voice"] [data-speech-preview][data-cue="1"]').click()
                expect(register).to_have_text("試聴済みの 1 件を配信者プロファイルに登録")
                register.click()
                page.get_by_role("button", name="確認して登録する").click()
                # 登録ボタンが使えなくなってもフォーカスは作業パネルに残る
                expect(page.locator('[data-work-tab="voice"]')).to_be_focused()

                page.locator('[data-work-tab="ass"]').click()
                use("ass", 4).uncheck()
                expect(count("ass")).to_have_text("1")
                expect(count("voice")).to_have_text("2")
                page.locator("[data-generate-extended-ass]").first.click()
                wait_for(lambda: len(posted) == 2, 5, "requests were not sent")
                assert posted == {"voice-samples": [1], "ass": [3]}
                assert errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(5)
        service.voices.stop()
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
