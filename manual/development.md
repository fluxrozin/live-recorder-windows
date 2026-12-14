# LiveRecorder 開発・ビルド・検証ガイド

## 1. 開発環境セットアップ（Windows 11 x64）

- Python 3.12.16（`.python-version`）、`uv`、`uv.lock`（音声・CUDA 依存含む）
- FFmpeg / ffprobe（HTTPS プロトコル対応、解決順は `config.toml` の `paths.ffmpeg_bin` → 同梱 `bin/` → PATH）
- MSVC x64（Visual Studio Build Tools）、Qt 6（Core / Gui / Widgets / Network / Test）、CMake 3.24+、Ninja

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

実行するコマンドは [開発コマンドリファレンス](dev-commands.md) にまとめています。通常の pytest は `live` / `hardware` を除外し、外部通信・通常データへのアクセスを拒否します。分離できない資源を使う試験は `@pytest.mark.serial` です。カバレッジを計測するときは、各ソースファイルの行と分岐が 80% 以上であることを必須とします。秘密の参照名は配布 `config.toml` の `[credentials]`、実値の保存は [設定の固定契約](../docs/settings-spec.md#r-11-8-3) に従います。

実ブラウザ（Microsoft Edge / Chrome）と `tests/assets/axe-core/axe.min.js`（4.14.1, MPL-2.0）で、主要6画面と下位ビューの WCAG 2.2（参考）、幅（1440〜1024px、1024px未満は簡易リフロー）、操作回帰を検証します。

## 5. 実配信・実音声・GPU・モデル取得・実サインイン試験

開発時の実接続・実素材・OS 実登録試験は `docs/verification.md` の条件付き事前試験許可に従い、専用試験ルート（`scripts/prepare_dedicated.py`）で通常データ・秘密・外部予算を分離したうえで実施します。秘密（`.env`）・実 DB・実媒体・生ログ・`windows/client/build/`・`.local-checks/`・`local-artifacts/` は Git へ含めません。音声字幕・拡張ASSの評価ツール（`scripts/speech_eval.py` など）の使い方は [開発コマンドリファレンス](dev-commands.md#speech-eval-tools) です。

## 6. 正本

製品の要件と安全条件は [仕様索引](../docs/spec-index.md) から辿ります。実装を担当するときは [AGENTS.md](../AGENTS.md) と [プロンプトガイド](../prompts/README.md) に従います。日常の操作は [通常運用マニュアル](README.md) です。
