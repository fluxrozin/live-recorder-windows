# Bug Fix: 配信者並べ替えでクリック選択後のキーボード矢印連続入力が 1 回で止まる不具合を解消

- **Slug**: streamers-keyboard-reorder-once
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

配信者一覧（`/streamers`）カスタム順モードでハンドルをクリック選択（`reorder.mode === "pointer"`）した後にキーボードの矢印キーを押すと、DOM 再配置（`tbody.appendChild`）でフォーカスが外れ 2 回目以降のキー入力が効かなくなっていた不具合を修正した。`moveReorder()` のフォーカス復元条件を `reorder.mode !== "drag"` へ広げ、クリック選択後も連続して矢印キー・`Enter` で移動・確定できるようにした。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/webui/static/js/app.js` | modified | `moveReorder()` 内のフォーカス復元条件を `reorder.mode === "keyboard"` から `reorder.mode !== "drag"` へ拡張 |
| `tests/test_web.py` | added test | Playwright 実ブラウザ回帰テスト `test_streamers_click_then_multiple_arrow_keys_reorder` を追加 |

## Diff Highlights

- `src/live_recorder_windows/webui/static/js/app.js` (`moveReorder`):
  - `if (handle && reorder.mode === "keyboard") handle.focus();` → `if (handle && reorder.mode !== "drag") handle.focus();`

## Tests Added or Updated

- `tests/test_web.py::test_streamers_click_then_multiple_arrow_keys_reorder` — 実ブラウザで 1 行目のハンドルをクリック選択後、`ArrowDown` を 2 回連続押下し `Enter` で保存すると順序が `[s2, s3, s1]` として確定・保存されることを検証。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_web.py::test_streamers_click_then_multiple_arrow_keys_reorder -v && .venv\Scripts\ruff.exe check src tests` → `1 passed in 5.19s` / `All checks passed!`

## Deviations from Assessment

なし。

## Follow-ups

- `/speckit-bug-test slug=streamers-keyboard-reorder-once` を実行して検証レポートを作成する。
