# Bug Assessment: TikTok `liveRoom.status == 1` の誤バックオフおよび `status == 2` でも録画開始されない問題

- **Slug**: tiktok-room-status-1-backoff
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: critical

## Report (verbatim or summarized)

> tiktok配信で、配信開始しても状態不明のステータスで、開始されない。おそらくroom_status_1の扱いがちゃんとしてない。また、状態不明になった後、監視間隔が伸びるようだ。room_status_1はそのあと2に変わって配信されるものと理解しているので、監視間隔が伸びていると、開始を逃すことになる
>
> 上記に加え、ステータスが2になっても録画開始されないようだ。

## Symptom

TikTok 配信の監視において、以下の 2 つの症状が重なっている：
1. 公開 room API が `liveRoom.status == 1`（準備中等の遷移状態）を返すと `UNKNOWN`（状態不明）となり、同時にエラー用の指数バックオフ（15 秒 → 30 秒 → 60 秒）が適用されて監視間隔が引き伸ばされるため、`status == 2` への遷移（配信開始）を逃す／大きく遅延する。
2. さらに、`liveRoom.status == 2` になっても自動録画が開始されない（`UNKNOWN` のまま、または自動起動経路で失敗・黙殺される）。

期待される動作は、`status == 1` / `3` ではエラーバックオフを掛けず通常周期で `status == 2` への遷移を監視し、`status == 2` かつ有効な Stream ID を確認できたら即座に自動録画を開始（失敗時は原因をログ・画面へ明示）することである。

## Reproduction

1. TikTok 配信者を監視 ON・自動録画 ON で登録する。
2. 配信準備中（`liveRoom.status == 1`）に `MonitorScheduler.check_streamer()` が `TikTokProbe("UNKNOWN", reason="status_1_ambiguous", http_status=200)` を受け取ると、`monitor.py:168-180` がエラー用指数バックオフ（15s → 30s → 60s）を適用し、後続の `_tick_once()` が当該配信者をスキップする。
3. 配信開始後（`liveRoom.status == 2`）に以下のいずれかの条件に該当すると録画が開始されない：
   - **経路 A（`streamId` 抽出漏れ）**: `liveRoom.status == 2` でもトップレベル `liveRoom.streamId` が欠落・空文字で、`stream_id` / `stream_id_str` や `streamData.pull_data.stream_data`（JSON 文字列内）にのみ Stream ID がある場合、`tiktok.py:77-88` が `live_without_stream_id`（`UNKNOWN`）を返して録画を開始せず、さらにバックオフに入る（Streamlink 8.6.3 自身も `streamId` を `optional` と定義している）。
   - **経路 B（自動録画時の二重 `probe_room()` による枠消費・失敗）**: 監視側で `LIVE` と `Broadcast` を確定して `recorder.start_auto()` を呼んだ直後、`_run_tiktok()` → `record_tiktok_live()`（`tiktok.py:347`）が再度 `probe_room()` を呼び出して監視枠（`MONITOR_SCOPE`）を二重消費する。枠上限や一時応答揺らぎで 2 回目が `ExternalHeld` になると録画スレッドが即終了し、録画が開始されない。
   - **経路 C（開始不可・例外のサイレント失敗）**: `recorder.start_auto()`（`recorder.py:221-223`）が `availability()` 不可（保護未確認等）時にログなしで `return None` し、また `_guard()`（`recorder.py:257-290`）も例外を `logger` へ出力せず、`media.py:221` も外部 Streamlink 子プロセスの `stderr` を `DEVNULL` に捨てているため、開始失敗の原因がログに残らない。

## Suspected Code Paths

- `src/live_recorder_windows/monitor.py:139-141, 167-186` (`MonitorScheduler._tick_once`, `check_streamer`) — HTTP 200 の正常遷移状態（`status_1_ambiguous` / `status_3_ambiguous`）にも通信障害と同じ指数バックオフ（15s → 30s → 60s）と `consecutive_failures` 加算を適用している。
- `src/live_recorder_windows/tiktok.py:76-95` (`parse_room_response`) — `status == 2` 時に `liveRoom.get("streamId")` のみを参照しており、他の実在 Stream ID フィールド（`stream_id`、`stream_id_str`、`streamData.pull_data.stream_data` 内 `common.stream_id` 等）を確認していない（注：`roomId` での代用は仕様 §4.1.2 で禁止）。また非障害の遷移状態（`status in {1, 3}`）と障害 `UNKNOWN` を区別する属性がない。
- `src/live_recorder_windows/tiktok.py:104-109` (`probe_room`) — `"staleTime": 600000`（600 秒）を送っており、状態遷移（`1 → 2`）のキャッシュ遅延リスクがある。
- `src/live_recorder_windows/tiktok.py:331-353` (`record_tiktok_live`) & `src/live_recorder_windows/recorder.py:218-246, 316-326` (`start_auto`, `_run_tiktok`) — 監視側が取得済みの `Broadcast` を渡さず、`record_tiktok_live()` 内で再度 `probe_room()` を実行して枠を二重消費・再失敗リスクを生んでいる。
- `src/live_recorder_windows/recorder.py:221-226, 253-292` (`start_auto`, `_guard`) & `src/live_recorder_windows/media.py:221` (`capture_stream`) — `start_auto` の抑止理由や `_guard` の例外が `logger` に記録されず、外部 Streamlink 失敗理由も `DEVNULL` へ捨てられている。

