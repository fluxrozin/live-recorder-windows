# Bug Assessment: 設定画面以外の 6 ビューで SSE 半リアルタイム部分更新が未接続になっている問題

- **Slug**: sse-live-refresh-missing
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: medium

## Report (verbatim or summarized)

> 設定画面以外の全画面は画面の更新をかけて半リアルタイムで情報が更新されるべきだが、そうなっていないように見える

## Symptom

設定画面（`/settings`）以外の 9 ビューのうち、SSE による半リアルタイム部分更新（`data-region` / `/partials/*`）が接続されているのは `/`（ダッシュボード）・`/streamers`（配信者管理）・`/speech`（音声字幕）の 3 画面のみで、残る **6 ビュー（`/recordings`・`/recordings/{id}`・`/comments`・`/speech/cues`・`/system`・`/logs`）が手動リロードするまで一切更新されない**。また上部バッジ（`字幕処理中` 等）も `speech` / `system` イベントだけでは即時再取得されない。

## Reproduction

1. `/recordings`・`/recordings/{id}`・`/comments`・`/speech/cues`・`/system`・`/logs` のいずれかを開く。
2. 別タブまたはバックグラウンドで録画開始・終了、コメント受信、音声字幕生成、ログ出力、ストレージ照合などを発生させる。
3. 上記 6 ビューの本文領域には `data-region` 属性が無いため、SSE の `change` / `heartbeat` イベントが届いても画面内容が更新されず、ブラウザ手動リロードが必要になる。

## Suspected Code Paths

- `src/live_recorder_windows/webui/templates/recordings.html:29` — `web.py:92` に `/partials/recordings` が実装済みであるにもかかわらず、`{% include "_rec_table.html" %}` に `data-region` / `data-src` / `data-on` ラッパーが付いていない。
- `src/live_recorder_windows/webui/templates/recording_detail.html` — 録画詳細本文に `data-region` と `/partials/recordings/{session_id}` が未実装。
- `src/live_recorder_windows/webui/templates/comments.html` — コメント一覧本文に `data-region` と `/partials/comments` が未実装（録画中の新着コメントは `recorder._tick()` が `metrics` イベントを発火しているのに画面へ反映されない）。
- `src/live_recorder_windows/webui/templates/speech_cues.html` — 発話本文一覧に `data-region` と `/partials/speech/cues` が未実装。
- `src/live_recorder_windows/webui/templates/system.html` — `maintenance.py` / `monitor.py` / `subtitles.py` 等が `events.notify("system")` を送出しているにもかかわらず、本文に `data-region` と `/partials/system` が未実装。
- `src/live_recorder_windows/webui/templates/logs.html` — ログ一覧本文に `data-region` と `/partials/logs` が未実装。また `logger.*` 書込のみでは `change` イベントが出ないため、`heartbeat`（または定期 `SLOW` ポーリング）連動が必要。
- `src/live_recorder_windows/webui/static/js/app.js:128-138, 195-202` — `refreshShell()` が `["sessions", "dashboard", "*"]` のみで呼ばれ `"speech"` / `"system"` を含まない。また `logs` / `system` のようにイベント外の経過（ログ追記・稼働時間）も反映したい領域向けに、`data-poll="heartbeat"` 等の軽量な定期更新フックがない。

## Root Cause Hypothesis

M3〜M5 の実装時にダッシュボード・配信者管理・音声字幕の 3 画面のみ `data-region` と `/partials/*` を接続し、録画履歴（`/partials/recordings` は定義済みでテンプレート側の接続漏れ）および録画詳細・コメント・発話本文・システム状態・ログ閲覧の 5 ビューで部分更新テンプレート・エンドポイントの接続が抜けていたため（confidence: high）。

## Proposed Remediation

**Preferred**: 設定画面（`/settings`）を除く全 6 ビューに共通の `data-region` / `/partials/*` 機構を接続し、入力中・テキスト選択中・ダイアログ表示中・一時停止中を邪魔しない既存 `busy(el)` / `state.paused` 契約のまま半リアルタイム更新を有効化する。

