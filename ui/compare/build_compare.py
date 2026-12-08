"""M3 UI比較ページ生成（開発用・製品パッケージ外）。

同じ架空データから、5タイプ10案（A1〜E2）の共通比較用スタンドアロンHTMLを出力する。
実行: python ui/compare/build_compare.py  →  ui/compare/index.html
"""

from pathlib import Path

OUT = Path(__file__).with_name("index.html")

# ---------------------------------------------------------------- 共通データ（架空）
OBSERVED = "14:32:08"
NAV = [
    ("運用・データ", [("dash", "ダッシュボード"), ("users", "配信者一覧"), ("film", "録画履歴"), ("chat", "コメント"), ("mic", "音声字幕")]),
    ("管理", [("pulse", "システム状態"), ("list", "ログ"), ("gear", "設定")]),
]
NAV_LABEL = {k: v for _, items in NAV for k, v in items}
NAV_GROUP = {k: g for g, items in NAV for k, _ in items}

# 配信者: (頭文字, 名前, サービス, 監視, 自動録画, 状態, 最終)
STREAMERS = [
    ("青", "青海 ミナト", "TikTok", True, True, "live", "配信中 · 13:41 開始"),
    ("S", "Sora_Ch", "ツイキャス", True, False, "live", "配信中 · 14:14 開始"),
    ("月", "月見 ほたる", "TikTok", True, True, "live", "配信中 · 14:02 開始"),
    ("K", "kuro_cast", "ツイキャス", True, True, "off", "11/26 21:05 終了"),
    ("白", "白波 レン", "TikTok", False, False, "off", "11/20 20:12 終了"),
]
# 稼働中: (頭文字, 名前, サービス, 方式, 開始, 録画, 長さ, サイズ, コメント件数)
SESS = [
    ("青", "青海 ミナト", "TikTok", "自動", "13:41", "rec", "00:50:27", "2.4 GiB", "1,284"),
    ("S", "Sora_Ch", "ツイキャス", "インスタント", "14:14", "rec", "00:18:09", "0.9 GiB", "312"),
    ("月", "月見 ほたる", "TikTok", "自動", "14:02", "sup", "—", "—", "97"),
]
# 履歴: (名前, サービス, 方式, 日時, 長さ, サイズ, コメント, SRT)
HIST = [
    ("kuro_cast", "ツイキャス", "自動", "11/26 21:05", "01:43:12", "4.1 GiB", "2,031", "済"),
    ("Sora_Ch", "ツイキャス", "インスタント", "11/26 19:12", "00:28:03", "1.1 GiB", "540", "済"),
    ("青海 ミナト", "TikTok", "自動", "11/25 20:00", "01:02:40", "2.6 GiB", "1,876", "生成中"),
]
CATS = ["監視", "録画・保存", "コメント・SRT", "音声字幕", "表示", "詳細設定"]
# 設定行: (名前, 補足, 入力値, 単位, 種別, 反映, 実効値, 変更あり)
ROWS = [
    ("同時録画上限", "同時に録画できるセッション数", "3", "件", "num", "次回の録画開始から", "2", True),
    ("録画品質", "Streamlinkへ渡す品質指定", "最高画質（best）", "", "sel", "次回の録画開始から", "最高画質（best）", False),
    ("保存先", "確定した録画ファイルの保存先", "D:\\LiveRecorder\\media", "", "path", "再起動後", "D:\\LiveRecorder\\media", False),
    ("最低空き容量", "下回ると新規録画を抑止", "80", "GiB", "num", "即時", "50", True),
    ("保存容量上限", "管理対象の合計上限", "500", "GiB", "num", "即時", "500", False),
    ("再接続回数", "切断時に再接続を試みる回数", "5", "回", "num", "次回の録画開始から", "5", False),
]

# ---------------------------------------------------------------- 部品
SPRITE = """<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
<symbol id="i-dash" viewBox="0 0 16 16"><rect x="2" y="2" width="5" height="6" rx="1"/><rect x="9" y="2" width="5" height="3" rx="1"/><rect x="9" y="7" width="5" height="7" rx="1"/><rect x="2" y="10" width="5" height="4" rx="1"/></symbol>
<symbol id="i-users" viewBox="0 0 16 16"><circle cx="6" cy="5.5" r="2.5"/><path d="M1.5 13c.4-2.4 2.3-3.7 4.5-3.7s4.1 1.3 4.5 3.7"/><path d="M10.5 3.3a2.3 2.3 0 0 1 0 4.4M12 9.6c1.4.5 2.3 1.6 2.5 3.4"/></symbol>
<symbol id="i-film" viewBox="0 0 16 16"><rect x="2" y="3" width="12" height="10" rx="1.5"/><path d="M5 3v10M11 3v10M2 6.5h3M2 9.5h3M11 6.5h3M11 9.5h3"/></symbol>
<symbol id="i-chat" viewBox="0 0 16 16"><path d="M2.5 3.5h11v7h-6l-3 2.5v-2.5h-2z"/></symbol>
<symbol id="i-mic" viewBox="0 0 16 16"><rect x="6" y="2" width="4" height="7" rx="2"/><path d="M3.5 8a4.5 4.5 0 0 0 9 0M8 12.5V14"/></symbol>
<symbol id="i-pulse" viewBox="0 0 16 16"><path d="M1.5 8h3l1.5-4 3 8 1.5-4h4"/></symbol>
<symbol id="i-list" viewBox="0 0 16 16"><path d="M5 4h9M5 8h9M5 12h9M2 4h.01M2 8h.01M2 12h.01"/></symbol>
<symbol id="i-gear" viewBox="0 0 16 16"><circle cx="8" cy="8" r="2.2"/><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M3.6 12.4l1.1-1.1M11.3 4.7l1.1-1.1"/></symbol>
<symbol id="i-search" viewBox="0 0 16 16"><circle cx="7" cy="7" r="4.2"/><path d="M10.2 10.2 14 14"/></symbol>
<symbol id="i-stop" viewBox="0 0 16 16"><rect x="4" y="4" width="8" height="8" rx="1.5"/></symbol>
<symbol id="i-more" viewBox="0 0 16 16"><path d="M3 8h.01M8 8h.01M13 8h.01"/></symbol>
<symbol id="i-chev" viewBox="0 0 16 16"><path d="m6 3.5 4.5 4.5L6 12.5"/></symbol>
</defs></svg>"""


def ic(name, cls="ni"):
    return f'<svg class="{cls}" aria-hidden="true"><use href="#i-{name}"/></svg>'


def badge(kind, label, pulse=False):
    if kind == "err":
        return f'<span class="b b-err"><i class="x">✕</i>{label}</span>'
    return f'<span class="b b-{kind}{" pulse" if pulse else ""}"><i></i>{label}</span>'


def btn(label, kind="", sm=False, icon=""):
    cls = "btn" + (f" {kind}" if kind else "") + (" sm" if sm else "")
    return f'<button type="button" class="{cls}">{ic(icon) if icon else ""}{label}</button>'


def tg(on, label=""):
    t = f'<span class="tgl">{label}</span>' if label else ""
    return f'<span class="tgw"><span class="tg{" on" if on else ""}" role="img" aria-label="{"ON" if on else "OFF"}"><i></i></span>{t}</span>'


def av(ch):
    return f'<span class="av" aria-hidden="true">{ch}</span>'


PRI = btn("インスタント録画", "pri")
SEC = btn("配信者を追加・管理")
LIVE = badge("live", "配信中", True)


def rec_badge(s):
    return badge("rec", "録画中", True) if s == "rec" else badge("warn", "録画抑止（上限）")


CMT = badge("cmt", "コメント収集中", True)


def three(s):
    return f'<span class="bs">{LIVE}{rec_badge(s[5])}{CMT}</span>'


