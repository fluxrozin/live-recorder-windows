# Bug Assessment: システム状態の「サービス別監視枠」表記が旧単一レート表示のままになっている問題

- **Slug**: system-monitor-quota-display
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: low

## Report (verbatim or summarized)

> システム状態の「サービス別監視枠」の表記が旧設定のままである。新設定に適合したものに更新したい

## Symptom

システム状態画面（`/system`）の「サービス別監視枠」パネルが、旧設計の単一レート表記（例：`TikTok（設定 10.0 回/分）`）のままになっており、新しく導入した 3 層レート設計（全体の持続レート・連続バースト最小間隔・同一配信者最小ポーリング間隔）の実効値が確認できない。

## Reproduction

1. `/system` を開く。
2. 「サービス別監視枠」パネルを確認すると、`{{ key|svc }}（設定 {{ m.configured_rate }} 回/分）` のみが表示され、`min_gap_seconds`（バースト間隔）と `per_streamer_interval_seconds`（同一配信者間隔）が表示されない。

## Suspected Code Paths

- `src/live_recorder_windows/monitor.py:95-109` — `MonitorScheduler.diagnostics()` が `configured_rate` のみを返し、新設の `min_gap_seconds`（`tiktok_min_gap_seconds` / `twitcasting_min_gap_seconds`）および `per_streamer_interval_seconds`（`tiktok_per_streamer_interval_seconds` / `twitcasting_per_streamer_interval_seconds`）を診断辞書へ含めていない。
- `src/live_recorder_windows/webui/templates/_system_body.html:18-26` — `<dt>{{ key|svc }}（設定 {{ m.configured_rate }} 回/分）</dt>` と旧来の単一レートのみを表示している。

## Root Cause Hypothesis

`tiktok-instant-403-cooldown` で両サービスの監視レートを 3 層設計（持続レート・連続バースト間隔・同一配信者間隔）へ再設計した際、`MonitorScheduler.diagnostics()` と `_system_body.html` の「サービス別監視枠」表記の同期が漏れていたため（confidence: high）。

## Proposed Remediation

**Preferred**: `monitor.py` の `diagnostics()` へ新設定 2 項目を追加し、`_system_body.html` の「サービス別監視枠」表記を 3 層設計に適合させる。

1. **`src/live_recorder_windows/monitor.py` (`diagnostics`)**:
   - 各プラットフォームの診断辞書に以下を追加する（既存キー `configured_rate` 等は後方互換維持）：
     - `"min_gap_seconds"`: `float(self.settings["monitoring"].get(f"{platform}_min_gap_seconds", 3.0 if platform == "tiktok" else 1.0))`
     - `"per_streamer_interval_seconds"`: `int(self.settings["monitoring"].get(f"{platform}_per_streamer_interval_seconds", 30 if platform == "tiktok" else 15))`
2. **`src/live_recorder_windows/webui/templates/_system_body.html`**:
   - 「サービス別監視枠」の `<dt>` / `<dd>` を新設計に合わせて更新する：
     - 例：`<dt>{{ key|svc }}（持続 {{ "%g"|format(m.configured_rate) }} 回/分 · バースト {{ "%g"|format(m.min_gap_seconds) }} 秒 · 同一配信者 {{ m.per_streamer_interval_seconds }} 秒）</dt>`
     - 既存の `<dd>`（送信件数・内部見送り・外部接続状態）はそのまま維持する。

**Alternatives**:
- テンプレート側で `settings` 辞書を直接参照する案もあるが、`/api/v1/system`（JSON API）と `/system`（HTML）の双方で一貫して新設定を観測できるよう、`MonitorScheduler.diagnostics()` にフィールドを追加する Preferred 案の方が優れる。

**Files likely to change**:
- `src/live_recorder_windows/monitor.py`
- `src/live_recorder_windows/webui/templates/_system_body.html`
- `tests/test_m5_daily.py`

**Tests to add or update**:
- `/system` および `/partials/system` の応答 HTML に「持続」「バースト」「同一配信者」の 3 項目（TikTok: `5 回/分 · バースト 3 秒 · 同一配信者 30 秒`、ツイキャス: `10 回/分 · バースト 1 秒 · 同一配信者 15 秒`）が表示され、`/api/v1/system` にも `min_gap_seconds` と `per_streamer_interval_seconds` が含まれることの検証テスト。

## Risks & Considerations

- **既存運用 `config.toml` の実効値**: 既存の運用コピーに `tiktok_monitor_rate = 10` が残っている環境では、「持続 10 回/分 · バースト 3 秒 · 同一配信者 30 秒」のように**実際の稼働値**がそのまま正確に表示される（運用コピー側を `5` へ変更して再起動すれば `5 回/分` に切り替わる）。
- **API 後方互換**: `/api/v1/system` の `monitor.{platform}` にフィールドを追加するのみで、既存キーは一切削除・改名しない。

## Open Questions

- なし。
