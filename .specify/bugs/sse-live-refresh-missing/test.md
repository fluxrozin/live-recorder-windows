# Bug Verification: 設定画面以外の全 9 ビューへの SSE 即時部分更新接続

- **Slug**: sse-live-refresh-missing
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

設定画面以外の全 9 ビューの `data-region` / `/partials/*` 接続確認および全 14 `/partials/*` ルートの 200 応答確認、Playwright 実ブラウザテストを含む回帰テスト 20 件、さらに `ruff` 静的解析がすべて通過し、リグレッションは検出されなかった。実機バックエンドも `http://127.0.0.1:8082` で正常稼働を確認済み。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, automated) | `.venv\Scripts\pytest.exe tests/test_m5_daily.py tests/test_web.py tests/test_review_fixes.py -v` | pass | 全 9 ビュー（`/`, `/streamers`, `/recordings`, `/recordings/{id}`, `/comments`, `/speech`, `/speech/cues`, `/system`, `/logs`）の `data-region`＋全 14 `/partials/*` 200 応答、`/settings` の `data-region` 非付与、Playwright 実ブラウザテストおよび既存回帰テスト全 20 件合格 |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!`（違反 0 件） |

## Output Excerpts

```text
tests\test_m5_daily.py ....                                              [ 20%]
tests\test_web.py .....                                                  [ 45%]
tests\test_review_fixes.py ...........                                   [100%]
======================= 20 passed, 2 warnings in 51.06s =======================
All checks passed!
```

## Residual Risks

- `logs` および `system` のイベント外変化は `refresh_slow_ms`（既定 5 秒）周期タイマーで自動追従するため、入力中・テキスト選択中・ダイアログ表示中・一時停止中・非表示タブ時は自動抑止される。

## Recommendation

Close the bug — verified end-to-end. 全 9 ビューの SSE 即時部分更新接続・全 14 パーシャルルート・20 件のテストスイートおよび `ruff` 静的解析がすべて通過したため、本バグはクローズ可能。
