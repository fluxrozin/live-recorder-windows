# LiveRecorder 開発コマンドリファレンス

リポジトリルートの PowerShell で実行します。Python は `.python-version` の 3.12.16、依存の解決結果は `uv.lock` です。同期は `uv sync --locked`、実行は `uv run --locked` です。ロックがまだ無い初回だけ `uv sync --python 3.12.16` で生成し、以後は既存ロックを無断で再生成しません。

製品の `live-recorder` サブコマンドは [内部 CLI リファレンス](commands.md) です。FFmpeg、MSVC、Qt の導入は [開発・ビルド・検証ガイド](development.md) です。

通常の pytest は外部通信、通常データ、通常秘密、実 GPU、モデルの自動取得を拒否します。`live` と `hardware` は許可ではありません。実配信、実音声、GPU 推論、モデル取得、実サインインは [検証・許可](../docs/verification.md#r-17) に従います。

## 環境

| コマンド                                                        | 用途                                                               |
| --------------------------------------------------------------- | ------------------------------------------------------------------ |
| `uv python install 3.12.16`                                     | `.python-version` の固定版を導入する                               |
| `uv sync --locked`                                              | ロックどおりに実行依存と開発依存を同期する                         |
| `uv lock --check --offline`                                     | `pyproject.toml` と `uv.lock` の一致を、ネットワークなしで確認する |
| `uv run --locked python --version`                              | 実際に動く Python の版を確認する                                   |
| `uv run --locked python -c "import sys; print(sys.executable)"` | 仮想環境の実行ファイルを確認する                                   |

`requires-python` の `>=3.12,<3.13` は互換範囲です。実行版の指定は 3.12.16 のままにします。

## pytest

`pyproject.toml` の `addopts` は `-q --strict-markers -m 'not live and not hardware'` です。引数なしの `uv run --locked pytest` は、`live` と `hardware` を除外し、`serial` は含み、出力は短く、未登録マーカーはエラーにします。

コマンドラインの `-m` は、この `addopts` の `-m` を置き換えます。採用中の pytest では、`-m` は最後の指定が有効です。絞り込みでは `not live and not hardware` を式に残します。

| マーカー   | 意味                                                                                |
| ---------- | ----------------------------------------------------------------------------------- |
| `serial`   | 固定ポートなど、分離できない資源を使う。`-n 0` で直列に実行する。実接続の許可とは別 |
| `live`     | 明示許可が必要な外部の配信接続。通常回帰から除外する                                |
| `hardware` | 通常のローカル回帰と分ける実機、GPU、OS 統合。通常回帰から除外する                  |

カバレッジを計測するときは、`live_recorder_windows` の各ソースファイルが行と分岐で 80% 以上であることを必須とします。`skip` は合格にしません。少数の関連試験は xdist のワーカーを起動せず直列で実行します。`-n auto` のワーカー数は、論理コア数と 12 の小さい方です。変えるときは `-n N` または環境変数 `PYTEST_XDIST_AUTO_NUM_WORKERS` で指定します。

`serial` は専用プロセスが固定ポートを所有します。稼働中の製品が同じポートやデータを使っているあいだは、`serial` を含む実行を走らせません。

<a id="coverage"></a>

### 全テストと全カバレッジ

ローカル試験の一式と、その全体のカバレッジは、次の順で測ります。`live` と `hardware` は含めません。非 `serial` は並列、`serial` は直列です。

実行前:

1. リポジトリルートで実行する。
2. トレイの「停止して終了」で製品を止める。`serial` が固定ポートを使う。
3. 次が無い試験は `skip` になる。Chrome、Edge、または Playwright の Chromium。PATH 上の ffmpeg。構築済みの `windows\client\build\run\LiveRecorder.exe`。
4. 手順は必ず先頭から実行する。1本目が `.coverage` を作り直し、成功したときだけ 2本目がそこへ足す。2本目だけを繰り返すと、前回の計測に結果が足される。

1本目の終了コードが 0 のときだけ 2本目を実行します。1本目の端末に出るカバレッジは `serial` を含みません。全体の行・分岐・未実行行は、2本目の端末表示と `htmlcov/index.html` です。`.coverage` と `htmlcov/` は生成物で、Git には含めません。対象は `live_recorder_windows` で、行と分岐、試験が起動した Python 子プロセスを含みます。

```powershell
uv run --locked pytest -n auto -m "not serial and not live and not hardware" --cov --cov-report=term-missing
if ($LASTEXITCODE -eq 0) {
  uv run --locked pytest -n 0 -m "serial and not live and not hardware" --cov --cov-append --cov-report=term-missing --cov-report=html
  if ($LASTEXITCODE -eq 0 -or $LASTEXITCODE -eq 5) {
    uv run --locked python -c "from tests.coverage_floor import assert_module_floor; assert_module_floor()"
  }
}
```

最後のコマンドは、`src/live_recorder_windows/` 以下の各 Python ファイル（Alembic マイグレーションを含む）が、行と分岐を合わせたカバレッジで 80% 以上のときだけ終了コード 0 です。2本目が収集 0 件で終了コード 5 のときは、`serial` が無い状態です。そのときの全体は 1本目です。HTML も要るときは、1本目に `--cov-report=html` を足して先頭からやり直します。

終了コードが 0 でも、`skip` がある試験は未実施です。

### 変更した範囲

```powershell
uv run --locked pytest tests/test_web.py
uv run --locked pytest tests/test_web.py::test_name
uv run --locked pytest -k "keyword" -n 0
```

`::` の右側は、収集結果に出るテスト関数名です。`-k` は名前の部分一致で、大文字小文字を区別しません。

### カバレッジなしの全体回帰

同じ試験を、計測なしで確認するときです。製品は止めたままにします。

```powershell
uv run --locked pytest -n auto -m "not serial and not live and not hardware"
if ($LASTEXITCODE -eq 0) {
  uv run --locked pytest -n 0 -m "serial and not live and not hardware"
}
```

最初の失敗で止めるときは、各 pytest に `-x` を足します。トレースを最後まで出すときは `--tb=long` を足します。

### 収集だけ

実行せず、選択件数を確認します。0 件は収集結果で確認し、想定外なら失敗として扱います。

```powershell
uv run --locked pytest --collect-only -m "not serial and not live and not hardware"
uv run --locked pytest --collect-only -m "serial and not live and not hardware"
```

### ブラウザ

ブラウザを使う試験は、インストール済みの Chrome、Microsoft Edge、Playwright の Chromium の順に起動を試みます。どれも無い試験は `skip` です。axe-core は `tests/assets/axe-core/axe.min.js`（4.14.1、MPL-2.0）をローカルから使います。Chromium を入れるときだけ、次を実行します。

```powershell
uv run --locked playwright install chromium
```

### よく使う追加オプション

| 追加                              | 効果                                                                               |
| --------------------------------- | ---------------------------------------------------------------------------------- |
| `-n auto`                         | 独立した試験を pytest-xdist で並列実行する                                         |
| `-n 0`                            | ワーカーを起動せず、今のプロセスで直列実行する                                     |
| `-m "EXPR"`                       | マーカー式。`addopts` の `-m` を置き換えるので、`not live and not hardware` を残す |
| `-k "EXPR"`                       | テスト名の部分一致                                                                 |
| `--collect-only`                  | 収集だけ行い、試験本体は実行しない                                                 |
| `-x`                              | 最初の失敗で止める                                                                 |
| `--lf`                            | 直前の失敗だけを再実行する                                                         |
| `--tb=long`                       | 失敗のトレースを最後まで出す                                                       |
| `--cov --cov-report=term-missing` | 端末に未実行行を出す（各ファイル 80% 下限の判定は `tests.coverage_floor.assert_module_floor()` で実行） |

### UI のシナリオ確認

架空データで全画面を開く開発専用サーバーです。運用データ・録画先・秘密に触れず、外部へ接続しません。監視・録画・字幕生成は動きません。ルートは未作成の場所を指定します（既存なら中身を再利用）。

```powershell
uv run --locked python scripts/ui_fixture.py <未作成の専用ルート> --scenario stress --port 8093
```

`--scenario` は `empty`（初回起動）、`stress`（大量・長文・連続失敗・壁時計との差）、`error`（保存先が使えない・失敗と保留の混在）です。同じデータで全画面の描画とインラインのスクリプト・スタイルが無いことを `tests/test_ui_scenarios.py` が確かめます。axe-core（参考扱い）はサーバー起動後に `uv run --locked python ui/compare-redesign/tools/axe_report.py http://127.0.0.1:8093 --scenario stress` で確認します。起動したシナリオと同じ名前を渡し、目視・操作も同じサーバーに対して行います。

## 静的検査

ruff の対象は Python 3.12、行長 120、選択ルールは E / F / I / UP です。E501 は無視します。`alembic/versions` は検査から除外します。

```powershell
uv run --locked ruff check src tests
uv run --locked ruff check .
```

1 本目は製品コードと試験です。2 本目は統合時に使い、`scripts` など `src` と `tests` 以外の Python も含みます。

## アイコンと Qt

導入条件と出力先の説明は [開発・ビルド・検証ガイド](development.md) にあります。

```powershell
uv run --locked python scripts/generate_icons.py
uv run --locked python scripts/generate_icons.py --check-only
.\windows\client\build.ps1
.\windows\client\build\run\LiveRecorder.exe --project-root (Get-Location).Path --self-test
```

トレイの判定ロジック（health 応答の解釈、自動起動の登録状態、有限再起動）の単体試験は、製品の exe を作り直さずに次で実行します（Qt6::Test、CTest）。

```powershell
.\windows\client\build.ps1 -Test
```

Qt は `-QtPrefix`、環境変数 `QT_PREFIX`、PATH 上の `qtpaths6`／`qtpaths`、`C:\Qt` と `%LOCALAPPDATA%\Qt` の `msvc2022_64` の順に探します。MSVC x64 キット以外は使いません。

`--check-only` は生成物を書き換えず、全 SVG・PNG（12 サイズ）・ICO（11 サイズ）の存在と画像寸法／ICO 内包サイズを検証します。`--self-test` は 6 状態の ICO 読込と CLI の status 応答を確認し、`tray.log` へは書きません。

## 許可が必要な確認

ローカルの pytest には含めません。専用ルートと許可の条件は [検証・許可](../docs/verification.md#r-17) と [開発・ビルド・検証ガイド](development.md) の実接続の節に従います。通常のデータベース、録画先、秘密には触れません。

```powershell
uv run --locked python scripts/prepare_dedicated.py <専用ルートの絶対パス> --port <未使用ポート>
uv run --locked python scripts/probe_live.py --project-root <専用ルートの絶対パス> --account <account> --expires <タイムゾーン付きISO8601> --duration <秒> --api-requests <回数> --confirmed-shared-budget
```

`prepare_dedicated.py` は、未作成の指定ルートへ専用の設定、データ先、状態先、録画先を作ります。`probe_live.py` は、許可済みのツイキャス 1 件を確認するスクリプトです。`--expires` にはタイムゾーンが必要です。`--confirmed-shared-budget` を付けた実行だけが、共有の外部予算を使う確認として進みます。

<a id="speech-eval-tools"></a>

## 音声字幕・拡張ASSの評価ツール

製品経路の外で、音声SRT・標準ASS・拡張ASSの改善を同じ素材と指標で比べる開発用の道具です。製品のコードと画面は変えません。録画の音声、DB の確定発話、文字起こしの本文を扱うため、実音声・GPU 推論・モデル取得は [検証・許可](../docs/verification.md#r-17) の許可の範囲でだけ実行します。DB は読み取り専用で開き、録画横の公開物は読むだけです。モデルは取得済みのローカルディレクトリを指定し、取得はしません。

出力の既定は Git 除外の `local-artifacts/speech-eval/`（認識モデルの比較は `local-artifacts/asr-bench/`）です。本文を含む中間物やページはここだけに置き、`score` などの集計結果には本文を含めません。評価の方法と結果の記録は [拡張ASS設計の抽出評価](../docs/extended-ass-design.md#speech-sample-eval) にあります。

### 抽出評価（`speech_eval.py`）

全文には正解を付けず、時刻で固定した評価窓だけに人手ラベルを付けて比べます。

```powershell
uv run --locked python scripts/speech_eval.py kit <短い名前> <区間ID> --quota <窓数> [--split dev|final]
uv run --locked python scripts/speech_eval.py expand <短い名前> --quota <増やした後の窓数>
uv run --locked python scripts/speech_eval.py refresh <短い名前>
uv run --locked python scripts/speech_eval.py labelpage
uv run --locked python scripts/speech_eval.py score --labels <ラベルJSON> --b <方式Bの出力フォルダ> [--split dev|final|all] [--gate]
```

| サブコマンド | 用途 |
| --- | --- |
| `kit` | 録画1本から約10分の切り出し音声と評価窓（Silero VAD の無音で区切り、層別に抽出）を作り、時刻を固定する。FFmpeg と CPU だけを使う。`final` の窓は閾値の調整に使わない |
| `expand` | 固定済みの窓とラベルを残して、評価窓を増やす |
| `refresh` | 作り直した字幕を比較の基準（`baseline/`）へ控え直す。窓と重みは変えない |
| `labelpage` | 試聴とラベル入力を行う単一のローカル HTML（既定 `<kit>/labelpage.html`）を作る |
| `score` | 方式 A（既定 `<kit>/baseline`）と B を同じ評価窓で採点し、重み付き推定と95%区間、ラベル不要の自動指標を出す。`--gate` は主要指標の悪化で終了コード 1 |
| `run` | 16kHz モノラル WAV を製品と同じ推論子で認識し、音声SRTと処理内訳（起動・モデル読込・推論の時間）を書く。既存ファイルは上書きしない |
| `compare` | 正解SRTと候補SRTを比べ、窓CER・cue数・開始／終了の誤差（中央値・95パーセンタイル）・正解に無い発話を出す。読むだけ |

`run` と `compare` で認識条件を比べる例です（実音声・GPU 推論の許可が必要）。

```powershell
uv run --locked python scripts/speech_eval.py run <16kHzモノラルWAV> <モデルディレクトリ> <出力先> --label t0 --temperature 0.0
uv run --locked python scripts/speech_eval.py run <16kHzモノラルWAV> <モデルディレクトリ> <出力先> --label tlist --temperature 0.0,0.2,0.4,0.6
uv run --locked python scripts/speech_eval.py compare <正解SRT> <出力先>\t0_speech.srt <出力先>\tlist_speech.srt
```

運用中の処理内訳は、ログの「音声認識 内訳」でも確かめられます。

### 拡張ASSの検査と話者帰属（`extended_ass_eval.py`・`speech_eval_speakers.py`）

```powershell
uv run --locked python scripts/extended_ass_eval.py check <拡張ASS> --segment <区間ID>
uv run --locked python scripts/extended_ass_eval.py stats <拡張ASS>
uv run --locked python scripts/extended_ass_eval.py score --windows local-artifacts/speech-eval --labels <ラベルJSON> [--b <方式Bのフォルダ>]
uv run --locked python scripts/speech_eval_speakers.py prepare --kit <評価キット>
uv run --locked python scripts/speech_eval_speakers.py compare --kit <評価キット> [--variants <案> ...]
```

`extended_ass_eval.py` はファイル・DB・録画を変えず、推論も外部通信もしません。`check` は標準の音声cueとコメントが消えていないこと、二重に数えていないこと、入力と文字起こしの世代を確かめます。`stats` は話者帰属・不確実性の印・重複発話の件数と時間を集計します。`template` は人手の正解付け用 CSV、`score` は誤帰属率・回収率・誤追加率、`compact` は LLM 比較用の簡潔な形式を出します。

`speech_eval_speakers.py` は再認識をせず CPU だけで、拡張ASSの話者帰属を比べます。`prepare` は録画（読み取りだけ）から 16kHz WAV、発話確率、埋め込みをキャッシュします。`sources` は誤帰属と本人を `UNK` にした時間の出所を分類し、`sweep` は対象話者のしきい値とマージンを掃引し、`compare` は基準と案を同じ作り方で出力して評価窓で採点します。帰属は製品の処理をそのまま呼びます。新しい録画では `--kit` に別のフォルダを指定します。

### 個別の試作・調査

過去の判断に使った試作です。結果は [拡張ASS設計](../docs/extended-ass-design.md) に記録しています。製品の `.venv` で動かないものは、各ファイル冒頭の説明にある別の仮想環境を使います。

| スクリプト | 用途 |
| --- | --- |
| `asr_bench.py`・`asr_bench_pipeline.py`・`asr_bench_listen.py`・`asr_bench_ensemble.py` | 認識モデル単体の比較、録画の流れ全体での比較、方式名を伏せた聞き比べページ、組み合わせの試算 |
| `speech_eval_align.py` | 本文固定の語時刻合わせ（強制整列）の区切りと語を書き出す（`speech_eval.py run --align fixed-text` から使う） |
| `speech_eval_aligners.py`・`speech_eval_realign.py`・`speech_eval_onnx_align.py` | 時刻合わせ（E1）の整列方式の比較、Cohere での時刻の付け直し、ONNX 化の試作 |
| `speech_eval_causes.py`・`speech_eval_offline.py`・`speech_eval_mbr.py` | 抜けと切り替えの原因のタグ付けページ、保存済み出力での原因の試算、正解を見ずに選ぶ方式の試算 |
| `speech_eval_split.py` | 話者の切り替わりで cue を分ける案の比較 |
| `speech_eval_profile.py` | 配信者プロファイルの録画をまたぐ本人／別人の分離の測定 |

`speech_eval_kit.py`・`speech_eval_score.py`・`speech_eval_labelpage.html` は `speech_eval.py` の `kit`・`score`・`labelpage` の実体で、直接は実行しません。
