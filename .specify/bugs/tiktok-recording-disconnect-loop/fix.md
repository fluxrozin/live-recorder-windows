# Bug Fix: TikTok 録画の約5秒切断・再開始ループ解消、Streamlink 診断可視化および Referer/共有クライアント整備

- **Slug**: tiktok-recording-disconnect-loop
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

TikTok 自動録画で再試行予算枯渇・バックオフ待機中にもかかわらず監視ループが毎巡回 `start_auto()` を再起動し、0 バイト失敗時にも `late_receive_wait_seconds`（5 秒）待機して「約5秒で切れる→再開始」を無限反復していた問題を解消した。あわせて外部 Streamlink 子プロセスの `stderr` を `DEVNULL` で破棄していた設計を改めて URL クエリ・秘密情報秘匿済みでログ・`collection_gaps` へ記録するようにし、`copy_tiktok()` への `Referer`/`Origin` ヘッダ付与および TikTok 監視・再照合間の `httpx.Client` 共有を追加した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/logs.py` | modified | `Cookie`/`Set-Cookie` を `SECRET_REDACT_RE` に追加し、URL クエリ文字列を `?[REDACTED]` へ秘匿する `redact_diagnostic()` を追加 |
| `src/live_recorder_windows/media.py` | modified | `capture_stream()` で外部配信（`is_external=True`）時も子プロセス `stderr` を一時ファイルへ捕捉し、秘匿済み要約・終了コード・書込バイト数・タイムアウト種別を `diagnostics_out` および `logger.warning` へ記録 |
| `src/live_recorder_windows/capture.py` | modified | 空試行時の `collection_gaps.reason` へ終了コード・秘匿済み stderr 要約を追記し、`valid_segments == 0` のときは `late_receive_wait_seconds`（5 秒）待機をスキップして即収束するよう修正 |
| `src/live_recorder_windows/retry_budget.py` | modified | 同一 `broadcast_id` の自動録画予算（`auto:{broadcast_id}:recording`）が `retry_exhausted` または `backoff_waiting` かを判定する `is_auto_recording_blocked()` を追加 |
| `src/live_recorder_windows/monitor.py` | modified | `_handle_state()` の `start_auto()` 前に `is_auto_recording_blocked()` を確認して無限再起動を防止。`make_probe_fn()` に TikTok 専用の `tiktok_http_client` 引数を追加 |
| `src/live_recorder_windows/streamlink_child.py` | modified | `copy_tiktok()` の `Streamlink` セッションへ `Referer: https://www.tiktok.com/` および `Origin: https://www.tiktok.com` を設定 |
| `src/live_recorder_windows/tiktok.py` | modified | `record_tiktok_live()` の `_recheck_same_stream()` 失敗・非 LIVE 応答時に秘匿済み理由を `logger.warning` へ記録 |
| `src/live_recorder_windows/recorder.py` | modified | `Recorder` に任意の `tiktok_http_client` を受け取り `record_tiktok_live(..., http_client=...)` へ引き渡すよう拡張 |
| `src/live_recorder_windows/server.py` | modified | 実接続許可時に TikTok 用の共有 `httpx.Client` を `make_probe_fn(..., tiktok_http_client=...)` と `Recorder(..., tiktok_http_client=...)` で共有（TwitCasting の BasicAuth クライアントとは分離） |
| `tests/test_m4_core.py` | added test | `test_tiktok_disconnect_loop_prevention_diagnostics_and_headers` を追加 |

## Diff Highlights

- `src/live_recorder_windows/monitor.py` (`_handle_state`):
  - `is_broadcast_auto_suppressed()` に続けて `is_auto_recording_blocked(self.engine, existing_bid)` を確認し、再試行上限到達後またはバックオフ待機中の自動再開始・Euler 枠消費を停止。
- `src/live_recorder_windows/capture.py` (`run_capture`):
  - `if not stop.is_set() and late_wait > 0 and valid_segments > 0:` とし、映像 0 バイトの失敗セッションで 5 秒間「録画中」のまま滞留する現象を解消。
- `src/live_recorder_windows/media.py` (`capture_stream`):
  - `stderr=diagnostics` を全プラットフォームで有効化し、`_summarize_stderr()` で URL クエリ・秘密情報を秘匿したうえで終了コード・バイト数とともに `logger.warning` へ出力。

## Tests Added or Updated

- `tests/test_m4_core.py::test_tiktok_disconnect_loop_prevention_diagnostics_and_headers` — URL クエリ・秘密情報の秘匿、`backoff_waiting` / `retry_exhausted` 時に `MonitorScheduler` が `start_auto()` を再起動しないこと、`valid_segments == 0` 時に `run_capture()` が 5 秒待機せず即収束し `collection_gaps` へ終了コード・秘匿済み stderr を記録すること、および `copy_tiktok()` が `Referer`/`Origin` を設定することを検証。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_m4_core.py tests/test_capture.py tests/test_review_fixes.py -v` → `21 passed in 12.74s`
  - `.venv\Scripts\pytest.exe tests/test_m4_core.py -v && .venv\Scripts\ruff.exe check src tests` → `8 passed in 2.48s` / `All checks passed!`
- Manual checks: 実配信接続は未実施（実機バックエンド再起動後のログ確認を Follow-ups に記載）。

## Deviations from Assessment

- `assessment.md` の Files likely to change に記載のなかった `src/live_recorder_windows/server.py` を 1 箇所変更し、TikTok 監視（`make_probe_fn`）と録画再照合（`Recorder` → `record_tiktok_live`）が同一の `httpx.Client` を共有しつつ、TwitCasting 用の BasicAuth クライアントへ影響しないよう `make_probe_fn(..., tiktok_http_client=...)` として分離した。

## Follow-ups

- `/speckit-bug-test slug=tiktok-recording-disconnect-loop` を実行して修正の検証レポートを作成する。
- バックエンドを再起動したうえで TikTok 実配信を観測し、万一 403 が継続する場合は `/logs` に新しく記録される `streamlink attempt ended platform=tiktok ... detail=...` および `tiktok recheck_live ...` の内容を確認する。
