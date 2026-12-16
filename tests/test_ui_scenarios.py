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
    for path in TEMPLATES.glob("*.html"):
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
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        with engine.begin() as conn:
            conn.execute(segments.update().where(segments.c.session_id == ui_fixture.STRESS_SESSION)
                         .values(srt_state="held", speech_export_state="failed"))
        for path in ("/partials/recordings", "/partials/dashboard/history"):
            page = client.get(path).text
            assert page.count('<th scope="col"') == 6 and "col-why" not in page
            if path == "/partials/recordings":
                assert 'colspan="6"' in page
            row = page.split(f'data-session="{ui_fixture.STRESS_SESSION}"', 1)[1].split("</tr>", 1)[0]
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
            assert len(cells) == 6
            assert re.fullmatch(r'<span class="num">[\d,]+</span>', cells[4].strip())
            assert "一部のみ" not in "".join(cells[:5])
            assert cells[5].count(">一部のみ<") == 1
            assert ">SRT出力保留<" in cells[5] and ">SRT出力失敗<" in cells[5]
    finally:
        engine.dispose()


def test_recordings_list_matrix_need_views_and_search(tmp_path):
    """録画一覧：3区間の録画は最も悪い状態と完了数で示し、問題あり・処理中・検索・空状態を分ける。"""
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        multi = ui_fixture.MULTI_SESSION
        page = client.get("/recordings").text
        assert f'data-session="{multi}"' in page and "3区間" in page
        assert "音声：失敗 1/3" in page  # 完了・失敗・処理中の3区間は失敗が優先
        assert "ASS：保留 1/3" in page  # 保留は処理中より優先（利用者の対応が要る）
        counts = re.search(r'need=attention"[^>]*>問題あり<span class="n">(\d+)</span>', page)
        assert counts and int(counts.group(1)) >= 1
        attention = client.get("/recordings?need=attention").text
        active = client.get("/recordings?need=active").text
        assert f'data-session="{multi}"' in attention and f'data-session="{multi}"' in active
        assert int(counts.group(1)) == attention.count('data-session="')
        # コメント収集が一部のみの録画は「問題あり」に含み、「処理中」には含めない。
        assert f'data-session="{ui_fixture.STRESS_SESSION}"' in attention
        assert f'data-session="{ui_fixture.STRESS_SESSION}"' not in active
        assert "コメント：一部のみ" in page
        # 3区間の録画は収集完了・コメント0件：全区間「対象なし」で、コメントSRT（valid）の出力状態は見ない。
        multi_row = page[page.index(f'data-session="{multi}"'):]
        assert "コメント：対象なし" in multi_row[:multi_row.index("</tr>")]
        assert 'aria-current="page">問題あり' in attention
        home = client.get("/").text
        assert '>要対応</h2>' in home and 'href="/recordings?need=attention"' in home
        searched = client.get("/recordings?q=mizuki").text
        assert f'data-session="{multi}"' in searched and f'data-session="{ui_fixture.STRESS_SESSION}"' not in searched
        assert f'data-session="{multi}"' in client.get("/recordings?q=3区間").text
        assert "条件に合う録画はありません" in client.get("/recordings?q=zzz").text
        assert client.get("/recordings?need=bogus").status_code == 422
        partial = client.get("/partials/recordings?need=active").text
        assert f'data-session="{multi}"' in partial and "<html" not in partial
        detail = client.get(f"/recordings/{multi}").text
        assert "<title>mizuki_lab | 録画 | LiveRecorder</title>" in detail
        assert detail.count('class="matrix-seg"') == 3 and "CUDAのメモリが不足しました（架空）" in detail
        assert 'aria-current="page">概要' in detail and multi in detail
        # アーカイブ削除は見出しの操作に直接置き、「…」メニューとセッションIDのコピーは置かない（2026-12-06 利用者判断）。
        status = detail[detail.index('class="rec-actions"'):detail.index('aria-label="録画の記録"')]
        assert 'class="btn btn-sm btn-danger" data-open="archive-del-dialog"' in status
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
        assert "コメントの内訳" in page
        text = " ".join(re.sub(r"<[^>]+>", " ", page).split())
        # 右の列の「コメントの内訳」は受信から保存までの流れで示す（2026-12-15 AB 共通）
        assert "受信 640 → 重複除外 28 → 破棄 12 → 保存 600" in text and "収集エラーあり" in page
        assert "最終受信" in page
        assert "録画ファイルの再生時間が取得時間より5分00秒短い" in page
        assert "録画の途中に時間の飛び 1か所（計300秒）" in page
        assert "橙の線は録画の途中で時間が飛んだ位置です。" in page
        assert "壁時計" not in page and "途中欠落" not in page
        assert "文字起こし 2分31秒" in page and "large-v3 / GPU" in page
        assert "話者推定 2分52秒" in page  # 拡張ASS
        assert "最終LIVE確認 2026/12/02 12:21:08" in page and "猶予後に確定した時刻" in page
        assert "ファイル名はタイトルが分かる前に決まったため「無題」のままです" in page
        # 「コメントの内訳」は右の列（本文の部分更新）、見出し側の部分更新は数値の帯のコメント件数
        body = client.get(f"/partials/recordings/{ui_fixture.STRESS_SESSION}").text
        status = client.get(f"/partials/recordings/{ui_fixture.STRESS_SESSION}?part=status").text
        assert "コメントの内訳" in body and "コメントの内訳" not in status
        assert '<span class="k">コメント</span>' in status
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
        page = client.get(url).text
        assert "録画ファイルの再生時間が取得時間より23秒短い" in page
        assert "録画の途中に時間の飛び 2か所（計15.25秒）" in page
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
        text = " ".join(re.sub(r"<[^>]+>", " ", detail).split())
        if kind == "speech":
            # 「区間と成果物」のセルは状態 → 処理 → ファイルの順（2026-12-15 AB 共通）
            assert "音声SRT 処理中 経過 — 未出力 中止" in text
        else:
            assert "出力 処理中" not in text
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
        assert "取得の健全性" in system and "1 件 連続失敗" in system
        # サービス1行・処理の列：行はサービスの数だけ、列は監視・録画・コメント・署名と送信枠
        table = system[system.index('class="t health-table"'):]
        table = table[:table.index("</table>")]
        assert table.count("<tr>") == 3  # 見出し＋2サービス
        assert all(f'<th scope="col">{label}</th>' in table for label in ("監視", "録画", "コメント", "署名"))
        # 連続失敗は表の上の帯に理由とログへの導線、表のセルは回数だけ。Streamlink の更新手順は画面に置かない
        alert = system[system.index("health-alert"):system.index('class="t health-table"')]
        assert "TikTok · 録画が連続 4 回失敗" in alert and "No playable streams found（架空 3）" in alert
        assert 'href="/system/logs?level=WARNING"' in alert and "連続 4 回" in table
        assert "streamlink-howto" not in system and "更新手順" not in system
        assert table.index("TikTok") < table.index("ツイキャス")  # 異常のあるサービスが先頭
        # 連続失敗に達しない最終失敗の理由は折りたたみの一覧に出す
        folded = system[system.index("処理ごとの最終失敗"):]
        assert "TikTok · 署名" in folded[:folded.index("</details>")] and "signing_rate_limited" in folded[:folded.index("</details>")]
        assert client.get("/api/v1/health").json()["streamlink_warning_services"] == ["tiktok"]
        attention = client.get("/partials/dashboard/attention").text
        assert "TikTokの録画が 4 回続けて失敗しています" in attention and 'href="/system#acq-health-title"' in attention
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


