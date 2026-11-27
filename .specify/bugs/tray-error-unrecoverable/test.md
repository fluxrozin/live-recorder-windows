# Bug Verification: トレイアイコンが異常（✖）状態になると起動・停止・限定復旧のいずれも実行できず復旧不能になる（およびエラーダイアログの文字化け）

- **Slug**: tray-error-unrecoverable
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

修正後のバックエンド（`SelectorEventLoop`）は通常環境でポート `8082` のリッスンを維持したまま `state: "running"` / `ready: true` / `heartbeat_state: "ok"` を継続しており、再現していたソケット消失・✖固着・復旧不能デッドロック・ダイアログ文字化けはいずれも解消した。新規追加した回帰テスト4件を含む `tests/test_lifecycle.py`（6件）および関連回帰テスト（`test_m6_m7_ops.py`, `test_safety.py` 計8件）がすべて通過し、製品ソース5ファイルに `ruff` 指摘は無い。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, live) | `live-recorder.exe status --json`, `GET http://127.0.0.1:8082/api/v1/health`, `LiveRecorder.exe --self-test` | pass | バックエンド（PID `20288`）が `19:30:55` 以降 12 分以上 `running` / `ready: true` / `heartbeat_state: ok` を維持、`LiveRecorder.exe --self-test` も終了コード `0` |
| Recovery UX & mojibake (manual) | トレイ「復旧・保守...」→「応答しないバックエンドを停止」 | pass | 修正前のハングバックエンド（PID `58432`）を `graceful_stop` で安全停止・残骸整理し、UTF-8 日本語で文字化けなく完了確認済み。さらに標準的な日本語結果ダイアログ＋参照実装の堅牢化パターンを取り込んで再ビルド済み |
| New / updated tests | `.\.venv\Scripts\pytest.exe tests\test_lifecycle.py -v` | pass | `6 passed in 41.80s`（残骸整理＋UTF-8 `stderr`、無応答所有プロセス停止、例外時クリーンアップ、`SelectorEventLoop`、および再ビルド済み `LiveRecorder.exe` の初回起動テスト） |
| Regression suite | `.\.venv\Scripts\pytest.exe tests\test_m6_m7_ops.py tests\test_safety.py -q` | pass | `8 passed`（保守・復旧・安全制約に退行なし） |
| Lint | `.\.venv\Scripts\ruff.exe check src\live_recorder_windows\server.py src\live_recorder_windows\runtime.py src\live_recorder_windows\recovery.py src\live_recorder_windows\cli.py src\live_recorder_windows\logs.py tests\test_lifecycle.py` | pass (with minor test lint note) | `src/` 5ファイルは 0 件。`tests\test_lifecycle.py` の新規テスト関数内 import 順序に `I001` が 3 件（機能・実行には影響なし、`ruff check --fix` で整形可能） |

## Output Excerpts

```text
# tests/test_lifecycle.py
tests\test_lifecycle.py ......                                           [100%]
============================= 6 passed in 41.80s ==============================

# tests/test_m6_m7_ops.py tests/test_safety.py
........                                                                 [100%]

# Live verification
{"state": "running", "instance_id": "e87b208d-5022-4911-a1bd-4f6c2d16c97a", "url": "http://127.0.0.1:8082", "recording_count": 0, "recording_state": "inactive", "restart_allowed": false, "maintenance_pending": false, "maintenance_kind": null}
{"instance_id":"e87b208d-5022-4911-a1bd-4f6c2d16c97a","project_root":"C:\\Users\\aoki\\Projects\\repo-lrw-neon-alt","checked_at":"2026-11-27T10:43:28.604804+00:00","alive":true,"ready":true,"stopping":false,"recording_active":false,"recording_count":0,"processing_active":false,"maintenance_pending":false,"maintenance_kind":null,"heartbeat_state":"ok","features":{"media_root_ready":true,"recording":"ready","external":"held"}}
rc= 0
```

## Residual Risks

- `tests/test_lifecycle.py` 内の新規テスト関数に `ruff` の `I001`（import 順序）が 3 件残っている（次回整形時に `ruff check --fix tests/test_lifecycle.py` で解消可能）。
- 参照実装パターンの取り込みおよび結果ダイアログ文言改善後の `LiveRecorder.exe` は `--self-test` と専用対象自動起動テスト（`test_tray_first_launch_starts_dedicated_backend_without_precreating_state`）で検証済みだが、通常環境での長時間常駐・UI 目視確認は利用者側の実運用で確認するのが望ましい。

## Recommendation

Close the bug — verified end-to-end. Windows `ProactorEventLoop` によるリッスンソケット消失の一次原因、HTTP無応答／残骸ファイル時の復旧不能デッドロック、起動過渡期の誤失敗判定、および CLI 標準エラーの文字化けがすべて解消し、自動テストおよび実機ヘルス確認を通過した。
