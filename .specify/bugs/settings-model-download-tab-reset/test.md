# Bug Verification: 設定画面のモデル取得ボタン押下時のタブ維持・インプレース更新の検証

- **Slug**: settings-model-download-tab-reset
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

Playwright 実ブラウザを用いた再現手順の再実行および全 Web・日次・レビュー回帰テストを実行した。「音声字幕」タブでモデル取得ボタンを押しても「録画・保存」タブへ飛ばされず、タブ維持・未保存入力保持・トースト表示・「取得中」→「取得済み」のインプレース更新、および `/settings#cat-3` でのタブ復元がすべて正常に動作し、リグレッションや lint エラーも認められなかった。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix) & New test | `.venv\Scripts\pytest.exe tests/test_web.py -n 0 -v`（`test_settings_model_download_keeps_speech_tab_and_updates_in_place` を含む全 3 件） | pass | 実ブラウザ上で再現手順 1〜4 を実行し、「音声字幕」タブ（`#tab-3`/`#cat-3`）維持・未保存入力保持・トースト表示・SSE 経由の「取得済み」反映・`/settings#cat-3` 初期選択を確認 |
| Regression suite | `.venv\Scripts\pytest.exe tests/test_m5_daily.py tests/test_review_fixes.py -v` | pass | `14 passed in 9.63s`（モデル取得 API、設定画面を含む全画面のインライン `style=` ゼロ検査等を含む） |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!` |

## Output Excerpts

```text
All checks passed!
tests\test_web.py ...                                                    [100%]
============================= 3 passed in 38.08s ==============================
tests\test_m5_daily.py ...                                               [ 21%]
tests\test_review_fixes.py ...........                                   [100%]
======================= 14 passed, 2 warnings in 9.63s ========================
```

## Residual Risks

- 既に稼働中のバックエンドがある場合は、テンプレート（`settings.html`）と静的アセット（`app.js`）の変更を反映するためにバックエンドの再起動（`app.js` は起動時のアセット版クエリ `?v=...` でキャッシュバスティングされる）が必要。

## Recommendation

Close the bug — verified end-to-end in a real Chromium/Chrome browser via Playwright with all web, daily, review-regression, and lint checks passing.
