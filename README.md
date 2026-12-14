# LiveRecorder for Windows

[English](#english) · [日本語](#japanese)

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

**The timeline is for checking, not just for storage.** Open a recording and read comments and speech on the recording clock. In work mode, preview and save comment timing corrections. Export the comment SRT separately to get a file with the saved timing. Play a spoken line. Search the same words across every recording you have kept.

**A streamer’s voice carries over.** Link an account to a streamer, then register lines where only that person speaks. The app keeps voice features, never the audio, and later ranks lines in a new recording by how close they sound. You still listen and choose the samples yourself.

**The page moves while the live is still going.** The site is server-rendered HTML plus a small script. One Server-Sent Events stream updates only the blocks that changed, so elapsed time, file size, and comment counts move without a reload and without a second web app to deploy.

**Windows is the machine it runs on.** The recorder is one Python 3.12 process: the site, the watch, and the jobs. A separate C++20 / Qt 6 program is the tray. The icon shows whether the app is watching, recording, writing subtitles, stopping, stopped, or in need of attention. Recording continues while the display is locked. Sleep and hibernate suspend the PC, so the recording pauses with them. FFmpeg and ffprobe check the media and pull out the audio used for speech. There is no container and no separate database server.

**The watch stays inside the services’ limits.** TikTok LIVE and TwitCasting are polled on their own schedules, with a shared budget per service, so a day of unattended watching does not turn into an open-ended flood of requests. DRM, CAPTCHA, sign-in walls, and region locks are left as they are. Record public streams, or streams you are allowed to keep.

Stopping a recording finishes the files already on disk and suppresses an automatic restart of that same live. The streamer’s settings stay as they were. Paste the URL when you want a new take. Deleting an archive removes the video, every subtitle, the comments, and the history of that stream together, and only when you confirm it.

## Screens

These screenshots show `v0.1.0-beta.2`. The sample server shows the pages without running the recorder, so the three takes that were live in the sample appear as 中断 (interrupted).

### Home

Paste a live URL, see what needs attention, or open what was just saved. Each item under 要対応 names the cause and the next step. Length, size, comment count, and the three subtitle columns (comments, speech, ASS) sit on one row. While a live is being recorded, its row also has **配信を開く**, which opens the service’s watch page in a new tab.

![Home. A URL field to start a recording, items that need attention, and recent saves with length, size, comments, and subtitle columns.](docs/images/home.png)

### Streamers

Eight people in this sample, seven of them watched. Live, offline, error, and monitoring off are separate states. The panel on the right is the person you selected: check now, edit, link the account to a streamer profile, recent takes with comment counts, and the regular commenters. Monitoring and automatic recording are two switches. Automatic recording collects video and comments together. Turning monitoring off keeps the recording switch’s saved value and disables the control until you watch them again.

![Streamers. A list with live status and two switches, and a detail panel for the selected person.](docs/images/streamers.png)

### Recordings

Every take in one list: who, when, how long, how large, how many comments, and whether each of the three subtitle outputs is done, still running, or needs you. The ASS column covers both standard and extended ASS. Filters cover the person, the service, and the takes that need attention or are still being processed.

![Recordings. One list with length, size, comments, result, and the comment, speech, and ASS columns.](docs/images/recordings.png)

### Timeline

Comments on the recording clock, next to the speech cues. The bar at the top shows where speech and comments fall in the segment. Export the comment SRT or speech SRT from here. Switch to the extended timeline once an extended ASS has been published. Choose **作業する** to correct comment timing, pick voice samples for extended ASS, or register samples to a streamer profile.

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

LiveRecorder for Windows は、TikTok LIVE とツイキャスを見守り、動画と視聴者コメントと字幕を、自分の PC に残すアプリです。対象は Windows 11 x64 の一台です。通知領域のトレイと、その PC の中だけで開く管理画面で操作します。

実行ファイルの名前は `LiveRecorder.exe` です。管理画面の表示言語は日本語です。保存したファイルはエクスプローラーから、普段使っているプレイヤーで再生します。管理画面は、監視の名簿と、録画の一覧と、何が話されたかを確かめる場所です。

下の画面は、実在の配信を写さずに載せられるよう、架空の配信者と架空のコメントで撮っています。

## 残るもの

フォローしている人を登録します。その人が配信を始めると、録画を自動で始められます。いま流れている配信は、ホームに URL を貼ってその場で録れます。名簿にいない配信者でも始められます。

1回の取得は、指定したドライブに次のファイルを残します。

- 動画。
- コメント SRT と音声 SRT。必要な区間を選んで出力します。
- 動画と同名の `.ass` 1本。コメントと発話をまとめた標準 ASS を自動生成し、声のサンプルを選んで拡張 ASS を生成すると同じファイルを置き換えます。拡張 ASS は各行に推定した話者を添えます。推定は機械によるもので、本人と確定したものではありません。

動画の録画とコメントの収集は別々の処理です。片方が不調でも、もう片方は続けられる範囲で続きます。書き終わったファイルは、その場所に残ります。あとの録画が、それを上書きすることはありません。

## 長く動かしておくための仕組み

**一台の PC に、一つの保管庫。** 管理画面は `127.0.0.1` だけを待ち受けます。画面にアカウントはなく、クラウドへの複製もありません。配信者、セッション、コメント、処理の記録は、この PC の SQLite（WAL）にあります。Client Secret や API キーは、今の Windows ユーザー向けの DPAPI で保存します。一度保存した秘密を、画面が再び表示することはありません。データベースは、録画処理が動いているあいだ1日1回バックアップし、新しい7世代を残します。**システム** から選んで戻せます。

**動画とコメントは、別々に失敗できる。** 動画は、どちらのサービスも Streamlink が録ります。配信の検知とコメントは、サービスごとの別経路です。TikTok LIVE は TikTokLive、ツイキャスは公式 API（Client ID と Client Secret）です。実行も、再試行も、結果も別々に残します。コメントが止まっても、録り終えた動画は捨てません。動画が止まっても、すでに集めたコメントは捨てません。配信元で映像と音声が途切れ、時刻だけが進んだ箇所は、ファイル内の位置とともに記録します。画面に出す失敗の理由は原因の分かる日本語にし、元のエラーはログにだけ残します。

**言葉を、録画の時刻に結び付ける。** 収集が落ち着いたあと、文字起こしと標準 ASS の生成を自動で進めます。コメント SRT と音声 SRT は必要な区間をタイムラインから出力します。音声は faster-whisper で、声のある区間ごとに認識します。一つの字幕が、無音をまたいで伸びません。本文の名前は配信者の登録名で、複数の話者の誰が話したかまでは分けません。NVIDIA の GPU があればそちらを使い、CPU を明示して選ぶこともできます。モデルや時刻合わせ用ランタイムは、ホームの「まとめて準備」や設定画面から一括で準備でき、一度同意したあとは方針に応じて、選択したパックの不足分を自動で補います。録画は準備中でもすぐに使えます。

**タイムラインは、保存したあとに確かめる場所。** 録画を開くと、コメントと発話を録画の時刻で読めます。「作業する」からコメントの時刻補正をプレビューして保存できます。補正後のコメント SRT が必要なときは、区間を選んで出力します。発話は試聴できます。残してある録画を横断して、同じ言葉を探せます。

**配信者の声を、録画をまたいで使う。** アカウントを配信者に結び付け、その人だけが話している発話を登録します。アプリが残すのは声の特徴量だけで、音声は保存しません。新しい録画では、声が近い順に発話を候補として並べます。サンプルを選ぶのは、試聴したうえでの利用者です。

**配信の途中でも、画面の数字が進む。** 管理画面は、サーバーが描いた HTML と、小さなスクリプトです。Server-Sent Events が一つだけ繋がり、変わった部分だけを差し替えます。経過時間、ファイルの大きさ、コメント件数は、ページを読み直さずに進みます。別に配布するフロントエンドはありません。

**動かす場所が Windows。** 録画する側は Python 3.12 のプロセス一つで、管理画面と監視と処理をまとめます。通知領域は、別プロセスの C++20 / Qt 6 です。アイコンは、監視中、録画中、字幕の処理中、停止の途中、停止済み、確認が必要な状態を分けて示します。画面ロックのあいだも録画は続きます。スリープと休止は PC ごと止まるので、録画もそこまでです。媒体の確認と、音声字幕に使う音声の取り出しは FFmpeg と ffprobe です。コンテナも、別のデータベースサーバーも使いません。

**監視は、サービスの枠の内側で続ける。** TikTok LIVE とツイキャスは、それぞれの周期で確認し、サービスごとの共有枠を守ります。付けっぱなしの一日が、際限のないリクエストにはなりません。DRM、CAPTCHA、サインインの壁、地域制限はそのまま残します。録る対象は、公開されている配信か、録画してよい配信です。

録画の停止は、すでに書けているファイルを確定し、同じ配信の自動録画をもう一度始めないようにします。配信者の設定はそのままです。もう一本録るときは、URL を貼ります。アーカイブの削除は、確認したときだけ行い、その配信の動画とすべての字幕とコメントと履歴をまとめて消します。

## 画面

スクリーンショットは `v0.1.0-beta.2` の画面です。見本のサーバーは録画処理を動かさずに画面だけを表示するため、見本で配信中だった3件は「中断」と表示されています。

### ホーム

配信の URL を貼るか、対応が要ることを確かめるか、直前に残った録画を開きます。「要対応」は、原因と次の操作を1行ずつ並べます。長さ、サイズ、コメント件数、3種の字幕（コメント・音声・ASS）が、一行に並びます。録画中の配信の行には「配信を開く」があり、サービスの視聴ページを新しいタブで開けます。

![ホーム。録画を始める URL 欄、要対応、長さ・サイズ・コメント・字幕の列を持つ最近の録画。](docs/images/home.png)

### 配信者

この見本は 8 名で、そのうち 7 名を監視しています。配信中、オフライン、エラー、監視 OFF は別の状態です。右のパネルが、選んだ人です。今すぐ確認、編集、配信者への結び付け、コメント件数付きの直近の録画、常連の投稿者が並びます。監視と自動録画は二つのスイッチです。自動録画をオンにすると、動画とコメントの両方を取得します。監視をオフにすると、自動録画の保存値は残したまま、再び監視するまで操作できなくなります。

![配信者。配信状態と二つのスイッチがある一覧と、選んだアカウントのパネル。](docs/images/streamers.png)

### 録画

残した取得を、一つの一覧にします。誰の、いつの、どのくらいの長さで、どのくらいの大きさで、コメントが何件で、3種の字幕が完了か、処理中か、手を入れる必要があるか。ASS の列は標準と拡張の両方を表します。配信者、サービス、要対応、処理中で絞り込めます。

![録画一覧。長さ・サイズ・コメント・結果と、コメント・音声・ASS の列。](docs/images/recordings.png)

### タイムライン

コメントを、録画の時刻とともに読みます。発話の cue も同じ時刻の上に載ります。上の帯は、区間のどこに発話とコメントがあるかを示します。コメント SRT と音声 SRT はここから出力します。拡張 ASS を公開したあとは「拡張タイムライン」に切り替えられます。「作業する」から、コメントの時刻を補正したり、声のサンプルを選んで拡張 ASS を作ったり、配信者のプロファイルへ声を登録したりできます。

![タイムライン。字幕の状態、SRT の出力ボタン、区間全体の帯、録画上の時刻・種別・投稿者・本文が並んだコメント。](docs/images/timeline.png)

## 起動

Windows 11 x64。保存先の初期値は `D:\LiveRecorder` です。このフォルダへ書けないあいだ、録画は始まりません。管理画面の初期アドレスは [http://127.0.0.1:8082](http://127.0.0.1:8082) です。

次を起動します。

`windows\client\build\run\LiveRecorder.exe`

通知領域にアイコンが出ます。この PC の録画処理がすでに動いていれば、トレイはそれを使います。止まっていれば、トレイが起動します。アイコンのダブルクリックか、**管理画面を開く** で画面を開きます。初回は、ホームに次の手順をまとめた「はじめに」が出ます。

1. **設定** で保存先を確認する。ツイキャスの Client ID と Client Secret、TikTok の署名に使う API キーは、必要になったときに認証情報へ入れる。
2. **配信者** で人を追加する。監視と自動録画は、見守りたい人だけオンにする。
3. いま流れている配信を録るときは、**ホーム** に URL を貼る。

ファイルは `<保存先>/<配信者>/<日付>/` に残ります。**停止** は録画処理だけを止め、トレイは残します。**停止して終了** はアプリを終えます。録画の途中で止めるときは、先に確認します。

`LiveRecorder.exe` がまだ無いときの手順は、[開発・ビルド・検証ガイド](manual/development.md) にあります。

| 画面 | パス | 使うとき |
| --- | --- | --- |
| ホーム | `/` | 監視の状況を見て、URL で録画を始め、最近の取得を開く |
| 配信者 | `/streamers` | 人を追加し、監視と自動録画を切り替える |
| 録画 | `/recordings` | 取得を探し、ファイルとタイムラインを開く |
| 検索 | `/search` | 残してある録画を横断して、コメントや発話を探す |
| システム | `/system` | サービスごとの最終成功、配信者別の保存容量、字幕の処理、データベースのバックアップ、ログを見る |
| 設定 | `/settings` | 保存先、AI機能の準備、書体、認証情報を扱う |

### 字幕の時刻を音声に合わせる（任意・NVIDIA GPU のみ）

音声字幕の開始と終了を、Cohere Transcribe 2.0 の強制整列で音声に合わせ直せます。本文と字幕の区切りは変わりません。製品本体とは別の PyTorch 環境（`align-env`、CUDA 13.0・NVIDIA ドライバー 580 系以上）とモデル（Apache 2.0、約4 GB）を使います。

**設定** ＞ **音声字幕** の「AI機能の準備・モデル」で「字幕の時刻合わせ（高精度・GPU専用）」を選び、「まとめて準備を始める」を押します。ホームの「まとめて準備」は、画面が提示したパックを準備します。アプリが別実行環境を構築し、モデルを取得します。CPUを選択している場合や必要なGPU、ドライバー、uvが使えない場合は、文字起こし時の時刻を使います。

どちらもそろうと、これ以後に作る音声字幕から、認識のあとで自動的に時刻を合わせます。作り済みの字幕は、字幕を作り直したときだけ新しい方式になります。

アイコンの色、削除、復旧などの日常の操作は [通常運用マニュアル](manual/README.md) にあります。
