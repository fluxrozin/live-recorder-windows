"""字幕ビューワーの1列表示と、発話の試聴（拡張ASS設計のHTTP契約）。"""

from __future__ import annotations

import json
import subprocess
import wave
from array import array
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from live_recorder_windows.database import broadcasts, comments, open_database, segments, sessions
from live_recorder_windows.files import file_identity
from live_recorder_windows.media import MediaTools
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.speech_quality import SpeechCue, SpeechWord, refine_cue_times
from live_recorder_windows.subtitles import parse_srt, render_speech_srt


def _make_tone_mp4(path: Path) -> None:
    """2秒の無音のあと2秒の440Hz。切り出しの時刻合わせを音量で確かめる。"""
    tools = MediaTools.resolve()
    subprocess.run([
        str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=4:size=160x90:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4,volume=enable='lt(t,2)':volume=0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True, timeout=60)


def _wav_stats(data: bytes, tmp: Path) -> tuple[float, list[float]]:
    """(秒数, 0.2秒ごとのRMS)"""
    path = tmp / "check.wav"
    path.write_bytes(data)
    with wave.open(str(path), "rb") as reader:
        rate, channels = reader.getframerate(), reader.getnchannels()
        samples = array("h", reader.readframes(reader.getnframes()))
    mono = samples[::channels]
    step = rate // 5
    rms = []
    for start in range(0, len(mono) - step + 1, step):
        window = mono[start:start + step]
        rms.append((sum(value * value for value in window) / len(window)) ** 0.5)
    return len(mono) / rate, rms


def test_extract_clip_uses_the_speech_time_base(tmp_path):
    video = tmp_path / "tone.mp4"
    _make_tone_mp4(video)
    tools = MediaTools.resolve()
    clip = tools.extract_clip(video, tmp_path / "clip.wav", 1500, 2500, 20.0)
    seconds, rms = _wav_stats(clip.read_bytes(), tmp_path)
    assert abs(seconds - 1.0) < 0.05
    # 0〜0.4秒は無音側、0.6〜1.0秒は音のある側（音の開始は媒体2秒＝切り出し0.5秒）
    assert max(rms[:2]) < 50
    assert min(rms[3:5]) > 1000


def _service(tmp_path, port):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recording = target.directories(settings)
    for folder in (data, state, recording):
        folder.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, recording, data_dir=data, state_dir=state)
    return service, engine, recording


