# LiveRecorder

Windows 11 x64向けの個人用ライブ配信録画・コメントアーカイブ。TikTok LIVE・ツイキャスを自動監視またはURL指定で取得し、Streamlink／FFmpeg、SQLite、3種字幕、日本語Web管理8画面と独立Qt 6トレイで運用する。製品名 `LiveRecorder`、プロジェクト `live-recorder-windows`、CLI `live-recorder`、実行ファイル `LiveRecorder.exe`。

## 利用者・開発者マニュアル

- [通常運用マニュアル](docs/manual/README.md) — Qt 6 トレイ起動・自動起動・Web 管理 8 画面・高度設定・復旧・保守
- [内部 CLI リファレンス](docs/manual/commands.md) — `live-recorder` 全コマンドと `diagnose --json` 終了コード契約
- [開発・ビルド・検証ガイド](docs/manual/development.md) — 環境同期・アイコン生成・Qt ビルド・テスト・実機試験分離

## 開発プロセス・正本参照

1. `AGENTS.md` 全体と [開始時の最小読込](docs/spec-index.md#startup-reading) に従う。[実装プロンプト](prompts/implement.md) §1〜4は適用契約とし、担当・操作・終了時に必要な範囲を確認する。詳細仕様は機能着手時に必要な節だけ読み、[優先参照実装索引](docs/product-spec.md#reference-assets) の関連コード・実機検証記録を実装方式の決定前に確認する。適合する知見・コードを再利用し、取得不能でも独立実装を続ける。
2. Cursor・Codex・Claude Code・Antigravityで [プロンプトガイド](prompts/README.md) の初期実装Goalを編集可能なモードで直接実行するか、必要な範囲だけ任意Planを先行する。初期一気通貫実装では別の全体Plan・仕様生成を要求しない。第9節には [標準7 Goal＋一括2種の専用Plan](prompts/README.md#hybrid-plan-usage) を完備し、Plan承認後は [共通移行](prompts/README.md#plan-to-goal) に従う。担当を分ける場合は [限定Goal](prompts/README.md#scoped-goal) または [4ツール・ハイブリッド実装の完全プロンプト](prompts/README.md#hybrid-four-tools) を使う。ツール・モデルの選択は開発運用設定であり製品契約ではない。プロンプトガイドは [該当節のみ](prompts/README.md#selective-prompt-reading) 参照する。
3. 最小起動→安全な最初の実録画・実コメント→UI選択→採用UIのインスタント録画から履歴まで→残りの全確定機能を接続する。[外部保留時の後続移行](docs/verification.md#milestone-progression) と [M2/M3の十分条件](docs/verification.md#m2-m3-external-sufficiency) に従い独立作業を止めない。実装と検証と利用可否は別に記録する。
4. M7の実装・統合終了後は [独立横断レビュー](prompts/README.md#review-workflow) を新規読取専用セッションで必ず実施する（読取専用Goal直接実行が標準、任意の事前Plan→読取専用Goalも可）（一気通貫・ハイブリッド共通）。レビュー計画の提示ではなくレビュー結果の報告で終了する。必須指摘があれば包括修正Goal（限定指定可）と独立再レビュー（読取専用Goal標準／事前Plan任意）へ、修正不要なら直接最終記録へ進み、[最終完成判定](docs/verification.md#independent-review) を行う。標準7 Goalは維持し、レビュー担当ツール・モデルは自由。

[通常開発操作の包括許可](AGENTS.md#development-operations) を共通規則とする。Plan／読取専用Goal中はネットワークを含む読取調査、実装中は必要なツール・依存・資産の取得／導入／更新・ビルド・操作・品質検証（実ブラウザ・実フォント・支援技術等）を自律実行できる。例示されていない類似操作にも適用する。製品の固定条件・実配信・署名・モデル取得等の個別許可は維持する。ツール側で制限される場合は正規の権限要求を利用し、解除できなければ独立作業を継続する。

[Planの用途と操作](prompts/README.md#plan-purpose) を参照。Planは任意の軽量計画であり、採用後に対応Goalへ移行する（調査・レビューは読取専用Goalへ）。読取専用Goalは読取調査の報告で終了し、編集権限を付与しない。難解な障害は [原因調査Plan](prompts/README.md#diagnosis-plan)／[Goal](prompts/README.md#diagnosis-goal)、新旧仕様更新は [差分分析Plan](prompts/README.md#spec-delta-plan)／[Goal](prompts/README.md#spec-delta-goal)、初期完成後は [REDESIGN Plan](prompts/README.md#redesign-plan)・[変更Plan／Goal](prompts/README.md#maintenance-change)、技術変更検討は [技術評価Plan](prompts/README.md#technology-evaluation-plan)／[Goal](prompts/README.md#technology-evaluation-goal) を必要時使用できる。初期Goalの前置Planは必須化しない。

## 機能着手時の参照

[仕様索引](docs/spec-index.md) を機能別正本への唯一の入口とする。論理参照番号は [安定ID詳細索引](docs/spec-id-index.md) で必要時検索する。参照実装は [A/B索引](docs/product-spec.md#reference-assets) と実装指示§2の対応を使用する。番号・再掲は別の実装義務や試験ではない。[部分読込手順](docs/spec-index.md#section-reading) と [調査再利用](docs/product-spec.md#a-8) に従い、同じ資料の形式的再読込を避ける。

Markdownの明示アンカー（`a`要素）は安定ID維持のため許容する。`.markdownlint.json` はMD033でこの要素だけを許可し、その他のHTML制約は維持する。

## 開発環境の準備（開発者向け）

`.python-version` は3.12.16、`pyproject.toml` の全標準依存（音声含む）を初回から同期する。スターターには `uv.lock` を同梱せず、初回生成後は固定同期を使う。詳細は [Windows実行仕様](docs/windows-spec.md#i-phase-1)。

```powershell
uv python install 3.12.16
if (Test-Path -LiteralPath uv.lock) {
    uv sync --locked
} else {
    uv sync --python 3.12.16
}
uv run --locked python --version
```

実行版、FFmpeg/ffprobeの実効パス・HTTPS、対象ユーザー／専用試験ルートを確認する。QtはMSVC x64・CMake/Ninjaで独立ビルドする（`.\windows\client\build.ps1`）。詳細は [開発・ビルド・検証ガイド](docs/manual/development.md) と [内部 CLI リファレンス](docs/manual/commands.md) を参照。

## 製品利用・設定

構築済み `LiveRecorder.exe` から起動し、Web（既定 `http://127.0.0.1:8082`）で日常利用を完結する。配布初期値のルート `config.toml` は製品から書き込まず、初回だけ運用TOMLを非上書き生成する。主要19キーはGUI、高度設定はバックエンド・トレイ完全停止中の運用TOML直接編集。秘密は書込専用GUIで管理する。詳細は [設定仕様](docs/settings-spec.md#r-block-1396)。配信用3参照名は詳細設定、HFトークンは音声字幕のモデル管理だけに配置する。実運用データ・秘密を試験やGitに混入させない。

計画的な実装担当のツール／モデル交代はローカルcommitと再開プロンプトを必須とする（通常チェックポイントは任意）。ハイブリッド方式は [M4/M5・M6/M7の分割Goal（標準7 Goal）](prompts/README.md#split-goals) を使用し、一括Goalも選択可。各Plan・Goalのツール・モデルは利用者が独立に選択し、全4ツール使用や担当交代回数を固定しない。Plan判断は [引継ぎ規則](prompts/README.md#plan-handoff) に従い再利用し、重大な方針変更時だけ [限定再Plan](prompts/README.md#limited-replan) を選択できる。[強制中断後の引継ぎ復旧](prompts/README.md#handoff-recovery) は必要時に利用する。開発中断・引継ぎ・チェックポイントは [プロンプトガイド](prompts/README.md) に従う。`tasks.md` は [最小テンプレート](prompts/README.md#tasks-template) に沿って実装時に自動生成し、UI選択は `ui/design.md` に記録する。初期完成後の運用マニュアルと成果物は [完成・検証仕様](docs/verification.md#r-21) に従う。

### 開発時の半自律型実機試験

初期Goalに [条件付き事前試験許可](prompts/README.md#g-2-1) を添え、M2の最小Web管理画面で利用者自身が配信者登録・試験対象有効化・専用資格情報設定を行う。実音声・GPU・モデル取得は独立に対象を明示する。未設定・未許可の試験だけを保留し、[利用者操作後の再開](prompts/README.md#user-action-resume-prompt) に従う。通常開発操作の包括許可と製品の既存安全条件は維持する。
