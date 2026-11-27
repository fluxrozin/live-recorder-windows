# Bug Verification: 音声字幕の孤立「待機中」滞留・CUDA `cublas64_12.dll` 読込失敗・Windows UTF-8 出力修正

- **Slug**: speech-subtitle-stuck-pending
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

新規回帰テスト（孤立 `pending` の自動・手動回復、`LoadLibraryW("cublas64_12.dll")` 実ロード、`-I` 子プロセスでの日本語 UTF-8 JSON 往復）、全テストスイート 41 件、および `ruff` 静的解析がすべて通過し、リグレッションは検出されなかった。実機でも `配信者C` の自動起動・`large-v3 / cuda` 推論完了および UTF-8 デコード修正後の正常化を確認済み。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, automated) | `.venv\Scripts\pytest.exe tests/test_m5_daily.py::test_speech_stranded_pending_recovery_and_cuda_dll_path -v` | pass | `_register_cuda_dlls()` の `PATH` 先頭追加＋`LoadLibraryW("cublas64_12.dll")` 成功、孤立 `pending` の `request_speech_regen` / `recover_pending(include_running=False)` 回復、未収束セッション保護、`speech_worker` の日本語 UTF-8 出力往復を確認 |
| Reproduction (post-fix, live) | 利用者環境でのバックエンド再起動後 `/speech` 実行確認 | pass | 初回再起動で `配信者C` の自動処理開始・`large-v3 / cuda` 9 秒推論完了を確認し、続けて発生した `cp932` 出力（`0x96`）を UTF-8 バイナリ出力＋`-X utf8` で解消後に `/speckit-bug-test` へ移行 |
| Regression suite | `.venv\Scripts\pytest.exe -q` | pass | 全 41 件合格（既存の `websockets` DeprecationWarning 2 件のみ） |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!`（違反 0 件） |

## Output Excerpts

```text
tests\test_m5_daily.py::test_speech_stranded_pending_recovery_and_cuda_dll_path PASSED [100%]
============================== 1 passed in 2.38s ==============================

.........................................                           [100%]
All checks passed!
```

## Residual Risks

- `SubtitlePipeline._worker()` の孤立 `pending` 自動回収は `queue.get(timeout=5.0)` 単位で動作するため、キューが空のアイドル状態で収束済み孤立 `pending` を拾うまでに最大 5 秒の待機が生じる（通常経路では `on_converged` が即座に投入するため影響なし）。
- Windows の CUDA 推論は `.venv` 内の `nvidia-cublas-cu12` / `nvidia-cudnn-cu12`（`uv.lock` 固定）に依存する。依存更新時は `LoadLibraryW("cublas64_12.dll")` の回帰テストで継続監視する。

## Recommendation

Close the bug — verified end-to-end. 自動テスト 41 件・`ruff` 静的解析・実機 GPU 推論のすべてで解消を確認できたため、本バグはクローズ可能。