def logo(mode, size, pulse=False):
    base, ring, dot = {"blue": ("#1D4ED8", "#60A5FA", "#DBEAFE"), "red": ("#B91C1C", "#F87171", "#FEE2E2")}[mode]
    r = ' class="p-ring"' if pulse else ""
    d = ' class="p-dot"' if pulse else ""
    return (f'<svg class="lg" width="{size}" height="{size}" viewBox="0 0 64 64" aria-hidden="true">'
            f'<rect width="64" height="64" rx="12" fill="{base}"/><circle{r} cx="32" cy="32" r="21" fill="none" stroke="{ring}" stroke-width="6"/>'
            f'<circle{d} cx="32" cy="32" r="13" fill="{dot}"/></svg>')


CIRC = {
    "monitoring": ("#1D4ED8", "#60A5FA", "#DBEAFE", "待機・監視"),
    "recording": ("#B91C1C", "#F87171", "#FEE2E2", "録画中"),
    "stopped": ("#525252", "#A3A3A3", "#E5E5E5", "停止済み"),
    "transition": ("#B45309", "#FBBF24", "#FEF3C7", "移行中"),
    "processing": ("#6D28D9", "#A78BFA", "#EDE9FE", "処理中"),
    "error": ("#525252", "#A3A3A3", "#E5E5E5", "異常・状態不明"),
}


def circ(state, size):
    b, r, d, _ = CIRC[state]
    x = ""
    if state == "error":
        x = ('<line x1="4.25" y1="4.25" x2="59.75" y2="59.75" stroke="#EF2020" stroke-width="12"/>'
             '<line x1="59.75" y1="4.25" x2="4.25" y2="59.75" stroke="#EF2020" stroke-width="12"/>')
    return (f'<svg class="lg" width="{size}" height="{size}" viewBox="0 0 64 64" aria-hidden="true"><circle cx="32" cy="32" r="32" fill="{b}"/>'
            f'<circle cx="32" cy="32" r="21" fill="none" stroke="{r}" stroke-width="6"/><circle cx="32" cy="32" r="13" fill="{d}"/>{x}</svg>')


def brand(v):
    return f'<div class="br">{logo("red", 30, True)}<b>LiveRecorder</b></div>'


def rec_top():
    return badge("rec", "録画中 2件", True)


def shell(v, active, body, style="side"):
    """共通シェル（style: side=左サイドバー, rail=アイコンレール, top=上部ナビ）。"""
    nav = ""
    for g, items in NAV:
        links = "".join(
            f'<li><a class="nl{" cur" if k == active else ""}" href="#" aria-label="{n}">{ic(k)}<span>{n}</span></a></li>'
            for k, n in items
        )
        nav += f'<div class="ng"><div class="gl">{g}</div><ul>{links}</ul></div>'
    pause = btn("パルス一時停止", "", True)
    fresh = f'<span class="fr num">表示時点 {OBSERVED}</span>'
    if style == "top":
        return (f'<div class="sh top"><header class="tn">{brand(v)}<nav class="nv" aria-label="主要ナビゲーション">{nav}</nav>'
                f'<div class="tr">{rec_top()}{fresh}</div></header><main class="mn">{body}</main></div>')
    group = NAV_GROUP[active]
    crumb = f'<span class="mut">{group}</span><span class="mut">/</span><b>{NAV_LABEL[active]}</b>'
    foot = '<div class="sf"><div>LiveRecorder v0.1.0-alpha.5</div><div class="num">ポート 8082</div></div>'
    return (f'<div class="sh {style}"><aside class="sb">{brand(v)}<nav class="nv" aria-label="主要ナビゲーション">{nav}</nav>{foot}</aside>'
            f'<div class="mc"><header class="tb"><div class="cr">{crumb}</div><div class="tr">{rec_top()}{pause}{fresh}</div></header>'
            f'<main class="mn">{body}</main></div></div>')


def head(title, acts=""):
    return f'<div class="pg"><h1>{title}</h1><div class="acts">{acts}</div></div>'


def panel(title, inner, acts="", cls=""):
    return f'<section class="pn {cls}"><div class="ph"><h2>{title}</h2><div class="acts">{acts}</div></div>{inner}</section>'


def warn_text():
    return "月見 ほたる：同時録画上限（2）のため録画を抑止しています"


# ---- 表
def t_sessions():
    rows = ""
    for s in SESS:
        rows += (f'<tr><td><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div></td>'
                 f'<td>{three(s)}</td><td class="rt"><div class="acts">{btn("詳細", "", True)}{btn("手動停止", "dng-o", True)}</div></td></tr>')
    return f'<table class="tbl"><thead><tr><th>配信者・方式</th><th>独立状態</th><th class="rt">操作</th></tr></thead><tbody>{rows}</tbody></table>'


def t_hist(compact=False):
    rows = ""
    for h in HIST:
        srt = badge("live", "SRT 済") if h[7] == "済" else badge("idle", "SRT 生成中")
        rows += (f'<tr><td><a href="#">{h[0]}</a><div class="sub">{h[1]} · {h[2]}</div></td><td class="num">{h[3]}</td>'
                 f'<td class="num rt">{h[4]}</td><td>{srt}</td></tr>')
    return f'<table class="tbl"><thead><tr><th>配信者</th><th>日時</th><th class="rt">録画時間</th><th>字幕</th></tr></thead><tbody>{rows}</tbody></table>'


def t_streamers(dense=False, ctrl=True):
    rows = ""
    for s in STREAMERS:
        st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
        rows += (f'<tr><td><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[6]}</div></div></div></td><td>{s[2]}</td>'
                 f'<td>{tg(s[3])}</td><td>{tg(s[4])}</td><td>{st}</td><td class="rt"><div class="acts">{btn("編集", "", True)}</div></td></tr>')
    return ('<table class="tbl"><thead><tr><th>配信者</th><th>サービス</th><th>監視</th><th>自動録画</th><th>配信</th><th class="rt">操作</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>')


def strip(cells):
    return '<section class="strip">' + "".join(f'<div class="sc"><span class="sl">{a}</span><span class="sv num">{b}</span></div>' for a, b in cells) + "</section>"


KPI4 = [("監視対象配信者", "4名 <span class='mut'>（登録 5名）</span>"), ("配信中", "3件"), ("録画中 / コメント収集中", "2件 / 3件"),
        ("管理容量 / ボリューム空き", "412.6 GiB <span class='mut'>/ 空き 1.18 TiB</span>")]


def alert():
    return (f'<div class="al"><div><b>直近24時間の警告・エラーが 1件 あります</b><span class="sub"> {warn_text()}</span></div>'
            f'<div class="acts">{btn("システム状態", "", True)}{btn("ログを確認", "", True)}</div></div>')


def capbar(pct=82, label="管理容量 412.6 / 500 GiB"):
    return f'<div class="cap"><div class="capl"><span>{label}</span><span class="num">{pct}%</span></div><div class="bar"><i style="width:{pct}%"></i></div><div class="sub">ボリューム空き 1.18 TiB（最低空き容量 50 GiB）</div></div>'


# ---------------------------------------------------------------- 設定（部分見本）
def cat_nav(style=""):
    out = ""
    for i, c in enumerate(CATS):
        mark = ""
        if c == "録画・保存":
            mark = '<span class="mk" title="未保存 2件">2</span>'
        if c == "詳細設定":
            mark = '<span class="mk er" title="入力エラー">!</span>'
        out += f'<li><a class="cn{" cur" if i == 1 else ""}" href="#">{c}{mark}</a></li>'
    return f'<ul class="cats {style}">{out}</ul>'


def field(r):
    name, help_, val, unit, kind, when, eff, mod = r
    if kind == "sel":
        f = f'<span class="sel">{val}<i>▾</i></span>'
    elif kind == "path":
        f = f'<span class="inp wide">{val}</span>'
    else:
        f = f'<span class="inp num">{val}</span>'
    u = f'<span class="unit">{unit}</span>' if unit else ""
    return f, u


def savebar(cls=""):
    return (f'<div class="sv-bar {cls}"><span class="svt"><i class="dot"></i>未保存 2件</span><div class="acts">{btn("変更を破棄")}{btn("設定を保存", "pri")}</div></div>')


