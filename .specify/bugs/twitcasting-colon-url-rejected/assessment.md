# Bug Assessment: ツイキャスのコロンを含むユーザー名 URL がインスタント録画・配信者登録で弾かれる

- **Slug**: twitcasting-colon-url-rejected
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: high

## Report (verbatim or summarized)

> ツイキャスのインスタント録画でユーザ名にコロンが入っているurlが弾かれる。ツイキャスユーザ名にはコロンが入るため

## Symptom

ダッシュボードの「インスタント録画」で、ユーザー名にコロン（`:`）を含むツイキャス URL（例：`https://twitcasting.tv/g:1234567890`、`https://twitcasting.tv/f:1234567890`、`https://twitcasting.tv/ig:username`、ハイフン／ドットを含む `https://twitcasting.tv/c:user-name`、またはブラウザコピー時にコロンがパーセントエンコードされた `https://twitcasting.tv/c%3Ausername` 等）を入力すると、HTTP 422（`ツイキャスユーザーIDの形式が不正です（1〜50文字の英数字・_）`）で拒否される。同じ共通バリデータを使う配信者登録でも同様に拒否される。期待される動作は、コロンを含む正当なツイキャスユーザー ID の URL をインスタント録画・配信者登録・録画実行の全経路で受け付けることである。

## Reproduction

1. ダッシュボード（`/`）で「インスタント録画」ダイアログを開く（または `POST /api/v1/sessions/instant` を呼び出す）。
2. ツイキャスのコロン入りユーザー URL を入力して「録画を開始」を押す：
   - 例 1（`c:` 以外の連携プレフィックス）：`https://twitcasting.tv/g:108912345678901234567`、`https://twitcasting.tv/f:1234567890`、`https://twitcasting.tv/ig:example_user`
   - 例 2（`c:` プレフィックスでコロンが URL エンコードされた形式）：`https://twitcasting.tv/c%3Aexample_user`
   - 例 3（`c:` プレフィックスで `-` や `.` を含む形式）：`https://twitcasting.tv/c:example-user`
3. `parse_instant_url()` → `parse_streamer_input("twitcasting", ...)` → `_validate_twitcasting_id()` が `TWITCASTING_ID` 正規表現に一致せず 422 エラーを返す。

## Suspected Code Paths

- `src/live_recorder_windows/streamers.py:17, 62-65` (`TWITCASTING_ID`, `_validate_twitcasting_id`) — 正規表現が `r"(?:[A-Za-z0-9_]{1,50}|c:[A-Za-z0-9_]{1,50})"` に限定されており、`c:` 以外のコロン付きプレフィックス（`g:`, `f:`, `m:`, `ig:`, `tw:` 等）やプレフィックス後続の `.`/`-` をすべて拒否している。エラーメッセージにもコロン形式の説明がない。
- `src/live_recorder_windows/streamers.py:96-100` (`parse_streamer_input`) — URL パスから抽出したセグメント `match.group(1)` を `unquote()` せずに `_validate_twitcasting_id()` へ渡しているため、`c%3Ausername` や `g%3A12345` のようにコロンがパーセントエンコードされた URL も拒否される。
- `src/live_recorder_windows/capture.py:24, 161` (`ACCOUNT`, `run_capture`) — 録画実行時の共通アカウント検証 `ACCOUNT` も `r"(?:[a-z0-9_.]{1,64}|c:[a-z0-9_]{1,64})"` と `c:` のみに限定されている。
- `src/live_recorder_windows/twitcasting.py:387, 461` (`record_live`, `probe_live`) — `capture.ACCOUNT.fullmatch(account)` を使用しているため、`streamers.py` だけ緩めても録画開始時に `ExternalHeld("対象アカウントまたは認証情報を確認できません")` で失敗する。

## Root Cause Hypothesis

ツイキャスのユーザー ID（`screen_id`）検証正規表現である `streamers.TWITCASTING_ID` および `capture.ACCOUNT` が、コロン付きプレフィックスとして `c:` のみ（かつ後続文字は `[A-Za-z0-9_]` のみ）をハードコードしていること、さらに `parse_streamer_input()` が URL パス内のパーセントエンコードされたコロン（`%3A`）をデコードせずに検証していることが直接原因である。なお下流のパス・ファイル名・API 呼び出しは、`safe_streamer_dir()`（`capture.py:68`）で `:` を `_`＋ハッシュ付きフォルダ名へ安全変換し、`capture.py:176` でファイル名から `:` を `_` 置換し、`twitcasting.py:82`・`monitor.py:324` で `quote(..., safe="")` による URL エンコードを行っているため、コロン付き ID を安全に処理できる構造がすでに整っている。（確信度: **high** — 入力検証から録画実行までの全経路を確認済み）

