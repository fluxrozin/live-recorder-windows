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
- A comment SRT, with the viewer’s name and the time on the recording.
- A speech SRT, from the voices in the video.
- A merged ASS that puts comments and speech in one script.
- An extended ASS you build later, after you pick a few samples of a voice. A normal player can still open it, and it is also a clean input for reading the stream afterwards.

Video and comments are separate jobs. When one side hits a problem, the other continues as far as it still can. A finished file stays where it was written. A later recording does not replace it.

## Why it can stay up

**One PC, one archive.** The site listens on `127.0.0.1` only. There is no account on the site and no copy in the cloud. Streamers, sessions, comments, and jobs sit in a local SQLite database in WAL mode. Client secrets and API keys are stored with Windows DPAPI for the current user. The site never shows a secret again after you save it.

**Video and chat fail apart.** Streamlink records the video for both services. Comments and live detection use a separate adapter: TikTokLive for TikTok LIVE, and the official TwitCasting API (Client ID and Client Secret) for TwitCasting. Each side has its own run, its own retry, and its own result. A comment outage does not discard the video. A video outage does not discard the chat already collected.

**The words are tied to the recording.** After a capture settles, comment SRT, speech SRT, and the merged ASS are produced for the spans that have something to subtitle. Speech is recognized with faster-whisper on each voiced span, so a cue stays inside that span and does not run on through the silence. The transcript is filed under the streamer’s name. It does not decide which person said each line. An NVIDIA GPU is used when one is available. You can choose the CPU instead. The model is downloaded when you ask for it, from Settings. Startup does not fetch a model on its own.

**The timeline is for checking, not just for storage.** Open a recording and read comments and speech on the recording clock. Shift a comment’s time, preview the shift, then save it back into the comment SRT. Play a spoken line. Search the same words across every recording you have kept.

**The page moves while the live is still going.** The site is server-rendered HTML plus a small script. One Server-Sent Events stream updates only the blocks that changed, so elapsed time, file size, and comment counts move without a reload and without a second web app to deploy.

**Windows is the machine it runs on.** The recorder is one Python 3.12 process: the site, the watch, and the jobs. A separate C++20 / Qt 6 program is the tray. The icon shows whether the app is watching, recording, writing subtitles, stopping, stopped, or in need of attention. Recording continues while the display is locked. Sleep and hibernate suspend the PC, so the recording pauses with them. FFmpeg and ffprobe check the media and pull out the audio used for speech. There is no container and no separate database server.

**The watch stays inside the services’ limits.** TikTok LIVE and TwitCasting are polled on their own schedules, with a shared budget per service, so a day of unattended watching does not turn into an open-ended flood of requests. DRM, CAPTCHA, sign-in walls, and region locks are left as they are. Record public streams, or streams you are allowed to keep.

Stopping a recording finishes the files already on disk and suppresses an automatic restart of that same live. The streamer’s settings stay as they were. Paste the URL when you want a new take. Deleting an archive removes the video, every subtitle, the comments, and the history of that stream together, and only when you confirm it.

## Screens

### Home

Paste a live URL, or see what was just saved. Length, size, comment count, and the four subtitle columns sit on one row.

![Home. A URL field to start a recording, and recent saves with length, size, comments, and subtitle columns.](docs/images/home.png)

### Streamers

Eight people in this sample, seven of them watched. Live, offline, error, and monitoring off are separate states. The panel on the right is the person you selected: check now, edit, and the takes you already have. Monitoring and automatic recording are two switches. Automatic recording collects video and comments together. Turning monitoring off keeps the recording switch’s saved value and disables the control until you watch them again.

![Streamers. A list with live status and two switches, and a detail panel for the selected person.](docs/images/streamers.png)

### Recordings

Every take in one list: who, when, how long, how large, how many comments, and whether each of the four subtitles is done, still running, or needs you. Filters cover the service, the person, and the takes that need attention.

![Recordings. Nine takes with comment counts and four subtitle states.](docs/images/recordings.png)

### Timeline

Comments on the recording clock, next to the speech cues. Switch to the extended ASS once it has been published. Correct a comment’s time, or pick voice samples and build the extended ASS, from the same page.

