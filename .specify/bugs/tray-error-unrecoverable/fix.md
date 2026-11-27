# Bug Fix: トレイアイコンが異常（✖）状態になると起動・停止・限定復旧のいずれも実行できず復旧不能になる（およびエラーダイアログの文字化け）

- **Slug**: tray-error-unrecoverable
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

1. **一次原因の解消**: Windows の Python 3.12 既定 `ProactorEventLoop._start_serving()` が `AcceptEx` の一時 `OSError` で `sock.close()` を呼んでリッスンソケット（ポート 8082）だけを永久に閉じ、プロセスと `runtime.lock` が残存する事象を特定。`server.start()` を `asyncio.SelectorEventLoop` へ変更し、`asyncio` ロガーを `app.log` に接続、さらに `watch_stop()` へリッスンソケット消失検知の安全停止ウォッチドッグを追加した。
2. **復旧不能デッドロック・文字化けの解消**: 所有確認済みバックエンドの例外終了・残骸 `endpoint.json`/`stop.json` 残存・HTTP無応答（`run_lock` 保持中）時に起動・停止・限定復旧の全経路が詰まるデッドロックを解消し、あわせてトレイの起動待機誤判定（`state == "unknown"` かつ `childAlive == true`）と CLI 標準エラーの CP932/UTF-8 文字化けを修正した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/server.py` | modified | `asyncio.run(service.serve(sock), loop_factory=asyncio.SelectorEventLoop)` へ変更、`watch_stop()` に `sock.fileno() == -1` 検知追加、`endpoint.json` に `pid` / `pid_created_at` を記録、`stop.json`/`endpoint.json` の後始末を `finally:` へ移動、`uvicorn.Config(..., log_config=None)` と例外ログ記録を追加 |
| `src/live_recorder_windows/logs.py` | modified | `uvicorn.error` および `asyncio` ロガーを `app.log` の `RotatingFileHandler` に接続し、非コンソール起動時のエラー欠落を防止 |
| `src/live_recorder_windows/runtime.py` | modified | Windows プロセス作成時刻照合・安全終了ヘルパー追加、起動猶予内 HTTP 不通を `starting` 判定、`stop()` が `run_lock` 保持中の所有 `endpoint.json` へ停止要求を送れるよう改善 |
| `src/live_recorder_windows/recovery.py` | modified | `inspect()` に `stale_runtime_state` / `unresponsive_owned_process` / `unresponsive_pid` / `detail` を追加し、`clear_stale()` と `stop_unresponsive()` を実装 |
| `src/live_recorder_windows/cli.py` | modified | `main()` 入口で `sys.stdout` / `sys.stderr` を UTF-8 へ再設定（文字化け解消）、`recovery clear-stale --confirm` と `recovery stop-unresponsive --confirm` を追加 |
| `windows/client/src/main.cpp` | modified | `runCli()` に `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8` を設定、`pollStartProgress()` で `childAlive` 中の `unknown` を起動継続扱い、「復旧・保守...」ダイアログへ日本語詳細表示と明示確認付き「残骸実行情報を整理」「応答しないバックエンドを停止」ボタンを追加 |
| `windows/client/build/run/LiveRecorder.exe` | modified | `windows/client/build.ps1` で Release 再ビルド・`windeployqt` 実行 |
| `tests/test_lifecycle.py` | added tests | 残骸整理・UTF-8 `stderr`・無応答所有プロセス停止・例外終了時クリーンアップの3テストを追加 |

## Diff Highlights

- `src/live_recorder_windows/server.py`: `endpoint.json` に `pid` / `pid_created_at` を保存し、`finally:` ブロック内で自己所有の `stop.json` / `endpoint.json` を確実に削除。
- `src/live_recorder_windows/recovery.py`: `inspect()` で残骸実行情報（`stale_runtime_state`）およびロック保持＋HTTP無応答の所有プロセス（`unresponsive_owned_process`）を識別し、明示確認付き `clear_stale()` / `stop_unresponsive()` で安全に復旧可能とした。
- `src/live_recorder_windows/cli.py` & `windows/client/src/main.cpp`: CLI 側で `sys.stdout` / `sys.stderr` を UTF-8 化し、Qt 側 `runCli()` でも `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8` を設定することで日本語エラーダイアログの文字化けを解消。
- `windows/client/src/main.cpp`: `pollStartProgress()` で `state == "unknown" && childAlive` を `stillStarting` に含め、起動直後の誤失敗・二重起動を防止。

## Tests Added or Updated

- `tests/test_lifecycle.py::test_recovery_clear_stale_and_utf8_stderr` — 残骸 `endpoint.json`/`stop.json` 残存時の `stop` 失敗メッセージが UTF-8 で文字化けしないこと、`recovery inspect` が `stale_runtime_state=True` を返すこと、`recovery clear-stale --confirm` で `stopped` へ回復することを検証。
- `tests/test_lifecycle.py::test_recovery_stop_unresponsive_owned_process` — `runtime.lock` を保持したまま HTTP 応答しない所有プロセスに対し、`recovery inspect` が `unresponsive_owned_process=True` と PID を検出し、`recovery stop-unresponsive --confirm` で安全に終了・残骸整理して `stopped` に戻ることを検証。
- `tests/test_lifecycle.py::test_server_start_cleans_up_endpoint_on_serve_exception` — `Service.serve()` が例外終了しても `endpoint.json` / `stop.json` が残らないことを検証。
- `tests/test_lifecycle.py::test_server_start_uses_selector_event_loop_on_windows` — Windows で `server.start()` が `SelectorEventLoop` を使用することを検証。

## Local Verification

- Commands run:
  - `.\windows\client\build.ps1` → 成功（`LiveRecorder.exe` リンク・`windeployqt` 完了）
  - `.\.venv\Scripts\pytest.exe tests\test_lifecycle.py -v` → `6 passed in 40.74s`（既存2件＋新規4件、`SelectorEventLoop` 検証および再ビルド済み `LiveRecorder.exe` を使う `test_tray_first_launch_starts_dedicated_backend_without_precreating_state` を含む）
- Manual checks:
  - 利用者許可のうえ既存ロック中プロセス（PID `66228` / `49644`）を停止し、`live-recorder.exe recovery clear-stale --confirm` で通常環境の残骸 `endpoint.json` を整理、`live-recorder.exe status --json` が `state="stopped"` に回復したことを確認。

## Deviations from Assessment

なし（評価レポートの Preferred 方針および文字化け修正方針に沿って適用）。

## Follow-ups

- 今後万一バックエンドが再度 HTTP 無応答・高CPU状態になった場合は、`app.log` に記録されるようになった `uvicorn.error` および未処理例外トレースバックから一次原因を追跡できる。
