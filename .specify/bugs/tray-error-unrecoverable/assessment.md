# Bug Assessment: トレイアイコンが異常（✖）状態になると起動・停止・限定復旧のいずれも実行できず復旧不能になる

- **Slug**: tray-error-unrecoverable
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: critical

## Report (verbatim or summarized)

> トレイアイコンが✖印になって起動ができなくなって、そこから復旧できない
> （追加報告＋スクリーンショット）ダイアログも文字化けしています。合わせて直したい
> - スクリーンショット：「停止に失敗しました」ダイアログで、固定文言「安全停止を確認できなかったためトレイを維持します。」は正常表示される一方、2行目の CLI `stderr` メッセージ（「停止対象の所有と稼働状態を確認できません」）が文字化け（`~'Ω...`）している。

## Symptom

Windows トレイクライアント（`LiveRecorder.exe`）のアイコンが異常・状態不明（グレー円＋赤い✖、`error`）に遷移すると、トレイメニューの「起動」を実行しても即座に失敗して✖のまま戻り、「停止」「再起動」は無効化され、「停止して終了」も `stop` 失敗により終了できず、「復旧・保守...」ダイアログを開いても「閉じる」ボタンしか表示されない完全なデッドロック状態に陥る。さらに、失敗時に表示されるエラーダイアログ（「停止に失敗しました」等）で、Python CLI の標準エラー出力に含まれる日本語メッセージが文字化けして原因が判読できない。期待される動作は、(1) 起動直後の過渡状態で誤って異常判定・多重起動しないこと、(2) バックエンドがHTTP無応答・異常終了・残骸 `endpoint.json`/`stop.json` の状態に陥っても、所有確認済みの対象に対して安全な停止または限定復旧（残骸整理・再起動）をGUI/CLIから実行して正常稼働へ戻せること、(3) CLI の標準出力／標準エラーを UTF-8 で授受し、ダイアログやログの日本語メッセージが文字化けしないことである。

## Reproduction

実機確認（読取専用）により、現在まさにこの状態が発生していることを確認済み：

1. トレイ起動／再起動の過渡期（`endpoint.json` 書込後〜uvicorn リッスン開始前、または直前の異常終了直後）に `LiveRecorder.exe` が `live-recorder start` を起動し、`pollStartProgress()` で `live-recorder status --json` を確認する。
2. `status --json` が `{"state": "unknown", ...}` を返すと、`windows/client/src/main.cpp:518` が `childAlive == true` でも `stillStarting` を `false` と判定して即座に起動失敗扱いへ落とし（`tray.log`: `start did not reach running state=unknown child_alive=1`）、エラー状態（✖）または自動再起動へ遷移する。
3. 実環境では `live-recorder.exe --project-root C:/Users/aoki/Projects/repo-lrw-neon-alt start --auto-restart`（PID 25908 → 68220 → 49644）が `18:47:41` に起動して `runtime.lock` を保持したまま、`endpoint.json`（`port=8082`, `instance_id=80b0c381-...`）を書き出し、`monitor` スレッドを稼働させ続けている（`external-budget.sqlite3` を継続更新、CPU 1コア約100%消費）にもかかわらず、`127.0.0.1:8082` はリッスンしていない状態（`WSAECONNREFUSED`）になっている。
4. この状態（および `run_lock` 解放後に `endpoint.json` / `stop.json` が残存した異常終了状態）になると、以下の全経路が詰まる：
   - **トレイ「起動」**: `live-recorder start` が `runtime.lock` の `Busy`（または残骸 `endpoint.json`/`stop.json` による `ValueError("前回の停止が確認できません。限定復旧で確認してください")`）で即終了コード 1。
   - **トレイ「停止」「再起動」**: `stateKey == "error"` のためメニュー自体が無効化されている（`main.cpp:259-260`）。
   - **トレイ「停止して終了」／CLI `live-recorder stop`**: `status()` が HTTP health 不通時に `endpoint=None` を返すため、`stop()` が `stop.json` を書く前に `ValueError("停止対象の所有と稼働状態を確認できません")` で即失敗する（`tray.log`: `stop failed code=1`）。
   - **トレイ「復旧・保守...」／CLI `live-recorder recovery inspect --json`**: `exclusive(target.run_lock)` の `Busy` または `endpoint.json`/`stop.json` 残存により `safely_stopped: false, sources: []` が返り、ダイアログには「閉じる」ボタンしか出ない。

※補足: PID 49644 自体がなぜポート 8082 をリッスンせず CPU 100% 状態に陥ったかの直接のスタックトレースは、読取専用評価のため未採取 `[NEEDS CLARIFICATION: 稼働中プロセス PID 49644 がポート 8082 を失い CPU 100% になった直接原因（uvicorn 終了処理のハング／イベントループのスピン／起動直後の例外等）]`。ただし、この状態や異常終了からの**復旧不能デッドロック**自体はコード上で 100% 再現・確定している。

