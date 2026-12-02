"""REDESIGN 第2段階の比較ページ生成（開発用・製品外）。

第1段階で利用者が選んだタイプA（Heritage Console — 既存UI継承型）の設計思想を継承した新規5案（A-1〜A-5）を、
ダッシュボード・配信者一覧・設定・録画履歴・字幕の5画面で描く。字幕は同じ画面の中で区間一覧と統合ビューワーを切り替える。
システム状態とログは部品見本。現行UIは BASELINE として並べ、選択候補に数えない。

    uv run --locked python ui/compare-redesign/stage2/build.py  ->  ui/compare-redesign/stage2/index.html
"""

import importlib.util
from html import escape
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE / "index.html"
VERSION = "stage2-v1 (2026-12-02)"

_spec = importlib.util.spec_from_file_location("stage1_build", HERE.parent / "stage1" / "build.py")
s1 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(s1)
badge, btn, ibtn, tg, av, ic = s1.badge, s1.btn, s1.ibtn, s1.tg, s1.av, s1.ic
head, panel, kv, capbar, breakdown = s1.head, s1.panel, s1.kv, s1.capbar, s1.breakdown
STREAMERS, SESS, KPI, SYS, ROWS, CAP = s1.STREAMERS, s1.SESS, s1.KPI, s1.SYS, s1.ROWS, s1.CAP
stm_badge, sess_badges, order_seg, field, savebar, notice = s1.stm_badge, s1.sess_badges, s1.order_seg, s1.field, s1.savebar, s1.notice

# ------------------------------------------------------------------ 追加の架空データ
# 録画履歴：(頭文字, 表示名, ID, サービス, 方式, 取得開始, 取得終了, 配信開始, 録画時間, サイズ, ファイル数, コメント数, 収集状態, 結果, 字幕3種, 日付グループ)
REC = [
    ("日", "日向そら", "sora_hinata", "TikTok", "自動", "12/02 13:45:08", "録画中", "12/02 13:45:08", "00:47:00", "1.27 GiB", 1, "1,284", "収集中", "rec", ("—", "—", "—"), "今日 12/02"),
    ("み", "みなと", "minato_k", "ツイキャス", "自動", "12/02 09:32:08", "11:04:08", "12/02 09:32:08", "01:32:00", "2.31 GiB", 1, "80", "収集完了", "ok", ("完了", "完了", "完了"), "今日 12/02"),
    ("は", "はるの台所", "haru_cooking", "TikTok", "自動", "12/02 05:32:08", "06:13:08", "12/02 05:32:08", "00:41:00", "1.03 GiB", 1, "35", "一部のみ", "ok", ("完了", "処理中", "待機中"), "今日 12/02"),
    ("あ", "あかりスタジオ", "akari_studio", "TikTok", "自動", "12/01 12:32:08", "14:42:08", "12/01 12:32:08", "02:10:00", "3.27 GiB", 2, "90", "収集完了", "ok", ("完了", "失敗", "部分結果"), "昨日 12/01"),
    ("と", "とても長い表示名の配信者さん（折返し確認用）", "very_long_streamer_identifier_for_layout_check", "TikTok", "インスタント", "12/01 08:32:08", "08:47:08", "12/01 08:32:08", "00:15:00", "386.2 MiB", 1, "0", "収集失敗", "ok", ("失敗", "発話なし", "対象なし"), "昨日 12/01"),
    ("日", "日向そら", "sora_hinata", "TikTok", "自動", "11/30 14:32:08", "17:32:08", "11/30 14:32:08", "03:00:00", "4.53 GiB", 1, "140", "収集完了", "ok", ("完了", "完了", "完了"), "11/30"),
    ("森", "森かえで", "kaede_mori", "ツイキャス", "自動", "11/29 14:32:08", "15:36:08", "11/29 14:32:08", "—", "—", 0, "22", "収集完了", "comment", ("保留", "保留", "保留"), "11/29"),
]
# 字幕の区間：(頭文字, 表示名, タイトル, 区間, サービス, 日時, ファイル名, コメントSRT, 音声SRT, ASS, 音声補足, 録画時間, 補正)
SEG = [
    ("み", "みなと", "架空配信 4", 1, "ツイキャス", "12/02 09:32", "minato_k_20261202_093208.mp4", "完了", "完了", "完了", "large-v3-turbo / CUDA · 42 cue", "01:32:00", "0 ms"),
    ("は", "はるの台所", "架空配信 5", 1, "TikTok", "12/02 05:32", "haru_cooking_20261202_053208.mp4", "完了", "処理中", "待機中", "large-v3-turbo / CUDA", "00:41:00", "0 ms"),
    ("あ", "あかりスタジオ", "架空配信 6", 1, "TikTok", "12/01 12:32", "akari_studio_20261201_123208.mp4", "完了", "失敗", "部分結果", "CUDAのメモリが不足しました", "02:10:00", "+1,200 ms"),
    ("と", "とても長い表示名の配信者さん（折返し確認用）", "架空配信 7", 1, "TikTok", "12/01 08:32", "very_long_streamer_identifier_for_layout_check_20261201_083208.mp4", "失敗", "発話なし", "対象なし", "large-v3-turbo / CUDA", "00:15:00", "0 ms"),
    ("日", "日向そら", "架空配信 8", 1, "TikTok", "11/30 14:32", "sora_hinata_20261130_143208.mp4", "完了", "完了", "完了", "large-v3-turbo / CUDA · 118 cue", "03:00:00", "−300 ms"),
]
COLLECTING = [("森", "森かえで", "ツイキャス", "12/02 14:20", "収集中", "312"), ("日", "日向そら", "TikTok", "12/02 13:45", "収集中", "1,284"), ("夜", "夜ふかしラジオ局", "TikTok", "12/02 12:34", "収集中", "2,031")]
COMMENT_ONLY = [("森", "森かえで", "ツイキャス", "11/29 14:32", "収集完了", "22")]
# 統合ビューワー：(絶対時刻, 相対時刻, 種別, 投稿者, ID, 本文)
LONG = "長文コメントの表示確認です。改行なしで長い本文が続いたときに、列幅と折返しが崩れないか、時刻と投稿者の列が揃ったままかを確認するための文章です。"
CUES = [
    ("09:32:23.000", "00:00:15.000", "c", "視聴者1", "viewer1", "こんにちは！"),
    ("09:32:31.200", "00:00:23.200", "s", "音声", "", "はい、こんばんは。今日はゆっくり話していきます。"),
    ("09:32:46.000", "00:00:38.000", "c", "視聴者2", "viewer2", "今日も楽しみにしてました"),
    ("09:33:09.000", "00:01:01.000", "c", "視聴者3", "viewer3", "音量ちょうどいいです"),
    ("09:33:14.500", "00:01:06.500", "s", "音声", "", "音量大丈夫そうですね、ありがとうございます。"),
    ("09:33:32.000", "00:01:24.000", "c", "視聴者4", "viewer4", "8888888"),
    ("09:35:04.000", "00:02:56.000", "c", "視聴者1", "viewer1", LONG),
    ("09:35:10.800", "00:03:02.800", "s", "音声", "", "長いコメントありがとう。ちゃんと読んでますよ。"),
    ("09:35:27.000", "00:03:19.000", "c", "視聴者2", "viewer2", "おつかれさまでした"),
]
SUB_KIND = s1.SUB_KIND


