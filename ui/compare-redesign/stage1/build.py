"""REDESIGN 第1段階の比較ページ生成（開発用・製品外）。

同じ架空データから、5タイプ×2見本（A1〜E2）のスタンドアロンHTMLを出力する。
各見本は、共通シェル付きダッシュボード、配信者一覧と設定の部分見本、共通部品見本を持つ。
現行UIは BASELINE として別に並べ、選択候補に数えない。

    uv run --locked python ui/compare-redesign/stage1/build.py  ->  ui/compare-redesign/stage1/index.html
"""

from html import escape
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE / "index.html"
VERSION = "stage1-v1 (2026-12-02)"

# ------------------------------------------------------------------ 架空データ（serve_fixture.py と同じ配信者）
OBSERVED = "14:32:08"
NAV = [
    ("運用・データ", [("dash", "ダッシュボード"), ("users", "配信者一覧"), ("film", "録画履歴"), ("cc", "字幕")]),
    ("管理", [("pulse", "システム状態"), ("list", "ログ"), ("gear", "設定")]),
]
NAV_LABEL = {k: v for _, items in NAV for k, v in items}
NAV_GROUP = {k: g for g, items in NAV for k, _ in items}

# 配信者：(頭文字, 表示名, ID, サービス, 監視, 自動録画, 状態, 最終確認, 最終配信, 最終録画)
STREAMERS = [
    ("日", "日向そら", "sora_hinata", "TikTok", True, True, "live", "14:31:48", "12/02 13:45", "12/02 14:32"),
    ("森", "森かえで", "kaede_mori", "ツイキャス", True, True, "live", "14:31:41", "12/02 14:20", "12/02 14:32"),
    ("夜", "夜ふかしラジオ局", "night_owl_radio", "TikTok", True, True, "live", "14:31:34", "12/02 12:34", "12/02 14:32"),
    ("あ", "あかりスタジオ", "akari_studio", "TikTok", True, True, "error", "14:31:13", "12/02 08:32", "12/01 14:42"),
    ("は", "はるの台所", "haru_cooking", "TikTok", True, True, "off", "14:30:59", "12/02 06:32", "12/02 06:13"),
    ("と", "とても長い表示名の配信者さん（折返し確認用）", "very_long_streamer_identifier_for_layout_check", "TikTok", True, True, "off", "14:31:20", "12/01 08:32", "12/01 08:47"),
    ("み", "みなと", "minato_k", "ツイキャス", True, False, "off", "14:31:27", "12/02 09:32", "—"),
    ("ゆ", "ゆうピアノ", "yuu_piano", "ツイキャス", False, False, "disabled", "—", "—", "—"),
]
# 稼働中：(頭文字, 表示名, サービス, 方式, 開始, 録画時間, サイズ, コメント, 録画状態)
SESS = [
    ("日", "日向そら", "TikTok", "自動", "13:45:08", "00:47:00", "1.27 GiB", "1,284", "rec"),
    ("森", "森かえで", "ツイキャス", "自動", "14:20:08", "00:12:00", "0.33 GiB", "312", "rec"),
    ("夜", "夜ふかしラジオ局", "TikTok", "インスタント", "12:34:08", "01:58:00", "3.18 GiB", "2,031", "rec"),
]
# 履歴：(表示名, サービス, 方式, 日時, 録画時間, サイズ, 結果, 字幕)
HIST = [
    ("みなと", "ツイキャス", "自動", "12/02 09:32", "01:32:00", "2.31 GiB", "ok", ("完了", "完了", "完了")),
    ("はるの台所", "TikTok", "自動", "12/02 05:32", "00:41:00", "1.03 GiB", "ok", ("完了", "処理中", "待機中")),
    ("あかりスタジオ", "TikTok", "自動", "12/01 12:32", "02:10:00", "3.27 GiB", "ok", ("完了", "失敗", "部分結果")),
    ("とても長い表示名の配信者さん（折返し確認用）", "TikTok", "インスタント", "12/01 08:32", "00:15:00", "386.2 MiB", "ok", ("失敗", "発話なし", "対象なし")),
    ("森かえで", "ツイキャス", "自動", "11/29 14:32", "—", "—", "comment", ("保留", "保留", "保留")),
]
KPI = [
    ("broadcast", "監視対象", "7", "登録 8 · 監視停止 1"),
    ("live", "現在配信中", "3", "同じ配信は1件にまとめます"),
    ("rec", "現在録画中", "3", "未確定サイズ 4.78 GiB"),
    ("cmt", "コメント収集中", "3", "保存済み 3,627 件"),
    ("cc", "字幕生成中", "1", "処理中 1 / 待機 0"),
]
CAP = {"used": "11.52 GiB", "free": "310.21 GiB", "pct": 4, "min": "5 GiB",
       "by": [("日向そら", "4.53 GiB", 39), ("あかりスタジオ", "3.27 GiB", 28), ("みなと", "2.31 GiB", 20), ("はるの台所", "1.03 GiB", 9), ("その他 1名", "386.2 MiB", 4)]}
SYS = [("バックエンド", "正常 · 稼働 3日 04:12"), ("最大監視間隔", "TikTok 60.5秒（5人）"), ("音声字幕キュー", "待機 0 · 処理中 1 · 失敗 1"),
       ("コメントSRT保留", "1 件"), ("本日の確定録画／保存コメント", "2 件 ／ 313 件")]
CATS = [("rec", "録画・保存"), ("mic", "音声字幕"), ("eye", "表示"), ("key", "認証情報"), ("sliders", "詳細設定")]
# 設定行：(名前, 補足, 値, 単位, 種別, 反映, 初期値, 変更あり)
ROWS = [
    ("録画品質", "Streamlinkへ渡す品質指定", "最高画質（best）", "", "sel", "次の録画試行から", "best", False),
    ("保存先", "確定した録画・字幕の保存先（Windowsローカルの絶対パス）", "D:\\LiveRecorder", "", "path", "新規セッションから", "D:\\LiveRecorder", False),
    ("最低空き容量", "下回ると新規録画を抑止", "20", "GiB", "num", "次回の容量確認から", "5", True),
    ("アーカイブ保存期限", "確定終了からの日数（0は無期限）", "0", "日", "num", "次回の保守から", "0", False),
    ("自動削除", "保存期限を過ぎた、または最低空き容量を下回ったアーカイブの一括自動削除", "", "", "toggle", "次回の保守から", "無効", False),
]

# ------------------------------------------------------------------ 見本の定義（標準タイプ・見本ID・設計意図）
SAMPLES = [
    ("A", "A1", "Classic Heritage", "参照Aの実画面（240pxサイドバー、ページ説明、KPIカード、稼働表＋容量の2列、縦カテゴリ＋入力と単位の一体表示）に忠実に、現行の情報量を収める。",
     "既存利用者の学習コストが最小。参照Aと現行の成熟した骨格をそのまま使える。", "画面間の差が小さく、現行の「均一な白パネルの反復」という課題が残りやすい。", "低"),
    ("A", "A2", "Refined Heritage", "同じ骨格で、5カードを1本の区切り付き帯に圧縮し、稼働中を「いま」のグループに集約する。配信者は状態別にグループ化、設定は現在値と反映時期を行内に出す。",
     "骨格を変えずに情報階層を強める。稼働中・注意・容量の視線順が明確。", "グループ化の規則を全画面で揃える設計作業が要る。", "低〜中"),
    ("B", "B1", "Precision Minimal", "Linear型。200pxの細いサイドバー、13pxの本文、32pxの行、複合セルと細い区切りで、表と検索を中心に据える。カード装飾を持たない。",
     "一覧・比較の効率が高い。長い表（録画履歴・字幕）と相性が良い。", "文字が小さく密度が高い。ダッシュボードの「一目で分かる」感は弱い。", "中"),
    ("B", "B2", "Data Command", "Flood／VueTorrent型。件数付きのフィルターチップ、数値列、行末のアイコン操作で反復操作を短くする。設定は保存値・初期値・反映時期の表。",
     "絞り込みと数値比較が最短。運用量が増えても破綻しにくい。", "操作部品が多く、初見ではやや硬い。チップの状態設計が必要。", "中〜高"),
    ("C", "C1", "Live Status Monitor", "Uptime Kuma型。64pxのアイコンレールに切り替え、稼働中セッションを、配信・録画・コメントの独立ランプと確認経過を持つタイルで示す。",
     "異常・鮮度・稼働の一次判断が最速。状態の独立性が見た目で分かる。", "タイルは件数が増えると縦に長い。履歴系の画面とは文法が異なる。", "中"),
    ("C", "C2", "Telemetry Console", "Beszel型。録画時間・サイズ・コメント・空き容量の測定値を大きな数値で上段に置き、稼働表と容量・リソースのゲージで進行を追う（現行採用案と同じ方向の再設計）。",
     "測定値中心の運用に強い。現行実装の集計をそのまま使える。", "数値が多く、注意喚起が埋もれやすい。現行との差が小さい。", "中"),
    ("D", "D1", "Neutral Studio", "Vercel／Geist型。#FAFAFAの面、最大幅1120px、枠のない水平区切り、大きな数値と広い余白。色は状態だけに使う。",
     "静かで読みやすく、高級感が出る。装飾の少なさが長時間の常駐に向く。", "1画面に入る情報が少ない。表の多い画面ではスクロールが増える。", "低〜中"),
    ("D", "D2", "Soft Studio", "Raycast型。柔らかい面の色と12pxの角丸で関連情報をまとめ、背景の階層でグループを示す。設定は説明とパネルの2列。",
     "まとまりが分かりやすく、親しみやすい。設定の理解が速い。", "面が多く、密度は低め。業務画面としてはやや柔らかい。", "中"),
    ("E", "E1", "Contextual Workspace", "Docker Desktop型。一覧と選択対象の詳細パネルを並べ、配信者・セッション・関連成果物（録画詳細・字幕・ログ）への導線を文脈に沿って出す。",
     "詳細への移動が少なく、関連情報を同時に見られる。", "詳細パネルの幅だけ一覧が狭い。狭幅では既存詳細画面へ退避する。", "中〜高"),
    ("E", "E2", "Modular Control Center", "Nuxt UI Dashboard型。インスタント録画・稼働・容量・後処理・注意を目的別のモジュールに分け、状況と操作を同じモジュールで結ぶ。",
     "目的から操作に直行できる。後処理（字幕）の状況が一級の情報になる。", "モジュールの配置規則を他画面へ展開する設計作業が要る。", "中"),
]
TYPE_NAME = {"A": "Heritage Console — 既存UI継承型", "B": "Precision Workspace — 高密度・精密型", "C": "Operations Monitor — 運用監視特化型",
             "D": "Calm Studio — 洗練・静穏型", "E": "Adaptive Control Center — 適応型コントロールセンター"}

