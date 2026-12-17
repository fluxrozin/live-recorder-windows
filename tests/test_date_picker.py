"""ログ・録画一覧・検索の日付欄のカレンダー（西暦だけ、文字欄へ値を入れる。キーボードで操作でき、Esc で閉じる）。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_extended_ass_stage3 import _make_service
from test_review_b_fixes import _serve

REPO = Path(__file__).resolve().parents[1]
JS = REPO / "src/live_recorder_windows/webui/static/app/js/components/datepick.js"


def test_date_fields_are_text_with_a_calendar_button(tmp_path):
    service, engine, _recording = _make_service(tmp_path, 18361)
    try:
        client = TestClient(service.app, base_url="http://127.0.0.1:18361")
        logs = client.get("/system/logs", params={"date_from": "2026-11-02T10:00:45", "date_to": "2026-11-02"}).text
        # 日時は文字欄（ブラウザ標準の date／datetime の選択は和暦を出しうるため使わない）と横のカレンダーのボタン
        assert 'type="date' not in logs and 'type="datetime-local"' not in logs
        assert logs.count('data-dtpick="datetime"') == 2 and 'data-dtpick="datetime" data-dt-default="end"' in logs
        assert logs.count('href="#i-calendar"') == 2 and '<symbol id="i-calendar"' in logs
        assert 'aria-haspopup="dialog" aria-expanded="false" aria-label="開始のカレンダー" hidden>' in logs
        assert 'id="lg-from" name="date_from"' in logs and 'value="2026/11/02 10:00:45"' in logs
        assert 'value="2026/11/02 23:59:59"' in logs
        for path in ("/recordings", "/search"):
            page = client.get(path, params={"date_from": "2026-11-02"}).text
            assert page.count('data-dtpick="date"') == 2 and 'value="2026/11/02"' in page and 'type="date' not in page
        # 部品は西暦の年月だけを見出しにし、和暦の表示に頼らない（Intl の日付表示を使わない）
        js = JS.read_text(encoding="utf-8")
        assert "`${v.y}年${v.mo}月`" in js and "toLocaleDateString" not in js and "Intl." not in js
    finally:
        engine.dispose()


def test_log_calendar_is_keyboard_operable_and_fills_the_text_field(tmp_path, browser_port):
    from playwright.sync_api import expect, sync_playwright

    service, engine, _recording = _make_service(tmp_path, browser_port)
    server, thread = _serve(service)
    try:
        with sync_playwright() as p:
            browser = None
            for kwargs in ({"channel": "chrome"}, {"channel": "msedge"}, {}):
                try:
                    browser = p.chromium.launch(**kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 860}, locale="ja-JP")
                errors: list[str] = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                base = f"http://127.0.0.1:{browser_port}"
                page.goto(f"{base}/system/logs?date_from=2026-11-02T10:00:45", wait_until="domcontentloaded")
                expect(page.locator("body[data-ready]")).to_have_count(1)
                page.locator("details[data-view-id='logs-more'] > summary").click()
                opener = page.get_by_role("button", name="開始のカレンダー")
                expect(opener).to_be_visible()
                opener.click()
                dialog = page.get_by_role("dialog", name="開始を選ぶ")
                expect(dialog).to_be_visible()
                expect(opener).to_have_attribute("aria-expanded", "true")
                # 見出しは西暦の年月だけ。入力済みの日にフォーカスがある
                expect(dialog.locator(".dtp-t")).to_have_text("2026年11月")
                assert not re.search("令和|平成|昭和", dialog.inner_text())
                expect(dialog.get_by_role("button", name="2026年11月2日（月）")).to_be_focused()
                # 矢印で日、PageDown で月を動かす
                page.keyboard.press("ArrowRight")
                expect(dialog.get_by_role("button", name="2026年11月3日（火）")).to_be_focused()
                page.keyboard.press("ArrowDown")
                expect(dialog.get_by_role("button", name="2026年11月10日（火）")).to_be_focused()
                page.keyboard.press("PageDown")
                expect(dialog.locator(".dtp-t")).to_have_text("2026年12月")
                expect(dialog.get_by_role("button", name="2026年12月10日（木）")).to_be_focused()
                # Esc で閉じ、開いたボタンへフォーカスを戻す。文字欄は変えない
                page.keyboard.press("Escape")
                expect(dialog).to_be_hidden()
                expect(opener).to_be_focused()
                expect(opener).to_have_attribute("aria-expanded", "false")
                expect(page.locator("#lg-from")).to_have_value("2026/11/02 10:00:45")
                # 日を選び、時刻を直して決定すると、文字欄に入り、絞り込みが反映される
                page.keyboard.press("Enter")
                expect(dialog).to_be_visible()
                page.keyboard.press("ArrowLeft")
                page.keyboard.press("Enter")
                expect(dialog.get_by_role("button", name="2026年11月1日（日）")).to_have_class(re.compile(r"\bon\b"))
                dialog.get_by_role("textbox", name="時").fill("9")
                with page.expect_navigation():
                    dialog.get_by_role("button", name="決定").click()
                assert "date_from=2026%2F11%2F01+09%3A00%3A45" in page.url
                expect(page.locator("#lg-from")).to_have_value("2026/11/01 09:00:45")
                # 終了の既定の時刻はその日の終わり
                page.locator("details[data-view-id='logs-more'] > summary").click()
                page.get_by_role("button", name="終了のカレンダー").click()
                end = page.get_by_role("dialog", name="終了を選ぶ")
                expect(end.get_by_role("textbox", name="時")).to_have_value("23")
                expect(end.get_by_role("textbox", name="秒")).to_have_value("59")
                # 外を押すと閉じる
                page.locator("h1").click()
                expect(end).to_be_hidden()
                # 録画一覧の日付は日を選ぶとすぐ入る
                page.goto(f"{base}/recordings", wait_until="domcontentloaded")
                expect(page.locator("body[data-ready]")).to_have_count(1)
                page.locator("details[data-view-id='rec-more'] > summary").click()
                page.get_by_role("button", name="開始日（から）のカレンダー").click()
                picker = page.get_by_role("dialog", name="開始日（から）を選ぶ")
                expect(picker).to_be_visible()
                with page.expect_navigation():
                    page.keyboard.press("Enter")
                assert re.search(r"date_from=\d{4}%2F\d{2}%2F\d{2}", page.url)
                page.set_viewport_size({"width": 390, "height": 800})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                assert errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        engine.dispose()
