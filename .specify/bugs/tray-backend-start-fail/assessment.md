# Bug Assessment: トレイアプリ初回起動時にバックエンドが起動せず「起動中」から「停止済み」へ戻る

- **Slug**: tray-backend-start-fail
- **Created**: 2026-11-27
- **Source**: pasted text
- **Verdict**: valid
- **Severity**: critical

## Report (verbatim or summarized)

> トレイアプリを起動してもバックエンドが起動しない。起動中になるが停止済みに戻ってしまう。

## Symptom

Windows トレイクライアント（`LiveRecorder.exe`）を起動すると、状態が一時的に「起動中」へ遷移するもののバックエンドが起動せず、約 1.5 秒後に「停止済み」へ戻る。トレイメニューから手動で「起動」を再実行しても同じ結果になる。期待される動作は、初回起動時に `live-recorder start` が運用設定と管理領域を正常に初期化し、バックエンドが稼働中（`running`）へ遷移してトレイが接続・監視状態になることである。

## Reproduction

1. 通常運用対象（`%LOCALAPPDATA%\live-recorder-windows` および `%LOCALAPPDATA%\live-recorder-windows-shared` が未作成の初期状態）で `windows\client\build\run\LiveRecorder.exe` を起動する。
2. `TrayController` の初期化時に `logLine()` が実行され、`live-recorder start` より先に `%LOCALAPPDATA%\live-recorder-windows\state\logs\tray.log` が作成される。
3. 続く `bootstrapConfig()` → `refreshStatus()` で `live-recorder status --json` が `state="stopped"` を返し、トレイが自動起動（`onStart(false)`）を実行して「LiveRecorder — 起動中」表示になる。
4. `QProcess::startDetached()` で起動された `live-recorder --project-root <repo> start` が、`Target.initialize()` 内の既存ディレクトリ検査（`self.config.parent.exists()`）に抵触して `ValueError("所有不明の既存管理領域があります")` で終了コード 1 により即終了する。
5. 1500ms 後に `refreshStatus()` が再実行され、`status --json` が再び `state="stopped"` を返すため、トレイが「LiveRecorder — 停止済み」へ戻る。

※専用対象（`dedicated`）でも、`prepare_dedicated()` は `state/` を作成しないため、初回起動前にトレイが `logLine()` で `<dedicated>/state/logs/tray.log` を先行作成すると `server.py` の `.live-recorder-owner.json` 照合で `FileNotFoundError` となり同様に起動失敗する。

※実機確認（読取専用）でも、現環境が `C:\Users\aoki\AppData\Local\live-recorder-windows` は `exists=True`、`C:\Users\aoki\AppData\Local\live-recorder-windows-shared` は `exists=False`、`.venv/Scripts/live-recorder.exe status --json` は `{"state": "stopped", ...}` を返す状態であることを確認済み。

## Suspected Code Paths

- `windows/client/src/main.cpp:164, 169-189` (`TrayController::TrayController`, `logLine`, `defaultStateDirFor`) — バックエンドの初回初期化・所有マーカー作成より前に `QDir().mkpath(logDir)` で `%LOCALAPPDATA%\live-recorder-windows\state\logs`（および専用対象の `<root>/state/logs`）を先行作成している。
- `src/live_recorder_windows/runtime.py:157-174` (`Target.initialize`) — 初回初期化時に `self.config.parent.exists()` で `ValueError("所有不明の既存管理領域があります")`、`data.exists() or state.exists()` で `ValueError("新規対象に既存データがあります")` を送出するため、トレイが先行作成したディレクトリと正面衝突する。
- `src/live_recorder_windows/server.py:309-317` (`start`) — `data` / `state` ディレクトリが既に存在する場合に `.live-recorder-owner.json` の一致を要求するため、`state/logs/tray.log` だけが存在すると `FileNotFoundError` で起動失敗する。
- `windows/client/src/main.cpp:425-442` (`TrayController::onStart`) — `QProcess::startDetached()` で起動するため、バックエンドの即時終了コードや標準エラーを検知・表示できず、1500ms 固定タイマー後に `refreshStatus()` を 1 回呼ぶだけで終わる。バックエンド起動に 1.5 秒以上かかる場合にも早計に `stopped` へ戻る。
- `windows/client/src/main.cpp:301-367` (`TrayController::refreshStatus`) — `state == "starting"` および `"stopping"` の分岐がなく、起動遷移中を適切に待機・再ポーリングできない。また、初回起動成功後に `configLoaded_ == false` のまま実効設定を再取得（`bootstrapConfig()`）しない（`docs/tray-spec.md` §15.4 要件との乖離）。

## Root Cause Hypothesis

トレイアプリ（`windows/client/src/main.cpp`）がバックエンドの初回初期化（`live-recorder start`）完了前に `logLine()` から `%LOCALAPPDATA%\live-recorder-windows\state\logs` を `mkpath` で作成してしまうことが直接かつ主要な原因である。Python 側の `Target.initialize()`（`runtime.py:163-169`）および `server.start()`（`server.py:309-314`）は、所有マーカーや運用 `config.toml` が未作成の状態で `config.parent` や `state_dir` が既に存在することを「所有不明の既存管理領域／既存データ」と判定して安全拒否するため、初回起動およびその後の手動「起動」がすべて即死する。さらに `onStart()` が `startDetached()` の失敗を観測できず 1500ms 後に 1 回だけ `status --json` を確認する実装のため、失敗理由が一切見えず「起動中」→「停止済み」へ黙って戻る症状として現れる。（確信度: **high** — コード経路と実環境のディレクトリ状態・CLI 出力が完全に一致）

