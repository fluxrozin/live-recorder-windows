# Bug Verification: TikTok 録画の約5秒切断・再開始ループ解消および Streamlink 診断可視化

- **Slug**: tiktok-recording-disconnect-loop
- **Tested**: 2026-11-27
- **Assessment**: ./assessment.md
- **Fix**: ./fix.md
- **Result**: verified

## Summary

修正後の自動テスト（新規回帰テスト 1 件・全テストスイート 40 件）および `ruff` 静的解析がすべて通過し、リグレッションは検出されなかった。さらに利用者の実機ログ（`14:20:24`〜`14:43:31`）にて、再試行予算枯渇後の無限 5 秒ループが停止したこと、および新設した Streamlink 秘匿 stderr・`status=2` 構造診断ログにより実原因（`yanaks64` の年齢制限による `has_stream_data=False`／`No allowed Streamlink quality` および 403）を特定・解消できたことを確認した。

## Checks Performed

| Check | Command / Action | Result | Notes |
|-------|------------------|--------|-------|
| Reproduction (post-fix, automated) | `.venv\Scripts\pytest.exe tests/test_m4_core.py::test_tiktok_disconnect_loop_prevention_diagnostics_and_headers -v` | pass | `backoff_waiting` / `retry_exhausted` 時の自動再起動抑止、`valid_segments == 0` 時の 5 秒 `late_receive_wait_seconds` スキップ、URL クエリ・秘密情報秘匿、`copy_tiktok()` の `Referer` ヘッダ（GET 時 `Origin` 非付与）を確認 |
| Reproduction (post-fix, live logs) | 利用者環境でのバックエンド再起動後 `/logs` 観測（`14:20:24`〜`14:43:31`）および年齢制限解除 | pass | 14:42〜14:43 のログで `retry_exhausted` 後の無限再起動ループ停止を確認。また `streamlink attempt ended`（秘匿済み stderr）と `tiktok room status=2 structure ... has_stream_data=False` により年齢制限が直接原因と特定でき、制限解除へ到達 |
| Regression suite | `.venv\Scripts\pytest.exe -q` | pass | 全 40 件合格（2 件の既存 `websockets` DeprecationWarning のみ） |
| Lint / type-check | `.venv\Scripts\ruff.exe check src tests` | pass | `All checks passed!`（違反 0 件） |

## Output Excerpts

```text
tests\test_m4_core.py::test_tiktok_disconnect_loop_prevention_diagnostics_and_headers PASSED [100%]
============================== 1 passed in 2.26s ==============================

........................................                            [100%]
All checks passed!
```

実機 `/logs`（修正後確認）:
```text
2026-11-27T14:20:30+0900 WARNING streamlink attempt ended platform=tiktok return_code=1 bytes=0 timed_out=none detail=streamlink.exceptions.PluginError: Unable to open URL: https://www.tiktok.com/api-live/user/room (403 Client Error: Forbidden for url: https://www.tiktok.com/api-live/user/room?[REDACTED]
2026-11-27T14:43:31+0900 INFO tiktok room status=2 structure account=yanaks64 has_stream_id=False has_room_id=True has_stream_data=False
```

## Residual Risks

- 年齢制限などで `api-live/user/room` が `status == 2` かつ `has_stream_data=False` を返す配信枠については、現行の `roomId` フォールバック仕様により初回〜再試行上限（既定 5 回）まで空試行を実行した後に `retry_exhausted` で抑止される。将来的に `has_stream_data=False` の段階で空録画を回避したい場合は `parse_room_response()` の条件見直しが有効。
- 今回の修正過程で `fix.md` 作成後に追加した調整（`copy_tiktok()` の `Origin` ヘッダ削除・`streamlink.logger` の stderr 出力有効化、`capture.py` の失敗理由詳細表示、`tiktok.py` の 403 共有クールダウンおよび `status=2` 構造ログ）を含めて全 40 テストと `ruff` で検証済み。

## Recommendation

Close the bug — verified end-to-end. 自動テスト 40 件・`ruff` 静的解析・実機ログ確認のすべてで無限 5 秒ループの解消と障害原因の可視化を確認できたため、本バグはクローズ可能。