def test_viewer_is_one_column_and_speech_rows_preview(tmp_path, monkeypatch):
    service, engine, recording = _service(tmp_path, 18131)
    try:
        start = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
        session_id, segment_id = "a" * 32, "b" * 32
        video = recording / "s001.mp4"
        _make_tone_mp4(video)
        speech = recording / "s001_speech.srt"
        corrected_srt = render_speech_srt(
            refine_cue_times(
                [SpeechCue(48.6, 50.0, "続く発話")],
                (SpeechWord("続く発話", 47.0, 48.0),),
            ),
            90_000,
        ).decode("utf-8")
        speech.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\n最初の発話\n\n2\n00:00:00,500 --> 00:00:45,000\n長い発話\n\n"
            + corrected_srt.replace("1\n", "3\n", 1) + "\n"
            "4\n00:00:48,300 --> 00:00:49,000\n直後の発話\n\n"
            "5\n00:00:52,000 --> 00:01:21,500\n境界長の単独発話\n",
            encoding="utf-8",
        )
        video_id, speech_id = file_identity(video), file_identity(speech)
        generation = f"{speech_id[0]}-{speech_id[1]}"
        with engine.begin() as connection:
            broadcast_id = int(connection.execute(broadcasts.insert().values(
                platform="twitcasting", external_id="ext", account="streamer-a", title="live",
            )).inserted_primary_key[0])
            connection.execute(sessions.insert().values(
                id=session_id, broadcast_id=broadcast_id, started_at=start.isoformat(),
                ended_at=(start + timedelta(seconds=90)).isoformat(),
                converged_at=(start + timedelta(seconds=90)).isoformat(),
                recording_state="valid", comment_state="complete", mode="instant",
            ))
            connection.execute(segments.insert().values(
                id=segment_id, session_id=session_id, state="valid", temporary_path=str(video.with_suffix(".part")),
                path=str(video), volume_id=str(video_id[0]), file_id=str(video_id[1]),
                duration_ms=90_000, started_at=start.isoformat(), sync_method="first_write_observed",
                size_bytes=video.stat().st_size, raw_retained=False, segment_no=1,
                srt_state="pending", speech_state="completed", ass_state="pending",
                speech_path=str(speech), speech_volume_id=str(speech_id[0]), speech_file_id=str(speech_id[1]),
                transcript_json=json.dumps(parse_srt(speech)), transcript_generation=f"{speech_id[0]}-{speech_id[1]}",
            ))
            connection.execute(comments.insert().values(
                session_id=session_id, event_id="c1", posted_at=(start + timedelta(seconds=1)).isoformat(),
                received_at=(start + timedelta(seconds=1)).isoformat(), author="花子", author_name="花子",
                author_id="hanako", body="コメント本文", saved_at=start.isoformat(),
            ))
        client = TestClient(service.app, base_url="http://127.0.0.1:18131")

        page = client.get(f"/recordings/{session_id}/timeline?seg={segment_id}")
        assert page.status_code == 200
        text = page.text
        assert "viewer-side" not in text and "viewer-layout" not in text
        # 録画のタブ → 絞り込み（検索）→ 時系列 → 右列（読むの右列は時系列の後。動画プレーヤーは置かない）
        assert text.index('aria-label="録画の表示"') < text.index('name="q"') < text.index('data-region="tl-rows"') < text.index('data-region="tl-read"')
        assert "<video" not in text
        assert text.count("data-speech-preview=") == 5
        assert f'data-gen="{generation}"' in text
        assert "<audio data-speech-player" in text
        comment_row = text[text.index('data-key="c1"'):]
        comment_row = comment_row[:comment_row.index("</li>")]
        # 試聴は発話の行だけ。コメントの行は投稿者名と @ID（識別番号は行に出さない）
        assert "data-speech-preview" not in comment_row and "comment#" not in comment_row
        assert '<span class="au">花子<span class="id">@hanako</span></span>' in comment_row
        # 発話の試聴ボタンは音声SRTの1始まり連番（data-cue）で cue を指す
        assert 'data-cue="1"' in text and 'data-cue="5"' in text and "cue#" not in text
        corrected_row = text.split('data-key="s3"', 1)[1].split("</li>", 1)[0]
        assert 'data-cue="3"' in corrected_row
        # 語時刻で補正した開始・終了（47.0〜48.0秒）を時刻とツールチップに出す
        assert '00:00:47.000–00:00:48.000（1.0秒）">00:00:47.000</span>' in corrected_row
        assert "</button>続く発話</span>" in corrected_row

        url = f"/api/v1/segments/{segment_id}/speech-cues/1/preview?generation={generation}"
        response = client.get(url)
        assert response.status_code == 200
        assert response.headers["content-type"] == "audio/wav"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["cross-origin-resource-policy"] == "same-origin"
        assert response.headers["accept-ranges"] == "none"
        seconds, rms = _wav_stats(response.content, tmp_path)
        # 1.0〜2.0秒の発話に前後1秒の余白 → 0〜3秒。音は媒体2秒から
        assert abs(seconds - 3.0) < 0.05
        assert max(rms[:9]) < 50 and min(rms[11:14]) > 1000
        assert not list(Path(service.subtitles.work_dir).glob(".preview-*"))

        assert client.get(f"/api/v1/segments/{segment_id}/speech-cues/9/preview?generation={generation}").status_code == 422
        assert client.get(f"/api/v1/segments/{segment_id}/speech-cues/x/preview?generation={generation}").status_code == 422
        assert client.get(f"/api/v1/segments/{segment_id}/speech-cues/1/preview").status_code == 422
        stale = client.get(f"/api/v1/segments/{segment_id}/speech-cues/1/preview?generation=1-2")
        assert stale.status_code == 409 and "更新されました" in stale.json()["error"]["message"]
        assert client.get(f"/api/v1/segments/{'z' * 32}/speech-cues/1/preview?generation={generation}").status_code == 404
        foreign = client.get(url, headers={"Origin": "http://evil.example"})
        assert foreign.status_code == 403
        cross_site = client.get(url, headers={"Sec-Fetch-Site": "cross-site"})
        assert cross_site.status_code == 403

        # 30秒超のcueは先頭30秒（余白なし）、28〜30秒のcueは本体を欠けさせず残り枠で余白配分
        seen = {"calls": 0}

        def fake_clip(self, source, destination, start_ms, end_ms, timeout):
            seen["calls"] += 1
            seen["range"] = (start_ms, end_ms)
            destination.write_bytes(b"RIFF")
            return destination

        with monkeypatch.context() as patch:
            patch.setattr(MediaTools, "extract_clip", fake_clip)
            # Accept: application/json は FFmpeg 切り出しを行わず検証結果（204）だけを返す
            checked = client.get(url, headers={"Accept": "application/json"})
            assert checked.status_code == 204
            assert seen["calls"] == 0

            assert client.get(f"/api/v1/segments/{segment_id}/speech-cues/2/preview?generation={generation}").status_code == 200
            assert seen["range"] == (500, 30_500)
            # 余白は隣の発話の手前まで：3は前が45.0秒（2の終了）、後ろが48.3秒（4の開始）
            assert client.get(f"/api/v1/segments/{segment_id}/speech-cues/3/preview?generation={generation}").status_code == 200
            assert seen["range"] == (46_000, 48_300)
            assert client.get(f"/api/v1/segments/{segment_id}/speech-cues/4/preview?generation={generation}").status_code == 200
            assert seen["range"] == (48_000, 50_000)
            # 29.5秒のcueは本体（52.0〜81.5秒）を保持し、残り0.5秒を前後0.25秒ずつ配分する
            assert client.get(f"/api/v1/segments/{segment_id}/speech-cues/5/preview?generation={generation}").status_code == 200
            assert seen["range"] == (51_750, 81_750)

        with monkeypatch.context() as patch:
            patch.setattr(service.subtitles, "_archive_deletion_recorded", lambda _session: True)
            deleting = client.get(url, headers={"Accept": "application/json"})
            assert deleting.status_code == 409 and "削除" in deleting.json()["error"]["message"]

        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == segment_id).values(file_id="1"))
        missing = client.get(url, headers={"Accept": "application/json"})
        assert missing.status_code == 409 and "元の録画" in missing.json()["error"]["message"]
    finally:
        engine.dispose()
