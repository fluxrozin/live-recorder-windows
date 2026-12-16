"""UI確認用の架空データ・シナリオと開発専用サーバー（製品経路外）。

専用ルートへ架空データを入れ、現行のテンプレートをループバックだけで表示する。
運用DB・録画先・秘密には触れず、外部通信は許可しない（allow_external=False）。
lifespan を動かさないため、監視・録画・字幕生成は起動しない。

シナリオ:
  empty   初回起動（配信者・録画・字幕なし）
  stress  多数の配信者・長い名前・大量コメント・連続失敗・壁時計との差・処理時間つき
  error   保存先が使えない状態に、失敗・保留・欠損・取得の連続失敗を混在させる

使い方:
    uv run --locked python scripts/ui_fixture.py <未作成の専用ルート> --scenario stress --port 8093

全画面の描画・インラインスクリプト／スタイル禁止・各シナリオの表示は tests/test_ui_scenarios.py が
同じデータで検査する。axe-core（参考扱い）や画面撮影はこのサーバーへ実ブラウザを向けて行う。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
JST = timezone(timedelta(hours=9))
BASE = datetime(2026, 12, 2, 14, 32, 8, tzinfo=JST)
SCENARIOS = ("empty", "stress", "error")
# 各シナリオで画面確認に使う代表ID（架空）。
DETAIL_SESSION = "04" * 16
STRESS_SESSION = "a0" * 16
MULTI_SESSION = "b0" * 16


def _redesign_seed():
    """REDESIGN 比較で使った架空データ（ui/compare-redesign/tools/serve_fixture.py）を土台にする。"""
    path = REPO / "ui" / "compare-redesign" / "tools" / "serve_fixture.py"
    spec = importlib.util.spec_from_file_location("lr_redesign_fixture", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module.seed


def _iso(value: datetime) -> str:
    return value.isoformat()


def _stress_extras(engine, rec: Path) -> None:
    from live_recorder_windows import health
    from live_recorder_windows.database import broadcasts, collection_gaps, comments, segments, sessions, streamers

    with engine.begin() as conn:
        base_order = 100
        for i in range(24):
            conn.execute(streamers.insert().values(
                platform="tiktok" if i % 2 else "twitcasting", normalized_id=f"bulk_streamer_{i:02d}",
                display_name=f"大量表示確認の配信者{i:02d}" + ("（とても長い表示名で折返しを確認します）" if i % 5 == 0 else ""),
                search_key=f"bulk_streamer_{i:02d}", monitoring_enabled=i % 3 != 0, recording_enabled=i % 4 != 0,
                sort_order=base_order + i, monitor_state=("OFFLINE", "ERROR", "UNKNOWN", "DISABLED")[i % 4],
                last_checked_at=_iso(BASE - timedelta(seconds=30 + i)), consecutive_failures=i % 4,
                last_error="接続がタイムアウトしました（架空）" if i % 4 in (1, 2) else None,
                created_at=_iso(BASE - timedelta(days=40)), updated_at=_iso(BASE - timedelta(days=2)),
            ))
        start = BASE - timedelta(hours=3)
        end = start + timedelta(minutes=50)
        bid = int(conn.execute(broadcasts.insert().values(
            platform="tiktok", external_id="fx-stress", account="sora_hinata", title="大量コメントの架空配信",
            platform_started_at=_iso(start), platform_ended_at=_iso(end - timedelta(seconds=20)),
            last_seen_live_at=_iso(end - timedelta(minutes=1)),
        )).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=STRESS_SESSION, broadcast_id=bid, started_at=_iso(start), ended_at=_iso(end), converged_at=_iso(end),
            # タイトルが分かる前に命名が固定された例（原文タイトルは後から補完された）。
            naming_stem="sora_hinata_20261202_113208_tiktok_無題", naming_directory=str(rec),
            recording_state="valid", comment_state="partial", mode="auto",
            comment_received=640, comment_saved=600, comment_duplicates=28, comment_dropped=12, comment_failed=1,
            comment_reconnects=3, comment_last_received_at=_iso(end - timedelta(seconds=5)),
            comment_end_reason="tiktok_comment:reconnect_exhausted", recording_reconnects=2, end_reason="broadcast_ended",
        ))
        # 命名の語幹どおりの動画名にし、所有IDも記録する（「無題」の付け直しを画面から試せる）。
        media = rec / "sora_hinata_20261202_113208_tiktok_無題_seg001.mp4"
        media.write_bytes(b"\0" * 2048)
        from live_recorder_windows.files import file_identity

        media_vol, media_fid = file_identity(media)
        conn.execute(segments.insert().values(
            id=STRESS_SESSION, session_id=STRESS_SESSION, segment_no=1, state="valid",
            temporary_path=str(media.with_suffix(".part")), path=str(media),
            volume_id=str(media_vol), file_id=str(media_fid),
            duration_ms=45 * 60_000, started_at=_iso(start), wall_started_at=_iso(start), wall_ended_at=_iso(end),
            last_write_at=_iso(end), size_bytes=1_200_000_000, raw_retained=False,
            srt_state="unexported", speech_state="completed", ass_state="completed",
            ass_kind="extended", ass_attempt_kind="extended", ass_duration_ms=172_000,
            speech_cue_count=812, speech_model="large-v3", speech_device="cuda", speech_duration_ms=151_000,
            timeline_shifts_json='[{"media_ms": 1200000, "wall_gap_ms": 300000, "kind": "pts_compressed"}]',
        ))
        conn.execute(collection_gaps.insert().values(
            session_id=STRESS_SESSION, job_kind="recording", gap_kind="confirmed", reason="recording_reconnect",
            started_at=_iso(start + timedelta(minutes=20)), ended_at=_iso(start + timedelta(minutes=25)),
            created_at=_iso(end),
        ))
        for i in range(600):
            posted = start + timedelta(seconds=5 + i * 5)
            conn.execute(comments.insert().values(
                session_id=STRESS_SESSION, event_id=f"s{i}", posted_at=_iso(posted), received_at=_iso(posted),
                author="同じ表示名" if i % 2 else f"視聴者{i % 13}", author_name="同じ表示名" if i % 2 else f"視聴者{i % 13}",
                author_id=f"same_name_{i % 4}" if i % 2 else f"viewer{i % 13}",
                body=("長文コメント" * 12) if i % 37 == 0 else f"コメント{i}\nタブ\tを含む本文",
                recording_offset_ms=(5 + i * 5) * 1000, saved_at=_iso(posted),
            ))
        # 3区間の録画（完了／失敗／処理中）：字幕マトリクスの集約と、一覧の「問題あり」「処理中」を確かめる。
        start = BASE - timedelta(hours=6)
        bid = int(conn.execute(broadcasts.insert().values(
            platform="twitcasting", external_id="fx-multi", account="mizuki_lab", title="3区間に分かれた架空配信",
            platform_started_at=_iso(start), platform_ended_at=_iso(start + timedelta(minutes=95)),
        )).inserted_primary_key[0])
        conn.execute(sessions.insert().values(
            id=MULTI_SESSION, broadcast_id=bid, started_at=_iso(start), ended_at=_iso(start + timedelta(minutes=96)),
            converged_at=_iso(start + timedelta(minutes=96)), recording_state="valid", comment_state="complete",
            mode="auto", recording_reconnects=2, end_reason="broadcast_ended",
        ))
        for no, (speech, ext, error) in enumerate((
            ("completed", "completed", None), ("failed", "none", "CUDAのメモリが不足しました（架空）"), ("running", "none", None),
        ), start=1):
            part_start = start + timedelta(minutes=(no - 1) * 32)
            conn.execute(segments.insert().values(
                id=f"{no:02d}" + "b" * 30, session_id=MULTI_SESSION, segment_no=no, state="valid",
                path=str(rec / f"mizuki_lab_multi_seg{no:03d}.mp4"), duration_ms=30 * 60_000,
                temporary_path=str(rec / f"mizuki_lab_multi_seg{no:03d}.part"),
                started_at=_iso(part_start), wall_started_at=_iso(part_start), wall_ended_at=_iso(part_start + timedelta(minutes=30)),
                size_bytes=400_000_000, raw_retained=False, srt_state="unexported", speech_state=speech,
                speech_error=error, speech_updated_at=_iso(BASE - timedelta(minutes=3)) if speech == "running" else None,
                ass_state="completed" if speech == "completed" else ("blocked" if speech == "failed" else "pending"),
                ass_kind="extended" if ext == "completed" else None,
                ass_attempt_kind="extended" if ext == "completed" else "standard",
            ))
    moment = BASE.astimezone(UTC)
    health.record(engine, "tiktok", "monitor", True, now=moment)
    health.record(engine, "twitcasting", "comment", True, now=moment)
    for n in range(4):
        health.record(engine, "tiktok", "recording", False, f"Streamlink: No playable streams found（架空 {n}）",
                      now=moment + timedelta(minutes=n))


def _error_extras(engine, rec: Path) -> None:
    from live_recorder_windows import health
    from live_recorder_windows.database import segments

    with engine.begin() as conn:
        conn.execute(segments.update().values(
            speech_state="failed", speech_error="CUDAのメモリが不足しました（架空）",
            ass_state="failed", ass_attempt_kind="extended", ass_error="参照サンプルを確認できません（架空）",
        ).where(segments.c.state == "valid"))
    moment = BASE.astimezone(UTC)
    for kind in ("monitor", "recording", "comment"):
        for n in range(12):
            health.record(engine, "twitcasting", kind, False, f"HTTP 503（架空 {kind} {n}）", now=moment + timedelta(minutes=n))


def seed(engine, rec: Path, scenario: str) -> None:
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario: {scenario}")
    rec.mkdir(parents=True, exist_ok=True)
    if scenario == "empty":
        return
    _redesign_seed()(engine, rec)
    if scenario == "stress":
        _stress_extras(engine, rec)
    else:
        _error_extras(engine, rec)


def scenario_pages(scenario: str) -> list[str]:
    pages = ["/", "/streamers", "/recordings", "/search", "/system", "/system/logs", "/settings"]
    if scenario != "empty":
        sid = DETAIL_SESSION
        pages += ["/streamers/1", f"/recordings/{sid}", f"/recordings/{sid}/timeline", f"/recordings/{sid}/timeline?seg=all", "/search?q=%E3%81%93"]
    if scenario == "stress":
        sid = STRESS_SESSION
        pages += [f"/recordings/{sid}", f"/recordings/{sid}/timeline", f"/recordings/{sid}/timeline?seg=all&author=same_name_1&author_mode=id_exact"]
        pages += [f"/recordings/{MULTI_SESSION}", f"/recordings/{MULTI_SESSION}/timeline?seg=02" + "b" * 30, "/recordings?need=attention", "/recordings?need=active", "/recordings?q=zzz"]
    return pages


def unavailable_recording_root(config: Path, root: Path) -> None:
    """error シナリオ用。専用ルート内の存在しない場所を保存先にして「保存先が使えない」状態を作る。"""
    text = config.read_text(encoding="utf-8")
    missing = (root / "unavailable-drive" / "LiveRecorder").as_posix()
    patched, count = re.subn(r'(?m)^recording_root = .*$', f'recording_root = "{missing}"', text)
    if count != 1:
        raise RuntimeError("recording_root を書き換えられません")
    config.write_text(patched, encoding="utf-8")


def main() -> None:
    import uvicorn

    from live_recorder_windows.database import open_database
    from live_recorder_windows.runtime import Target, prepare_dedicated
    from live_recorder_windows.server import Service

    parser = argparse.ArgumentParser(description="UI確認用の架空データ・シナリオで開発専用サーバーを起動する")
    parser.add_argument("root", type=Path, help="未作成の専用ルート（既存なら中身を再利用）")
    parser.add_argument("--scenario", choices=SCENARIOS, default="stress")
    parser.add_argument("--port", type=int, default=8093)
    args = parser.parse_args()
    root = args.root.resolve()
    fresh = not root.exists()
    if fresh:
        prepare_dedicated(REPO, root, args.port)
    target = Target.resolve(root)
    if fresh and args.scenario == "error":
        unavailable_recording_root(target.config, root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    if fresh:
        seed(engine, rec if args.scenario != "error" else root / "fixture-media", args.scenario)
    # error は保存先が使えない状態（recording_ready=False）で起動し、ホームの「録画の保存先が使えません」の帯も観察できる。
    service = Service(target, settings, engine, args.scenario != "error", rec, data_dir=data, state_dir=state, allow_external=False)
    config = uvicorn.Config(service.app, host="127.0.0.1", port=args.port, lifespan="off", access_log=False)
    server = uvicorn.Server(config)

    async def serve() -> None:
        service.events.loop = asyncio.get_running_loop()
        await server.serve()

    print(f"fixture UI ({args.scenario}): http://127.0.0.1:{args.port}/  root={root}  pid={os.getpid()}", flush=True)
    asyncio.run(serve())


if __name__ == "__main__":
    main()