def rows_std(cols="std"):
    out = ""
    for r in ROWS:
        f, u = field(r)
        mod = '<i class="chg" title="変更あり"></i>' if r[7] else ""
        out += (f'<div class="sr"><div class="sl2"><b>{r[0]}{mod}</b><div class="sub">{r[1]}</div></div>'
                f'<div class="sc2">{f}{u}</div><div class="sw sub">{r[5]}</div></div>')
    return out


def rows_table():
    out = ""
    for r in ROWS:
        f, u = field(r)
        mod = '<i class="chg" title="変更あり"></i>' if r[7] else ""
        out += (f'<tr><td><b>{r[0]}</b>{mod}<div class="sub">{r[1]}</div></td><td>{f}{u}</td>'
                f'<td class="num">{r[6]}{(" " + r[3]) if r[3] and r[2] != "最高画質（best）" else ""}</td><td class="sub">{r[5]}</td></tr>')
    return ('<table class="tbl"><thead><tr><th>項目</th><th>保存値（編集中）</th><th>現在の実効値</th><th>反映時期</th></tr></thead>'
            f'<tbody>{out}</tbody></table>')


# ---------------------------------------------------------------- A1 / A2 Heritage
def dash_A1():
    body = (head("ダッシュボード", PRI + SEC) + alert() + strip(KPI4) +
            '<div class="g2">' + panel("稼働中セッション（3件）", t_sessions(), btn("録画履歴一覧", "", True)) +
            panel("直近の録画履歴", t_hist(), btn("一覧へ", "", True)) + "</div>")
    return shell("A1", "dash", body)


def stm_A1():
    tools = ('<div class="tool"><span class="inp grow">配信者名・URLで検索</span>' + btn("検索") + '<span class="sp"></span>' + btn("配信者を追加", "pri") + "</div>")
    return head("配信者一覧") + tools + panel("登録配信者（5名）", t_streamers())


def set_A1():
    return (head("設定") + '<div class="sg"><nav aria-label="設定カテゴリ">' + cat_nav() + "</nav><div>" +
            panel("録画・保存", '<div class="srs">' + rows_std() + "</div>") + savebar() + "</div></div>")


def dash_A2():
    def sess_rows():
        out = ""
        for s in SESS:
            nums = (f'<div class="kv"><span class="num">{s[6]}</span><span class="num">{s[7]}</span><span class="num">{s[8]} 件</span></div>'
                    if s[5] == "rec" else '<div class="kv sub">録画なし · コメントのみ</div>')
            out += (f'<div class="sr3"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div>'
                    f'<div class="bsr">{three(s)}</div></div></div>{nums}<div class="acts">{btn("手動停止", "dng-o", True)}</div></div>')
        return out
    counters = ('<div class="cnt"><div><span class="cn1 num">3</span><span class="sub">配信中</span></div>'
                '<div><span class="cn1 num">2</span><span class="sub">録画中</span></div><div><span class="cn1 num">3</span><span class="sub">コメント収集中</span></div></div>')
    note = f'<div class="in-warn">{badge("warn", "注意")}<span>{warn_text()}</span>{btn("ログを確認", "", True)}</div>'
    main = panel("いま稼働中", counters + note + '<div class="rl">' + sess_rows() + "</div>", btn("録画履歴一覧", "", True), "grp")
    side = (panel("保存・容量", capbar(), "", "grp") +
            panel("直近の録画履歴", '<div class="rl">' + "".join(
                f'<div class="rr"><div><a href="#">{h[0]}</a><div class="sub">{h[3]} · {h[1]}</div></div><div class="num">{h[4]}</div></div>' for h in HIST) + "</div>", "", "grp"))
    return shell("A2", "dash", head("ダッシュボード", PRI + SEC) + f'<div class="g21"><div>{main}</div><div class="col">{side}</div></div>')


def stm_A2():
    def grp(title, items):
        rows = ""
        for s in items:
            st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
            rows += (f'<div class="sr4"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[6]}</div></div></div>'
                     f'<div class="tgs">{tg(s[3], "監視")}{tg(s[4], "自動録画")}</div><div>{st}</div><div class="acts">{btn("編集", "", True)}</div></div>')
        return f'<div class="gh">{title}<span class="sub">{len(items)}名</span></div>{rows}'
    live = [s for s in STREAMERS if s[5] == "live"]
    off = [s for s in STREAMERS if s[5] != "live"]
    tools = '<div class="tool"><span class="inp grow">配信者名・URLで検索</span>' + btn("配信者を追加", "pri") + "</div>"
    return head("配信者一覧") + tools + f'<section class="pn grp pl0">{grp("配信中", live)}{grp("配信なし・停止中", off)}</section>'


def set_A2():
    def group(title, rows, note):
        out = ""
        for r in rows:
            f, u = field(r)
            mod = '<i class="chg"></i>' if r[7] else ""
            out += (f'<div class="sr5"><div><b>{r[0]}{mod}</b><div class="sub">{r[1]}</div></div><div class="sc2">{f}{u}</div>'
                    f'<div class="sub">現在 {r[6]}{(" " + r[3]) if r[3] and r[6] != "最高画質（best）" else ""}<br>{r[5]}</div></div>')
        return f'<div class="sgh"><h3>{title}</h3><span class="sub">{note}</span></div>{out}'
    inner = group("同時実行・品質", ROWS[:2] + ROWS[5:], "録画開始時に参照") + group("保存先と容量", ROWS[2:5], "管理対象の保全")
    return (head("設定") + '<div class="sg"><nav aria-label="設定カテゴリ">' + cat_nav() + '</nav><div><section class="pn grp">' + inner + "</section>" + savebar() + "</div></div>")


# ---------------------------------------------------------------- B1 / B2 Precision
def dash_B1():
    line = ('<div class="il"><span>監視 <b class="num">4/5</b></span><span>配信中 <b class="num">3</b></span><span>録画中 <b class="num">2</b></span>'
            '<span>コメント <b class="num">3</b></span><span>管理容量 <b class="num">412.6 / 500 GiB</b></span><span class="warn-t">警告 <b class="num">1</b></span></div>')
    rows = ""
    for s in SESS:
        rows += (f'<tr><td><div class="pe c">{av(s[0])}<a href="#">{s[1]}</a></div></td><td class="sub">{s[2]} · {s[3]}</td><td>{three(s)}</td>'
                 f'<td class="num rt">{s[6]}</td><td class="num rt">{s[7]}</td><td class="rt">{btn("停止", "dng-o", True)}</td></tr>')
    t1 = ('<table class="tbl d"><thead><tr><th>配信者</th><th>サービス・方式</th><th>状態</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th></th></tr></thead>' + f"<tbody>{rows}</tbody></table>")
    r2 = "".join(f'<tr><td><a href="#">{h[0]}</a></td><td class="sub">{h[1]} · {h[2]}</td><td class="num">{h[3]}</td><td class="num rt">{h[4]}</td><td class="num rt">{h[5]}</td><td>{h[7]}</td></tr>' for h in HIST)
    t2 = ('<table class="tbl d"><thead><tr><th>配信者</th><th>サービス・方式</th><th>日時</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th>字幕</th></tr></thead>' + f"<tbody>{r2}</tbody></table>")
    body = (head("ダッシュボード", PRI) + line + f'<div class="sec"><h2>稼働中 <span class="mut">3</span></h2>{t1}</div>' +
            f'<div class="sec"><h2>直近の録画 <span class="mut">3</span></h2>{t2}</div>')
    return shell("B1", "dash", body)


def stm_B1():
    rows = ""
    for s in STREAMERS:
        st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
        rows += (f'<tr><td><div class="pe c">{av(s[0])}<a href="#">{s[1]}</a></div></td><td class="sub">{s[2]}</td><td class="sub">{s[6]}</td>'
                 f'<td>{tg(s[3])}</td><td>{tg(s[4])}</td><td>{st}</td></tr>')
    t = ('<table class="tbl d"><thead><tr><th>配信者</th><th>サービス</th><th>最終</th><th>監視</th><th>自動</th><th>配信</th></tr></thead>' + f"<tbody>{rows}</tbody></table>")
    tools = '<div class="tool c"><span class="inp grow">フィルター：名前・URL</span><span class="sub">5名</span>' + btn("追加", "pri", True) + "</div>"
    return head("配信者一覧") + tools + t


