# Bug Fix: システム状態の「サービス別監視枠」表記を新3層レート設定へ更新

- **Slug**: system-monitor-quota-display
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

`MonitorScheduler.diagnostics()` に新設の `min_gap_seconds`（バースト最小間隔）と `per_streamer_interval_seconds`（同一配信者最小間隔）を追加し、システム状態画面の「サービス別監視枠」表記を旧来の単一レート表示から 3 層レート表示へ更新した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/monitor.py` | modified | `MonitorScheduler.diagnostics()` の各サービス辞書に `min_gap_seconds` と `per_streamer_interval_seconds` を追加（既存キーは後方互換維持） |
| `src/live_recorder_windows/webui/templates/_system_body.html` | modified | 「サービス別監視枠」の `<dt>` を `持続 X 回/分 · バースト Y 秒 · 同一配信者 Z 秒` 表記へ更新 |
| `tests/test_m5_daily.py` | added test | `test_system_monitor_quota_display` を追加し、`/api/v1/system`・`/system`・`/partials/system` の 3 層レート値と表示を検証 |

## Diff Highlights

- `src/live_recorder_windows/monitor.py`:
  ```python
  mon = self.settings["monitoring"]
  result[platform] = {
      "platform": platform,
      "configured_rate": self._rate_for(platform),
      "min_gap_seconds": float(mon.get(f"{platform}_min_gap_seconds", 3.0 if platform == "tiktok" else 1.0)),
      "per_streamer_interval_seconds": int(mon.get(f"{platform}_per_streamer_interval_seconds", 30 if platform == "tiktok" else 15)),
      ...
  }
  ```
- `src/live_recorder_windows/webui/templates/_system_body.html`:
  ```html
  <dt>{{ key|svc }}（持続 {{ "%g"|format(m.configured_rate) }} 回/分 · バースト {{ "%g"|format(m.min_gap_seconds) }} 秒 · 同一配信者 {{ m.per_streamer_interval_seconds }} 秒）</dt>
  ```

## Tests Added or Updated

- `tests/test_m5_daily.py::test_system_monitor_quota_display` — `/api/v1/system` に `min_gap_seconds` と `per_streamer_interval_seconds` が含まれ、`/system` と `/partials/system` に `TikTok（持続 5 回/分 · バースト 3 秒 · 同一配信者 30 秒）` および `ツイキャス（持続 10 回/分 · バースト 1 秒 · 同一配信者 15 秒）` が描画されることを検証。

## Local Verification

- Commands run: `uv run pytest tests/test_m5_daily.py -q && uv run ruff check src tests` → `5 passed`, `All checks passed!`
- Manual checks: なし（`/speckit-bug-test` で全体テスト・確認予定）

## Deviations from Assessment

なし。

## Follow-ups

- 稼働中のバックエンド（`http://127.0.0.1:8082`）へ反映するには、バックエンドの再起動が必要。
- 既存運用の `config.toml` に旧値 `tiktok_monitor_rate = 10` が残っている場合は、実効値として `持続 10 回/分` がそのまま表示される（新推奨値の `5` へ変更する場合は停止中に運用 `config.toml` を編集）。