![Timeline. Comment lines with a recording timestamp, a kind, an author, and the text.](docs/images/timeline.png)

## Run it

Windows 11 x64. The default save folder is `D:\LiveRecorder`. Recording waits until that folder can be written. The default site is [http://127.0.0.1:8082](http://127.0.0.1:8082).

Start:

`windows\client\build\run\LiveRecorder.exe`

The icon appears in the notification area. If the recorder for this PC is already running, the tray attaches to it. If it is stopped, the tray starts it. Double-click the icon, or choose **管理画面を開く**, to open the site.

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
| システム | `/system` | See each service’s last success, free space, and the logs |
| 設定 | `/settings` | Save folder, speech model, typeface, credentials |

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
- コメント SRT。投稿者の名前と、録画上の時刻が付きます。
- 音声 SRT。動画の中の声を文字にしたものです。
- 統合 ASS。コメントと音声を一つの台本にまとめたものです。
- 拡張 ASS。声のサンプルをいくつか選んだあとで、別に作ります。通常のプレイヤーで開けて、配信をあとから読み返す入力にも使えます。

動画の録画とコメントの収集は別々の処理です。片方が不調でも、もう片方は続けられる範囲で続きます。書き終わったファイルは、その場所に残ります。あとの録画が、それを上書きすることはありません。

## 長く動かしておくための仕組み

**一台の PC に、一つの保管庫。** 管理画面は `127.0.0.1` だけを待ち受けます。画面にアカウントはなく、クラウドへの複製もありません。配信者、セッション、コメント、処理の記録は、この PC の SQLite（WAL）にあります。Client Secret や API キーは、今の Windows ユーザー向けの DPAPI で保存します。一度保存した秘密を、画面が再び表示することはありません。

**動画とコメントは、別々に失敗できる。** 動画は、どちらのサービスも Streamlink が録ります。配信の検知とコメントは、サービスごとの別経路です。TikTok LIVE は TikTokLive、ツイキャスは公式 API（Client ID と Client Secret）です。実行も、再試行も、結果も別々に残します。コメントが止まっても、録り終えた動画は捨てません。動画が止まっても、すでに集めたコメントは捨てません。

**言葉を、録画の時刻に結び付ける。** 収集が落ち着いたあと、字幕にする内容がある区間について、コメント SRT と音声 SRT と統合 ASS を作ります。音声は faster-whisper で、声のある区間ごとに認識します。一つの字幕が、無音をまたいで伸びません。本文の名前は配信者の登録名で、複数の話者の誰が話したかまでは分けません。NVIDIA の GPU があればそちらを使い、CPU を明示して選ぶこともできます。モデルは、設定から取得を頼んだときに取りに行きます。起動だけでは取りに行きません。

**タイムラインは、保存したあとに確かめる場所。** 録画を開くと、コメントと発話を録画の時刻で読めます。コメントの時刻をずらし、ずれた結果を見てから、コメント SRT へ保存できます。発話は試聴できます。残してある録画を横断して、同じ言葉を探せます。

**配信の途中でも、画面の数字が進む。** 管理画面は、サーバーが描いた HTML と、小さなスクリプトです。Server-Sent Events が一つだけ繋がり、変わった部分だけを差し替えます。経過時間、ファイルの大きさ、コメント件数は、ページを読み直さずに進みます。別に配布するフロントエンドはありません。

**動かす場所が Windows。** 録画する側は Python 3.12 のプロセス一つで、管理画面と監視と処理をまとめます。通知領域は、別プロセスの C++20 / Qt 6 です。アイコンは、監視中、録画中、字幕の処理中、停止の途中、停止済み、確認が必要な状態を分けて示します。画面ロックのあいだも録画は続きます。スリープと休止は PC ごと止まるので、録画もそこまでです。媒体の確認と、音声字幕に使う音声の取り出しは FFmpeg と ffprobe です。コンテナも、別のデータベースサーバーも使いません。

**監視は、サービスの枠の内側で続ける。** TikTok LIVE とツイキャスは、それぞれの周期で確認し、サービスごとの共有枠を守ります。付けっぱなしの一日が、際限のないリクエストにはなりません。DRM、CAPTCHA、サインインの壁、地域制限はそのまま残します。録る対象は、公開されている配信か、録画してよい配信です。

録画の停止は、すでに書けているファイルを確定し、同じ配信の自動録画をもう一度始めないようにします。配信者の設定はそのままです。もう一本録るときは、URL を貼ります。アーカイブの削除は、確認したときだけ行い、その配信の動画とすべての字幕とコメントと履歴をまとめて消します。

## 画面

### ホーム

配信の URL を貼るか、直前に残った録画を見ます。長さ、サイズ、コメント件数、4種の字幕が、一行に並びます。

![ホーム。録画を始める URL 欄と、長さ・サイズ・コメント・字幕の列を持つ最近の録画。](docs/images/home.png)

### 配信者

この見本は 8 名で、そのうち 7 名を監視しています。配信中、オフライン、エラー、監視 OFF は別の状態です。右のパネルが、選んだ人です。今すぐ確認、編集、すでに残っている録画を開きます。監視と自動録画は二つのスイッチです。自動録画をオンにすると、動画とコメントの両方を取得します。監視をオフにすると、自動録画の保存値は残したまま、再び監視するまで操作できなくなります。

![配信者。配信状態と二つのスイッチがある一覧と、選んだアカウントのパネル。](docs/images/streamers.png)

### 録画

残した取得を、一つの一覧にします。誰の、いつの、どのくらいの長さで、どのくらいの大きさで、コメントが何件で、4種の字幕が完了か、処理中か、手を入れる必要があるか。サービス、配信者、要対応で絞り込めます。

![録画。9件の取得と、コメント件数、4種の字幕の状態。](docs/images/recordings.png)

### タイムライン

コメントを、録画の時刻とともに読みます。発話の cue も同じ時刻の上に載ります。拡張 ASS を公開したあとは、そちらへ切り替えられます。コメントの時刻を補正するのも、声のサンプルを選んで拡張 ASS を作るのも、このページからです。

![タイムライン。録画上の時刻、種別、投稿者、本文が並んだコメント。](docs/images/timeline.png)

## 起動

Windows 11 x64。保存先の初期値は `D:\LiveRecorder` です。このフォルダへ書けないあいだ、録画は始まりません。管理画面の初期アドレスは [http://127.0.0.1:8082](http://127.0.0.1:8082) です。

次を起動します。

`windows\client\build\run\LiveRecorder.exe`

通知領域にアイコンが出ます。この PC の録画処理がすでに動いていれば、トレイはそれを使います。止まっていれば、トレイが起動します。アイコンのダブルクリックか、**管理画面を開く** で画面を開きます。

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
| システム | `/system` | サービスごとの最終成功、空き容量、ログを見る |
| 設定 | `/settings` | 保存先、音声のモデル、書体、認証情報を扱う |

### 字幕の時刻を音声に合わせる（任意・NVIDIA GPU のみ）

音声字幕の開始と終了を、Cohere Transcribe 2.0 の強制整列で音声に合わせ直せます。本文と字幕の区切りは変わりません。製品本体とは別の PyTorch 環境（`align-env`）を使うので、使う場合だけ次の2つを自分で行います。準備しなければ、今までどおりの時刻で字幕を出します（CPU を選んでいるときも同じです）。

1. 別環境を作ります（CUDA 13.0 版の PyTorch を取得するため数 GB かかります。NVIDIA ドライバーは 580 系以上が必要です）。

   ```powershell
   uv sync --project align-env --locked
   ```

2. **設定** の **モデル** にある「字幕の時刻合わせ（任意）」で、モデルを取得します（Apache 2.0、約4 GB）。

どちらもそろうと、これ以後に作る音声字幕から、認識のあとで自動的に時刻を合わせます。作り済みの字幕は、字幕を作り直したときだけ新しい方式になります。

アイコンの色、削除、復旧などの日常の操作は [通常運用マニュアル](manual/README.md) にあります。