def set_B1():
    out = ""
    for r in ROWS:
        f, u = field(r)
        mod = '<i class="chg"></i>' if r[7] else ""
        out += f'<div class="sr6"><div><b>{r[0]}</b>{mod} <span class="sub">{r[1]}</span></div><div class="sc2">{f}{u}</div></div>'
    return (head("設定") + '<div class="sg c"><nav aria-label="設定カテゴリ">' + cat_nav("c") + "</nav><div>" +
            f'<h2 class="hh">録画・保存</h2><div class="srs c">{out}</div>' + savebar("c") + "</div></div>")


def dash_B2():
    chips = ('<div class="chips"><span class="chip on">すべて <b>5</b></span><span class="chip">配信中 <b>3</b></span><span class="chip">録画中 <b>2</b></span>'
             '<span class="chip">コメント収集中 <b>3</b></span><span class="chip">注意 <b>1</b></span><span class="sp"></span>'
             '<span class="inp s">状態・サービスで絞り込み</span>' + btn("列") + "</div>")
    tiles = ('<div class="mt">' + "".join(f'<div><span class="sub">{a}</span><b class="num">{b}</b></div>' for a, b in
             [("監視対象", "4 / 5"), ("配信中", "3"), ("録画中", "2"), ("コメント収集中", "3"), ("管理容量", "412.6 GiB"), ("空き", "1.18 TiB")]) + "</div>")
    rows = ""
    data = [(SESS[0], "13:41"), (SESS[1], "14:14"), (SESS[2], "14:02")]
    for s, _ in data:
        rows += (f'<tr><td><input type="checkbox" aria-label="選択"></td><td><div class="pe c">{av(s[0])}<a href="#">{s[1]}</a></div></td><td class="sub">{s[2]}</td><td class="sub">{s[3]}</td>'
                 f'<td>{three(s)}</td><td class="num rt">{s[6]}</td><td class="num rt">{s[7]}</td><td class="num rt">{s[8]}</td>'
                 f'<td class="rt"><span class="ia">{ic("stop")}{ic("more")}</span></td></tr>')
    for s in STREAMERS[3:]:
        rows += (f'<tr class="dim"><td><input type="checkbox" aria-label="選択"></td><td><div class="pe c">{av(s[0])}<a href="#">{s[1]}</a></div></td><td class="sub">{s[2]}</td><td class="sub">—</td>'
                 f'<td>{badge("idle", "配信なし")}</td><td class="num rt">—</td><td class="num rt">—</td><td class="num rt">—</td><td class="rt"><span class="ia">{ic("more")}</span></td></tr>')
    t = ('<table class="tbl d s"><thead><tr><th></th><th>配信者 ▴</th><th>サービス</th><th>方式</th><th>状態</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th class="rt">コメント</th><th></th></tr></thead>' + f"<tbody>{rows}</tbody></table>")
    sel = '<div class="selbar sub">選択 0 件 · 一括操作は対象を選択すると有効になります</div>'
    return shell("B2", "dash", head("ダッシュボード", PRI + SEC) + tiles + chips + t + sel)


def stm_B2():
    rows = ""
    for s in STREAMERS:
        st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
        rows += (f'<tr><td><input type="checkbox" aria-label="選択"></td><td><div class="pe c">{av(s[0])}<a href="#">{s[1]}</a></div></td><td class="sub">{s[2]}</td>'
                 f'<td>{tg(s[3])}</td><td>{tg(s[4])}</td><td>{st}</td><td class="num sub">{s[6]}</td><td class="rt"><span class="ia">{ic("more")}</span></td></tr>')
    t = ('<table class="tbl d s"><thead><tr><th></th><th>配信者 ▴</th><th>サービス</th><th>監視</th><th>自動録画</th><th>配信</th><th>最終</th><th></th></tr></thead>' + f"<tbody>{rows}</tbody></table>")
    chips = ('<div class="chips"><span class="chip on">すべて <b>5</b></span><span class="chip">監視ON <b>4</b></span><span class="chip">自動録画ON <b>3</b></span><span class="chip">配信中 <b>3</b></span>'
             '<span class="sp"></span><span class="inp s">配信者名・URLで検索</span>' + btn("追加", "pri", True) + "</div>")
    return head("配信者一覧") + chips + t


def set_B2():
    return (head("設定") + '<div class="sg c"><nav aria-label="設定カテゴリ">' + cat_nav("c") + "</nav><div>" +
            panel("録画・保存", rows_table(), "", "np") + savebar() + "</div></div>")


# ---------------------------------------------------------------- C1 / C2 Operations
def dash_C1():
    ban = f'<div class="ban"><div>{badge("warn", "注意 1件")} <b>録画抑止：月見 ほたる</b><span class="sub"> 同時録画上限（2）のため録画していません</span></div><div class="acts">{btn("ログを確認", "", True)}</div></div>'
    def lamp(label, state, text, pulse=False):
        return f'<div class="lp lp-{state}"><i class="{"pulse" if pulse else ""}"></i><div><b>{label}</b><span>{text}</span></div></div>'
    tiles = ""
    for s in SESS:
        recl = lamp("録画", "rec", "録画中", True) if s[5] == "rec" else lamp("録画", "warn", "抑止（上限）")
        tiles += (f'<div class="tile"><div class="th"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]}</div></div></div><span class="fresh num">確認 3秒前</span></div>'
                  f'<div class="lps">{lamp("配信", "live", "配信中", True)}{recl}{lamp("コメント", "cmt", "収集中", True)}</div>'
                  f'<div class="tf"><span class="sub">開始 {s[4]}</span><div class="acts">{btn("詳細", "", True)}{btn("停止", "dng-o", True)}</div></div></div>')
    for s in STREAMERS[3:]:
        tiles += (f'<div class="tile dim"><div class="th"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {"監視中" if s[3] else "監視OFF"}</div></div></div><span class="fresh num">確認 3秒前</span></div>'
                  f'<div class="lps">{lamp("配信", "idle", "配信なし")}{lamp("録画", "idle", "なし")}{lamp("コメント", "idle", "なし")}</div>'
                  f'<div class="tf"><span class="sub">{s[6]}</span></div></div>')
    head_c = ('<div class="sbd"><div><b class="num">3</b><span>配信中</span></div><div><b class="num">2</b><span>録画中</span></div>'
              '<div><b class="num">3</b><span>コメント収集中</span></div><div class="w"><b class="num">1</b><span>注意</span></div>'
              f'<div class="sp"></div>{PRI}</div>')
    return shell("C1", "dash", head("ダッシュボード") + head_c + ban + f'<div class="tiles">{tiles}</div>', "rail")


def stm_C1():
    cards = ""
    for s in STREAMERS:
        on = s[5] == "live"
        cards += (f'<div class="tile{"" if on else " dim"}"><div class="th"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]}</div></div></div>'
                  f'{badge("live", "配信中", True) if on else badge("idle", "配信なし")}</div>'
                  f'<div class="tgs">{tg(s[3], "監視")}{tg(s[4], "自動録画")}</div><div class="tf"><span class="sub">{s[6]}</span>{btn("編集", "", True)}</div></div>')
    return head("配信者一覧", btn("配信者を追加", "pri")) + f'<div class="tiles t3">{cards}</div>'


def set_C1():
    tabs = "".join(f'<a class="tab{" cur" if i == 1 else ""}" href="#">{c}{"<span class=mk>2</span>" if c == "録画・保存" else ("<span class=\"mk er\">!</span>" if c == "詳細設定" else "")}</a>' for i, c in enumerate(CATS))
    return (head("設定") + f'<div class="tabs" role="tablist">{tabs}</div>' + panel("録画・保存", '<div class="srs">' + rows_std() + "</div>") + savebar())