# ------------------------------------------------------------------ 部品
SPRITE = """<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
<symbol id="i-dash" viewBox="0 0 16 16"><rect x="2" y="2" width="5" height="6" rx="1"/><rect x="9" y="2" width="5" height="3" rx="1"/><rect x="9" y="7" width="5" height="7" rx="1"/><rect x="2" y="10" width="5" height="4" rx="1"/></symbol>
<symbol id="i-users" viewBox="0 0 16 16"><circle cx="6" cy="5.5" r="2.5"/><path d="M1.5 13c.4-2.4 2.3-3.7 4.5-3.7s4.1 1.3 4.5 3.7"/><path d="M10.5 3.3a2.3 2.3 0 0 1 0 4.4M12 9.6c1.4.5 2.3 1.6 2.5 3.4"/></symbol>
<symbol id="i-film" viewBox="0 0 16 16"><rect x="2" y="3" width="12" height="10" rx="1.5"/><path d="M5 3v10M11 3v10M2 6.5h3M2 9.5h3M11 6.5h3M11 9.5h3"/></symbol>
<symbol id="i-cc" viewBox="0 0 16 16"><rect x="1.8" y="3.2" width="12.4" height="9.6" rx="1.6"/><path d="M7 6.6a1.8 1.8 0 1 0 0 2.8M11.6 6.6a1.8 1.8 0 1 0 0 2.8"/></symbol>
<symbol id="i-pulse" viewBox="0 0 16 16"><path d="M1.5 8h3l1.5-4 3 8 1.5-4h4"/></symbol>
<symbol id="i-list" viewBox="0 0 16 16"><path d="M5 4h9M5 8h9M5 12h9M2 4h.01M2 8h.01M2 12h.01"/></symbol>
<symbol id="i-gear" viewBox="0 0 16 16"><circle cx="8" cy="8" r="2.2"/><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M3.6 12.4l1.1-1.1M11.3 4.7l1.1-1.1"/></symbol>
<symbol id="i-search" viewBox="0 0 16 16"><circle cx="7" cy="7" r="4.2"/><path d="M10.2 10.2 14 14"/></symbol>
<symbol id="i-stop" viewBox="0 0 16 16"><rect x="4" y="4" width="8" height="8" rx="1.5"/></symbol>
<symbol id="i-more" viewBox="0 0 16 16"><path d="M3 8h.01M8 8h.01M13 8h.01"/></symbol>
<symbol id="i-chev" viewBox="0 0 16 16"><path d="m6 3.5 4.5 4.5L6 12.5"/></symbol>
<symbol id="i-plus" viewBox="0 0 16 16"><path d="M8 3v10M3 8h10"/></symbol>
<symbol id="i-rec" viewBox="0 0 16 16"><rect x="1.8" y="4" width="9" height="8" rx="1.5"/><path d="m10.8 7 3.4-2v6l-3.4-2"/></symbol>
<symbol id="i-broadcast" viewBox="0 0 16 16"><circle cx="8" cy="8" r="1.6"/><path d="M5.2 5.2a4 4 0 0 0 0 5.6M10.8 5.2a4 4 0 0 1 0 5.6M3.2 3.2a6.8 6.8 0 0 0 0 9.6M12.8 3.2a6.8 6.8 0 0 1 0 9.6"/></symbol>
<symbol id="i-live" viewBox="0 0 16 16"><circle cx="8" cy="8" r="2.4"/><path d="M4.4 4.4a5 5 0 0 0 0 7.2M11.6 4.4a5 5 0 0 1 0 7.2"/></symbol>
<symbol id="i-cmt" viewBox="0 0 16 16"><path d="M2.5 3.5h11v7h-6l-3 2.5v-2.5h-2z"/></symbol>
<symbol id="i-mic" viewBox="0 0 16 16"><rect x="6" y="2" width="4" height="7" rx="2"/><path d="M3.5 8a4.5 4.5 0 0 0 9 0M8 12.5V14"/></symbol>
<symbol id="i-eye" viewBox="0 0 16 16"><path d="M1.5 8s2.4-4.5 6.5-4.5S14.5 8 14.5 8 12.1 12.5 8 12.5 1.5 8 1.5 8z"/><circle cx="8" cy="8" r="2"/></symbol>
<symbol id="i-key" viewBox="0 0 16 16"><circle cx="5.5" cy="10.5" r="3"/><path d="m7.6 8.4 5.9-5.9M11.5 4.5l1.6 1.6"/></symbol>
<symbol id="i-sliders" viewBox="0 0 16 16"><path d="M2 4.5h7M12 4.5h2M2 11.5h2M7 11.5h7"/><circle cx="10.5" cy="4.5" r="1.5"/><circle cx="5.5" cy="11.5" r="1.5"/></symbol>
<symbol id="i-disk" viewBox="0 0 16 16"><rect x="2" y="3" width="12" height="10" rx="1.6"/><path d="M2 9.5h12M11 11.3h.01"/></symbol>
<symbol id="i-alert" viewBox="0 0 16 16"><path d="M8 2.2 14.3 13H1.7z"/><path d="M8 6.5v3M8 11.3h.01"/></symbol>
<symbol id="i-check" viewBox="0 0 16 16"><path d="m3.5 8.5 3 3 6-7"/></symbol>
<symbol id="i-grip" viewBox="0 0 16 16"><path d="M6 4h.01M10 4h.01M6 8h.01M10 8h.01M6 12h.01M10 12h.01"/></symbol>
</defs></svg>"""


def ic(name, cls="ic"):
    return f'<svg class="{cls}" aria-hidden="true"><use href="#i-{name}"/></svg>'


def badge(kind, label, pulse=False):
    if kind == "err":
        return f'<span class="b b-err"><i class="x" aria-hidden="true">✕</i>{label}</span>'
    return f'<span class="b b-{kind}{" pulse" if pulse else ""}"><i aria-hidden="true"></i>{label}</span>'


def btn(label, kind="", sm=False, icon="", aria=""):
    cls = "btn" + (f" {kind}" if kind else "") + (" sm" if sm else "")
    a = f' aria-label="{aria}"' if aria else ""
    return f'<button type="button" class="{cls}"{a}>{ic(icon) if icon else ""}{label}</button>'


def ibtn(icon, aria, kind=""):
    return f'<button type="button" class="ib {kind}" aria-label="{aria}">{ic(icon)}</button>'


def tg(on, label="", disabled=False, text=False):
    t = f'<span class="tgl">{label}</span>' if label else ""
    st = f'<span class="tgs-t">{"ON" if on else "OFF"}</span>' if text else ""
    return (f'<span class="tgw{" dis" if disabled else ""}"><span class="tg{" on" if on else ""}" role="switch" aria-checked="{"true" if on else "false"}"'
            f' aria-label="{label or "切替"}"><i></i></span>{st}{t}</span>')


def av(ch, kind=""):
    return f'<span class="av av-{ord(ch) % 6} {kind}" aria-hidden="true">{ch}</span>'


def stm_badge(state):
    return {"live": badge("live", "配信中", True), "off": badge("idle", "オフライン"), "error": badge("err", "エラー"),
            "disabled": badge("idle", "監視OFF")}[state]


def sess_badges(s):
    return f'<span class="bs">{badge("live", "配信中", True)}{badge("rec", "録画中", True)}{badge("cmt", "コメント収集中", True)}</span>'


def hist_result(h):
    return badge("ok", "録画あり") if h[6] == "ok" else badge("idle", "録画なし・コメントあり")


SUB_KIND = {"完了": "ok", "処理中": "run", "待機中": "idle", "失敗": "err", "部分結果": "warn", "発話なし": "idle", "対象なし": "idle", "保留": "warn"}


