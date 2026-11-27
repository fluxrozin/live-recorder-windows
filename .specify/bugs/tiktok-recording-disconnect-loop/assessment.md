# Bug Assessment: TikTok 録画が約5秒で切断・再開始を繰り返すループと Streamlink 失敗原因の不可視化

- **Slug**: tiktok-recording-disconnect-loop
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: high

## Report (verbatim or summarized)

> tiktok録画で、録画を開始できるようになったが、5秒くらいで切れて、再び録画開始、切れる、録画、を繰り返す。403かもしれない

## Symptom

TikTok LIVE の録画を開始しても約5秒で切断され、その後すぐに再び録画開始→約5秒で切断を延々と繰り返す。本来は継続録画されるか、回復不能な失敗（403 や再試行上限到達）時は原因をログへ残したうえで同一配信への自動再開始を停止すべきである。

## Reproduction

1. TikTok 配信者を監視 ON・自動録画 ON で登録し、バックエンドを実接続許可状態で起動する。
2. 対象配信者が LIVE（`status == 2`）の状態で監視ループが自動録画 `start_auto()` を起動する。
3. Streamlink 子プロセス（`copy_tiktok`）が 403 等で失敗または数秒で終了すると、セッションが約5秒後に終了し、次の監視巡回（既定 6.1 秒間隔）で再び `start_auto()` が起動して開始・切断を繰り返す。

- [NEEDS CLARIFICATION: 実機で 1 試行あたり MP4 セグメント（数秒分）が保存されているか、それとも 0 バイト失敗（`書込済み映像データがありません`）でセッションが終了しているか]
- [NEEDS CLARIFICATION: 事象発生時の `/logs` に `capture failed platform=tiktok ... reason=書込済み映像データがありません` が繰り返し記録されているか]

## Suspected Code Paths

- `src/live_recorder_windows/monitor.py:253-256` — `MonitorScheduler._handle_state()` が自動録画起動前に `is_broadcast_auto_suppressed()`（`manual_stop` のみ）しか確認しておらず、`retry_budgets`（`auto:{broadcast_id}:recording`）の `suppression_reason == "retry_exhausted"` や `next_allowed_at` を見ていないため、予算枯渇後も毎巡回（既定 6.1 秒ごと）に `start_auto()` を無限に呼び出す。
- `src/live_recorder_windows/capture.py:224-230, 311-322` — `reserve_attempt()` が `retry_exhausted` で即拒否した場合や `copy_tiktok` が 0 バイトで即失敗した場合（`valid_segments == 0`）でも、`run_capture()` の `finally` が `late_receive_wait_seconds`（既定 **5 秒**）待機してから `ValueError("書込済み映像データがありません")` で終了するため、UI 上「録画開始 → 約5秒で切れる」挙動が毎回再現される。
- `src/live_recorder_windows/media.py:219-224, 241-248` — `is_external=True`（TikTok / TwitCasting）のとき `stderr=subprocess.DEVNULL` かつ `return_code` 未記録となっており、Streamlink 子プロセスが返した 403・`PluginError`・`StreamError`・品質不一致等の実原因が完全に破棄されている（`docs/capture-spec.md` §4.1.4 の秘匿済み stderr / 終了コード追跡契約にも未達）。
- `src/live_recorder_windows/streamlink_child.py:61-80` — `copy_tiktok()` が毎回新規の Cookie なし `Streamlink()` セッションで `plugin.streams()` を呼び、`https://www.tiktok.com/api-live/user/room` へ再アクセスする（`monitor.py` の `shared_tt_client` の Cookie を引き継がない）。また Streamlink 8.6.3 の `TikTok._get_streams_live()` は `Referer` を API 呼出のみに付与し、FLV 取得用 `HTTPStream(self.session, url)` には `Referer` / `Origin` ヘッダを設定しないため、CDN 側で 403 または短時間切断が起きうる。
- `src/live_recorder_windows/tiktok.py:388, 406-411` および `src/live_recorder_windows/recorder.py:331-342` — `record_tiktok_live()` が `http_client` を受け取らず毎回新規 `httpx.Client` を生成しているため、切断後の `_recheck_same_stream()` も Cookie なしのコールドクライアントで `probe_room()` を叩き、403 で `False` を返してセッションを即終了させやすい。

