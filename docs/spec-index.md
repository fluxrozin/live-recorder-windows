# LiveRecorder — 仕様索引

**機能別正本の唯一の入口。** 着手機能の行を選び、担当節と必要な安全条件だけを読む。要求§／設計§／UI§等の番号検索は [安定ID詳細索引](spec-id-index.md) を使い、通常は読み込まない。

## 共通の判断入口

初期実装・M7終了後の [独立横断レビュー](verification.md#independent-review) は必須。実行契約は [review.md](../prompts/review.md)、操作は [完全コピー用プロンプト](../prompts/README.md#review-workflow)。レビューでも部分読込・段階的差分確認・有効証跡再利用を適用する。 [参照知見の継承原則](product-spec.md#reference-knowledge-review) と [比較レビュー](../prompts/review.md#reference-comparison) は重要な関連経路だけ確認する。

[通常開発操作の包括許可](../AGENTS.md#development-operations) は開発用ネットワーク・環境準備・実行・品質検証の許可正本。Planは読取調査のみ、実装は担当範囲内の通常開発操作を許可し、製品・試験の通信は [取得仕様](capture-spec.md#r-15-2-1-budget)・[検証許可](verification.md#r-17) に従う。

[拘束力判定](product-spec.md#contract-classification)／[段階設定接続](settings-spec.md#settings-stage-connection)／[物理DB裁量](storage-spec.md#storage-physical-design)／[SSE最小方式](web-spec.md#sse-minimum-model)／[並べ替え共通状態](web-spec.md#reorder-state-model)／[検証資産](verification-catalog.md#ui-test-assets)／[UI品質収束](design-system.md#ui-quality-convergence)／[製品シナリオ](verification.md#final-product-scenarios)／[セッション終了](verification.md#session-completion)／[後続移行](verification.md#milestone-progression)／[M2/M3外部実証保留時の十分条件](verification.md#m2-m3-external-sufficiency)／[証跡有効性](verification.md#evidence-reuse)。機能着手時に該当する入口だけを使う。

<a id="section-reading"></a>

## 部分読込の標準手順（DESIGN）

<a id="startup-reading"></a>

**開始時の最小読込（DESIGN・全実行モード共通）**：新規実装では `AGENTS.md` 全体を一度確認し、[implement.md](../prompts/implement.md) の冒頭・§1（共通Goalまたは任意Plan契約）、§2の担当M行とその適用前提、[product-spec.md](product-spec.md) の冒頭から最小構成まで、[verification.md](verification.md#r-1-3-completion) の三軸・5状態・セッション終了／後続移行を入口として確認する。全体Goalでも当面の担当Mから始める。implement.md §3の許可・検証は対象操作の前、§4の終了・中断・交代は該当時（終了条件は開始時に該当部分を確認）に読む。共通契約で参照する個別安全条件は該当操作・方式判断の前に必ず確認する。M2/M3の保留、M7の独立レビュー等は該当担当で確認する。任意Planは計画に必要な入口・概要と限定箇所の読取のみ、独立レビュー（読取専用Goal標準／事前Plan任意）・UI変更は各実行契約の入口と対象節を適用する。独立原因調査・仕様差分分析・技術評価は [用途別入口](../prompts/README.md#plan-purpose) と該当する正本・根拠だけをGoalで読み、調査結果を報告する。任意Planは対象・観点・順序・必要証跡の決定までとし、詳細調査はGoalへ委ねる。

同一セッションで確認済みの共通契約は再読込不要。後任・新規セッションはAGENTS.mdと引継ぎ範囲・停止点・権限・安全・変更された契約を確認し、既存記録と現コードで適用前提を照合できる既確認詳細は再利用する。再開の確認量は [状況別手順](../prompts/README.md#resume-levels) に従う。初回から全詳細を読む必要はなく、未確認の固定条件や影響する安全節は省略しない。

1. この索引の作業行から主担当を選び、対象文書冒頭の固定結果・安全条件と標準実装の入口を確認する。
2. アンカーIDまたは節見出しをエディタ検索・`rg -n` 等で検索し、次の同階層見出しまでの該当節と必要な下位節・関連アンカーだけを範囲読込する。Markdownリンクを開くためだけに全文をコンテキストに入れない。
3. 検索結果の一行だけで判断せず、個別固定条件・前提・例外・関連安全節を読む。不明点・矛盾・統合確認で必要になれば範囲を広げる。
4. 同一セッションや後任で確認済みの内容は、既存記録・現コード・適用条件を照合して再利用する。全文の形式的再読込や新規の追跡表は不要。

関連参照資産は [技術領域単位の調査・収束](product-spec.md#reference-research-scope) に従い、既存の判断を共有して調査を反復しない。番号検索が必要な場合のみ詳細索引を検索する。部分読込は確定要件の省略を認める規則ではない。[任意の計画型Plan](../prompts/README.md#hybrid-plan-usage) と読取専用Goalにも同じ部分読込を適用し、計画済みの根拠と適用前提を実装時に再利用する。計画から実装または読取専用Goalへの移行だけを理由とする全文再読込は不要。旧版等で既に専用契約を満たす調査結果があれば同一調査を再実行しない。

## 機能着手時の参照導線

主担当の直接リンクを入口とし、対象文書冒頭の固定結果・安全条件と該当節を確認する。関連する下位節へ必要な範囲だけ移動し、全文読込は標準にしない。表のリンクは要件の全件列挙ではない。

| 作業                                                | 主担当                                                                                                                                                                                                                                                  | 関連契約                                                                           |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| 製品範囲・標準技術・安全                            | [product-spec.md](product-spec.md)                                                                                                                                                                                                                      | 共通契約                                                                           |
| Instagram Live（実接続保留）                  | [取得要件](capture-spec.md#r-4-4)・[調査結果と参照OSS](product-spec.md#r-4-3)・[受入条件](verification-catalog.md#instagram-acceptance)                                                                                                                 | [専用環境・許可](verification.md#instagram-preparation)                            |
| 配信監視・録画・コメント                            | [監視](capture-spec.md#r-5)・[録画](capture-spec.md#r-6)・[コメント](capture-spec.md#r-7)・[再接続](capture-spec.md#r-6-5)・[欠損・取得単位](capture-spec.md#r-block-998)・[最初の実録画](capture-spec.md#r-1-3-first-capture)                          | [外部予算](capture-spec.md#r-15-2-1-budget)・[保全](storage-spec.md#r-block-1059)  |
| 初回短時間録画                                      | [最初の実録画](capture-spec.md#r-1-3-first-capture)・[外部予算](capture-spec.md#r-15-2-1-budget)・[媒体確定](storage-spec.md#r-block-1059)                                                                                                              | [コメント](capture-spec.md#r-7)・[許可](verification.md#r-17)                      |
| 自動監視・状態判定                                  | [監視](capture-spec.md#r-5)・[外部予算](capture-spec.md#r-15-2-1-budget)                                                                                                                                                                                | [設定](settings-spec.md#r-11-8-1)                                                  |
| コメント受信・時刻・欠損                            | [コメント](capture-spec.md#r-7)・[欠損・取得単位](capture-spec.md#r-block-998)                                                                                                                                                                          | [再接続](capture-spec.md#r-6-5)                                                    |
| 3種字幕（SRT・ASS）・後処理                          | [字幕契約](subtitle-spec.md#r-block-902)・[音声／ASS](subtitle-spec.md#d-block-1309)・[拡張ASS仕様](extended-ass-spec.md)・[拡張ASS設計](extended-ass-design.md)                                                                                                                                                                    | [置換／削除](storage-spec.md#d-block-1683)                                         |
| 配信者プロファイル・本人音声の自動選択 | [登録・自動生成・手動修正](extended-ass-spec.md#speaker-profile-candidates)・[選択条件と評価](extended-ass-design.md#speaker-profile-auto)・[タイムライン](ui-spec.md#r-11-5) | [保存・削除](storage-spec.md#d-speaker-profiles)・[登録API](web-spec.md#d-web-speaker-profile)・[生成API](extended-ass-design.md#extended-ass-http) |
| 外部動画の取り込み（過去動画のimport・参照／管理コピー） | [製品](product-spec.md#r-external-video)・[保存](storage-spec.md#r-10-6)・[画面](ui-spec.md#u-9-4)・[API](web-spec.md#d-web-external-video) | [字幕](subtitle-spec.md#r-7-10a)・[一括再生成](extended-ass-spec.md#speaker-profile-candidates)・[受入](verification-catalog.md#external-video-acceptance) |
| DBバックアップ・復元・差戻し                        | [契約](storage-spec.md#r-15-2-1-restore)・[方式](storage-spec.md#backup-restore)・[停止](windows-spec.md#r-15-2-1-cli)                                                                                                                                                                            | [媒体保全](storage-spec.md#r-block-1059)・[M6境界](verification.md#m5-m6-boundary) |
| DB・媒体保存・削除・復元                            | [媒体保全](storage-spec.md#r-block-1059)・[復元](storage-spec.md#backup-restore)                                                                                                                                                                        | [取得](capture-spec.md#r-block-998)・[停止](windows-spec.md#r-15-2-1-cli)          |
| 設定・秘密                                          | [設定キー](settings-spec.md#r-11-8-1)・[秘密](settings-spec.md#r-11-8-3)・[段階接続](settings-spec.md#settings-stage-connection)                                                                                                                        | [設定画面](ui-spec.md#u-13)・[HTTP](web-spec.md#d-17-2)                            |
| Web画面・情報設計                                   | [6画面](ui-spec.md#r-11-1)・[ホーム](ui-spec.md#u-7)・[配信者](ui-spec.md#u-8)・[録画](ui-spec.md#u-9)・[検索](ui-spec.md#u-10)・[字幕／タイムライン](ui-spec.md#u-10a)・[システム](ui-spec.md#u-11)・[ログ](ui-spec.md#u-12)・[設定](ui-spec.md#u-13)  | [共通部品](design-system.md#u-6-1)・[比較／採用](ui-spec.md#u-15)                  |
| 共通デザイン・状態表示・操作文法                    | [採用UI継承](design-system.md#adopted-ui-continuity)・[トークン](design-system.md#u-2-10)・[状態](design-system.md#u-5)・[共通部品](design-system.md#u-6-1)                                                                                             | [アイコン](tray-spec.md#u-17-2)・[WCAG](verification-catalog.md#u-14-5)            |
| Web技術・HTTP・SSE・操作照合                        | [安全操作](web-spec.md#d-web-safe-operations)・[HTTP](web-spec.md#d-17)・[SSE](web-spec.md#sse-minimum-model)・[並べ替え](web-spec.md#reorder-state-model)                                                                                              | UI、capture、storage、settings                                                     |
| Windows実行・診断・Python保守                       | [初回同期](windows-spec.md#initial-sync)・[CLI](windows-spec.md#r-15-2-1-cli)・[起動判定](windows-spec.md#startup-decision)・[診断](windows-spec.md#d-block-1656)                                                                                       | settings、storage                                                                  |
| Qtトレイ・登録・共通アイコン                        | [固定契約](tray-spec.md#r-15-4)・[Qt実装](tray-spec.md#d-15-11)・[早期疎通](tray-spec.md#early-qt-probe)・[自動起動](tray-spec.md#windows-signin)・[アイコン](tray-spec.md#u-17-2)                                                                      | Windows、design-system                                                             |
| 完成契約・許可・成果物                              | [三軸](verification.md#r-1-3-completion)・[許可](verification.md#r-17)・[セッション](verification.md#session-completion)・[担当依存](verification.md#handoff-dependencies)・[M5/M6境界](verification.md#m5-m6-boundary)・[成果物](verification.md#r-21) | 各機能                                                                             |
| 詳細検証・障害観点                                  | [verification-catalog.md](verification-catalog.md)                                                                                                                                                                                                      | 必要時参照                                                                         |
| 初期実装・作業群                                    | [implement.md](../prompts/implement.md)                                                                                                                                                                                                                 | 詳細手順は担当仕様                                                                 |
| 独立横断レビュー・実用レビュー                      | [review.md](../prompts/review.md)・[practical-review.md](../prompts/practical-review.md)                                                                                                                                                               | 完成判定／個人利用観点の読取レビュー                                               |
| Goal・Plan・4ツール自由割当・全操作プロンプト・再開 | [プロンプトガイド](../prompts/README.md)                                                                                                                                                                                                                | 利用者向け                                                                         |
| 参照ID・章索引                                      | [安定ID詳細索引](spec-id-index.md)                                                                                                                                                                                                                      | 要求§／設計§／UI§を解決                                                            |

実装順・M1〜M7・参照実装の対応は [実装指示 §2](../prompts/implement.md#milestones)。A/Bの技術別パスは [優先参照実装索引](product-spec.md#reference-assets)。

試験許可の正本は [条件付き事前試験許可](verification.md#conditional-test-grant)、M2は [先行Web操作](verification.md#m2-user-web-setup)、利用者操作待ち・再開は [半自律運用](verification.md#user-action-resume) を参照する。通常開発許可はAGENTS.md §5。

## 番号検索専用（必要時のみ）

<a id="requirements-ids"></a>

- [要求ID（R）](spec-id-index.md#requirements-ids)

<a id="design-ids"></a>

- [設計ID（D）](spec-id-index.md#design-ids)

<a id="ui-ids"></a>

- [UIID（U）](spec-id-index.md#ui-ids)

<a id="implementation-ids"></a>

- [実装手順ID（I）](spec-id-index.md#implementation-ids)

<a id="agent-ids"></a>

- [共通規則ID（A）](spec-id-index.md#agent-ids)

<a id="tool-ids"></a>

- [ツール操作ID（G）](spec-id-index.md#tool-ids)

<a id="redesign-ids"></a>

- [UI実装手順ID（X）](spec-id-index.md#redesign-ids)

<a id="b-block-51"></a>

- [文書・機能の参照表（必要時検索）](spec-id-index.md#b-block-51)
