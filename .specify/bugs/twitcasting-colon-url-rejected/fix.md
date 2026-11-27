# Bug Fix: ツイキャスのコロンを含むユーザー名 URL をインスタント録画・配信者登録・録画実行で受理するよう修正

- **Slug**: twitcasting-colon-url-rejected
- **Fixed**: 2026-11-27
- **Assessment**: ./assessment.md
- **Status**: applied

## Summary

`streamers.TWITCASTING_ID` および `capture.ACCOUNT` の正規表現を `c:` 限定から汎用的な `<prefix>:<id>` 形式（`c:`、`g:`、`f:`、`m:`、`ig:` 等および後続の `-`/`.`）へ拡張し、`..` を明示的に拒否するよう修正した。あわせて `parse_streamer_input()` でツイキャス URL パスのパーセントエンコードされたコロン（`%3A`）を `unquote()` してから検証するようにし、回帰テストを追加した。

## Changes

| File | Change | Notes |
|------|--------|-------|
| `src/live_recorder_windows/streamers.py` | modified | `TWITCASTING_ID` を `(?:[A-Za-z0-9_]{1,50}\|[A-Za-z0-9_]{1,16}:[A-Za-z0-9_.-]{1,50})` に拡張、`_validate_twitcasting_id()` で `..` 拒否とエラー文言改善、`parse_streamer_input()` で `unquote(match.group(1))` を適用 |
| `src/live_recorder_windows/capture.py` | modified | `ACCOUNT` を `(?:[a-z0-9_.]{1,64}\|[a-z0-9_]{1,16}:[a-z0-9_.-]{1,64})` に整合させ、`run_capture()` で `".." in broadcast.account` を拒否 |
| `tests/test_m4_core.py` | added test | `test_twitcasting_colon_usernames_and_encoded_urls` を追加し、各種コロン付き URL・`%3A` エンコード URL・不正入力拒否・`ACCOUNT`・`safe_streamer_dir()` を検証 |

## Diff Highlights

- `src/live_recorder_windows/streamers.py`:
  - `TWITCASTING_ID = re.compile(r"(?:[A-Za-z0-9_]{1,50}|[A-Za-z0-9_]{1,16}:[A-Za-z0-9_.-]{1,50})", re.ASCII)`
  - `parse_streamer_input()` で `return "twitcasting", _validate_twitcasting_id(unquote(match.group(1)))` とし、`%3A` エンコードされたコロンも正規化。
- `src/live_recorder_windows/capture.py`:
  - `ACCOUNT = re.compile(r"(?:[a-z0-9_.]{1,64}|[a-z0-9_]{1,16}:[a-z0-9_.-]{1,64})", re.IGNORECASE | re.ASCII)`

## Tests Added or Updated

- `tests/test_m4_core.py::test_twitcasting_colon_usernames_and_encoded_urls` — `c:`, `g:`, `f:`, `ig:`, `-`/`.` 入り、および `%3A` エンコードされたツイキャス URL の受理・正規化、不正パターン（先頭/末尾コロン、連続コロン、`..`、エンコード `/`、クエリ付き）の拒否、`ACCOUNT` マッチ、および `safe_streamer_dir()` のコロン無害化を検証。

## Local Verification

- Commands run:
  - `.venv\Scripts\pytest.exe tests/test_m4_core.py tests/test_capture.py tests/test_review_fixes.py -v` → `19 passed in 11.93s`
  - `.venv\Scripts\ruff.exe check src tests` → `All checks passed!`

## Deviations from Assessment

なし（評価レポートの Preferred Remediation に沿って実装した）。

## Follow-ups

- `/speckit-bug-test slug=twitcasting-colon-url-rejected` による最終検証を実施する。
- バックエンドが稼働中の場合は、変更を反映するためバックエンドを再起動すること。