## Proposed Remediation

**Preferred**:
1. **ツイキャス ID 正規表現の拡張（`src/live_recorder_windows/streamers.py`, `src/live_recorder_windows/capture.py`）**:
   - `streamers.py:17` の `TWITCASTING_ID` を、通常 ID および汎用的な `<prefix>:<id>` 形式（例：`r"(?:[A-Za-z0-9_]{1,50}|[A-Za-z0-9_]{1,16}:[A-Za-z0-9_.-]{1,50})"`、`..` は拒否）へ拡張し、エラーメッセージもコロン付き形式（例：`c:`、`g:`、`f:` 等）が使える旨が分かる表現へ更新する。
   - `capture.py:24` の `ACCOUNT` も整合させて `r"(?:[a-z0-9_.]{1,64}|[a-z0-9_]{1,16}:[a-z0-9_.-]{1,64})"`（かつ `..` を含まない）へ拡張し、`run_capture()` / `twitcasting.record_live()` / `twitcasting.probe_live()` で矛盾なく通過できるようにする。
2. **URL パス内の `%3A` デコード対応（`src/live_recorder_windows/streamers.py`）**:
   - `parse_streamer_input()` でツイキャス URL のパスセグメントを抽出した際、`_check_raw_input()` で危険なパーセントエンコード（`/`、`\`、`.`、制御文字）が排除された後に `unquote(match.group(1))` を適用してから `_validate_twitcasting_id()` へ渡す。これにより `https://twitcasting.tv/c%3Auser` や `https://twitcasting.tv/g%3A12345` も正規の `c:user` / `g:12345` として正規化される。

**Alternatives**:
- 既知のプレフィックス集合（`c:`, `g:`, `f:`, `m:`, `ig:`, `tw:`, `a:` 等）のみを列挙して許可する案。
  - **トレードオフ**: ツイキャス側が新しい外部連携プレフィックスを追加したり未把握のプレフィックスが存在した場合に再び弾かれるため、安全な ASCII 英数字プレフィックス＋`:` を許可する方が保守性が高い。

**Files likely to change**:
- `src/live_recorder_windows/streamers.py`
- `src/live_recorder_windows/capture.py`
- `tests/test_m4_core.py` または `tests/test_review_fixes.py`（入力検証・`ACCOUNT`・`safe_streamer_dir` の回帰テスト）

**Tests to add or update**:
- `parse_instant_url()` と `parse_streamer_input("twitcasting", ...)` が `https://twitcasting.tv/c:alice`、`https://twitcasting.tv/g:10891234567890`、`https://twitcasting.tv/f:123456`、`https://twitcasting.tv/ig:user.name`、`https://twitcasting.tv/c:user-1`、`https://twitcasting.tv/c%3Aalice`、`https://twitcasting.tv/g%3A12345` をすべて受け付け、正規化 ID と正規 URL を返すテスト。
- 不正入力（先頭/末尾コロン `:foo` / `foo:`、連続コロン `c::foo`、パストラバーサル `c:..` / `c:%2e%2e`、スラッシュエンコード `c%2Ffoo`、クエリ付き）が引き続き 422 で拒否されるテスト。
- `capture.ACCOUNT.fullmatch()` と `safe_streamer_dir()` が `g:108912345` 等のコロン入り ID を安全に受理・Windows 非予約フォルダ名へ変換することのテスト。

## Risks & Considerations

- **セキュリティ・パストラバーサル防御**: `:` は Windows のドライブ文字や代替データストリーム（ADS）に関係する文字だが、`safe_streamer_dir()` で `:` を `_`＋ハッシュへ変換し、`capture.py:176` でもファイル名で `:` を `_` に置換しているためファイルシステムへは出力されない。ただし `..` や `%2e`・`%2f`・`%5c` の拒否は引き続き維持する必要がある。
- **Streamlink 互換性**: Streamlink 組み込みの `twitcasting` プラグインの URL マッチャーは `https?://twitcasting\.tv/(?P<channel>[^/]+)` であり、正規化された `https://twitcasting.tv/<prefix>:<id>` と完全に整合する。

## Open Questions

なし（コード上の原因・影響範囲・下流の安全性まで確認済み）。