def dash_C2():
    ms = ('<div class="mt big">' + "".join(f'<div><span class="sub">{a}</span><b class="num">{b}</b></div>' for a, b in
          [("録画中", "2 件"), ("録画時間（合計）", "01:08:36"), ("録画サイズ（合計）", "3.3 GiB"), ("受信コメント", "1,693 件")]) + "</div>")
    rows = ""
    for s in SESS:
        rows += (f'<tr><td><div class="pe c">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]}</div></div></div></td><td>{three(s)}</td>'
                 f'<td class="num rt">{s[6]}</td><td class="num rt">{s[7]}</td><td class="num rt">{s[8]}</td><td class="rt">{btn("停止", "dng-o", True)}</td></tr>')
    t = ('<table class="tbl d"><thead><tr><th>配信者・方式</th><th>状態</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th class="rt">コメント</th><th></th></tr></thead>' + f"<tbody>{rows}</tbody></table>")
    sys_ = ('<div class="kvl">' + "".join(f'<div><span>{a}</span><span class="num">{b}</span></div>' for a, b in
            [("バックエンド", "正常 · 稼働 3日 4時間"), ("TikTok 最終確認", "14:32:05"), ("ツイキャス最終確認", "14:32:06"), ("ツイキャスAPI 利用枠", "42%"), ("SRT生成", "1件 処理中")]) + "</div>")
    side = panel("保存容量", capbar(), "", "") + panel("システム・外部", sys_, btn("システム状態", "", True), "")
    return shell("C2", "dash", head("ダッシュボード", PRI) + ms + f'<div class="g21"><div class="col">{panel("稼働中セッション（3件）", t, "", "np")}{panel("直近の録画履歴", t_hist(), "", "")}</div><div class="col">{side}</div></div>')


def stm_C2():
    rows = ""
    cnt = {"青": ("1,284", "13"), "S": ("312", "4"), "月": ("97", "2"), "K": ("2,031", "21"), "白": ("—", "9")}
    for s in STREAMERS:
        st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
        rows += (f'<tr><td><div class="pe c">{av(s[0])}<a href="#">{s[1]}</a></div></td><td class="sub">{s[2]}</td><td>{st}</td><td class="num sub">14:32:0{"5" if s[2]=="TikTok" else "6"}</td>'
                 f'<td class="num rt">{cnt[s[0]][1]}</td><td class="num rt">{cnt[s[0]][0]}</td><td>{tg(s[3])}</td><td>{tg(s[4])}</td></tr>')
    t = ('<table class="tbl d"><thead><tr><th>配信者</th><th>サービス</th><th>配信</th><th>最終確認</th><th class="rt">録画数</th><th class="rt">累計コメント</th><th>監視</th><th>自動</th></tr></thead>' + f"<tbody>{rows}</tbody></table>")
    return head("配信者一覧", btn("配信者を追加", "pri")) + panel("監視対象と最終確認（5名）", t, "", "np")


def set_C2():
    gauge = panel("現在の使用状況", capbar(), "", "")
    return (head("設定") + '<div class="sg"><nav aria-label="設定カテゴリ">' + cat_nav() + "</nav><div>" +
            panel("録画・保存", rows_table(), "", "np") + gauge + savebar() + "</div></div>")


# ---------------------------------------------------------------- D1 / D2 Calm
def dash_D1():
    kp = ('<div class="kp">' + "".join(f'<div><span class="sub">{a}</span><b class="num">{b}</b></div>' for a, b in
          [("配信中", "3"), ("録画中", "2"), ("コメント収集中", "3"), ("管理容量", "412.6 <small>GiB</small>")]) + "</div>")
    rows = ""
    for s in SESS:
        rows += (f'<div class="hl"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div>{three(s)}'
                 f'<div class="acts">{btn("手動停止", "dng-o", True)}</div></div>')
    hist = "".join(f'<div class="hl s2"><div><a href="#">{h[0]}</a><span class="sub"> {h[1]}</span></div><div class="sub num">{h[3]}</div><div class="num">{h[4]}</div></div>' for h in HIST)
    body = (head("ダッシュボード", PRI) + kp + f'<div class="hn"><h2>稼働中のセッション</h2>{rows}</div>' + f'<div class="hn"><h2>最近の録画</h2>{hist}</div>' +
            f'<div class="hn soft"><span class="sub">1件の注意：{warn_text()}</span></div>')
    return shell("D1", "dash", body)


def stm_D1():
    rows = ""
    for s in STREAMERS:
        st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
        rows += (f'<div class="hl"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[6]}</div></div></div><div class="tgs">{tg(s[3], "監視")}{tg(s[4], "自動録画")}</div>{st}</div>')
    return head("配信者一覧", btn("配信者を追加", "pri")) + '<div class="tool"><span class="inp grow">配信者名・URLで検索</span></div>' + f'<div class="hn">{rows}</div>'


def set_D1():
    out = ""
    for r in ROWS:
        f, u = field(r)
        mod = '<i class="chg"></i>' if r[7] else ""
        out += f'<div class="sr7"><div><b>{r[0]}{mod}</b><div class="sub">{r[1]}</div></div><div class="sc2">{f}{u}</div></div>'
    return (head("設定") + '<div class="sg"><nav aria-label="設定カテゴリ">' + cat_nav("plain") + "</nav><div>" + '<h2 class="hh">録画・保存</h2>' + f'<div class="hn tight">{out}</div>' + savebar() + "</div></div>")


def dash_D2():
    sess = ""
    for s in SESS:
        nums = f'<span class="num">{s[6]}</span> · <span class="num">{s[7]}</span>' if s[5] == "rec" else "録画なし"
        sess += (f'<div class="chipr"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · {nums}</div></div></div>{three(s)}{btn("停止", "dng-o", True)}</div>')
    hero = f'<section class="soft big"><div class="sh2"><h2>いま</h2><span class="sub">配信 3 · 録画 2 · コメント 3</span></div>{sess}</section>'
    cap = f'<section class="soft"><div class="sh2"><h2>保存先</h2></div>{capbar()}</section>'
    hist = '<section class="soft"><div class="sh2"><h2>最近の録画</h2></div>' + "".join(
        f'<div class="rr"><div><a href="#">{h[0]}</a><div class="sub">{h[3]}</div></div><div class="num">{h[4]}</div></div>' for h in HIST) + "</section>"
    warn = f'<section class="soft wn"><div class="sh2"><h2>注意</h2>{badge("warn", "1件")}</div><div class="sub">{warn_text()}</div></section>'
    return shell("D2", "dash", head("ダッシュボード", PRI + SEC) + f'<div class="g21 s"><div class="col">{hero}{hist}</div><div class="col">{warn}{cap}</div></div>')


def stm_D2():
    cards = ""
    for s in STREAMERS:
        st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
        cards += (f'<div class="soft row"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[6]}</div></div></div>'
                  f'<div class="tgs">{tg(s[3], "監視")}{tg(s[4], "自動録画")}</div>{st}{btn("編集", "", True)}</div>')
    return head("配信者一覧", btn("配信者を追加", "pri")) + f'<div class="col g12">{cards}</div>'


def set_D2():
    def card(title, note, rows):
        out = ""
        for r in rows:
            f, u = field(r)
            mod = '<i class="chg"></i>' if r[7] else ""
            out += f'<div class="sr8"><span>{r[0]}{mod}</span><div class="sc2">{f}{u}</div></div>'
        return f'<div class="sd"><div><h3>{title}</h3><div class="sub">{note}</div></div><div class="soft">{out}</div></div>'
    return (head("設定") + '<div class="sg"><nav aria-label="設定カテゴリ">' + cat_nav("pill") + "</nav><div>" +
            card("同時録画", "同時に録画する件数と品質、切断時の再接続", ROWS[:2] + ROWS[5:]) + card("保存先と容量", "新規録画を抑止する条件と上限", ROWS[2:5]) + savebar("soft") + "</div></div>")