## Suspected Code Paths

- `windows/client/src/main.cpp:518` (`TrayController::pollStartProgress`) — `stillStarting` が `state == "starting" || (state == "stopped" && childAlive)` のみで、`state == "unknown" && childAlive` を除外している。`endpoint.json` 生成直後〜HTTP受付開始前の `state == "unknown"` を即座に起動失敗扱いとし、子プロセス生存中にもかかわらずエラー表示や不要な自動再起動を引き起こす。
- `windows/client/src/main.cpp:258-262` (`TrayController::setVisualState`) — `stateKey == "error"` 時に「停止」「再起動」を無効化しており、HTTP無応答だが生存中のバックエンドを停止する導線が無い。
- `src/live_recorder_windows/runtime.py:259-306` (`status`) —
  1. `run_lock` が `Busy` かつ `endpoint.json` が所有一致している場合でも、HTTP health が不通だと `state="unknown"`, `endpoint=None` を返し、「所有確認済みの起動中／HTTP無応答」と「所有不明」を区別しない。
  2. `run_lock` が解放済みで `endpoint.json` / `stop.json` が残存している場合も `state="unknown"` を返し、手動起動・復旧のいずれも進めない。
- `src/live_recorder_windows/runtime.py:309-335` (`stop`) — `status()` が `endpoint=None` を返すと即座に `ValueError("停止対象の所有と稼働状態を確認できません")` を送出するため、所有確認済み `endpoint.json` が存在し `run_lock` が `Busy` でも `stop.json` を書き込んで停止要求を送ることができない。また `endpoint.json` に `pid` が記録されておらず、ハングした所有プロセスの生存・終了確認や段階的強制回収ができない。
- `src/live_recorder_windows/server.py:335-346` (`start`) —
  1. `endpoint.json` を `asyncio.run(service.serve(sock))` より前に書き込むため、uvicorn リッスン前に `status()` が `unknown` を返すウィンドウがある。また `endpoint.json` にプロセス識別子（`pid`・作成時刻等）を含めていない。
  2. `stop.json` と `endpoint.json` の `unlink()`（343〜346行）が `finally:` ブロックの外にあり、`service.serve(sock)` が例外で終了すると必ず残骸ファイルが残り、次回の手動 `start`（310行）と `recovery inspect`（`recovery.py:20`）が永久に拒否される。
  3. `uvicorn` のロガーが `app.log` に接続されていない（`logs.py:22` は `live_recorder_windows` ロガーのみ）ため、`QProcess::startDetached()` 起動時に uvicorn の起動エラー・終了理由・例外が一切ログに残らない。
- `src/live_recorder_windows/recovery.py:10-46, 68-96` (`inspect`, `repair`) — `run_lock` が `Busy` または `endpoint.json`/`stop.json` が残存していると `safely_stopped=False`, `sources=[]` となり、限定復旧入口（`recovery` コマンド群およびトレイの「復旧・保守...」ダイアログ）に、所有確認済みの無応答プロセス停止や残骸 `endpoint.json`/`stop.json` の安全なクリアを行う手段が存在しない。
- `src/live_recorder_windows/cli.py:15-20, 201-203` (`_write`, `main`) — `_write()` は `as_json=True` の場合のみ `sys.stdout.reconfigure(encoding="utf-8")` を呼んでおり、`sys.stderr`（および非JSONの `sys.stdout`）は UTF-8 に設定されていない。日本語 Windows 環境（既定コードページ CP932）では例外メッセージが CP932 バイト列で `stderr` に出力される。
- `windows/client/src/main.cpp:265-298, 325, 559, 603, 641, 648, 655, 662, 711-712` (`TrayController::runCli` および各結果ダイアログ) — `QProcess` 起動時に `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8` を設定しておらず、CP932 で返された CLI の `stderr`/`stdout` を `QString::fromUtf8(...)` でデコードしているため、「停止に失敗しました」・復旧・設定変更ダイアログおよび `tray.log` の日本語メッセージがすべて文字化けする。

## Root Cause Hypothesis

