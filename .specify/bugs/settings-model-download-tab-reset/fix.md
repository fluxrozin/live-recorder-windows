# Bug Fix: 設定画面のモデル取得ボタン押下時にタブが「録画・保存」へ戻る不具合を修正

- **Slug**: settings-model-download-tab-reset
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

設定画面のモデル取得ボタン（`[data-model-download]`）押下時に実行されていた `location.reload()` を廃止し、`GET /api/v1/models` によるインプレース DOM 更新と SSE 変更イベント連携へ置き換えた。あわせて `initSettings()` で選択中タブを URL ハッシュ（`#cat-<index>`）と同期・復元するようにし、「音声字幕」タブのまま状態更新・トースト通知・未保存入力が保持されるようにした。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/webui/templates/settings.html` | modified | モデル行に `data-model-row`・`data-model-meta`・`data-model-error`・`data-model-badge` 属性を追加（インライン `style=` なし） |
| `src/live_recorder_windows/webui/static/js/app.js` | modified | `refreshModels()` によるモデル行のインプレース更新を追加、`[data-model-download]` ハンドラの `location.reload()` を廃止、SSE `change` イベント（`settings`/`speech`/`system`）での自動更新と `initSettings()` の URL ハッシュ `#cat-<index>` 同期・復元を追加 |
| `tests/test_web.py` | added test | Playwright 実ブラウザで「音声字幕」タブでのモデル取得クリック時にタブ維持・インプレース更新・SSE 完了反映・未保存入力保持・`#cat-3` 直接遷移を検証する回帰テストを追加 |

## Diff Highlights

- `src/live_recorder_windows/webui/static/js/app.js`:
  - `[data-model-download]` クリック時、`location.reload()` の代わりに `toast(...)` 後に `await refreshModels()` で該当モデル行のバッジ・メタ情報・エラー・ボタン状態をその場で更新する。
  - `initSettings()` の `selectTab(index, focus, syncHash = true)` で `history.replaceState(null, "", `#cat-${index}`)` を更新し、ページ初期化時に `location.hash` が `#cat-<index>` に一致する場合は該当タブを選択する。

## Tests Added or Updated

- `tests/test_web.py::test_settings_model_download_keeps_speech_tab_and_updates_in_place` — 実ブラウザ（Playwright）上で `/settings` を開き、「音声字幕」タブで未保存入力を保持したままモデル取得を押しても「録画・保存」タブへ飛ばされず「取得中」→「取得済み」へインプレース更新されること、および `/settings#cat-3` で「音声字幕」タブが初期選択されることを検証する。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_web.py -k "test_settings_model_download_keeps_speech_tab_and_updates_in_place" -v` → `1 passed in 8.20s`
  - `.venv\Scripts\pytest.exe tests/test_review_fixes.py -k "test_r05" -v` → `1 passed in 4.20s`（インライン `style=` ゼロ検査を含む）
  - `.venv\Scripts\ruff.exe check src tests` → `All checks passed!`

## Deviations from Assessment

なし（評価レポートの Preferred Remediation に沿って実装した）。

## Follow-ups

- `/speckit-bug-test slug=settings-model-download-tab-reset` による最終検証を実施する。
- 既にバックエンドが稼働中の場合は、静的アセット（`app.js`）とテンプレート（`settings.html`）の変更を反映するため、バックエンドを再起動（またはブラウザでキャッシュ更新）すること。