def sub_chip(label, value):
    k = SUB_KIND[value]
    mark = "✕" if k == "err" else ""
    return f'<span class="sc sc-{k}"><span class="sc-l">{label}</span>{mark}{value}</span>'


def subs(h):
    return f'<span class="scs">{sub_chip("コメント", h[7][0])}{sub_chip("音声", h[7][1])}{sub_chip("ASS", h[7][2])}</span>'


def logo(size=28, red=True):
    src = "icons/brand-recording-pulse.svg" if red else "icons/brand-default.svg"
    return f'<img class="lg" src="{src}" width="{size}" height="{size}" alt="">'


def shell(active, body, style="side", title="LiveRecorder"):
    nav = ""
    for g, items in NAV:
        links = "".join(
            f'<li><a class="nl{" cur" if k == active else ""}" href="#"{" aria-current=page" if k == active else ""} title="{n}">{ic(k)}<span>{n}</span></a></li>'
            for k, n in items)
        nav += f'<div class="ng"><div class="gl">{g}</div><ul>{links}</ul></div>'
    crumb = f'<span class="mut">{NAV_GROUP[active]}</span><span class="mut sep">/</span><b>{NAV_LABEL[active]}</b>'
    top = f'{badge("rec", "録画中 3件", True)}<span class="fr num">表示時点 {OBSERVED}</span>'
    foot = '<div class="sf"><div>LiveRecorder v0.1.0-alpha.3</div><div class="num">ポート 8082</div></div>'
    brand = f'<div class="br">{logo()}<div class="bt"><b>{title}</b><span>Operations Console</span></div></div>'
    return (f'<div class="app {style}"><aside class="sb">{brand}<nav class="nv" aria-label="主要ナビゲーション">{nav}</nav>{foot}</aside>'
            f'<div class="mc"><header class="tb"><div class="cr">{crumb}</div><div class="tr">{top}</div></header>'
            f'<main class="mn">{body}</main></div></div>')


def head(title, acts="", desc=""):
    d = f'<p class="pd">{desc}</p>' if desc else ""
    return f'<div class="pg"><div><h1>{title}</h1>{d}</div><div class="acts">{acts}</div></div>'


def panel(title, inner, acts="", cls=""):
    h = f'<div class="ph"><h2>{title}</h2><div class="acts">{acts}</div></div>' if title else ""
    return f'<section class="pn {cls}">{h}{inner}</section>'


def notice():
    return '<div class="nt">' + ic("alert") + '<span><b>あかりスタジオ</b>：監視で3回続けて接続がタイムアウトしました</span><a href="#">システム状態</a></div>'


PRI = btn("インスタント録画", "pri", icon="rec")
SEC = btn("配信者を追加・管理")


def capbar(label=True):
    head_ = f'<div class="capl"><span>保存容量 <b class="num">{CAP["used"]}</b> / 空き <b class="num">{CAP["free"]}</b></span><span class="num">{CAP["pct"]}%</span></div>' if label else ""
    return (f'<div class="cap">{head_}<div class="bar"><i style="width:{CAP["pct"]}%"></i></div><div class="sub">最低空き容量 {CAP["min"]}</div></div>')


def breakdown():
    seg = "".join(f'<i class="bk{i}" style="width:{p}%"></i>' for i, (_, _, p) in enumerate(CAP["by"]))
    rows = "".join(f'<li><span class="dot bk{i}"></span><span class="nm">{n}</span><span class="num">{v}</span></li>' for i, (n, v, _) in enumerate(CAP["by"]))
    return f'<div class="bd"><div class="sub">配信者別の保存容量</div><div class="sbar">{seg}</div><ul class="bdl">{rows}</ul></div>'


def kv(items):
    return '<dl class="kvl">' + "".join(f'<div><dt>{a}</dt><dd class="num">{b}</dd></div>' for a, b in items) + "</dl>"


def t_sessions(dense=False):
    rows = ""
    for s in SESS:
        rows += (f'<tr><td><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div></td>'
                 f'<td>{sess_badges(s)}</td><td class="num rt">{s[5]}</td><td class="num rt">{s[6]}</td><td class="num rt">{s[7]}</td>'
                 f'<td class="rt">{btn("停止", "dng-o", True, aria=s[1] + "の録画を停止")}</td></tr>')
    return ('<div class="tw"><table class="tbl"><thead><tr><th>配信者・方式</th><th>状態</th><th class="rt">録画時間</th><th class="rt">サイズ</th>'
            f'<th class="rt">コメント</th><th class="rt"><span class="sr-only">操作</span></th></tr></thead><tbody>{rows}</tbody></table></div>')


def t_hist():
    rows = ""
    for h in HIST:
        rows += (f'<tr><td><a class="ell" href="#">{h[0]}</a><div class="sub">{h[1]} · {h[2]}</div></td><td class="num">{h[3]}</td>'
                 f'<td class="num rt">{h[4]}</td><td class="num rt">{h[5]}</td><td>{hist_result(h)}</td></tr>')
    return ('<div class="tw"><table class="tbl"><thead><tr><th>配信者</th><th>日時</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th>結果</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>')


def kpi_cards():
    return '<div class="kpis">' + "".join(
        f'<div class="kc k-{k}"><div class="kh">{ic(k if k != "rec" else "rec")}<span>{a}</span></div><b class="num">{b}</b><span class="sub">{c}</span></div>'
        for k, a, b, c in KPI) + "</div>"


def stm_tools(compact=False):
    return ('<div class="tool"><label class="fld"><span>サービス</span><span class="sel">すべて<i>▾</i></span></label>'
            '<label class="fld"><span>監視</span><span class="sel">すべて<i>▾</i></span></label>'
            f'<label class="fld grow"><span>検索（ID・表示名）</span><span class="inp">{ic("search")}名前またはID</span></label>{btn("絞り込む")}</div>')


def order_seg():
    return '<span class="seg" role="group" aria-label="並び順"><button type="button" class="on">既定順</button><button type="button">カスタム順</button></span>'


# ------------------------------------------------------------------ 設定の部分見本
def cat_nav(style=""):
    out = ""
    for i, (k, c) in enumerate(CATS):
        mark = '<span class="mk" title="未保存 1件">1</span>' if i == 0 else ""
        out += f'<li><a class="cn{" cur" if i == 0 else ""}" href="#">{ic(k)}<span>{c}</span>{mark}</a></li>'
    return f'<nav aria-label="設定カテゴリ"><ul class="cats {style}">{out}</ul></nav>'


def field(r):
    name, help_, val, unit, kind, when, init, mod = r
    if kind == "sel":
        return f'<span class="sel">{val}<i>▾</i></span>'
    if kind == "path":
        return f'<span class="inp wide">{val}</span>'
    if kind == "toggle":
        return tg(False, "無効")
    u = f'<span class="unit">{unit}</span>' if unit else ""
    return f'<span class="inp num grp{" chg" if mod else ""}">{val}{u}</span>'


def savebar(cls=""):
    return (f'<div class="svb {cls}"><span class="svt"><i class="dot"></i>未保存の変更 1件（録画・保存）</span>'
            f'<div class="acts">{btn("変更を破棄")}{btn("設定を保存", "pri")}</div></div>')


def set_rows(variant="std"):
    out = ""
    for r in ROWS:
        mod = '<i class="chgm" title="変更あり"></i>' if r[7] else ""
        meta = f'<div class="sw"><span>反映：{r[5]}</span><span>初期値 {r[6]}</span></div>'
        out += (f'<div class="srw"><div class="sl"><b>{r[0]}{mod}</b><div class="sub">{r[1]}</div></div>'
                f'<div class="sv">{field(r)}</div>{meta}</div>')
    return f'<div class="srs {variant}">{out}</div>'


def set_table():
    out = ""
    for r in ROWS:
        mod = '<i class="chgm" title="変更あり"></i>' if r[7] else ""
        out += (f'<tr><td><b>{r[0]}</b>{mod}<div class="sub">{r[1]}</div></td><td>{field(r)}</td><td class="num">{r[6]}</td><td class="sub">{r[5]}</td></tr>')
    return ('<div class="tw"><table class="tbl stbl"><thead><tr><th>項目</th><th>保存値（編集中）</th><th>初期値</th><th>反映時期</th></tr></thead>'
            f'<tbody>{out}</tbody></table></div>')


def settings_std(nav_style="", rows="std", wrap=True, title_note=""):
    inner = panel("録画・保存" + title_note, set_rows(rows)) if wrap else f'<h2 class="hh">録画・保存</h2>{set_rows(rows)}'
    return head("設定") + f'<div class="sg">{cat_nav(nav_style)}<div class="sgc">{inner}{savebar()}</div></div>'


