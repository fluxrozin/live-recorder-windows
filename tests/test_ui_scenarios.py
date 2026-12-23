"""UI検証のシナリオ化（統合案 U11）と、診断表示・検索（U05〜U08）の描画確認（行コピーは廃止）。

scripts/ui_fixture.py と同じ架空データ（empty / stress / error）で全画面を描画し、
テンプレートにインラインのスクリプト・スタイル・イベント属性が無いことも検査する。
"""

from __future__ import annotations

import importlib.util
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows import health
from live_recorder_windows.database import open_database, segments
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service

REPO = Path(__file__).resolve().parents[1]
TEMPLATES = REPO / "src" / "live_recorder_windows" / "webui" / "templates"
_SPEC = importlib.util.spec_from_file_location("ui_fixture", REPO / "scripts" / "ui_fixture.py")
ui_fixture = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(ui_fixture)

HOST = "http://127.0.0.1:18097"


def _service(tmp_path: Path, scenario: str):
    root = tmp_path.resolve() / f"ui-{scenario}"
    prepare_dedicated(REPO, root, 18097)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    if scenario == "error":
        ui_fixture.unavailable_recording_root(target.config, root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    ui_fixture.seed(engine, rec if scenario != "error" else root / "fixture-media", scenario)
    service = Service(target, settings, engine, scenario != "error", rec, data_dir=data, state_dir=state, allow_external=False)
    return service, engine


def test_error_scenario_shows_unavailable_recording_root_banner(tmp_path):
    """保存先が使えない状態（error）では、ホームに閉じられない帯を出す。使える状態では出さない。"""
    for scenario, expected in (("error", True), ("stress", False)):
        service, engine = _service(tmp_path, scenario)
        try:
            client = TestClient(service.app, base_url=HOST)
            assert ("録画の保存先が使えません" in client.get("/").text) is expected, scenario
        finally:
            engine.dispose()


@pytest.mark.parametrize("scenario", ui_fixture.SCENARIOS)
def test_every_page_renders_in_each_scenario(tmp_path, scenario):
    service, engine = _service(tmp_path, scenario)
    try:
        client = TestClient(service.app, base_url=HOST)
        for path in ui_fixture.scenario_pages(scenario):
            response = client.get(path)
            assert response.status_code == 200, (scenario, path, response.text[:300])
            assert "default-src 'self'" in response.headers["content-security-policy"]
            assert "Traceback" not in response.text and "UndefinedError" not in response.text
    finally:
        engine.dispose()


def test_templates_have_no_inline_script_style_or_handlers():
    """CSP（インライン禁止）を守るための回帰。テンプレートに直書きのスクリプト・スタイル・イベント属性を置かない。"""
    offenders = []
    paths = sorted(TEMPLATES.rglob("*.html"))
    assert len(paths) >= 20  # 表示層（app/ 以下）を実際に検査している
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for pattern, label in (
            (r"<script(?![^>]*\bsrc=)[^>]*>", "inline script"),
            (r"\sstyle\s*=", "style attribute"),
            (r"<style\b", "style element"),
            (r"\son[a-z]+\s*=", "event handler attribute"),
        ):
            if re.search(pattern, text, re.IGNORECASE):
                offenders.append(f"{path.name}: {label}")
    assert offenders == []


def test_history_six_columns_and_single_comment_status(tmp_path):
    """録画の一覧（録画一覧・ホームの最近の録画）は6列。コメントは件数だけの列、状態は工程の印の列に1回だけ出す。"""
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.session_id == ui_fixture.STRESS_SESSION)
                         .values(srt_state="held", speech_export_state="failed"))
        for path in ("/partials/recordings", "/partials/dashboard/recent"):
            page = client.get(path).text
            head = re.search(r'<div class="colh g-rec" aria-hidden="true">(.*?)</div>', page, re.S)
            assert head and re.findall(r"<span[^>]*>(.*?)</span>", head.group(1)) == [
                "タイトル・配信者", "開始", "長さ", "サイズ", "コメント", "工程"]
            row = _list_row(page, ui_fixture.STRESS_SESSION)
            cells = re.findall(r'<span class="num( r)?(?: dur)?">(.*?)</span>', row)  # 長さは品質の印・帯を添えた dur
            assert len(cells) == 4 and re.fullmatch(r"[\d,]+", cells[3][1])  # 開始・長さ・サイズ・コメント件数
            flow = re.search(r'<span class="fs" role="img" aria-label="([^"]+)">', row).group(1)
            assert flow.count("一部のみ") == 1 and "コメント：一部のみ" in flow
            assert "一部のみ" not in row.split('<span class="fs"', 1)[0]
            assert "SRT：" in flow and ("保留" in flow.split("SRT：", 1)[1] or "失敗" in flow.split("SRT：", 1)[1])
    finally:
        engine.dispose()


