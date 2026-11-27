# Bug Fix: TikTok レート制御の再設計（高度設定化・3秒バースト間隔・30秒個別間隔・5回/分）および単発403のグローバルロック撤廃

- **Slug**: tiktok-instant-403-cooldown
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

TikTok 公開 room API の単発 403 で 60 秒間の共有クールダウンが立ちインスタント録画まで「共有外部枠は待機中です」で拒否され続けていた不具合を解消した。あわせて利用者指定のレート制御設計（連続バースト最小 3 秒間隔・同一配信者最小 30 秒間隔・全体持続レート 5 回/分）をすべて高度設定（設定ページ非表示）として再設計し、403 時の Cookie クリア、インスタント録画時の単発 403 自動 1 回リトライ、および 429 クールダウン時の残り秒数表示を追加した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `config.toml` | modified | `[monitoring]` の `tiktok_monitor_rate` を `5` へ変更し、`tiktok_min_gap_seconds = 3.0` および `tiktok_per_streamer_interval_seconds = 30` を高度設定（GUI 非表示）として追加 |
| `src/live_recorder_windows/configuration.py` | modified | `RANGES` に `monitoring.tiktok_min_gap_seconds`（0〜60）・`monitoring.tiktok_per_streamer_interval_seconds`（1〜3600）を追加し、`load_configuration()` で既存運用 `config.toml` に未記載の 2 キーを配布初期値で後方互換補完 |
| `src/live_recorder_windows/settings_meta.py` | modified | `monitoring.tiktok_monitor_rate` を GUI 設定項目 `FIELDS` から除外（TikTok レート関連 3 設定をすべて高度設定化） |
| `src/live_recorder_windows/tiktok.py` | modified | `_wait_room_gap()` によるプロセス内 3 秒バースト直列化を追加、403 時の共有 `budget.cooldown` を撤廃して `http.cookies.clear()` を実施、インスタント録画（`initial_broadcast is None`）初回 403 時の 1 回自動リトライを追加 |
| `src/live_recorder_windows/monitor.py` | modified | `MonitorScheduler._tick_once("tiktok")` で配信者ごとの最終確認時刻を追跡し、`tiktok_per_streamer_interval_seconds`（既定 30 秒）未満の同一配信者をスキップ |
| `src/live_recorder_windows/external.py` | modified | 429 等の共有クールダウン待機時エラーに残り秒数（`共有外部枠は待機中です（残り約N秒）`）を表示 |
| `tests/test_m4_core.py` | added/updated test | `test_tiktok_rate_redesign_advanced_settings_and_403_no_global_cooldown` を追加し、既存テストの時刻進行を 30 秒間隔へ整合 |
| `tests/test_m6_m7_ops.py` | updated test | 配布設定キー数の検証を 101 キーおよび新初期値（5 / 3.0 / 30）へ更新 |

## Tests Added or Updated

- `tests/test_m4_core.py::test_tiktok_rate_redesign_advanced_settings_and_403_no_global_cooldown` — 3 設定の GUI 非表示、既存 `config.toml` 後方互換ロード、同一配信者 30 秒間隔制御、403 時の非クールダウン＆Cookie クリア、429 時の残り秒数付きクールダウン、およびインスタント録画初回 403 の自動 1 回リトライを検証。
- `tests/test_m6_m7_ops.py::test_distribution_config_99_keys_and_safe_defaults` — 101 キーと安全既定値を検証。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_external.py tests/test_safety.py tests/test_m6_m7_ops.py tests/test_web.py -v` → 全件合格
  - `.venv\Scripts\pytest.exe tests/test_m4_core.py -v` → `9 passed`
  - `.venv\Scripts\ruff.exe check src tests` → `All checks passed!`

## Deviations from Assessment

- 利用者からの追加設計指示に基づき、TikTok（持続 `5` 回/分・バースト `3.0` 秒・同一配信者 `30` 秒）に加えてツイキャスも同様の 3 層レート設計（持続 `10` 回/分・バースト `1.0` 秒・同一配信者 `15` 秒、`monitor.py` の `X-RateLimit-Reset` 反映）へ統一し、両サービスの監視レート関連 6 キーをすべて高度設定（`/settings` ページから非表示、「監視」タブに高度設定案内を表示）として実装した。

## Follow-ups

- 既存の運用コピー（`%LOCALAPPDATA%\live-recorder-windows\config.toml`）に旧既定値 `tiktok_monitor_rate = 10` が残っている場合は、バックエンド停止中に `5` へ変更すると全体の持続レートも 5 回/分へ揃う（`tiktok_min_gap_seconds = 3.0` と `tiktok_per_streamer_interval_seconds = 30` は未記載でも自動補完される）。
- バックエンド再起動後に実配信でインスタント録画を確認し、問題なければ `/speckit-bug-test slug=tiktok-instant-403-cooldown` を実行する。