## Proposed Remediation

**Preferred**:
1. **トレイ側での未初期化 `state_dir` 先行作成を廃止（`windows/client/src/main.cpp`）**:
   - `logLine()` は、出力先 `baseState` の所有が確立されている場合（例：`QFileInfo::exists(QDir(baseState).filePath(".live-recorder-owner.json"))` が真、かつ `configLoaded_` が真など）にのみ `state/logs/tray.log` を作成・追記する。
   - 所有確立前のログ行はメモリ上の有限バッファ（例：リングバッファ）に保持し、初回 `start` 完了・`bootstrapConfig()` 成功後に `state/logs/tray.log` へフラッシュする。これにより `Target.initialize()` / `server.start()` の非上書き・所有保護契約を一切緩和せずに衝突を根本解消できる。
2. **起動監視と状態遷移の修正（`windows/client/src/main.cpp`）**:
   - `onStart()` 後の確認を 1 回限りの 1500ms 固定待機ではなく、有限の起動ブートストラップ期限内での段階的ポーリング（例：500ms 間隔で `status --json` を確認し、`"starting"` なら継続待機、`"running"` になったら `configLoaded_` が `false` なら `bootstrapConfig()` を再実行して実効設定を取得）に改める。
   - `refreshStatus()` で `state == "starting"` / `"stopping"` を明示的に処理し、起動失敗（期限超過または即座に `stopped` へ戻った場合）には「起動に失敗しました」等の明確な状態・原因確認導線（`error` 状態＋「復旧・保守...」表示、ログ記録）を示す。
3. **既に本バグで作成された残骸ディレクトリへの対応**:
   - 既に一度トレイを起動して `%LOCALAPPDATA%\live-recorder-windows\state\logs\tray.log` のみが作成されている環境では、修正後でもそのままでは `Target.initialize()` が「所有不明の既存管理領域があります」で拒否する。既存データ保護原則（`AGENTS.md` §5、`docs/windows-spec.md`）を損なわないよう、修正適用時の案内として `%LOCALAPPDATA%\live-recorder-windows` に `state\logs\tray.log` 以外のファイルが無いことを確認した上で削除（または退避）してから起動する手順を提示する（あるいは `Target.initialize()` で他データが無いことを厳格検証した上で扱うかは安全要件と照らして判断する）。

**Alternatives**:
- `Target.initialize()` / `server.start()` 側で「中身が `state/logs/tray.log` のみ」の場合に限り例外的に既存ディレクトリを許容して初期化を続行する案。
  - **トレードオフ**: 既にバグを踏んだ環境でも手動削除なしで回復できる利点がある一方、「未初期化時に未知ディレクトリを上書きしない」という安全不変条件に例外を持ち込むことになるため、検証条件を極めて厳格（シンボリックリンク・再解析ポイント拒否、`state/logs/tray.log` 以外のファイル／ディレクトリが一切無いことの確認）にする必要がある。基本はトレイ側の先行作成廃止を主軸とし、既存環境は手動確認・退避を推奨する方が安全。

**Files likely to change**:
- `windows/client/src/main.cpp`（`logLine()` の所有確認・バッファリング、`onStart()` の起動待機ポーリング、`refreshStatus()` の `starting`/`stopping` 対応と初回起動後の実効設定再取得）
- `windows/client/build/run/LiveRecorder.exe`（`windows/client/build.ps1` による再ビルド）
- `tests/test_lifecycle.py`（またはトレイ統合テスト）

**Tests to add or update**:
- 未初期化の通常対象／専用対象に対して `LiveRecorder.exe` を起動したとき、`live-recorder start` 実行前に `state/` や `config.parent` が作成されず、初回自動起動で `running` に到達し、その後に `state/logs/tray.log` が書かれることの回帰テスト。
- `status --json` が `starting` を返す間はトレイが `stopped` に落ちずに待機し、`running` 到達後に `config show --effective --json` を再取得することの確認テスト。
- `live-recorder start` が失敗（例：ポート競合や所有不明ディレクトリ存在）した際に、黙って `stopped` に戻らず `error` 表示とログ記録が行われることの確認テスト。

## Risks & Considerations

- **既存環境への影響**: すでにトレイを 1 回以上起動済みのユーザー環境には `%LOCALAPPDATA%\live-recorder-windows\state\logs\tray.log` が残存しているため、トレイの修正・再ビルドだけでは初回起動が引き続き `所有不明の既存管理領域があります` で拒否される。修正後に既存ディレクトリの確認・整理が必要。
- **ビルド成果物の更新**: `windows/client/src/main.cpp` の変更は `windows/client/build.ps1` で再ビルドしないと `windows/client/build/run/LiveRecorder.exe` に反映されない。
- **所有・安全契約の維持**: `Target.initialize()` の安全チェックを安易に緩めると、別アプリや過去試行のデータを誤って上書きするリスクがあるため、原則としてトレイ側の先行ディレクトリ作成を止める方針を優先すべき。

## Open Questions

- [NEEDS CLARIFICATION: 既に `%LOCALAPPDATA%\live-recorder-windows\state\logs\tray.log` のみが作成済みの環境について、ユーザーへの手動削除・退避案内にとどめるか、`Target.initialize()` 側で「`state/logs/tray.log` のみ存在」を厳格検証して自動救済するか]