# ---------------------------------------------------------------- E1 / E2 Adaptive
def dash_E1():
    lst = ""
    for i, s in enumerate(SESS):
        lst += (f'<div class="li{" sel" if i == 0 else ""}"><div class="pe">{av(s[0])}<div><b>{s[1]}</b><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div>{ic("chev")}</div>')
    lst += '<div class="lgh">待機中</div>' + "".join(f'<div class="li dim"><div class="pe">{av(s[0])}<div><b>{s[1]}</b><div class="sub">{s[2]} · {s[6]}</div></div></div></div>' for s in STREAMERS[3:])
    s = SESS[0]
    detail = (f'<div class="dp"><div class="dh"><div class="pe lg">{av(s[0])}<div><h2>{s[1]}</h2><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div><div class="acts">{btn("手動停止", "dng-o")}</div></div>'
              f'<div class="dbs">{three(s)}</div>'
              '<div class="dg"><div><span class="sub">録画時間</span><b class="num">00:50:27</b></div><div><span class="sub">ファイルサイズ</span><b class="num">2.4 GiB</b></div><div><span class="sub">受信コメント</span><b class="num">1,284 件</b></div></div>'
              f'<div class="rel"><h3>関連</h3><a class="rl2" href="#">{ic("film")}録画セッションの詳細<span class="sub">媒体・SRT・欠損</span>{ic("chev")}</a>'
              f'<a class="rl2" href="#">{ic("chat")}コメントを開く<span class="sub">1,284 件</span>{ic("chev")}</a><a class="rl2" href="#">{ic("list")}関連ログ<span class="sub">警告 0 件</span>{ic("chev")}</a></div>'
              '<div class="rel"><h3>このセッションの履歴</h3><div class="rr"><span class="sub">13:41</span><span>録画開始（自動）</span></div><div class="rr"><span class="sub">13:41</span><span>コメント収集開始</span></div></div></div>')
    body = (head("ダッシュボード", PRI + SEC) + f'<div class="ms"><div class="mlist"><div class="lgh">稼働中（3件）</div>{lst}</div>{detail}</div>')
    return shell("E1", "dash", body)


def stm_E1():
    lst = ""
    for i, s in enumerate(STREAMERS):
        st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
        lst += f'<div class="li{" sel" if i == 0 else ""}"><div class="pe">{av(s[0])}<div><b>{s[1]}</b><div class="sub">{s[2]}</div></div></div>{st}</div>'
    s = STREAMERS[0]
    d = (f'<div class="dp"><div class="dh"><div class="pe lg">{av(s[0])}<div><h2>{s[1]}</h2><div class="sub">{s[2]} · {s[6]}</div></div></div>{btn("編集")}</div>'
         f'<div class="tgs v">{tg(True, "監視")}{tg(True, "自動録画（コメントも取得）")}</div>'
         f'<div class="rel"><h3>最近のセッション</h3><div class="rr"><span>11/25 20:00 · 自動</span><span class="num">01:02:40</span></div><div class="rr"><span>11/24 20:03 · 自動</span><span class="num">00:44:18</span></div></div>'
         f'<div class="rel"><h3>関連</h3><a class="rl2" href="#">{ic("film")}録画履歴を開く{ic("chev")}</a><a class="rl2" href="#">{ic("chat")}コメントを検索{ic("chev")}</a></div></div>')
    return head("配信者一覧", btn("配信者を追加", "pri")) + f'<div class="ms"><div class="mlist"><span class="inp s">配信者名・URLで検索</span>{lst}</div>{d}</div>'


def set_E1():
    out = ""
    for r in ROWS:
        f, u = field(r)
        mod = '<i class="chg"></i>' if r[7] else ""
        out += f'<div class="sr9{" sel" if r[0] == "同時録画上限" else ""}"><b>{r[0]}{mod}</b><div class="sc2">{f}{u}</div></div>'
    r = ROWS[0]
    side = (f'<aside class="dp ctx"><h3>{r[0]}</h3><div class="sub">{r[1]}</div><div class="kvl"><div><span>保存済みの値</span><span class="num">2 件</span></div>'
            f'<div><span>編集中の値</span><span class="num">3 件</span></div><div><span>現在の実効値</span><span class="num">2 件</span></div><div><span>反映時期</span><span>{r[5]}</span></div></div>'
            '<div class="sub">現在録画中の2件には影響しません。</div></aside>')
    return (head("設定") + '<div class="sg"><nav aria-label="設定カテゴリ">' + cat_nav() + f'</nav><div class="ms2"><div>{panel("録画・保存", out, "", "np")}{savebar()}</div>{side}</div></div>')


def dash_E2():
    inst = ('<section class="md w4"><div class="mh"><h2>インスタント録画</h2></div><div class="sub">配信URLを指定して録画とコメント収集を開始します</div>'
            f'<div class="tool"><span class="inp grow">配信URLを入力</span>{btn("録画開始", "pri")}</div></section>')
    sess = ""
    for s in SESS:
        sess += f'<div class="rr3"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]}</div></div></div>{three(s)}{btn("停止", "dng-o", True)}</div>'
    m2 = f'<section class="md w8"><div class="mh"><h2>稼働中セッション</h2><span class="sub">3件</span></div>{sess}</section>'
    m3 = f'<section class="md w4"><div class="mh"><h2>保存・容量</h2></div>{capbar()}</section>'
    m4 = ('<section class="md w4"><div class="mh"><h2>後処理</h2></div><div class="kvl"><div><span>SRT生成</span><span>1件 処理中</span></div>'
          '<div><span>確定待ちの録画</span><span>0件</span></div><div><span>音声字幕</span><span>待機</span></div></div></section>')
    m5 = f'<section class="md w4 wn"><div class="mh"><h2>注意</h2>{badge("warn", "1件")}</div><div class="sub">{warn_text()}</div>{btn("ログを確認", "", True)}</section>'
    return shell("E2", "dash", head("ダッシュボード") + f'<div class="mods">{inst}{m2}{m3}{m4}{m5}</div>', "top")


def stm_E2():
    def mod(title, items):
        rows = ""
        for s in items:
            st = badge("live", "配信中", True) if s[5] == "live" else badge("idle", "配信なし")
            rows += f'<div class="rr3"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[6]}</div></div></div>{st}<div class="tgs">{tg(s[3], "監視")}{tg(s[4], "自動")}</div></div>'
        return f'<section class="md w6"><div class="mh"><h2>{title}</h2><span class="sub">{len(items)}名</span></div>{rows}</section>'
    tk = [s for s in STREAMERS if s[2] == "TikTok"]
    tc = [s for s in STREAMERS if s[2] == "ツイキャス"]
    return head("配信者一覧", btn("配信者を追加", "pri")) + f'<div class="mods">{mod("TikTok", tk)}{mod("ツイキャス", tc)}</div>'


def set_E2():
    def mod(title, rows):
        out = ""
        for r in rows:
            f, u = field(r)
            mod_ = '<i class="chg"></i>' if r[7] else ""
            out += f'<div class="sr8"><span>{r[0]}{mod_}<div class="sub">{r[1]}</div></span><div class="sc2">{f}{u}</div></div>'
        return f'<section class="md w6"><div class="mh"><h2>{title}</h2></div>{out}</section>'
    tabs = "".join(f'<a class="tab{" cur" if i == 1 else ""}" href="#">{c}{"<span class=mk>2</span>" if c == "録画・保存" else ("<span class=\"mk er\">!</span>" if c == "詳細設定" else "")}</a>' for i, c in enumerate(CATS))
    return (head("設定") + f'<div class="tabs seg" role="tablist">{tabs}</div><div class="mods">{mod("同時録画と品質", ROWS[:2] + ROWS[5:])}{mod("保存先と容量", ROWS[2:5])}</div>' + savebar())


