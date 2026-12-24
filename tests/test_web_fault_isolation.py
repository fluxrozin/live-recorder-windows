"""Web側の障害が録画を止めないことの注入試験（統合案 U16）。

同じプロセスで、実際のuvicorn（ループバック・lifespan無し）とStreamlink子プロセスによるループバック録画を
動かしたまま、Webの未処理例外・不正要求・同時多数の重い要求・SSEの切断・SQLiteの排他ロックを順に起こし、
各段階のあとも録画スレッドが生きていて取得中ファイルが伸び続けることを確かめる。
最後に通常の手動停止で媒体が確定することまで見る。プロセス分離そのものは対象外。
"""

from __future__ import annotations

import asyncio
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import tomlkit
import uvicorn

from live_recorder_windows.database import open_database
from live_recorder_windows.media import MediaTools
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service


def _wait(predicate, timeout: float, message: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    pytest.fail(message)


def _part_bytes(recordings: Path) -> int:
    total = 0
    for path in recordings.rglob("*.recording.part"):
        try:
            total += path.stat().st_size
        except OSError:
            pass
    return total


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Server:
    """製品と同じ単一イベントループのuvicornを別スレッドで動かす（監視・字幕の常駐処理は起動しない）。"""

    def __init__(self, service: Service, port: int):
        self.server = uvicorn.Server(uvicorn.Config(
            service.app, host="127.0.0.1", port=port, lifespan="off", access_log=False, timeout_graceful_shutdown=3, log_level="warning",
        ))
        self.service = service
        self.thread = threading.Thread(target=self._run, name="fault-web", daemon=True)

    def _run(self) -> None:
        async def serve() -> None:
            self.service.events.loop = asyncio.get_running_loop()
            await self.server.serve()

        asyncio.run(serve())

    def __enter__(self):
        self.thread.start()
        _wait(lambda: self.server.started, 60, "web server did not start")
        return self

    def __exit__(self, *_exc) -> None:
        self.server.should_exit = True
        self.thread.join(20)


@pytest.mark.serial  # 同時多数の要求と実時間の媒体増加を測るため、並列試験と負荷を分け合わない。
def test_web_failures_do_not_interrupt_running_capture(tmp_path, local_file_server):
    if sys.platform != "win32":
        pytest.skip("Windows owned filesystem paths and Job Objects")
    tools = MediaTools.resolve()
    hls = tmp_path / "hls"
    hls.mkdir()
    producer = subprocess.Popen([
        str(tools.ffmpeg), "-v", "error", "-re", "-f", "lavfi", "-i", "color=black:s=160x90:r=25", "-t", "300",
        # 25fpsで毎秒キーフレームを打ち、実時間で1秒ずつ配信する。
        "-c:v", "libx264", "-tune", "zerolatency", "-g", "25", "-sc_threshold", "0", "-flags", "+cgop",
        "-f", "hls", "-hls_time", "1", "-hls_list_size", "6", "-hls_flags", "delete_segments",
        str(hls / "index.m3u8"),
    ])
    hls_server = local_file_server(hls)
    port = _free_port()
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, port)
    config = root / ".local-checks/config.toml"
    document = tomlkit.parse(config.read_text(encoding="utf-8"))
    document["runtime"]["disable_scheduler"] = False  # 専用試験でインスタント開始を許可する
    config.write_text(tomlkit.dumps(document), encoding="utf-8")
    target = Target(root=root, config=config, control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, recordings = target.directories(settings)
    data.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    database = data / "live-recorder.sqlite3"
    engine = open_database(database, settings["database"]["busy_timeout_ms"])
    service = Service(target, settings, engine, True, recordings, data_dir=data, state_dir=state, allow_external=False)
    base = f"http://127.0.0.1:{port}"
    headers = {"X-CSRF-Token": service.csrf, "Origin": base}
    session_id = None
    try:
        with _Server(service, port), httpx.Client(base_url=base, trust_env=False, timeout=60) as client:
            _wait(lambda: (hls / "index.m3u8").exists() and any(hls.glob("*.ts")), 40, "HLS fixture was not produced")
            started = client.post(
                "/api/v1/sessions/instant", headers=headers,
                json={"url": f"hls://http://127.0.0.1:{hls_server.port}/index.m3u8", "request_id": "fault" + "0" * 11},
            )
            assert started.status_code == 202, started.text
            session_id = started.json()["session_id"]
            _wait(lambda: _part_bytes(recordings) > 0, 90, "capture never wrote media")

            def still_recording(step: str) -> None:
                with service.recorder.lock:
                    item = service.recorder.active.get(session_id)
                assert item is not None and item.thread.is_alive(), f"capture stopped after: {step}"
                before = _part_bytes(recordings)
                _wait(lambda: _part_bytes(recordings) > before, 45, f"media stopped growing after: {step}")

            # 1) Web処理の未処理例外（画面の組み立てで落ちる）
            def broken(*_args, **_kwargs):
                raise RuntimeError("injected web failure")

            original = service.web.home_head
            service.web.home_head = broken
            try:
                # 未処理例外ではサーバーが接続を閉じる。使い回しの競合（WinError 10053/10054）を避けるため再利用させない。
                assert client.get("/", headers={"Connection": "close"}).status_code == 500
            finally:
                service.web.home_head = original
            assert client.get("/").status_code == 200
            still_recording("unhandled exception in a page handler")

            # 2) 不正・過大な要求（入口で拒否されるだけで、他へ波及しない）
            assert client.get("/recordings?page=0").status_code == 422
            assert client.get("/search?" + "q=" + "x" * 9000).status_code == 413
            assert client.post("/api/v1/sessions/instant", headers=headers, content=b"{broken").status_code in (400, 415, 422)
            assert client.post("/api/v1/sessions/instant", headers={**headers, "Content-Type": "application/json"},
                               content=b"{broken").status_code in (400, 422)
            still_recording("malformed and oversized requests")

            # 3) 重い画面への同時多数の要求（別接続で並行に）
            failures: list[str] = []

            def hammer() -> None:
                with httpx.Client(base_url=base, trust_env=False, timeout=120) as own:
                    for path in ("/search?q=%E3%83%AD", "/recordings", "/system/logs", "/system", "/"):
                        response = own.get(path)
                        if response.status_code != 200:
                            failures.append(f"{path} {response.status_code}")

            workers = [threading.Thread(target=hammer) for _ in range(12)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(180)
            assert failures == []
            still_recording("concurrent heavy page requests")

            # 4) SSEを開いて途中で切る（購読の後片付けが録画へ影響しない）
            for _ in range(3):
                with client.stream("GET", "/api/v1/events", headers={"Accept": "text/event-stream"}) as events:
                    assert events.status_code == 200
                    next(events.iter_lines())  # 最初の ready を読んだら切断する
            still_recording("abrupt SSE disconnects")

            # 5) 業務DBを他から排他ロック（取得子は媒体を書き続け、ロック解除後に記録が追いつく）
            locker = sqlite3.connect(database, timeout=5)
            try:
                locker.execute("BEGIN EXCLUSIVE")
                time.sleep(3.0)
            finally:
                locker.rollback()
                locker.close()
            still_recording("exclusive SQLite lock held by another connection")
            assert client.get("/api/v1/health").status_code == 200

            # 通常の停止で確定する
            assert client.post(f"/api/v1/sessions/{session_id}/stop", headers=headers).status_code == 202
            detail = _wait(
                # セグメント確定のあとにセッション全体の状態が確定するため、両方が揃うまで待つ。
                lambda: (lambda d: d if d["segments"] and all(s["state"] == "valid" for s in d["segments"])
                         and d["recording_state"] == "valid" else None)(
                    client.get(f"/api/v1/sessions/{session_id}").json()),
                150, "recording was not finalized after the fault injection",
            )
            assert detail["recording_state"] == "valid"
            session_id = None
    finally:
        if session_id:
            try:
                service.recorder.stop(session_id)
            except Exception:
                pass
        with service.recorder.lock:
            threads = [item.thread for item in service.recorder.active.values()]
        for thread in threads:
            thread.join(60)
        producer.kill()
        producer.wait(10)
        engine.dispose()
