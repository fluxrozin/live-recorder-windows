# Bug Verification: トレイアプリ初回起動時のバックエンド起動失敗修正の検証

- **Slug**: tray-backend-start-fail
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

修正・再ビルド済みの `LiveRecorder.exe` を用い、未初期化の通常対象（隔離 `LOCALAPPDATA`）および専用対象の双方で実機検証を実施した。トレイ起動前に `state/` が先行作成されないこと、`Target.initialize()` による初回設定コピー・所有確立からバックエンド `running` 到達、および所有確立後の `state/logs/tray.log` 出力まで正常に動作することを確認し、リグレッションや lint エラーも認められなかった。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, normal target) | 隔離一時 `LOCALAPPDATA` で `LiveRecorder.exe --project-root <repo>` を起動（Phase 1: 初回初期化、Phase 2: 空きポート設定後の起動・ログフラッシュ・停止） | pass | `config.toml`・`owner.json` が正常生成され `state/` 先行作成なし。空きポートで `state=running` 到達、`state/logs/tray.log` 出力、安全停止まで確認（既定ポート `8082` は環境側で既使用中のため Phase 2 は動的空きポートで確認） |
| Tray self-test | `LiveRecorder.exe --project-root <repo> --cli .venv/Scripts/live-recorder.exe --self-test`（隔離 `LOCALAPPDATA`） | pass | exit 0、`icons_loaded=true`、`timed_out=false`、ディレクトリ先行作成なし（`files_after_selftest=[]`） |
| New / updated tests | `.venv\Scripts\pytest.exe tests/test_lifecycle.py -n 0 -v` | pass | `2 passed in 32.35s`（専用対象での `LiveRecorder.exe` 初回起動〜`running`〜`tray.log` フラッシュ〜停止を含む） |
| Regression suite | `.venv\Scripts\pytest.exe tests/test_safety.py tests/test_review_fixes.py -v` | pass | `15 passed in 9.08s` |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!` |

## Output Excerpts

```text
# 隔離 LOCALAPPDATA での通常対象検証
port_8082_free= False
PHASE1_INIT_BY_TRAY_OK
PHASE2_NORMAL_RUNNING_OK {"state": "running", "url": "http://127.0.0.1:9895", "log_lines": 4}
PHASE2_CLEANUP_OK

# --self-test
selftest_rc= 0 out= {"backend_state":"stopped","cli_code":0,"config_loaded":false,"icons_loaded":true,"self_test":true,"timed_out":false}
files_after_selftest= []

# pytest & ruff
All checks passed!
tests\test_lifecycle.py ..                                               [100%]
============================= 2 passed in 32.35s ==============================
tests\test_safety.py ....                                                [ 26%]
tests\test_review_fixes.py ...........                                   [100%]
======================= 15 passed, 2 warnings in 9.08s ========================
```

## Residual Risks

- **修正前に作成された残骸ディレクトリ**: ユーザーの通常環境（`C:\Users\aoki\AppData\Local\live-recorder-windows`）には修正前の起動で作られたディレクトリが残っているため、中身に他データが無いことを確認した上で削除（または退避）してから起動する必要がある。
- **既定ポート `8082` の競合**: 現在の検証マシン上では `127.0.0.1:8082` が既に別プロセスで使用中（`port_8082_free=False`、`WinError 10048`）だった。通常起動時に `8082` が使用中の場合は、トレイがエラー状態（「復旧・保守...」表示）になるため、復旧ダイアログの「ポート・パス設定を変更...」から `server.web_port` を空きポートへ変更して再起動する運用となる。

## Recommendation

Close the bug — verified end-to-end across both isolated normal and dedicated targets using the rebuilt `LiveRecorder.exe` binary, with all lifecycle, safety, review-regression, and lint checks passing.