# ------------------------------------------------------------------ 配信者一覧の部分見本（共通の表）
def stm_table(cols="std", label_toggles=False):
    rows = ""
    for s in STREAMERS[:6]:
        mon_off = not s[4]
        acts = (f'<div class="acts">{btn("確認", "", True)}{btn("編集", "", True)}{btn("削除", "dng-o", True)}</div>' if cols == "std"
                else f'<div class="acts">{ibtn("check", s[1] + "の状態を確認")}{ibtn("more", s[1] + "の操作")}</div>')
        rows += (f'<tr><td><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]}</div></div></div></td>'
                 f'<td>{stm_badge(s[6])}</td><td>{tg(s[4], "監視", text=label_toggles)}</td><td>{tg(s[5], "自動録画", mon_off, text=label_toggles)}</td>'
                 f'<td class="sub num">確認 {s[7]}<br>録画 {s[9]}</td><td class="rt">{acts}</td></tr>')
    return ('<div class="tw"><table class="tbl"><thead><tr><th>配信者</th><th>状態</th><th>監視</th><th>自動録画</th><th>最終確認／録画</th>'
            f'<th class="rt"><span class="sr-only">操作</span></th></tr></thead><tbody>{rows}</tbody></table></div>')


def stm_summary():
    return ('<div class="sum"><span><b class="num">8</b> 件</span><span>配信中 <b class="num">3</b></span><span>監視停止 <b class="num">1</b></span>'
            f'<span class="e">{ic("alert")}エラー <b class="num">1</b></span></div>')


# ------------------------------------------------------------------ 共通部品見本（各見本のトークンで描く）
def parts():
    log = "".join(f'<tr><td class="num">14:3{i}:0{i}</td><td>{badge(k, lv)}</td><td class="mono ell">{m}</td></tr>' for i, (k, lv, m) in enumerate([
        ("idle", "DEBUG", "monitor tick service=tiktok due=5"), ("ok", "INFO", "録画を開始しました session=0101…0101"),
        ("warn", "WARNING", "コメント接続を再試行します（2回目）"), ("err", "ERROR", "接続がタイムアウトしました streamer=akari_studio")]))
    long_row = (f'<div class="pe">{av("と")}<div class="mn0"><a class="ell" href="#">{STREAMERS[5][1]}</a>'
                f'<div class="sub ell">TikTok · @{STREAMERS[5][2]} · 2026/12/01 08:32:08 — 08:47:08</div></div></div>')
    return (
        '<div class="parts">'
        f'<div class="pc"><h3>状態バッジ</h3><div class="row">{badge("live", "配信中", True)}{badge("rec", "録画中", True)}{badge("cmt", "コメント収集中", True)}'
        f'{badge("idle", "オフライン")}{badge("warn", "保留")}{badge("err", "エラー")}{badge("ok", "録画あり")}</div></div>'
        f'<div class="pc"><h3>ボタン</h3><div class="row">{btn("設定を保存", "pri")}{btn("変更を破棄")}{btn("停止", "dng-o")}'
        f'<button type="button" class="btn pri" disabled>保存中…</button>{ibtn("more", "操作")}</div></div>'
        f'<div class="pc"><h3>入力</h3><div class="row"><span class="inp">{ic("search")}名前またはID</span><span class="sel">すべて<i>▾</i></span>'
        f'<span class="inp num grp">20<span class="unit">GiB</span></span>{tg(True, "監視")}{tg(False, "自動録画", True)}</div></div>'
        f'<div class="pc"><h3>空・エラー</h3><div class="emp">{ic("film", "ic lgx")}<b>まだ録画履歴がありません</b><span class="sub">監視中の配信者が配信を始めると、ここに表示されます。</span></div>'
        f'<div class="err-in">{ic("alert")}<span>保存先が見つかりません。入力した値は保持しています。</span></div></div>'
        f'<div class="pc"><h3>高密度な行・長文と時刻</h3>{long_row}<div class="dense">'
        + "".join(f'<div class="dr"><span class="num">09:3{i}:{i}5.000</span><span class="num mut">+00:0{i}:1{i}.000</span><span class="kd">コメント</span><span class="ell">視聴者{i + 1}</span><span class="ell">長文コメントの表示確認です。列幅と折返しが崩れないかを確認します。</span></div>' for i in range(3))
        + '</div></div>'
        f'<div class="pc"><h3>ログレベル</h3><div class="tw"><table class="tbl lg">{log}</table></div></div>'
        f'<div class="pc"><h3>操作フィードバック</h3><div class="toasts"><div class="toast ok">{ic("check")}設定を保存しました（次の録画試行から反映）</div>'
        f'<div class="toast ng">{ic("alert")}停止できませんでした。状態を再確認しています</div>'
        f'<div class="inl-p">{ic("stop")}停止を要求しました · 応答待ち</div></div></div>'
        '</div>')


# ------------------------------------------------------------------ A：Heritage
def A1():
    side = panel("保存容量", capbar() + breakdown(), btn("照合", "", True)) + panel("システム・字幕・外部", kv(SYS), btn("システム状態", "", True))
    dash = shell("dash", head("ダッシュボード", PRI + SEC, "監視・録画・コメント収集の稼働状況を確認します") + notice() + kpi_cards()
                 + f'<div class="g21"><div class="col">{panel("稼働中セッション <span class=cnt>3</span>", t_sessions(), btn("録画履歴", "", True))}'
                 f'{panel("直近の録画履歴", t_hist(), btn("すべて表示", "lnk", True))}</div><div class="col">{side}</div></div>')
    stm = head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus"), "監視対象のアカウントと、自動録画の有無を管理します") + panel("", stm_summary() + stm_table("dots"), "", "np")
    return dash, stm, settings_std("icons", "std")


def A2():
    strip = ('<div class="strip">' + "".join(f'<div class="si k-{k}"><span class="sl">{ic(k)}{a}</span><b class="num">{b}</b><span class="sub">{c}</span></div>'
                                             for k, a, b, c in KPI) + "</div>")
    now = ""
    for s in SESS:
        now += (f'<div class="nr"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div>{sess_badges(s)}</div></div>'
                f'<div class="nm3"><span><b class="num">{s[5]}</b><small>録画時間</small></span><span><b class="num">{s[6]}</b><small>サイズ</small></span>'
                f'<span><b class="num">{s[7]}</b><small>コメント</small></span></div>{btn("停止", "dng-o", True)}</div>')
    hist = "".join(f'<div class="hr"><div class="mn0"><a class="ell" href="#">{h[0]}</a><div class="sub">{h[3]} · {h[1]} · {h[2]}</div></div><span class="num">{h[4]}</span>{subs(h)}</div>' for h in HIST[:4])
    main = panel("いま稼働中", notice() + f'<div class="nrs">{now}</div>', btn("録画履歴", "", True), "grp")
    side = panel("保存容量", capbar() + breakdown(), btn("照合", "", True), "grp") + panel("システム・字幕・外部", kv(SYS), "", "grp")
    dash = shell("dash", head("ダッシュボード", PRI + SEC) + strip + f'<div class="g21"><div class="col">{main}{panel("直近の録画履歴", f"<div class=hrs>{hist}</div>", btn("すべて表示", "lnk", True), "grp")}</div><div class="col">{side}</div></div>')

    def grp(title, items):
        rows = ""
        for s in items:
            rows += (f'<div class="gr"><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]} · 確認 {s[7]}</div></div></div>'
                     f'{stm_badge(s[6])}<div class="tgs">{tg(s[4], "監視")}{tg(s[5], "自動録画", not s[4])}</div>'
                     f'<div class="acts">{btn("確認", "", True)}{btn("編集", "", True)}{ibtn("more", s[1] + "の操作")}</div></div>')
        return f'<div class="gh"><span>{title}</span><span class="sub">{len(items)}名</span></div>{rows}'
    stm = head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + stm_tools() + panel(
        "", grp("配信中", STREAMERS[:3]) + grp("注意が必要", STREAMERS[3:4]) + grp("待機・停止中", STREAMERS[4:6]), "", "grp np")

    def group(title, note, rows):
        out = ""
        for r in rows:
            mod = '<i class="chgm"></i>' if r[7] else ""
            out += (f'<div class="srw a2"><div class="sl"><b>{r[0]}{mod}</b><div class="sub">{r[1]}</div></div><div class="sv">{field(r)}</div>'
                    f'<div class="sw"><span>現在 {r[2] or "無効"}{(" " + r[3]) if r[3] else ""}</span><span>{r[5]}</span></div></div>')
        return f'<div class="sgh"><h3>{title}</h3><span class="sub">{note}</span></div>{out}'
    inner = group("録画", "録画開始時に参照", ROWS[:2]) + group("容量と保存期間", "新規録画の抑止と保守の条件", ROWS[2:])
    sett = head("設定") + f'<div class="sg">{cat_nav("icons")}<div class="sgc"><section class="pn grp">{inner}</section>{savebar()}</div></div>'
    return dash, stm, sett