def chip(label, value):
    return s1.sub_chip(label, value) if value in SUB_KIND else f'<span class="sc sc-idle"><span class="sc-l">{label}</span>{value}</span>'


def chips3(v):
    return f'<span class="scs">{chip("コメント", v[0])}{chip("音声", v[1])}{chip("ASS", v[2])}</span>'


def stbadge(v):
    k = SUB_KIND.get(v, "idle")
    kind = {"ok": "ok", "run": "cmt", "idle": "idle", "err": "err", "warn": "warn"}[k]
    return badge(kind, v, k == "run")


def rec_result(r):
    return {"rec": badge("rec", "録画中", True), "ok": badge("ok", "録画あり"), "comment": badge("idle", "録画なし・コメントあり")}[r[13]]


def sel(label, value="すべて", wide=False):
    return f'<label class="fld{" grow" if wide else ""}"><span>{label}</span><span class="sel">{value}<i>▾</i></span></label>'


def date(label):
    return f'<label class="fld"><span>{label}</span><span class="inp num">yyyy/mm/dd</span></label>'


def rec_filters(compact=False):
    return (f'<div class="tool">{sel("サービス")}{sel("録画方式")}{sel("状態")}{sel("配信者", wide=True)}{date("開始日")}{date("終了日")}{btn("絞り込む")}</div>')


def sub_filters():
    return (f'<div class="tool">{sel("サービス")}{sel("コメントSRT")}{sel("音声SRT")}{sel("統合ASS")}{sel("配信者", wide=True)}'
            f'<label class="fld"><span>セッションID</span><span class="inp">32桁のID</span></label>{btn("絞り込む")}</div>')


def sub_head_acts():
    return btn("横断検索", icon="search") + btn("失敗した1件を一括再試行", "pri")


def view_switch(cur):
    a, b = ("on", "") if cur == "list" else ("", "on")
    return (f'<span class="seg vs" role="group" aria-label="字幕の表示"><button type="button" class="{a}" data-vs="list">区間一覧</button>'
            f'<button type="button" class="{b}" data-vs="viewer">統合ビューワー</button></span>')


def sub_strip():
    return ('<div class="sstrip">' + "".join(f'<div class="{k}"><span>{a}</span><b class="num">{b}</b></div>' for k, a, b in
            [("run", "待機・処理中", "1 件"), ("ok", "完了", "2 件"), ("bad", "保留・失敗", "1 件"), ("idle", "対象外（発話なし）", "1 件")]) + "</div>")


def seg_actions(s, icons=False):
    dis = s[8] == "処理中"
    if icons:
        return f'<span class="ia">{ibtn("mic", s[1] + "の音声SRTを再生成")}{ibtn("cc", s[1] + "の統合ASSを再生成")}{ibtn("chev", s[1] + "をビューワーで開く")}</span>'
    d = " disabled" if dis else ""
    return (f'<div class="acts nowrap"><button type="button" class="btn sm"{d}>音声SRT再生成</button><button type="button" class="btn sm"{d}>統合ASS再生成</button></div>')


def collecting_tables():
    rows = "".join(f'<tr><td><div class="pe c">{av(c[0], "sm")}<a href="#">{c[1]}</a></div></td><td class="sub">{c[2]}</td><td class="num">{c[3]}</td><td>{badge("cmt", c[4], True)}</td><td class="num rt">{c[5]}</td></tr>' for c in COLLECTING)
    rows2 = "".join(f'<tr><td><div class="pe c">{av(c[0], "sm")}<a href="#">{c[1]}</a></div></td><td class="sub">{c[2]}</td><td class="num">{c[3]}</td><td>{badge("ok", c[4])}</td><td class="num rt">{c[5]}</td></tr>' for c in COMMENT_ONLY)
    th = '<thead><tr><th>配信者</th><th>サービス</th><th>開始</th><th>収集状態</th><th class="rt">保存件数</th></tr></thead>'
    return (panel("収集中（区間未確定）<span class=cnt>3</span>", f'<div class="tw"><table class="tbl d">{th}<tbody>{rows}</tbody></table></div>', "", "np")
            + panel("動画なし（コメントのみ）<span class=cnt>1</span>", f'<div class="tw"><table class="tbl d">{th}<tbody>{rows2}</tbody></table></div>', "", "np"))


