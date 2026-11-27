# Bug Fix: 既存 `config.toml` での `_atomic_update_toml()` 検証失敗（カスタム順切替 500 エラー）解消

- **Slug**: streamers-custom-order-error
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

新設の高度設定 4 キー（`OPTIONAL_ADVANCED_KEYS`）の後方互換補完ロジックを `configuration.py:apply_optional_defaults()` として共通化し、`load_configuration()` に加えて `web.py:_atomic_update_toml()` でも呼ぶように修正した。これにより、既存運用 `config.toml` の状態で「カスタム順」ボタンや設定保存を押しても `validate()` 失敗による 500 エラー（「処理を完了できませんでした」）が発生せず、安全に保存されるようになった。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/configuration.py` | modified | `apply_optional_defaults(values, defaults)` を切り出し、`load_configuration()` から呼び出すよう整理 |
| `src/live_recorder_windows/web.py` | modified | `_atomic_update_toml()` 内で `updater(document, raw)` 後に `apply_optional_defaults(document, defaults)` を呼んでから `validate(merged, defaults)` を実行するよう修正 |
| `tests/test_web.py` | added test | `test_custom_order_mode_succeeds_on_legacy_config_toml` を追加 |

## Diff Highlights

- `src/live_recorder_windows/web.py` (`_atomic_update_toml`):
  - `updater(document, raw)` の直後に `apply_optional_defaults(document, defaults)` を呼び、`OPTIONAL_ADVANCED_KEYS` が未記載の既存運用 `config.toml` でも検証通過・原子保存できるように修正。

## Tests Added or Updated

- `tests/test_web.py::test_custom_order_mode_succeeds_on_legacy_config_toml` — 新設 4 キー未記載の既存 `config.toml` に対して `PUT /api/v1/streamers/order-mode`（`{"mode": "custom"}`）が HTTP 200 で成功し、保存後の `config.toml` に `streamer_order_mode = "custom"` と補完済み高度設定キーが書き込まれることを検証。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_web.py::test_custom_order_mode_succeeds_on_legacy_config_toml tests/test_safety.py -v && .venv\Scripts\ruff.exe check src tests` → `5 passed in 1.89s` / `All checks passed!`

## Deviations from Assessment

なし。

## Follow-ups

- バックエンドを再起動して `/streamers` の「カスタム順」ボタンが正常に動作することを確認後、`/speckit-bug-test slug=streamers-custom-order-error` を実行する。