# ------------------------------------------------------------------ B：Precision
def B1():
    line = ('<div class="il">' + "".join(f'<span>{a} <b class="num">{b}</b></span>' for _, a, b, _ in KPI)
            + f'<span>容量 <b class="num">{CAP["used"]}</b> / 空き <b class="num">{CAP["free"]}</b></span><span class="w">{ic("alert")}注意 <b class="num">1</b></span></div>')
    rows = ""
    for s in SESS:
        rows += (f'<tr><td><div class="pe c">{av(s[0], "sm")}<a href="#">{s[1]}</a></div></td><td class="sub">{s[2]} · {s[3]}</td><td>{sess_badges(s)}</td>'
                 f'<td class="num rt">{s[5]}</td><td class="num rt">{s[6]}</td><td class="num rt">{s[7]}</td><td class="rt">{btn("停止", "dng-o", True)}</td></tr>')
    t1 = ('<div class="tw"><table class="tbl d"><thead><tr><th>配信者</th><th>サービス・方式</th><th>状態</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th class="rt">コメント</th><th></th></tr></thead>'
          f"<tbody>{rows}</tbody></table></div>")
    r2 = "".join(f'<tr><td><a class="ell" href="#">{h[0]}</a></td><td class="num sub">{h[3]}</td><td class="num rt">{h[4]}</td>'
                 f'<td class="num rt">{h[5]}</td><td>{subs(h)}</td></tr>' for h in HIST)
    t2 = ('<div class="tw"><table class="tbl d"><thead><tr><th>配信者</th><th>日時</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th>字幕（コメント・音声・ASS）</th></tr></thead>'
          f"<tbody>{r2}</tbody></table></div>")
    side = f'<div class="sec"><h2>保存容量</h2>{capbar()}{breakdown()}</div><div class="sec"><h2>システム・字幕・外部</h2>{kv(SYS)}</div>'
    body = (head("ダッシュボード", PRI + btn("配信者", "", icon="users")) + line + notice()
            + f'<div class="g31"><div><div class="sec"><h2>稼働中 <span class="mut">3</span></h2>{t1}</div><div class="sec"><h2>直近の録画 <span class="mut">5</span></h2>{t2}</div></div><div>{side}</div></div>')
    dash = shell("dash", body)
    rows = ""
    for s in STREAMERS[:6]:
        rows += (f'<tr><td><div class="pe c">{av(s[0], "sm")}<a class="ell" href="#">{s[1]}</a></div></td><td class="sub ell">{s[3]} · @{s[2]}</td><td>{stm_badge(s[6])}</td>'
                 f'<td>{tg(s[4], "監視")}</td><td>{tg(s[5], "自動録画", not s[4])}</td><td class="num sub">{s[7]}</td><td class="num sub">{s[9]}</td><td class="rt">{ibtn("more", s[1] + "の操作")}</td></tr>')
    t = ('<div class="tw"><table class="tbl d"><thead><tr><th>配信者</th><th>ID</th><th>状態</th><th>監視</th><th>自動</th><th>確認</th><th>最終録画</th><th></th></tr></thead>'
         f"<tbody>{rows}</tbody></table></div>")
    tools = f'<div class="tool c"><span class="inp grow">{ic("search")}フィルター：名前・ID</span><span class="sel">サービス<i>▾</i></span><span class="sel">監視<i>▾</i></span><span class="sub">8件</span>{order_seg()}{btn("追加", "pri", True, "plus")}</div>'
    stm = head("配信者一覧") + tools + t
    out = ""
    for r in ROWS:
        mod = '<i class="chgm"></i>' if r[7] else ""
        out += f'<div class="srw b1"><div class="sl"><b>{r[0]}</b>{mod}<span class="sub">{r[1]}</span></div><div class="sv">{field(r)}</div><span class="sub">{r[5]} · 初期値 {r[6]}</span></div>'
    sett = head("設定") + f'<div class="sg c">{cat_nav("c")}<div class="sgc"><h2 class="hh">録画・保存</h2><div class="srs c">{out}</div>{savebar("c")}</div></div>'
    return dash, stm, sett


def B2():
    tiles = ('<div class="mt">' + "".join(f'<div><span class="sub">{a}</span><b class="num">{b}</b></div>' for _, a, b, _ in KPI)
             + f'<div><span class="sub">保存容量</span><b class="num">{CAP["used"]}</b></div><div><span class="sub">空き</span><b class="num">{CAP["free"]}</b></div></div>')
    chips = ('<div class="chips"><span class="chip on">稼働中 <b>3</b></span><span class="chip">録画中 <b>3</b></span><span class="chip">コメント収集中 <b>3</b></span>'
             f'<span class="chip w">{ic("alert")}注意 <b>1</b></span><span class="sp"></span><span class="inp s">{ic("search")}配信者・サービスで絞り込み</span></div>')
    rows = ""
    for s in SESS:
        rows += (f'<tr><td><div class="pe c">{av(s[0], "sm")}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · {s[4]}</div></div></div></td>'
                 f'<td>{sess_badges(s)}</td><td class="num rt">{s[5]}</td><td class="num rt">{s[6]}</td><td class="num rt">{s[7]}</td>'
                 f'<td class="rt"><span class="ia">{ibtn("stop", s[1] + "の録画を停止", "dng")}{ibtn("chev", s[1] + "の詳細")}</span></td></tr>')
    t = ('<div class="tw"><table class="tbl d s"><thead><tr><th>配信者・方式・開始 ▴</th><th>状態</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th class="rt">コメント</th><th></th></tr></thead>'
         f"<tbody>{rows}</tbody></table></div>")
    r2 = "".join(f'<tr><td><a class="ell" href="#">{h[0]}</a><div class="sub">{h[1]} · {h[2]}</div></td><td class="num">{h[3]}</td><td class="num rt">{h[4]}</td>'
                 f'<td class="num rt">{h[5]}</td><td>{subs(h)}</td></tr>' for h in HIST)
    t2 = ('<div class="tw"><table class="tbl d s"><thead><tr><th>配信者</th><th>日時 ▾</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th>字幕（コメント・音声・ASS）</th></tr></thead>'
          f"<tbody>{r2}</tbody></table></div>")
    side = panel("保存容量", capbar() + breakdown(), ibtn("check", "ストレージ照合"), "") + panel("システム・外部", kv(SYS), "", "")
    dash = shell("dash", head("ダッシュボード", PRI + SEC) + tiles + notice() + f'<div class="g31"><div>{chips}{t}<h2 class="hh">直近の録画</h2>{t2}</div><div class="col">{side}</div></div>')
    rows = ""
    for s in STREAMERS[:6]:
        rows += (f'<tr><td><div class="pe c">{av(s[0], "sm")}<a class="ell" href="#">{s[1]}</a></div></td><td class="sub">{s[3]}</td><td>{stm_badge(s[6])}</td>'
                 f'<td>{tg(s[4], "監視")}</td><td>{tg(s[5], "自動録画", not s[4])}</td><td class="num sub">{s[7]}</td><td class="num sub">{s[8]}</td><td class="num sub">{s[9]}</td>'
                 f'<td class="rt"><span class="ia">{ibtn("check", s[1] + "を確認")}{ibtn("more", s[1] + "の操作")}</span></td></tr>')
    t = ('<div class="tw"><table class="tbl d s"><thead><tr><th>配信者 ▴</th><th>サービス</th><th>状態</th><th>監視</th><th>自動録画</th><th>確認</th><th>最終配信</th><th>最終録画</th><th></th></tr></thead>'
         f"<tbody>{rows}</tbody></table></div>")
    chips = ('<div class="chips"><span class="chip on">すべて <b>8</b></span><span class="chip">配信中 <b>3</b></span><span class="chip">監視ON <b>7</b></span><span class="chip">自動録画ON <b>6</b></span>'
             f'<span class="chip w">{ic("alert")}エラー <b>1</b></span><span class="sp"></span><span class="inp s">{ic("search")}名前またはID</span>{order_seg()}{btn("追加", "pri", True, "plus")}</div>')
    stm = head("配信者一覧") + chips + t
    sett = head("設定") + f'<div class="sg c">{cat_nav("c")}<div class="sgc">{panel("録画・保存", set_table(), "", "np")}{savebar()}</div></div>'
    return dash, stm, sett


# ------------------------------------------------------------------ C：Operations
def lamp(label, state, text, pulse=False):
    return f'<div class="lp lp-{state}"><i class="{"pulse" if pulse else ""}" aria-hidden="true"></i><div><b>{label}</b><span>{text}</span></div></div>'


def C1():
    head_c = ('<div class="sbd">' + "".join(f'<div class="k-{k}"><b class="num">{b}</b><span>{a}</span></div>' for k, a, b, _ in KPI)
              + f'<div class="w"><b class="num">1</b><span>注意</span></div><div class="sp"></div>{PRI}</div>')
    tiles = ""
    for s in SESS:
        tiles += (f'<div class="tile"><div class="th"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div><span class="fresh num">確認 3秒前</span></div>'
                  f'<div class="lps">{lamp("配信", "live", "配信中", True)}{lamp("録画", "rec", s[5] + " · " + s[6], True)}{lamp("コメント", "cmt", s[7] + " 件", True)}</div>'
                  f'<div class="tf"><a href="#" class="sub">録画詳細</a>{btn("停止", "dng-o", True)}</div></div>')
    for s in STREAMERS[3:5]:
        st = ("err", "タイムアウト ×3") if s[6] == "error" else ("idle", "オフライン")
        tiles += (f'<div class="tile {"bad" if s[6] == "error" else "dim"}"><div class="th"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[3]} · 監視中</div></div></div><span class="fresh num">確認 {s[7]}</span></div>'
                  f'<div class="lps">{lamp("配信", st[0], st[1])}{lamp("録画", "idle", "なし")}{lamp("コメント", "idle", "なし")}</div></div>')
    side = panel("保存容量", capbar() + breakdown(), "", "") + panel("後処理・外部", kv(SYS[1:]), "", "")
    dash = shell("dash", head("ダッシュボード") + head_c + notice() + f'<div class="g31"><div class="tiles">{tiles}</div><div class="col">{side}</div></div>', "rail")
    cards = ""
    for s in STREAMERS[:6]:
        cls = {"live": "", "error": " bad", "off": " dim", "disabled": " dim"}[s[6]]
        cards += (f'<div class="tile{cls}"><div class="th"><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]}</div></div></div>{stm_badge(s[6])}</div>'
                  f'<div class="tgs">{tg(s[4], "監視")}{tg(s[5], "自動録画", not s[4])}</div><div class="tf"><span class="sub num">確認 {s[7]}</span><span class="acts">{btn("確認", "", True)}{ibtn("more", s[1] + "の操作")}</span></div></div>')
    stm = head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + stm_summary() + f'<div class="tiles t3">{cards}</div>'
    return dash, stm, settings_std("rail", "std")


