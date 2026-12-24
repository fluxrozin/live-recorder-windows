"""試験共通。ローカルHLSはHTTP/1.0で1応答ごとに静かに閉じる。"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # Windows sandbox temp paths can consume the media filename budget before
    # tests add their own directories. xdist isolates workers below basetemp.
    if os.name != "nt" or config.option.basetemp is not None or os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        return
    cache = config.rootpath / ".pytest_cache"
    if len(str(cache)) + 16 >= len(tempfile.gettempdir()):
        return
    cache.mkdir(exist_ok=True)
    work = tempfile.TemporaryDirectory(prefix="pt-", dir=cache)

    def cleanup() -> None:
        # Windows では専用 Service の共有ログを開いたまま一時領域を削除できない。
        loggers = [logging.getLogger(name) for name in ("live_recorder_windows", "uvicorn.error", "asyncio")]
        for handler in list(loggers[0].handlers):
            if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).is_relative_to(work.name):
                for logger in loggers:
                    logger.removeHandler(handler)
                handler.close()
        work.cleanup()

    config.add_cleanup(cleanup)
    config.option.basetemp = str(Path(work.name) / "t")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # xdistワーカー上では他の試験と同時に動くため、serial試験は実行しない。
    if not hasattr(config, "workerinput"):
        return
    skip = pytest.mark.skip(reason='serial試験は -n 0 -m "serial and not live and not hardware" で別に実行する')
    for item in items:
        if item.get_closest_marker("serial"):
            item.add_marker(skip)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    # 子プロセス起動とファイル操作が律速。20論理コアの実測では20並列が14並列より遅く、時間上限を持つ試験も不安定になった。
    if os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"):
        return None  # 明示指定は pytest-xdist の既定処理に任せる
    return min(os.cpu_count() or 1, 12)


@pytest.fixture(scope="session", autouse=True)
def shared_setup_results():
    """ほぼ全試験が繰り返す、結果の変わらない準備だけをプロセス内で使い回す。"""
    from live_recorder_windows import database, media

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(media, "_tool_output", _reuse_tool_checks(media))
        patch.setattr(database, "command", SimpleNamespace(upgrade=_reuse_new_schema(database.command.upgrade)))
        yield


def _reuse_tool_checks(media):
    # 同じ実行ファイルの -version／-protocols だけが対象。起動方法を差し替えた試験と失敗は対象にしない。
    original = media._tool_output
    launchers = [(name, getattr(subprocess, name)) for name in ("check_output", "run", "Popen")]
    results = {}

    def tool_output(command, timeout, stop, *, text=False):
        if (stop is not None or len(command) != 2 or command[1] not in {"-version", "-protocols"}
                or any(getattr(subprocess, name) is not value for name, value in launchers)):
            return original(command, timeout, stop, text=text)
        found = os.stat(command[0])
        key = (*command, found.st_mtime_ns, found.st_size, text)
        if key not in results:
            results[key] = original(command, timeout, stop, text=text)
        return results[key]

    return tool_output


def _reuse_new_schema(original):
    # 空のDBへの最初の移行は実際に実行し、2回目からは出来上がったスキーマを写す。既存DBの更新は常に実際の移行を通す。
    schemas = {}

    def upgrade(config, revision, **kwargs):
        connection = config.attributes["connection"]
        listing = "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY rowid"
        if revision != "head" or kwargs or connection.exec_driver_sql(listing).first():
            return original(config, revision, **kwargs)
        key = config.get_main_option("script_location")
        if key in schemas:
            for statement in schemas[key]:
                connection.exec_driver_sql(statement)
            return None
        original(config, revision)
        rows = connection.exec_driver_sql(listing).all()
        tables = [name for name, sql in rows if sql and sql.upper().startswith("CREATE TABLE")]
        filled = [name for name in tables if connection.exec_driver_sql(f'SELECT 1 FROM "{name}" LIMIT 1').first()]
        if filled == ["alembic_version"]:
            version = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            schemas[key] = [sql for _, sql in rows if sql]
            schemas[key].append(f"INSERT INTO alembic_version(version_num) VALUES ('{version}')")
        return None

    return upgrade


class LocalFileServer:
    """要求されたファイルを1回だけ返し、書き込み側を静かに閉じる。"""

    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self._stop = threading.Event()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(32)
        self.port = self._socket.getsockname()[1]
        self._thread = threading.Thread(target=self._accept, name="local-hls", daemon=True)
        self._thread.start()

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        try:
            self._socket.close()
        except OSError:
            pass
        self._thread.join(2)

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                self._socket.settimeout(0.2)
                connection, _addr = self._socket.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._respond, args=(connection,), daemon=True).start()

    def _respond(self, connection: socket.socket) -> None:
        try:
            connection.settimeout(5)
            received = b""
            while b"\r\n\r\n" not in received and len(received) < 65536:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                received += chunk
            request = received.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            name = request.split(" ")[1].split("?", 1)[0].rsplit("/", 1)[-1] if " " in request else ""
            target = (self.directory / name).resolve() if name and name not in {".", ".."} else None
            if target is None or target.parent != self.directory or not target.is_file():
                body = b"missing"
                head = b"HTTP/1.0 404 Not Found\r\nContent-Length: 7\r\nConnection: close\r\n\r\n"
            else:
                body = target.read_bytes()
                kind = "application/vnd.apple.mpegurl" if target.suffix == ".m3u8" else "video/MP2T"
                head = (
                    f"HTTP/1.0 200 OK\r\nContent-Length: {len(body)}\r\n"
                    f"Content-Type: {kind}\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
            connection.sendall(head + body)
            try:
                connection.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            try:
                while connection.recv(4096):
                    pass
            except OSError:
                pass
        except ConnectionResetError:
            # 録画停止で子が要求の送受信中に終了する場合も接続だけを閉じる。
            return
        finally:
            connection.close()


# Chromiumが ERR_UNSAFE_PORT で接続を拒む1024番以上のポート。
_BROWSER_BLOCKED_PORTS = frozenset(
    {1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, *range(6665, 6670), 6679, 6697, 10080}
)


@pytest.fixture
def restore_after_absence(monkeypatch):
    """字幕の不在を読み取った直後に、退避中の元フォルダーを一度だけ戻す。"""
    from live_recorder_windows import media_ops

    def install(target: Path, original: Path):
        observe = media_ops._identity_or_absent

        def observe_then_restore(path):
            result = observe(path)
            if path == target and original.exists():
                assert result is None
                target.parent.rmdir()
                original.rename(target.parent)
            return result

        monkeypatch.setattr(media_ops, "_identity_or_absent", observe_then_restore)

    return install


@pytest.fixture
def browser_port() -> int:
    """実ブラウザで開ける空きポート。"""
    while True:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        if port >= 1024 and port not in _BROWSER_BLOCKED_PORTS:
            return port


@pytest.fixture
def local_file_server():
    servers: list[LocalFileServer] = []

    def start(directory: Path) -> LocalFileServer:
        server = LocalFileServer(directory)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()
