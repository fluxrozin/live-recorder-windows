# LiveRecorder 内部 CLI リファレンス

通常利用は `LiveRecorder.exe` と Web 管理画面から行います。以下の CLI（`.venv\Scripts\live-recorder.exe` / `uv run --locked live-recorder`）は Qt トレイ連携および開発・保守・診断用です。

全コマンドで共通オプション `--project-root <絶対パス>` を受け付けます（既定はリポジトリルート）。

## コマンド一覧

| コマンド | 用途・契約 |
| --- | --- |
| `live-recorder start [--auto-restart]` | 所有・排他・全 99 キー検証を行いバックエンドを起動（前面実行）。`--auto-restart` は正常停止意図・保守/復元マーカーがない場合のみ陳腐化 endpoint を清掃して再起動 |
| `live-recorder status [--json]` | 対象の状態（`running` / `stopped` / `uninitialized` / `unknown` / `conflict`）、`restart_allowed`、`maintenance_pending` 等を返す |
| `live-recorder stop` | 稼働中の所有確認済みインスタンスへ安全停止を要求し収束を待機 |
| `live-recorder restart` | 安全停止とロック解放を確認後に同一対象を前面起動（停止未確認は終了コード 1） |
| `live-recorder url` | 稼働中の管理画面 URL（`http://127.0.0.1:<port>`）を出力 |
| `live-recorder diagnose --json` | 読取専用診断 JSON を stdout へ出力（DB 作成・移行・設定初期化・外部通信を行わない） |
| `live-recorder backup <DEST>` | 対象所有を確認のうえ SQLite Online Backup で一貫スナップショットを非上書き保存 |
| `live-recorder config validate` | 運用 `config.toml` の全 99 キー構文・型・範囲・組合せを検証 |
| `live-recorder config list` | 非秘密の全 99 キーを JSON で一覧出力 |
| `live-recorder config get <key>` | 指定キーの保存値を JSON で出力 |
| `live-recorder config set <key> <value> [--confirm]` | 停止中のみ検証・原子保存（稼働中は拒否）。自動削除範囲拡大時は `--confirm` 必須 |
| `live-recorder config show --effective --json` | Qt 用の非秘密保存値・実効値・再起動待ち・状態 JSON を出力 |
| `live-recorder recovery inspect --json` | 通常設定ロード不能時の限定読取検査 |
| `live-recorder recovery repair --source {last-good\|defaults} --confirm` | 停止・排他確認後に破損設定を安全修復 |
| `live-recorder recovery restore <CANDIDATE> --confirm` | 停止中 DB 復元（予約候補の同一性照合・退避・DB 外マーカー・非復活照合・動画/字幕パス照合・失敗時差戻し） |
| `live-recorder recovery rollback --confirm` | 未完了復元マーカー（`restore-pending.json` / 旧 `restore.json`）残存時に退避 DB へ差戻し |

## `diagnose --json` の終了コード（固定契約）

- `0`: `ok`（正常）
- `1`: `partial`（一部警告または未初期化／媒体保護未確認）
- `2`: `unavailable`（設定破損・DB 読取不能・状態不明）
- `3`: `target_mismatch`（所有不一致・他対象リスナー競合）