def _service_fresh(tmp_path: Path, name: str):
    """同じテスト内で別の空ルートを作る（診断のキャッシュを分けるため）。"""
    (tmp_path / name).mkdir()
    return _service(tmp_path / name, "empty")


def test_author_modes_separate_same_display_name_and_keep_filters(tmp_path):
    service, engine = _service(tmp_path, "stress")
    try:
        client = TestClient(service.app, base_url=HOST)
        sid = ui_fixture.STRESS_SESSION
        loose = client.get(f"/partials/recordings/{sid}/timeline?seg=all&author=%E5%90%8C%E3%81%98%E8%A1%A8%E7%A4%BA%E5%90%8D&page_size=200")
        exact = client.get(f"/partials/recordings/{sid}/timeline?seg=all&author=%40SAME_NAME_1&author_mode=id_exact&page_size=200")
        partial_id = client.get(f"/partials/recordings/{sid}/timeline?seg=all&author=same_name&author_mode=id&page_size=200")
        by_name = client.get(f"/partials/recordings/{sid}/timeline?seg=all&author=viewer1&author_mode=name&page_size=200")
        assert "全 300 件" in loose.text  # 同じ表示名は2人（same_name_1 / same_name_3）で300件
        assert "全 150 件" in exact.text  # IDの完全一致（@・大文字小文字は無視）で1人だけ
        assert "全 300 件" in partial_id.text
        assert "全 0 件" in by_name.text and "条件に一致するコメントはありません" in by_name.text  # 表示名だけではIDに当たらない
        paged = client.get(f"/recordings/{sid}/timeline?seg=all&author=same_name_1&author_mode=id_exact&page_size=50").text
        assert paged.count("author_mode=id_exact") >= 2  # 自動更新の取得先とページ送りに条件が残る
        assert '<option value="id_exact" selected>' in paged
        assert client.get(f"/recordings/{sid}/timeline?seg=all&author_mode=bogus").status_code == 422
        search = client.get("/partials/search?author=same_name_3&author_mode=id_exact&kind=comment&page_size=200")
        assert "全 150 件" in search.text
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
