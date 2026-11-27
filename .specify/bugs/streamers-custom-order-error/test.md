# Bug Verification: 配信者一覧の「カスタム順」ボタン 500 エラー解消

- **Slug**: streamers-custom-order-error
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

新規回帰テスト（新設 4 キー未記載の既存運用 `config.toml` での `PUT /api/v1/streamers/order-mode` 200 成功・保存検証）、全テストスイート 43 件、および `ruff` 静的解析がすべて通過し、リグレッションは検出されなかった。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, automated) | `.venv\Scripts\pytest.exe tests/test_web.py::test_custom_order_mode_succeeds_on_legacy_config_toml -v` | pass | 新設 4 キー欠落状態の既存 `config.toml` で `PUT /api/v1/streamers/order-mode`（`{"mode": "custom"}`）が 200 を返し、`streamer_order_mode = "custom"` と補完済み高度設定キーが保存されることを確認 |
| Regression suite | `.venv\Scripts\pytest.exe -q` | pass | 全 43 件合格（既存の `websockets` DeprecationWarning 2 件のみ） |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!`（違反 0 件） |

## Output Excerpts

```text
tests\test_web.py::test_custom_order_mode_succeeds_on_legacy_config_toml PASSED [100%]
============================== 1 passed in 1.56s ==============================

...........................................                         [100%]
All checks passed!
```

## Residual Risks

- なし（`apply_optional_defaults()` は `OPTIONAL_ADVANCED_KEYS` の 4 キーのみを対象としており、未知キー・必須キー欠落の検証契約も `tests/test_safety.py` で維持を確認済み）。

## Recommendation

Close the bug — verified end-to-end. 再現回帰テスト・全 43 件のテストスイート・`ruff` 静的解析がすべて通過したため、本バグはクローズ可能。
