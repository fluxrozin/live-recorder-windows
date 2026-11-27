# Bug Verification: 配信者並べ替え時のクリック選択後キーボード連続入力

- **Slug**: streamers-keyboard-reorder-once
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

Playwright 実ブラウザ回帰テスト（ハンドルクリック選択後に `ArrowDown` を 2 回連続押下し `Enter` で保存・順序 `[s2, s3, s1]` を確認）を含む `tests/test_web.py` 全 5 件および `ruff` 静的解析がすべて通過し、リグレッションは検出されなかった。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, Playwright) | `.venv\Scripts\pytest.exe tests/test_web.py -v` | pass | 実ブラウザで 1 行目ハンドルをクリック選択→`ArrowDown`×2→`Enter` でフォーカスを失わず移動・保存できること、および既存 Web UI・縦貫テスト全 5 件の合格を確認 |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!`（違反 0 件） |

## Output Excerpts

```text
tests\test_web.py .....                                                  [100%]

============================= 5 passed in 41.33s ==============================
All checks passed!
```

## Residual Risks

- なし（ドラッグ操作 `reorder.mode === "drag"` 時は `focus()` を呼ばないため、既存のドラッグ＆ドロップ動作への影響もない）。

## Recommendation

Close the bug — verified end-to-end. Playwright 実ブラウザ再現テスト・Web 回帰テスト全 5 件・`ruff` 静的解析がすべて通過したため、本バグはクローズ可能。
