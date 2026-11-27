# Bug Fix: 設定画面以外の全 9 ビューへ SSE 半リアルタイム部分更新を接続

- **Slug**: sse-live-refresh-missing
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

設定画面（`/settings`）以外の 6 ビュー（`/recordings`・`/recordings/{id}`・`/comments`・`/speech/cues`・`/system`・`/logs`）に不足していた `data-region` ラッパーと `/partials/*` エンドポイントをすべて実装・接続した。あわせて `app.js` で `logs` / `system` の `heartbeat` 連動更新と、`speech` / `system` イベント時の上部バッジ再取得（`refreshShell()`）を追加し、設定画面以外の全画面が入力・選択を妨げず半リアルタイムに更新されるようにした。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/web.py` | modified | `/partials/recordings/{session_id}`・`/partials/comments`・`/partials/speech/cues`・`/partials/system`・`/partials/logs` の 5 ルートおよび共通モデルヘルパーを追加 |
| `src/live_recorder_windows/webui/templates/recordings.html` | modified | 既存の `/partials/recordings` へ `data-region="recordings"` を接続 |
| `src/live_recorder_windows/webui/templates/recording_detail.html` / `_recording_detail_body.html` | modified / added | 録画詳細本文を部分テンプレート化し `data-region="recording_detail"` を接続 |
| `src/live_recorder_windows/webui/templates/comments.html` / `_comments_table.html` | modified / added | コメント一覧（セッション別・横断検索・一覧）の表部分を抽出し `data-region="comments"` を接続（匿名コメントの `@author_id` 表示も同期） |
| `src/live_recorder_windows/webui/templates/speech_cues.html` / `_speech_cues_table.html` | modified / added | 発話一覧テーブルを抽出し `data-region="speech_cues"` を接続 |
| `src/live_recorder_windows/webui/templates/system.html` / `_system_body.html` | modified / added | 左カラムの稼働テレメトリ領域を抽出し `data-region="system"` + `data-on-heartbeat="true"` を接続（右カラムの保護・バックアップ・復元フォームは非破壊） |
| `src/live_recorder_windows/webui/templates/logs.html` / `_logs_table.html` | modified / added | ログ一覧テーブルを抽出し `data-region="logs"` + `data-on-heartbeat="true"` を接続 |
| `src/live_recorder_windows/webui/static/js/app.js` | modified | SSE `change` イベント受信時は全領域を即時（0ms）反映（`state.inflight` で連続イベントを自動集約）、`logs` / `system`（`data-on-heartbeat="true"`）はイベント外でも `refresh_slow_ms`（既定 5 秒）周期で自動追従、さらに `speech` / `system` イベント時も `refreshShell()` を呼ぶよう拡張 |
| `tests/test_m5_daily.py` | updated test | 設定画面以外の全 9 ビューに `data-region` と `/partials/` があり、全 14 `/partials/*` ルートが 200 を返すこと（`/settings` には `data-region` が無いこと）を検証 |

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_m5_daily.py -v && .venv\Scripts\ruff.exe check src tests` → `4 passed in 4.75s` / `All checks passed!`

## Deviations from Assessment

- 利用者との協議に基づき、SSE `change` イベント発生時の反映遅延を全領域 0ms（即時、`state.inflight` による自動集約）へ統一し、イベント外の定期追従対象（`logs` / `system`）も 15 秒の `heartbeat` 待ちではなく `refresh_slow_ms`（既定 5 秒）周期のタイマーへ短縮した。

## Follow-ups

- `/speckit-bug-test slug=sse-live-refresh-missing` を実行して検証レポートを作成する。
