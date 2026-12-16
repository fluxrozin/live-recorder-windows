# LiveRecorder for Windows

[English](#english) · [日本語](#japanese) · [更新履歴](docs/changelog.md)

<a id="english"></a>

LiveRecorder for Windows watches TikTok LIVE and TwitCasting, and keeps the video, the viewer comments, and the subtitles on your own PC. It is a personal app for one Windows 11 x64 machine. A tray icon stays in the notification area, and a management site opens only on that computer.

The program name is `LiveRecorder.exe`. The site is in Japanese. You play the saved files in Explorer and in the player you already use. The site is the watch list, the archive, and the place you check what was said.

The screens further down use fictional streamers and comments, so they can be shown without a real live.

## What it keeps

Register the people you follow. When one of them goes live, recording can start on its own. A live that is on right now can also be recorded by pasting its URL on Home, including a streamer who is not on the list.

Each take leaves a set of files on the drive you choose:

- The video.
- A comment SRT and a speech SRT when you export them for a recording segment.
- One `.ass` file alongside the video. It starts as standard ASS with comments and speech. When you choose voice samples and generate extended ASS, it replaces the standard version at the same path. Extended ASS adds an estimated speaker to each line. The estimate is a guess by the machine, not a confirmed identity.

Video and comments are separate jobs. When one side hits a problem, the other continues as far as it still can. A finished file stays where it was written. A later recording does not replace it.

## Why it can stay up

**One PC, one archive.** The site listens on `127.0.0.1` only. There is no account on the site and no copy in the cloud. Streamers, sessions, comments, and jobs sit in a local SQLite database in WAL mode. Client secrets and API keys are stored with Windows DPAPI for the current user. The site never shows a secret again after you save it. The database is backed up once a day while the recorder runs, and the newest seven backups are kept. You can restore one from **システム**.

**Video and chat fail apart.** Streamlink records the video for both services. Comments and live detection use a separate adapter: TikTokLive for TikTok LIVE, and the official TwitCasting API (Client ID and Client Secret) for TwitCasting. Each side has its own run, its own retry, and its own result. A comment outage does not discard the video. A video outage does not discard the chat already collected. When the source drops picture and sound but the clock keeps running, the gap is recorded with its position in the file. Failure reasons on the site are written in plain Japanese. The raw error stays in the log.

**The words are tied to the recording.** After a capture settles, speech transcription and standard ASS generation run automatically. Export comment or speech SRT from the timeline when you need a separate file. Speech is recognized with faster-whisper on each voiced span, so a cue stays inside that span and does not run on through the silence. The transcript is filed under the streamer’s name. It does not decide which person said each line. An NVIDIA GPU is used when one is available. You can choose the CPU instead. Prepare models and the optional alignment runtime from Home or Settings. Once you consent, the app can prepare missing components in the selected packs according to your settings.

**The timeline is for checking, not just for storage.** Open a recording and read comments and speech on the recording clock. In work mode, preview and save comment timing corrections. After the first export, saving a timing correction updates the affected comment SRT files. Successful retranscription updates the speech SRT. If there are no cues, LiveRecorder keeps the previous file and marks it as such. You can delete either SRT from the timeline. Your comments and transcript stay available, and updates for that file resume when you export it again. Play a spoken line. Search the same words across every recording you have kept.

**A streamer’s voice carries over.** Link an account to a streamer, then register lines where only that person speaks. The app keeps voice features, never the audio, and later ranks lines in a new recording by how close they sound. You still listen and choose the samples yourself.

**The page moves while the live is still going.** The site is server-rendered HTML plus a small script. One Server-Sent Events stream updates only the blocks that changed, so elapsed time, file size, and comment counts move without a reload and without a second web app to deploy.

**Windows is the machine it runs on.** The recorder is one Python 3.12 process: the site, the watch, and the jobs. A separate C++20 / Qt 6 program is the tray. The icon shows whether the app is watching, recording, writing subtitles, stopping, stopped, or in need of attention. Recording continues while the display is locked. Sleep and hibernate suspend the PC, so the recording pauses with them. FFmpeg and ffprobe check the media and pull out the audio used for speech. There is no container and no separate database server.

**The watch stays inside the services’ limits.** TikTok LIVE and TwitCasting are polled on their own schedules, with a shared budget per service, so a day of unattended watching does not turn into an open-ended flood of requests. DRM, CAPTCHA, sign-in walls, and region locks are left as they are. Record public streams, or streams you are allowed to keep.

Stopping a recording finishes the files already on disk and suppresses an automatic restart of that same live. The streamer’s settings stay as they were. Paste the URL when you want a new take. Deleting an archive removes the video, every subtitle, the comments, and the history of that stream together, and only when you confirm it.

## Screens

The Home and Recordings screenshots show the six-column layout in the development build based on `v0.1.0-beta.3`. The other screenshots show `v0.1.0-beta.2`. The sample server shows the pages without running the recorder, so the three takes that were live in the sample appear as 中断 (interrupted).

### Home

Paste a live URL, see what needs attention, or open what was just saved. Each item under 要対応 names the cause and the next step. Recent takes use the same row as the recordings list: length, size, comment count, and the processing steps (video, comments, speech, ASS). While a live is being recorded, its row also has **配信を開く**, which opens the service’s watch page in a new tab.

![Home. A URL field to start a recording, items that need attention, and recent saves with length, size, comment counts and processing status.](docs/images/home.png)

### Streamers

Eight people in this sample, seven of them watched. Live, offline, error, and monitoring off are separate states. Each row shows when it was last checked, with a Check button right next to it. The panel on the right is the person you selected: view their recordings, check now, edit, link the account to a streamer profile, recent takes with comment counts, and the regular commenters. Monitoring and automatic recording are two switches. Automatic recording collects video and comments together. Turning monitoring off keeps the recording switch’s saved value and disables the control until you watch them again.

![Streamers. A list with live status and two switches, and a detail panel for the selected person.](docs/images/streamers.png)

### Recordings

Every take in one list, grouped by the day it started: who, when, how long, how large, and how many comments. A thin bar under the length marks segment boundaries and gaps in the file. The processing column shows the status of video, comments, speech and ASS, including any SRT export issues. Filters cover the person, the service, and recordings with issues (問題あり) or processing still in progress (処理中). Open a take for its overview: the next action, the key numbers, and a segments-by-outputs table with the video, comment SRT, speech SRT, and ASS of each segment side by side.

![Recordings. One list with length, size, comment counts and the four processing steps.](docs/images/recordings.png)

### Timeline

Comments on the recording clock, next to the speech cues. The bar at the top shows where speech and comments fall in the segment. Pick a row's time to see its details in the right column, where the segment's comment SRT and speech SRT are also exported. Switch to the extended timeline once an extended ASS has been published. Choose **作業** to correct comment timing in the bar above the timeline, and to pick voice samples for extended ASS or register samples to a streamer profile in the work panel on the right.

![Timeline. Subtitle status chips, SRT export buttons, an overview bar, and comment lines with a recording timestamp, a kind, an author, and the text.](docs/images/timeline.png)

## Run it

Windows 11 x64. The default save folder is `D:\LiveRecorder`. Recording waits until that folder can be written. The default site is [http://127.0.0.1:8082](http://127.0.0.1:8082).

Start:

`windows\client\build\run\LiveRecorder.exe`

The icon appears in the notification area. If the recorder for this PC is already running, the tray attaches to it. If it is stopped, the tray starts it. Double-click the icon, or choose **管理画面を開く**, to open the site. On the first run, Home shows **はじめに**, a short checklist of the steps below.

1. On **設定**, confirm the save folder. TwitCasting’s Client ID and Client Secret, and the API key used to sign TikTok requests, go in the credentials section when you need them.
2. On **配信者**, add the people you want. Turn monitoring and automatic recording on only for them.
3. On **ホーム**, paste a URL when you want to record a live that is already on.

Files land in `<save folder>/<streamer>/<date>/`. **停止** stops the recorder and leaves the tray. **停止して終了** quits the app. A stop during a recording asks first.

If `LiveRecorder.exe` is not built yet, the steps are in the [build guide](manual/development.md).

| Page | Path | Use it to |
| --- | --- | --- |
| ホーム | `/` | See who is watched, start a URL recording, open a recent take |
| 配信者 | `/streamers` | Add people, turn monitoring and automatic recording on or off |
| 録画 | `/recordings` | Find a take, open its files and its timeline |
| 検索 | `/search` | Find a comment or a spoken line across recordings |
| システム | `/system` | See each service’s last success, storage use per streamer, the subtitle queue, database backups, and the logs |
| 設定 | `/settings` | Save folder, AI component preparation, typeface, credentials |

### Align speech subtitle timing to audio (optional, NVIDIA GPU only)

You can re-time speech subtitle cues to the audio with Cohere Transcribe 2.0 forced alignment. The text and cue splits do not change. It uses a separate PyTorch runtime (`align-env`, CUDA 13.0, NVIDIA driver 580 or later) and the model (Apache 2.0, about 4 GB).

In **設定** > **音声字幕** under “AI機能の準備・モデル”, select “字幕の時刻合わせ（高精度・GPU専用）” and click **まとめて準備を始める** (the **まとめて準備** button on Home prepares the packs offered there). The app builds the runtime and downloads the model automatically. When CPU is selected, or when a compatible GPU, driver, or `uv` is unavailable, transcription timing is kept as-is.

Once both are ready, newly generated speech subtitles are automatically aligned after transcription. Existing subtitles switch to the aligned timing only when regenerated.

Day-to-day operation, the tray colors, deletion, and recovery are in the [operations manual](manual/README.md).

---

<a id="japanese"></a>

# LiveRecorder for Windows

TikTok LIVE とツイキャスの配信を、動画・コメント・字幕まとめて手元の PC に保存する Windows 用アプリです。Windows 11 x64 の PC 1台で使う個人向けのアプリで、通知領域に常駐するトレイアイコンと、その PC からだけ開ける Web の管理画面で操作します。

起動するのは `LiveRecorder.exe` で、管理画面は日本語です。保存した動画は、エクスプローラーから普段お使いのプレイヤーで再生してください。管理画面では、配信者の監視、録画の管理、話した内容の確認を行います。

このページのスクリーンショットは、実在の配信を写さないよう、架空の配信者とコメントで作った見本データを使っています。

## できること

### 配信を自動で録画する

よく見る配信者を登録して監視と自動録画をオンにしておくと、配信が始まったときに自動で録画します。登録していない配信者でも、配信中の URL をホームに貼り付ければ、その場で録画を始められます。

### 動画・コメント・字幕を一緒に残す

1回の録画で、保存先のフォルダに次のファイルができます。

- **動画**
- **コメント SRT・音声 SRT**：初回は区間を選んでタイムラインから書き出します。以降は時刻補正の保存で該当するコメント SRT が、文字起こしの再実行成功で音声 SRT が更新されます。対象が0件なら前回のファイルを残します。「再出力が必要」と表示されたら、保存先を確認してタイムラインから再度書き出してください。
- **ASS 字幕**（動画と同じ名前の `.ass`）：コメントと発話をまとめた標準の ASS を自動で作ります。アカウントに結び付けた配信者の声が10件以上使えるときは、文字起こし後に本人の発話を自動で選び、同じファイルを拡張 ASS に置き換えます。条件を満たす発話が足りないときは標準版が残ります。拡張 ASS には行ごとに推定した話者が付きますが、これは機械による推定で、本人と確定したものではありません。

動画の録画とコメントの取得は別々の処理なので、どちらかに問題が起きても、もう一方はできるところまで続けます。保存を終えたファイルは、後から別の録画で上書きされることはありません。

### 話した内容を文字にする

録画が終わると、自動で文字起こしをして標準の ASS を作ります。音声認識は faster-whisper で、声のある区間ごとに認識するため、1つの字幕が無音の部分まで伸びることはありません。字幕の話し手の名前には配信者の登録名を使い、複数人のうち誰が話したかまでは区別しません。

NVIDIA の GPU があれば GPU で処理し、CPU を選ぶこともできます。必要なモデルや時刻合わせ用の実行環境は、ホームまたは設定画面の「まとめて準備」で一度に用意できます。一度同意すれば、以後は設定した方針に従って、選んだ機能の足りない部品を自動で補います。準備が終わっていなくても、録画はすぐに使えます。

### タイムラインで確かめ、録画をまたいで探す

録画を開くと、コメントと発話を録画の時刻に沿って読めます。発話はその場で再生して聞き直せます。コメントの時刻がずれているときは、「作業」に切り替えて、時刻補正のバーで補正をプレビューして保存できます。検索画面では、保存したすべての録画からコメントや発話を探せます。

### 配信者の声を次の録画に生かす

アカウントを配信者に結び付け、その人だけが話している発話を登録しておくと、新しい録画で声の近い発話から順に候補として並べます。拡張 ASS のサンプル選びが楽になりますが、最終的には聞いて確かめたうえで選んでください。保存するのは声の特徴を表す数値だけで、音声そのものは保存しません。

## 安心して動かし続けるために

### データはすべてこの PC の中に

管理画面は `127.0.0.1` でだけ待ち受け、ほかの PC からは開けません。ログインもクラウドへの同期もありません。配信者・録画・コメント・処理の記録は、この PC の SQLite データベース（WAL モード）に保存します。ツイキャスの Client Secret や API キーは Windows の DPAPI で暗号化し、今の Windows ユーザーだけが読み出せます。保存した秘密の値が画面に再び表示されることはありません。

データベースは録画処理の動作中に1日1回自動でバックアップし、新しいものから7世代を残します。システム画面から選んで戻すこともできます。

### 動画とコメントは互いに巻き込まない

動画はどちらのサービスも Streamlink で録画します。配信開始の検知とコメントの取得はサービスごとに別の仕組みで、TikTok LIVE は TikTokLive、ツイキャスは公式 API（Client ID と Client Secret）を使います。実行・再試行・結果もそれぞれ別に記録するため、コメントの取得が止まっても動画は失われず、録画が止まっても取得済みのコメントは残ります。

配信元で映像と音声が途切れ、時刻だけが進んだ箇所があれば、ファイル内の位置とあわせて記録します。画面に出す失敗の理由は原因が分かる日本語で示し、元のエラーメッセージはログにだけ残します。

### 画面は自動で最新に

管理画面はサーバー側で組み立てた HTML と小さなスクリプトでできています。Server-Sent Events の接続1本で変わった部分だけを差し替えるので、経過時間・ファイルサイズ・コメント件数は、ページを読み込み直さなくても更新されます。別にフロントエンドを配布・起動する必要はありません。

### Windows に常駐する構成

録画側は Python 3.12 の1プロセスで、管理画面・監視・後処理をまとめて動かします。トレイは C++20 / Qt 6 で作った別のプログラムで、監視中・録画中・字幕の処理中・起動や停止の途中・停止済み・要確認をアイコンの色で示します。動画の確認と、文字起こし用の音声の取り出しには FFmpeg と ffprobe を使います。Docker などのコンテナや、別のデータベースサーバーは不要です。

画面のロック中も録画は続きます。スリープや休止状態では PC 自体が止まるため、録画もそこで中断します。

### 配信サービスに負担をかけない

TikTok LIVE とツイキャスは、サービスごとに決めた間隔と共有の上限の範囲で配信状態を確認します。一日中つけっぱなしにしても、リクエストが際限なく増えることはありません。DRM・CAPTCHA・ログインが必要なページ・地域制限は回避しません。録画するのは、公開されている配信か、録画が認められている配信だけにしてください。

### 停止と削除

録画を手動で止めると、書き込み済みのファイルを確定し、同じ配信が自動でもう一度録画されないようにします。配信者の設定は変わりません。続きを録りたいときは、ホームに URL を貼り付けて新しく録画します。

録画の削除は確認したときだけ行い、その配信の動画・すべての字幕・コメント・履歴をまとめて削除します。

## 画面

ホームと録画は `v0.1.0-beta.3` を基にした開発版の6列表示、ほかは `v0.1.0-beta.2` の画面です。見本用のサーバーは録画処理を動かさずに画面だけを表示しているため、見本の中で配信中だった3件は「中断」と表示されています。

### ホーム

配信の URL を貼り付けて録画を始めたり、対応が必要なことや最近の録画を確認したりする画面です。「要対応」には、何が起きているかと次にすべき操作が1件ずつ並びます。最近の録画は録画一覧と同じ行の形で、長さ・サイズ・コメント数と処理の流れ（動画・コメ・音声・ASS）が1行にまとまっています。録画中の配信は「配信を開く」から、サービスの視聴ページを新しいタブで開けます。

![ホーム画面。上部に録画を始める URL 欄、その下に要対応の一覧と最近の録画。](docs/images/home.png)

### 配信者

見本では8名を登録し、うち7名を監視しています。状態は配信中・オフライン・エラー・監視OFF に分かれます。各行の最終確認の横に「確認」ボタンがあります。一覧で選んだ配信者の詳細は右側のパネルに表示され、録画を見る、今すぐ確認、編集、配信者への結び付けができるほか、最近の録画とコメント数、よくコメントする人が見られます。

監視と自動録画はそれぞれスイッチで切り替えます。自動録画をオンにすると、動画とコメントの両方を取得します。監視をオフにしても自動録画の設定は保持され、監視をオンに戻すまで切り替えられなくなります。

![配信者画面。配信状態と2つのスイッチが並ぶ一覧と、選んだ配信者の詳細パネル。](docs/images/streamers.png)

### 録画

これまでの録画を、取得を始めた日ごとにまとめて一覧で表示します。配信者・開始時刻・長さ・サイズ・コメント数に加え、長さの下の細い帯で区間の境目とファイル内の欠落の位置が分かります。「処理の流れ」には動画 → コメ → 音声 → ASS の状態が並びます。コメントの収集状態やSRT出力の問題もここで確認できます。配信者やサービスで絞り込んだり、「問題あり」「処理中」を選んで該当する録画だけを表示したりできます。録画を開くと、概要に次の操作、主な数値、区間ごとに動画・コメントSRT・音声SRT・ASSを並べた「区間と成果物」の表がまとまっています。

![録画画面。長さ・サイズ・コメント数と、動画・コメ・音声・ASSの処理の流れが並ぶ一覧。](docs/images/recordings.png)

### タイムライン

コメントと発話を、録画の時刻に沿って表示します。上部の帯で、区間のどのあたりに発話やコメントがあるかがひと目で分かります。時刻を押すと、その行の詳細が右の列に出ます。右の列の「区間Nのファイル」から、コメント SRT と音声 SRT を個別に書き出したり、「…」から削除したりできます。削除しても動画、コメント、文字起こし、他の字幕は残ります。削除した SRT は次に手動で書き出すまで作成されません。拡張 ASS を作った後は「拡張タイムライン」に切り替えられます。過去の録画でも、録画詳細の ASS 欄かタイムラインの「作業」→作業パネルの「拡張ASS」タブで「自動選択で拡張ASSを生成」を押すと、文字起こしをやり直さずに作成できます。すでに拡張 ASS があるときは「自動選択で拡張ASSを再生成」で上書きを確認します。自動生成した拡張 ASS には、自動選択の信頼度が100点満点で表示されます。登録した声との一致度と、選んだ発話同士の一致度のうち最も低い値を使った目安で、本人である確率ではありません。右の列の「編集」で作業パネルを開くと、自動選択した発話にチェックと「自動」の印が付きます。試聴してチェックを変更し、「再生成」で作り直せます。編集中の選択は保持され、「自動に戻す」で元の発話を選び直せます。選んだ件数と合計秒数は目盛りに出て、推奨範囲（3〜5件・10〜30秒）を外れると色が変わります。「作業」では、時系列の上の時刻補正のバーでコメントの時刻を補正し、右の作業パネルで拡張 ASS 用の声のサンプル選びと、配信者のプロファイルへの声の登録ができます。1280px 未満の幅では、右の列はツールバーの「詳細」「作業パネル」ボタンで開く引き出しになります。

![タイムライン画面。字幕の状態、SRT の書き出しボタン、区間全体の帯、時刻・種別・本文が並ぶコメント。](docs/images/timeline.png)

## 使い始める

Windows 11 x64 で動きます。保存先の初期値は `D:\LiveRecorder` で、このフォルダに書き込めない間は録画を始めません。管理画面のアドレスは、初期設定では [http://127.0.0.1:8082](http://127.0.0.1:8082) です。

`windows\client\build\run\LiveRecorder.exe` を起動すると、通知領域にアイコンが表示されます。録画処理がすでに動いていればそれにつながり、止まっていれば起動します。アイコンをダブルクリックするか、右クリックメニューの **管理画面を開く** で管理画面が開きます。初回はホームに「はじめに」が表示され、次の手順を案内します。

1. **設定** で保存先を確認します。ツイキャスの Client ID・Client Secret や、TikTok の署名に使う API キーは、必要になったら「認証情報」で登録します。
2. **配信者** で録画したい配信者を追加し、監視と自動録画をオンにします。
3. いま配信中の番組を録画するときは、**ホーム** に URL を貼り付けます。

ファイルは `<保存先>/<配信者>/<日付>/` に保存されます。トレイの **停止** は録画処理だけを止めてトレイは残し、**停止して終了** はアプリ全体を終了します。録画中に止めようとすると、確認のダイアログが出ます。

`LiveRecorder.exe` をまだビルドしていない場合は、[開発・ビルド・検証ガイド](manual/development.md) を参照してください。

| 画面 | パス | 主な用途 |
| --- | --- | --- |
| ホーム | `/` | 監視の状況の確認、URL からの録画開始、最近の録画を開く |
| 配信者 | `/streamers` | 配信者の追加、監視と自動録画の切り替え |
| 録画 | `/recordings` | 録画を探し、ファイルの状態やタイムラインを開く |
| 検索 | `/search` | すべての録画からコメントや発話を探す |
| システム | `/system` | サービスごとの最終成功、配信者別の保存容量、字幕の処理状況、データベースのバックアップ、ログ |
| 設定 | `/settings` | 保存先、AI機能の準備、表示フォント、認証情報 |

### 字幕の時刻を音声に合わせる（任意・NVIDIA GPU のみ）

Cohere Transcribe 2.0 の強制整列を使って、音声字幕の開始・終了時刻を実際の音声に合わせ直せます。字幕の本文と区切りはそのままです。本体とは別の PyTorch 実行環境（`align-env`。CUDA 13.0、NVIDIA ドライバー 580 以降が必要）と、モデル（Apache 2.0、約4 GB）を使います。

**設定** ＞ **音声字幕** の「AI機能の準備・モデル」で「字幕の時刻合わせ（高精度・GPU専用）」を選び、「まとめて準備を始める」を押すと、実行環境の構築とモデルの取得を自動で行います。ホームの「まとめて準備」は、画面に表示された機能をまとめて準備します。CPU を選んでいる場合や、対応する GPU・ドライバー・uv が使えない場合は、文字起こしで得た時刻をそのまま使います。

準備が整うと、それ以降に作る音声字幕は、認識の後で自動的に時刻が合わせられます。すでに作った字幕は、作り直したときに新しい時刻になります。

トレイアイコンの色の意味、削除、復旧など日々の操作については、[通常運用マニュアル](manual/README.md) をご覧ください。