1. **録画履歴（`/recordings`）**:
   - `recordings.html` の `{% include "_rec_table.html" %}` を `<div data-region="recordings" data-src="/partials/recordings?..." data-on="history sessions speech *">` で囲む（既存の `/partials/recordings` エンドポイントを活用）。
2. **録画詳細（`/recordings/{id}`）・コメント（`/comments`）・発話本文（`/speech/cues`）・システム（`/system`）・ログ（`/logs`）**:
   - 各画面の動的表示部分（フィルタフォームや操作ダイアログの外側）を部分テンプレート（`_recording_detail_body.html`, `_comments_table.html`, `_speech_cues_table.html`, `_system_body.html`, `_logs_table.html`）へ抽出し、対応する `/partials/*` ルートを `web.py` に追加する。
   - 各 `data-region` の購読イベント（`data-on`）：
     - `recording_detail`: `sessions history speech metrics *`
     - `comments`: `metrics sessions history *`
     - `speech_cues`: `speech history *`
     - `system`: `system sessions dashboard speech streamers history *`（＋ `data-on-heartbeat="true"`）
     - `logs`: `sessions history system streamers speech dashboard *`（＋ `data-on-heartbeat="true"`）
3. **フロントエンド（`app.js`）の小拡張**:
   - `es.addEventListener("heartbeat", ...)` で `data-on-heartbeat="true"` を持つ領域（`logs` / `system`）を `SLOW` 間隔で `dirty` へ追加し、ログ追記や稼働時間・空き容量の変化も半リアルタイムに追従させる（`state.paused`・`busy(el)`・`document.hidden` 時は従来通り自動抑止）。
   - `refreshShell()` の発火対象に `"speech"`・`"system"` を追加し、上部バッジ（`字幕処理中` 等）と favicon を即時更新する。
   - `markRegions()` で `"metrics"` 以外の `history` / `speech` / `streamers` / `system` も適切にスケジュールする。

**Alternatives**:
- 全ページを `location.reload()` で定期リロードする案もあるが、フィルタ入力・スクロール位置・テキスト選択・ダイアログ操作が破壊されるため、既存の `data-region` + `busy(el)` ベースの部分更新で統一する Preferred 案が圧倒的に優れる。

**Files likely to change**:
- `src/live_recorder_windows/web.py`
- `src/live_recorder_windows/webui/static/js/app.js`
- `src/live_recorder_windows/webui/templates/recordings.html`
- `src/live_recorder_windows/webui/templates/recording_detail.html`（＋ `_recording_detail_body.html`）
- `src/live_recorder_windows/webui/templates/comments.html`（＋ `_comments_table.html`）
- `src/live_recorder_windows/webui/templates/speech_cues.html`（＋ `_speech_cues_table.html`）
- `src/live_recorder_windows/webui/templates/system.html`（＋ `_system_body.html`）
- `src/live_recorder_windows/webui/templates/logs.html`（＋ `_logs_table.html`）
- `tests/test_m5_daily.py` / `tests/test_web.py`

**Tests to add or update**:
- 設定画面以外の全 9 ビュー（`/`, `/streamers`, `/recordings`, `/recordings/{id}`, `/comments`, `/speech`, `/speech/cues`, `/system`, `/logs`）すべてに `data-region` と `data-src="/partials/..."` が存在し、全 `/partials/*` エンドポイントが HTTP 200 を返すことの自動テスト（逆に `/settings` には `data-region` が無いことも確認）。

## Risks & Considerations

- **入力・選択の非破壊**: フィルタ `<form>` や操作入力フォームは `data-region` の外側に置き、テーブル・状態表示部のみを差し替えることで、検索語入力中や日時選択中に入力が消えないようにする（既存の `busy(el)` 保護も併用）。
- **ログ閲覧・コメント閲覧中の負荷**: `logs` の `heartbeat` 連動は 15 秒周期（`heartbeat_interval_seconds`）かつ `document.hidden` / `state.paused` / テキスト選択中はスキップされるため、不要な負荷はかからない。
- **厳格 CSP 遵守**: 新規部分テンプレートでもインライン `style` / `script` は一切使わない。

## Open Questions

- なし。
