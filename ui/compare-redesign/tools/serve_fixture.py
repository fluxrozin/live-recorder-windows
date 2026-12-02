"""REDESIGN用の開発専用サーバー。

専用ルートに架空データを入れ、現行のテンプレートをループバックだけで表示する。
運用DB・録画先・秘密には触れず、外部通信は許可しない（allow_external=False）。
lifespanを動かさないため、監視・録画・字幕生成の処理は起動しない。

使い方:
    uv run --locked python ui/compare-redesign/tools/serve_fixture.py <未作成の専用ルート> --port 8093
"""

import argparse
import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn

from live_recorder_windows.database import (
    broadcasts,
    comments,
    open_database,
    segments,
    sessions,
    streamers,
)
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service

REPO = Path(__file__).resolve().parents[3]
JST = timezone(timedelta(hours=9))
# 比較見本と同じ基準時刻。架空の配信者だけを使う。
BASE = datetime(2026, 12, 2, 14, 32, 8, tzinfo=JST)

STREAMERS = [
    # platform, id, 表示名, 監視, 録画, 状態
    ("tiktok", "sora_hinata", "日向そら", True, True, "LIVE"),
    ("twitcasting", "kaede_mori", "森かえで", True, True, "LIVE"),
    ("tiktok", "night_owl_radio", "夜ふかしラジオ局", True, True, "LIVE"),
    ("twitcasting", "minato_k", "みなと", True, False, "OFFLINE"),
    ("tiktok", "very_long_streamer_identifier_for_layout_check", "とても長い表示名の配信者さん（折返し確認用）", True, True, "OFFLINE"),
    ("tiktok", "akari_studio", "あかりスタジオ", True, True, "ERROR"),
    ("twitcasting", "yuu_piano", "ゆうピアノ", False, False, "DISABLED"),
    ("tiktok", "haru_cooking", "はるの台所", True, True, "OFFLINE"),
]

COMMENT_BODIES = [
    "こんにちは！", "今日も楽しみにしてました", "音量ちょうどいいです", "8888888",
    "初見です、よろしくお願いします", "その曲すき", "画面ちょっと暗いかも？",
    "長文コメントの表示確認です。改行なしで長い本文が続いたときに、列幅と折返しが崩れないか、時刻と投稿者の列が揃ったままかを確認するための文章です。",
    "おつかれさまでした", "またね〜",
]


def iso(value: datetime) -> str:
    return value.isoformat()


