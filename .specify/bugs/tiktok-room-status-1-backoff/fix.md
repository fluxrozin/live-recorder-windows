# Bug Fix: TikTok `status == 1` の誤バックオフ解消および `status == 2` の Stream ID 抽出・二重プローブ廃止・ログ可視化

- **Slug**: tiktok-room-status-1-backoff
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

TikTok 公開 room API の遷移状態（`status == 1` / `3`）に対するエラー用指数バックオフおよび連続失敗カウントの誤適用を解消し、通常監視周期のまま `status == 2` への遷移を即座に捕捉できるようにした。あわせて `status == 2` 時の `streamData` 内 Stream ID フォールバック抽出（`roomId` 代用禁止は維持）、`staleTime=600000` クエリの削除、自動録画開始時の二重 `probe_room()` 廃止、および `start_auto()` / `_guard()` の失敗理由ログ出力を追加した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/tiktok.py` | modified | `TikTokProbe.backoff` フラグ追加、`_extract_stream_id()` による `streamId`/`stream_id`/`stream_id_str` および `streamData.pull_data.stream_data` 内 `common.stream_id` の抽出（`roomId` は代用しない）、`probe_room()` から `staleTime=600000` を削除、`record_tiktok_live()` に `initial_broadcast` 引数を追加して自動録画時の初回二重 `probe_room()` を省略 |
| `src/live_recorder_windows/monitor.py` | modified | `ProbeResult.backoff` と `_should_backoff()` を追加し、非障害の遷移状態（`status_1_ambiguous` / `status_3_ambiguous` 等）では指数バックオフも `consecutive_failures` 加算もせず既存バックオフを解除するよう修正（`ERROR` や `403`/`429` では引き続きバックオフ維持） |
| `src/live_recorder_windows/recorder.py` | modified | `Active.initial_broadcast` を追加して `start_auto()` から `_run_tiktok()` へ確定済み `Broadcast` を引き渡し、`start_auto()` のスキップ理由および `_guard()` の例外を秘匿済みで `logger.warning` へ記録 |
| `tests/test_m4_core.py` | added test | `test_tiktok_status_1_no_backoff_stream_id_fallback_and_no_double_probe` を追加 |

## Diff Highlights

- `src/live_recorder_windows/monitor.py`:
  - `_should_backoff(probe)` で `LIVE` / `OFFLINE` および `backoff=False` の遷移 `UNKNOWN` をバックオフ・障害カウント対象外とし、通常周期で次の巡回を継続する。
- `src/live_recorder_windows/tiktok.py`:
  - `_extract_stream_id(live_room)` でトップレベル `streamId` 欠落時も `streamData.pull_data.stream_data` 内 `common.stream_id` を抽出する一方、`roomId` のみの場合は引き続き `live_without_stream_id`（`UNKNOWN`）を維持。
  - `record_tiktok_live(..., initial_broadcast=...)` が確定済み `Broadcast` を受け取った場合は初回 `probe_room()` を省略して即座に `run_capture()` を開始。

## Tests Added or Updated

- `tests/test_m4_core.py::test_tiktok_status_1_no_backoff_stream_id_fallback_and_no_double_probe` — `status == 1`/`3` の非バックオフ・`consecutive_failures == 0`・直後 `status == 2` での `start_auto` 起動、`403`/`429`/`503` のバックオフ維持、`streamData` 内 `common.stream_id` 抽出と `roomId` 代用拒否、`staleTime` 未送信、および `initial_broadcast` 指定時の二重 `probe_room()` 回避を検証。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_m4_core.py tests/test_review_fixes.py -v` → `18 passed in 9.70s`
  - `.venv\Scripts\ruff.exe check src tests` → `All checks passed!`

## Deviations from Assessment

- 実機での「確認」ボタン実行により `状態確認：UNKNOWN（http_403_unconfirmed）` → 続いて `状態確認：UNKNOWN（共有外部枠超過または時計の不整合）` を確認し、参照実装（`fluxrozin/live-rec-lab` `trial/full-sdd-05` の `platforms/tiktok.py` / `supervisor.py`）を照合して以下を追加反映した：
  - `src/live_recorder_windows/tiktok.py`: `ROOM_API_URL` から末尾スラッシュ `/` を削除（`https://www.tiktok.com/api-live/user/room`）、パラメータを Streamlink 8.6.3・参照実装 B と一致する `{"aid": 1988, "sourceType": 54, "staleTime": 600000, "uniqueId": account.lower()}` へ整合。さらに `probe_room()` の共有枠上限をサービス絶対上限 `MONITOR_MAX_PER_MIN`（10 回/分）とし、定期監視レートを下げた際に手動「確認」用の余裕枠を確保できるようにした。加えて実機で `status == 2` 時に `live_without_stream_id` が返ることが確認されたため、利用者承認のもと `streamId` 欠落時に有効な `roomId` へフォールバックして `LIVE` 判定・自動録画を許可し、`TikTokCommentBuffer.verify()` も `roomId` フォールバック時は `roomId` 同士で照合するよう更新した（`docs/capture-spec.md` §4.1.2 も同期更新）。
  - `src/live_recorder_windows/monitor.py`: TikTok プローブで共有 `httpx.Client` を再利用して Cookie／コネクションを保持し、定期監視間隔を `(60.0 / rate) + 0.1` 秒へ調整して 60 秒窓の境界衝突を防止。さらに `ExternalHeld`（共有枠一時待機）時は `budget_wait=True` として配信者の `monitor_state`・`consecutive_failures`・バックオフを汚さずに見送るよう修正。
  - `src/live_recorder_windows/external.py`: 枠超過（`共有外部枠の上限に達しています（待機中）`）と時計不整合（`時計の不整合を検出しました`）のエラーメッセージを分離。

## Follow-ups

- `/speckit-bug-test slug=tiktok-room-status-1-backoff` による最終検証を実施する。
- バックエンドが稼働中の場合は変更反映のため再起動し、実配信で問題が残る場合は `/logs` に記録される `auto recording skipped` / `capture failed` の理由を確認する。