## Root Cause Hypothesis

本事象は **(1) Streamlink 子プロセスの TikTok 取得失敗／短時間切断（403 等）** と **(2) 自動録画の再試行予算枯渇・失敗時の無限再起動ループ＋5秒待機** の複合原因で発生している（confidence: high）。

1. **無限 5 秒ループの確定メカニズム（confidence: high）**: `copy_tiktok()` が 403 等で失敗（または短時間で切断）して再試行予算（`auto:{broadcast_id}:recording`, `reconnect_max_attempts=5`）を消費しきった後、あるいは `_recheck_same_stream()` が `False` を返してセッションが終了した後、`monitor.py:253-256` は `retry_budgets` の `retry_exhausted` / `next_allowed_at` を参照せず次の監視巡回（既定 6.1 秒）で同じ `broadcast_id` に対して `start_auto()` を再実行する。新セッションは DB 行と `collect_tiktok_comments`（Euler Stream 署名枠を消費）を起動したうえで、`reserve_attempt()` が即 `retry_exhausted` を返しても `capture.py:312-315` が `late_receive_wait_seconds = 5` 秒待機してから失敗終了するため、画面上では「録画開始 → 約5秒で切れる → 再び録画開始」が配信終了まで無限に反復される。
2. **初回〜数回の切断／403 原因（confidence: medium — `stderr=DEVNULL` のため実応答未観測）**: `media.py:221` が外部配信時の子プロセス `stderr` を破棄しているため、実際に (a) Streamlink 内の `api-live/user/room` が Cookie なし新規セッションで 403 になっているのか、(b) FLV `HTTPStream` が `Referer` / `Origin` 欠如や CDN トークン制限で 403／数秒切断になっているのか、(c) 品質選択エラーになっているのかが観測できない状態になっている。

## Proposed Remediation

**Preferred**: 以下の 4 点を一体で修正する。

1. **Streamlink 子プロセスの診断可視化（`media.py` / `capture.py` / `logs.py`）**:
   - `media.py:221` で `is_external=True` の場合も `stderr` を一時ファイルへ取得し、終了コード・書込バイト数・秘匿済み stderr 要約（既存の `logs.redact()` に加え URL クエリ文字列や署名付き URL をマスクするサニタイズを通す）を呼び出し元へ返すか `logger.warning` へ記録する。これにより 403 の発生箇所（`api-live/user/room` か FLV CDN か）を確実に特定できるようにする（`docs/capture-spec.md` §4.1.4 準拠）。
   - `capture.py` の空試行・早期終了時の `collection_gaps.reason` にも、秘匿済みかつ短い診断コード（例: `streamlink_exit_1_http_403` 等）を残す。
2. **自動録画の無限再起動ループ停止と不要な 5 秒待機の解消（`monitor.py` / `retry_budget.py` / `capture.py`）**:
   - `retry_budget.py` に同一 `broadcast_id` の自動録画予算状態を確認するヘルパー（例: `is_auto_recording_blocked(engine, broadcast_id)`：`suppression_reason` 設定済みまたは `next_allowed_at > now` を判定）を追加し、`monitor.py:253-256` で `is_broadcast_auto_suppressed()` と併せてチェックする。ブロック中は `start_auto()` を呼ばず、不要な `sessions` 行生成・コメント接続（Euler 枠消費）を防ぐ。
   - `capture.py:311-316` で `valid_segments == 0` の場合（映像が 1 バイトも書かれていない、または `retry_denied` で即終了した場合）は `late_receive_wait_seconds`（5 秒）の遅延コメント待機をスキップして即座に `comment_local_stop.set()` する。
3. **TikTok Streamlink 接続のヘッダ・クライアント整備（`streamlink_child.py` / `tiktok.py` / `recorder.py`）**:
   - `streamlink_child.py:copy_tiktok()` で `session.http.headers.update({"Referer": "https://www.tiktok.com/", "Origin": "https://www.tiktok.com"})`（または `Referer: canonical`）を設定し、FLV `HTTPStream` 取得時にも正当な Referer が送られるようにする。
   - `recorder.py` / `server.py` 間で TikTok 監視用の共有 `httpx.Client` を `record_tiktok_live(..., http_client=...)` へ渡すか、`record_tiktok_live` 内の `_recheck_same_stream()` の失敗理由を `logger.warning` へ記録する。
