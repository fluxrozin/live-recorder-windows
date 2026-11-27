# Bug Verification: 配信者カスタム順の掴み手 SVG グリップ化および選択行ハイライト

- **Slug**: streamers-drag-handle-ux
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

Web・UI 回帰テスト 8 件（カスタム順画面での標準 6 点 SVG グリップ `#i-grip` 出力・`⋮⋮` 廃止・厳格 CSP・Playwright 実ブラウザテストを含む）および `ruff` 静的解析がすべて通過し、リグレッションは検出されなかった。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, automated) | `.venv\Scripts\pytest.exe tests/test_web.py tests/test_m5_daily.py -v` | pass | `/streamers` カスタム順画面で `.drag-handle` に `href="#i-grip"` が出力され `⋮⋮` テキストが廃止されたこと、および既存の Web UI・厳格 CSP・Playwright テスト全 8 件の合格を確認 |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!`（違反 0 件） |

## Output Excerpts

```text
tests\test_web.py ....                                                   [ 50%]
tests\test_m5_daily.py ....                                              [100%]

============================= 8 passed in 40.06s ==============================
All checks passed!
```

## Residual Risks

- 静的 CSS/JS（`app.css` / `app.js`）は `asset_v` クエリ付きで配信されるため、バックエンド再起動後にブラウザへ新しいデザイン（枠なし 6 点 SVG グリップ・選択行の左端 4px アクセントバー＆上下ボーダー）が即時反映される。

## Recommendation

Close the bug — verified end-to-end. 自動テスト 8 件および `ruff` 静的解析がすべて通過したため、本バグはクローズ可能。