# ---------------------------------------------------------------- 案メタ情報
TYPES = [
    ("A", "Heritage Console", "既存UI継承型", "既存LiveRecorderの成熟した骨格と同梱UI基準を現行8画面に適応する。A1は忠実な継承、A2は骨格を保ったまま情報階層・グルーピング・導線を改善する。"),
    ("B", "Precision Workspace", "高密度・精密型", "テーブルを主役に、行高・整列・検索・比較効率を優先する。B1は装飾を抑えた精密な一覧、B2は数値・フィルター・行操作を集約する。"),
    ("C", "Operations Monitor", "運用監視特化型", "稼働中セッションと異常・鮮度の一次判断を中心にする。C1は独立状態ランプと鮮度、C2は既存の測定値・進行状況・システム状態を前面に置く。"),
    ("D", "Calm Studio", "洗練・静穏型", "余白・文字階層・控えめな境界で整える。D1は白と水平区切りの中性的な構成、D2は柔らかい面とグルーピングによる構成。"),
    ("E", "Adaptive Control Center", "適応型コントロールセンター", "選択対象・目的に沿って情報と操作を再配置する。E1は一覧＋詳細パネル、E2は目的別モジュール。"),
]
CANDS = [
    dict(id="A1", name="Classic Heritage", type="A", one="既存の標準骨格に忠実な左サイドバー＋要約ストリップ＋等幅2パネル",
         intent="同梱UI基準・既存シェルの寸法と配置をそのまま現行機能に適応。要約ストリップ、同格の2パネル、標準テーブル、設定は左カテゴリ＋白パネル＋保存バー。",
         pros=["既存資産・トークンをほぼそのまま再利用できる", "画面間の一貫性が高く、残り5画面への展開が速い"], cons=["情報階層はフラットで、警告と稼働中の関係が離れる", "改善余地が大きく、洗練度は他案に劣る"], burden="低"),
    dict(id="A2", name="Refined Heritage", type="A", one="同じ骨格で、状態カウンタ・警告の同居・グループ見出しにより階層を改善",
         intent="骨格はA1と同じだが、警告を稼働中パネル内に統合し、状態カウンタ→セッション行（数値を行内に集約）→右列に容量・履歴の順に視線を誘導。一覧は状態別グループ、設定は設定群＋現在値＋反映時期の列。",
         pros=["既存骨格の再利用と階層改善を両立する", "警告・数値・操作が対象の近くに集まる"], cons=["グループ見出しや行構造の共通部品が増える", "A1より余白・整列の調整量が多い"], burden="低〜中"),
    dict(id="B1", name="Precision Minimal", type="B", one="細いサイドバー・30px行・複合セル・インライン要約による精密な一覧",
         intent="Linear風に行高と文字を詰め、KPIはパネルでなく1行の要約に圧縮。稼働中と履歴を同じ表言語で縦に積み、設定は1行1項目の等幅整列。",
         pros=["一画面の情報量が多く、行の比較が速い", "装飾が少なく、実装・保守が軽い"], cons=["13px本文・低行高は拡大表示や可読性の検証が重要", "状態の独立3バッジが行内で密になる"], burden="中"),
    dict(id="B2", name="Data Command", type="B", one="フィルターチップ・選択列・数値列・行アイコンを持つデータ操作盤",
         intent="Flood/VueTorrent風。上部に測定値ミニタイル、絞り込みチップ、ソート可能な表（録画時間・サイズ・コメント）、行アイコン操作。設定は保存値・実効値・反映時期の4列表。",
         pros=["比較・絞り込み・反復操作の効率が高い", "設定の保存値と実効値の差が一目で分かる"], cons=["フィルター・列・行操作の実装負担が最大級", "一括操作は初期契約外のため無効状態の見せ方に注意"], burden="高"),
    dict(id="C1", name="Live Status Monitor", type="C", one="アイコンレール＋状態ランプ付きタイルで独立状態と鮮度を最優先",
         intent="Uptime Kuma/rust-srec風。ステータスバンドと配信者ごとのタイル（配信・録画・コメントの独立ランプ＋確認経過）を主役にし、異常を先頭に提示。設定は横タブ。",
         pros=["異常・鮮度・独立状態を一目で判断できる", "三状態の独立表示という製品契約に最も直接的"], cons=["履歴・設定など表中心の画面では他案ほど強くない", "レール幅が狭くナビ名の判読に配慮が必要"], burden="中"),
    dict(id="C2", name="Telemetry Console", type="C", one="合計録画時間・サイズ・容量・外部利用枠など既存測定値を中心に据える",
         intent="Beszel風。上段に既存の測定値（録画件数・合計時間・サイズ・コメント）、右列に保存容量とシステム・外部状態。設定は表と現在の使用状況ゲージ。",
         pros=["録画の進行・容量・外部枠の把握に強い", "既存の集計値だけで構成でき、新規指標が不要"], cons=["測定値の取得・鮮度表示の接続範囲が広い", "測定値が目立つ分、配信者単位の判断は二次的"], burden="中〜高"),
    dict(id="D1", name="Neutral Studio", type="D", one="枠なし・水平区切り・広い余白と大きな数値による中性的な構成",
         intent="Vercel/Geist風。背景 #FAFAFA、最大幅1120px、見出し24px。パネルを使わずヘアラインと余白でまとまりを作る。選択ナビは白面＋1px輪郭。",
         pros=["落ち着いた文字階層で長時間の閲覧に向く", "部品数が少なく、共通CSSが単純"], cons=["余白が広く、表密度が必要な画面では工夫が要る", "区切りが細く、グルーピングの強さは控えめ"], burden="低〜中"),
    dict(id="D2", name="Soft Studio", type="D", one="柔らかい面・角丸・グルーピングと説明＋カード形式の設定",
         intent="Linear/Raycast風。淡い着色背景に白い面を重ね、『いま／最近／保存先／注意』を面ごとに束ねる。設定は左に説明、右に面でまとめた設定群。",
         pros=["関連情報のまとまりが視覚的に明確", "設定の群構造が分かりやすい"], cons=["面と角丸が多く、データ密度では不利", "面の入れ子が増えると画面ごとの調整が必要"], burden="中"),
    dict(id="E1", name="Contextual Workspace", type="E", one="一覧と選択対象の詳細パネルで文脈に沿って関連画面へ誘導",
         intent="Docker Desktop/Immich風。ダッシュボードは稼働中リスト＋選択セッションの詳細（状態・測定値・関連リンク）、配信者一覧と設定も一覧＋詳細で構成。狭幅は既存の詳細画面へ退避。",
         pros=["一覧と詳細の往復が減り、関連導線が自然", "設定項目の影響・実効値を横で確認できる"], cons=["狭幅での詳細パネル退避と選択状態の管理が必要", "SSE更新時の選択保持など状態管理が増える"], burden="中〜高"),
    dict(id="E2", name="Modular Control Center", type="E", one="上部ナビと目的別モジュール（録画開始・稼働・容量・後処理・注意）",
         intent="Nuxt UI Dashboard/Beszel風。ナビを上部に移し、インスタント録画・稼働中・容量・後処理・注意をモジュールとして並べる。配信者はサービス別モジュール、設定は同時録画／保存先のモジュール。",
         pros=["状況と操作（インスタント録画）が同じ面で結び付く", "モジュール単位の拡張が容易"], cons=["上部ナビは8項目を幅に収める配慮が必要（狭幅で折返し）", "利用者編集やウィジェット基盤は作らない前提"], burden="中"),
]
GEN = {c["id"]: (globals()[f"dash_{c['id']}"], globals()[f"stm_{c['id']}"], globals()[f"set_{c['id']}"]) for c in CANDS}

RECOMMEND = (
    "A2（Refined Heritage）を第一推奨、C1（Live Status Monitor）を次点とします。理由：A2は既存骨格とトークンを再利用でき、M3最初の縦経路（録画開始→停止→確定→コメントSRT→履歴）を遅らせず、"
    "警告・数値・操作を対象の近くへ集めた階層改善で日常運用の品質を高められます。独立3状態の視認が最重要ならC1が最も直接的で、"
    "D1の静穏な文字階層や E1 の一覧＋詳細は、A2採用後に部品として取り込めます。これはAIの比較上の推奨であり、採用の決定ではありません。"
)


# ---------------------------------------------------------------- コンポーネント見本・アイコン見本
def comp_strip(cid):
    return (f'<div class="fit" data-w="1100" style="max-width:1100px"><div class="frame c-{cid} cs" style="width:1100px">'
            f'<div class="cs-row">{badge("live", "配信中", True)}{badge("rec", "録画中", True)}{badge("cmt", "コメント収集中", True)}{badge("warn", "録画抑止")}{badge("idle", "配信なし")}{badge("err", "取得エラー")}</div>'
            f'<div class="cs-row">{btn("インスタント録画", "pri")}{btn("配信者を追加・管理")}{btn("手動停止", "dng-o")}{btn("詳細", "", True)}<span class="inp s">配信者名・URLで検索</span><span class="sel">最高画質（best）<i>▾</i></span>'
            f'{tg(True, "監視")}{tg(False, "自動録画")}</div></div></div>')


