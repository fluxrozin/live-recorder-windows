# Bug Assessment: 配信者並べ替えでハンドル選択後のキーボード操作が最初の 1 回しか機能しない問題

- **Slug**: streamers-keyboard-reorder-once
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: medium

## Report (verbatim or summarized)

> 配信者並び替え時に、フォーカスした後、キーボードを入力すると、最初の1回しか機能しない

## Symptom

配信者一覧（`/streamers`）のカスタム順モードで並べ替えハンドルをクリックしてフォーカス・選択したあと、キーボードの矢印キー（`ArrowUp` / `ArrowDown`）を押すと 1 回目だけは移動するが、2 回目以降の矢印キーや `Enter` が一切反応しなくなる。本来はハンドルをクリックして選択した状態からでも、連続して矢印キーで移動し `Enter` で確定できるべきである。

## Reproduction

1. 配信者を 3 名以上登録した状態で `/streamers` を開き、「カスタム順」モードにする。
2. 任意の行の左端ハンドル（`.drag-handle`）をマウスでクリックして選択する（フォーカスがハンドルに当たり、`reorder.mode = "pointer"` で編集中になる）。
3. キーボードの `ArrowDown`（または `ArrowUp`）を 1 回押す → 行が 1 つ移動する。
4. 続けてもう一度 `ArrowDown`（または `Enter`）を押す → フォーカスが外れており何も反応しない。

## Suspected Code Paths

- `src/live_recorder_windows/webui/static/js/app.js:625-633` — ハンドルクリック時に `startReorder(id, "pointer")` を呼ぶため、ハンドルにフォーカスがある状態でも `reorder.mode` が `"pointer"` になる。
- `src/live_recorder_windows/webui/static/js/app.js:510-530` — `moveReorder()` 内の `applyDraftDom(reorder.draft)` が全行へ `tbody.appendChild(row)` を実行するため、ブラウザの仕様でフォーカス中のハンドル要素からフォーカスが外れて `document.body` へ戻る。直後の 528 行目が `if (handle && reorder.mode === "keyboard") handle.focus();` と `"keyboard"` モード限定になっているため、`"pointer"` モードから矢印キーを押した 1 回目の移動後にフォーカスが復元されない。
- `src/live_recorder_windows/webui/static/js/app.js:603-621` — `keydown` ハンドラは `event.target.closest("[data-handle]")` が存在する場合のみ `ArrowUp` / `ArrowDown` / `Enter` を処理するため、1 回目の移動でフォーカスを失うと 2 回目以降のキー入力がすべて無視される。

## Root Cause Hypothesis

`applyDraftDom()` による `tbody.appendChild(row)` の DOM 再挿入でハンドルからフォーカスが外れるにもかかわらず、`moveReorder()` のフォーカス復元条件が `reorder.mode === "keyboard"` に限定されていたため、クリックでハンドルを選択（`reorder.mode === "pointer"`）した後にキーボード矢印キーで移動すると 1 回目でフォーカスを失い 2 回目以降が反応しなくなっていた（confidence: high）。

## Proposed Remediation

**Preferred**: `src/live_recorder_windows/webui/static/js/app.js` の `moveReorder()` で、`reorder.mode !== "drag"`（`"keyboard"` および `"pointer"` の双方）の場合に DOM 再配置後に `handle.focus()` でフォーカスを確実に復元する。あわせて `applyDraftDom()` 前にハンドルへフォーカスがあった場合も復元する（`reorder.mode !== "drag"` なら常にアクティブハンドルへフォーカス維持）。

**Alternatives**:
- `keydown` ハンドラで `ArrowUp`/`ArrowDown` を押した瞬間に `reorder.mode = "keyboard"` へ切り替える案もあるが、`pointer` モードのまま「移動先の行をクリックして確定」する操作も併用できるよう、`reorder.mode` は維持しつつ `moveReorder()` で `reorder.mode !== "drag"` のときに `handle.focus()` を復元する Preferred 案の方が自然で両立できる。

**Files likely to change**:
- `src/live_recorder_windows/webui/static/js/app.js`
- `tests/test_web.py`

**Tests to add or update**:
- Playwright 実ブラウザテストで `/streamers` のカスタム順画面を開き、ハンドルをクリック選択した後に `ArrowDown` を 2 回連続押下→`Enter` で確定できること（2 回目以降もフォーカスが維持され順序が正しく移動・保存されること）を検証する。

## Risks & Considerations

- **ドラッグ操作への非干渉**: `reorder.mode === "drag"` の場合は `dragover` 中に `focus()` を呼ばないよう `reorder.mode !== "drag"` 条件を守る。
- **他の操作ボタンへの非干渉**: `moveReorder()` はハンドルまたは行の移動時にのみ呼ばれるため、「順序を保存」「取消」ボタンへの Tab 移動を妨げない。

## Open Questions

- なし。
