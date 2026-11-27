# Bug Assessment: 配信者カスタム順のドラッグハンドル形状と選択行ハイライトの視認性改善

- **Slug**: streamers-drag-handle-ux
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: low

## Report (verbatim or summarized)

> 配信者カスタム順における、左端の掴み手が、一般的なデザインじゃなくて分かりにくい。クリックされた状態が分かるようにしているためだと理解できるが、それなら、掴み手は一般的なデザインで、行全体を選択されたとわかるデザインにすればいいのでは？

## Symptom

配信者一覧（`/streamers`）のカスタム順モードで表示される左端の並べ替えハンドルが、Unicode 文字 `⋮⋮` を枠付き・背景付きの正方形ボタンに入れた見た目のため「一般的なドラッグ用グリップ」として直感的に認識しにくい。また選択時（クリック／キーボード選択時）はハンドルだけが塗りつぶし強調される一方、行全体（`tr.reorder-selected`）の強調が薄い 9% 背景色のみで、どの行が選択・移動中なのか分かりにくい。

## Reproduction

1. 配信者を 2 名以上登録した状態で `/streamers` を開き、「カスタム順」モードへ切り替える。
2. 各行左端の並べ替えハンドル（`.drag-handle`）を確認すると、枠線・背景色付きのボタン内にテキスト `⋮⋮` が描画されている。
3. ハンドルをクリックまたは Space キーで選択すると、ハンドル自体が塗りつぶしになるが、行全体の選択強調は薄い背景色（`9%`）のみで目立たない。

## Suspected Code Paths

- `src/live_recorder_windows/webui/templates/_streamers_table.html:33` — `<button ... class="drag-handle">⋮⋮</button>` としてフォント依存の Unicode 文字 `⋮⋮` を直接描画している。
- `src/live_recorder_windows/webui/templates/base.html:14-25` — 共通 SVG スプライト定義に標準的な 6 点グリップアイコン（`i-grip` 等）が存在しない。
- `src/live_recorder_windows/webui/static/css/app.css:199-204` — `.drag-handle` に常時 `border: 1px solid var(--lr-border-strong); background: var(--lr-surface-sub);` が付いており、一般的な枠なしグリップではなく四角いボタンに見える。また `tr.reorder-selected` は `color-mix(in srgb, var(--lr-accent) 9%, #fff)` のみで、行全体の選択状態が弱い。

## Root Cause Hypothesis

並べ替えハンドルの選択状態（`aria-pressed="true"`）をハンドルボタン自体の塗りつぶしで表現する設計にした結果、常時ボタン枠が付いた非標準的な見た目になり、行全体の選択表現が弱くなっていたため（confidence: high）。

## Proposed Remediation

**Preferred**: 掴み手は一般的な「枠なし 6 点 SVG グリップ」に統一し、選択状態の主たる視覚表現を行全体（`tr.reorder-selected`）へ移す。

1. **標準 6 点 SVG グリップアイコンの追加（`base.html` / `_streamers_table.html`）**:
   - `base.html` の SVG スプライトへ 2 列×3 行の 6 点グリップ `<symbol id="i-grip" viewBox="0 0 16 16">`（`<circle>` 6 点、`fill="currentColor"`）を追加する。
   - `_streamers_table.html:33` の `⋮⋮` を `{{ ui.icon("grip") }}` へ置き換える（`aria-label`・`aria-pressed`・`draggable="true"`・`data-handle` はそのまま維持）。
2. **掴み手の標準化と行全体の選択強調（`app.css`）**:
   - `.drag-handle` を枠なし・背景透過の一般的なグリップ表現へ変更（ヒット領域 `32px×32px`・`cursor: grab`・ホバー時の控えめな背景・`:focus-visible` のフォーカスリングは維持、`aria-pressed="true"` 時は `color: var(--lr-accent); cursor: grabbing;` の控えめな変化に留める）。
   - `tr.reorder-selected` に行全体の明確な選択表現を付与する（濃いめのアクセント背景、左端セルへの 4px アクセントバー `box-shadow: inset 4px 0 0 var(--lr-accent)`、上下のアクセント枠線）。
   - 並べ替え編集中（`table[data-reordering="true"]`）に他行をホバーした際の移動先ヒントも追加可能（任意、`app.js:syncReorderUI()` で `table.dataset.reordering` を同期）。

**Alternatives**:
- Unicode `⋮⋮` のまま枠だけ外す案もあるが、Windows 環境のフォント（Yu Gothic UI / Noto Sans JP）間で縦横比や中央揃えがぶれるため、SVG スプライトの 6 点グリップを使う Preferred 案の方が視認性・一貫性が高い。

**Files likely to change**:
- `src/live_recorder_windows/webui/templates/base.html`
- `src/live_recorder_windows/webui/templates/_streamers_table.html`
- `src/live_recorder_windows/webui/static/css/app.css`
- `src/live_recorder_windows/webui/static/js/app.js`（編集中 `data-reordering` 付与時）
- `tests/test_web.py`（必要に応じて HTML / CSS 回帰確認）

**Tests to add or update**:
- `/streamers` カスタム順画面で `.drag-handle` に SVG グリップ（`#i-grip`）が出力され、`⋮⋮` テキストが廃止されていること、`aria-pressed`・キーボード／ポインタ並べ替え機能が壊れていないことの確認テスト。

## Risks & Considerations

- **WCAG 2.2 AA / コントラスト・操作性**: 枠を外しても `32×32px` のクリック領域、十分なアイコンコントラスト（`var(--lr-text-sub)` → ホバー／選択時 `var(--lr-accent)`）、キーボード操作時の明確なフォーカスリング、および `aria-pressed` 属性を維持すること。
- **厳格 CSP 遵守**: インライン `style` を増やさず、すべて `app.css` のクラスと SVG スプライトで完結させること。

## Open Questions

- なし。
