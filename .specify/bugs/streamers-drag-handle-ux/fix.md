# Bug Fix: 配信者カスタム順の掴み手を標準 6 点 SVG グリップへ変更し、選択状態を行全体で強調

- **Slug**: streamers-drag-handle-ux
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

配信者一覧（`/streamers`）カスタム順モードの左端ハンドルを、枠付きボタン内の Unicode `⋮⋮` から一般的な枠なし 6 点 SVG グリップアイコン（`#i-grip`）へ刷新した。あわせて、並べ替え選択時の視覚フィードバックをハンドル単体の塗りつぶしではなく行全体（アクセント背景＋左端 4px アクセントバー＋上下ボーダー＋移動先候補行ホバー）へ移し、操作性を向上させた。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/webui/templates/base.html` | modified | 共通 SVG スプライトに標準 6 点グリップ `<symbol id="i-grip" viewBox="0 0 16 16">` を追加 |
| `src/live_recorder_windows/webui/templates/_streamers_table.html` | modified | `.drag-handle` の中身を `⋮⋮` から `{{ ui.icon("grip") }}` へ置換（`aria-label`/`aria-pressed`/`draggable` 維持） |
| `src/live_recorder_windows/webui/static/css/app.css` | modified | `.drag-handle` を枠なし・背景透過の一般的なグリップ表現（`32×32px` ヒット領域・`grab`/`grabbing`）へ変更し、`tr.reorder-selected` に行全体の背景・左端 4px アクセントバー・上下ボーダーおよび `table[data-reordering="true"]` 時の移動先候補ホバーを追加 |
| `src/live_recorder_windows/webui/static/js/app.js` | modified | `syncReorderUI()` で `table.dataset.reordering = String(editing)` を同期 |
| `tests/test_web.py` | updated test | カスタム順画面に `href="#i-grip"` が出力され `⋮⋮` が廃止されたことを検証 |

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_web.py::test_custom_order_mode_succeeds_on_legacy_config_toml -v && .venv\Scripts\ruff.exe check src tests` → `1 passed in 1.82s` / `All checks passed!`

## Deviations from Assessment

なし。

## Follow-ups

- バックエンドを再起動（またはブラウザをスーパーリロード）して `/streamers` カスタム順の見た目・操作感を確認し、問題なければ `/speckit-bug-test slug=streamers-drag-handle-ux` を実行する。