def C2():
    ms = ('<div class="mt big">' + "".join(f'<div><span class="sub">{a}</span><b class="num">{b}</b><span class="sub">{c}</span></div>' for a, b, c in
          [("録画中", "3 件", "未確定サイズ 4.78 GiB"), ("録画時間（合計）", "02:57:00", "3件の稼働中"), ("コメント（稼働中）", "3,627 件", "保存済み 3,627"), ("空き容量", CAP["free"], "最低 5 GiB")]) + "</div>")
    rows = ""
    for s in SESS:
        rows += (f'<tr><td><div class="pe c">{av(s[0], "sm")}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div></td><td>{sess_badges(s)}</td>'
                 f'<td class="num rt"><b>{s[5]}</b></td><td class="num rt">{s[6]}</td><td class="num rt">{s[7]}</td><td class="rt">{btn("停止", "dng-o", True)}</td></tr>')
    t = ('<div class="tw"><table class="tbl d"><thead><tr><th>配信者・方式</th><th>状態</th><th class="rt">録画時間</th><th class="rt">サイズ</th><th class="rt">コメント</th><th></th></tr></thead>'
         f"<tbody>{rows}</tbody></table></div>")
    res = "".join(f'<div class="rb"><div class="capl"><span>{a}</span><span class="num">{b}%</span></div><div class="bar"><i style="width:{b}%"></i></div></div>' for a, b in [("CPU", 27), ("RAM 47.2 / 127.6 GiB", 36), ("GPU", 15), ("GPUメモリ 4.6 / 15.9 GiB", 29)])
    side = (panel("システム", res + kv([("監視対象", "7 / 登録 8"), ("現在配信中", "3"), ("字幕生成中", "処理中 1 / 待機 0")] + SYS), "", "")
            + panel("保存容量", capbar() + breakdown(), btn("照合", "", True), ""))
    dash = shell("dash", head("ダッシュボード", PRI) + ms + notice() + f'<div class="g21"><div class="col">{panel("稼働中セッション（3件）", t, "", "np")}{panel("直近の録画履歴", t_hist(), "", "np")}</div><div class="col">{side}</div></div>')
    rows = ""
    cnt = {"日": ("18", "4.53 GiB"), "森": ("9", "1.20 GiB"), "夜": ("12", "2.86 GiB"), "あ": ("7", "3.27 GiB"), "は": ("4", "1.03 GiB"), "と": ("1", "386.2 MiB")}
    for s in STREAMERS[:6]:
        rows += (f'<tr><td><div class="pe c">{av(s[0], "sm")}<a class="ell" href="#">{s[1]}</a></div></td><td class="sub">{s[3]}</td><td>{stm_badge(s[6])}</td><td class="num sub">{s[7]}</td>'
                 f'<td class="num rt">{cnt[s[0]][0]}</td><td class="num rt">{cnt[s[0]][1]}</td><td>{tg(s[4], "監視")}</td><td>{tg(s[5], "自動録画", not s[4])}</td><td class="rt">{ibtn("more", s[1] + "の操作")}</td></tr>')
    t = ('<div class="tw"><table class="tbl d"><thead><tr><th>配信者</th><th>サービス</th><th>状態</th><th>最終確認</th><th class="rt">録画数</th><th class="rt">保存容量</th><th>監視</th><th>自動</th><th></th></tr></thead>'
         f"<tbody>{rows}</tbody></table></div>")
    stm = head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + stm_tools() + panel("監視対象と最終確認（8名）", t, "", "np")
    sett = head("設定") + f'<div class="sg">{cat_nav()}<div class="sgc">{panel("録画・保存", set_table(), "", "np")}{panel("現在の使用状況", capbar(), "", "")}{savebar()}</div></div>'
    return dash, stm, sett


# ------------------------------------------------------------------ D：Calm
def D1():
    kp = '<div class="kp">' + "".join(f'<div><span class="sub">{a}</span><b class="num">{b}</b><span class="sub">{c}</span></div>' for _, a, b, c in KPI) + "</div>"
    rows = ""
    for s in SESS:
        rows += (f'<div class="hl"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div>{sess_badges(s)}'
                 f'<span class="num">{s[5]}</span><span class="num mut">{s[6]}</span><span class="num mut">{s[7]} 件</span>{btn("停止", "dng-o", True)}</div>')
    hist = "".join(f'<div class="hl s2"><div class="mn0"><a class="ell" href="#">{h[0]}</a><div class="sub">{h[1]} · {h[2]}</div></div><span class="sub num">{h[3]}</span><span class="num">{h[4]}</span>{subs(h)}</div>' for h in HIST[:4])
    body = (head("ダッシュボード", PRI + btn("配信者", "ghost")) + kp + f'<div class="soft-n">{ic("alert")}あかりスタジオ：監視で3回続けて接続がタイムアウトしました <a href="#">確認する</a></div>'
            + f'<div class="hn"><div class="hnh"><h2>稼働中</h2><span class="sub">3件</span></div>{rows}</div>'
            + f'<div class="g2"><div class="hn"><div class="hnh"><h2>最近の録画</h2><a href="#" class="sub">すべて</a></div>{hist}</div>'
            + f'<div class="hn"><div class="hnh"><h2>保存容量</h2><a href="#" class="sub">照合</a></div>{capbar()}{breakdown()}</div></div>')
    dash = shell("dash", body)
    rows = ""
    for s in STREAMERS[:6]:
        rows += (f'<div class="hl"><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]}</div></div></div>{stm_badge(s[6])}'
                 f'<div class="tgs">{tg(s[4], "監視")}{tg(s[5], "自動録画", not s[4])}</div><span class="sub num">確認 {s[7]}</span>{ibtn("more", s[1] + "の操作")}</div>')
    stm = head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + f'<div class="tool"><span class="inp grow">{ic("search")}名前またはID</span><span class="sel">サービス<i>▾</i></span><span class="sel">監視<i>▾</i></span></div>' + f'<div class="hn">{rows}</div>'
    out = ""
    for r in ROWS:
        mod = '<i class="chgm"></i>' if r[7] else ""
        out += f'<div class="srw d1"><div class="sl"><b>{r[0]}{mod}</b><div class="sub">{r[1]}</div></div><div class="sv">{field(r)}<div class="sub">{r[5]} · 初期値 {r[6]}</div></div></div>'
    sett = head("設定") + f'<div class="sg">{cat_nav("plain")}<div class="sgc"><h2 class="hh">録画・保存</h2><div class="hn tight">{out}</div>{savebar("soft")}</div></div>'
    return dash, stm, sett