def test_recordings_list_matrix_need_views_and_search(tmp_path):
    """録画一覧：3区間の録画は最も悪い状態と完了数で示し、問題あり・処理中・検索・空状態を分ける。"""
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        multi = ui_fixture.MULTI_SESSION
        mark = f'id="recording-{multi}"'
        stress_mark = f'id="recording-{ui_fixture.STRESS_SESSION}"'
        page = client.get("/recordings").text
        multi_row = _list_row(page, multi)
        assert "文字起こし：失敗 1/3" in multi_row  # 完了・失敗・処理中の3区間は失敗が優先
        assert "ASS：保留 1/3" in multi_row  # 保留は処理中より優先（利用者の対応が要る）
        assert "音声：失敗 1/3（区間1 収録済み・区間2 失敗・区間3 処理中）" in multi_row  # 区間ごとの内訳は印の title
        counts = re.search(r'data-count-key="attention">問題あり<em class="num">(\d+)</em>', page)
        assert counts and int(counts.group(1)) >= 1
        attention = client.get("/recordings?need=attention").text
        active = client.get("/recordings?need=active").text
        assert mark in attention and mark in active
        assert int(counts.group(1)) == attention.count('id="recording-')
        # コメント収集が一部のみの録画は「問題あり」に含み、「処理中」には含めない。
        assert stress_mark in attention and stress_mark not in active
        assert "コメント：一部のみ" in page
        # 3区間の録画は収集完了・コメント0件：全区間「対象なし」で、コメントSRT（valid）の出力状態は見ない。
        assert "コメント：対象なし" in multi_row
        assert 'data-count-key="attention" aria-current="page">問題あり' in attention
        home = client.get("/").text
        assert '<h2 id="attention-title">要対応' in home and 'href="/recordings?need=attention"' in home
        searched = client.get("/recordings?q=mizuki").text
        assert mark in searched and stress_mark not in searched
        assert mark in client.get("/recordings?q=3区間").text
        assert "条件に合う録画はありません" in client.get("/recordings?q=zzz").text
        assert client.get("/recordings?need=bogus").status_code == 422
        partial = client.get("/partials/recordings?need=active").text
        assert mark in partial and "<html" not in partial
        detail = client.get(f"/recordings/{multi}").text
        assert "<title>3区間に分かれた架空配信 | 録画 | LiveRecorder</title>" in detail
        text = " ".join(re.sub(r"<[^>]+>", " ", detail).split())
        assert "区間1 00:30:00" in text and "区間2 00:30:00" in text and "区間3 00:30:00" in text and "区間4" not in text
        assert "CUDAのメモリが不足しました（架空）" in detail
        assert 'aria-current="page">概要' in detail and multi in detail
        # アーカイブ削除は見出しの操作に直接置き、「…」メニューとセッションIDのコピーは置かない（2026-12-06 利用者判断）。
        # 字幕の処理中は押せず、理由を添える。
        delete = re.search(r'<button[^>]*data-open-dialog="archive-del-dialog"[^>]*>アーカイブを削除…</button>', detail)
        assert delete and " disabled" in delete.group(0) and 'title="字幕生成または確定処理が進行中のため削除できません"' in delete.group(0)
        assert 'data-view-id="recording-menu"' not in detail and "セッションIDをコピー" not in detail
    finally:
        engine.dispose()


