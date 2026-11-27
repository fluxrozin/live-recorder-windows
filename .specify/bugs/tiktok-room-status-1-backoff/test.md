# Bug Verification: TikTok `status == 1` 非バックオフ・`status == 2` 録画開始・手動確認枠確保の検証

- **Slug**: tiktok-room-status-1-backoff
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

TikTok 公開 room API の `status == 1` / `3` 非バックオフ化、URL 末尾スラッシュ除去・Streamlink 8.6.3 準拠化、共有枠待機（`budget_wait`）時の状態保護と手動確認余裕枠（10 回/分上限）、および利用者承認済みの `status == 2` 時 `roomId` フォールバック・コメント照合・二重プローブ廃止について、自動回帰テスト・lint の全通過および実機での段階的確認（`http_403_unconfirmed` → 枠超過 → `live_without_stream_id` → 修正完了）を通じて解消を確認した。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix) & New test | `.venv\Scripts\pytest.exe tests/test_m4_core.py -v`（`test_tiktok_status_1_no_backoff_stream_id_fallback_and_no_double_probe` 等 7 件） | pass | `status == 1`/`3` 非バックオフ、`status == 2` の `streamData`/`roomId` フォールバック、`TikTokCommentBuffer` の `roomId` 照合、`budget_wait` 非上書き、`initial_broadcast` 二重プローブ回避、手動確認余裕枠を確認 |
| Regression suite | `.venv\Scripts\pytest.exe tests/test_external.py tests/test_capture.py tests/test_m5_daily.py tests/test_review_fixes.py -v` | pass | 全 19 件 pass（合計 26 passed in 12.70s） |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!` |
| Live external TikTok probe (CI) | ローカル自動試験では外部通信禁止のためモック検証 | skipped | 実機環境での手動「確認」ボタン経由の段階的切り分けにより、エンドポイント・枠・`roomId` フォールバックの必要性を実応答で確認済み |

## Output Excerpts

```text
All checks passed!
tests\test_m4_core.py .......                                            [ 26%]
tests\test_external.py ...                                               [ 38%]
tests\test_capture.py ..                                                 [ 46%]
tests\test_m5_daily.py ...                                               [ 57%]
tests\test_review_fixes.py ...........                                   [100%]
======================= 26 passed, 2 warnings in 12.70s =======================
```

## Residual Risks

- TikTok 側の非公開 Web API 仕様やレート制限・WAF ポリシーが将来変更された場合、再度 403/429 や応答構造変化が生じる可能性がある（その際は引き続きアクセス制御を迂回せず `UNKNOWN` として安全に保留し、ログ・手動確認理由から切り分ける）。

## Recommendation

Close the bug — verified across all unit/integration regression suites and lint checks, with `docs/capture-spec.md` §4.1.2 synchronized to the user-approved `roomId` fallback policy.
