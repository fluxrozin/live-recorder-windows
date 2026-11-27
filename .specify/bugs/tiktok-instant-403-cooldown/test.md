# Bug Verification: TikTok 単発 403 グローバルロック撤廃および両サービス 3 層レート制御・高度設定化

- **Slug**: tiktok-instant-403-cooldown
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

新規回帰テスト（両サービスの高度設定化・既存 `config.toml` 後方互換・同一配信者間隔 30 秒 / 15 秒・単発 403 での非クールダウン＆Cookie クリア・429 残り秒数表示・インスタント録画初回 403 の自動 1 回リトライ）、全テストスイート 42 件、および `ruff` 静的解析がすべて通過し、リグレッションは検出されなかった。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, automated) | `.venv\Scripts\pytest.exe tests/test_m4_core.py::test_tiktok_rate_redesign_advanced_settings_and_403_no_global_cooldown -v` | pass | 403 応答後に共有 `cooldown` が立たず即時の再試行が通り、Cookie がクリアされること、インスタント録画が単発 403 から 1 回自動リトライして録画開始すること、429 では残り秒数付きクールダウンが効くこと、TikTok 30 秒／ツイキャス 15 秒の個別間隔、全 6 キーの GUI 非表示と旧 `config.toml` 後方互換を確認 |
| Regression suite | `.venv\Scripts\pytest.exe -q` | pass | 全 42 件合格（既存の `websockets` DeprecationWarning 2 件のみ） |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!`（違反 0 件） |

## Output Excerpts

```text
tests\test_m4_core.py::test_tiktok_rate_redesign_advanced_settings_and_403_no_global_cooldown PASSED [100%]
============================== 1 passed in 1.13s ==============================

..........................................                          [100%]
All checks passed!
```

## Residual Risks

- 既存の運用コピー（`%LOCALAPPDATA%\live-recorder-windows\config.toml`）に旧初期値 `tiktok_monitor_rate = 10` が残っている場合、新設 4 キー（バースト間隔・個別間隔）は自動補完されるが、持続レートを `5` 回/分へ揃えるにはバックエンド停止中に運用コピーを直接編集する必要がある。
- TikTok インスタント録画時の Streamlink 子プロセスによる `api-live/user/room` 呼出は別プロセスのため親プロセスの 3 秒直列化ロックの対象外。実運用で開始直後の Streamlink 403 が再発する場合は `external-budget.sqlite3` 側でのプロセス横断 3 秒間隔制御を検討する。

## Recommendation

Close the bug — verified end-to-end. 単発 403 による 60 秒グローバル閉塞の解消、両サービスの 3 層レート制御・高度設定化、全 42 テストおよび `ruff` 0 件を確認できたため、本バグはクローズ可能。