def test_recordings_empty_state_distinguishes_first_run(tmp_path):
    service, engine = _service(tmp_path, "empty")
    try:
        client = TestClient(service.app, base_url=HOST)
        assert "まだ録画はありません" in client.get("/recordings").text
        assert "条件に合う録画はありません" in client.get("/recordings?q=x").text
    finally:
        engine.dispose()


def test_stress_detail_shows_comment_breakdown_wall_gap_and_processing_times(tmp_path):
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        page = client.get(f"/recordings/{ui_fixture.STRESS_SESSION}").text
        text = " ".join(re.sub(r"<[^>]+>", " ", page).split())
        # 右の列のコメントの札に、受信から保存までの流れ・収集エラーの有無・最終受信を出す
        assert '<h2 id="cmt-title">コメント' in page
        assert "受信 → 重複を除外 → 保存 640 → 28 → 破棄 12 → 600" in text and "収集エラーあり" in page
        assert "最終受信 12/02 12:22:03" in text
        assert "取得時間より 5分00秒 短い" in text
        assert "録画の途中に時間の飛び 1か所（計5分00秒）" in text
        assert "橙の線は録画の途中で時間が飛んだ位置です。" in page and 'class="shiftm"' in page
        assert "壁時計" not in page and "途中欠落" not in page
        assert "812 cue・large-v3・GPU・2分31秒" in text
        assert "話者推定 2分52秒" in page  # 拡張ASS
        assert "最終LIVE確認 2026/12/02 12:21:08・終了は猶予後に確定した時刻" in page
        assert "タイトルが分かる前に決まったため「無題」のままです" in page
        # コメントの札は本文の部分更新、見出し側の部分更新（工程の帯）には含めない
        body = client.get(f"/partials/recordings/{ui_fixture.STRESS_SESSION}").text
        head = client.get(f"/partials/recordings/{ui_fixture.STRESS_SESSION}/head").text
        assert "受信 → 重複を除外 → 保存" in body and "受信 → 重複を除外 → 保存" not in head
        assert "<html" not in body and "<html" not in head
    finally:
        engine.dispose()


def test_recording_time_jumps_are_independent_of_acquisition_time_and_sync(tmp_path):
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        sid = ui_fixture.STRESS_SESSION
        part = segments.update().where(segments.c.session_id == sid)
        with engine.begin() as conn:
            conn.execute(part.values(
                duration_ms=3_000_000 - 23_000, timeline_shift_enabled=False,
                timeline_shifts_json='[{"media_ms":10000,"wall_gap_ms":7500,"kind":"pts_compressed"},'
                                     '{"media_ms":40000,"wall_gap_ms":7750,"kind":"pts_reset_wall"},'
                                     '{"media_ms":0,"wall_gap_ms":9000,"kind":"pts_compressed"}]',
            ))
        url = f"/partials/recordings/{sid}"
        text = " ".join(re.sub(r"<[^>]+>", " ", client.get(url).text).split())
        assert "取得時間より 23秒 短い" in text
        assert "録画の途中に時間の飛び 2か所（計15秒）" in text  # 位置0の飛びは数えない（7.5秒＋7.75秒）
        with engine.begin() as conn:
            conn.execute(part.values(duration_ms=3_000_000 - 9_999, timeline_shifts_json="invalid"))
        page = client.get(url).text
        assert "時間の飛び" not in page and "取得時間より" not in page
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind", ["speech", "ass"])
def test_running_subtitle_shows_elapsed_time(tmp_path, kind):
    service, engine = _service(tmp_path, "stress")
    try:
        started = datetime.now(UTC).isoformat()
        vals = {f"{kind}_state": "running", f"{kind}_updated_at": started}
        if kind == "ass":
            vals["ass_attempt_kind"] = "extended"
        with engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.session_id == ui_fixture.STRESS_SESSION).values(vals))
        client = TestClient(service.app, base_url=HOST)
        detail_url = f"/recordings/{ui_fixture.STRESS_SESSION}"
        detail = client.get(detail_url).text
        elapsed = f'data-elapsed-from="{started}"'
        assert elapsed in detail and elapsed in client.get(detail_url + "/timeline").text
        table = detail[detail.index('<th scope="row">文字起こし'):detail.index('<th scope="row">SRT')]
        text = " ".join(re.sub(r"<[^>]+>", " ", table).split())
        if kind == "speech":
            # 「区間と成果物」の文字起こしのセルは状態 → 経過 → 中止の順
            assert re.search(r"文字起こし 処理中 .*経過 — 中止 ASS", text), text
        else:
            assert re.search(r"ASS .*経過 — 中止", text), text
    finally:
        engine.dispose()


