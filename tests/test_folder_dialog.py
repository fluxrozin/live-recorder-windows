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


def test_folder_dialog_internal_paths_and_errors(tmp_path, monkeypatch):
    import ctypes
    from types import SimpleNamespace

    # probe_folder_dialog fails when CoInitializeEx returns an error HRESULT
    monkeypatch.setattr(folder_dialog, "_ole32", SimpleNamespace(CoInitializeEx=lambda *_: 0x80010106))
    with pytest.raises(OSError, match="CoInitializeEx failed"):
        folder_dialog.probe_folder_dialog()
    monkeypatch.undo()

    # _shell_item resolves an existing local folder and can be released cleanly
    folder_dialog.probe_folder_dialog()
    item = folder_dialog._shell_item(str(tmp_path))
    assert item.value
    folder_dialog._release(item)

    # _owner_window creates and cleans up an owner window
    hwnd, attached = folder_dialog._owner_window()
    try:
        assert hwnd
    finally:
        if attached:
            folder_dialog._user32.AttachThreadInput(attached[0], attached[1], False)
        if hwnd:
            folder_dialog._user32.DestroyWindow(hwnd)

    # _result_path reads display name and frees COM task memory
    freed = []
    fake_buf = ctypes.create_unicode_buffer(r"C:\Picked\Folder")

    def fake_result_method(pointer, index, *_types):
        def call(*args):
            if index == folder_dialog._GET_RESULT:
                args[0]._obj.value = 1234
            elif index == 5:
                args[1]._obj.value = ctypes.addressof(fake_buf)
            return 0
        return call

    monkeypatch.setattr(folder_dialog, "_method", fake_result_method)
    monkeypatch.setattr(folder_dialog, "_release", lambda _ptr: None)
    monkeypatch.setattr(folder_dialog, "_ole32", SimpleNamespace(CoTaskMemFree=lambda ptr: freed.append(ptr.value)))
    assert folder_dialog._result_path(ctypes.c_void_p(1)) == r"C:\Picked\Folder"
    assert freed == [ctypes.addressof(fake_buf)]
    monkeypatch.undo()

    # _show with valid initial folder, attached thread input, and normal completion
    detached = []
    destroyed = []
    released = []
    set_folders = []

    def fake_show_method(_pointer, index, *_types):
        def call(*args):
            if index == folder_dialog._SET_FOLDER:
                set_folders.append(args[0])
            return 0
        return call

    monkeypatch.setattr(folder_dialog, "_create_dialog", lambda: ctypes.c_void_p(10))
    monkeypatch.setattr(folder_dialog, "_configure", lambda _dlg: None)
    monkeypatch.setattr(folder_dialog, "_shell_item", lambda _p: ctypes.c_void_p(20))
    monkeypatch.setattr(folder_dialog, "_owner_window", lambda: (99, (1, 2)))
    monkeypatch.setattr(folder_dialog, "_method", fake_show_method)
    monkeypatch.setattr(folder_dialog, "_result_path", lambda _dlg: r"C:\Chosen")
    monkeypatch.setattr(folder_dialog, "_release", lambda ptr: released.append(ptr.value))
    monkeypatch.setattr(
        folder_dialog,
        "_user32",
        SimpleNamespace(
            AttachThreadInput=lambda a, b, f: detached.append((a, b, f)),
            DestroyWindow=lambda h: destroyed.append(h),
        ),
    )
    assert folder_dialog._show(str(tmp_path)) == r"C:\Chosen"
    assert len(set_folders) == 1
    assert detached == [(1, 2, False)]
    assert destroyed == [99]
    assert released == [20, 10]

    # _show ignores OSError from _shell_item and re-raises non-cancel OSError from Show
    monkeypatch.setattr(folder_dialog, "_shell_item", lambda _p: (_ for _ in ()).throw(OSError("bad path")))

    def fake_error_show(_pointer, index, *_types):
        def call(*_args):
            if index == folder_dialog._SHOW:
                raise OSError(None, "unexpected", None, 5)
            return 0
        return call

    monkeypatch.setattr(folder_dialog, "_method", fake_error_show)
    with pytest.raises(OSError, match="unexpected"):
        folder_dialog._show(str(tmp_path))
    monkeypatch.undo()

    # pick_folder propagates worker exceptions
    monkeypatch.setattr(folder_dialog, "_show", lambda _initial: (_ for _ in ()).throw(RuntimeError("dialog boom")))
    with pytest.raises(RuntimeError, match="dialog boom"):
        folder_dialog.pick_folder(None)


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
        # 保存先は読み取り専用の欄と「参照…」（フォルダ選択ダイアログ）だけで変える
        assert '<button type="button" class="btn sm" data-browse aria-controls="f-paths-recording_root">参照…</button>' in page.text
        assert 'data-kind="path"' in page.text
        assert "readonly" in page.text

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
    uv_server = uvicorn.Server(uvicorn.Config(service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False, timeout_graceful_shutdown=3))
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
                browse = page.locator("[data-browse][aria-controls='f-paths-recording_root']")
                expect(browse).to_have_text("参照…")
                # ボタンは欄の右に並ぶ（同じ行）
                beside = page.evaluate("""() => {
                  const field = document.querySelector('[data-key="paths.recording_root"]');
                  const button = document.querySelector("[data-browse][aria-controls='f-paths-recording_root']");
                  const a = field.getBoundingClientRect();
                  const b = button.getBoundingClientRect();
                  return b.left >= a.right - 1 && b.top < a.bottom && b.bottom > a.top;
                }""")
                assert beside
                browse.click()
                expect(field).to_have_value(str(chosen))
                expect(page.locator("#save-text")).to_have_text("未保存の変更 1件")
                expect(page.locator("#save")).to_be_enabled()
                page.set_viewport_size({"width": 390, "height": 800})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            finally:
                browser.close()
    finally:
        uv_server.should_exit = True
        server_thread.join(timeout=10)
        engine.dispose()
