# LiveRecorder 開発・ビルド・検証ガイド

## 1. 開発環境セットアップ（Windows 11 x64）

- Python 3.12.16（`.python-version`）、`uv`、`uv.lock`（音声・CUDA 依存含む）
- FFmpeg / ffprobe（HTTPS プロトコル対応、PATH または `config.toml` の `paths.ffmpeg_bin`）
- MSVC x64（Visual Studio Build Tools）、Qt 6（Core / Gui / Widgets / Network）、CMake 3.24+、Ninja

```powershell
uv sync --locked
uv lock --check --offline
```

## 2. 共通アイコン資産の再生成・検証

共通パレット（`assets/icons/palette.json`）から Web SVG（9 種）・高 DPI PNG（12 サイズ×8 種＝96 枚）・マルチサイズ ICO（11 サイズ×7 種）を標準ライブラリのみで生成・検証します。

```powershell
uv run --locked python scripts/generate_icons.py
uv run --locked python scripts/generate_icons.py --check-only
```

## 3. Qt 6 トレイクライアントのビルドと自己疎通

```powershell
.\windows\client\build.ps1
# 既定出力先: windows\client\build\run\LiveRecorder.exe（windeployqt 配置済み）

# 非破壊の自己疎通（6状態ICO読込・CLI status 応答確認・tray.log 非書込）
.\windows\client\build\run\LiveRecorder.exe --project-root (Get-Location).Path --self-test
# 通常実行時は <state_dir>\logs\tray.log（1 MiB ローテーション）へ出力し、--cli <path> またはビルド元 .venv の live-recorder.exe を使用
```

## 4. ローカル自動テスト・静的検査・WCAG 検査

通常 `pytest` は `pyproject.toml` により `live` / `hardware` マーカーを既定除外し、外部通信・通常データへのアクセスを拒否します。秘密の参照名は配布 `config.toml` の `[credentials]`、実値の保存は [設定の固定契約](../docs/settings-spec.md#r-11-8-3) に従います。

```powershell
uv run --locked pytest -n auto -m "not serial and not live and not hardware"
uv run --locked pytest -n 0 -m "serial and not live and not hardware"
uv run --locked ruff check src tests
uv lock --check --offline
```

- 分離不能資源を使う試験には `@pytest.mark.serial` を付与しています。
- 実ブラウザ（Microsoft Edge / Chrome）＋ `tests/assets/axe-core/axe.min.js`（4.14.1, MPL-2.0）で全 8 画面＋下位ビューの WCAG 2.2 AA・狭幅（1440〜320px）・操作回帰を検証します。

行と分岐のカバレッジは、必要なときだけ測ります。上の回帰コマンドには含めず、合格しきい値もありません。対象は `live_recorder_windows` です。未実行の行を端末に出し、行単位の HTML を `htmlcov/index.html` に書きます。試験が起動した Python 子プロセスも同じ計測に含めます。`live` / `hardware` は既定どおり除外します。次のコマンドは serial 試験も直列で含むため、稼働中の製品が同じポートやデータを使うあいだは実行しません。

```powershell
uv run --locked pytest --cov --cov-report=term-missing --cov-report=html
```

全体回帰と同じく serial を分けて測るときは、2本目で結果を足します。HTML は 2本目の完了後が全体です。

```powershell
uv run --locked pytest -n auto -m "not serial and not live and not hardware" --cov --cov-report=term-missing
uv run --locked pytest -n 0 -m "serial and not live and not hardware" --cov --cov-append --cov-report=term-missing --cov-report=html
```

`.coverage` と `htmlcov/` は生成物です。Git には含めません。

## 5. 実配信・実音声・GPU・モデル取得・実サインイン試験

開発時の実接続・実素材・OS 実登録試験は `docs/verification.md` の条件付き事前試験許可に従い、専用試験ルート（`scripts/prepare_dedicated.py`）で通常データ・秘密・外部予算を分離したうえで実施します。秘密（`.env`）・実 DB・実媒体・生ログ・`windows/client/build/`・`.local-checks/` は Git へ含めません。
