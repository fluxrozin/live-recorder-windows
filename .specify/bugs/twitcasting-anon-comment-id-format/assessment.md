# Bug Assessment: ツイキャス匿名コメントの `author_id`（`c:tw1` 等）破棄および SRT/ASS 表記の統一漏れ

- **Slug**: twitcasting-anon-comment-id-format
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: low

## Report (verbatim or summarized)

> ツイキャスの匿名コメントはid（c:tw1 など）を取得できているはず。assには配信者Aのコメントと同じように 匿名コメント#456 | @c:tw1 などと表記する

## Symptom

ツイキャスの匿名コメントは公式 API の `from_user.screen_id` に共有アカウント ID（`c:tw1` 等）が含まれているにもかかわらず、保存時に `author_id` が `None` として破棄され、さらにコメント SRT・統合 ASS の投稿者表記も `(匿名コメント#456)` のみで `@c:tw1` が付かない。一般コメントと同じ形式の `(匿名コメント#456 | @c:tw1)`（番号未取得時は `(匿名コメント | @c:tw1)`、`author_id` 欠落時は `(匿名コメント#456)` / `(匿名コメント)`）として表記されるべきである。

## Reproduction

1. ツイキャスの匿名コメント（`from_user.name = "匿名コメント"`, `from_user.screen_id = "c:tw1"`）を `parse_comment()` で解析する。
2. `is_anonymous=True` と同時に `author_id=None` になって `c:tw1` が失われる。
3. また DB 行に `author_id="c:tw1"` が入っていても、`comment_srt.format_author_suffix()` が `is_anon` 分岐で `author_id` を無視して `(匿名コメント#456)` のみを返すため、コメント SRT およびそれを読み込む統合 ASS のいずれにも `| @c:tw1` が出力されない。

## Suspected Code Paths

- `src/live_recorder_windows/twitcasting.py:234-239` — `parse_comment()` が `author_id=None if is_anon else uid` としており、匿名コメント時に `from_user.screen_id`（`c:tw1` 等）を破棄している。
- `src/live_recorder_windows/comment_srt.py:26-31` — `format_author_suffix()` が `is_anon` 時に `author_id` を参照せず `(匿名コメント#{anon_num})` / `(匿名コメント)` のみを返している。統合 ASS は `_comment.srt` を `parse_srt()` で読み込んで生成するため、ここを変更すると SRT・ASS の双方へ反映される。

## Root Cause Hypothesis

実装時に匿名コメントを共有アカウント ID 非表示とみなして `parse_comment()` で `author_id` を `None` に落とし、`format_author_suffix()` でも `is_anon` 分岐で `author_id` を出力しない実装になっていたため（confidence: high）。

## Proposed Remediation

**Preferred**: 以下の 2 箇所を修正する。

1. **`src/live_recorder_windows/twitcasting.py` (`parse_comment`)**:
   - `author_id=uid` として、匿名コメントであっても `from_user.screen_id`（`c:tw1` 等）をそのまま `comments.author_id` に保存する（`is_anonymous=is_anon` および `author_name=None if is_anon else nickname` は維持）。
2. **`src/live_recorder_windows/comment_srt.py` (`format_author_suffix`)**:
   - `is_anon` が真のとき、`label = f"匿名コメント#{anon_num}" if anon_num is not None else "匿名コメント"` とし、`author_id` が存在する場合は一般コメントと同様に `@` を付けて `f"({label} | {uid})"`（例: `(匿名コメント#456 | @c:tw1)`、番号なしは `(匿名コメント | @c:tw1)`）を返す。`author_id` が無い既存行は従来どおり `f"({label})"` を返す。

**Alternatives**:
- `subtitles.py` の ASS 生成時だけ別途 `comments` テーブルを再参照して書き換える案もあるが、コメント SRT と統合 ASS の表記が乖離し二重管理になるため、共通の `comment_srt.format_author_suffix()` で統一する Preferred 案が簡潔かつ一貫している。

**Files likely to change**:
- `src/live_recorder_windows/twitcasting.py`
- `src/live_recorder_windows/comment_srt.py`
- `tests/test_m5_daily.py`
- `tests/test_review_fixes.py`

**Tests to add or update**:
- `tests/test_m5_daily.py::test_comment_srt_and_ass_formatting`: `is_anonymous=True, anonymous_number=23, author_id="c:tw1"` が `匿名です (匿名コメント#23 | @c:tw1)` に、番号なし＋`author_id="c:tw1"` が `(匿名コメント | @c:tw1)` に、`author_id=None` が従来どおり `(匿名コメント)` になることを検証。
- `tests/test_review_fixes.py`: `parse_comment()` が匿名コメントでも `author_id="c:tw1"` を保持することを検証。

## Risks & Considerations

- **既存 DB 行との互換性**: 修正前に保存された匿名コメント行は `author_id=NULL` のままのため、再生成時は `(匿名コメント#456)` / `(匿名コメント)` へフォールバックし、エラーにならない。修正後に取得される匿名コメントから `| @c:tw1` が付与される。
- **仕様同期**: `docs/subtitle-spec.md` 等に匿名コメントの表記例がある場合は必要に応じて同期する。

## Open Questions

- なし。