def test_recent_time_label_drops_date_only_for_today():
    from zoneinfo import ZoneInfo

    from live_recorder_windows.web import Web

    class _Zone:
        def zone(self):
            return ZoneInfo("Asia/Tokyo")

    now = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)  # 東京 10:00
    assert Web.dt_recent(_Zone(), "2026-12-06T00:05:00+00:00", now=now) == "09:05"
    assert Web.dt_recent(_Zone(), "2026-12-05T14:59:00+00:00", now=now) == "12/05 23:59"
    assert Web.dt_recent(_Zone(), None, now=now) == "—"


def test_acquisition_health_is_shown_on_system_and_dashboard(tmp_path):
    service, engine = _service(tmp_path, "stress")
    try:
        health.record(engine, "tiktok", "signing", False, "signing_rate_limited")
        client = TestClient(service.app, base_url=HOST)
        system = client.get("/system").text
        assert '<h2 id="acq-title">取得の健全性' in system and ">1件 連続失敗<" in system
        # サービス1行・処理の列：行はサービスの数だけ、列は監視・録画・コメント・署名と送信枠
        table = system[system.index("<caption class=\"sr-only\">サービスごとの処理"):]
        table = table[:table.index("</table>")]
        assert table.count("<tr>") == 3  # 見出し＋2サービス
        assert all(f'<th scope="col">{label}</th>' in table for label in ("監視", "録画", "コメント", "署名", "監視の送信枠"))
        # 連続失敗は表の上の帯に理由とログへの導線、表のセルは回数だけ。Streamlink の更新手順は画面に置かない
        alert = system[system.index('<h2 id="acq-title">'):system.index("<caption class=\"sr-only\">サービスごとの処理")]
        assert "TikTok・録画が連続 4 回失敗" in alert and "No playable streams found（架空 3）" in alert
        assert 'href="/system/logs?level=WARNING"' in alert and "連続 4 回" in table
        assert "streamlink-howto" not in system and "更新手順" not in system
        assert table.index("TikTok") < table.index("ツイキャス")  # 異常のあるサービスが先頭
        # 連続失敗に達しない最終失敗の理由は「処理ごとの最終失敗」に出す
        folded = system[system.index('<h2 id="lastfail-title">'):]
        folded = folded[:folded.index("</section>")]
        assert "TikTok" in folded and "署名" in folded and "signing_rate_limited" in folded
        assert client.get("/api/v1/health").json()["streamlink_warning_services"] == ["tiktok"]
        attention = client.get("/partials/dashboard/attention").text
        assert "TikTokの録画が 4 回続けて失敗しています" in attention and 'href="/system#acq-title"' in attention
        assert 'id="acq-title"' in system  # 要対応のリンク先の見出しがある
    finally:
        engine.dispose()

    service, engine = _service(tmp_path, "empty")
    try:
        client = TestClient(service.app, base_url=HOST)
        assert "回続けて失敗" not in client.get("/partials/dashboard/attention").text
        assert "取得の健全性" in client.get("/system").text
    finally:
        engine.dispose()