1. **復旧不能デッドロック**: 所有確認済みバックエンドが HTTP 無応答（`run_lock` 保持中）または異常終了（`endpoint.json`/`stop.json` 残存）になった際に、起動・停止・限定復旧の全経路が相互にブロックし合う設計上のデッドロックが根本原因である（確信度: **high** — 実機プロセス・ファイル・ログとソースコードの挙動が完全に一致）。
   具体的には、(a) `server.py` が `endpoint.json` に PID を記録せず、クリーンアップを `finally:` 外に置き、`uvicorn` ログも欠落しているため、起動失敗・例外終了・HTTPハング時に状態が `unknown` に固定される、(b) `runtime.py` の `status()` / `stop()` が HTTP health 成功を停止要求送出の前提にしているため、HTTP無応答の所有プロセスに `stop.json` すら送れず、`stop` も「停止して終了」も失敗する、(c) `recovery.py` と `main.cpp` の「復旧・保守...」ダイアログに残骸 `endpoint.json`/`stop.json` の確認・掃除や無応答の所有プロセスの安全停止手段が存在しない、(d) さらに `main.cpp:518` の `pollStartProgress()` が起動過渡期の `state == "unknown"`（`childAlive == true`）を即失敗扱いにしてエラー遷移・二重起動を誘発している。
2. **ダイアログ文字化け**: 日本語 Windows の既定エンコーディング（CP932）で `cli.py` が `sys.stderr`（および非JSON `sys.stdout`）へ日本語エラー文を出力する一方、`main.cpp` が `PYTHONUTF8=1` 等を指定せずに `QString::fromUtf8()` で解釈しているため、バイト列とデコーダのエンコーディング不一致による文字化けが発生している（確信度: **high** — スクリーンショットと `cli.py:17,202` / `main.cpp:559` の実装が完全に一致）。

## Proposed Remediation

**Preferred**:

1. **所有プロセスの識別情報追加とクリーンアップ・ログ保全（`src/live_recorder_windows/server.py`, `src/live_recorder_windows/logs.py`）**:
   - `endpoint.json` に `pid`（および可能ならプロセス起動時刻・`project_root`・`instance_id`）を記録する。
   - `server.py:343-346` の `stop.json` / `endpoint.json` の削除処理を `try ... finally:` 内に移動し、例外終了時にも自己所有分を確実に後始末する。
   - `server.py:340` 周囲で未処理例外を `logger.exception(...)` で `app.log` に記録し、`uvicorn.error` ロガー（または同等の起動・終了・例外イベント）も秘匿付きで `app.log` へ出力するようにして、非コンソール起動時のブラックボックス化を防ぐ。
   - `server.py` で `uvicorn` の起動完了（または `serve` 開始直前）との整合を取り、起動直後の短時間は `status()` が `starting` と判別できるようにする。

2. **HTTP 無応答な所有プロセスへの安全な停止・復旧経路の確立（`src/live_recorder_windows/runtime.py`, `src/live_recorder_windows/recovery.py`, `src/live_recorder_windows/cli.py`）**:
   - `status()` で `run_lock` が `Busy` かつ所有一致の `endpoint.json` がある場合、`started_at` から起動猶予内であれば `state="starting"` とし、猶予超過後の HTTP 不通は「所有確認済み・HTTP無応答」と判別できる情報（`owned_unresponsive` 等の診断フィールド、または既存キー互換を保った拡張）を返す。
   - `stop()` で HTTP health 不通時でも、`run_lock` が `Busy` かつ `endpoint.json` の `project_root` と `instance_id` が所有一致していれば、まず `stop-intent.json` と `stop.json` を書き込んで正常停止を待機する（`watch_stop` が生きている場合はこれで安全停止する）。それでも停止予算内に収束しない場合は、所有確認済みの明示操作（例：`recovery` 経由の強制回収や `--force` 付き停止）で `endpoint.json` の `pid` とコマンドライン／起動時刻を照合した上で、所有プロセスに限定して安全に終了できる経路を設ける（無断自動 kill は `docs/tray-spec.md` §15.4.2 に従い行わず、利用者の明示確認時のみ）。
   - `recovery inspect` で「`run_lock` 解放済みだが所有一致の残骸 `endpoint.json` / `stop.json` が残存している状態（`stale_runtime_state`）」および「`run_lock` 保持中だが HTTP 無応答な所有プロセスが存在する状態（`unresponsive_owned_process`）」を明示的に分類して返し、`recovery` サブコマンド（例：`recovery clear-stale --confirm` / `recovery stop-unresponsive --confirm` 等）で安全にクリーンアップ・停止できるようにする。

3. **トレイクライアントの起動待機・エラー時操作・文字化け修正（`windows/client/src/main.cpp`, `src/live_recorder_windows/cli.py`）**:
   - `pollStartProgress()`（518行）で `childAlive == true` の間は `state == "unknown"` も `stillStarting` に含め、`deadlineMs` までは即座に失敗扱い・二重起動しないようにする。
   - `onRecoveryDialog()`（600行〜）で、`recovery inspect --json` が返す `stale_runtime_state` や `unresponsive_owned_process` 等の状態と具体的な理由（日本語）を表示し、利用者の明示確認ダイアログ（既定キャンセル）のうえで「残骸実行情報を整理」「応答しないバックエンドを停止」ボタンから復旧できるようにする。
   - **文字化け修正**: `src/live_recorder_windows/cli.py` の `main()` 入口で `sys.stdout` / `sys.stderr` の両方に `reconfigure(encoding="utf-8", errors="replace")` を適用し、あわせて `windows/client/src/main.cpp` の `runCli()` でも `QProcessEnvironment` に `PYTHONUTF8=1` および `PYTHONIOENCODING=utf-8` を設定して、トレイと CLI 間の標準出力／標準エラーを常に UTF-8 に統一する（`QString::fromUtf8(err)` の文字化けを全ダイアログ・ログで根本解消）。
   - 修正後、`windows/client/build.ps1` で `LiveRecorder.exe` を再ビルドする。

