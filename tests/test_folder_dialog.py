import asyncio
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows import folder_dialog
from live_recorder_windows.database import open_database
from live_recorder_windows.folder_dialog import FolderDialogBusy
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service


def test_folder_dialog_object_can_be_created():
    folder_dialog.probe_folder_dialog()


@pytest.mark.parametrize("winerror", [-2147023673, 1223])
def test_cancelled_folder_dialog_returns_none(monkeypatch, winerror):
    def fake_method(_pointer, index, *_types):
        def call(*_args):
            if index == folder_dialog._SHOW:
                raise OSError(None, "cancelled", None, winerror)
            return 0
        return call

    monkeypatch.setattr(folder_dialog, "_create_dialog", lambda: None)
    monkeypatch.setattr(folder_dialog, "_owner_window", lambda: (None, None))
    monkeypatch.setattr(folder_dialog, "_method", fake_method)
    assert folder_dialog._show(None) is None


def test_second_folder_dialog_is_rejected(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def slow(_initial):
        started.set()
        assert release.wait(5)
        return None

    monkeypatch.setattr(folder_dialog, "_show", slow)
    holder = threading.Thread(target=lambda: folder_dialog.pick_folder(None))
    holder.start()
    assert started.wait(5)
    with pytest.raises(FolderDialogBusy):
        folder_dialog.pick_folder(r"C:\LiveRecorder")
    release.set()
    holder.join(5)
    assert not holder.is_alive()


def test_recording_root_is_chosen_with_a_folder_dialog(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18277)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    chosen = tmp_path.resolve() / "chosen"
    chosen.mkdir()
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    seen = {}

    def fake_pick(initial):
        seen["initial"] = initial
        return str(chosen)

    try:
        service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state)
        service.web.pick_folder = fake_pick
        client = TestClient(service.app, base_url="http://127.0.0.1:18277")
        headers = {"X-CSRF-Token": service.csrf, "Origin": "http://127.0.0.1:18277"}
        page = client.get("/settings")
        assert page.status_code == 200
        assert 'data-browse-folder' in page.text
        assert 'data-kind="path"' in page.text
        assert "readonly" in page.text
        assert "フォルダを選択" in page.text

        missing = client.post("/api/v1/settings/recording-root/browse", headers=headers, json={"initial": r"..\secret"})
        assert missing.status_code == 200
        assert seen["initial"] is None
        assert Path(missing.json()["path"]) == chosen

        service.web.pick_folder = lambda _initial: None
        cancelled = client.post("/api/v1/settings/recording-root/browse", headers=headers, json={})
        assert cancelled.status_code == 200 and cancelled.json() == {"cancelled": True}

        service.web.pick_folder = lambda _initial: r"\\server\share"
        rejected = client.post("/api/v1/settings/recording-root/browse", headers=headers, json={})
        assert rejected.status_code == 422

        def busy(_initial):
            raise FolderDialogBusy()

        service.web.pick_folder = busy
        conflict = client.post("/api/v1/settings/recording-root/browse", headers=headers, json={})
        assert conflict.status_code == 409

        assert client.post("/api/v1/settings/recording-root/browse", json={}).status_code == 403
        assert client.post(
            "/api/v1/settings/recording-root/browse", headers=headers, json={"path": str(chosen)},
        ).status_code == 422
        saved = target.config.read_text(encoding="utf-8")
        assert str(chosen) not in saved
    finally:
        engine.dispose()


def test_settings_page_applies_the_selected_folder(tmp_path):
    import uvicorn
    from playwright.sync_api import expect, sync_playwright

    port = 18278
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, port)
    target = Target.resolve(root)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    chosen = tmp_path.resolve() / "picked"
    chosen.mkdir()
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state)
    service.web.pick_folder = lambda _initial: str(chosen)
    uv_server = uvicorn.Server(uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False))
    uv_server.install_signal_handlers = lambda: None

    def _run_server() -> None:
        async def _serve() -> None:
            service.events.loop = asyncio.get_running_loop()
            await uv_server.serve()

        asyncio.run(_serve())

    server_thread = threading.Thread(target=_run_server, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while not uv_server.started:
            if time.monotonic() > deadline:
                pytest.fail("uvicorn server did not start")
            time.sleep(0.05)
        with sync_playwright() as playwright:
            browser = None
            for launch_kwargs in ({"channel": "chrome", "args": ["--no-sandbox"]}, {"channel": "msedge", "args": ["--no-sandbox"]}, {}):
                try:
                    browser = playwright.chromium.launch(**launch_kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                pytest.skip("No Playwright Chromium/Chrome/Edge browser available")
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.goto(f"{base}/settings", wait_until="domcontentloaded")
                field = page.locator('[data-key="paths.recording_root"]')
                expect(field).to_have_attribute("readonly", "")
                browse = page.locator("[data-browse-folder]")
                expect(browse).to_have_attribute("aria-label", "フォルダを選択")
                expect(browse).to_have_text("")
                inside = page.evaluate("""() => {
                  const field = document.querySelector('[data-key="paths.recording_root"]');
                  const button = document.querySelector("[data-browse-folder]");
                  const a = field.getBoundingClientRect();
                  const b = button.getBoundingClientRect();
                  return b.left >= a.left && b.right <= a.right + 1 && b.top >= a.top && b.bottom <= a.bottom + 1;
                }""")
                assert inside
                browse.click()
                expect(field).to_have_value(str(chosen))
                expect(page.locator("#save-text")).to_have_text("未保存 1件")
                expect(page.locator("#save")).to_be_enabled()
                page.set_viewport_size({"width": 390, "height": 800})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            finally:
                browser.close()
    finally:
        uv_server.should_exit = True
        server_thread.join(timeout=10)
        engine.dispose()
