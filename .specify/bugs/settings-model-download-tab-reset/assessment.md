# Bug Assessment: 設定画面のモデル取得ボタン押下時に「録画・保存」タブへ飛ばされる

- **Slug**: settings-model-download-tab-reset
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: medium

## Report (verbatim or summarized)

> 設定のモデル取得ボタンを押すと、「録画・保存」タブに飛ばされる

## Symptom

設定画面（`/settings`）の「音声字幕」タブ（カテゴリ 3）にある「モデルを取得」ボタンを押すと、モデル取得 API の受付直後に画面全体がリロードされ、初期選択タブである「録画・保存」タブ（カテゴリ 1）へ強制的に切り替わってしまう。期待される動作は、「音声字幕」タブにとどまったままモデルの状態表示が「取得中」へ更新され、受付トースト通知や他の未保存設定入力が保持されることである。

## Reproduction

1. Web 管理画面で `/settings` を開く（初期状態では「録画・保存」タブ `ci == 1` が選択されている）。
2. 左側の設定カテゴリから「音声字幕」タブ（`tab-3` / `cat-3`）を選択する。
3. 「モデル管理（明示取得のみ）」セクションで、未取得または失敗状態のモデルの「モデルを取得」（または「再試行」）ボタン（`[data-model-download]`）をクリックする。
4. `POST /api/v1/models/<model_name>/download` が 200 OK を返すと、`app.js` が `location.reload()` を実行し、ページ全体が再読み込みされて初期タブの「録画・保存」（`tab-1` / `cat-1`）へ戻される。

## Suspected Code Paths

- `src/live_recorder_windows/webui/static/js/app.js:680-687` — `[data-model-download]` クリックハンドラが `POST /api/v1/models/{name}/download` 成功時に `location.reload()` を実行しているため、ページ全体が再読み込みされる（直前の `toast(...)` もリロードで即座に消える）。
- `src/live_recorder_windows/webui/templates/settings.html:9, 17, 49-69` — 初期表示タブが `loop.index0 == 1`（`settings_meta.py:5` の `CATEGORIES[1]`＝「録画・保存」）に固定されており、モデル取得ボタンは `ci == 3`（「音声字幕」）パネル内に配置されている。
- `src/live_recorder_windows/webui/static/js/app.js:283-333` (`initSettings`) — 選択中タブを URL ハッシュやストレージへ保存・復元する仕組みがないため、ページリロード時は必ずテンプレートの初期タブ（`ci == 1`＝「録画・保存」）に戻る。

## Root Cause Hypothesis

モデル取得ボタンのクリックハンドラ（`app.js:680-687`）が、モデルのバッジ・ボタン状態をクライアント側で部分更新する代わりに `location.reload()` で `/settings` 全体を再読み込みしていることが直接原因である。`/settings` のテンプレート（`settings.html:9,17`）は既定タブを `index == 1`（「録画・保存」）として描画し、`initSettings()` も選択タブを URL ハッシュ等で復元しないため、リロードのたびに「音声字幕」タブから「録画・保存」タブへ戻される。さらに、未保存の設定入力がある状態でモデル取得を押すとリロードによる `beforeunload` 確認や入力破棄も引き起こす。（確信度: **high** — 該当コード経路と症状が完全に一致）

## Proposed Remediation

**Preferred**:
1. **`location.reload()` を廃止してモデル行の DOM をインプレース更新する（`src/live_recorder_windows/webui/templates/settings.html`, `src/live_recorder_windows/webui/static/js/app.js`）**:
   - `settings.html` のモデル行に識別属性（例：`data-model-row="{{ m.name }}"`、`data-model-badge`、`data-model-error`、`data-model-rev`）を付与する。
   - `app.js` の `[data-model-download]` ハンドラで `POST /api/v1/models/{name}/download` が成功した際は `location.reload()` を呼ばず、応答または `GET /api/v1/models` の結果から該当行（または全モデル行）のバッジ（「取得中」「取得済み」「取得失敗」「未取得」）・エラー表示・ボタン活性状態とラベル（「モデルを取得」/「再試行」）をその場で更新し、`toast(...)` をそのまま表示し続ける。
   - 必要に応じて、モデル状態変更の SSE イベント（`"settings"` / `"system"` / `"speech"`）受信時にも `/api/v1/models` を取得してモデル行を自動更新できるようにすると、取得完了・失敗も「音声字幕」タブのままリアルタイム反映される。
2. **設定タブの URL ハッシュ同期を追加する（`src/live_recorder_windows/webui/static/js/app.js`）**:
   - `initSettings()` でタブ切替時に `history.replaceState(null, "", `#cat-${index}`)` を更新し、初期表示時に `location.hash` が `#cat-<0..5>` に一致する場合はそのタブを選択する。これにより、手動リロードやリンク遷移でも選択中タブが維持される。

**Alternatives**:
- `location.reload()` を残したまま URL ハッシュ（`#cat-3`）だけでタブを復元する案。
  - **トレードオフ**: タブ遷移自体は抑えられるが、受付トースト通知がリロードで消える問題や、他の設定項目に未保存変更がある場合の `beforeunload` 警告・入力消失が残るため、インプレース更新の方が望ましい。

**Files likely to change**:
- `src/live_recorder_windows/webui/templates/settings.html`
- `src/live_recorder_windows/webui/static/js/app.js`
- `tests/test_web.py`（または Playwright UI テスト）

**Tests to add or update**:
- 設定画面で「音声字幕」タブを開いて `[data-model-download]` をクリックしたとき、ページリロードが発生せず「音声字幕」タブ（`#tab-3` が `aria-selected="true"`、`#cat-3` が表示）のまま維持され、該当モデルのバッジが「取得中」に変わりボタンが無効化され、トースト通知が表示されることのテスト。
- `/settings#cat-3` を直接開いた（またはリロードした）際に「音声字幕」タブが初期選択されることのテスト。

## Risks & Considerations

- **未保存設定の保護**: `location.reload()` を廃止することで、設定画面で他の項目を編集中にモデル取得を押しても未保存の変更が失われなくなる。
- **インラインスタイル禁止契約**: テンプレートおよび JS での DOM 更新時は既存のクラス（`badge`, `badge-cmt`, `pulse`, `field-error` 等）のみを使用し、`style=` 属性を追加しないこと（`tests/test_review_fixes.py` の `style=` 検査を維持）。

## Open Questions

なし（コード上の原因・修正方針ともに明確）。