def D2():
    sess = ""
    for s in SESS:
        sess += (f'<div class="chipr"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div>{sess_badges(s)}'
                 f'<div class="nm3"><span><b class="num">{s[5]}</b><small>録画時間</small></span><span><b class="num">{s[6]}</b><small>サイズ</small></span><span><b class="num">{s[7]}</b><small>コメント</small></span></div>{btn("停止", "dng-o", True)}</div>')
    hero = f'<section class="soft big"><div class="sh2"><h2>いま</h2><span class="sub">監視 7/8 · 配信 3 · 録画 3 · コメント 3 · 字幕 1</span></div>{sess}</section>'
    cap = f'<section class="soft"><div class="sh2"><h2>保存先</h2>{btn("照合", "ghost", True)}</div>{capbar()}{breakdown()}</section>'
    hist = '<section class="soft"><div class="sh2"><h2>最近の録画</h2><a class="sub" href="#">すべて</a></div>' + "".join(
        f'<div class="rr"><div class="mn0"><a class="ell" href="#">{h[0]}</a><div class="sub">{h[3]} · {h[1]}</div></div><span class="num">{h[4]}</span>{subs(h)}</div>' for h in HIST[:4]) + "</section>"
    warn = f'<section class="soft wn"><div class="sh2"><h2>注意</h2>{badge("err", "1件")}</div><div>あかりスタジオ：監視で3回続けて接続がタイムアウトしました</div><a class="sub" href="#">システム状態を開く</a></section>'
    sysm = f'<section class="soft"><div class="sh2"><h2>システム・字幕</h2></div>{kv(SYS)}</section>'
    dash = shell("dash", head("ダッシュボード", PRI + SEC) + f'<div class="g21 s"><div class="col">{hero}{hist}</div><div class="col">{warn}{cap}{sysm}</div></div>')
    cards = ""
    for s in STREAMERS[:6]:
        cards += (f'<div class="soft row"><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]} · 確認 {s[7]}</div></div></div>'
                  f'{stm_badge(s[6])}<div class="tgs">{tg(s[4], "監視")}{tg(s[5], "自動録画", not s[4])}</div><span class="acts">{btn("確認", "ghost", True)}{btn("編集", "ghost", True)}{ibtn("more", s[1] + "の操作")}</span></div>')
    stm = head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + stm_tools() + f'<div class="col g8">{cards}</div>'

    def card(title, note, rows):
        out = ""
        for r in rows:
            mod = '<i class="chgm"></i>' if r[7] else ""
            out += f'<div class="srw d2"><div class="sl"><b>{r[0]}{mod}</b><div class="sub">{r[1]}</div><div class="sub">反映：{r[5]} · 初期値 {r[6]}</div></div><div class="sv">{field(r)}</div></div>'
        return f'<div class="sd"><div><h3>{title}</h3><div class="sub">{note}</div></div><div class="soft">{out}</div></div>'
    sett = head("設定") + f'<div class="sg">{cat_nav("pill")}<div class="sgc">{card("録画", "録画の品質と、確定した録画・字幕の保存先。保存先の変更は新規セッションから反映します。", ROWS[:2])}{card("容量と保存期間", "空き容量が下回ったときの新規録画の抑止と、期限を過ぎたアーカイブの扱い。", ROWS[2:])}{savebar("soft")}</div></div>'
    return dash, stm, sett


# ------------------------------------------------------------------ E：Adaptive
def E1():
    lst = ""
    for i, s in enumerate(SESS):
        lst += (f'<a class="li{" sel" if i == 0 else ""}" href="#"{" aria-current=true" if i == 0 else ""}><div class="pe">{av(s[0])}<div><b>{s[1]}</b><div class="sub">{s[2]} · {s[3]} · {s[5]}</div></div></div>'
                f'<span class="lb">{badge("rec", "録画中", True)}</span></a>')
    lst += '<div class="lgh">注意</div>' + f'<a class="li" href="#"><div class="pe">{av("あ")}<div><b>あかりスタジオ</b><div class="sub">タイムアウト ×3 · 確認 14:31:13</div></div></div>{badge("err", "エラー")}</a>'
    lst += '<div class="lgh">最近の録画</div>' + "".join(f'<a class="li dim" href="#"><div class="pe">{av(h[0][0])}<div class="mn0"><b class="ell">{h[0]}</b><div class="sub">{h[3]} · {h[4]}</div></div></div></a>' for h in HIST[:3])
    s = SESS[0]
    detail = (f'<div class="dp"><div class="dh"><div class="pe lg">{av(s[0])}<div><h2>{s[1]}</h2><div class="sub">{s[2]} · {s[3]} · 開始 {s[4]}</div></div></div><div class="acts">{btn("録画を停止", "dng-o")}</div></div>'
              f'<div class="dbs">{sess_badges(s)}</div>'
              f'<div class="dg"><div><span class="sub">録画時間</span><b class="num">{s[5]}</b></div><div><span class="sub">サイズ</span><b class="num">{s[6]}</b></div><div><span class="sub">コメント</span><b class="num">{s[7]} 件</b></div></div>'
              f'<div class="rel"><h3>関連</h3><a class="rl2" href="#">{ic("film")}<span>録画セッションの詳細<small>区間・3種字幕・アーカイブ</small></span>{ic("chev")}</a>'
              f'<a class="rl2" href="#">{ic("cc")}<span>コメント原文<small>{s[7]} 件</small></span>{ic("chev")}</a><a class="rl2" href="#">{ic("users")}<span>配信者の設定<small>監視 ON · 自動録画 ON</small></span>{ic("chev")}</a>'
              f'<a class="rl2" href="#">{ic("list")}<span>関連ログ<small>警告 0 件</small></span>{ic("chev")}</a></div></div>')
    sys_ = (f'<div class="ctxs"><div>{ic("broadcast")}<span>監視 <b class="num">7</b> / 8</span></div><div>{ic("live")}<span>配信 <b class="num">3</b> · 録画 <b class="num">3</b> · コメント <b class="num">3</b></span></div>'
            f'<div>{ic("cc")}<span>字幕 処理中 <b class="num">1</b> · 失敗 <b class="num">1</b></span></div><div>{ic("disk")}<span>空き <b class="num">{CAP["free"]}</b></span></div>'
            f'<div>{ic("pulse")}<span>バックエンド 正常 · 最大監視間隔 60.5秒</span></div></div>')
    dash = shell("dash", head("ダッシュボード", PRI + SEC) + sys_ + f'<div class="ms"><div class="mlist"><div class="lgh">稼働中（3件）</div>{lst}</div>{detail}</div>')
    lst = ""
    for i, s in enumerate(STREAMERS[:7]):
        lst += f'<a class="li{" sel" if i == 3 else ""}" href="#"><div class="pe">{av(s[0])}<div class="mn0"><b class="ell">{s[1]}</b><div class="sub ell">{s[3]} · @{s[2]}</div></div></div>{stm_badge(s[6])}</a>'
    s = STREAMERS[3]
    d = (f'<div class="dp"><div class="dh"><div class="pe lg">{av(s[0])}<div><h2>{s[1]}</h2><div class="sub">{s[3]} · @{s[2]}</div></div></div><div class="acts">{btn("確認")}{btn("編集")}{btn("削除", "dng-o")}</div></div>'
         f'<div class="err-in">{ic("alert")}<span>監視で3回続けて接続がタイムアウトしました（最終確認 {s[7]}）</span></div>'
         f'<div class="tgs v">{tg(True, "監視")}{tg(True, "自動録画")}</div>'
         f'<div class="dg"><div><span class="sub">最終確認</span><b class="num">{s[7]}</b></div><div><span class="sub">最終配信</span><b class="num">{s[8]}</b></div><div><span class="sub">最終録画</span><b class="num">{s[9]}</b></div></div>'
         f'<div class="rel"><h3>最近の録画</h3><a class="rl2" href="#">{ic("film")}<span>12/01 12:32 · 自動<small>02:10:00 · 3.27 GiB</small></span>{subs(HIST[2])}</a></div></div>')
    stm = head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + f'<div class="ms"><div class="mlist"><span class="inp s">{ic("search")}名前またはID</span>{lst}</div>{d}</div>'
    out = ""
    for r in ROWS:
        mod = '<i class="chgm"></i>' if r[7] else ""
        out += f'<div class="srw e1{" sel" if r[7] else ""}"><b>{r[0]}{mod}</b><div class="sv">{field(r)}</div></div>'
    r = ROWS[2]
    side = (f'<aside class="dp ctx"><h3>{r[0]}</h3><div class="sub">{r[1]}</div>{kv([("保存済みの値", "5 GiB"), ("編集中の値", "20 GiB"), ("初期値", "5 GiB"), ("反映時期", r[5])])}'
            f'<div class="ctxn">{capbar()}<span class="sub">現在の空きは 310.21 GiB。20 GiB に上げても新規録画は抑止されません。</span></div></aside>')
    sett = head("設定") + f'<div class="sg">{cat_nav()}<div class="ms2"><div>{panel("録画・保存", out, "", "np")}{savebar()}</div>{side}</div></div>'
    return dash, stm, sett


