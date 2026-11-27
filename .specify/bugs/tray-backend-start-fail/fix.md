# Bug Fix: トレイアプリ初回起動時の `state` 先行作成によるバックエンド起動失敗を修正

- **Slug**: tray-backend-start-fail
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

Qt トレイクライアント（`windows/client/src/main.cpp`）がバックエンド初回初期化より前に `state/logs/tray.log` を先行作成していた問題を解消し、`.live-recorder-owner.json` による所有確立まではログをメモリバッファへ保持して確立後にフラッシュするよう修正した。あわせて `onStart()` の起動完了待機ポーリング（子プロセス生存確認＋有限タイムアウト＋失敗時の明確なエラー表示）、`refreshStatus()` の `starting`/`stopping` 遷移対応、および初回起動成功後の実効設定再取得を追加した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `windows/client/src/main.cpp` | modified | `logLine()` の所有確認（`.live-recorder-owner.json`）とメモリバッファリング／フラッシュ、`isProcessAlive()`、`onStart()` の起動待機ポーリング（`pollStartProgress()`）、`refreshStatus()` の `starting`/`stopping` 対応および初回起動成功後の `bootstrapConfig(false)` 再実行を追加 |
| `windows/client/build/run/LiveRecorder.exe` | modified | `windows/client/build.ps1` により再ビルド |
| `tests/test_lifecycle.py` | added test | 未初期化の専用対象に対する `LiveRecorder.exe` 初回起動〜バックエンド `running` 到達〜`tray.log` フラッシュ〜安全停止の回帰テストを追加 |

## Diff Highlights

- `windows/client/src/main.cpp`:
  - `isStateDirOwned()` で `state/.live-recorder-owner.json` の存在を確認し、未確立の間は `pendingLogs_`（上限 200 行）に保持して `mkpath` を行わない。所有確立後に `flushPendingLogs()` で `state/logs/tray.log` へ一括出力する。
  - `onStart()` で `QProcess::startDetached(..., &pid)` により PID を取得し、`pollStartProgress()` で 500ms 間隔・最大 `kBootstrapTimeoutMs`（15 秒）の間 `status --json` と子プロセス生存（`OpenProcess` + `WaitForSingleObject`）を確認。即終了やタイムアウト時は黙って `stopped` に戻さず `error` 状態（復旧・保守メニュー表示）へ遷移する。
  - `refreshStatus()` に `state == "starting" || state == "stopping"` の継続待機分岐と、`state == "running"` 到達時に `!configLoaded_` なら `bootstrapConfig(false)` を実行して実効設定を取得する処理を追加した。

## Tests Added or Updated

- `tests/test_lifecycle.py::test_tray_first_launch_starts_dedicated_backend_without_precreating_state` — `state/` と `data/` が未作成の専用対象でビルド済み `LiveRecorder.exe` を起動し、トレイがバックエンドを `running` 状態まで自動起動できること、`.live-recorder-owner.json` 作成後に `state/logs/tray.log` へログが書き出されること、終了・安全停止まで完了することを検証する。

## Local Verification

- Commands run:
  - `& .\windows\client\build.ps1` → exit 0（`LiveRecorder.exe` 再ビルドおよび `windeployqt` 完了）
  - `& .venv\Scripts\pytest.exe tests/test_lifecycle.py -n 0 -v` → `2 passed in 26.34s`
  - `& .venv\Scripts\ruff.exe check tests/test_lifecycle.py` → `All checks passed!`
- Manual checks: 既存の通常環境（`%LOCALAPPDATA%\live-recorder-windows`）はワークスペース外のため本修正では未変更（下記 Follow-ups を参照）。

## Deviations from Assessment

なし（評価レポートの Preferred Remediation に沿って実装した）。

## Follow-ups

- 修正前にトレイを起動済みの通常環境では、`%LOCALAPPDATA%\live-recorder-windows\state\logs\tray.log` のみが先行作成されているため、`Target.initialize()` の所有保護チェックにより初回起動が拒否される。`%LOCALAPPDATA%\live-recorder-windows` に `state\logs\tray.log` 以外のデータが無いことを確認した上でフォルダを削除（または退避）してから `LiveRecorder.exe` を起動すること。
- `/speckit-bug-test slug=tray-backend-start-fail` による最終検証を実施する。