## Root Cause Hypothesis

1. **バックオフ誤適用（確信度: high）**: `monitor.py:168-180` が `status_1_ambiguous` / `status_3_ambiguous` の正常 HTTP 200 応答を通信エラーと同じ指数バックオフ対象にしているため、`status == 1` 観測後に最大 60 秒監視が止まる。
2. **`status == 2` で録画開始されない複合要因（確信度: high）**:
   - `parse_room_response()` が `liveRoom.streamId` のみを見ており、`streamData` 内等にある Stream ID を拾えず `live_without_stream_id`（`UNKNOWN`）に落ちる経路がある。
   - `start_auto()` → `_run_tiktok()` → `record_tiktok_live()` が監視直後に `probe_room()` を二重実行しており、監視枠超過や一時揺らぎで開始に失敗する。
   - 開始抑止（`availability()` 不可等）や `_guard()` 例外・Streamlink 失敗がログ出力されないため、障害切り分けが困難になっている。

## Proposed Remediation

**Preferred**:
1. **遷移状態（`status == 1` / `3`）の非バックオフ化（`src/live_recorder_windows/monitor.py`, `src/live_recorder_windows/tiktok.py`）**:
   - `ProbeResult` に `backoff: bool`（デフォルト `False`、実障害 `ERROR` や `403`/`429` 制限時のみ `True`）を持たせ、`status_1_ambiguous` / `status_3_ambiguous` では指数バックオフも `consecutive_failures` 加算も行わず（既存バックオフも解除）、通常周期で `status == 2` への遷移を即座に追う。
2. **`status == 2` の Stream ID 抽出強化と `staleTime` 見直し（`src/live_recorder_windows/tiktok.py`）**:
   - 仕様 §4.1.2（`roomId` を `streamId` へ代用しない）を厳守したうえで、`liveRoom.streamId` に加えて `liveRoom.stream_id` / `liveRoom.stream_id_str`、および `liveRoom.streamData.pull_data.stream_data`（JSON 文字列）内の `common.stream_id` 等の実在する Stream ID フィールドもフォールバック抽出する。
   - `probe_room()` のクエリから `"staleTime": 600000` を除去する。
3. **自動録画開始時の二重 `probe_room()` 廃止（`src/live_recorder_windows/recorder.py`, `src/live_recorder_windows/tiktok.py`）**:
   - `Active`（または `_run_tiktok`）へ監視確定済みの `Broadcast` を渡し、`record_tiktok_live()` に `initial_broadcast: Broadcast | None = None` を追加する。自動録画（`mode == "auto"`）で確定済み `Broadcast` がある場合は初回の二重 `probe_room()` をスキップして直ちに `run_capture()` を開始する（インスタント録画は従来通り初回 `probe_room()` を実行）。
4. **開始抑止・例外のログ可視化（`src/live_recorder_windows/recorder.py`）**:
   - `start_auto()` で `availability()` 不可や上限到達によりスキップした場合、および `_guard()` で例外が発生した場合に、`logger.warning` へ構造化・秘匿済み理由を記録する。

**Alternatives**:
- `status == 1` を `LIVE` 扱いにする案は `docs/capture-spec.md` §4.1.2（MUST）に反し、空試行で予算消費するため不採用。

**Files likely to change**:
- `src/live_recorder_windows/monitor.py`
- `src/live_recorder_windows/tiktok.py`
- `src/live_recorder_windows/recorder.py`
- `tests/test_m4_core.py` および `tests/test_review_fixes.py`

**Tests to add or update**:
- `status == 1` / `3`（`status_1_ambiguous` / `status_3_ambiguous`）直後の `_tick_once()` がバックオフでスキップされず、次の `status == 2` で自動録画が開始されること、`consecutive_failures` も増えないことのテスト。
- `ERROR` や `403`/`429` では引き続き指数バックオフと `consecutive_failures` が機能することのテスト。
- `parse_room_response()` が `liveRoom.streamId` 欠落時に `streamData.pull_data.stream_data` 内 `common.stream_id` から Stream ID を抽出して `LIVE` を返す一方、`roomId` しか無い場合は引き続き `live_without_stream_id`（`UNKNOWN`）となることのテスト。
- `start_auto()` 経由の `record_tiktok_live(..., initial_broadcast=...)` が監視直後に二重 `probe_room()` を行わず録画開始することのテスト。
- `probe_room()` が `staleTime=600000` を送らないことのテスト。

## Risks & Considerations

- **仕様 §4.1.2 の厳守**: `roomId` を `streamId` へ代用しないこと、`status == 1` / `3` で開いている録画を止めないこと、監視レート上限（最大 10 回/分）を維持すること。
- **ログ秘匿**: `recorder.py` へ追加する警告ログに秘密値を含めないこと（既存の `redact` / 短い理由文字列のみ）。

## Open Questions

- [NEEDS CLARIFICATION: もし実環境で `status == 2` のときに「配信者一覧の『確認』ボタン」や「ログ画面（`/logs`）」に特定のエラー理由が出ている場合、上記のいずれに該当するかを修正後の実機確認で照合する]
