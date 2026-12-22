"""録画一覧の複数選択と一括処理（UI§9.1.2）。専用の試験用DB・媒体だけを使い、1件用のAPIを実ブラウザから直列に呼ぶ。"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from starlette.testclient import TestClient

from live_recorder_windows.database import segments, sessions
from test_extended_ass_stage2 import _make_service, _seed_segment
from test_external_video import COMMENT_TXT, NORMAL_SESSION, _import, _process, _session, _video
from test_review_b_fixes import _serve
from test_subtitle_cancel import _fake_media
from test_voice_profiles import SRT, _add_streamer


@pytest.fixture
def library(tmp_path, browser_port, monkeypatch):
    """通常録画1件、管理コピー1件、原本参照2件（1件は字幕を生成済み）。"""
    service, engine, recording = _make_service(tmp_path, browser_port)
    service.external.probe_fn = lambda _path: 340_000
    service.settings["subtitles"]["speech"]["speech_device"] = "cpu"
    _fake_media(monkeypatch)
    monkeypatch.setattr(service.models, "is_ready", lambda name: True)
    normal, _generation, _ = _seed_segment(engine, recording, srt_text=SRT)
    profile = service.voices.create(None, _add_streamer(engine))
    other = service.voices.create(None, _add_streamer(engine, account="other", name="配信者B"))
    hdd = tmp_path / "hdd"
    hdd.mkdir()
    managed_source = _video(hdd, "2026-12-18_管理.mp4", b"managed")
    first_source = _video(hdd, "2026-12-19_参照1.mp4", b"first")
    second_source = _video(hdd, "2026-12-20_参照2.mp4", b"second")
    managed = _import(service, managed_source, "managed", profile_id=profile, platform="twitcasting")["session_id"]
    first = _import(service, first_source, "reference", profile_id=profile, platform="tiktok")["session_id"]
    second = _import(service, second_source, "reference")["session_id"]
    for sid in (managed, first, second):
        _process(service, _session(engine, sid)[1].id)
    try:
        yield SimpleNamespace(
            service=service, engine=engine, profile=profile, other=other, managed=managed, first=first, second=second,
            normal_video=Path(normal), sources=(managed_source, first_source, second_source),
        )
    finally:
        service.voices.stop()
        engine.dispose()


@pytest.fixture
def page(library, browser_port):
    from playwright.sync_api import Error, sync_playwright

    server, thread = _serve(library.service)
    try:
        with sync_playwright() as playwright:
            for channel in ("chrome", "msedge", None):
                try:
                    browser = playwright.chromium.launch(channel=channel)
                    break
                except Error:
                    continue
            else:
                pytest.skip("No Chromium browser available")
            opened = browser.new_page(viewport={"width": 1280, "height": 850}, base_url=f"http://127.0.0.1:{browser_port}")
            opened.set_default_timeout(8000)
            errors = []
            opened.on("pageerror", lambda exc: errors.append(str(exc)))
            opened.goto("/recordings", wait_until="domcontentloaded")
            opened.locator("body[data-ready]").wait_for()
            yield opened
            assert not errors
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _assigned(engine, sid: str) -> tuple:
    sess = _session(engine, sid)[0]
    return sess.speaker_profile_id, (sess.external_metadata or {}).get("platform")


def _exists(engine, sid: str) -> bool:
    with engine.connect() as connection:
        return connection.scalar(sa.select(sa.func.count()).select_from(sessions).where(sessions.c.id == sid)) == 1


def _pick(page, *ids: str) -> None:
    for sid in ids:
        page.locator(f"#pick-{sid}").check()


def _run_profile(page, *, profile: str | None = None, platform: str | None = None) -> None:
    page.locator("#bulk-profile").click()
    form = page.locator("#bulk-profile-form")
    if profile is not None:
        form.locator('[name="profile_id"]').select_option(profile)
    if platform is not None:
        form.locator('[name="platform"]').select_option(platform)
    form.locator('[type="submit"]').click()


def test_rows_carry_kind_and_expected_values(library):
    client = TestClient(library.service.app, base_url=f"http://127.0.0.1:{library.service.settings['server']['web_port']}")
    html = client.get("/partials/recordings").text

    def box(sid: str) -> str:
        return re.search(rf'<input type="checkbox" id="pick-{sid}"[^>]*>', html).group(0)

    assert 'data-kind="recording"' in box(NORMAL_SESSION) and "data-profile-id" not in box(NORMAL_SESSION)
    assert all(part in box(library.managed) for part in (
        'data-kind="managed"', f'data-profile-id="{library.profile}"', 'data-platform="twitcasting"'))
    assert all(part in box(library.second) for part in ('data-kind="reference"', 'data-profile-id=""', 'data-platform=""'))
    # 選択欄は行のリンクの外。取得が終わっていない録画は、詳細の削除と同じ理由で選べない。
    assert re.search(rf'id="pick-{NORMAL_SESSION}"[^>]*></label><a class="sc g-rec" id="recording-{NORMAL_SESSION}"', html)
    assert " disabled" not in box(NORMAL_SESSION)
    with library.engine.begin() as connection:
        connection.execute(sessions.update().where(sessions.c.id == NORMAL_SESSION).values(ended_at=None))
    html = client.get("/partials/recordings").text
    assert " disabled" in box(NORMAL_SESSION) and "取得が確定終了していないセッションは削除できません" in box(NORMAL_SESSION)
    # ホームの最近の録画には選択欄を出さない
    assert "data-pick" not in client.get("/").text


def test_mixed_selection_changes_only_the_chosen_field_of_external_videos(library, page):
    from playwright.sync_api import expect

    lib = library
    bodies = []
    page.on("request", lambda r: bodies.append(r.post_data_json) if r.url.endswith("/profile") else None)
    expect(page.locator("#bulk-actions")).to_be_hidden()
    _pick(page, NORMAL_SESSION)
    expect(page.locator("#bulk-profile")).to_be_disabled()
    expect(page.locator("#bulk-note")).to_contain_text("外部動画だけ")
    page.locator("#bulk-all").check()
    expect(page.locator("#bulk-count")).to_have_text("4件を選択中")
    # 配信者だけを変える。サービスは送らない。
    page.locator("#bulk-profile").click()
    expect(page.locator("#bp-target")).to_have_text(re.compile("外部動画 3件に適用.*通常の録画 1件は対象外"))
    expect(page.locator("#bulk-profile-form [type=submit]")).to_be_disabled()
    page.keyboard.press("Escape")
    _run_profile(page, profile=lib.other)
    expect(page.locator("#br-title")).to_have_text("処理が完了しました")
    expect(page.locator("#br-now")).to_have_text("変更 3件・失敗 0件・未実行 0件")
    assert len(bodies) == 3 and all(set(body) == {"expected_profile_id", "profile_id"} for body in bodies)
    assert _assigned(lib.engine, lib.managed) == (lib.other, "twitcasting")
    assert _assigned(lib.engine, lib.first) == (lib.other, "tiktok")
    assert _assigned(lib.engine, lib.second) == (lib.other, None)
    assert _session(lib.engine, NORMAL_SESSION)[0].speaker_profile_id is None
    page.locator("#br-close").click()
    expect(page.locator("#bulk-actions")).to_be_hidden()
    # サービスだけを「不明」にする。配信者は現在値を両方に送って保つ。
    expect(page.locator(f"#pick-{lib.first}")).to_have_attribute("data-profile-id", lib.other)
    _pick(page, lib.first)
    _run_profile(page, platform="")
    expect(page.locator("#br-now")).to_contain_text("変更 1件")
    assert bodies[-1] == {
        "expected_profile_id": lib.other, "profile_id": lib.other, "expected_platform": "tiktok", "platform": None,
    }
    assert _assigned(lib.engine, lib.first) == (lib.other, None)


def test_conflict_and_busy_videos_fail_alone_and_stay_selected(library, page):
    from playwright.sync_api import expect

    lib = library
    _pick(page, lib.managed, lib.first, lib.second)
    page.locator("#bulk-profile").click()
    # 確認を開いたあとに、別の画面で1件の指定が変わり、別の1件は字幕の処理が始まった
    with lib.engine.begin() as connection:
        connection.execute(sessions.update().where(sessions.c.id == lib.first).values(speaker_profile_id=None))
        connection.execute(segments.update().where(segments.c.session_id == lib.managed).values(speech_state="running"))
    page.locator('#bulk-profile-form [name="profile_id"]').select_option(lib.other)
    page.locator("#bulk-profile-form [type=submit]").click()
    expect(page.locator("#br-now")).to_contain_text("変更 1件・失敗 2件・未実行 0件")
    expect(page.locator("#br-fails li")).to_have_count(2)
    expect(page.locator("#br-fails")).to_contain_text("配信者の指定が変わりました")
    expect(page.locator("#br-fails")).to_contain_text("字幕の処理が完了するか中止してから")
    assert _assigned(lib.engine, lib.first)[0] is None and _assigned(lib.engine, lib.managed)[0] == lib.profile
    assert _assigned(lib.engine, lib.second)[0] == lib.other
    page.locator("#br-close").click()
    expect(page.locator("#bulk-count")).to_have_text("2件を選択中")
    expect(page.locator(f"#pick-{lib.first}")).to_be_checked()
    expect(page.locator(f"#pick-{lib.second}")).not_to_be_checked()


@pytest.mark.parametrize("keep", [False, True])
def test_bulk_delete_removes_managed_files_and_keeps_originals(library, page, keep):
    from playwright.sync_api import expect

    lib = library
    copy = Path(_session(lib.engine, lib.managed)[1].path)
    subtitles = [Path(_session(lib.engine, sid)[1].ass_path) for sid in (lib.first, lib.second)]
    assert copy.exists() and all(path.exists() for path in subtitles) and lib.normal_video.exists()
    page.locator("#bulk-all").check()
    page.locator("#bulk-delete").click()
    dialog = page.locator("#bulk-delete-dialog")
    expect(dialog.locator("[data-close]")).to_be_focused()
    expect(dialog.locator("h2")).to_have_text("選択した 4件を削除しますか？")
    expect(dialog.locator("#bd-names li")).to_have_count(4)
    for text in ("通常の録画 1件", "管理コピー 1件", "原本を参照 2件", "残る：参照の原本の動画", "元に戻せません"):
        expect(dialog).to_contain_text(text)
    if keep:
        dialog.locator("#bd-keep-subs").check()
        expect(dialog.locator("#bd-subs")).to_contain_text("残します")
    dialog.locator("[type=submit]").click()
    expect(page.locator("#br-now")).to_have_text("削除・登録解除 4件・失敗 0件・未実行 0件")
    assert not any(_exists(lib.engine, sid) for sid in (NORMAL_SESSION, lib.managed, lib.first, lib.second))
    assert not copy.exists() and not lib.normal_video.exists()
    assert [path.exists() for path in subtitles] == [keep, keep]
    assert [path.read_bytes() for path in lib.sources] == [b"managed", b"first", b"second"]
    page.locator("#br-close").click()
    expect(page.locator("#bulk")).to_be_hidden()


def test_reference_choice_is_shown_only_when_included(library, page):
    from playwright.sync_api import expect

    _pick(page, library.managed)
    page.locator("#bulk-delete").click()
    expect(page.locator("#bd-keep-subs")).to_be_hidden()
    expect(page.locator("#bd-what li:visible")).to_have_count(2)
    page.keyboard.press("Escape")
    expect(page.locator("#bulk-delete")).to_be_focused()
    assert _exists(library.engine, library.managed)


@pytest.mark.parametrize("applied", [False, True])
def test_unclear_result_stops_the_rest_and_checks_the_current_state(library, page, applied):
    from playwright.sync_api import expect

    lib = library
    calls = []

    def answer(route):
        if route.request.method != "DELETE":
            route.continue_()
            return
        calls.append(route.request.url)
        if applied:
            route.fetch()
        route.fulfill(status=500, json={"error": {"message": "x"}})

    page.route("**/api/v1/sessions/*", answer)
    _pick(page, lib.first, lib.second)
    page.locator("#bulk-delete").click()
    page.locator("#bulk-delete-form [type=submit]").click()
    expect(page.locator("#br-title")).to_have_text("一部の処理が完了していません")
    assert len(calls) == 1  # 1件目で止め、残りは呼ばない
    remaining = [sid for sid in (lib.first, lib.second) if _exists(lib.engine, sid)]
    if applied:
        expect(page.locator("#br-now")).to_contain_text("削除・登録解除 1件・失敗 0件・未実行 1件")
        assert len(remaining) == 1
    else:
        expect(page.locator("#br-now")).to_contain_text("削除・登録解除 0件・失敗 0件・結果未確認 1件・未実行 1件")
        expect(page.locator("#br-fails")).to_contain_text("結果を確認できませんでした")
        assert len(remaining) == 2
    page.locator("#br-close").click()
    expect(page.locator("#bulk-count")).to_have_text(f"{len(remaining)}件を選択中")


def test_stop_keeps_the_rest_and_progress_cannot_be_dismissed(library, page):
    from playwright.sync_api import expect

    lib = library
    held = []
    page.route("**/api/v1/sessions/*", lambda route: held.append(route) if route.request.method == "DELETE" else route.continue_())
    _pick(page, lib.managed, lib.first, lib.second)
    page.locator("#bulk-delete").click()
    page.locator("#bulk-delete-form [type=submit]").click()
    expect(page.locator("#br-now")).to_contain_text("1 / 3件")
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    page.mouse.click(5, 5)
    expect(page.locator("#bulk-run-dialog")).to_be_visible()
    page.locator("#br-stop").click()
    expect(page.locator("#br-stop")).to_be_disabled()
    held.pop().continue_()
    expect(page.locator("#br-now")).to_contain_text("削除・登録解除 1件・失敗 0件・未実行 2件")
    assert not held
    assert sum(_exists(lib.engine, sid) for sid in (lib.managed, lib.first, lib.second)) == 2
    page.locator("#br-close").click()
    expect(page.locator("#bulk-count")).to_have_text("2件を選択中")


def test_selection_survives_partial_updates_and_drops_missing_rows(library, page):
    from playwright.sync_api import expect

    lib = library
    _pick(page, lib.managed, lib.first)
    page.locator(f"#pick-{lib.first}").focus()
    with page.expect_response(lambda r: "/partials/recordings" in r.url):
        lib.service.events.notify("history")
    expect(page.locator(f"#pick-{lib.managed}")).to_be_checked()
    expect(page.locator(f"#pick-{lib.first}")).to_be_checked()
    expect(page.locator(f"#pick-{lib.first}")).to_be_focused()
    assert page.locator("#bulk-all").evaluate("el => el.indeterminate")
    # 別の画面で消えた行は選択から外れる
    lib.service.external.remove(lib.managed, mode="delete_copy")
    expect(page.locator(f"#pick-{lib.managed}")).to_have_count(0)
    expect(page.locator("#bulk-count")).to_have_text("1件を選択中")
    page.locator("#bulk-clear").click()
    expect(page.locator("#bulk-actions")).to_be_hidden()
    expect(page.locator(f"#pick-{lib.first}")).not_to_be_checked()
    # 行のクリックは詳細へ進む
    page.locator(f"#recording-{lib.first}").click()
    expect(page).to_have_url(re.compile(f"/recordings/{lib.first}$"))


@pytest.mark.parametrize("width", [1280, 390])
def test_columns_stay_aligned_and_keyboard_selects(library, page, width):
    from playwright.sync_api import expect

    page.set_viewport_size({"width": width, "height": 800})
    page.locator(f"#pick-{library.first}").focus()
    page.keyboard.press("Space")
    expect(page.locator("#bulk-count")).to_have_text("1件を選択中")
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    if width == 1280:
        left = "els => els.map(el => Math.round(el.getBoundingClientRect().left))"
        head = page.locator(".picks .colh > span").evaluate_all(left)
        row = page.locator(f"#recording-{library.first} > *").evaluate_all(left)
        assert head == row


def test_import_applies_streamer_and_service_together_or_alone(library, page, tmp_path):
    """取り込み画面の一括指定：選択中の動画だけに適用し、「変更しない」の項目は行の値を残す。"""
    from playwright.sync_api import expect

    folder = tmp_path / "input"
    folder.mkdir()
    _video(folder, "2026-12-01_a.mp4", b"a").with_suffix(".txt").write_text(COMMENT_TXT, encoding="utf-8")
    _video(folder, "2026-12-02_b.mp4", b"bb")
    _video(folder, "2026-12-03_c.mp4", b"ccc")
    page.goto("/recordings/import")
    page.locator("#imp-folder").fill(str(folder))
    page.locator("#imp-scan").click()
    rows = page.locator("#imp-rows > li")
    expect(rows).to_have_count(3)
    row = {key: rows.filter(has_text=f"_{key}.mp4") for key in "abc"}

    def expect_row(key: str, profile: str, platform: str) -> None:
        expect(row[key].get_by_role("combobox", name="配信者")).to_have_value(profile)
        expect(row[key].get_by_role("combobox", name="配信サービス")).to_have_value(platform)

    profile, platform, apply = (page.locator(f"#imp-bulk-{name}") for name in ("profile", "platform", "apply"))
    expect(apply).to_be_disabled()
    expect_row("a", "", "twitcasting")
    # 配信者だけ：TXTから分かったサービスは残る。選択していない動画には適用しない。
    row["c"].get_by_role("checkbox", name="を取り込む").first.uncheck()
    profile.select_option(library.profile)
    apply.click()
    expect_row("a", library.profile, "twitcasting")
    expect_row("b", library.profile, "")
    expect_row("c", "", "")
    # サービスだけ：配信者は残る
    profile.select_option("keep")
    platform.select_option("tiktok")
    apply.click()
    expect_row("a", library.profile, "tiktok")
    expect_row("b", library.profile, "tiktok")
    expect_row("c", "", "")
    # 適用後も行ごとに上書きでき、その値で取り込む
    row["b"].get_by_role("combobox", name="配信サービス").select_option("instagram")
    page.set_viewport_size({"width": 390, "height": 850})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#imp-start").click()
    expect(page.locator(".imp-result-ok")).to_have_count(2)
    done = [_assigned(library.engine, result["session_id"]) for result in library.service.external.job_status()["results"]]
    assert sorted(done) == sorted([(library.profile, "tiktok"), (library.profile, "instagram")])
