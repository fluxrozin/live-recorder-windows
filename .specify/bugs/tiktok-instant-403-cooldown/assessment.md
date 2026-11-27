# Bug Assessment: TikTok インスタント録画で単発 403 後に共有クールダウンが 60 秒間ブロックし続ける問題

- **Slug**: tiktok-instant-403-cooldown
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: high

## Report (verbatim or summarized)

> インスタント録画しようとすると以下が出る。配信中なのに。
>
> 直近の開始失敗
> 16:53:20 TikTok（配信者B）：共有外部枠は待機中です
> 16:53:08 TikTok（配信者B）：共有外部枠は待機中です
> 16:52:41 TikTok（配信者B）：TikTok配信中を確認できません（UNKNOWN: http_403_unconfirmed）
>
> これはUX的にぜったい良くない。不具合であり修正すべき

## Symptom

配信中の TikTok 配信者（`配信者B`）に対して利用者がインスタント録画を開始した際、初回に公開 room API が単発の HTTP 403（`http_403_unconfirmed`）を返すと、その後 60 秒間にわたり再試行しても TikTok へ問い合わせすら行われず「`共有外部枠は待機中です`」という理由・残り秒数不明のエラーで全操作が拒否され続ける。本来は単発 403 で無関係な配信者や利用者のインスタント録画まで 60 秒間グローバル閉塞せず、適切な間隔制御と再試行（および万一の 429 待機時は残り秒数の明示）によって配信中の録画を開始できるべきである。

## Reproduction

1. バックエンドを起動し、TikTok の定期監視が稼働している状態で配信中の TikTok URL（例: `https://www.tiktok.com/@配信者B/live`）をインスタント録画から開始する。
2. `probe_room()` が TikTok `api-live/user/room` から単発の HTTP 403 を受ける（`16:52:41`）。
3. `tiktok.py:160-162` が `budget.cooldown(MONITOR_SCOPE, time.time() + 60)` を永続 DB へ書き込む。
4. 直後（`16:53:08`・`16:53:20`）に利用者がインスタント録画を再実行すると、`budget.reserve()` が 60 秒クールダウンに阻まれて即座に `共有外部枠は待機中です` で失敗する。

## Suspected Code Paths

- `src/live_recorder_windows/tiktok.py:160-162` — `probe_room()` が `response.status_code == 403` のときに `budget.cooldown(MONITOR_SCOPE, time.time() + 60)` を設定している。これにより単発 403 でもサービス全体の `MONITOR_SCOPE` が 60 秒間完全ブロックされ、他の配信者監視・手動確認・インスタント録画まですべて `共有外部枠は待機中です` で拒否される（`docs/capture-spec.md` §4.1.2「サービス全体に適用される 429／Retry-After 等の明示的な制限は当該サービスの共有枠に反映する。個別障害は対象別バックオフを基本とし、無関係な配信者や独立タスクを止めない」にも反する）。
- `src/live_recorder_windows/tiktok.py:143-155` — `probe_room()` が監視スレッドとインスタント録画スレッドから最小間隔制御なしで同時・連続実行されうるため、定期監視直後にインスタント録画を押すと短時間バーストで TikTok から空 403 を引き起こしやすい。また 403 応答時に共有 `httpx.Client` の Cookie がクリアされず、汚染 Cookie が後続リクエストへ残る可能性がある。
- `src/live_recorder_windows/tiktok.py:409-416` — `record_tiktok_live()` のインスタント開始時（`initial_broadcast is None`）に、`probe_room()` が単発の 403（`http_403_unconfirmed`）を返しただけで即座に `ExternalHeld` で失敗終了し、短い間隔を空けた再確認を行わない。
- `src/live_recorder_windows/external.py:47-49` — クールダウン中のエラー文言が `共有外部枠は待機中です` 固定であり、残り秒数が一切表示されないため UX が悪い。

## Root Cause Hypothesis

直接原因は 2 点である（confidence: high）。

1. **403 への 60 秒グローバルクールダウン誤適用（confidence: high）**: `tiktok.py:160-162` で HTTP 403 に対して `budget.cooldown(MONITOR_SCOPE, time.time() + 60)` を設定したため、1 回の 403 で以後 60 秒間すべての TikTok 操作（利用者が明示実行したインスタント録画を含む）が `共有外部枠は待機中です` で一律拒否されるようになった。403 の監視側バックオフは既に `MonitorScheduler` の配信者単位バックオフ（`monitor.py:191-198`）で処理されており、サービス全体の 60 秒ロックは過剰かつ仕様（要求§4.1.2）と矛盾している。
2. **バーストによる単発 403 誘発とインスタント開始時の即失敗（confidence: high）**: 監視ループとインスタント録画が `api-live/user/room` を最小間隔なしに連続で叩く構成になっており（参照実装 `live-recorder` の実測知見では 1.5 秒以上の間隔が必要）、単発 403 が起きた際に共有クライアントの Cookie リセットも短い待機後の再試行もせず即エラー終了している。