def icon_section():
    circs = "".join(f'<figure>{circ(k, 64)}<figcaption>{v[3]}<br><code>{k}</code></figcaption></figure>' for k, v in CIRC.items())
    logos = (f'<figure>{logo("blue", 64)}<figcaption>タイトル横・デフォルト（青）</figcaption></figure>'
             f'<figure>{logo("red", 64, True)}<figcaption>録画中（赤・内部パルス）</figcaption></figure>')
    sizes = ""
    for theme in ("lt", "dk"):
        cells = ""
        for k in CIRC:
            cells += "<div class='sz'>" + "".join(circ(k, s) for s in (16, 20, 24, 32)) + "</div>"
        cells += "<div class='sz'>" + "".join(logo("blue", s) for s in (16, 20, 24, 32)) + "</div>"
        cells += "<div class='sz'>" + "".join(logo("red", s, True) for s in (16, 20, 24, 32)) + "</div>"
        sizes += f'<div class="szb {theme}"><span class="szt">{"明るい背景" if theme == "lt" else "暗い背景"}</span>{cells}</div>'
    return (f'<section id="icons" class="sec2"><h2>共通アイコン見本（UI§17.2・全案共通）</h2>'
            '<p class="note">外形・状態数・意味色は全案共通で、寸法・配置・角丸は案ごとに調整できます。本見本は比較用の最小版で、正式PNG/ICO一式は採用後に生成します。</p>'
            f'<div class="icg"><div><h3>タイトル横ロゴ（角丸四角形・2モード）</h3><div class="figs">{logos}</div></div>'
            f'<div><h3>円形6状態（トレイ／favicon 共通原本・静止）</h3><div class="figs">{circs}</div></div></div>'
            f'<h3>16 / 20 / 24 / 32px の明暗背景表示（左から円形6状態・青・赤。赤ロゴはパルス）</h3><div class="szrow">{sizes}</div></section>')


# ---------------------------------------------------------------- ページ
def page():
    nav = "".join(f'<a href="#{t[0] and "type-" + t[0]}">タイプ{t[0]}</a>' for t in TYPES)
    over = ""
    for c in CANDS:
        over += (f'<div class="ov"><a class="ovt" href="#cand-{c["id"]}"><b>{c["id"]}</b> {c["name"]}</a><div class="thumb fit" data-w="1440" data-clone="{c["id"]}-dash"></div>'
                 f'<div class="ovd">{c["one"]}</div><div class="ovm">実装負担 {c["burden"]} ・ <a href="#type-{c["type"]}">タイプ{c["type"]}で2案を比較</a></div></div>')
    types = ""
    for tid, tname, tjp, tdesc in TYPES:
        cs = [c for c in CANDS if c["type"] == tid]
        cols = ""
        for c in cs:
            cols += (f'<div class="tc"><h3><a href="#cand-{c["id"]}">{c["id"]} {c["name"]}</a></h3><div class="thumb fit" data-w="1440" data-clone="{c["id"]}-dash"></div>'
                     f'<p>{c["intent"]}</p><ul class="pc"><li class="p">長所：{"／".join(c["pros"])}</li><li class="c">短所：{"／".join(c["cons"])}</li></ul><p class="bd">相対的な実装負担：<b>{c["burden"]}</b></p></div>')
        types += (f'<section id="type-{tid}" class="sec2"><h2>タイプ{tid}：{tname} <small>{tjp}</small></h2><p>{tdesc}</p><div class="tcs">{cols}</div></section>')
    cand = ""
    for c in CANDS:
        d, s, st = GEN[c["id"]]
        cid = c["id"]

        def frame(kind, fn, w):
            return f'<div class="fit" data-w="{w}" style="max-width:{w}px"><div class="frame c-{cid}" style="width:{w}px" data-src="{cid}-{kind}">{fn()}</div></div>'
        cand += (f'<section id="cand-{cid}" class="sec2 cand"><h2>{cid} {c["name"]} <small>{dict((t[0], t[2]) for t in TYPES)[c["type"]]}</small></h2><p class="lead">{c["intent"]}</p>'
                 f'<div class="meta"><div><h4>長所</h4><ul>{"".join(f"<li>{p}</li>" for p in c["pros"])}</ul></div><div><h4>短所・注意</h4><ul>{"".join(f"<li>{p}</li>" for p in c["cons"])}</ul></div>'
                 f'<div><h4>相対的な実装負担</h4><p><b>{c["burden"]}</b></p></div></div>'
                 f'<h3>共通シェル付きダッシュボード（1440px）</h3>{frame("dash", d, 1440)}'
                 f'<h3>配信者一覧（部分見本）</h3>{frame("stm", s, 1160)}'
                 f'<h3>設定（部分見本・録画・保存カテゴリ）</h3>{frame("set", st, 1160)}'
                 f'<h3>主要共通部品（状態バッジ・ボタン・入力・トグル）</h3>{comp_strip(cid)}</section>')
    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LiveRecorder UI比較 — 5タイプ10案（架空データ・非製品）</title>
<link rel="stylesheet" href="compare.css">
<script src="compare.js" defer></script>
</head>
<body>
{SPRITE}
<header class="top"><div class="wrap">
<h1>LiveRecorder UI比較 <small>5タイプ・10案（A1〜E2）</small></h1>
<p class="note">隔離された非製品の比較ページです。全て架空データ（基準時刻 2026-11-27 {OBSERVED}）で、実API・DB・録画には接続していません。
各案は同じ利用タスク（稼働状況の把握・インスタント録画・配信者の監視設定・録画設定の保存）を別の設計思想で表現した部分見本です。10案×8画面の完成品ではありません。</p>
<nav class="jump" aria-label="比較ページ内移動"><a href="#overview">全10案一覧</a>{nav}<a href="#icons">アイコン見本</a><a href="#recommend">推奨と選び方</a>
<button type="button" id="pause" aria-pressed="false">パルスを一時停止</button></nav>
</div></header>
<main class="wrap">
<section id="overview" class="sec2"><h2>全10案一覧</h2><p>候補ID・案名・実装負担と、ダッシュボードの縮小表示です。クリックで各案の詳細表示へ移動します。縮小表示は構成の違いを見るためのもので、文字は各案の詳細表示で判読できます。</p><div class="ovg">{over}</div></section>
{types}
{icon_section()}
{cand}
<section id="recommend" class="sec2"><h2>AIの推奨と選び方</h2><p>{RECOMMEND}</p>
<p>選択は <b>個別案ID（A1・A2・B1・B2・C1・C2・D1・D2・E1・E2）</b> で指定してください。タイプ名のみでは確定できません。選択案の設計思想を損なわない範囲で、他案の有用な部品を取り込む場合があります。
全案が合わない場合は、指摘を反映した同じ5タイプ×各2案の改訂版を提示します。</p></section>
<section class="sec2"><h2>確認範囲と注意</h2><ul>
<li>ローカルの既存UI実物（トークン・シェル・状態バッジ・アイコン）を参照しました。参照実装A基準版の実画面は未確認で、A1/A2は同梱UI基準＋ローカル実物に基づく設計です。</li>
<li>設定の「反映時期」「同時録画上限」等の値は見本用の架空値で、実際の契約値ではありません。</li>
<li>全案共通：8画面・固定URL、単一ライトテーマ、フォント2択、意味色（配信中＝緑・録画中＝赤・コメント収集中＝青）、稼働中パルス（動き抑制時は静止）、設定の縦型6カテゴリと共通保存バー。</li>
<li>製品並みのWCAG検査・実操作・実データ接続は、採用された1案の正式実装で行います。</li></ul></section>
</main>
</body>
</html>
"""


if __name__ == "__main__":
    OUT.write_text(page(), encoding="utf-8")
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