def test_dashboard_recent_alert_row_links_to_filtered_logs(tmp_path):
    service, engine = _service(tmp_path, "empty")
    try:
        client = TestClient(service.app, base_url=HOST)
        service.web._recent_alerts = lambda _now: {"warnings": 3, "errors": 1, "since_local": "2026/12/04 12:00"}
        # 要対応にエラーの件数とログ（同じ条件）への導線。エラーが0件なら出さない。
        attention = client.get("/partials/dashboard/attention").text
        since = "2026%2F12%2F04+12%3A00"
        assert "直近24時間にエラーが 1 件あります" in attention and "警告 3 件" in attention
        assert f'href="/system/logs?level=ERROR&amp;date_from={since}">ログ</a>' in attention
        since = "2026/12/04%2012%3A00"
        logs = client.get(f"/system/logs?level=ERROR&date_from={since}")  # リンク先の条件が通り、入力欄へ戻る
        assert logs.status_code == 200 and "2026/12/04 12:00" in logs.text
    finally:
        engine.dispose()

    service, engine = _service_fresh(tmp_path, "zero")
    try:
        client = TestClient(service.app, base_url=HOST)
        service.web._recent_alerts = lambda _now: {"warnings": 0, "errors": 0, "since_local": "2026/12/04 12:00"}
        attention = client.get("/partials/dashboard/attention").text
        assert "直近24時間にエラー" not in attention and "level=ERROR" not in attention
    finally:
        engine.dispose()

    service, engine = _service_fresh(tmp_path, "unknown")
    try:
        client = TestClient(service.app, base_url=HOST)
        service.web._recent_alerts = lambda _now: {"warnings": None, "errors": None, "since_local": ""}
        assert "直近24時間にエラー" not in client.get("/partials/dashboard/attention").text
    finally:
        engine.dispose()


def test_dock_attention_count_matches_home(tmp_path):
    """左下の要対応はホームと同じ件数。直近24時間のエラーも数え、変化はすぐ反映する。"""
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        web = service.web

        def dock(path):
            return int(re.search(r'<span class="dk-l">要対応</span><b class="num">(\d+)</b>', client.get(path).text).group(1))

        def home():
            return int(re.search(r'<h2 id="attention-title">要対応<span class="n num">(\d+)</span>',
                                 client.get("/partials/dashboard/attention").text).group(1))

        def alerts(errors):
            web._recent_alerts = lambda _now: {"warnings": 0, "errors": errors, "since_local": "2026/12/04 12:00"}
            web._dashboard_diagnostics_expires = 0.0

        alerts(0)
        base = dock("/partials/shell/dock")  # ホームを開く前でもドック自身が集計を更新する
        assert base == home()
        alerts(2)
        assert dock("/partials/shell/dock") == base + 1 == home()
        assert {dock(path) for path in ("/", "/streamers", "/recordings", "/system", "/settings")} == {base + 1}
        # 件数を使い回さず、直後の失敗も両方に出る
        for _ in range(20):
            health.record(engine, "tiktok", "comment", False, "架空")
        assert dock("/partials/shell/dock") == home() == base + 2
    finally:
        engine.dispose()


def _service_fresh(tmp_path: Path, name: str):
    """同じテスト内で別の空ルートを作る（診断のキャッシュを分けるため）。"""
    (tmp_path / name).mkdir()
    return _service(tmp_path / name, "empty")