## Proposed Remediation

**Preferred**: 以下の 4 点を最小変更で修正する。

1. **403 でのサービス共有クールダウン撤廃と Cookie クリア（`src/live_recorder_windows/tiktok.py`）**:
   - `probe_room()` から `elif response.status_code == 403: budget.cooldown(...)` を削除し、サービス共有クールダウンは仕様通り `429 / Retry-After` のみに限定する（監視側の 403 連続失敗は引き続き `MonitorScheduler` の対象別指数バックオフで制御する）。
   - 403 応答時は共有 `httpx.Client` の `http.cookies.clear()` を行い、ブロックされたセッション Cookie を引きずらないようにする。
2. **TikTok 公開 room API 呼出の最小間隔シリアライズ（`src/live_recorder_windows/tiktok.py`）**:
   - プロセス内の `threading.Lock` と最終呼出時刻を用いて、`probe_room()` の HTTP GET 間に最小間隔（`ROOM_MIN_GAP_SECONDS = 1.5` 秒、参照実装 `live-recorder` の実測値）を確保する。これにより監視ループとインスタント録画が衝突して空 403 を誘発するバーストを防ぐ（テスト用モック注入時も高速動作できるよう、必要に応じ調整可能な定数にする）。
3. **インスタント録画開始時の単発 403 自動リトライ（`src/live_recorder_windows/tiktok.py`）**:
   - `record_tiktok_live()` で `initial_broadcast is None`（インスタント録画）の初回 `probe_room()` が `http_403_unconfirmed` を返した場合、即座に諦めず `stop.wait(2.0)` を挟んで最大 1 回だけリトライする（合計最大 2 回、通常予算枠内）。それでも失敗した場合は分かりやすい理由を返す。
4. **クールダウン時の残り秒数表示（`src/live_recorder_windows/external.py`）**:
   - `Budget.reserve()` で `cooldown` に当たった際、`残り約 {ceil(until - now)} 秒` をメッセージに含め（例: `共有外部枠は待機中です（残り約45秒）`）、429 等の正当な待機時にも利用者が状況を把握できるようにする。

**Alternatives**:
- インスタント録画時に `probe_room()` を完全にスキップして直接 Streamlink を起動する案もあるが、`broadcasts.external_id`（配信同一性）の確定と配信中確認（要求§4.1.2・§4.1.4.1）を省略することになるため採用しない。

**Files likely to change**:
- `src/live_recorder_windows/tiktok.py`
- `src/live_recorder_windows/external.py`
- `tests/test_m4_core.py`
- `tests/test_external.py`

**Tests to add or update**:
- `probe_room()` が HTTP 403 を受けても `Budget` の共有 `cooldown` を立てず、直後の別リクエストが `共有外部枠は待機中です` でブロックされないこと、および 403 時にクライアントの Cookie がクリアされることの単体テスト。
- `probe_room()` が HTTP 429 を受けた場合は引き続き共有 `cooldown` が立ち、`Budget.reserve()` のエラーメッセージに残り秒数が含まれることの単体テスト。
- `record_tiktok_live()`（インスタント録画）で初回 `probe_room()` が 403 を返しても 1 回リトライして 2 回目の LIVE 応答で録画開始できることの単体テスト。

## Risks & Considerations

- **403 連打の抑止バランス**: 403 のグローバル 60 秒ロックを外しても、監視ループ側には配信者別指数バックオフ（15→30→60 秒）と `MONITOR_MAX_PER_MIN = 10` 回/分の上限があり、さらに 1.5 秒の最小間隔シリアライズが入るため、403 連打にはならない。
- **既存テストの実行速度**: `ROOM_MIN_GAP_SECONDS = 1.5` 秒をテストで何度も叩くと遅くなるため、テスト時は定数を monkeypatch するか、1.5 秒待機がテストを遅延させない実装（初回は待機 0 秒）にする。
- **真の 429 レート制限の維持**: 429 応答時の `budget.cooldown(MONITOR_SCOPE, ...)` は仕様上の必須安全機構であり維持する。

## Open Questions

- なし（報告ログの 3 行とコードの対応関係が完全に一致している）。