def E2():
    inst = (f'<section class="md w4"><div class="mh">{ic("rec")}<h2>インスタント録画</h2></div><div class="sub">配信URLを指定して録画とコメント収集を開始します</div>'
            f'<div class="tool">{btn("インスタント録画…", "pri", icon="rec")}<span class="sub">URLの入力と確認はダイアログで行います</span></div></section>')
    sess = ""
    for s in SESS:
        sess += f'<div class="rr3"><div class="pe">{av(s[0])}<div><a href="#">{s[1]}</a><div class="sub">{s[2]} · {s[3]} · {s[5]} · {s[6]}</div></div></div>{sess_badges(s)}{btn("停止", "dng-o", True)}</div>'
    m2 = f'<section class="md w8"><div class="mh">{ic("live")}<h2>稼働中</h2><span class="sub">配信 3 · 録画 3 · コメント 3</span></div>{sess}</section>'
    m3 = f'<section class="md w4"><div class="mh">{ic("disk")}<h2>保存・容量</h2>{ibtn("check", "ストレージ照合")}</div>{capbar()}{breakdown()}</section>'
    q = "".join(f'<div class="rr"><div class="mn0"><a class="ell" href="#">{h[0]}</a><div class="sub">{h[3]}</div></div>{subs(h)}</div>' for h in HIST[:3])
    m4 = f'<section class="md w4"><div class="mh">{ic("cc")}<h2>後処理（字幕）</h2><span class="sub">処理中 1 · 失敗 1</span></div>{q}<a class="sub" href="#">失敗した1件を再試行 →</a></section>'
    m5 = f'<section class="md w4 wn"><div class="mh">{ic("alert")}<h2>注意</h2>{badge("err", "1件")}</div><div>あかりスタジオ：監視で3回続けて接続がタイムアウトしました</div>{btn("配信者を確認", "", True)}</section>'
    m6 = f'<section class="md w4"><div class="mh">{ic("pulse")}<h2>システム・外部</h2></div>{kv(SYS[:2])}</section>'
    dash = shell("dash", head("ダッシュボード", SEC) + kpi_cards().replace('class="kpis"', 'class="kpis mini"') + f'<div class="mods">{inst}{m2}{m3}{m4}{m5}{m6}</div>')
    live = "".join(f'<div class="rr3"><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]}</div></div></div>{stm_badge(s[6])}<div class="tgs">{tg(s[4], "監視")}{tg(s[5], "自動録画", not s[4])}</div>{ibtn("more", s[1] + "の操作")}</div>' for s in STREAMERS[:3])
    other = "".join(f'<div class="rr3"><div class="pe">{av(s[0])}<div class="mn0"><a class="ell" href="#">{s[1]}</a><div class="sub ell">{s[3]} · @{s[2]}</div></div></div>{stm_badge(s[6])}<div class="tgs">{tg(s[4], "監視")}{tg(s[5], "自動録画", not s[4])}</div>{ibtn("more", s[1] + "の操作")}</div>' for s in STREAMERS[3:6])
    stm = (head("配信者一覧", order_seg() + btn("配信者を追加", "pri", icon="plus")) + stm_tools()
           + f'<div class="mods"><section class="md w6"><div class="mh">{ic("live")}<h2>配信中</h2><span class="sub">3名</span></div>{live}</section>'
           + f'<section class="md w6"><div class="mh">{ic("users")}<h2>待機・注意</h2><span class="sub">3名</span></div>{other}</section></div>')
    mods = ""
    for title, ic_, rows in [("録画", "rec", ROWS[:2]), ("容量", "disk", ROWS[2:3]), ("保守", "sliders", ROWS[3:])]:
        out = "".join(f'<div class="srw e2"><div class="sl"><b>{r[0]}{"<i class=chgm></i>" if r[7] else ""}</b><div class="sub">{r[5]}</div></div><div class="sv">{field(r)}</div></div>' for r in rows)
        mods += f'<section class="md w6"><div class="mh">{ic(ic_)}<h2>{title}</h2></div>{out}</section>'
    sett = head("設定") + f'<div class="sg">{cat_nav()}<div class="sgc"><div class="mods">{mods}</div>{savebar()}</div></div>'
    return dash, stm, sett


BUILDERS = {"A1": A1, "A2": A2, "B1": B1, "B2": B2, "C1": C1, "C2": C2, "D1": D1, "D2": D2, "E1": E1, "E2": E2}


# ------------------------------------------------------------------ ページ
def icon_samples():
    states = [("monitoring", "待機・監視"), ("recording", "録画中"), ("processing", "処理中"), ("transition", "移行中"), ("stopped", "停止済み"), ("error", "異常・状態不明")]
    cells = ""
    for key, label in states:
        sizes = "".join(f'<img src="icons/favicon-{key}.svg" width="{n}" height="{n}" alt="">' for n in (16, 20, 24, 32))
        cells += f'<div class="ics"><div class="sub">{label}</div><div class="isz lt">{sizes}</div><div class="isz dk">{sizes}</div></div>'
    return (f'<section id="icons" class="sec-p"><h2>共通アイコン見本（UI§17.2・全タイプ共通）</h2>'
            f'<div class="icr"><div class="ics"><div class="sub">タイトル横（青）</div><img src="icons/brand-default.svg" width="32" height="32" alt="待機のロゴ"></div>'
            f'<div class="ics"><div class="sub">タイトル横（赤・パルス）</div><img src="icons/brand-recording-pulse.svg" width="32" height="32" alt="録画中のロゴ"></div>{cells}</div>'
            '<p class="sub">円形のトレイ／faviconは6状態。異常は16pxでも赤い×が判読できること。採用後に正式なPNG／ICO一式を生成します。</p></section>')


def sample_block(t, sid, name, intent, pros, cons, cost):
    dash, stm, sett = BUILDERS[sid]()
    return (f'<section class="smp" id="{sid}" data-sid="{sid}"><header class="sh-h"><div><span class="tid">{sid}</span><h2>{escape(name)}</h2>'
            f'<span class="sub">タイプ{t}：{escape(TYPE_NAME[t])}</span></div><a href="#top" class="sub">一覧へ戻る</a></header>'
            f'<dl class="meta"><div><dt>設計意図</dt><dd>{intent}</dd></div><div><dt>利点</dt><dd>{pros}</dd></div><div><dt>欠点</dt><dd>{cons}</dd></div><div><dt>相対的な実装負担</dt><dd>{cost}</dd></div></dl>'
            f'<div class="frame v-{sid}"><div class="w1440"><div class="cap-t">ダッシュボード（共通シェル付き・1440px）</div>{dash}</div></div>'
            f'<div class="frame v-{sid}"><div class="w1440 part"><div class="cap-t">配信者一覧（部分見本・シェル省略）</div><div class="pw">{stm}</div></div></div>'
            f'<div class="frame v-{sid}"><div class="w1440 part"><div class="cap-t">設定（部分見本・シェル省略）</div><div class="pw">{sett}</div></div></div>'
            f'<div class="frame v-{sid}"><div class="w1440 part"><div class="cap-t">共通部品見本</div><div class="pw">{parts()}</div></div></div></section>')


def page():
    overview = "".join(
        f'<tr><td><a href="#{sid}"><b>{sid}</b></a></td><td>{escape(name)}</td><td>タイプ{t}</td><td>{intent}</td><td>{cost}</td></tr>' for t, sid, name, intent, _, _, cost in SAMPLES)
    types = "".join(
        f'<section class="sec-p" id="type-{t}"><h2>タイプ{t}　{escape(TYPE_NAME[t])}</h2><p class="sub">2見本を縮小して並べます。各見本の実寸は個別セクションで確認できます。</p>'
        f'<div class="pair" data-pair="{t}1 {t}2"></div></section>' for t in "ABCDE")
    samples = "".join(sample_block(*s) for s in SAMPLES)
    baseline = ('<section class="sec-p" id="baseline"><h2>BASELINE：現行UI（C2 採用中・選択候補に数えない）</h2>'
                '<p class="sub">同じ架空データを専用ルートのDBに入れ、現行のJinja2テンプレートを実サーバー（ループバック・外部通信なし）で描いて撮影したもの。'
                '制約：録画処理を起動していないため、未終了の3セッションは「中断・未確定」と表示され、稼働中セッション表は0件、上部カードの録画中は0になります。'
                '候補側は同じ3件を「録画中」として描いています。</p>'
                + "".join(f'<figure class="bl"><figcaption>{c}</figcaption><img src="baseline/{n}-1440.png" alt="現行UIの{c}（1440px）"></figure>'
                          for n, c in [("dashboard", "ダッシュボード"), ("streamers", "配信者一覧"), ("settings", "設定")]) + "</section>")
    nav_types = "".join(f'<a href="#type-{t}">タイプ{t}</a>' for t in "ABCDE")
    nav_s = "".join(f'<a href="#{sid}">{sid}</a>' for _, sid, *_ in SAMPLES)
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>LiveRecorder REDESIGN 第1段階</title><link rel="stylesheet" href="stage1.css"></head>
<body id="top">{SPRITE}
<header class="ch"><div><h1>LiveRecorder REDESIGN 第1段階：タイプの選択</h1>
<p class="sub">提示版 {VERSION} · 架空データ（基準時刻 2026/12/02 {OBSERVED}）· 代表幅 1440px · 単一ライト · 外部通信なし</p></div>
<button type="button" class="btn" id="pulse-toggle" aria-pressed="false">パルスを一時停止</button></header>
<nav class="cn2" aria-label="比較ページの目次"><a href="#overview">一覧</a>{nav_types}<a href="#baseline">BASELINE</a><a href="#icons">アイコン</a><span class="sep">|</span>{nav_s}</nav>
<main>
<section class="sec-p" id="overview"><h2>10見本の一覧</h2>
<p>選ぶのは<b>タイプ（A〜E）</b>です。個別見本の採用ではありません。選んだタイプで、第2段階として新しい5案（ダッシュボード・配信者一覧・設定・録画履歴・字幕の5画面）を作ります。</p>
<div class="tw"><table class="tbl ov"><thead><tr><th>ID</th><th>案名</th><th>タイプ</th><th>設計意図</th><th>実装負担</th></tr></thead><tbody>{overview}</tbody></table></div>
<p class="sub">全見本で共通：7画面と固定URL・ナビ順、単一ライト、意味色（配信中=緑・録画中=赤・コメント収集中=青）と稼働中のパルス、設定の縦型カテゴリと共通保存バー、現行の情報と操作。架空の機能・指標は追加していません。WCAG 2.2は参考扱い（2026-12-02の利用者決定）。</p>
</section>
{types}{baseline}{icon_samples()}{samples}
</main><script src="compare.js"></script></body></html>"""


if __name__ == "__main__":
    OUT.write_text(page(), encoding="utf-8")
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KiB)")
