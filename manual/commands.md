# LiveRecorder 内部 CLI リファレンス

通常利用は `LiveRecorder.exe` と Web 管理画面から行います。以下の CLI（`.venv\Scripts\live-recorder.exe` / `uv run --locked live-recorder`）は Qt トレイ連携および開発・保守・診断用です。DBのバックアップは1日1回自動で作り、システム画面から今すぐ作ることもできます。`backup` は受け付けますが実行せず終了コード 1 を返します。`recovery restore --confirm` はトレイが、管理画面で要求された復元をバックエンド停止後に実行するためのものです。`recovery rollback` は未完了の復元マーカーが残っているときの差戻しです。

全コマンドで共通オプション `--project-root <絶対パス>` をサブコマンドの前に受け付けます（既定はリポジトリルート）。例: `uv run --locked live-recorder --project-root <絶対パス> status`。

## コマンド一覧

| コマンド                                                                                    | 用途・契約                                                                                                                                                                                                                                                                                                                 |
| ------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `uv run --locked live-recorder start [--auto-restart]`                                      | 所有・排他・全 108 キー検証を行いバックエンドを起動（前面実行）。死んだプロセスの `session_stop` と意図のない実行情報は外してから起動する。`endpoint.json` または `stop.json` が残る `manual_stop` / `recovery_stop` では起動しない。停止完了後に残る停止意図だけでは明示の `start` は起動し、`--auto-restart` は起動しない。保守の再起動要求（`kind: restart`）は明示の `start` が受け取って消してから起動する。`--auto-restart` は保守要求が残るあいだ起動しない |
| `uv run --locked live-recorder status [--json]`                                             | 対象の状態（`running` / `stopped` / `starting` / `stopping` / `unknown` / `conflict`）、`restart_allowed`、`maintenance_pending` 等を返す（`unknown` / `conflict` は終了コード 1）。設定ファイルも所有者ファイルも無い未初期化は `stopped` |
| `uv run --locked live-recorder stop`                                                        | 稼働中の所有確認済みインスタンスへ安全停止を要求し収束を待機                                                                                                                                                                                                                                                               |
| `uv run --locked live-recorder restart`                                                     | 安全停止とロック解放を確認後に同一対象を前面起動（停止未確認は終了コード 1）                                                                                                                                                                                                                                               |
| `uv run --locked live-recorder url`                                                         | 稼働中の管理画面 URL（`http://127.0.0.1:<port>`）を出力                                                                                                                                                                                                                                                                    |
| `uv run --locked live-recorder diagnose --json`                                             | 読取専用診断 JSON を stdout へ出力（DB 作成・移行・設定初期化・外部通信を行わない）                                                                                                                                                                                                                                        |
| `uv run --locked live-recorder backup <DEST>`                                               | 受け付けて終了コード 1 を返す。DBのバックアップは自動とシステム画面の「今すぐバックアップ」で作る                                                                                                                                                                                                                            |
| `uv run --locked live-recorder config validate`                                             | 運用 `config.toml` の全 108 キー構文・型・範囲・組合せを検証                                                                                                                                                                                                                                                               |
| `uv run --locked live-recorder config list`                                                 | 非秘密の全 108 キーを JSON で一覧出力                                                                                                                                                                                                                                                                                      |
| `uv run --locked live-recorder config get <key>`                                            | 指定キーの保存値を JSON で出力                                                                                                                                                                                                                                                                                             |
| `uv run --locked live-recorder config set <key> <value> [--confirm]`                        | 停止中のみ検証・原子保存（稼働中は拒否）。自動削除範囲拡大時は `--confirm` 必須                                                                                                                                                                                                                                            |
| `uv run --locked live-recorder config show --effective [--json]`                            | Qt 用の非秘密保存値・実効値・再起動待ち・状態 JSON を出力（`--json` 省略時は `state` のみ出力）                                                                                                                                                                                                                                         |
| `uv run --locked live-recorder recovery inspect [--json]`                                   | 通常設定ロード不能時の限定読取検査（`--json` 省略時は `state` のみ出力）                                                                                                                                                                                                                                                                     |
| `uv run --locked live-recorder recovery clear-stale --confirm [--expect-instance ID]`       | ロック解放・所有・起動世代を確認して残存実行情報を整理                                                                                                                                                                                                                                                                     |
| `uv run --locked live-recorder recovery release-dead-runtime --confirm`                     | ロックが空いていてプロセスが死んでいる `session_stop` と意図のない実行情報だけを外す。`manual_stop` / `recovery_stop` は残す。トレイのサインイン後起動が設定読取の前に呼ぶ                                                                                                                                                 |
| `uv run --locked live-recorder recovery stop-unresponsive --confirm [--expect-instance ID]` | 所有確認済みの無応答対象に停止を要求し、必要時のみ同じプロセスの終了を確認                                                                                                                                                                                                                                                 |
| `uv run --locked live-recorder recovery repair --source {last-good\|defaults} --confirm`    | 停止・排他確認後に破損設定を安全修復                                                                                                                                                                                                                                                                                       |
| `uv run --locked live-recorder recovery restore --confirm`                                  | 管理画面で要求された復元を停止中に実行する（通常はトレイが呼ぶ）。結果をJSONで出し、復元できたときだけ終了コード 0。要求が無い・稼働中は 1                                                                                                                                                                                                                  |
| `uv run --locked live-recorder recovery rollback --confirm`                                 | 未完了復元マーカー（`restore-pending.json` / 旧 `restore.json`）残存時に退避 DB へ差戻し                                                                                                                                                                                                                                   |

## `diagnose --json` の終了コード（固定契約）

- `0`: `ok`（正常）
- `1`: `partial`（一部警告または未初期化／媒体保護未確認）
- `2`: `unavailable`（設定破損・DB 読取不能・状態不明）
- `3`: `target_mismatch`（所有不一致・他対象リスナー競合）

## 保護付きローカル API の利用例（`curl.exe` / Python）

通常起動中は `http://127.0.0.1:<port>/docs`（ローカル Swagger UI）と `/openapi.json` を参照できます。読取系 GET はループバックからそのまま取得できます。変更系（POST / PUT / PATCH / DELETE）は同一オリジンの `Origin` ヘッダーと、HTML 画面（例：`GET /`）の `<meta name="csrf-token" content="...">` から得た `X-CSRF-Token` ヘッダーが必要です。

```powershell
# 読取系 GET の例
curl.exe -sS http://127.0.0.1:8082/api/v1/health

# 変更系 POST の例（`/` から CSRF トークンを取得して送る）
$html = curl.exe -sS http://127.0.0.1:8082/
$csrf = ([regex]::Match($html, 'name="csrf-token"\s+content="([^"]+)"')).Groups[1].Value
curl.exe -sS -X POST http://127.0.0.1:8082/api/v1/storage/reconcile `
  -H "Origin: http://127.0.0.1:8082" `
  -H "X-CSRF-Token: $csrf"
```

```python
import re, urllib.request

base = "http://127.0.0.1:8082"
html = urllib.request.urlopen(f"{base}/").read().decode("utf-8")
csrf = re.search(r'name="csrf-token"\s+content="([^"]+)"', html).group(1)
req = urllib.request.Request(
    f"{base}/api/v1/storage/reconcile",
    method="POST",
    headers={"Origin": base, "X-CSRF-Token": csrf},
)
print(urllib.request.urlopen(req).read().decode("utf-8"))
```