4. **実機ログ確認後の追加対処（403 が `api-live/user/room` 由来だった場合）**:
   - 上記 1〜3 を適用した実機ログで、なお Streamlink の `api-live/user/room` 呼出が 403 になる場合は、Streamlink のバージョン確認や Cookie／リトライ待機方針を実測ログに基づいて追加調整する。

**Alternatives**:
- `monitor.py` で `retry_exhausted` 時に `broadcasts.auto_suppressed_at` 自体を書き込む案もあるが、`manual_stop`（手動停止抑止）と `retry_exhausted`（再試行予算枯渇）の意味を混同させないため、`retry_budgets` テーブルを正本として参照する Preferred 案の方が仕様（要求§6.5.2・§8.3）と整合する。
- `streamlink` をバイパスして `probe_room()` で得た FLV URL を直接 FFmpeg へ渡す案は、`docs/capture-spec.md` §4.1.4（「Streamlinkを唯一の録画エンジンとする」「独自HLS直接録画は初期実装対象外」）に反するため採用しない。

**Files likely to change**:
- `src/live_recorder_windows/media.py`
- `src/live_recorder_windows/capture.py`
- `src/live_recorder_windows/retry_budget.py`
- `src/live_recorder_windows/monitor.py`
- `src/live_recorder_windows/streamlink_child.py`
- `src/live_recorder_windows/tiktok.py`
- `src/live_recorder_windows/recorder.py`
- `src/live_recorder_windows/logs.py`（URL クエリ秘匿ヘルパー追加時）
- `tests/test_m4_core.py` / `tests/test_capture.py`

**Tests to add or update**:
- `retry_budgets` が `retry_exhausted` または `next_allowed_at` 待機中の `broadcast_id` に対して `MonitorScheduler` が `start_auto()` を再起動しないことの単体テスト。
- `valid_segments == 0`（例: `retry_denied` や空試行失敗）で `run_capture()` が `late_receive_wait_seconds`（5 秒）を待たずに即収束することの単体テスト。
- 外部 Streamlink 子プロセス（`is_external=True`）が非 0 終了した際に、終了コードと URL クエリ等を秘匿した stderr 要約がログ／診断へ残り、秘密情報や署名クエリが漏れないことの単体テスト。
- `copy_tiktok()` が `Streamlink` セッションに `Referer` ヘッダを設定していることの確認テスト。

## Risks & Considerations

- **秘密・署名 URL のログ漏洩リスク**: Streamlink の stderr には TikTok の署名付き FLV URL（`sign` / `auth_key` / `expire` 等のクエリ）や Cookie が含まれうるため、ログ・`collection_gaps`・Web 表示へ出す前に必ず URL クエリ文字列および認証トークンを秘匿すること（`docs/capture-spec.md` §4.1.4.1）。
- **Euler Stream 無料枠の浪費防止**: 現行の無限再起動ループでは 6 秒ごとに `collect_tiktok_comments` が起動して Euler 署名枠を浪費するため、`monitor.py` 側で予算枯渇時の `start_auto()` を確実に止めることが重要。
- **手動インスタント録画との分離**: `retry_budgets` の自動録画用キー（`auto:{broadcast_id}:recording`）による抑止は自動録画のみに適用し、利用者が明示実行するインスタント録画（`instant:{session_id}:recording`）は阻害しないこと。
- **Streamlink の制約**: 403 が TikTok 側の IP レート制限や匿名アクセス制限（Cookie 必須化）に起因する場合、`Referer` 追加だけでは解消しない可能性がある。その場合も、修正 1 の stderr 可視化と修正 2 の無限ループ停止により、正確な原因特定と安全な保留が成立する。

## Open Questions

- [NEEDS CLARIFICATION: 実際に録画フォルダへ約5秒の `.mp4` ファイルが複数生成されているか、それともファイル未生成のまま履歴に `held`（失敗）セッションが増え続けているか？]
- [NEEDS CLARIFICATION: 現在の `/logs` 画面に `capture failed platform=tiktok` や `http_403_unconfirmed` が出ているか？]