**Alternatives**:
- `live-recorder start`（手動起動）でも `run_lock` 解放済みかつ所有一致の残骸 `endpoint.json` を自動削除して起動続行する案。
  - **トレードオフ**: クラッシュ後の手動「起動」だけでワンクリック復旧できる利便性がある一方、`docs/windows-spec.md` の「安全停止未確認時は通常起動を拒否し限定復旧へ」の契約と緊張関係が生じる。残骸整理は `recovery` の明示確認（またはトレイの復旧ダイアログ）に寄せつつ、起動直後の `unknown` 誤判定と `finally:` 漏れを塞ぐ方が仕様整合性が高い。

**Files likely to change**:
- `src/live_recorder_windows/server.py`
- `src/live_recorder_windows/runtime.py`
- `src/live_recorder_windows/recovery.py`
- `src/live_recorder_windows/cli.py`
- `src/live_recorder_windows/logs.py`
- `windows/client/src/main.cpp`（および再ビルド後の `windows/client/build/run/LiveRecorder.exe`）
- `tests/test_lifecycle.py`（および関連する復旧テスト）

**Tests to add or update**:
- `server.start()` 実行中に例外が発生した場合でも、`finally` により `endpoint.json` / `stop.json` が確実に削除され、次回 `start` が成功する回帰テスト。
- `run_lock` 解放後に所有一致の残骸 `endpoint.json` / `stop.json` が残っている状態で、`recovery inspect` が復旧可能状態を報告し、明示確認付き復旧コマンドで `stopped` へ回復できるテスト。
- `run_lock` 保持中かつ HTTP health が応答しない所有プロセスに対し、`stop` が `stop.json` を書き込んで停止を試み、失敗時でも `recovery inspect` と明示確認付き回収で復旧できるテスト（他プロセス・所有不一致時は拒否することも検証）。
- トレイの起動ポーリングで `status --json` が一時的に `unknown` を返しても、子プロセス生存中かつ期限内であれば即失敗せず `running` 到達を待機できることのテスト。
- 日本語エラーを送出する CLI サブコマンド（例：`stop` 失敗）をサブプロセス実行した際、標準エラー出力が UTF-8 バイト列としてデコード可能であり文字化けしないことの回帰テスト。

## Risks & Considerations

- **所有・安全停止契約の維持**: `docs/tray-spec.md` §15.4.2 および `docs/windows-spec.md` §15.2.1 により、所有不明プロセスや生存中の HTTP 不通プロセスに対する**無断の自動 kill / 自動再起動**は禁止されている。強制終了や残骸削除は必ず (1) 所有（`project_root` / `instance_id` / `pid`＋プロセス実体一致）の検証、(2) 利用者の明示確認、を条件とすること。
- **既存稼働中ハングプロセスの扱い**: 現在の実機には PID 49644（親 68220 / 25908）が `runtime.lock` を握ったまま残存しているため、修正適用・検証時には対象プロセスの安全な終了と残骸確認が必要（他アプリ `LiveRecorderTray.exe` 等には一切触れないこと）。
- **C++ クライアントの再ビルド**: `windows/client/src/main.cpp` の修正は `windows/client/build.ps1` で再ビルドしないと `LiveRecorder.exe` に反映されない。
- **PID 49644 の CPU 100% / ポート 8082 消失の一次原因**: 復旧経路のデッドロックを解消しても、バックエンド自体が再度 HTTP 無応答＋CPU 100% になる事象が再発する可能性があるため、`uvicorn` ログ・例外ログを `app.log` に残す改善を同時に組み込み、再発時に即座に特定できるようにすることが重要。

## Open Questions

- [NEEDS CLARIFICATION: 現在の実機で PID 49644 がポート 8082 をリッスンせず CPU 100% 消費状態に陥った直接原因（デバッガ／トレース採取またはログ強化後の再発確認が必要）]
- [NEEDS CLARIFICATION: `run_lock` が解放済みで所有一致の `endpoint.json` が残っている場合、限定復旧ダイアログでの明示確認に統一するか、手動「起動」時にも確認ダイアログ付きで自動クリーンアップを許可するか]
