# Bug Assessment: 配信者一覧の「カスタム順」ボタン押下時に既存 `config.toml` の検証失敗で 500 エラーになる問題

- **Slug**: streamers-custom-order-error
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: high

## Report (verbatim or summarized)

> 配信者一覧でカスタム順ボタンを押しても、処理を完了できませんでした、というトーストが出る

## Symptom

配信者一覧画面（`/streamers`）で「カスタム順」ボタンを押すと `PUT /api/v1/streamers/order-mode` が HTTP 500 で失敗し、画面上に「処理を完了できませんでした」という汎用エラートーストが表示されて表示順を切り替えられない。同じ `_atomic_update_toml()` を通る設定保存・保護ルート確認にも同様の影響がある。

## Reproduction

1. 新設の高度設定 4 キー（`monitoring.tiktok_min_gap_seconds` / `monitoring.tiktok_per_streamer_interval_seconds` / `monitoring.twitcasting_min_gap_seconds` / `monitoring.twitcasting_per_streamer_interval_seconds`）を含まない既存運用 `config.toml` でバックエンドを起動する（起動時は `load_configuration()` の後方互換補完で正常起動する）。
2. `/streamers` 画面で「カスタム順」ボタンを押下し、`PUT /api/v1/streamers/order-mode`（`{"mode": "custom"}`）を送信する。
3. `web.py:_atomic_update_toml()` が運用 `config.toml` を直接パースして `validate(merged, defaults)` を呼ぶが、新設 4 キーの補完を行わないため `ValueError: monitoring: missing [...]` で HTTP 500 となり、フロントエンドが「処理を完了できませんでした」トーストを表示する。

## Suspected Code Paths

- `src/live_recorder_windows/web.py:588-596` — `_atomic_update_toml()` が `target.config` を直接 `tomlkit.parse()` して `validate(merged, defaults)` を呼んでおり、`configuration.py:load_configuration()` にのみ実装されていた `OPTIONAL_ADVANCED_KEYS` の後方互換補完を通らない。
- `src/live_recorder_windows/web.py:768-776` — `api_streamers_order_mode()` が `_atomic_update_toml()` を呼び出しており、`validate()` の `ValueError` が未捕捉のまま HTTP 500 になる。
- `src/live_recorder_windows/configuration.py:161-179` — `OPTIONAL_ADVANCED_KEYS` の補完ロジックが `load_configuration()` 内にインライン記述されており、`_atomic_update_toml()` 等から再利用できない。

## Root Cause Hypothesis

直前の `tiktok-instant-403-cooldown` 修正で `config.toml` に追加した高度設定 4 キー（`OPTIONAL_ADVANCED_KEYS`）の後方互換補完を `load_configuration()`（起動時読込）にのみ入れ、`web.py:_atomic_update_toml()`（`PUT /api/v1/streamers/order-mode`・`PUT /api/v1/settings`・`PUT /api/v1/settings/protection` の保存経路）に入れ忘れたことが直接原因である（confidence: high）。

## Proposed Remediation

**Preferred**: `configuration.py` に共通ヘルパー `apply_optional_defaults(values, defaults)` を切り出し、`load_configuration()` と `web.py:_atomic_update_toml()` の双方から呼ぶ。

1. **`src/live_recorder_windows/configuration.py`**:
   - `apply_optional_defaults(values: dict, defaults: dict) -> None` を定義し、`OPTIONAL_ADVANCED_KEYS` のうち未記載のキーだけを `defaults` の初期値で補完する（`tomlkit.TOMLDocument` と `dict` の双方で動作する）。
   - `load_configuration()` から `apply_optional_defaults(values, defaults)` を呼ぶ。
2. **`src/live_recorder_windows/web.py`**:
   - `_atomic_update_toml()` 内で `updater(document, raw)` の前（または直後）に `apply_optional_defaults(document, defaults)` を呼び、新設 4 キーが未記載の既存運用 `config.toml` でも `validate(merged, defaults)` が通り、同時に安全に保存・移行されるようにする。

**Alternatives**:
- `validate()` 自体で `OPTIONAL_ADVANCED_KEYS` の欠落を許容する案もあるが、`_atomic_update_toml()` で `document` に初期値を補完しておけば、最初の保存時に運用 `config.toml` へも新キーが整合して書き出されるため Preferred 案の方が運用上きれい。

**Files likely to change**:
- `src/live_recorder_windows/configuration.py`
- `src/live_recorder_windows/web.py`
- `tests/test_web.py`

**Tests to add or update**:
- 既存形式（新設 4 キー未記載）の運用 `config.toml` に対して `PUT /api/v1/streamers/order-mode`（`{"mode": "custom"}`）が HTTP 200 で成功し、運用 `config.toml` にも `streamer_order_mode = "custom"` と補完済み高度設定キーが保存されることの回帰テスト。

## Risks & Considerations

- **他キーへの影響**: `apply_optional_defaults()` は `OPTIONAL_ADVANCED_KEYS` に明示列挙された 4 キーのみを補完するため、既存の必須キー欠落や未知キー拒否の検証契約は一切緩まない。
- **リビジョン整合**: `api_save_settings` の revision 比較は `raw`（変更前バイト列の SHA-256）に対して行うため、`updater(document, raw)` の後に `apply_optional_defaults(document, defaults)` を呼ぶことで既存の競合検出（409）にも影響しない。

## Open Questions

- なし。