def seed(engine, rec: Path) -> None:
    rec.mkdir(parents=True, exist_ok=True)
    with engine.begin() as conn:
        ids = {}
        for order, (platform, nid, name, mon, recording, state) in enumerate(STREAMERS):
            row = conn.execute(streamers.insert().values(
                platform=platform, normalized_id=nid, display_name=name, search_key=f"{nid} {name}".lower(),
                monitoring_enabled=mon, recording_enabled=recording, sort_order=order,
                monitor_state=state, last_checked_at=iso(BASE - timedelta(seconds=20 + order * 7)),
                last_live_at=iso(BASE - timedelta(hours=order + 1)) if state != "DISABLED" else None,
                last_recorded_at=iso(BASE - timedelta(days=order)) if recording else None,
                consecutive_failures=3 if state == "ERROR" else 0,
                last_error="接続がタイムアウトしました（架空）" if state == "ERROR" else None,
                created_at=iso(BASE - timedelta(days=30)), updated_at=iso(BASE - timedelta(days=1)),
            ))
            ids[nid] = int(row.inserted_primary_key[0])

        def make_session(n: int, nid: str, platform: str, start: datetime, minutes: int | None, mode: str,
                         rec_state: str, cmt_state: str, srt: str | None, speech: str | None, ass: str | None,
                         ncomments: int, speech_error: str | None = None) -> None:
            sid = f"{n:02x}" * 16
            bid = int(conn.execute(broadcasts.insert().values(
                platform=platform, external_id=f"fx-{n}", account=nid, streamer_id=ids.get(nid),
                title=f"架空配信 {n}", platform_started_at=iso(start),
            )).inserted_primary_key[0])
            end = None if minutes is None else start + timedelta(minutes=minutes)
            conn.execute(sessions.insert().values(
                id=sid, broadcast_id=bid, started_at=iso(start), ended_at=iso(end) if end else None,
                converged_at=iso(end) if end else None, recording_state=rec_state, comment_state=cmt_state,
                mode=mode, comment_received=ncomments, comment_saved=ncomments,
                comment_last_received_at=iso((end or BASE) - timedelta(seconds=4)),
            ))
            duration = (minutes or int((BASE - start).total_seconds() // 60)) * 60_000
            media = rec / f"{nid}_{start:%Y%m%d_%H%M%S}.mp4"
            media.write_bytes(b"\0" * 1024)
            done = rec_state == "valid"
            conn.execute(segments.insert().values(
                id=sid, session_id=sid, segment_no=1, state=rec_state,
                temporary_path=str(media.with_suffix(".part")), path=str(media) if done else None,
                duration_ms=duration, started_at=iso(start), wall_started_at=iso(start),
                wall_ended_at=iso(end) if end else None, last_write_at=iso((end or BASE) - timedelta(seconds=1)),
                size_bytes=int(duration / 1000 * 450_000), raw_retained=False,
                srt_state=srt, speech_state=speech, ass_state=ass,
                speech_cue_count=42 if speech == "completed" else None,
                speech_model="large-v3-turbo" if speech else None, speech_device="cuda" if speech else None,
                speech_error=speech_error,
            ))
            for i in range(ncomments):
                posted = start + timedelta(seconds=15 + i * 23)
                conn.execute(comments.insert().values(
                    session_id=sid, event_id=f"c{i}", posted_at=iso(posted), received_at=iso(posted),
                    author=f"視聴者{i % 7 + 1}", author_name=f"視聴者{i % 7 + 1}", author_id=f"viewer{i % 7 + 1}",
                    body=COMMENT_BODIES[i % len(COMMENT_BODIES)], recording_offset_ms=(15 + i * 23) * 1000,
                    saved_at=iso(posted),
                ))

        # 稼働中3件、完了済みの履歴、失敗・処理中・保留を混在させる。
        make_session(1, "sora_hinata", "tiktok", BASE - timedelta(minutes=47), None, "auto", "active", "active", None, None, None, 60)
        make_session(2, "kaede_mori", "twitcasting", BASE - timedelta(minutes=12), None, "auto", "active", "active", None, None, None, 18)
        make_session(3, "night_owl_radio", "tiktok", BASE - timedelta(hours=1, minutes=58), None, "instant", "active", "active", None, None, None, 120)
        make_session(4, "minato_k", "twitcasting", BASE - timedelta(hours=5), 92, "auto", "valid", "complete", "valid", "completed", "completed", 80)
        make_session(5, "haru_cooking", "tiktok", BASE - timedelta(hours=9), 41, "auto", "valid", "partial", "valid", "running", "pending", 35)
        make_session(6, "akari_studio", "tiktok", BASE - timedelta(days=1, hours=2), 130, "auto", "valid", "complete", "valid", "failed", "partial", 90,
                     speech_error="CUDAのメモリが不足しました（架空）")
        make_session(7, "very_long_streamer_identifier_for_layout_check", "tiktok", BASE - timedelta(days=1, hours=6), 15, "instant", "valid", "failed", "failed", "empty", "empty", 0)
        make_session(8, "sora_hinata", "tiktok", BASE - timedelta(days=2), 180, "auto", "valid", "complete", "valid", "completed", "completed", 140)
        make_session(9, "kaede_mori", "twitcasting", BASE - timedelta(days=3), 64, "auto", "held", "complete", "held", "blocked", "blocked", 22)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=8093)
    args = parser.parse_args()
    root = args.root.resolve()
    fresh = not root.exists()
    if fresh:
        prepare_dedicated(REPO, root, args.port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    if fresh:
        seed(engine, rec)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    config = uvicorn.Config(service.app, host="127.0.0.1", port=args.port, lifespan="off", access_log=False)
    server = uvicorn.Server(config)

    async def serve() -> None:
        service.events.loop = asyncio.get_running_loop()
        await server.serve()

    print(f"fixture UI: http://127.0.0.1:{args.port}/  root={root}  pid={os.getpid()}", flush=True)
    asyncio.run(serve())


if __name__ == "__main__":
    main()
