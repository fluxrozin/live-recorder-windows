# LiveRecorder — Webアプリケーション技術仕様

担当段階の境界は [M5・M6の機能完成境界](verification.md#m5-m6-boundary) を参照する。限定Goalの分担は製品機能・固定契約を変更しない。

## 固定結果（MUST）

HTTP防御・操作対象・確定値・世代・SSE鮮度・並べ替え3方式の結果と固定公開契約を維持する。

操作対象・世代・受付結果の照合、HTTP防御、SSE切断時の再同期、未確認操作の無効化を省略しない（[安全操作](#d-web-safe-operations)・[固定HTTP](#d-17)）。並べ替え3方式は共通の未確定順序・保存契約を維持する（[共通状態](#reorder-state-model)）。

## 標準実装の入口（DESIGN）

内部コントローラー・未公開JSON・DOM更新の分割はDESIGN。固定URL、SSE契約・WCAG（参考）は維持する。

単一のSSE更新制御と並べ替え状態を共通化し、画面は対象・条件の登録だけを行う。詳細API構造は固定契約以外等価な簡易方式を許容する。

**着手時の優先参照（REFERENCE・標準開発手順はAGENTS.md §8）**：[参照実装索引](product-spec.md#reference-assets) の Bの `web/security.py`、`web/templates/`、`web/static/js/app.js`、Aの `web/`。HTTP防御・フォーム・入力保護・部分更新を確認し、現行SSE・CSRF・操作契約に適合する部品を優先再利用する。 取得不能・不適合時は独立実装を続ける。

## 詳細契約・設計・参照

[共通の拘束力判定](product-spec.md#contract-classification) を適用する。混在見出しは節全体をMUSTにしない。固定結果・固定技術・公開契約・安全はMUST、固定と明示されない内部構造はDESIGN、事例・調査知見・詳細検証はREFERENCE。先頭の入口は本文を置換せず、関連する固定条件は該当操作前に満たす。

FastAPI・Jinja2・EventSource・部分HTML取得、コード構成、HTTP/API、SSE、操作受付・競合・結果照合、ブラウザ状態・安全性を担当する。画面・業務操作は [ui-spec.md](ui-spec.md)、表示文法は [design-system.md](design-system.md)、設定の型・保存・秘密は [settings-spec.md](settings-spec.md)、媒体・DB不変条件は [storage-spec.md](storage-spec.md)、録画業務は [capture-spec.md](capture-spec.md)、検証は [verification.md](verification.md)。WebからDBや外部サービスへ直接変更・監視を行う経路を増やさない。

参照番号：要求§（R）、設計§（D）、UI§（U）は安定ID。単独の「§」「本書§」は該当節の論理参照体系を指し、物理文書が異なる場合は [仕様索引](spec-index.md) で解決する。MUSTの結果・固定契約を守り、DESIGNは等価な最小方式を許容、REFERENCEは必要時参照。同一契約の再掲は追加の実装・試験・承認ではない。

操作の有効化前に、WebのHTTP防御に加えて当該操作の業務・設定・DB／媒体の安全契約を確認する。画面固有の情報やスタイルをこの文書で再定義しない。SSEの鮮度・パルスは共通デザインの表示契約と整合させる。

### 選択前の共通機能と共通更新・操作制御（DESIGN）

UI選択前は業務処理、最初の縦経路に必要な正式HTTPルート・HTTP防御（CSRF等）、最小表示モデル・フォーム・SSE通知／購読、簡易機能検証画面と比較HTMLを優先する。Jinja2マクロ・基本ボタン／入力／表／状態バッジはその経路に必要な最小限だけ先行可。採用シェル・物理配置・トークン・正式共通フォーム／マクロ・完成形の更新コントローラー・6画面展開は明示選択後に必要な範囲で作る。別の正式UIや製品デバッグルートを作らず、最小確認は通常ルートの専用データで行う。

M2では [先行Web操作](verification.md#m2-user-web-setup) を必須とし、通常の `/streamers`・`/settings` の登録／書込専用フォームと既存有効化操作を利用者が使う。専用環境での対象確定・非永続許可注入まで通信は拒否する。正式HTTP防御と秘密非返却は初回から適用し、M3で同じルート・共通処理を採用UIへ継承する。 外部実証のみ保留の場合は [M2/M3の外部実証保留時の十分条件](verification.md#m2-m3-external-sufficiency) を適用し、担当の実装可能部分とローカル代表確認を先行する。

SSEは共通EventSourceと単一更新コントローラーを標準とし、変更通知の即時取得予約と同時通知の集約、世代／対象照合、旧応答破棄、操作中延期、再接続時の最新同期、継続パルスを処理する。各画面は更新対象と保護条件だけを登録し、同一オリジンの `GET /partials/*` で必要領域のHTMLだけを取得する。汎用DOM復元や画面別の重複購読を作らない。

製品ローカル静的資産と開発専用Playwright／axe-coreの配置・版・ライセンスは [検証資産の標準構成](verification-catalog.md#ui-test-assets) に従う。

<a id="sse-minimum-model"></a>

初期標準はPythonの共通変更通知関数（状態変更確定後）→上限・解除付き購読者管理→1タブ1 EventSource→ブラウザのdirty集合／期限・single-flight・要求世代／対象・操作中保護→必要領域の部分HTML取得、で十分。接続ready・heartbeat・再接続時の最新状態同期、古い応答拒否・最後の成功時刻・失敗表示・鮮度喪失時のパルス静止と回復・操作結果即時反映・ローカル経過時間描画は既存の固定結果を保持する。全イベント再送、汎用イベントバス、状態管理ライブラリ、画面別接続管理、DOM全体復元、定常ポーリングの二重実装を必要としない。ログ・システム状態の通知外追従間隔は [再起動時反映](settings-spec.md#settings-stage-connection) とし、バックエンドの実効値を使用する。

並べ替えは対象・現在位置・移動先・確定／取消の単一状態を持ち、ドラッグ、キーボード、ハンドル選択／移動先クリックから同じ移動関数と版照合付き確定処理を呼ぶ。WCAGの単一ポインター代替を維持し、上下ボタンは追加しない。

## 担当節への導線（必要な節だけ参照）

- [採用Web画面の実装・統合（P5）](#i-phase-5)・[SSE最小方式](#sse-minimum-model)
- [Web構成・URL](#d-10-1-1-2)・[静的資産](product-spec.md#d-10-1-1-7)・[安全な操作とAPI境界](#d-web-safe-operations)
- [固定HTTP・管理API](#d-17)・[HTTP読取](#d-17-http)・[共通詳細](#d-17-2)・[非同期](#d-15-8)・[受付照合](#u-6-2-1)
- [自動更新・SSE要件](#r-11-1-1)・[SSE実装・再同期](#u-5-4)・[安定識別](#u-5-4-1)・[変換器](#u-5-6)
- [並べ替え](#d-15-2)・[コメント閲覧](#d-15-3)・[URL履歴](#u-6-7)・[API・ログ具体化](#d-12-2-ui)
- [フォーカスと鮮度表示](design-system.md#u-5-4-display)・[UI検証](verification-catalog.md#u-14-5)

<a id="d-block-522"></a>

## Web実装・URL体系 — MUST / DESIGN

> 参照体系：設計（D）。以下の本文・表・具体例の拘束力は明示分類と共通契約に従う。

<a id="d-10-1-1-2"></a>

### 10.1.1.2 Web UI の実装・URL体系

アイコンの生成はUI§17.2を正とする。`assets/icons/` の原本・パレットと `scripts/generate_icons.py` からWeb静的資産とQt資産を同時に生成し、通常実行に生成環境を要求しない。生成手段・ライブラリは実装時に選定し、追加依存は開発専用として正式ロックと同期する。Web側は同一オリジンのSVG／ICO、外部CSS／JSの固定DOMクラス・属性切替を使い、CSP例外・専用API・動的画像生成は不要。既存SSEで即時通知を受け、初回／再接続の最新状態同期と鮮度失効に対応し、変化時のみロゴ・faviconを更新する。

Webのコードを別リポジトリやWindows側へ置かない。JSONは `src/live_recorder_windows/web.py`、画面HTMLと `/partials/*` は `webui/pages.py`（表示用データは `webui/presenters/`、状態の判定は `webui/status.py`。2026-12-17 ゼロベース再設計で旧画面は削除）、FastAPIの組立と `GET /api/v1/health` と防御は `server.py`、テンプレートと静的資産は `src/live_recorder_windows/webui/` に置く。

| URL例                     | 処理対象                         | 実装箇所                                           | 返すもの          |
| ------------------------- | -------------------------------- | -------------------------------------------------- | ----------------- |
| `/`                       | ホーム                           | `webui/pages.py` → `webui/templates/app/pages/home.html` | HTML              |
| `/streamers`              | 配信者一覧・追加／編集           | `webui/pages.py` → `webui/templates/app/pages/streamers.html` | HTML              |
| `/streamers/{id}`         | 該当行を選んだ配信者一覧（右の統合詳細パネル付き。パネル部分は `/partials/streamers/{id}/panel`） | `webui/pages.py` → `webui/templates/app/pages/streamers.html`  | HTML              |
| `/streamers/profiles/{id}` | 配信者を選んだ配信者一覧（同じ統合詳細パネル。パネル部分は `/partials/streamers/profiles/{id}/panel`） | `webui/pages.py` → `webui/templates/app/pages/streamers.html` | HTML |
| `/recordings`             | 録画履歴。録画品質の `quality` は空／`failed`／`video`／`comment`／`shift`／`subtitle`（UI §9.1の順、不正値422）。部分更新・件数・一覧復帰も共通                         | `webui/pages.py` → `webui/templates/app/pages/recordings.html`       | HTML              |
| `/recordings/{id}`        | 配信セッション詳細               | `webui/pages.py` → `webui/templates/app/pages/recording.html` | HTML              |
| `/recordings/{id}/timeline` | 録画詳細の字幕（読む／仕上げる。`?seg=` で区間、`seg=all` で全体のコメント、`?view=extended` で拡張ASS表示、`?mode=finish&step=` で仕上げの手順。部分更新は `/partials/timeline/{id}?part=`） | `webui/pages.py` → `webui/templates/app/pages/timeline.html` | HTML              |
| `/recordings/{id}/logs`   | 録画詳細のログタブ（その録画のセッションIDを含む行。部分更新は `/partials/logs?session={id}`） | `webui/pages.py` → `webui/templates/app/pages/recording.html`（ログのタブ） | HTML              |
| `/search`                 | コメントと音声の横断検索         | `webui/pages.py` → `webui/templates/app/pages/search.html`  | HTML              |
| `/system`                 | システム健康状態・障害の診断要約 | `webui/pages.py` → `webui/templates/app/pages/system.html`           | HTML              |
| `/system/logs`            | システムのログタブ（検索・閲覧） | `webui/pages.py` → `webui/templates/app/pages/system_logs.html`             | HTML              |
| `/settings`               | 設定画面                         | `webui/pages.py` → `webui/templates/app/pages/settings.html` | HTML              |
| `/api/v1/events`          | SSE変更通知（GET、初期必須）     | `web.py`                                           | text/event-stream |
| `/partials/*`             | 領域単位の部分HTML（`/partials/live-metrics` のみ稼働中数値メトリクスの JSON） | `webui/pages.py` → `webui/templates/app/partials/*.html`（`live-metrics` は `web.py`）               | HTML断片（`live-metrics` は JSON） |
| `/api/v1/*`               | Web以外の管理操作にも利用        | `web.py`（healthは `server.py`）                   | JSON              |
| `/static/*`               | CSS・JS・画像                    | `webui/static/`                                    | 静的ファイル      |

<a id="d-web-external-video"></a>

[外部動画の取り込み](product-spec.md#r-external-video)は `external_videos.py` が担い、`web.py` は次を受け付ける。変更系は他と同じCSRF・Origin/Host検証を通し、画面から受け取った値は信用せず動画ごとにサーバーで確認し直す（許可する項目だけ受け付け、型の不一致は422、復元処理中は409、対象が無いときは404）。

| API | 操作 |
| --- | --- |
| `POST /api/v1/external-videos/browse` | フォルダ選択ダイアログ（保存先の選択と同じ処理） |
| `POST /api/v1/external-videos/scan` | `folder`・`recursive`・`storage_mode` から動画を走査し、動画ごとの確認事項（コメント・既存字幕・重複・出力衝突・取り込めない理由）と録画先の空きを返す。取り込まない |
| `POST` / `GET /api/v1/external-videos/import` | 選んだ動画（`path`・`profile_id`・`air_date`・`comment_basis`・`sync_offset_ms`・`import_comments`・`accept_collision`）の取り込みの開始（202。同時1件）／進捗と動画ごとの結果 |
| `POST /api/v1/external-videos/import/cancel` | 取り込みの中止（処理済みの動画は残す） |
| `POST /api/v1/external-videos/{session_id}/comment-sync/preview` / `POST .../comment-sync` | 同期未確定コメントの確認（保存しない）／確定（asis＝ideo・roadcast・bsolute、origin＝時:分:秒（ideo では不要）、offset_ms）。確定は標準ASSだけを作り直す。同期未確定でなければ409、不正な入力は422 |
| `POST /api/v1/external-videos/regeneration/plan` | 配信者単位の一括再生成の対象と除外理由（`profile_id`・`condition`・`include_manual`）。開始しない |
| `POST /api/v1/external-videos/regeneration` | 上記を開始（202）。`include_manual` のときは `confirm_overwrite_manual` が必須（なければ422） |
| `DELETE /api/v1/sessions/{id}` | 外部動画では、参照は登録解除、管理コピーは管理コピーを含めた削除になる（`keep_subtitles=1` で参照の生成字幕を残す）。録画のアーカイブ削除台帳は使わない |
<a id="d-web-speaker-profile"></a>

[配信者プロファイル](extended-ass-spec.md#speaker-profile-candidates)の管理・照合は `voice_profiles.py` が担い、`web.py` は次を受け付ける。区間ごとの自動選択と拡張ASS生成は[共通のASS生成API](extended-ass-design.md#extended-ass-http)を使う。変更系は他と同じCSRF・Origin/Host検証を通し、応答に特徴量を含めない。GETでは推論しない。字幕の世代・配信者の結び付きの不一致、対象の録画の録画中、保存先の移行中、別の声の処理の実行中、モデル未取得は409、不正な入力は422、対象が無いときは404とする。録画一覧の配信者の絞り込みは `GET /recordings?account=profile/{id}`（結び付いた全アカウントの録画）で受け付ける。

| API | 操作 |
| --- | --- |
| `POST /api/v1/voice-profiles` | アカウント（`streamer_id`）から配信者を作成して結び付ける |
| `PATCH` / `DELETE /api/v1/voice-profiles/{id}` | 名前の変更／配信者と声のサンプルの削除 |
| `PUT` / `DELETE /api/v1/streamers/{id}/profile` | アカウントの結び付け／解除 |
| `POST /api/v1/segments/{id}/voice-samples` | 試聴して確認した発話の登録。`speech_generation`・`cue_ids`・確認した登録先の `profile_id` が必須。`profile_id` の欠落・形式不正は422、抽出前または保存直前に結び付けが一致しなければ409で登録しない |
| `POST /api/v1/segments/{id}/voice-overlap` | 声の混線の疑い（注意表示用の重なり率）の検査の受付（`speech_generation`、202。結果はタイムラインの部分HTML） |
| `POST /api/v1/segments/{id}/voice-candidates` | 候補の抽出の受付（`speech_generation`、202。結果はタイムラインの部分HTML `part=candidates`） |
| `DELETE /api/v1/voice-profiles/{id}/samples/{sample_id}` | サンプルの削除 |
| `POST /api/v1/voice-profiles/{id}/reextract` | 版の違うサンプルの再抽出 |
| `GET /api/v1/voice-samples/{id}/preview` | 登録サンプルの出典範囲の試聴 |

- 初期Web管理画面は **Windows PCブラウザ向け**、ログインなし・`127.0.0.1`バインドのみ。動画再生やライブプレビューは設けない。
- 共通レイアウト `app/layout/app.html` でナビ・共通スタイルを一元管理する。主要ナビはホーム／配信者／録画／検索／システム／設定の6項目（グループ見出しなし）の順。物理配置は採用デザインに従う。
- `/system/logs` はシステムのタブとしてHTMLで提供する。ログ読取はサーバー側に限定し、必要な検索・絞り込みも取得可能な情報の範囲で行う。ログ閲覧だけのための新たな外部公開APIや保存基盤を必須にしない。
- 画面HTMLとJSONは `web.py` に置く。HTTP URLは変えない。
- 部分更新は `GET /partials/*` が返すHTML断片を、軽量JavaScriptが同一オリジンで取得して差し替える。URLから録画の事前判定だけは `POST /partials/url-check` を使う。入力URLはクエリに含めず、JSON本文の `url` に文字列で渡す。同じHost・Origin・CSRF検証とキャッシュ禁止を適用し、外部通信や録画開始を行わない。 正規化したサービスと配信者の組、同じ対象の稼働中・停止中のセッションIDを照合に使う。
- JavaScriptを必要最小限とし、CSSとHTMLはJinja2で管理する。Node.js・React・Vue・HTMXは導入しない。
- 初期トレイ・将来のQt Quick管理ウィンドウは `/api/v1` を利用する。将来の管理ウィンドウは必要に応じSSEを購読するが、初期トレイは既存ヘルスチェックを維持する。画面モジュールやSQLiteに直接依存させない。
- 認証なしの変更系操作はCSRF・Origin/Host検証を行い、LAN・インターネット公開しない。例外経路は設けない。別端末接続を導入する場合は認証設計を追加する。

<a id="d-block-1031"></a>

## Web/API・UI基本設計 — DESIGN / MUST

> 参照体系：設計（D）。以下の本文・表・具体例の拘束力は明示分類と共通契約に従う。

### 05. Web/API・UI/UX基本設計

> 出典：[要求ID索引](spec-id-index.md#requirements-ids) §2–3、§11、本書§10.1.1.2、[画面仕様](ui-spec.md)・[共通デザイン](design-system.md)の担当節。**画面は `docs/ui-spec.md`、共通デザインは `docs/design-system.md`、Web技術は `docs/web-spec.md`。**

#### 1. Web構成

初期のWebフロントエンドは**FastAPI + Jinja2 + EventSource（SSE） + 軽量JavaScript**。React/Next.js/Vueの独立SPA、HTMX、Nodeビルドは使わない。テンプレート・CSS・JSは `src/live_recorder_windows/webui/` に集約する。

- `server.py`：FastAPI構築、防御ミドルウェア、`GET /api/v1/health`。
- `web.py`：`/api/v1` のJSONと読取モデル。`webui/pages.py`：ページHTMLと `/partials/*`（presenters は素のデータ、`status.py` は状態のコードと表示名を返し、CSSクラスを返さない）。契約は本書§17〜18に定める。
- 録画・配信者・字幕・保守の処理は `recorder.py`、`streamers.py`、`subtitles.py`、`maintenance.py` など画面の外に置く。画面がDBを直接変更しない。
- 部分更新は入力中のフォーム、フォーカス、スクロール、検索条件を不必要に破壊しない。Jinja2の共通ベースと軽量JSを使う。UI状態の更新は変更通知による即時部分更新に従い、旧ポーリングや旧ページサイズ20件を引き継がない（既定100件）。

既定IPv4 `127.0.0.1` を利用し、localhostのIPv6接続失敗・IPv4切替遅延を避ける。動的HTML・部分更新・API・SSEはno-store、同一オリジンの非機密静的資産は内容ハッシュ付きでキャッシュする。履歴や設定の取得はN+1問い合わせを避け、一括取得・集計を優先する。固定SQL件数や速度を新たな合格ゲートにしない。

[画面・情報設計（設計05 §2–3）](ui-spec.md#u-3)、[UI実装手順（設計05 §4）](ui-spec.md#d-web-ui-implementation)、[操作とAPI境界（設計05 §5）](#d-web-safe-operations)、[受け入れ（設計05 §6）](verification-catalog.md#d-web-acceptance)。

<a id="d-web-state-freshness"></a>

### 設計§11・05：鮮度と更新方式（DESIGN / MUST）

- 最終取得日時と表示更新の鮮度を共通位置に出す。ログの発生時刻は別に表示する。再読込はブラウザ標準機能を使い、外部サービスへの追加監視を発生させない。部分更新では入力・選択・フォーカス・ログ詳細の閲覧を維持する。更新は要求仕様§11.1〜11.1.2のSSE変更通知と集約設定を参照し、軽量JSで必要領域だけ取得・反映する。主要設定の保存成功後は対象の表示を既存の反映契約に従い更新する。ログとシステム状態の通知外追従に使う高度設定 `refresh_slow_ms` は停止中の運用TOML編集・バックエンド再起動時だけ反映する。システム状態のリソースの固定250msはこの設定では変えない。各タブは再接続・最新状態同期で新しい実効間隔を取得し、旧予約を解除する。settings通知や復帰時取得で保存値を実効値に先行適用しない。処理中の自動取得を重ねず、非表示・操作中の対象は延期し、再開時に連続した追い付き要求を送らない。読み取りは内部DB・状態・保存済みログ／診断に限定する。

<a id="d-web-safe-operations"></a>

### 設計§11・05：安全な操作とAPI境界（MUST / DESIGN）

#### 5. 安全な操作とAPI境界

- トグル・保存・インスタント開始・取得停止・SRT再生成・削除は、処理中／受付済／成功／失敗／結果不明を区別し、二重操作を防ぐ。監視OFF／自動録画OFFで自動取得の両ジョブを確定終了する影響を操作前に表示。ON復帰と手動停止指示の優先を混同しない。
- 論理削除済みの同一サービス・正規化IDの再登録は新規追加ではなく再有効化と表示し、既存履歴を維持する。監視・自動録画ON/OFFは再登録フォームの明示値で設定する。アーカイブ削除済みセッションは0件／未収集と区別し、コメントSRT・ASS・音声SRTの再生成を表示しない。アーカイブ削除前の適格な対象に対する再文字起こしは維持する。共通アーカイブ保存期限の説明では、動画・全字幕・稼働DBの関連データからの削除と、古い手動SQLiteバックアップに残り得るデータを区別し、バックアップの手動破棄・更新を案内する。
- 破壊的操作は対象・影響範囲・復元可否を確認し、既定はキャンセル側。録画の削除はアーカイブ全体。
- ログインがなくても状態変更系リクエストにはCSRF・Origin/Host等の対策を適用し、GETで変更を実行しない。限定例外は要求§13.2.1・§13.7に従う。
- 動画のブラウザ再生・ライブプレビュー・コメント同期再生・HLS配信は初期のUIに入れない。動画とSRTはWindows側の保存先で利用する。Web UIにダウンロード操作を設けず、APIでもファイル本体を返さない。
- `/system/logs` は読み取り専用のHTML画面とする。既存に読取実装がなくても、構造化ログ・ローテーション済みログ・利用可能なイベント要約の読取・サーバー側検索・ページング・詳細表示は初期実装必須とする。ログ専用の公開APIは必須としない。記録済みの本文・トレースは**古いログ／例外文も含めサーバー応答前に再マスキング**し、一覧・詳細・コピーのすべてで秘匿処理後の非秘匿本文を省略せず表示する。空、検索結果0件、取得不能、古い情報、取得可能期間の制約を区別する。システム状態のメディア診断では、実際のプロセスから解決した `ffmpeg`／`ffprobe` の実体・対応・検証時刻を表示可能な範囲で示し、試作環境の固定パスやバージョンを正常条件にしない。
- RESTと画面のHTTP契約は 本書§17〜18に定める。契約に無いファイル取得をUIから追加しない。

**SSE起点の自動部分更新の実装契約：** 各部分更新領域に要求世代、現在の検索／ページ／対象キー、処理中フラグを持たせる。送信直前・swap直前に利用者の操作状態、世代とキーを照合し、古い応答や操作を壊すswapを破棄する。設定保存・検索変更・画面遷移時に旧世代を無効化する。延期中は通知・タイマーを積み上げず、操作終了または可視化後に現条件を1回同期し、同期中の変更はdirtyとして後続取得する。成功した対象領域だけ取得時点を更新し、失敗時の最終成功値を保つ。DOM ID等でフォーカス・展開状態・スクロールを復元できる場合は復元し、対象が消えた場合は安全な位置へ戻す。Webからの照会はDB／保存済み状態の読取に限定する。

**SSE実装契約（要求§11.1.2、UI§5.4）：** `GET /api/v1/events` はFastAPIのストリーミング応答（標準EventSource、UTF-8 `text/event-stream`）で実装する。既存asyncio・単一管理プロセス内の小さな通知機構で十分。HTTP APIと同じ内部業務サービス・読取モデルを参照し、DBコミット・メモリ状態確定後に通知する。同期処理や別スレッドからの通知はイベントループへ安全に引き渡し、業務処理をネットワーク送信待ちで止めない。独立した外部ブローカーや新たな常駐プロセス、SSE専用DB、追加依存は不要。既存の変更確定経路と内部サンプル取得を利用する。

- SSE イベントは接続確立の `ready`（`data: {}`）、生存確認の `heartbeat`（`data: {}`）、および変更通知の `change`（`data: {"regions": [...]}`）の3種。実際に通知する領域名は `dashboard`、`sessions`、`history`、`streamers`、`speech`、`comments`、`system`、`settings`、`metrics`（および再同期用の `*`）。無関係な本文・秘密・ファイル実体は送らない。
- 購読者の登録・削除は安定IDまたはオブジェクト同一性を使用し、可変dataclass等の値比較ハッシュに依存しない（例：identity管理、`eq=False`、IDをキーとする辞書）。実EventSourceで登録・ready・通知・切断／再接続・解除を代表確認し、例外時も購読枠を解放する。特定クラスや新しい管理基盤は要求しない。

- サーバは購読者を登録してから `ready` を送信する。ブラウザは `ready` 後に現画面の状態を再取得し、取得中に到着した通知をdirtyとして保持し、完了後必要な領域を再取得する。再接続・タブ復帰・バックエンドのinstance_id変化でも同様に同期する。完全再送やLast-Event-IDの永続履歴は不要。古い接続世代・旧HTTP要求の応答は適用しない。イベント順だけを業務状態の根拠にしない。SSEは変更通知に統一し、状態・数値の直接配信は対象外。
- 購読ごとに上限付きのdirty集合／キュー等を使用し、同種・同対象の更新を集約する。超過時は再同期通知または接続終了で最新取得を促し、通知喪失のまま古い表示を正常扱いしない。変更通知は待ち時間を追加せず取得を予約し、取得中に届く通知は対象ごとに集約する。1タブに共通の更新スケジューラを置き、同時期の取得を可能な範囲でまとめる。未完了の自動取得は最大1件、追加通知はdirtyとし、操作中の領域だけ延期する。通知の集約は一箇所で行うことを基本とし、サーバ・クライアント両側で不要に待機を重ねない。
- `retry: 3000` 相当を設定値で通知し、EventSourceの再接続を使う。`heartbeat` はブラウザから受信を確認できる名前付きイベントとし、既定15秒周期・45秒無応答期限は `web.sse` を参照する。無応答時は旧EventSourceを閉じて重複なく再接続する。heartbeatを表示データの確認時刻と混同しない。切断・取得失敗・無応答では前回値と時刻を保って古い情報とし、再同期が成功するまで鮮度を回復しない。画面遷移でサーバが描いた確認済みの録画状態と表示時点は、再取得を始めただけでは未確認にしない。初回接続失敗時も同様。初期HTML等から検証済みSSE設定をクライアントへ渡し、初回retry受信前・無応答による明示再接続にも同じ設定間隔を使う（EventSourceの自動再接続と独自の再接続を重ねない）。部分取得・再同期失敗ではdirtyを維持し、有限の待機・バックオフで該当読取を再試行する。通知が途絶えても失敗した領域を放置せず、成功後に再試行予約を解除する。通常時の定常ポーリングは行わない。非表示中の描画・取得は延期し、可視化時は現在条件の同期を行う。ページ破棄・切断・lifespan停止で購読・待機・タスク・接続を解放し、バックエンドの停止予算を侵食しない。ストリーミング中は長期DBトランザクション／接続を保持しない。
- `Cache-Control: no-store`、HTTP共通防御ヘッダー、固定ループバック／Host検証、Originがある場合の一致確認、明示的cross-site拒否、CSP `connect-src 'self'`、CORS非許可を適用する。GETは業務副作用なし。通常HTTPの操作／CSRF契約は維持し、EventSourceのために秘密をURLに入れたりCSPを緩和したりしない。応答がバッファリングされて即時性を失わないことを代表実ブラウザで確認する。
- 表示更新は既存状態・保存済み診断の読取を基本とし、システム状態のリソースだけはこのPCのCPU・物理メモリの現在値を読む。実行デバイスが `cuda` のときは既存NVMLも読み、`cpu` のときは GPU と GPUメモリを出さない。外部サービス通信・監視回数・コメント取得周期・録画／字幕処理を増やさない。容量走査・全件集計・全ログ再読込・子プロセス起動・モデル初期化・表示専用DB書込は禁止。UI§5.4の6画面分類、TOML直接編集後の再起動による通知外追従間隔の反映、操作結果即時反映、経過時間のブラウザ側1秒描画に従う。重要状態の通常時250ms以内は努力目標であり、厳密な性能ゲートではない。Qtトレイの既存ポーリングを維持し、将来のQt管理画面では共通API／SSEを再利用可能にする。ロゴ・faviconはruntime／recording／speech等の既存即時通知を使い、確認済み状態の変化のみ固定DOM・同一オリジンの資産URLへ反映する（UI§5.3〜5.6・§17.2）。切断・取得失敗・無応答で鮮度を失ったときは、前回値と時刻を保ったまま録画中パルスを停止し、青の既定ロゴと不明favicon・鮮度表示にする。確認済み画面の再取得開始では録画バッジと表示時点を維持する。通知外の定期追従は、ログとシステム状態を `refresh_slow_ms`、システム状態のリソースを録画メトリクスと同じ固定250msに限る。

<a id="r-11-1-1"></a>

#### 11.1.1 自動更新の競合と操作状態の保全

自動部分取得の送信時と画面反映直前に操作状態を確認する。既に送信された更新応答が編集・確認ダイアログ・テキスト選択・ログ詳細閲覧の開始後に届いても、操作を壊す更新を適用しない。検索条件、対象ID、ページ、設定保存版が変化した場合は古い条件に対する応答を破棄し、古い応答が新しい操作結果・表示時点・録画マークを巻き戻さないようにする。更新失敗時には最後の取得成功時点と値を保持し、状態不明を示す。操作や非表示タブによる延期の解除後には現在条件の再取得を重複なく行う。設定の未保存変更を自動更新で破棄せず、不正入力時には入力値・選択カテゴリを保持する。

6主要画面と下位ビュー・表示契約は `ui-spec.md`。Webログイン、動画再生・ライブプレビュー・動画／字幕HTTP取得、CSV/JSONL/TXT出力、HLS再配信、同期再生、モバイル専用UIは提供しない。確定媒体の発話単位の音声試聴はタイムラインで提供する。管理APIは `/api/v1`、公開契約は `spec-index.md` の設計ID。全機能を実データに接続する。

自動更新はUI正本§5.4の非置換・操作中延期を優先する。設定フォーム自体を自動更新しない方式等で、入力・対象・確定版を保護し、汎用復元機構を必須としない。

Webの自動部分取得は1タブにつき同時1リクエストまで（常設SSE接続と明示操作は別）。共通更新スケジューラで通知された対象と期限を管理し、前回取得中はdirtyとして集約し完了後に必要な取得だけ予約する。URL／対象・操作世代・設定変更で古い応答を破棄する。入力・選択・操作・保存が完了するまで該当領域の更新を延期し、独立領域の更新は継続する。失敗時は前回表示を維持し、古い表示であることと最後の成功時刻を示す。設定フォームは自動置換しない。

<a id="r-11-1-2"></a>

#### 11.1.2 SSEによるリアルタイム更新

**単純な標準実装（DESIGN）**：変更領域と更新分類を共通通知関数へ渡し、1タブ1接続のSSEと上限付きdirty集合で重複を集約する。ブラウザは領域ごとの操作中フラグ・要求世代・更新保留を共有し、解除後に既存HTTPで最新値を取得する。領域ごとの独立イベントバス・永続ログ・汎用DOM状態復元は作らない。即時取得予約・通知外追従・再同期・旧応答拒否・鮮度・操作保護は下記を維持する。

**初期必須（MUST）**：Web管理画面の自動更新はSSE（Server-Sent Events）を標準方式とする。操作・検索・ページング・初期表示・最新状態の再取得は既存HTTP API／Jinja2／部分HTMLを使用する。SSEは同一オリジンの読み取り専用 `GET /api/v1/events` にブラウザ標準EventSourceで接続し、原則1タブ1接続とする。接続・受信・再接続・表示対象の管理は軽量JSで共通化する。全画面の定常ポーリング、方式選択設定、WebSocket管理通信、汎用イベントバス、永続イベント履歴／完全再送は初期範囲外。Qtトレイの既存ヘルスチェックは変更しない。将来のQt管理画面から同じHTTP／SSE契約を再利用できるようにする（DESIGN）。

内部状態の確定後（DB変更はコミット後）に変更通知を送信する。イベントは正本ではなく変更の手掛かりとし、最新内部状態・SQLite・保存済み診断から表示を再構築できること。初回・再接続・可視化復帰時は購読を確立して現在表示中の領域を再取得し、同期中の通知は保留して完了後に再確認する。接続中の変更を取りこぼさず、遅延した通知や旧応答で確認済み状態を戻さない。SSE接続が復旧しても現在状態の再取得成功までは鮮度回復としない。通信エラー時は前回値と最終取得時刻を保持して切断／再接続中／古い情報を識別する。自動再接続を行い、ブラウザから観測可能なheartbeat通知と有限の無応答期限を用いる。失敗した部分取得・再同期はdirtyを保持し、重複のない有限待機／バックオフ付き再試行で回復させる（通知外の定期追従は、ログとシステム状態を `refresh_slow_ms`、システム状態のリソースを録画メトリクスと同じ固定250msに限る）。heartbeat受信だけで業務データの取得時刻や録画状態を更新しない。バックエンド停止・画面離脱・切断時に購読とタスクを解放する。非表示タブは描画と部分取得を延期し、復帰時の同期を必須とする（接続維持または閉鎖は実装裁量）。

初期の十分な内部構造は、単一プロセス内の小さな変更領域通知、上限付き購読状態（dirty集合等）、既存HTTP部分取得と軽量JSの共通更新処理である。通知再送履歴や汎用DOM復元エンジンは不要。画面・検索／対象・要求世代と操作中領域を確認し、破壊しない部分更新／延期で保護する。再接続後の最新状態取得、heartbeat、上限超過時の再同期、旧応答拒否は維持する。

変更通知の対象領域は待ち時間を追加せず取得を予約し、同時期の通知は単一の取得処理へ集約する。ログとシステム状態は通知外の変化も内部の素早い読取で定期追従する。周期は実効 `web.refresh_slow_ms`（配布初期値5000ms、整数100〜3600000ms）とする。システム状態のリソースは録画メトリクスの内部確認と同じ固定250msで定期追従し、`refresh_slow_ms` では変えない。非表示中は定期取得を延期する。録画メトリクスの内部確認は固定250msとし、外部監視枠とログ・システム状態の取得周期から独立する。リソース表示も同じ250msで読むが、内部確認の実行はブラウザ取得を待たない。通常時の重要状態反映は確認済みの変化から250ms以内を目指す（DESIGN、性能合格ゲートではない）。

再接続後の最新状態同期では、既存 `GET /api/v1/health` の非秘密フィールド `refresh_slow_ms` から起動中の実効値を受け取り、変更があればログ・システム状態のタイマーを再設定する。システム状態のリソースの固定250msは再設定しない。録画／配信／処理の壁時計経過時間は確認済みの基準時刻からブラウザ側1秒周期で描画し、停止・不明・古い状態では進行中と断定しない。確定メディア長は時計で増加させない。設定フォーム・終了済みのコメント／字幕本文は自動置換しない（明示操作や実際の成果物変更の通知に対応）。操作応答は確認済みの結果を定期処理や通知を待たず反映し、受付と完了を区別する。変更通知型（現条件のHTTP部分再取得）に統一し、状態・数値の直接配信は初期対象外。

外部配信監視・コメント取得・録画・字幕・容量診断等の取得周期、利用枠、再接続予算は表示更新と独立させる。Web通知・購読・部分取得は確認済み内部状態の軽量読取に限定し、外部問い合わせ、ディレクトリ全走査、FFmpeg／ffprobe起動、GPU／モデル初期化・詳細診断、全ログ再読込、大量コメント／履歴の全件集計、表示のためだけのDB書込を起動しない。値の実測・取得間隔が遅ければその確認値を表示し、推測値を補間しない。通知集約・購読者の滞留には上限を設け、遅い購読者が業務処理を停止させない。超過時は再同期で回復する。専用外部キャッシュ不要。代表Windows PCブラウザで通信切断／復旧、並行稼働、操作保護、状態反映、設定反映、不要なDOM置換の抑止・操作保護を確認する。詳細は設計§17およびUI§5.4。

<a id="d-block-1383"></a>

## 表示順・コメント閲覧 — MUST / DESIGN

> 参照体系：設計（D）。以下の本文・表・具体例の拘束力は明示分類と共通契約に従う。

<a id="d-15-2"></a>

### 15.2 配信者の表示順

**固定結果（MUST）**：3入力方式の操作結果、全ID順と順序版の原子的保存、操作排他、取消・競合／未確認時の保護、SSE延期、フォーカス・読み上げを共通に保証する。画面操作は[配信者一覧](ui-spec.md#r-11-3)を正とする。

<a id="reorder-state-model"></a>

**共通状態モデル（DESIGN・標準採用）**：本節を状態管理の唯一の実装入口とする。以下の状態名・変数名は例であり等価な最小実装でよい。

| 状態         | 共通遷移・処理                                                                                                                 |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------ |
| idle         | カスタム順・絞り込みなし・全対象取得時に開始可。確定ID順とrevisionを保存                                                       |
| editing      | 入力モードはdrag／keyboard／pointerのうち1つ。対象ID・未確定ID順・挿入位置を共有し、同じmoveで更新。対象領域のSSE差替を延期    |
| saving       | 同じcommitで全ID順＋基準revisionを一度だけ送信。入力・重複送信・差替を抑制                                                     |
| reconciling  | 競合・応答欠落時は保存済み順とrevisionを再取得・照合。成功を推測せず、無条件再送しない                                         |
| idleへの復帰 | 成功時だけ確定順を更新。取消・失敗は直前確定順または確認済み最新順に復帰。フォーカス復帰・結果通知・保留更新の再同期を共通処理 |

開始・移動・確定・取消・結果照合を一つのコントローラーへ集約し、入力アダプターはイベント変換に限定する。ドラッグ閾値超過後のclickは抑止し、通常クリック選択との二重発火を防ぐ。Escapeは未確定編集の取消であり、送信済み保存を取り消したと見なさない。SSE更新は操作対象領域に限って延期し、他領域の更新は続ける。画面別／入力別に保存処理や独立状態機械を作らない。

`streamers.sort_order`、DBの一覧順序版 `streamer_order_revision` とTOMLの `web.streamer_order_mode` を持つ。順序版は一覧構成変更と順位変更に限って増加し、SSE状態更新と独立させる。DBでは有効行の順位を一意にする部分一意索引等を採用し、全順位再割当は衝突しない一時順位を用いた単一取引。アーカイブ行はNULL順位（履歴保持）。再有効化・追加は現在の最大順位の次へ、整数上限が近ければ同じ取引で詰め直す。順序比較キーは要求§11.3、検索用の正規化比較値を持ち、日本語にも対応する。監視スケジューラは表示順位を読まない。並べ替えのUIは全対象・版をスナップショットにし、ドラッグ／キーボード／単一ポインターで同じ操作を発行、競合時は最新順に復帰する。

[配信者入力アダプター（設計§15.2.1）](capture-spec.md#d-15-2-1)。順位のDB不変条件は[ストレージ仕様](storage-spec.md)も参照。

<a id="d-15-3"></a>

### 15.3 コメントの閲覧・集計・字幕表記

`/recordings/{session_id}/timeline?seg=all`、`/search`、`/partials/timeline/{session_id}?seg=all`、`/partials/search` の `order`、検索条件、`page` を正規化する。セッション原文は相対時刻を出さず、横断検索はコメント本文とDBに保存した確定発話の本文を対象にする。有効区間の無いセッション（収集中・動画なし）のタイムラインはセッション原文を示す。セッション原文・横断検索の本文は[共通ページ送り](#u-6-7-more)で表示する。JSONの `GET /api/v1/comments` は置かない。`/comments` と `/partials/comments` は置かない。

[コメントの保存・集計](capture-spec.md#d-15-3-collection)・[字幕の投稿者表記](subtitle-spec.md#d-15-3-subtitle)。

<a id="d-block-1451"></a>

## HTTP・非同期操作・UI検証 — MUST / DESIGN

> 参照体系：設計（D）。以下の本文・表・具体例の拘束力は明示分類と共通契約に従う。

<a id="d-15-8"></a>

### 15.8 HTTP共通処理と非同期操作

同期操作はTOML設定版・原子的置換／DB順序版・DB一意制約・短い取引で競合を防ぐ。非同期は既存ジョブID・状態と削除／字幕台帳で重複防止し、受付と結果を区別する。汎用受付テーブルは設けない。HTTP入力・エラー・ページングは§17。

<a id="d-15-9"></a>

### 15.9 UIインタラクション・検証基盤の設計境界

SSEは共通通知関数・領域dirty集合・分類別集約・領域の操作中フラグ・要求世代を基本とする。Playwright／axe-coreは作業群P2の比較着手時に開発用として固定し、製品起動の依存にしない。WCAG 2.2（参考）の自動・手動確認は維持する。

恒久的な表示・操作契約はUI正本§5.4.1〜2、§5.6、§6.2.1、§6.3.1、§6.4.1、§6.5.1、§6.7、§8.1.2、§13.7、§14.4〜5を正とする。以下は実装責務の分離であり、DBスキーマ・API・設定レジストリ・業務状態・主要画面を追加／変更しない。

- Web表示用の共通変換器に状態種別と既存状態・鮮度・時刻根拠を渡し、ラベル・意味色・記号・動き・表示時刻を一元化する。業務サービスや集計結果の更新を行わない。既存の管理ID、成果物版、ログ世代／安定位置と部品種別をテンプレートの安定識別に使用する。表示名や行番号は同一性の根拠にしない。
- ブラウザ側は操作中の領域を置換しない方式を優先し、詳細な復元機構は必要な場合に追加する。画面・対象・条件・要求世代、既存の設定／順序版、操作状態を管理し、送信時と反映直前に競合を検査する。適用許可された更新だけで対象別の閲覧基準・展開・フォーカスを保全する。明示操作とSSE起点の自動読取は別経路として扱い、URL・履歴と結果を同期し、自動更新では履歴を増やさない。日時の表示整形とAPIの日付境界／DBソートは分離する。
- 操作中／結果未確認はUIの状態であり、サーバーの終端状態と混同しない。§17.2・§20の現在値・業務ジョブID・設定版／順序版で照合する。応答欠落時は最後の確定値と未確認表示を保ち、危険な自動再実行や未確認の確定を禁止する。照合に必要な操作情報は当該操作の範囲で扱い、秘密・未保存入力をURLやログへ出さない。並べ替えは既存の全順序／版付き原子保存、フォームは設定レジストリによる正規化・検証・原子保存に従う。表示上の操作保護はサーバー側の不変条件の代替ではない。

[設計§15.9の検証部分](verification-catalog.md#d-15-9-verification)。

初期は少数の画面領域・共通のdirty集合・単一取得予約で十分。操作中の領域を更新対象から除外し、既存HTTP部分取得を再利用する。失敗時は有限間隔の再試行と新通知を同じ予約へ集約し、即時無限ループを避ける。Web更新はSSE（1タブ1接続）による領域別変更通知・上限付きdirty集合等の最小実装を標準とし、必要な自動部分取得をsingle-flight（タブごとに同時1件、完了後dirty対象を取得）で制御する。取得開始時のURL・対象キー・操作世代と応答時の値が一致し、操作／選択／保存が終了している場合だけ必要領域を置換する。非表示時は全自動取得、操作中は該当領域を延期し、設定フォームは自動置換しない。失敗で最終成功時刻を更新せずstale表示を維持する。共通シェルは1440／1024pxと高DPI相当の853／683／512 CSS pxで代表3画面を確認する（実DPIの確認とは区別）。

<a id="d-17"></a>

## HTTP固定契約・標準API案 — MUST / DESIGN

> 参照体系：設計（D）。以下の本文・表・具体例の拘束力は明示分類と共通契約に従う。

### 17. HTTP・CLI契約

CLIと限定復旧・実効値・診断JSONの固定契約は [Windows仕様](windows-spec.md#d-17-cli)・[診断JSON](windows-spec.md#d-17-3)。HTTP側の詳細は [本書の続き](#d-17-http)。

**MUST／DESIGN**：公開操作の意味・固定URL／CLI・明示固定JSON・安全条件はMUST。初期未公開の応答詳細・内部ルート・付加メタデータは等価に簡素化可。

初期十分条件：固定公開操作と安全・結果の意味を維持し、内部応答やエラー細分化はFastAPI標準機能を優先。設定CLIは共通モデルを呼ぶ薄い入口とし、OS既定エディタ起動専用コマンドは初期対象外（要求§11.8.3）。

初期JSON詳細・内部ルート・補助メタデータ・エラー細分化はDESIGNの基準案。固定の主要URL、業務操作と結果の意味、安全性、設定版、`status --json` と `diagnose --json` の固定最小契約はMUST。FastAPIとSQLAlchemyの標準機能を優先し、汎用RPC、独自レスポンス統一・エラー変換基盤は不要。未公開の詳細を簡素化した場合はUI/CLIと正本を同時に合わせる。

要求§1.3に従い、主要URL・/api/v1・業務操作・内部CLI・設定・安全性・診断JSONの明示固定契約を維持する。初期未公開の個別JSON構造・エラー細分化・補助メタデータは基準案であり、UI/CLIと同時に単純化してよい。初期完成時に実コードと正本を同期する。以下のAPI表・§17.1〜17.2は業務操作と安全性・固定値・結果の意味を維持するための基準案であり、補助メタデータや内部モデル・部分更新ルートをそのまま実装する義務はない。§17.3の明示固定診断JSONは例外として維持する。UI・CLI・公開APIは同一業務サービスを呼び、APIのための独立業務実装を作らない。

ループバックの同一オリジンのみを基本とする。変更操作はCSRFとOrigin／Host検証を行い、GETは参照のみ。例外経路は設けない。レスポンスはJSONまたは日本語HTML。認証情報・生ログ・動画や字幕ファイル本体は返さない。

| 操作                                                                              | 入力・主要出力                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| --------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| GET /api/v1/health                                                                | 要求§14.5の生存・`ready`・停止状態・録画三値（`recording_active`/`recording_count`。停止確認用の稼働判定を維持）・Webの受信中件数 `receiving_count` と受信中が0件のときの処理表示 `recording_activity_label`（該当なしはnull）・後処理実行有無（`processing_active`/`processing_label`。字幕・拡張ASSに加え、配信者プロファイルの声の処理を含む）・保守予約（`maintenance_pending`/`maintenance_kind`）・ハートビート状態（`heartbeat_state`）・トレイ通知用の直近通知（`notices`、[トレイ仕様](tray-spec.md)）・`refresh_slow_ms`・`streamlink_warning_services`・`features`。必須基盤不良／停止中は503、劣化のみは200。停止時は同期処理の受付終了後もDB・録画排他を待たず、`stopping=true`、`ready=false`、録画・後処理の稼働は確認不能の `null` を返す。 |
| GET /api/v1/system                                                                | `as_of`、`instance_id`、`uptime_seconds`、`media_root_ready`、`scheduler_disabled`、`streamlink`、`ffmpeg`、`twitcasting_credentials`、`monitor`、`speech_device`、`speech_model` のシステム要約を返す。 |
| GET /api/v1/diagnose                                                              | 読取専用のシステム診断 JSON（`maintenance.diagnose` と同契約）を返す。 |
| GET /api/v1/dashboard                                                             | 内部保存済みKPI、容量、直近セッション、取得時点 `as_of`。警告期間のクエリは付けない。                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| GET／POST /api/v1/streamers、PATCH／DELETE /api/v1/streamers/{id}                 | ID・サービス・表示名・監視／自動録画。正式登録行のみ一覧対象。GETは `order_mode`、`order_revision`、`items` を返す。POSTの識別子は `identifier`（IDまたは許可URL）。`monitoring_enabled` と `recording_enabled` を省略したときはどちらもtrue。未登録・論理削除済みの既存IDを再利用。POST応答の `reactivated` は論理削除済みの配信者を再有効化した場合のみtrue。PATCHは表示名・2設定だけを受け、監視OFF時の自動録画単独変更を拒否し、両設定同時変更は最終値で検証、未送信は既存値保持。DELETEは画面で確認する。                                                                                                                                               |
| POST /api/v1/streamers/{id}/check                                                 | 登録済み配信者の状態をその場で確認し、`state` と `reason` を返す。不存在は404。                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| PUT /api/v1/streamers/order                                                       | 本文は `ordered_ids` と `revision` だけ。不正集合422、競合409、保存後の `order_revision`。                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| PUT /api/v1/streamers/order-mode                                                  | 本文は `mode`（`default`/`custom`）、`revision`、`config_revision`。並びの版と設定ファイルの内容ハッシュが両方一致したときだけ `web.streamer_order_mode` を保存する。                                                                                                                                                                                                                                                                                                                                                                                                             |
| GET /api/v1/sessions、/api/v1/sessions/{id}                                       | `GET /api/v1/sessions` は `page`・`page_size`（`size`）・`platform`・`mode` による一覧取得（配信者・日時・状態・「問題あり」（`need=attention`）の絞り込みは HTML `/recordings` が提供）。`active` の各行は従来の録画稼働 `recording` に加え、受信中 `receiving`、録画処理の段階 `recording_phase` と表示名 `recording_label`、全体の受信待ち（`waiting_data`）では最終書込、映像・音声の受信待ち（`waiting_video`・`waiting_audio`）では該当側の最終受信のUTC時刻 `stalled_since`（それ以外はnull）を返す。`/api/v1/sessions/{id}` は録画セッション単位の集計とセグメント（コメントSRT・音声SRT・単一ASSの状態・実ファイル名・失敗／保留／部分結果理由）・欠損、配信と取得の各時刻を返す。 |
| POST /api/v1/sessions/{id}/retitle                                                | 録画開始時に無題だった確定セッションの動画・3種字幕ファイル名の「無題」を配信タイトルへ1回だけ置換する（CSRF必須、進行中・移行中・衝突時は409）。 |
| POST /api/v1/sessions/instant                                                     | `{url, request_id}`。許可URL検証、同一LIVE・配信ID・権限・枠を確認して共通サービスで新規録画セッションを予約する。受付と実取得を区別し操作ID／セッションID・状態・理由を返す。同一要求IDの再送は同じ結果を返し、稼働中は既存セッションへ案内、停止収束中は409。結果不明時は操作照合を行う。                                                                                                                                                                                                                                                                                       |
| GET /api/v1/sessions/instant/{request_id}                                         | 現在のインスタンスが保持する開始受付を要求IDで読み取る。404は照合できる受付なしを示す。同じ画面で結果が未確認の間は対象ごとの要求IDを保持し、同じ対象の再操作では受付と既存録画を照合する。他の対象には新しい要求を送れる。重複開始の409には案内可能な既存セッションIDを含める。                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| POST /api/v1/sessions/{id}/stop                                                   | 録画・コメント共通手動停止。明示確認、永続停止と配信単位の自動抑止、冪等な安全収束、受付と完了を区別。終了済みセッションは再活性化しない。                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| DELETE /api/v1/sessions/{id}                                                      | 明示確認（アーカイブ全体削除のみ。削除方式パラメータは設けない）。結果に操作ID・状態・理由を含める。取得未確定は409。配信終了未確認でも取得確定済みなら可。収集中・字幕処理中・復旧中・危険な操作は409。                                                                                                                                                                                                                                                                                                                                                                          |
| GET /subtitles 以下（旧字幕画面）                                                 | 2026-12-05 再設計Bで廃止し、転送せず404。字幕の状態の絞り込みは `GET /recordings` の `need`（`attention`＝文字起こし・ASSの失敗・保留・部分結果か再生成必要、両SRTの出力の失敗・保留、コメントの収集失敗・一部のみ・アクセス制限・配信変更・同期不能、または録画の保留／`active`＝文字起こし・ASSの処理中・待機中かコメント収集中）と字幕3種（コメ・音声・ASS。コメはコメントの処理状態でSRTの出力状態ではない）の列が担う。JSONの字幕一覧APIは置かない。                                                                                                                                                                                                                                                                                                                                                                            |
| GET /recordings/{session_id}/timeline、GET /partials/timeline/{session_id} | 録画詳細のタイムライン。`seg`（省略＝最初の有効区間、`all`＝全体のコメント、別の録画の区間・不存在は404）。区間では既定はDBのコメント・確定発話・欠損の統合表示で、`kind`（`all`／`comment`／`speech`／`gap`）、`tag`（発話の要確認・サンプル／話者タグおよびコメント状態タグ、`kind` とのAND条件）、`q`、`page`、プレビュー用 `sync_offset_ms`・`use_timeline_shifts`。`view=extended` は所有確認済みの公開済み拡張ASSを読み取り専用で解析して表示し（発話行の試聴は [拡張ASS設計](extended-ass-design.md) のイベント試聴API）、`kind`（`all`／`comment`／`speech`／`gap`）、`speaker`（`all`／`target`／`target_sample`／`target_candidate`／`other`／`S0x`／`unknown`）、`tag`（処理・話者品質・要確認・コメントの各種タグ、`kind`・`speaker` とのAND条件）、`q`、`page`（補正プレビューは適用しない）。部分更新 `/partials/timeline/{session_id}?seg={segment_id}` は `part`（なし・`rows`＝時系列の行／`status`＝状態チップ・公開版の概要・選択復元用の情報／`steps`＝仕上げるの手順／`read`＝読むの右列／`sync`＝同期の根拠／`ext`＝作業パネルの公開版・信頼度の内訳・生成操作・最新試行／`cands`＝候補抽出結果／`voice`＝声のプロファイル・混線検査状況／`out`＝出力）。プレビューはファイルと保存値を変えない。不正な指定は422、不存在は404。                                                                                                                                                                                                                                                                                                                                                                                                                                |
| （同上）`seg=all`、または有効区間の無いセッション                                 | セッション原文。`order=asc/desc`、本文、投稿者、日付、ページ。相対時刻と補正は出さない。不正なセッションIDや不存在は404。区間を指定しない部分更新で `rows` 以外の `part`（`status` など）は、取得の失敗と区別するため空の本文（200）を返す。                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| GET /search、GET /partials/search                                                 | コメント本文と発話本文の横断検索。種別（`all`／`comment`／`speech`）、投稿者、サービス、配信者（`サービス/ID` の選択）、日付、`order`、ページ。音声の投稿者は配信者の登録表示名と account。                                                                                                                                                                                                                                                                                                                                                                                       |
| POST /api/v1/segments/{segment_id}/comment-srt、POST /api/v1/segments/{segment_id}/speech-srt | 収束済みの指定区間について、管理画面からSRTを動画と同じフォルダに出力する。 |
| DELETE /api/v1/segments/{segment_id}/comment-srt、DELETE /api/v1/segments/{segment_id}/speech-srt | 指定区間・種別の出力を削除する。JSONは確認画面の `generation`（小文字16進64桁）のみ。成功時は `segment_id`、`export_state=unexported`、`removed`（既に不在ならfalse）を返す。区間なしは404、入力不正は422、世代変更・所有不明・競合・削除不能は409。 |
| POST /api/v1/segments/{segment_id}/comment-sync | 任意の `sync_offset_ms`・`use_timeline_shifts` と期待値 `expected_sync_offset_ms`・`expected_use_timeline_shifts` を受け付ける。期待値が違う場合または同一セッションで拡張ASSが処理中の場合は409。補正の保存結果を `saved`、対象区間のコメントSRTを更新した場合は結果を `srt_state`、他区間で更新に失敗・保留した場合は区間IDを `sibling_failures` 配列に返す。応答喪失、5xx、成功本文の欠落時は保存結果を未確認とする。競合時も含め、同じ区間の保存処理が終わり最新の保存値を取得するまで再保存を抑止し、入力は保持する。 |
| GET /api/v1/speech                                                                | 配信者・サービス・セッション・状態・ページ。キュー集計、媒体・音声最新試行／正常版・ASS状態、操作可否。画面は録画一覧・録画詳細の「区間と成果物」表・システムの音声字幕のキューが同じ状態を表示する。                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| POST /api/v1/segments/{segment_id}/speech                                         | 個別再生成。受付／拒否理由・現行試行状態を返す。収集未収束・重複／削除中／未確定・当該区間の拡張ASS（`pending` / `running`）との競合は409。不存在は404。                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| POST /api/v1/speech/retry-failed                                                  | 全セッションの有効な失敗音声を確認後に一括再試行。受付件数 `queued`・拒否件数 `skipped` を返し、拒否があれば `reason` に理由をまとめる。                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| POST /api/v1/segments/{segment_id}/ass                                            | 単一ASS生成・再生成（2026-12-09 利用者決定で一本化）。空本文または `mode: "standard"` で標準ASS（フォールバック）を再生成し、`speech_generation` と `samples`（録画全体で選んだ `segment_id`・`cue_id`・`speech_generation`。対象区間だけなら `cue_ids`）指定で拡張ASSを生成する（`allow_partial_overwrite`・`all_segments` 可）。区間単位の自動選択は `mode: "extended"`・`speech_generation`・[`auto_select`](extended-ass-design.md#extended-ass-http) を指定する。収集未収束・削除中・競合・不適格・拡張ASS公開中の標準上書きは409。受付と結果を分ける。 |
| DELETE /api/v1/segments/{segment_id}/ass                                          | 公開済み拡張ASSを削除し、標準ASS（フォールバック）を `{stem}.ass` へ再生成して戻す。CSRFと確認時の公開世代（`generation`）が必須。待機中・生成中・所有や世代の不一致・未公開は409。[削除契約](extended-ass-design.md#extended-ass-http)を参照。 |
| POST /api/v1/segments/{segment_id}/speech/cancel、POST /api/v1/segments/{segment_id}/ass/cancel | 本文なし。CSRF必須の変更操作。待機中の取消・処理中の中止を受け付け、`segment_id`・`cancelling`・`state`（指定区間の最新状態）を返す。対象が終了済みなら `cancelling: false`。不存在・無効な区間は404、アーカイブ削除中（音声は収集未収束も）は409。意味は[音声の取消・中止](subtitle-spec.md#speech-cancel)と[拡張ASSの取消・中止](extended-ass-spec.md#extended-ass-cancel)。 |
| GET /api/v1/segments/{segment_id}/speech-cues/{cue_id}/preview、GET /api/v1/segments/{segment_id}/ass/events/{event_id}/preview | 確定発話 cue または公開済み拡張ASSに実在する発話イベントの短いWAV試聴（所有・世代照合必須、`Accept-Ranges: none`・`no-store`）。 |
| GET /api/v1/events                                                                | 初期必須SSE。UTF-8 text/event-stream、同一オリジン・読み取り専用・no-store。ready／heartbeat／変更通知、切断後の最新状態同期、上限付き通知（要求§11.1.2、Web設計のSSE実装契約）。                                                                                                                                                                                                                                                                                                                                                                                                 |
| PUT /api/v1/ui/page-size                                                          | 一覧の共通表示件数（`page_size`：1〜`web.max_page_size`）をDB（`app_state`）へ保存する（TOML既定値は変えない）。CSRF必須。URLに `page_size` が明示されているときはURLを優先し、省略時は保存値を使う。 |
| GET /api/v1/models、POST /api/v1/models/{model_name}/download                     | 許可済みモデル一覧・ランタイム・機能パック・環境診断・進行中状態を返す。POSTは個別モデルまたは `align-env` の取得・構築を202で受け付ける（空き容量・GPU対応条件を満たさない場合は422、未知名は404、未許可は409）。 |
| GET /api/v1/setup/status、POST /api/v1/setup/prepare、POST /api/v1/setup/cancel   | AI機能準備（機能パック・ランタイム・モデル）の状態取得、パック／部品の一括準備投入（202、初回同意 `record_consent` の運用TOML反映と、投入前の `previous_config_revision`・投入後の `config_revision` 返却を含む。画面は保持版が `previous_config_revision` と一致するときだけ新しい版を採用する。自動待機中の同じ部品を手動投入すると手動へ格上げして録画中でも先に実行し、新規受付0件は別文言で返す）、実行中・待機中の安全中止（CSRF必須）。 |
| GET／PUT /api/v1/settings                                                         | `GET` は `revision`（内容ハッシュ文字列）・`values`・`effective` を返す（主要19キーの型・範囲・既定値・反映時期メタデータは `settings_meta.py` から `/settings` HTML描画で供給）。`PUT` の編集対象は要求§11.8の主要19キーだけ（高度設定は拒否）で、値と版を検証して原子的に反映する。共通保存期限 `archive_retention_days`、固定Webポート、録画ルート、`paths.backup_dir`、`speech_language`、`speech_device`、`auto_overlap_check`、`setup.auto_prepare_policy`、`setup.pause_during_recording`、通知4キー等を含む。動作中のポート変更は次回起動から反映。 |
| GET／POST /api/v1/instagram/login | [有効化後](verification.md#instagram-preparation)の通常環境だけに登録する。GETは状態・版・期限・保存有無とログアウト可否、POSTは現行版での `start`（`username`・`password`）、`verify`（同じ手続きの `code`）、`cancel`、`logout`。認証中は取消だけを受け付ける。開始より先に届いた現行版の取消も版を更新し、後着の開始を拒否する。取消の台帳保存に失敗した場合は503を返す。`revoke_failed` の間は送信を停止し、同じ世代の台帳を解除する `cancel` だけを受け付ける。旧版や再送は409。認証情報・セッション・端末情報・視聴者IDは返さない。 |
| GET／POST /api/v1/instagram/trial | [専用Web](settings-spec.md#r-11-8-3)のみ。GETは試験種別（`auth_only` が真の場合、`record_once` が偽なら実認証のみ、真なら認証または専用セッションの復元後に対象の照会と単発録画を行う）と状態・対象・期限・版を返す。POSTは現行の版と操作を照合する。ローカル試験は登録済みホスト、ホストID、視聴者ID、明示確認を伴う発行と取消に対応し、試験入力のある環境では開始、二段階認証、追加認証後の再認証にも対応する。実認証単独の発行は許可済みの登録ホストと明示確認が必須。`username` と `password` は両方指定時のみ[一括保存](settings-spec.md#r-11-8-3)し、両方省略時は保存済みの組を使う。発行だけでは外部送信せず、返した版での開始要求を必要とする。`viewer_id` を含む旧発行要求は拒否し、自動取得したIDを返さない。開始と同一手続きの確認コード各1回に限定し、再認証を拒否する。終了後は `authenticated`（ID取得・Web用Cookieあり）、`cookies_missing`（ID取得・Cookie不足）、`challenge`（追加承認が必要）または停止理由を示す。認証中（`authenticating`）のPOSTは開始時の版で取消だけを受け付ける。旧版・再送・対象不一致は409。不正なコード形式は422。台帳の一時的な照会失敗は `unavailable` として返す。状態の再取得と現行版での取消を受け付ける。取消の台帳保存に失敗したときは503を返し、状態（`revoke_failed`）を再取得した版で取消を再試行できる。対象や台帳の読取中に閉鎖・回収が進んだ場合は応答作成時に再確認する。サービスの閉鎖中（`reclaiming`）と閉鎖後（`stopped`）は各段階で版を切り替え、新たな許可を発行せずPOSTを409で拒否する。秘密・任意の通信先・上限変更を応答や試験設定に含めない。[単発録画専用起動](verification.md#instagram-preparation)に限り発行にも `record_once: true` を必須とし、録画結果に `sample_saved`・`sample_failed`・`sample_offline` を使用する。 認証診断専用起動に限り発行に `diagnose: true` を必須とする。応答に `diagnostic`（最後の応答段階 `stage`、その本文の解析可否 `parsed`、累積した照合番号候補 `number`・番号照合 `matching`・承認待ち `approval`・二段階 `two_step`・コード入力 `code` の各兆候）と専用セッション保存確認 `session_saved` を加える。兆候は参考情報とし、認証判定や追加送信に使わない。番号・生応答を保存・表示しない。 別アカウント専用起動は状態に `fresh: true` を付け、発行時に `fresh: true` と `diagnose: true` を必須、資格情報の指定を禁止する。この場合だけ `start` で `username` と `password` の両方を必要とし保存しない。`diagnostic` に承認確認・通知状態の参照、二段階認証の入口種別、Bloksの画面情報、短い数字の表示項目、解析範囲の超過を真偽値で追加する。 保存済みセッション専用起動は状態に `reuse: true` と `sample_stage`（`idle`、`session`、`profile`、`broadcast`、`detail`、`recording`）を付ける。発行に `record_once: true` と `reuse: true` を必須とし、資格情報と確認コードの受付・再認証を禁止する。 継続許可の専用起動のみ状態に `manual: true`、専用セッションの保存状態 `session_saved` と次回までの残り秒 `retry_after` を返し、発行にはさらに `manual: true` を必須とする。各回の終了と解放を確認し、待機時間が満了した後に新しい版で発行できる。再表示・時間経過だけで配信を照会しない。詳細確認を許可した単発起動だけ `sample_checks` に各照会のHTTP結果、応答の固定分類、必要項目の充足状況を返す。公開判定の診断を許可した起動では、配信情報と配信詳細で照合した公開範囲の各項目を `access` に固定分類で返す。制限なし・公開・制限あり・形式不明を区別し、未解釈の値や応答本文を返さない。配信ID、視聴者ID、媒体URL、応答本文は含めない。 |
| PUT／DELETE /api/v1/credentials/{ref}                                             | 通常の固定4参照名（ツイキャス Client ID/Secret・Euler APIキー・HFトークン）または[専用試験参照名](settings-spec.md#r-11-8-3)の書込専用登録・更新（`PUT {"value": ...}`）および削除（`DELETE`）。実値は返さず設定状態と `restart_required` を返す（CSRF必須、環境変数上書き中は409）。 |
| GET /api/v1/credentials/{ref}/state | 同じ参照名の処理中の書き込みを待ち、通常の固定4参照名または[専用試験参照名](settings-spec.md#r-11-8-3)の `ref` と現在の `state`（`stored`・`unset`・`unreadable`・`environment`）だけを返す。実値は返さない。変更結果が不明な場合は照合できるまで同じ項目の変更を止める。ファイル置換後に読み戻せなかった項目は、再読込が成功するまで旧状態を返さず503とする。現在の状態だけで直前の操作の成否を断定しない。 |
| POST /api/v1/settings/recording-root/browse                                       | 保存先フォルダ（`paths.recording_root`・`paths.backup_dir`）の選択。本文は空、または現在値を示す `initial` だけ（開始位置のヒント）。選択した絶対パス、または取消を返す。設定は保存しない。同時に一つ。CSRF必須。 |
| GET /、/streamers、/recordings、/search、/system、/settings                       | 指定順の日本語主要画面（ログは `/system/logs`）。`/logs`・`/subtitles` 以下（`/subtitles/search` を含む）は転送せず404。録画詳細の概要とタイムラインでSRT等を扱う。`/comments`、`/speech`、`/speech/cues` は404とする。                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| GET /system/logs（クエリと同画面の詳細）                                          | 時間・重要度・ソース・出力元・本文・実在相関IDの絞り込み。件数・新しい順・ページ・取得状態（切替、取得不能、未解析）と秘匿済み詳細。`app.log` と `tray.log` の現行・世代、およびセッション欠損・音声認識失敗（拡張ASSの失敗を含む）・コメント字幕失敗を一つの時刻降順で読む。確認できた時刻範囲と読取済みファイル名は出さない。ログの任意パス入力は受け付けない。                                                                                                                                                                                                                                        |

入力不正は共通詳細契約の400／422、オリジン等の拒否は403、対象不存在は404、現在の状態に対して操作不可は409、読み取りや保存失敗は説明と実際の状態を返す。UIでは安全に再試行できる範囲を示す。

タイムラインの試聴と拡張ASS生成の経路は [拡張ASSのHTTP契約](extended-ass-design.md#extended-ass-http) を正とする。

<a id="d-17-http"></a>

## HTTP読取・操作状態・共通詳細 — MUST / DESIGN

> 参照体系：設計（D）。以下の本文・表・具体例の拘束力は明示分類と共通契約に従う。

- 部分更新は現在の検索条件・ページ・対象キーに対応する保存済みデータと取得時点、取得不能／古い状態を返す。クライアント側で要求世代と対象キーを照合し、古い応答を反映しない。設定保存は現行の版検証を維持する。SSEおよび部分取得GETは外部監視・状態変更を行わない。
- セッション詳細では試行ID・結果、壁時計範囲、確定媒体長、欠損境界の根拠、削除操作IDと保留／部分失敗を必要に応じ返す。システム状態の照合結果は正常総数・確認総数・異常分類・未確認と表示上限を区別する。 `issue_counts` の `content_mismatch` はSRTの内容不一致を、`unconfirmed_counts` は確認不能の内訳（`changed`・`offline`・`source_unknown`・`unknown`）を示す。セッション削除はアーカイブ全体とする。

- HTTP防御は要求§13.2.1の共通ヘッダー・CSP・自動エスケープを成功／失敗応答とも適用。GETは副作用なし。設定保存は設定版を比較し、未知・秘密キーを拒否し全値を原子的に検証・保存。削除範囲拡大は確認を必須とする。並べ替えの専用版は設定版・監視状態と独立し、保存済みの順を返す。セッション詳細には現行§7の基本収集統計・制限停止理由・要求／実品質・Streamlink試行診断を含める。

<a id="d-17-2"></a>

### 17.2 共通詳細契約（全管理API）

要求§13.2.2を具体化する。既存のループバック・Origin/Host/CSRF・設定版／順序版を保持する。例外経路は設けない。

| 項目   | 契約                                                                                                                                                                                                                                                                                                                                                                                            |
| ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 入力   | JSONはUTF-8、Content-Typeを検証。変更本文は最大1 MiB（ストリーム読取でも超過を拒否）、クエリ全体8 KiB。検索文字列は画面種別に応じ上限（配信者・録画は100文字、タイムライン・検索・ログは200文字）で正規化。IDは配信者が正整数（最大10桁）、セッション・プロファイル・サンプル・実行IDが32桁小文字16進、区間IDが `[A-Za-z0-9_-]{8,65}`。未知キー／不正型・非有限値・重複JSONキーを拒否。設定値はTOMLと§11.8の専用定義を優先し、順序一覧が本文上限に収まらない場合は明示拒否して部分保存しない。 |
| ページ | 一覧の既定page=1、page_sizeは `web.default_page_size`（初期100）、許容1〜`web.max_page_size`（初期200、固定安全上限200）。正整数、超過・負値・offsetの安全範囲外は422。`GET /api/v1/sessions` 等は `total/page/page_size/has_next/as_of`（`GET /api/v1/speech` は `as_of/summary/total/items`）を返す。範囲外ページは空結果（0件とは別）、UIは現在の絞り込みを維持し有効ページへ戻れる。 |
| 日付   | 表示タイムゾーンのYYYY-MM-DDを厳密解釈。開始日0時以上、終了日の翌日0時未満をUTCへ変換する。DSTで境界が曖昧／存在しない場合は明示的な境界規則（最初の有効時刻）を使用し、日付自体が存在しない場合は422。start>end、不正日付は422。画面の日付は `YYYY/MM/DD`、ログの日時は `YYYY/MM/DD HH:MM:SS` と表記する。`YYYY-MM-DD` と `YYYY-MM-DDTHH:MM`、秒付きも同じ境界として受ける。ログは日付だけなら日境界、時刻付きの終了はその分または秒の終わり未満とする。                                                                                                                                                               |
| ソート | コメント・発話は既定のasc/descと時刻＋ID、履歴はセッション時刻降順＋ID降順、ログは記録時刻降順＋安定位置、音声一覧はジョブ作成時刻降順＋ID降順。配信者は既定／カスタム順契約。各画面の既存固定順・検索条件は変更しない。未対応キー・orderを拒否しSQL断片を受け取らない。                                                                                                                        |
| エラー | JSON `{ "error": { "code": "VALIDATION_ERROR", "message": "日本語説明", "fields": { "field": "理由" } } }`。fieldsは必要時、秘密は除去。応答JSONに相関IDは含めない。400構文不正、403防御拒否、404不存在、409状態／版競合、413本文超過、415形式不正、422検証不正、503必須基盤・一時利用不能。成功は200／201、非同期受付202、処理結果は別途取得。HTMLも同じ分類を表示。                           |
| 冪等性 | 同期更新は一意制約・設定版／順序版により競合を検出。非同期は対象と業務ジョブの状態・削除台帳で重複実行を防ぐ。結果不明時は現在値と業務状態を再取得し、危険な再実行をしない。汎用Idempotency-Keyの必須化・詳細失効管理は不要。                                                                                                                                                                   |

非同期操作はqueued／running／completed／partial／failed／cancelled／interrupted等の業務状態を使用する。受付は業務ジョブ／操作ID・状態・確認先を返し、既存業務APIから結果を確認する。同期操作は200／201で確定結果を返す。

| 操作                                  | 契約                                                                                                                                                                             |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| POST /api/v1/storage/reconcile        | 202、単一照合受付。実行中なら現在の実行状態を返す。対象は管理中の保存先（任意パス指定不可）。                                                                                    |
| GET /api/v1/storage/reconcile/latest  | 最新実行・最新結果（未実施ならnull）。確認対象数、確認済み数、分類別件数と表示上限付き異常明細を返す。管理範囲内の `file` は照合ルートからの相対パス。過去結果の永続保持は不要。 |
| POST /api/v1/storage/reconcile/cancel | Webはクエリ `?run_id=<32桁hex>` を付け、対象実行を照合する。終了済み・別の実行IDの場合は `cancelling: false` と最新結果を返す。ID省略時は現在実行を対象とする。                     |
| POST /api/v1/storage/migrations        | 202、保存先の移行（要求§10.5.2）の単一実行受付。実行中なら現在の実行状態を返す。保存先が使用不可なら409。移行先は現在の保存先（任意パス指定不可）。 |
| GET /api/v1/storage/migrations/latest  | `result`（最新実行、未実施ならnull。状態・理由・対象件数・移行件数・飛ばした件数と理由・容量）と `pending`（旧保存先にある確定済み録画の件数）。 |
| POST /api/v1/storage/migrations/cancel | クエリ `?run_id=<32桁hex>` を付けて中止を受け付け、処理中の録画を終えてから止める。終了済み・別IDなら `cancelling: false` と最新結果を返す。 |
| POST /api/v1/backups                   | 201、DBのバックアップを今すぐ作る（[保全仕様](storage-spec.md#r-15-2-1-restore)）。停止中・復元の要求中・復元未完了・作成中は409。結果は `state`（`ok`／`failed`）・`at`・`name`／`reason`。 |
| POST /api/v1/backups/restore           | 202、本文は `{"name": "<一覧のファイル名>", "selection": "<一覧で受け取った照合値>"}`。表示時の設定版・保存先・ファイル実体と一致する候補の復元要求を保存する。入力不正・復元できない形式は422、候補不在は404。選択後の変更、停止中・移行中・復元要求済み・復元未完了は409。 |
| DELETE /api/v1/backups/restore         | 実行前の復元の要求を取り消す。`{"cancelled": bool}`。 |

録画一覧のセッション別集計は従来の確定欠損総数 `gap_count` を維持し、`recording_gap`・`comment_gap`・`has_shift` で対象別の確定欠損と時間の飛びの有無を示す。一覧と詳細の `recording_failed` は録画失敗の表示判定であり、保存済みの録画状態は変更しない。

録画詳細の取得では削除状態を `archive.state` で示す。対象のDB行が消えた後も削除台帳の確定結果があれば `deleted: true` を返し、削除処理が未確定なら `archive.state: "incomplete"` とする。履歴と詳細の部分更新にも確認済みの結果を反映する。

登録POSTは `platform`、`identifier`（IDまたは許可URL）、任意`display_name`。`monitoring_enabled` と `recording_enabled` は省略時true。PATCHは表示名・2設定のみ（platform／identifier／正規IDは422）。重複有効行409、論理削除行の再有効化は同じDB IDを返す。採用実証で確定した検証プロファイルを使用する。通常起動の `/docs` と `/openapi.json` は常時ローカル公開（§15.10）。ReDocは初期対象外、不要なOAuth補助ルートは無効化する。`/docs` のローカル Swagger UI 表示に必要な最小 CSP 例外（`img-src 'self' data:; style-src 'self' 'unsafe-inline'`）のみ `/docs` 限定で許可し、通常画面・API には厳格 CSP を維持する。

<a id="u-5-4"></a>

### 5.4 自動更新と表示の鮮度

SSEは1タブ1接続、共通の変更領域通知とHTTP部分取得を基本とする。領域別dirty・操作中フラグ・要求世代で操作保護と再同期を共通化する。専用DOM復元やイベント再送基盤を作らず、既存の更新分類・鮮度・旧応答拒否を維持する。

初期は領域別の小さな変更通知と既存HTTP部分取得、上限付きdirty集合・single-flight・操作中延期・要求世代照合で十分。汎用イベントバス・DOM復元エンジン・永続イベント再送・定常ポーリング併設は不要。再同期・無応答・鮮度・操作保護の固定契約は維持する。更新間隔は集約の目標で厳密な性能合格ゲートではない。

共通シェルに表示の一時停止／再開は置かない。タブが表示されていて操作保護に当たらない間は、SSEによる自動表示取得・適用、経過時間の自動描画、継続パルスを続ける。手動操作の確認済み結果・エラーは即時提示し、入力を保護する。表示更新はバックエンドの監視・録画・コメント・字幕・外部予算とQtの状態監視を止めない。OSの動き抑制は別途尊重し、永続設定キーやSSE有効／無効設定は追加しない。鮮度喪失時は最終成功時刻を明示し、最新状態と誤認させない。

SSEを標準とし、ブラウザ標準EventSourceの1タブ1接続で変更を受信する。共通更新スケジューラは通知対象・分類・期限を管理し、自動部分取得をタブごとにsingle-flight（同時1件、SSE接続と明示操作は別）とする。取得中の通知はdirtyとして集約し、完了後に必要な取得だけ予約する。取得開始時のURL・対象・操作世代と適用時の値を照合し、設定変更や操作開始後の古い応答は破棄する。操作完了まで該当領域の更新を延期し、独立領域は継続する。時間だけで解除しない。テキスト選択・非表示・設定画面の編集値は保護する。失敗時は前回表示・最終成功時刻を維持しstaleを明示する。変更通知は即時取得を予約し、通知外追従は要求§11.1.2に従う。

初期の実用的な標準方式：検索・ページ送りは標準GETフォーム、設定入力・ドラッグ・詳細展開中は該当領域の自動更新を停止／延期、不要なDOM置換を避け、標準HTMLのフォーカス・dialogを優先する。古い応答は要求世代・対象キーで破棄し、保存中の入力・確定値・対象を保護する。詳細状態を復元する汎用エンジンより、状態を破壊しない単純な方式を選ぶ。詳細な相対スクロール復元等は必要性に応じ、業務・安全・確定デザイン・6画面と2段階の選択契約は維持する。

[利用者への鮮度表示と操作保護](design-system.md#u-5-4-display)。

操作開始後に届いた自動部分取得応答は、送信時に安全であっても適用直前に再判定する。検索条件・ページ・対象ID・設定保存版が変わった場合は旧応答を適用しない。設定入力中の値と選択カテゴリ、未保存状態を保全し、エラー時は入力を戻さず訂正を可能にする。非表示／操作による延期中は取得時刻を進めず、復帰時は現在条件を一度同期し、同期中の通知はdirtyとして後続取得する。SSEの初回接続・再接続・タブ復帰でも最新状態を再取得する。切断・取得失敗・無応答で落とした鮮度は、その再同期が成功するまで回復しない。サーバが描いた確認済みの録画状態と表示時点は、再取得の開始だけでは未確認や古い情報に替えない。危険操作の実行時は従来のサーバ側再照合を必ず行う。再同期失敗は同期失敗の表示を保ち、確認済み状態を回復するまでパルスを再開しない。失敗時にはdirtyを保持し、接続・取得の重複を避けて再試行する。heartbeatは取得時刻を進めない。取得失敗や録画状態不明は、最後に確認した状態とその鮮度を示し、古い状態で録画マークを巻き戻さない。

[画面固有の欠損・時刻表示](ui-spec.md#u-5-4-screen)。

初期は復元より非置換を優先する。設定フォーム・編集中の値は自動置換対象から除外し、ダイアログ・ドラッグ・ログ詳細閲覧中は関連更新を延期する。ダッシュボードはKPI／稼働領域、配信者一覧は安定IDの行または操作保護された一覧領域、録画履歴と録画詳細（概要・タイムライン・全体のコメント）、横断検索は閲覧を妨げない必要領域、システム状態は診断領域を更新する。設定・検索・確定操作の古い応答は適用直前に拒否する。標準HTML・部分HTML・EventSource・最小JSで成立すれば十分で、汎用UI状態復元フレームワークは不要。

動的HTML・部分更新・API・SSEのno-storeを維持し、非機密の静的CSS/JS/フォントのみ版管理されたキャッシュを許可する。IPv4既定URLを使用し、実ブラウザで遷移・更新時の通信と描画を確認する。

#### 更新分類と画面別の適用

設定以外の主要画面と、録画詳細の概要・タイムライン・全体のコメント、横断検索をHTML断片の部分更新に接続する。システム状態ではテレメトリ領域だけを更新し、保護・復元等の操作フォームを保持する。設定はフォームを保持し、選択タブと未保存入力に触れずモデル行だけを更新する。モデル取得の明示操作は即時に対象行と操作結果を反映し、完了はSSEを受けて追従する。ヘッダーのヘルス取得とモデルの状態取得も、HTML断片と同じ自動更新のsingle-flight・非表示・操作世代照合を使う。

全画面共通ヘッダー／ロゴ／ファビコンは確認済み状態変化を即時反映する。鮮度喪失時は前回表示時点を明示し、既存の不明表現を維持する。既存SSEとHTTP部分取得で録画・後処理・ヘルス状態を同期し、初回／再接続は最新状態を再取得する。無応答・鮮度失効時はロゴのパルスを停止し不明を明示する。状態が変化したときのみ固定DOMのクラス／属性とfaviconの同一オリジンURLを更新する。外部CSS／JSを使い、CSPを緩和しない。設定フォームは自動置換しない。他タブ保存は設定版の変化を通知し未保存値を保護する。録画・配信・推論処理経過は最新かつ稼働中と確認できる場合にブラウザ側1秒で描画し、API要求は追加しない。終了済みのコメント・確定字幕本文は実際の変更／明示再取得時のみ更新する。処理進捗等は取得可能な既存項目のみで、新しい計測機能を要求しない。

初期の標準は意味のある領域単位の部分更新とする。KPI群、録画中一覧、録画一覧・タイムライン、診断セクション、ログ一覧を必要な時だけ更新してよい。配信者一覧は操作中でない行または操作保護された一覧領域、設定は共通状態とモデル行のみ（入力フォームは非置換）。未変更DOMの全要素同一性は独立した完成条件ではない。安定対象・入力・フォーカス・選択・閲覧位置・動作中パルスを保護し、画面全体の反復置換や無変化時の不要な更新を避ける。必要ならバッジ・数値・行だけ更新する。操作応答の確認済み結果は即時反映するが、受付と完了は区別する。変更通知型に統一し、状態・数値の直接配信は初期対象外。

<a id="u-5-4-1"></a>

#### 5.4.1 安定した識別子による表示状態の復元

- 部分更新の対象領域・データ行・操作部品・詳細展開に、既存の管理IDと部品種別からなる安定した識別子を割り当てる。配信者ID（DB ID）、セッションID、セグメントID、コメントID、発話の所属成果物とcue識別子、照合実行IDと分類、ログの既存の安定位置（ファイル世代／位置等）、設定カテゴリと設定キーを利用する。表示名、行番号、並び位置、本文、同名ラベルだけでは同一対象と判定しない。DOM ID等の実装形式は任意だが、同一画面内で一意であり、同じ対象の再描画で安定すること。存在しない管理IDを新設したことにしない。
- 状態を破壊しない単純な方式で必要な結果を満たせない場合（DESIGN、専用復元エンジンは対象外）は更新前に対象領域のフォーカス、展開中の詳細、選択カテゴリ、適用済み条件、スクロール基準を記録する。スクロールは可能なら可視の安定行と表示領域内の相対位置を基準とし、ページ全体・内部スクロール領域を区別する。行の追加・削除・並び替えで単純な座標復元だけに頼らない。入力・選択・ドラッグ・ログ詳細読書等を破壊する更新は§5.4に従って延期し、再描画後の復元で代替しない。
- 更新適用直前に現在の画面、条件、対象ID、要求世代、操作状態・確定版を再照合する。適用が認められた応答だけで復元し、利用者が別の部品へ移動済みなら古いフォーカスを奪い返さない。消失した対象には同じ一覧の近傍に残る安全な操作部品、結果見出しまたは親への導線へ必要な場合だけ復帰し、同名の別対象・破壊的操作へ移さない。消失を知らせる必要がある場合は簡潔な通知を一度だけ行う。

[フォーカス契約（UI§5.4.2）](design-system.md#u-5-4-2)。

### UI§5.6：状態変換器（MUST / DESIGN）

<a id="u-5-6"></a>

#### 5.6 共通状態表示変換器

- 状態種別、既存の状態コード、観測時点・根拠、設定値、画面取得の鮮度を共通の表示変換器で解釈し、日本語ラベル・意味色・記号・動きの可否・必要な補足を共通部品へ供給する。一覧、詳細、概要、診断、ロゴ／ファビコンで同じ状態の意味を変えない。表示変換器は読取専用であり、業務状態・取得品質・録画有無・DB・設定を変更しない。ロゴ2モードと円形6モードは同じ確認済み事実から導出する別の表示投影であり、同じ内部状態に同じ表示色を強制しない。既存の録画三値・CLIライフサイクル・鮮度／所有判定を維持し、§17.2の優先順位を用いる。
- 初回監視未実施は確認中／未確認、監視停止は停止、通信失敗は確認不能として区別し、確認根拠のない初期値をOFFLINE等の確定値へ変換しない。最新の確認済み状態と前回値・取得失敗・未知コードを区別する。未知コード、欠損フィールド、未対応の状態種別でも描画を壊さず、状態不明／未確認と表示し、安全に秘匿処理された診断情報がある場合だけ確認可能にする。推測で新しい内部状態を定義しない。不存在・未配信・配信資格なしを区別できない応答は内部状態を増やさず、表示だけ「配信不可」とする。
- 代表的な既知状態・初回未確認・未知コード・古い状態・不整合入力を表示変換の確認に含め、色・文字・記号・アクセシブルネーム・動きが§5.1〜5.5に一致することを確認する。録画マークは既存のシステム全体の確認済み録画状態を参照し、画面のフィルター結果や一覧件数だけで推測しない。

### UI§6.2.1：操作結果の照合（MUST / DESIGN）

[操作結果の視覚表現](design-system.md#u-6-2)・[HTTP共通詳細](#d-17-2)。

<a id="u-6-2-1"></a>

#### 6.2.1 操作結果の確定と受付照合

変更操作には、送信前の最後の確定値、送信中、受付済み／実行中、確定成功、明示拒否／競合、部分失敗、結果未確認を区別して表現する。受付は完了ではない。保存中は対象の確定表示を維持し、保留中の値がある場合は意図した変更として区別する。成功応答または照合済み結果だけで値・順位・結果を確定し、必要なら短い遷移・行内表示・通知で対象と変更内容を示す。

- 明示拒否で当該操作の不成立が確認できた場合は最後の確定値を保ち、競合時は最新値と未保存入力を区別する。タイムアウト、切断、応答欠落、処理結果を保証しないHTTPエラーは「結果未確認」として扱い、失敗／未変更を断定しない。
- 結果未確認時は現在値・設定版・業務ジョブ／削除操作IDを再取得する。安全な同一操作のみ再送可能とし、危険な新規実行・逆操作を自動で行わない。現在値だけで当該操作の実行有無を断定せず、判断不能なら理由を表示する。
- 遅延応答は同じ対象・操作にのみ関連付け、画面切替後の別操作を上書きしない。最新の業務値を再取得する。
- 対象範囲の競合する操作は結果確認まで抑止する。他対象の独立操作は妨げない。トグル等の成功アニメーションは確認後のみとし、読み上げを含む意味的な確定表示を演出のために旧値へ逆戻りさせない。

### UI§6.7：URL・ブラウザ履歴（MUST / DESIGN）

<a id="u-6-7"></a>

#### 6.7 URL・ブラウザ履歴の状態契約

- 既存APIで許可された閲覧モード、対象ID、適用済み検索条件、時刻順／一覧ソート、ページ番号・ページサイズをURLで表現し、初期表示・再読込・共有した同一ローカルURLから同じ条件を再現する。設定カテゴリ等の画面内選択はURLフラグメント等でもよい。編集中の未保存値・秘密情報・一時的なメニュー状態はURLに含めない。配信者の永続表示順はSQLite、システム設定の正本は `config.toml` であり、URLで上書きしない。
- 明示的な検索確定・ページ送り・詳細遷移は通常のブラウザ履歴に反映する。検索条件・ソート・閲覧モードを変えたときは該当結果の先頭ページへ戻し、条件解除もフォームとURL・結果を一致させる。部分更新でも利用者が戻る／進む操作を行えば、該当履歴の条件と結果を復元する。範囲外ページは統合設計§17.2に従い条件を保持して有効ページへの導線を示す。
- <a id="u-6-7-more"></a>**ページ送り統一（MUST、2026-12-09 利用者決定）**：時系列の本文一覧（セッション原文 `/recordings/{session_id}/timeline?seg=all`、横断検索 `/search`、区間のタイムライン `/recordings/{session_id}/timeline?seg={segment_id}`、拡張ASS表示）も、録画履歴・ログと同じ共通のページ送り（`ui.pager`：既定100件、50／100／200件切替、前後・先頭・末尾・番号・10ページ以上でのページ指定）に統一し、自動無限スクロール（続き読込）は廃止する。ページ位置と表示件数はURLに保持し、詳細遷移後の「戻る」・再読込・ヒートマップからの時刻ジャンプ後の前後移動を常に再現できるようにする。
- 自動更新・表示鮮度・通知・メニュー開閉は履歴項目を増やさない。明示操作のURL反映は現在の要求世代の結果と整合させ、古い応答やキャッシュで確定値を巻き戻さない。戻る／進む・親への遷移で閲覧基準とフォーカスを§5.4.1〜2に従って復元し、必要なら保存済みデータを再取得する。未保存フォームからの離脱は§13.7に従い、取消時にURLと表示を不整合にしない。
- URLパラメータは既存の許可キー・型・上限・エンコード・安定順に従い、任意の遷移先、外部URL、無効なIDを信頼しない。履歴・部分更新から副作用を再送しない。ブラウザ履歴に残る検索語の取扱いに配慮し、秘密情報を検索条件・ログ・証跡へ混入させない。

<a id="d-12-2-ui"></a>

## API・ログ取得：担当機能で具体化する事項（設計§12.2） — DESIGN / MUST

確定方針を維持し、未確定の内部方式は実装時に必要十分な形へ具体化する。

- `/api/v1`の個々のパス・メソッド・入出力・例外・冪等性。ログ一覧／詳細のサーバー側取得処理は初期必須（ログ専用公開APIや新基盤は不要）。

<a id="i-phase-5"></a>

## 採用Web画面の実装・統合（作業群 P5、詳細参照） — DESIGN / MUST

> 参照体系：実装手順（I）。以下の本文・表・具体例の拘束力は明示分類と共通契約に従う。

### 作業群P5：Web管理画面を完成

作業群P2で準備したPlaywright／axe-core・ブラウザを再利用し、不足時のみ開発依存・ロック・検証資産を整合する。WCAG 2.2（参考）は部品実装時から確認する。3方式の並べ替えは排他的な単一状態と版付き保存を共有し、ドラッグ後clickを抑止。頭文字アバターは共通Unicode書記素処理、SSEは共通dirty・世代・操作フラグ、設定は共通メタデータとJinja2設定行を基本とする。ローカル静的資産の版・ライセンスを記録する。空状態から既存の設定・登録に誘導し、ウィザードは追加しない。 高DPI資産はUI§17.2.3の単一生成入口と機械的確認を用いる。

SSE購読者管理は安定IDまたは同一性を使い、可変オブジェクトの値比較ハッシュに依存しない。実EventSourceで購読・ready・通知・切断／解除を代表確認する（設計のSSE実装契約）。共通シェル・部品、代表3画面で利用可能なaxe-core・Narrator・キーボード・1024px未満の簡易リフロー・動的更新を早期確認し、共通の操作不能・情報欠落を修正して残り3画面へ展開する（UI§14.5）。環境不足は未検証とし、独立作業を止めない。全6画面の操作・情報の最終確認は作業群P8で行う（WCAGは参考）。

主要19キー・「認証情報」の配信用3参照名とHFトークンの書込専用GUI、頭文字アバター・3方式の並べ替えを実装する。高度設定の直接編集は利用者マニュアルに記載し、設定画面には案内欄を置かない。WCAG 2.2は参考として共通部品から順次確認し、Playwright／axe-coreとWindows Narrator、キーボード・拡大／リフロー・動的更新の実操作を使う。作業群P8までに全6画面・下位ビュー・操作プロセスの操作不能・情報欠落を解消する。 設定の実装方式は設計§15.1、共通部品のWCAG証跡再利用と画面固有確認はUI§14.5を正とする。

初期の実用的な標準方式：検索・ページ送りは標準GETフォーム、設定入力・ドラッグ・詳細展開中は該当領域の自動更新を停止／延期、不要なDOM置換を避け、標準HTMLのフォーカス・dialogを優先する。古い応答は要求世代・対象キーで破棄し、保存中の入力・確定値・対象を保護する。詳細状態を復元する汎用エンジンより、状態を破壊しない単純な方式を選ぶ。詳細な相対スクロール復元等は必要性に応じ、業務・安全・確定デザイン・6画面と2段階の選択契約は維持する。

採用デザインを6画面に展開し、実DB・APIと操作に接続する。`docs/design-system.md` UI§2.3・§2.3.1の Modern Operations Console とAwwwards、The Webby Awards、The FWAを意識した国際的な品質目標を採用1案の製品UIの指針とし、§15.1および `../prompts/redesign-ui.md` §3.6 のUI内部順序を基本とする。タイポグラフィ・余白／角丸・ライト配色・シェル・共通部品（稼働中パルスバッジ）・設定の6領域を優先し、共通テンプレートとCSSトークンを必要十分な規模で先に揃える。トークン→シェル→必要な共通部品→代表3画面（ダッシュボード・配信者一覧・設定）を先行接続し、実ブラウザで視覚・操作を調整して共通部品へ改善を還元した後、残り3主要画面と下位ビューへ展開する。実設定の全カテゴリ、保存バー、入力保持、保存結果、フォントの即時プレビューも早期に確認する。これは内部作業順序の目安であり、追加承認や全共通部品の事前完成は不要。現行契約に適合する参照実装は積極的に再利用する（ライセンス・依存・安全性確認）。旧機能・全JS・全テストの移植は不要。登録・編集・削除・並べ替え・監視設定・履歴・コメント検索・音声管理・設定・診断・ログ読取を実装し、危険操作や自動更新の安全性を維持する。代表実ブラウザ操作とレンダリング画面そのものの視認を行い、実フォントの文字組み・可読性、余白・密度・状態バッジ・設定の整列、狭幅・拡大のレイアウト等を評価する。UI§2.3.1と `../prompts/redesign-ui.md` §3.6に従い、明確な不整合と実用上意味のある改善箇所を修正して再表示・操作し、改善が収束するまで反復する。ソースや試験結果、画像取得成功だけで視覚的完成とみなさず、共通側の修正を優先する。比較候補の作り込み、受賞可能性の証明、数値採点・固定回数・全画像撮影は不要。非重大な追加品質で最初の縦経路や他の確定機能の完成を遅らせない。専用ブラウザ試験基盤や全状態モックは不要。配信・GPU実証待ちでも独立実装可。

ホーム見出し行のURL録画フォーム・共通手動停止の確認・方式ラベル／履歴フィルター・監視OFF時の自動録画disabledと値保持を製品APIに接続する。未登録行は監視一覧・順序に含めず、SSEで即時の開始／停止／失敗と集約進捗を反映する。主要画面数は6のまま。 この経路と録画履歴の最小表示は作業群P5の全共通部品・全画面に先行し、作業群P3/P4の利用可能な製品処理と接続する。

IPv4既定URL、動的no-storeと静的資産キャッシュ、N+1集計抑止、録画中容量と確定した保存容量の分離、警告・欠損・サービス別Streamlink診断／録画品質設定表示を代表実ブラウザで確認する。

Webロゴ2モード・円形favicon6状態を既存SSE／確認済み状態に接続し、UI§5.3〜5.6・§17.2の共通SVG原本・パレット・生成スクリプトとWeb用正式ロゴ／faviconを完成させる。必要な多解像度ICOとexeアイコンはQt接続時、全指定SVG／PNG／ICOの収録は最終統合までに完成させる（UI§17.2.3）。採用案の資産を作業群P7のQtトレイへ引き継ぐ。通常起動時に生成しない。トレイ専用の追加デザイン承認は不要。

要求§11.1〜11.1.2、設計のSSE実装契約・§17、UI§5.4のSSE標準更新を実装する。`GET /api/v1/events`、1タブ1 EventSource、変更通知・即時取得予約・同時通知の集約、再接続・heartbeat・最新状態同期、ログ・システム状態の通知外追従間隔の再起動時反映、通知上限・解放、single-flight部分取得、旧世代破棄・対象領域の操作中延期・最終成功時刻、意味のある領域単位の部分更新と操作保護、継続パルスの制御、操作結果即時反映、経過時間1秒描画を実装する。既存HTTPと内部状態を再利用し、表示のための外部通信・重い処理は禁止。SSEと定常ポーリングの二重実装・汎用イベント基盤・追加依存は不要。Qtトレイの既存ポーリングは維持する。代表実ブラウザで状態反映、切断／復旧・無応答、通知集中、非表示復帰、非表示中の取得延期・鮮度喪失時のパルス静止と回復時の同期、設定変更、録画・コメント・字幕との並行稼働を確認し、実行可能な残件を解消する。通常時250ms以内は努力目標で厳密な性能ゲートとしない。状態・数値のSSE直接配信は初期対象外。カスタム順は専用ハンドルのドラッグ・キーボード・選択／移動先クリックをMUSTとし、上下移動ボタン・順位指定ダイアログを実装しない。代表3画面の共通シェルを1440／1280／1024 CSS pxで確認し、1024px未満は簡易リフロー（崩れない・操作できる）を確認する。

測定値を重視する採用案はUI§7.4・§13.6の表示契約を適用する。利用枠・容量・経過・件数・保存値／実効値は既存集計と共通部品に接続し、テレメトリー基盤を追加しない。採用UIの実デザイントークンと参照資産を `ui/design.md`・共通CSSに同期する（UI§15.1）。