def test_author_modes_separate_same_display_name_and_keep_filters(tmp_path):
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        sid = ui_fixture.STRESS_SESSION
        base = f"/partials/timeline/{sid}?seg=all&page_size=200&part=rows"
        loose = client.get(f"{base}&author=%E5%90%8C%E3%81%98%E8%A1%A8%E7%A4%BA%E5%90%8D")
        exact = client.get(f"{base}&author=%40SAME_NAME_1&author_mode=id_exact")
        partial_id = client.get(f"{base}&author=same_name&author_mode=id")
        by_name = client.get(f"{base}&author=viewer1&author_mode=name")
        assert '<span class="pg-r">300件・1 / 2ページ</span>' in loose.text  # 同じ表示名は2人（same_name_1 / same_name_3）で300件
        assert re.search(r'<span class="pg-r">150件(・1 / 1ページ)?</span>', exact.text)  # IDの完全一致（@・大文字小文字は無視）で1人だけ
        assert '<span class="pg-r">300件・1 / 2ページ</span>' in partial_id.text
        assert "@viewer1<" not in by_name.text and 'data-key="c' not in by_name.text  # 表示名だけではIDに当たらない
        paged = client.get(f"/recordings/{sid}/timeline?seg=all&author=same_name_1&author_mode=id_exact&page_size=50").text
        assert paged.count("author_mode=id_exact") >= 2  # 自動更新の取得先とページ送りに条件が残る
        assert '<option value="id_exact" selected>' in paged
        assert client.get(f"/recordings/{sid}/timeline?seg=all&author_mode=bogus").status_code == 422
        search = client.get("/partials/search?author=same_name_3&author_mode=id_exact&kind=comment&page_size=200")
        assert '<p class="note num">150件・1本の録画</p>' in search.text
    finally:
        engine.dispose()


def test_tables_have_no_row_copy(tmp_path):
    """行コピー（選択した行／表示中の行をコピー）は2026-12-06に廃止した。表は選択列なしで描画する。"""
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        pages = [
            client.get(f"/recordings/{ui_fixture.STRESS_SESSION}/timeline?seg=all&page_size=50").text,
            client.get(f"/recordings/{ui_fixture.DETAIL_SESSION}/timeline?seg={ui_fixture.DETAIL_SESSION}").text,
            client.get("/search?q=%E3%82%B3%E3%83%A1%E3%83%B3%E3%83%88").text,
        ]
        for page in pages:
            assert "data-key=" in page  # 行は描画されている
            for gone in ("data-copy-rows", "data-copy-line", "data-copy-pick", "data-copy-scope", "行をコピー", "col-pick"):
                assert gone not in page
    finally:
        engine.dispose()



def _list_row(page: str, sid: str) -> str:
    """録画の一覧（録画一覧は id、ホームの最近の録画は href）から1行を取り出す。"""
    marker = f'id="recording-{sid}"' if f'id="recording-{sid}"' in page else f'href="/recordings/{sid}"'
    return page.split(marker, 1)[1].split("</li>", 1)[0]


def test_watch_links_on_recording_head_and_streamer_panel(tmp_path):
    """録画詳細の見出しと配信者パネルから、対応サービスの視聴ページを新しいタブで開ける。未対応サービスでは出さない。"""
    from live_recorder_windows.database import broadcasts
    from live_recorder_windows.database import sessions as sessions_table

    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        sid = ui_fixture.STRESS_SESSION
        head = client.get(f"/partials/recordings/{sid}/head").text
        assert 'href="https://www.tiktok.com/@sora_hinata/live" target="_blank" rel="noopener noreferrer"' in head
        assert "の配信ページをTikTokで開く（新しいタブ）" in head
        with engine.begin() as conn:
            cast = conn.execute(sessions_table.select().where(sessions_table.c.id == sid)).mappings().one()["broadcast_id"]
            conn.execute(broadcasts.update().where(broadcasts.c.id == cast).values(platform="fixture"))
        assert "配信ページ" not in client.get(f"/partials/recordings/{sid}/head").text
        panel = client.get("/partials/streamers/1/panel").text
        assert 'target="_blank" rel="noopener noreferrer"' in panel and "の配信ページを" in panel
    finally:
        engine.dispose()