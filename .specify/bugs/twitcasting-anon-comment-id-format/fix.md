# Bug Fix: ツイキャス匿名コメントの `author_id` 保持および SRT/ASS 表記の `(匿名コメント#番号 | @id)` 統一

- **Slug**: twitcasting-anon-comment-id-format
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

ツイキャス匿名コメント解析時に `from_user.screen_id`（`c:tw1` 等）を `author_id=None` として破棄していた処理を改め `author_id=uid` を保持するようにした。あわせて `comment_srt.format_author_suffix()` で匿名コメントも一般コメントと同様に `(匿名コメント#456 | @c:tw1)` / `(匿名コメント | @c:tw1)` 形式で出力するよう修正し、コメント SRT および統合 ASS 双方へ反映した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/twitcasting.py` | modified | `parse_comment()` で匿名コメントでも `author_id=uid`（`c:tw1` 等）を保持するよう修正 |
| `src/live_recorder_windows/comment_srt.py` | modified | `format_author_suffix()` の匿名分岐で `author_id` がある場合に `(匿名コメント#番号 | @id)` / `(匿名コメント | @id)` を返し、`author_id` 欠落時は従来表記へフォールバックするよう修正 |
| `tests/test_m5_daily.py` | updated test | `test_comment_srt_and_ass_formatting` で `(匿名コメント#23 | @c:tw1)`・`(匿名コメント | @c:tw2)`・`(匿名コメント)` の 3 パターンを検証 |
| `tests/test_review_fixes.py` | updated test | `test_rv2_06_twitcasting_anon_ws_url_budget_and_collect_retry` で匿名コメントの `author_id` 保持を検証 |

## Diff Highlights

- `src/live_recorder_windows/twitcasting.py` (`parse_comment`):
  - `author_id=None if is_anon else uid` → `author_id=uid`
- `src/live_recorder_windows/comment_srt.py` (`format_author_suffix`):
  - `if is_anon:` 内で `label = f"匿名コメント#{anon_num}" if anon_num is not None else "匿名コメント"` とし、`uid` がある場合は `f"({label} | {uid})"` を返却。

## Tests Added or Updated

- `tests/test_m5_daily.py::test_comment_srt_and_ass_formatting` — 匿名番号＋ID あり、番号なし＋ID あり、ID なし既存行の 3 ケースの SRT/ASS 表記を検証。
- `tests/test_review_fixes.py::test_rv2_06_twitcasting_anon_ws_url_budget_and_collect_retry` — `parse_comment()` が `c:tw1` 等の `author_id` を破棄せず保持することを検証。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_m5_daily.py tests/test_review_fixes.py -v && .venv\Scripts\ruff.exe check src tests` → `15 passed in 13.57s` / `All checks passed!`

## Deviations from Assessment

なし。

## Follow-ups

- `/speckit-bug-test slug=twitcasting-anon-comment-id-format` を実行して検証レポートを作成する。
