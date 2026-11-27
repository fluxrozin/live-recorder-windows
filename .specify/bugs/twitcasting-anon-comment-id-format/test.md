# Bug Verification: ツイキャス匿名コメントの `author_id` 保持および SRT/ASS 表記統一

- **Slug**: twitcasting-anon-comment-id-format
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

更新した単体テスト（匿名コメント `author_id` 保持および `(匿名コメント#23 | @c:tw1)` / `(匿名コメント | @c:tw2)` / `(匿名コメント)` の 3 パターン）、全テストスイート 42 件、および `ruff` 静的解析がすべて通過し、リグレッションは検出されなかった。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, automated) | `.venv\Scripts\pytest.exe tests/test_m5_daily.py tests/test_review_fixes.py::test_rv2_06_twitcasting_anon_ws_url_budget_and_collect_retry -v` | pass | `parse_comment()` の `author_id="c:tw1"` 保持および `format_comment_line()` の `(匿名コメント#23 | @c:tw1)`・`(匿名コメント | @c:tw2)`・`(匿名コメント)` 表記を確認 |
| Regression suite | `.venv\Scripts\pytest.exe -q` | pass | 全 42 件合格（既存の `websockets` DeprecationWarning 2 件のみ） |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!`（違反 0 件） |

## Output Excerpts

```text
tests\test_m5_daily.py ....                                              [ 80%]
tests\test_review_fixes.py .                                             [100%]
============================== 5 passed in 6.85s ==============================

..........................................                          [100%]
All checks passed!
```

## Residual Risks

- 修正前に DB へ保存済みの過去匿名コメント行は `author_id=NULL` のままのため、再生成時は `(匿名コメント#456)` / `(匿名コメント)` へフォールバックする（修正後に取得される新規コメントから `| @c:tw1` が付与される）。

## Recommendation

Close the bug — verified end-to-end. 単体再現テスト・全 42 件の回帰テスト・`ruff` 静的解析がすべて通過したため、本バグはクローズ可能。