def pager(n, unit="件"):
    pages = max(1, -(-n // 50))  # 既定50件ページング
    nxt = "" if pages > 1 else " disabled"
    return (f'<div class="pgr"><span class="sub">全 {n} {unit} · 1 / {pages} ページ</span><span class="acts"><button type="button" class="btn sm" disabled>前へ</button>'
            f'<button type="button" class="btn sm"{nxt}>次へ</button></span></div>')


# ---- 統合ビューワー（共通の中身。変種は配置を変える）
def viewer_summary():
    s = SEG[0]
    return (f'<div class="vsum"><div><span class="sub">コメントSRT</span><b>{stbadge("完了")} 80 件</b></div><div><span class="sub">音声SRT</span><b>{stbadge("完了")} 42 cue</b></div>'
            f'<div><span class="sub">統合ASS</span><b>{stbadge("完了")}</b></div></div>')


def viewer_notes():
    return ('<ul class="vnotes"><li>時刻基準は未確認。保存済みの補正は 0 ms。ファイル外 0 件、受信時刻 0 件（区間内）。</li>'
            '<li>媒体は書込期間より1.0秒長い。この差は補正へ自動では入れません。</li><li>ツイキャスの投稿時刻は秒単位です。</li></ul>')


def sync_ctl(stack=False):
    return (f'<div class="sync{" stack" if stack else ""}"><label class="fld"><span>コメント同期補正（ms）</span><span class="inp num grp">0<span class="unit">ms</span></span></label>'
            f'<div class="acts">{btn("−100", "", True)}{btn("−10", "", True)}{btn("+10", "", True)}{btn("+100", "", True)}{btn("リセット", "", True)}</div>'
            f'<div class="acts">{btn("プレビューに反映")}{btn("保存して再生成", "pri")}</div>'
            '<p class="sub">正の値でコメントを遅らせ、負の値で早めます。音声の時刻は変わりません。プレビューはファイルを変更しません。</p></div>')


def viewer_filters():
    return f'<div class="tool">{sel("種別")}<label class="fld grow"><span>本文</span><span class="inp">{ic("search")}本文で絞り込み</span></label>{btn("絞り込む")}</div>'


def cue_kind(k):
    return '<span class="kd k-c">コメント</span>' if k == "c" else '<span class="kd k-s">発話</span>'


def cue_table(style="std"):
    rows = ""
    for c in CUES:
        who = f'<span class="ell">{c[3]}</span><span class="sub">@{c[4]}</span>' if c[4] else f'<span class="sub">{c[3]}</span>'
        if style == "cd":
            rows += f'<tr class="cue {c[2]}"><td class="num">{c[0]}</td><td class="num sub">{c[1]}</td><td>{cue_kind(c[2])}</td><td class="who">{who}</td><td class="body">{c[5]}</td></tr>'
        else:
            rows += (f'<tr class="cue {c[2]}"><td class="num"><b>{c[0]}</b><div class="sub">{c[1]}</div></td><td>{cue_kind(c[2])}</td>'
                     f'<td class="who">{who}</td><td class="body">{c[5]}</td></tr>')
    th = ('<tr><th>絶対時刻</th><th>相対時刻</th><th>種別</th><th>投稿者</th><th>本文</th></tr>' if style == "cd"
          else '<tr><th>絶対時刻／相対時刻</th><th>種別</th><th>投稿者</th><th>本文</th></tr>')
    return f'<div class="tw"><table class="tbl cues {style}"><thead>{th}</thead><tbody>{rows}</tbody></table></div>'


def viewer_links():
    return btn("コメント原文", "", True) + btn("録画詳細", "", True)


# ==================================================================== A-1 Heritage Standard
def a1_dash():
    side = panel("保存容量", capbar() + breakdown(), btn("照合", "", True)) + panel("システム・字幕・外部", kv(SYS), btn("システム状態", "", True))
    return (head("ダッシュボード", s1.PRI + s1.SEC, "監視・録画・コメント収集の稼働状況") + notice() + s1.kpi_cards()
            + f'<div class="g21"><div class="col">{panel("稼働中セッション <span class=cnt>3</span>", s1.t_sessions(), btn("録画履歴", "", True))}'
            f'{panel("直近の録画履歴", s1.t_hist(), btn("すべて表示", "lnk", True))}</div><div class="col">{side}</div></div>')


def a1_stm():
    rows = ""
    for s in STREAMERS:
        rows += (f'<tr><td><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]} · <a href="#">履歴</a></div></div></div></td>'
                 f'<td>{stm_badge(s[6])}</td><td>{tg(s[4], "監視")}</td><td>{tg(s[5], "自動録画", not s[4])}</td>'
                 f'<td class="sub num">確認 {s[7]}<br>配信 {s[8]} · 録画 {s[9]}</td><td class="rt"><div class="acts">{btn("確認", "", True)}{btn("編集", "", True)}{ibtn("more", s[1] + "の操作（削除）")}</div></td></tr>')
    t = ('<div class="tw"><table class="tbl"><thead><tr><th>配信者</th><th>状態</th><th>監視</th><th>自動録画</th><th>最終確認・配信・録画</th><th class="rt"><span class="sr-only">操作</span></th></tr></thead>'
         f'<tbody>{rows}</tbody></table></div>')
    tools = f'<div class="tool">{sel("サービス")}{sel("監視")}<label class="fld grow"><span>検索（ID・表示名）</span><span class="inp">{ic("search")}名前またはID</span></label>{btn("絞り込む")}</div>'
    return head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus"), "監視対象のアカウントと自動録画の有無") + tools + panel("", s1.stm_summary() + t, "", "np")


def a1_set():
    return s1.settings_std("icons", "std")


def a1_rec():
    rows = ""
    for r in REC:
        rows += (f'<tr><td><div class="pe">{av(r[0])}<div class="mn0"><a class="ell" href="#">{r[1]}</a><div class="sub ell">{r[3]} · {r[4]} · @{r[2]}</div></div></div></td>'
                 f'<td class="num">取得 {r[5]} — {r[6]}<div class="sub">配信 {r[7]}</div></td><td class="num rt">{r[8]}</td><td class="num rt">{r[9]}<div class="sub">{r[10]} ファイル</div></td>'
                 f'<td class="num rt"><a href="#">{r[11]} 件</a><div class="sub">{r[12]}</div></td><td>{rec_result(r)}</td><td>{chips3(r[14])}</td></tr>')
    t = ('<div class="tw"><table class="tbl"><thead><tr><th>配信者・方式</th><th>取得・配信日時</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th class="rt">コメント</th><th>取得結果</th><th>字幕（コメント・音声・ASS）</th></tr></thead>'
         f'<tbody>{rows}</tbody></table></div>')
    return head("録画履歴", "", "確定した録画と、取得の結果・3種字幕の状態") + panel("", rec_filters(), "", "flt") + panel("取得履歴 <span class=cnt>7</span>", t + pager(7), "", "np")


def a1_sub(mode):
    if mode == "list":
        rows = ""
        for s in SEG:
            rows += (f'<tr><td><div class="mn0"><a href="#">{s[1]}</a> <span class="sub">/ {s[2]} / 区間{s[3]}</span><div class="sub ell">{s[4]} · {s[5]} · {s[6]}</div></div></td>'
                     f'<td>{stbadge(s[7])}</td><td>{stbadge(s[8])}<div class="sub ell">{s[10]}</div></td><td>{stbadge(s[9])}</td><td class="num rt">{s[11]}</td><td class="num rt">{s[12]}</td><td class="rt">{seg_actions(s)}</td></tr>')
        t = ('<div class="tw"><table class="tbl"><thead><tr><th>配信者／タイトル／区間</th><th>コメントSRT</th><th>音声SRT</th><th>統合ASS</th><th class="rt">録画時間</th><th class="rt">補正</th><th class="rt"><span class="sr-only">操作</span></th></tr></thead>'
             f'<tbody>{rows}</tbody></table></div>')
        body = panel("", sub_filters(), "", "flt") + sub_strip() + panel("録画区間ごとの字幕 <span class=cnt>5</span>", t + pager(5, "区間"), "", "np") + collecting_tables()
    else:
        s = SEG[0]
        body = (panel(f"{s[1]} · 区間{s[3]}", f'<div class="sub">{s[4]} · {s[5]} · 録画時間 {s[11]} · {s[6]}</div>' + viewer_summary() + viewer_notes(), viewer_links())
                + panel("同期補正", sync_ctl()) + panel("時系列 <span class=cnt>122</span>", viewer_filters() + cue_table() + pager(122), "", "np"))
    return head("字幕", view_switch(mode) + sub_head_acts(), "録画区間ごとのコメントSRT・音声SRT・統合ASS") + body


# ==================================================================== A-2 Heritage Grouped
def a2_dash():
    return s1.A2()[0].split('<main class="mn">', 1)[1].rsplit("</main>", 1)[0]


def a2_stm():
    return s1.A2()[1]


def a2_set():
    return s1.A2()[2]


def a2_rec():
    out, cur = "", None
    for r in REC:
        if r[15] != cur:
            cur = r[15]
            n = sum(1 for x in REC if x[15] == cur)
            out += f'<div class="gh"><span>{cur}</span><span class="sub">{n} セッション</span></div>'
        out += (f'<div class="rg"><div class="pe">{av(r[0])}<div class="mn0"><a class="ell" href="#">{r[1]}</a><div class="sub ell">{r[3]} · {r[4]} · 取得 {r[5]} — {r[6]}</div></div></div>'
                f'<div class="nm3"><span><b class="num">{r[8]}</b><small>録画時間</small></span><span><b class="num">{r[9]}</b><small>{r[10]} ファイル</small></span>'
                f'<span><b class="num"><a href="#">{r[11]}</a></b><small>{r[12]}</small></span></div><div class="rgs">{rec_result(r)}{chips3(r[14])}</div>{ibtn("chev", r[1] + "の録画詳細")}</div>')
    return head("録画履歴") + panel("", rec_filters(), "", "flt") + panel("", out + pager(7), "", "grp np")


def a2_sub(mode):
    if mode == "list":
        out = ""
        for s in SEG:
            out += (f'<div class="sgr"><div class="mn0"><div><a href="#">{s[1]}</a><span class="sub"> · {s[2]} · 区間{s[3]}</span></div><div class="sub ell">{s[4]} · {s[5]} · {s[11]} · 補正 {s[12]}</div></div>'
                    f'<div class="s3"><div><span class="sub">コメントSRT</span>{stbadge(s[7])}</div><div><span class="sub">音声SRT</span>{stbadge(s[8])}<small class="sub ell">{s[10]}</small></div><div><span class="sub">統合ASS</span>{stbadge(s[9])}</div></div>'
                    f'{seg_actions(s)}</div>')
        body = (panel("", sub_filters(), "", "flt") + sub_strip()
                + panel("録画区間ごとの字幕", out + pager(5, "区間"), "", "grp np") + f'<div class="g2 mt16">{collecting_tables()}</div>')
    else:
        s = SEG[0]
        left = panel("時系列", viewer_filters() + cue_table() + pager(122), "", "np")
        right = panel(f"{s[1]} · 区間{s[3]}", f'<div class="sub">{s[5]} · {s[11]}</div>' + viewer_summary() + viewer_notes(), viewer_links(), "grp") + panel("コメント同期補正", sync_ctl(True), "", "grp")
        body = f'<div class="g21 vw"><div class="col">{left}</div><div class="col stick">{right}</div></div>'
    return head("字幕", view_switch(mode) + sub_head_acts()) + body


# ==================================================================== A-3 Heritage Compact
def a3_summary(items):
    return '<div class="il">' + "".join(f'<span>{a} <b class="num">{b}</b></span>' for a, b in items) + "</div>"


def a3_dash():
    line = a3_summary([(a, b) for _, a, b, _ in KPI] + [("保存容量", CAP["used"]), ("空き", CAP["free"])])
    side = f'<div class="sec"><h2>保存容量</h2>{capbar()}{breakdown()}</div><div class="sec"><h2>システム・字幕・外部</h2>{kv(SYS)}</div>'
    hist = "".join(f'<tr><td><a class="ell" href="#">{r[1]}</a><div class="sub">{r[3]} · {r[4]}</div></td><td class="num sub">{r[5]}</td><td class="num rt">{r[8]}</td><td class="num rt">{r[9]}</td><td>{rec_result(r)}</td><td>{chips3(r[14])}</td></tr>' for r in REC[1:6])
    t2 = f'<div class="tw"><table class="tbl d"><thead><tr><th>配信者</th><th>取得</th><th class="rt">時間</th><th class="rt">サイズ</th><th>結果</th><th>字幕</th></tr></thead><tbody>{hist}</tbody></table></div>'
    return (head("ダッシュボード", s1.PRI + btn("配信者を追加・管理")) + line + notice()
            + f'<div class="g31"><div><div class="sec"><h2>稼働中 <span class="mut">3</span></h2>{s1.t_sessions()}</div><div class="sec"><h2>直近の録画 <span class="mut">5</span></h2>{t2}</div></div><div>{side}</div></div>')


def a3_stm():
    rows = ""
    for s in STREAMERS:
        rows += (f'<tr><td><div class="pe c">{av(s[0], "sm")}<a class="ell" href="#">{s[1]}</a></div></td><td class="sub ell">{s[3]} · @{s[2]}</td><td>{stm_badge(s[6])}</td>'
                 f'<td>{tg(s[4], "監視")}</td><td>{tg(s[5], "自動録画", not s[4])}</td><td class="num sub">{s[7]}</td><td class="num sub">{s[8]}</td><td class="num sub">{s[9]}</td>'
                 f'<td class="rt"><span class="ia">{ibtn("check", s[1] + "を確認")}{ibtn("more", s[1] + "の操作")}</span></td></tr>')
    t = ('<div class="tw"><table class="tbl d"><thead><tr><th>配信者</th><th>サービス・ID</th><th>状態</th><th>監視</th><th>自動録画</th><th>確認</th><th>最終配信</th><th>最終録画</th><th></th></tr></thead>'
         f'<tbody>{rows}</tbody></table></div>')
    tools = f'<div class="tool c"><span class="inp grow">{ic("search")}名前またはID</span><span class="sel">サービス：すべて<i>▾</i></span><span class="sel">監視：すべて<i>▾</i></span>{order_seg()}{btn("配信者を追加", "pri", True, "plus")}</div>'
    return head("配信者一覧") + a3_summary([("登録", "8"), ("配信中", "3"), ("監視停止", "1"), ("エラー", "1")]) + tools + t


def a3_set():
    out = ""
    for r in ROWS:
        mod = '<i class="chgm"></i>' if r[7] else ""
        out += f'<div class="srw b1"><div class="sl"><b>{r[0]}</b>{mod}<span class="sub">{r[1]}</span></div><div class="sv">{field(r)}</div><span class="sub">{r[5]} · 初期値 {r[6]}</span></div>'
    return head("設定") + f'<div class="sg c">{s1.cat_nav("icons")}<div class="sgc"><h2 class="hh">録画・保存</h2><div class="srs c">{out}</div>{savebar("c")}</div></div>'


def a3_rec():
    rows = ""
    for r in REC:
        rows += (f'<tr><td><div class="pe c">{av(r[0], "sm")}<a class="ell" href="#">{r[1]}</a></div></td><td class="sub">{r[3]} · {r[4]}</td><td class="num">{r[5]}<span class="sub"> — {r[6]}</span></td>'
                 f'<td class="num rt">{r[8]}</td><td class="num rt">{r[9]}<span class="sub"> · {r[10]}</span></td><td class="num rt"><a href="#">{r[11]}</a><span class="sub"> · {r[12]}</span></td><td>{rec_result(r)}</td><td>{chips3(r[14])}</td></tr>')
    t = ('<div class="tw"><table class="tbl d"><thead><tr><th>配信者</th><th>サービス・方式</th><th>取得</th><th class="rt">時間</th><th class="rt">サイズ · ファイル</th><th class="rt">コメント · 収集</th><th>結果</th><th>字幕</th></tr></thead>'
         f'<tbody>{rows}</tbody></table></div>')
    tools = (f'<div class="tool c"><span class="sel">サービス：すべて<i>▾</i></span><span class="sel">方式：すべて<i>▾</i></span><span class="sel">状態：すべて<i>▾</i></span>'
             f'<span class="sel grow">配信者：すべて<i>▾</i></span><span class="inp num">開始日</span><span class="inp num">終了日</span>{btn("絞り込む", "", True)}</div>')
    return head("録画履歴") + a3_summary([("全", "7 件"), ("録画あり", "5"), ("録画中", "1"), ("録画なし", "1")]) + tools + t + pager(7)


def a3_sub(mode):
    if mode == "list":
        rows = ""
        for s in SEG:
            rows += (f'<tr><td><a class="ell" href="#">{s[1]}</a></td><td class="sub">{s[2]} · 区間{s[3]}</td><td class="num sub">{s[5]}</td><td>{stbadge(s[7])}</td>'
                     f'<td>{stbadge(s[8])}</td><td class="sub ell">{s[10]}</td><td>{stbadge(s[9])}</td><td class="num rt">{s[11]}</td><td class="num rt">{s[12]}</td><td class="rt">{seg_actions(s, True)}</td></tr>')
        t = ('<div class="tw"><table class="tbl d"><thead><tr><th>配信者</th><th>タイトル・区間</th><th>日時</th><th>コメント</th><th>音声</th><th>音声の詳細</th><th>ASS</th><th class="rt">時間</th><th class="rt">補正</th><th></th></tr></thead>'
             f'<tbody>{rows}</tbody></table></div>')
        tools = (f'<div class="tool c"><span class="sel">サービス<i>▾</i></span><span class="sel">コメントSRT<i>▾</i></span><span class="sel">音声SRT<i>▾</i></span><span class="sel">ASS<i>▾</i></span>'
                 f'<span class="sel grow">配信者：すべて<i>▾</i></span><span class="inp">セッションID</span>{btn("絞り込む", "", True)}</div>')
        body = (a3_summary([("待機・処理中", "1"), ("完了", "2"), ("保留・失敗", "1"), ("対象外", "1")]) + tools + t + pager(5, "区間")
                + f'<div class="g2">{collecting_tables()}</div>')
    else:
        s = SEG[0]
        bar = (f'<div class="vbar"><b>{s[1]} · 区間{s[3]}</b><span class="sub">{s[5]} · {s[11]}</span>{stbadge("完了")}<span class="sub">コメント 80</span>{stbadge("完了")}<span class="sub">音声 42 cue</span>'
               f'{stbadge("完了")}<span class="sub">ASS</span><span class="sp"></span>{viewer_links()}</div>')
        sync = (f'<div class="tool c"><span class="sub">同期補正</span><span class="inp num grp">0<span class="unit">ms</span></span>{btn("−100", "", True)}{btn("−10", "", True)}{btn("+10", "", True)}{btn("+100", "", True)}{btn("リセット", "", True)}'
                f'{btn("プレビュー", "", True)}{btn("保存して再生成", "pri", True)}<span class="sp"></span><span class="sel">種別<i>▾</i></span><span class="inp">{ic("search")}本文</span></div>')
        body = bar + sync + '<p class="sub vn">時刻基準は未確認 · 保存済みの補正 0 ms · 媒体は書込期間より1.0秒長い · ツイキャスの投稿時刻は秒単位</p>' + cue_table("cd") + pager(122)
    return head("字幕", view_switch(mode) + sub_head_acts()) + body


# ==================================================================== A-4 Heritage Inspector（一覧＋右の詳細）
def insp(title, sub, inner, acts=""):
    return f'<aside class="insp"><div class="ih"><div><h2>{title}</h2><div class="sub">{sub}</div></div><div class="acts">{acts}</div></div>{inner}</aside>'


def a4_dash():
    s = SESS[0]
    rows = ""
    for i, x in enumerate(SESS):
        rows += (f'<tr class="{"selr" if i == 0 else ""}"><td><div class="pe">{av(x[0])}<div><a href="#">{x[1]}</a><div class="sub">{x[2]} · {x[3]} · 開始 {x[4]}</div></div></div></td>'
                 f'<td class="num rt">{x[5]}</td><td class="num rt">{x[6]}</td><td class="num rt">{x[7]}</td></tr>')
    t = f'<div class="tw"><table class="tbl"><thead><tr><th>稼働中の配信者</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th class="rt">コメント</th></tr></thead><tbody>{rows}</tbody></table></div>'
    detail = insp(s[1], f"{s[2]} · {s[3]} · 開始 {s[4]}", f'<div class="ib2">{sess_badges(s)}</div>'
                  + kv([("録画時間", s[5]), ("サイズ（未確定）", s[6]), ("コメント", s[7] + " 件"), ("最終書込", "14:32:07"), ("コメント最終受信", "14:32:04")])
                  + f'<div class="il2"><a href="#">{ic("film")}録画セッションの詳細</a><a href="#">{ic("cc")}コメント原文</a><a href="#">{ic("users")}配信者の設定</a></div>', btn("録画を停止", "dng-o"))
    sysp = panel("保存容量", capbar() + breakdown(), btn("照合", "", True)) + panel("システム・字幕・外部", kv(SYS), btn("システム状態", "", True))
    return (head("ダッシュボード", s1.PRI + s1.SEC) + notice() + s1.kpi_cards()
            + f'<div class="g3i"><div class="col">{panel("稼働中セッション <span class=cnt>3</span>", t, "", "np")}{panel("直近の録画履歴", s1.t_hist(), btn("すべて表示", "lnk", True), "np")}</div>{detail}</div>'
            + f'<div class="g2 mt16">{sysp}</div>')


def a4_stm():
    rows = ""
    for i, s in enumerate(STREAMERS):
        rows += (f'<tr class="{"selr" if i == 3 else ""}"><td><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]}</div></div></div></td>'
                 f'<td>{stm_badge(s[6])}</td><td>{tg(s[4], "監視")}</td><td>{tg(s[5], "自動録画", not s[4])}</td></tr>')
    t = f'<div class="tw"><table class="tbl"><thead><tr><th>配信者</th><th>状態</th><th>監視</th><th>自動録画</th></tr></thead><tbody>{rows}</tbody></table></div>'
    s = STREAMERS[3]
    d = insp(s[1], f"{s[3]} · @{s[2]}", '<div class="err-in">' + ic("alert") + f'<span>監視で3回続けて接続がタイムアウトしました（最終確認 {s[7]}）</span></div>'
             + kv([("最終確認", s[7]), ("最終配信", s[8]), ("最終録画", s[9]), ("連続失敗", "3 回")]) + f'<div class="il2"><a href="#">{ic("film")}録画履歴（7件）</a></div>',
             btn("確認", "", True) + btn("編集", "", True) + btn("削除", "dng-o", True))
    tools = f'<div class="tool">{sel("サービス")}{sel("監視")}<label class="fld grow"><span>検索（ID・表示名）</span><span class="inp">{ic("search")}名前またはID</span></label>{btn("絞り込む")}</div>'
    return head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + tools + f'<div class="g3i">{panel("", s1.stm_summary() + t, "", "np")}{d}</div>'


def a4_set():
    r = ROWS[2]
    out = ""
    for x in ROWS:
        mod = '<i class="chgm"></i>' if x[7] else ""
        out += f'<div class="srw e1{" act" if x[7] else ""}"><div class="sl"><b>{x[0]}{mod}</b><div class="sub">{x[1]}</div></div><div class="sv">{field(x)}</div></div>'
    d = insp(r[0], r[1], kv([("保存済みの値", "5 GiB"), ("編集中の値", "20 GiB"), ("初期値", "5 GiB"), ("反映時期", r[5])]) + capbar()
             + '<p class="sub">現在の空きは 310.21 GiB。20 GiB に上げても新規録画は抑止されません。</p>')
    return head("設定") + f'<div class="sg">{s1.cat_nav("icons")}<div class="g3i s"><div class="sgc">{panel("録画・保存", out, "", "np")}{savebar()}</div>{d}</div></div>'


def a4_rec():
    rows = ""
    for i, r in enumerate(REC):
        rows += (f'<tr class="{"selr" if i == 3 else ""}"><td><div class="pe">{av(r[0])}<div class="mn0"><a class="ell" href="#">{r[1]}</a><div class="sub ell">{r[3]} · {r[4]} · {r[5]}</div></div></div></td>'
                 f'<td class="num rt">{r[8]}</td><td class="num rt">{r[9]}</td><td>{rec_result(r)}</td><td>{chips3(r[14])}</td></tr>')
    t = f'<div class="tw"><table class="tbl"><thead><tr><th>配信者・方式・取得</th><th class="rt">時間</th><th class="rt">サイズ</th><th>結果</th><th>字幕</th></tr></thead><tbody>{rows}</tbody></table></div>'
    r = REC[3]
    segs = ('<table class="tbl d"><thead><tr><th>区間</th><th class="rt">時間・サイズ</th><th></th></tr></thead><tbody>'
            '<tr><td>区間1<div class="sub">akari_studio_20261201_123208.mp4</div></td><td class="num rt">01:20:00<div class="sub">2.02 GiB</div></td><td class="rt">' + btn("字幕", "", True) + '</td></tr>'
            '<tr><td>区間2<div class="sub">akari_studio_20261201_135208.mp4</div></td><td class="num rt">00:50:00<div class="sub">1.25 GiB</div></td><td class="rt">' + btn("字幕", "", True) + "</td></tr></tbody></table>")
    d = insp(r[1] + " の録画セッション", f"{r[3]} · {r[4]} · 取得 {r[5]} — {r[6]}",
             f'<div class="ib2">{rec_result(r)}{chips3(r[14])}</div>' + kv([("配信タイトル", "架空配信 6"), ("コメント収集", f"{r[12]} · {r[11]} 件"), ("録画再接続 / 終了理由", "0 回 · —")]) + segs
             + f'<div class="danger"><b>アーカイブの削除</b><span class="sub">動画、すべての字幕、コメント、録画履歴をまとめて削除します。</span>{btn("アーカイブを削除", "dng-o", True)}</div>',
             btn("詳細ページ", "", True))
    return head("録画履歴") + panel("", rec_filters(), "", "flt") + f'<div class="g3i">{panel("取得履歴 <span class=cnt>7</span>", t + pager(7), "", "np")}{d}</div>'


def a4_sub(mode):
    if mode == "list":
        rows = ""
        for i, s in enumerate(SEG):
            rows += (f'<tr class="{"selr" if i == 2 else ""}"><td><div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[2]} · 区間{s[3]} · {s[5]}</div></div></td>'
                     f'<td>{chips3((s[7], s[8], s[9]))}</td><td class="num rt">{s[11]}</td></tr>')
        t = f'<div class="tw"><table class="tbl"><thead><tr><th>配信者／区間</th><th>字幕（コメント・音声・ASS）</th><th class="rt">時間</th></tr></thead><tbody>{rows}</tbody></table></div>'
        s = SEG[2]
        d = insp(f"{s[1]} · 区間{s[3]}", f"{s[4]} · {s[5]} · {s[6]}", kv([("コメントSRT", "完了 · 90 件"), ("音声SRT", "失敗"), ("統合ASS", "部分結果"), ("補正", s[12])])
                 + f'<div class="err-in">{ic("alert")}<span>音声SRT：{s[10]}</span></div><div class="acts">{btn("音声SRT再生成", "", True)}{btn("統合ASS再生成", "", True)}</div>',
                 btn("ビューワーで開く", "pri", True))
        body = panel("", sub_filters(), "", "flt") + sub_strip() + f'<div class="g3i">{panel("録画区間ごとの字幕 <span class=cnt>5</span>", t + pager(5, "区間"), "", "np")}{d}</div>' + f'<div class="g2 mt16">{collecting_tables()}</div>'
    else:
        rail = "".join(f'<a class="li{" act" if i == 0 else ""}" href="#"><b class="ell">{s[1]}</b><span class="sub">{s[5]} · 区間{s[3]}</span>{chips3((s[7], s[8], s[9]))}</a>' for i, s in enumerate(SEG))
        s = SEG[0]
        main = panel(f"{s[1]} · 区間{s[3]}", viewer_summary() + viewer_filters() + cue_table() + pager(122), viewer_links(), "np")
        side = panel("コメント同期補正", sync_ctl(True)) + panel("この区間の注記", viewer_notes())
        body = f'<div class="g4v"><nav class="rail2" aria-label="区間">{rail}</nav><div class="col">{main}</div><div class="col">{side}</div></div>'
    return head("字幕", view_switch(mode) + sub_head_acts()) + body


# ==================================================================== A-5 Heritage Editorial（文字と余白で階層を作る）
def a5_lead(text, sub=""):
    return f'<div class="lead"><p>{text}</p><span class="sub">{sub}</span></div>'


def a5_dash():
    lead = a5_lead('<b class="rec-t">3件を録画中</b>、<b>3件</b>からコメントを収集しています。注意が<b class="err-t">1件</b>あります。', "監視対象 7 / 登録 8 · 字幕生成中 1 · 表示時点 14:32:08")
    kp = '<div class="kp">' + "".join(f'<div><span class="sub">{a}</span><b class="num">{b}</b><span class="sub">{c}</span></div>' for _, a, b, c in KPI) + "</div>"
    rows = ""
    for s in SESS:
        rows += (f'<div class="hl ss"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div>{sess_badges(s)}'
                 f'<span class="num">{s[5]}</span><span class="num mut">{s[6]}</span><span class="num mut">{s[7]} 件</span>{btn("停止", "dng-o", True)}</div>')
    hist = "".join(f'<div class="hl s2"><div class="mn0"><a class="ell" href="#">{r[1]}</a><div class="sub">{r[3]} · {r[4]} · {r[5]}</div></div><span class="num">{r[8]}</span>{chips3(r[14])}</div>' for r in REC[1:5])
    return (head("ダッシュボード", s1.PRI + s1.SEC) + lead + kp + notice()
            + f'<section class="hn"><div class="hnh"><h2>稼働中</h2><span class="sub">3件</span></div>{rows}</section>'
            + f'<div class="g2"><section class="hn"><div class="hnh"><h2>最近の録画</h2><a href="#" class="sub">すべて</a></div>{hist}</section>'
            + f'<section class="hn"><div class="hnh"><h2>保存容量</h2><a href="#" class="sub">照合</a></div>{capbar()}{breakdown()}</section></div>'
            + f'<section class="hn"><div class="hnh"><h2>システム・字幕・外部</h2><a href="#" class="sub">システム状態</a></div><div class="kv2">{kv(SYS)}</div></section>')


def a5_stm():
    rows = ""
    for s in STREAMERS:
        rows += (f'<div class="hl st"><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]}</div></div></div>{stm_badge(s[6])}'
                 f'<div class="tgs">{tg(s[4], "監視")}{tg(s[5], "自動録画", not s[4])}</div><span class="sub num">確認 {s[7]}<br>録画 {s[9]}</span>'
                 f'<span class="acts">{btn("確認", "ghost", True)}{btn("編集", "ghost", True)}{ibtn("more", s[1] + "の操作")}</span></div>')
    lead = a5_lead("<b>8名</b>を登録、<b>7名</b>を監視しています。いま<b>3名</b>が配信中です。", "エラー 1 · 監視停止 1")
    tools = f'<div class="tool">{sel("サービス")}{sel("監視")}<label class="fld grow"><span>検索</span><span class="inp">{ic("search")}名前またはID</span></label>{btn("絞り込む")}</div>'
    return head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + lead + tools + f'<section class="hn">{rows}</section>'


def a5_set():
    out = ""
    for r in ROWS:
        mod = '<i class="chgm"></i>' if r[7] else ""
        out += f'<div class="srw d1"><div class="sl"><b>{r[0]}{mod}</b><div class="sub">{r[1]}</div></div><div class="sv">{field(r)}<div class="sub">反映：{r[5]} · 初期値 {r[6]}</div></div></div>'
    return head("設定") + f'<div class="sg">{s1.cat_nav("plain")}<div class="sgc"><h2 class="hh2">録画・保存</h2><p class="sub">録画の品質、保存先、空き容量と保存期間。</p><div class="hn tight">{out}</div>{savebar("soft")}</div></div>'


def a5_rec():
    out, cur = "", None
    for r in REC:
        if r[15] != cur:
            cur = r[15]
            out += f'<h3 class="dh2">{cur}</h3>'
        out += (f'<div class="hl rc"><div class="pe">{av(r[0])}<div class="mn0"><a class="ell" href="#">{r[1]}</a><div class="sub ell">{r[3]} · {r[4]} · {r[5]} — {r[6]}</div></div></div>'
                f'{chips3(r[14])}<span class="num">{r[8]}</span><span class="num mut">{r[9]}</span><span class="num mut"><a href="#">{r[11]}</a> 件</span>{rec_result(r)}</div>')
    lead = a5_lead("<b>7件</b>の取得。録画あり<b>5</b>、録画中<b>1</b>、録画なし<b>1</b>。", "コメントだけの取得も同じ一覧に含みます")
    return head("録画履歴") + lead + rec_filters() + f'<section class="hn">{out}</section>' + pager(7)


def a5_sub(mode):
    if mode == "list":
        out = ""
        for s in SEG:
            out += (f'<div class="hl sb"><div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[2]} · 区間{s[3]} · {s[5]} · {s[11]} · 補正 {s[12]}</div></div>'
                    f'{chips3((s[7], s[8], s[9]))}<span class="sub ell">{s[10]}</span>{seg_actions(s, True)}</div>')
        lead = a5_lead("<b>5区間</b>のうち、完了<b>2</b>、処理中<b>1</b>、保留・失敗<b class=err-t>1</b>。", "収集中のセッション 3 · コメントのみ 1")
        body = lead + sub_filters() + f'<section class="hn"><div class="hnh"><h2>録画区間ごとの字幕</h2><span class="sub">5区間</span></div>{out}</section>' + pager(5, "区間") + f'<div class="g2">{collecting_tables()}</div>'
    else:
        s = SEG[0]
        lead = a5_lead(f"<b>{s[1]}</b> · 区間{s[3]}　<span class=sub>{s[5]} · {s[11]}</span>", "コメントSRT 完了 80件 · 音声SRT 完了 42 cue · 統合ASS 完了")
        body = lead + f'<div class="acts mb16">{viewer_links()}</div>' + viewer_notes() + sync_ctl() + viewer_filters() + cue_table() + pager(122)
    return head("字幕", view_switch(mode) + sub_head_acts()) + body


# ------------------------------------------------------------------ 案の定義
CANDS = [
    ("A-1", "Heritage Standard", "参照Aの実画面の骨格（240pxサイドバー、ページ見出しの1行説明、KPIカード、パネルに入った表、縦カテゴリとアイコン）を、現行の全情報に適用する。録画履歴の字幕は3つのチップを1つの列に縦に重ね、1文字ずつ折り返す現行の行高の破綻を解消する。",
     "最も予測しやすく、既存利用者の学習コストが最小。全画面を同じ文法で揃えやすい。", "画面ごとの性格の差は小さく、表とパネルの反復になりやすい。", "低", a1_dash, a1_stm, a1_set, a1_rec, a1_sub),
    ("A-2", "Heritage Grouped", "同じ骨格で、まとまりを一級の情報にする。ダッシュボードは「いま稼働中」に稼働と注意を集約、配信者は状態別グループ、録画履歴は日付グループのリッチ行、字幕一覧は区間ごとに3種の状態を並べたカード行。ビューワーは右に固定の同期補正パネル。",
     "状況を「まとまり」で読める。注意と稼働中が埋もれない。字幕の補正と時系列を同時に見られる。", "グループ規則の設計と、件数が多いときの縦の長さに配慮が要る。", "低〜中", a2_dash, a2_stm, a2_set, a2_rec, a2_sub),
    ("A-3", "Heritage Compact", "骨格を保ったまま密度を上げる。カードを1行の要約帯に置き換え、表は42pxの行で全幅を使う。録画履歴は12列、字幕一覧は10列で比較と走査を優先。ビューワーは1行のツールバーに同期補正と絞り込みを集約する。",
     "1画面の情報量が最大。長い履歴・多数の区間を素早く比較できる。", "文字が詰まり、初見では硬い。狭幅では横スクロールが増える。", "中", a3_dash, a3_stm, a3_set, a3_rec, a3_sub),
    ("A-4", "Heritage Inspector", "骨格に右側のインスペクターを加える。一覧で選んだ行（稼働セッション・配信者・録画・区間・設定項目）の詳細と操作を、画面遷移なしで右に表示する。ビューワーは左に区間レール、中央に時系列、右に同期補正。",
     "一覧と詳細を往復せずに判断・操作できる。録画詳細・字幕の再生成が一覧の文脈で完結する。", "一覧の幅が狭くなる。狭幅ではインスペクターを既存の詳細画面へ退避する設計が要る。", "中〜高", a4_dash, a4_stm, a4_set, a4_rec, a4_sub),
    ("A-5", "Heritage Editorial", "骨格を保ちつつ、罫線とパネルを減らし、文字の大きさと余白で階層を作る。各画面の冒頭に状況を1文で要約する見出し（数値は実データの集計）を置き、一覧は枠のない行と水平罫線で描く。",
     "落ち着いて読みやすく、画面ごとの要点が一目で分かる。最も洗練された印象を作りやすい。", "1画面の情報量は少なめ。要約文の文言設計と、件数変化での揺れの管理が要る。", "中", a5_dash, a5_stm, a5_set, a5_rec, a5_sub),
]
# 第1段階の見本から引き継いだ構造ルール（stage1.css）と、案ごとのトークン（stage2.css）を重ねる。
FRAME_CLS = {"A-1": "v-A1 v-A-1", "A-2": "v-A2 v-A-2", "A-3": "v-B1 v-A-3", "A-4": "v-E1 v-A-4", "A-5": "v-D1 v-A-5"}
SCREENS = [("dash", "ダッシュボード", "dash"), ("stm", "配信者一覧", "users"), ("set", "設定", "gear"), ("rec", "録画履歴", "film"), ("sub", "字幕", "cc")]


def render(cid, fns, key):
    dash, stm, sett, rec, sub = fns
    active = dict((k, n) for k, _, n in SCREENS)[key]
    if key == "dash":
        body = dash()
    elif key == "stm":
        body = stm()
    elif key == "set":
        body = sett()
    elif key == "rec":
        body = rec()
    else:
        body = f'<div class="vsw" data-mode="list">{sub("list")}</div><div class="vsw" data-mode="viewer" hidden>{sub("viewer")}</div>'
    return s1.shell(active, body)


def page():
    cards, views = "", ""
    for cid, name, intent, pros, cons, cost, *fns in CANDS:
        cards += f'<tr><td><a href="#{cid}"><b>{cid}</b></a></td><td>{escape(name)}</td><td>{intent}</td><td>{pros}</td><td>{cons}</td><td>{cost}</td></tr>'
        frames = "".join(f'<div class="frame {FRAME_CLS[cid]}" data-screen="{k}"><div class="w1440"><div class="cap-t">{cid} · {n}</div>{render(cid, fns, k)}</div></div>' for k, n, _ in SCREENS)
        views += (f'<section class="smp cand" id="{cid}" data-cid="{cid}"><header class="sh-h"><div><span class="tid">{cid}</span><h2>{escape(name)}</h2><span class="sub">タイプA：Heritage Console — 既存UI継承型</span></div>'
                  f'<a href="#top" class="sub">一覧へ戻る</a></header><dl class="meta"><div><dt>設計意図</dt><dd>{intent}</dd></div><div><dt>利点</dt><dd>{pros}</dd></div>'
                  f'<div><dt>欠点</dt><dd>{cons}</dd></div><div><dt>相対的な実装負担</dt><dd>{cost}</dd></div></dl>{frames}</section>')
    base = "".join(f'<figure class="bl" data-screen="{k}"><figcaption>BASELINE · {n}</figcaption><img src="baseline/{f}-1440.png" data-w1440="baseline/{f}-1440.png" data-w1024="baseline/{f}-1024.png" alt="現行UIの{n}"></figure>'
                   for k, n, f in [("dash", "ダッシュボード", "dashboard"), ("stm", "配信者一覧", "streamers"), ("set", "設定", "settings"), ("rec", "録画履歴", "recordings"), ("sub", "字幕（区間一覧）", "subtitles"), ("sub", "字幕（ビューワー・現行は別URL）", "subtitle-viewer")])
    tabs_c = "".join(f'<button type="button" data-cid="{c[0]}">{c[0]}</button>' for c in CANDS) + '<button type="button" data-cid="all">5案並列</button><button type="button" data-cid="BASELINE">BASELINE</button>'
    tabs_s = "".join(f'<button type="button" data-screen="{k}">{n}</button>' for k, n, _ in SCREENS)
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>LiveRecorder REDESIGN 第2段階</title><link rel="stylesheet" href="../stage1/stage1.css"><link rel="stylesheet" href="stage2.css"></head>
<body id="top">{s1.SPRITE}
<header class="ch"><div><h1>LiveRecorder REDESIGN 第2段階：タイプAの個別案の選択</h1>
<p class="sub">提示版 {VERSION} · 第1段階で選択されたタイプA（Heritage Console）の新規5案 · 架空データ（基準時刻 2026/12/02 14:32:08）· 単一ライト · 外部通信なし</p></div>
<button type="button" class="btn" id="pulse-toggle" aria-pressed="false">パルスを一時停止</button></header>
<div class="ctl" role="toolbar" aria-label="表示の切替">
<div class="cg"><span>案</span><div class="seg2" id="t-cid">{tabs_c}</div></div>
<div class="cg"><span>画面</span><div class="seg2" id="t-scr">{tabs_s}</div></div>
<div class="cg"><span>幅</span><div class="seg2" id="t-w"><button type="button" data-w="1440">1440px</button><button type="button" data-w="1024">1024px</button></div></div>
<div class="cg" id="g-vs"><span>字幕の表示</span><div class="seg2" id="t-vs"><button type="button" data-vs="list">区間一覧</button><button type="button" data-vs="viewer">統合ビューワー</button></div></div>
</div>
<main>
<section class="sec-p" id="overview"><h2>5案の一覧</h2>
<p>個別案ID（<b>A-1〜A-5</b>）を1つ選んでください。選ばれた1案だけを製品UIとして7画面に実装します。上の切替で、案・画面・幅（1440px／1024px）・字幕の表示（区間一覧／統合ビューワー）を切り替えられます。JavaScriptが動かない環境では全案・全画面が縦に並びます。</p>
<div class="tw"><table class="tbl ov"><thead><tr><th>ID</th><th>案名</th><th>設計意図</th><th>利点</th><th>欠点</th><th>実装負担</th></tr></thead><tbody>{cards}</tbody></table></div>
<p class="sub">全案で共通：7画面と固定URL・ナビ順、単一ライト、意味色と稼働中パルス、設定の縦型カテゴリと共通保存バー、字幕は /subtitles の中で区間一覧と統合ビューワーを切り替え（第6画面にしない）、セッション原文・横断検索は字幕画面からの導線のみ、現行の情報と操作。システム状態とログは部品見本で比較します。架空の機能・指標は追加していません。WCAG 2.2 は参考扱い（2026-12-02の利用者決定）。</p>
</section>
<section class="sec-p par" id="parallel" hidden><h2>5案並列（選択中の画面）</h2><div class="grid5"></div></section>
<section class="sec-p" id="baseline"><h2>BASELINE：現行UI（C2 採用中・選択候補に数えない）</h2>
<p class="sub">同じ架空データを専用ルートのDBに入れ、現行のJinja2テンプレートを実サーバー（ループバック・外部通信なし）で描いて撮影。制約：録画処理を起動していないため、未終了の3セッションは「中断・未確定」と表示され、稼働中セッションは0件。現行の字幕ビューワーは別URL（/subtitles/&lt;区間ID&gt;）の画面です。</p>{base}</section>
{views}
<section class="sec-p" id="parts"><h2>部品見本：システム状態とログ・共通部品（全案共通の構成、各案のトークンで描画）</h2>{"".join(f'<div class="frame {FRAME_CLS[c[0]]}" data-parts="{c[0]}"><div class="w1440 part"><div class="cap-t">{c[0]} · 共通部品見本</div><div class="pw">{s1.parts()}</div></div></div>' for c in CANDS)}</section>
{s1.icon_samples()}
</main><script src="compare2.js"></script></body></html>"""


if __name__ == "__main__":
    OUT.write_text(page(), encoding="utf-8")
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KiB)")
