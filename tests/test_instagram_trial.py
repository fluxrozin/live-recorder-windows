"""実データを使わずに Instagram 送信直前と親子共通の試験枠を検査する。"""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest
import requests

from live_recorder_windows.external import Budget, ExternalHeld
from live_recorder_windows.instagram_connection import InstagramViewer, _PushTLS
from live_recorder_windows.instagram_trial import CAPS, Grant, Trial, check_media_url, retry_delay
from live_recorder_windows.runtime import Busy, exclusive
from live_recorder_windows.streamlink_child import DashAdapter


@pytest.fixture
def trial(tmp_path):
    lease = Trial.acquire(tmp_path, time.time() + 1200)
    try:
        yield lease
    finally:
        lease.release()


def state(trial):
    with closing(sqlite3.connect(trial.path)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("SELECT * FROM instagram_trial").fetchone()


def test_shared_lock_and_generation(tmp_path):
    expires = time.time() + 1200
    with exclusive(tmp_path / "external.lock", create=True), pytest.raises(Busy):
        Trial.acquire(tmp_path, expires)
    first = Trial.acquire(tmp_path, expires)
    child = Trial(first.path, first.generation)
    try:
        for name in ("runtime.lock", "external.lock"):
            with pytest.raises(Busy), exclusive(tmp_path / name):
                pytest.fail("競合を検出できません")
        with pytest.raises(Busy):
            Trial.acquire(tmp_path, expires)
        child.charge("api")
        until = first.record("700")
        assert 295 < until - time.time() <= 300
        assert 595 < first.expires - time.time() <= 600
    finally:
        first.release()
    with pytest.raises(ExternalHeld):
        child.charge("dash")
    with pytest.raises(ExternalHeld, match="視聴者"):
        Trial.acquire(tmp_path, expires, scope="changed")
    second = Trial.acquire(tmp_path, expires)
    try:
        assert second.record("700") == until and second.expires == first.expires
        with pytest.raises(ExternalHeld):
            second.record("701")
        with pytest.raises(ExternalHeld):
            child.charge("api")
        child.stop()
        second.charge("api")
        assert state(second)["api"] == 2
    finally:
        second.release()


@pytest.mark.parametrize(("kind", "maximum"), [
    ("api", 200), ("fbns", 40), ("connections", 3), ("dash", 1000), ("media_bytes", 256 * 1024**2),
])
def test_atomic_last_unit(trial, kind, maximum):
    trial.record("700")
    trial.charge(kind, maximum - 1)
    if kind == "connections":
        with pytest.raises(ExternalHeld, match="待機中"):
            trial.charge(kind)
        trial.defer_reconnect()
        with trial._db() as db:
            db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='fbns'")
    child = Trial(trial.path, trial.generation)

    def take(lease):
        try:
            lease.charge(kind)
        except ExternalHeld:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(take, (trial, child))) == 1
    assert state(trial)[kind] == maximum
    with pytest.raises(ExternalHeld):
        trial.charge("api")


@pytest.mark.parametrize("elapsed", [-1, 301, 601])
def test_time_limits(trial, elapsed, monkeypatch):
    if elapsed == 301:
        trial.record("700")
    now = time.time()
    monkeypatch.setattr("live_recorder_windows.instagram_trial.time", SimpleNamespace(time=lambda: now + elapsed))
    with pytest.raises(ExternalHeld):
        trial.charge("api")


def test_real_senders_disabled(trial):
    hosts = frozenset({"test.cdninstagram.com"})
    grant = Grant("example", "100", "200", "fixture", time.time() + 90, hosts, True, True)
    grant.check()
    with pytest.raises(ExternalHeld, match="無効"):
        InstagramViewer(hosts={"example": "100"}, expires=grant.expires, grant=grant)
    push = _PushTLS(lambda: pytest.fail("実接続"))
    with pytest.raises(ExternalHeld, match="無効"):
        push.connect()
    with pytest.raises(ExternalHeld, match="無効"):
        push.send(b"")
    adapter = DashAdapter(None, "", None, 200, trial.expires, trial=trial, hosts=hosts)
    address = "https://test.cdninstagram.com/live.mpd?synthetic"
    check_media_url(address, hosts)
    with pytest.raises(ExternalHeld, match="無効"):
        adapter.send(requests.Request("GET", address).prepare())
    assert state(trial)["dash"] == 0


def test_manual_sample_window(tmp_path, monkeypatch):
    from live_recorder_windows import instagram_trial as ig

    wall, tick = time.time(), time.monotonic()
    monkeypatch.setattr(ig.time, "time", lambda: wall)
    monkeypatch.setattr(ig, "monotonic", lambda: tick)

    def start():
        return Trial.acquire(tmp_path, wall + 600, scope=ig.MANUAL_SCOPE)

    first = start()
    try:
        first.consume_auth_attempt()
        with pytest.raises(ExternalHeld):
            first.consume_auth_attempt()
        first.stop()
    finally:
        first.release()
    with pytest.raises(ExternalHeld):
        start()
    wall += 601
    with pytest.raises(ExternalHeld):
        start()
    tick += 601
    second = start()
    try:
        second.consume_auth_attempt()
        assert first.generation != second.generation
        with pytest.raises(ExternalHeld):
            first.charge("api")
    finally:
        second.release()


@pytest.mark.parametrize("scope", ["instagram-sample-manual", "instagram-sample-30s", "instagram-sample-saved-30s",
                                   "instagram-sample-detail-30s",
                                   "instagram-sample-visibility-30s", "instagram-sample-public-30s"])
def test_sample_ledger(tmp_path, scope):
    trial = Trial.acquire(tmp_path, time.time() + 600, scope=scope)
    try:
        trial.consume_auth_attempt()
        with pytest.raises(ExternalHeld):
            trial.consume_auth_attempt()
        with pytest.raises(ExternalHeld):
            trial.charge("fbns")
        trial.charge("api", 8)
        assert trial.record("700", sample_host="media.cdninstagram.com") <= time.time() + 30
        with pytest.raises(ExternalHeld):
            trial.record("700", sample_host="media.cdninstagram.com")
        trial.charge("dash", 192, bid="700")
        with pytest.raises(ExternalHeld):
            trial.charge("dash", bid="700")
        assert state(trial)["dash"] == 192 and state(trial)["stopped"]
    finally:
        trial.release()


@pytest.mark.parametrize("scope", ["instagram-auth-only", "instagram-auth-diagnostic", "instagram-auth-diagnostic-fresh"])
def test_auth_usage_and_rolling_window(tmp_path, monkeypatch, scope):
    from live_recorder_windows import instagram_trial as ig

    now = time.time()
    tick = time.monotonic()
    monkeypatch.setattr(ig, "monotonic", lambda: tick)
    monkeypatch.setattr(ig.time, "time", lambda: now)
    trial = Trial.acquire(tmp_path, now + 600, scope=scope)
    try:
        trial.consume_auth_attempt()
        for _ in range(20):
            with trial.sending(trial.generation, auth_headers=True):
                pass
    finally:
        trial.release()
    now += 59
    tick += 59
    trial = Trial.acquire(tmp_path, now + 600, scope=scope)
    try:
        with pytest.raises(ExternalHeld, match="使用済み"):
            trial.consume_auth_attempt()
        with pytest.raises(ExternalHeld, match="毎分"), trial.sending(trial.generation, auth_headers=True):
            pytest.fail("21回目を送信")
        now += 4
        tick += 4
        with trial.sending(trial.generation, auth_headers=True):
            pass
    finally:
        trial.release()


def test_late_denial_does_not_stop_a_different_trial(tmp_path, monkeypatch):
    old = Trial.acquire(tmp_path, time.time() + 600)
    old.record("700")
    started = old.charge("dash")
    old.release()
    later = time.monotonic() + 601
    monkeypatch.setattr("live_recorder_windows.instagram_trial.monotonic", lambda: later)
    monkeypatch.setattr(time, "time", lambda: started + 601)
    current = Trial.acquire(tmp_path, time.time() + 600)
    try:
        old.restrict(started)
        current.charge("api")
        assert state(current)["api"] == 1
    finally:
        current.release()


def test_retry_after():
    from email.utils import formatdate

    assert retry_delay("") == 60 and retry_delay("180") == 180
    assert 898 <= retry_delay(formatdate(time.time() + 900, usegmt=True)) <= 900


def test_dash_requires_record_and_stops_before_next_request(trial):
    with pytest.raises(ExternalHeld):
        trial.charge("dash")
    trial.record("700")
    trial.charge("media_bytes", CAPS["media_bytes"])
    with pytest.raises(ExternalHeld):
        trial.charge("dash")
    assert state(trial)["dash"] == 0


@pytest.mark.parametrize("status", [401, 403, 429])
def test_dash_auth_generation_and_late_rate_limit(trial, monkeypatch, status):
    deadline = trial.record("700")
    child = Trial(trial.path, trial.generation)
    exits = []

    def send(self, request, **kwargs):
        if status in (403, 429):
            trial.rotate()
        return SimpleNamespace(status_code=status, headers={"Retry-After": "120"}, close=lambda: None)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=child, abort=exits.append)
    with pytest.raises(ExternalHeld):
        adapter.send(requests.Request("GET", "http://127.0.0.1:9900/700/seg").prepare())
    with pytest.raises(ExternalHeld):
        trial.charge("api")
    if status == 401:
        assert exits == [41]
        trial.rotate()
        assert trial.record("700") == deadline
        assert state(trial)["dash"] == 1
        trial.charge("api")
    elif status == 403:
        assert exits == [43]
        with pytest.raises(ExternalHeld):
            trial.rotate()
    else:
        assert exits == [45]
        with pytest.raises(ExternalHeld):
            trial.rotate()
        with pytest.raises(ExternalHeld, match="待機中"):
            Budget(trial.path).reserve("instagram", maximum=1, seconds=1, expires=trial.expires)
    with pytest.raises(ExternalHeld):
        child.charge("dash")


@pytest.mark.parametrize("url", [
    "http://test.cdninstagram.com/", "https://u@test.cdninstagram.com/", "https://test.cdninstagram.com:8443/",
    "https://other.cdninstagram.com/", "https://test.cdninstagram.com.invalid/", "https://127.0.0.1/",
])
def test_manifest_and_redirect_allowlist(url):
    with pytest.raises(ExternalHeld):
        check_media_url(url, {"test.cdninstagram.com", "test.cdninstagram.com.invalid", "127.0.0.1"})


def test_dash_loopback_body_limit(trial, tmp_path, local_file_server):
    trial.record("700")
    (tmp_path / "init.mp4").write_bytes(b"123456")
    server = local_file_server(tmp_path)
    adapter = DashAdapter(server.port, "/700/", None, 0, trial.expires, trial=Trial(trial.path, trial.generation))
    address = f"http://127.0.0.1:{server.port}/700/init.mp4"
    with requests.Session() as session:
        session.trust_env = False
        session.mount("http://", adapter)
        assert session.get(address, timeout=3).content == b"123456"
        assert state(trial)["media_bytes"] == 6
        trial.charge("media_bytes", CAPS["media_bytes"] - 10)
        with pytest.raises(ExternalHeld):
            session.get(address, timeout=3)
    assert state(trial)["dash"] == 2 and state(trial)["media_bytes"] == CAPS["media_bytes"] - 4
    with pytest.raises(ExternalHeld):
        trial.charge("api")


@pytest.mark.parametrize("status,headers", [
    (200, {}), (200, {"Content-Length": "8, 9"}), (200, {"Content-Length": "1", "Transfer-Encoding": "chunked"}),
    (403, {}), (429, {"Retry-After": "120"}),
])
def test_dash_unconfirmed_body_and_stop(trial, monkeypatch, status, headers):
    trial.record("700")
    closed = []

    def send(self, request, **kwargs):
        assert state(trial)["dash"] == 1
        assert "Authorization" not in request.headers and "Cookie" not in request.headers
        return SimpleNamespace(status_code=status, headers=headers, close=lambda: closed.append(True))

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=trial)
    request = requests.Request("GET", "http://127.0.0.1:9900/700/seg", headers={"Authorization": "x", "Cookie": "y"})
    with pytest.raises(ExternalHeld):
        adapter.send(request.prepare())
    assert closed and state(trial)["stopped"]
    with pytest.raises(ExternalHeld):
        trial.charge("fbns")
    if status == 429:
        with pytest.raises(ExternalHeld, match="待機中"):
            Budget(trial.path).reserve("instagram", maximum=1, seconds=1, expires=trial.expires)


def test_dead_parent_denies_orphan_and_preserves_consumption(tmp_path):
    import subprocess
    import sys

    from live_recorder_windows.media import child_environment

    script = """
import os, sys, time
from pathlib import Path
from live_recorder_windows.instagram_trial import Trial
lease = Trial.acquire(Path.cwd(), time.time() + 600)
lease.record("700")
lease.charge("dash")
lease.charge("connections")
with lease._db() as db:
    db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='fbns'")
print(lease.generation, flush=True)
os._exit(7)
"""
    result = subprocess.run([sys.executable, "-I", "-c", script], cwd=tmp_path, env=child_environment(),
                            capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 7, result.stderr
    orphan = Trial(tmp_path / "external-budget.sqlite3", result.stdout.decode().strip())
    with pytest.raises(ExternalHeld):
        orphan.charge("dash")
    new = Trial.acquire(tmp_path, time.time() + 600)
    try:
        assert 5 < new.interval_remaining("fbns") <= 10
        assert state(new)["dash"] == 1 and state(new)["bid"] == "700"
        with pytest.raises(ExternalHeld):
            orphan.charge("api")
    finally:
        new.release()


def test_rotate_preserves_intervals_and_rejects_previous_child(trial):
    trial.record("700")
    old = Trial(trial.path, trial.generation)
    trial.charge("api", interval=("comment", 3))
    trial.rotate()
    with pytest.raises(ExternalHeld):
        old.charge("dash")
    with pytest.raises(ExternalHeld) as wait:
        trial.charge("api", interval=("comment", 3))
    assert wait.value.transient and state(trial)["api"] == 1
    trial.check("700")
    with pytest.raises(ExternalHeld):
        trial.check("701")


def test_dash_cross_broadcast_stops_before_send(trial, monkeypatch):
    trial.record("700")
    adapter = DashAdapter(9900, "/701/", None, 0, trial.expires, trial=trial)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *a, **kw: pytest.fail("別配信へ送信"))
    with pytest.raises(ExternalHeld):
        adapter.send(requests.Request("GET", "http://127.0.0.1:9900/701/file").prepare())
    assert state(trial)["stopped"] and not state(trial)["dash"]


@pytest.mark.parametrize("recording", [False, True])
def test_reacquire_never_extends_monotonic_deadline(tmp_path, monkeypatch, recording):
    from live_recorder_windows import instagram_trial as ledger

    wall, mono = time.time(), time.monotonic()
    monkeypatch.setattr(ledger, "time", SimpleNamespace(time=lambda: wall))
    monkeypatch.setattr(ledger, "monotonic", lambda: mono)
    first = Trial.acquire(tmp_path, wall + 900)
    if recording:
        first.record("700")
    first.charge("api")
    first.release()
    wall += 1
    mono += 250
    second = Trial.acquire(tmp_path, wall + 900)
    second.rotate()
    mono += 51 if recording else 351
    wall += 1
    try:
        for kind in ("api", "fbns", "dash"):
            with pytest.raises(ExternalHeld):
                second.charge(kind)
    finally:
        second.release()
    with pytest.raises(ExternalHeld):
        lease = Trial.acquire(tmp_path, wall + 900)
        lease.release()
        pytest.fail("単調時計の期限が延長された")


def test_unknown_boot_and_open_connection_recovery(tmp_path, monkeypatch):
    from live_recorder_windows import instagram_trial as ledger

    expires = time.time() + 600
    for attempt, delay in enumerate((10, 20), 1):
        first = Trial.acquire(tmp_path, expires)
        first.charge("connections")
        with first._db() as db:
            db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='fbns'")
        with pytest.raises(ExternalHeld, match="接続中"):
            first.charge("connections")
        first.release()
        recovered = Trial.acquire(tmp_path, expires)
        try:
            assert delay - 5 < recovered.interval_remaining("fbns") <= delay
            assert state(recovered)["connections"] == attempt
            with recovered._db() as db:
                db.execute("UPDATE instagram_interval SET next=0,next_mono=0 WHERE name='fbns'")
            recovered.rotate()
            assert recovered.interval_remaining("fbns") == 0
        finally:
            recovered.release()
    monkeypatch.setattr(ledger, "_boot_id", lambda: b"other")
    with pytest.raises(ExternalHeld):
        Trial.acquire(tmp_path, expires)


def test_restart_pending_detail_in_new_process(tmp_path):
    import subprocess
    import sys

    from live_recorder_windows.media import child_environment

    first = Trial.acquire(tmp_path, time.time() + 600)
    try:
        first.charge("api", interval=("profile:100", 300))
        first.following(True)
        assert first.detail("700", schedule=True) == "pending"
        due = first.detail_due("700")
    finally:
        first.release()
    script = """
import os, time
from pathlib import Path
from live_recorder_windows.instagram_trial import Trial
lease = Trial.acquire(Path.cwd(), time.time() + 600)
bid, due = lease.pending_detail
assert bid == "700" and due > time.monotonic()
assert lease.interval_remaining("profile:100") > 0
assert lease.restored_following()[0] > time.monotonic()
assert lease.detail(bid) == "pending"
print(due, flush=True)
with lease._db() as db:
    db.execute("UPDATE instagram_detail SET due=0,due_mono=0")
assert lease.detail(bid) == "retry"
os._exit(7)
"""
    result = subprocess.run([sys.executable, "-I", "-c", script], cwd=tmp_path, env=child_environment(),
                            capture_output=True, timeout=25, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 7, result.stderr
    assert float(result.stdout) == pytest.approx(due, abs=0.1, rel=0)
    recovered = Trial.acquire(tmp_path, time.time() + 600)
    try:
        assert recovered.pending_detail is None
        assert recovered.detail("700", schedule=True) == "finished"
        assert state(recovered)["api"] == 1
    finally:
        recovered.release()


def test_forward_clock_cannot_shorten_waits(tmp_path, monkeypatch):
    from live_recorder_windows import instagram_trial as ledger

    wall, mono = time.time(), time.monotonic()
    monkeypatch.setattr(ledger, "time", SimpleNamespace(time=lambda: wall))
    monkeypatch.setattr(ledger, "monotonic", lambda: mono)
    waits = {"comment": 3, "heartbeat": 12, "profile:100": 300, "poll:100": 300}
    first = Trial.acquire(tmp_path, wall + 600)
    try:
        for name, seconds in waits.items():
            first.charge("api", interval=(name, seconds))
        first.charge("connections")
        first.defer_reconnect()
        first.detail("700", schedule=True)
    finally:
        first.release()
    wall += 310
    mono += 1
    lease = Trial.acquire(tmp_path, wall + 600)
    try:
        lease.rotate()
        assert lease.pending_detail == ("700", mono + 29)
        assert lease.detail("700") == "pending"
        for name, seconds in waits.items():
            assert lease.interval_remaining(name) == seconds - 1
            with pytest.raises(ExternalHeld):
                lease.charge("api", interval=(name, seconds))
        assert lease.interval_remaining("fbns") == 9
        with pytest.raises(ExternalHeld):
            lease.charge("connections")
        mono += 9
        lease.charge("connections")
        lease.defer_reconnect()
        wall += 21
        mono += 1
        lease.rotate()
        assert lease.interval_remaining("fbns") == 19
        mono += 19
        assert lease.detail("700") == "retry"
        lease.charge("connections")
    finally:
        lease.release()


def test_forward_clock_cannot_reset_trial_or_long_cooldown(tmp_path, monkeypatch):
    from live_recorder_windows import instagram_trial as ledger

    wall, mono = time.time(), time.monotonic()
    monkeypatch.setattr(ledger, "time", SimpleNamespace(time=lambda: wall))
    monkeypatch.setattr(ledger, "monotonic", lambda: mono)
    first = Trial.acquire(tmp_path, wall + 600)
    try:
        first.rate_limited(900)
        first.rate_limited(30)
    finally:
        first.release()
    wall += 950
    with pytest.raises(ExternalHeld, match="前の試験枠"):
        Trial.acquire(tmp_path, wall + 600)
    mono += 601
    with pytest.raises(ExternalHeld):
        Trial.acquire(tmp_path, wall + 600)
    mono += 299
    current = Trial.acquire(tmp_path, wall + 600)
    current.release()


def test_upgrade_waits_without_resetting_budget(tmp_path):
    first = Trial.acquire(tmp_path, time.time() + 600)
    try:
        first.charge("api", interval=("comment", 3))
        first.detail("700", schedule=True)
        with first._db() as db:
            db.execute("ALTER TABLE instagram_interval DROP COLUMN next_mono")
            db.execute("ALTER TABLE instagram_detail DROP COLUMN due_mono")
            db.execute("ALTER TABLE instagram_clock DROP COLUMN started_mono")
    finally:
        first.release()
    lease = Trial.acquire(tmp_path, time.time() + 600)
    try:
        assert 0 < lease.interval_remaining("comment") <= 3
        assert lease.detail("700") == "pending"
        with lease._db() as db:
            assert db.execute("SELECT api FROM instagram_trial").fetchone()[0] == 1
    finally:
        lease.release()

@pytest.mark.parametrize("reboot", [True, False])
def test_legacy_first_open_after_clock_jump(tmp_path, monkeypatch, reboot):
    from live_recorder_windows import instagram_trial as ledger

    wall, mono = time.time(), time.monotonic()
    monkeypatch.setattr(ledger, "time", SimpleNamespace(time=lambda: wall))
    monkeypatch.setattr(ledger, "monotonic", lambda: mono)
    first = Trial.acquire(tmp_path, wall + 600)
    first.charge("api")
    first.record("700")
    first.rate_limited(900)
    with first._db() as db:
        db.execute("ALTER TABLE instagram_clock DROP COLUMN started_mono")
        db.execute("ALTER TABLE instagram_interval DROP COLUMN next_mono")
    before = state(first)
    first.release()
    wall += 1000
    if reboot:
        monkeypatch.setattr(ledger, "_boot_id", lambda: b"next")
        mono = 1
    for elapsed in (0, 599, 2, 298):
        mono += elapsed
        with pytest.raises(ExternalHeld):
            Trial.acquire(tmp_path, wall + 600).release()
        for field in ("started", "stopped", "api", "record_until", "bid"):
            assert state(first)[field] == before[field]
    mono += 1
    Trial.acquire(tmp_path, wall + 600).release()


@pytest.mark.parametrize("status,body,exit_code", [
    (401, "Not authorized to view user", 43),
    (403, "login_required", 43),
    (200, "private_account", 43),
    (429, "login_required", 45),
])
def test_dash_denial_body(trial, monkeypatch, status, body, exit_code):
    import json

    trial.record("700")
    exits = []
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps({"message": body}).encode()
    response._content_consumed = True
    response.headers.update({"Content-Type": "application/json", "Content-Length": str(len(response.content))})
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *a, **kw: response)
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=trial, abort=exits.append)
    with pytest.raises(ExternalHeld):
        adapter.send(requests.Request("GET", "http://127.0.0.1:9900/700/seg").prepare())
    assert exits == [exit_code] and state(trial)["stopped"] == 1


def test_cancel_after_child_connect_before_write(trial, tmp_path):
    import socket
    import subprocess
    import sys

    from live_recorder_windows.media import child_environment

    trial.record("700")
    script = """
import sys, requests
from pathlib import Path
from urllib3.connection import HTTPConnection
from live_recorder_windows.instagram_trial import Trial
from live_recorder_windows.external import ExternalHeld
from live_recorder_windows.streamlink_child import DashAdapter
port = int(sys.argv[1])
lease = Trial(Path.cwd() / "external-budget.sqlite3", sys.argv[2])
connect = HTTPConnection.connect
def hold(self):
    connect(self)
    assert sys.stdin.readline().strip() == "resume"
HTTPConnection.connect = hold
adapter = DashAdapter(port, "/700/", None, 0, 0, trial=lease)
try:
    adapter.send(requests.Request("GET", f"http://127.0.0.1:{port}/700/seg").prepare(), timeout=2)
except ExternalHeld:
    sys.exit(0)
sys.exit(1)
"""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(15)
        with subprocess.Popen([sys.executable, "-I", "-c", script, str(listener.getsockname()[1]), trial.generation],
                              cwd=tmp_path, env=child_environment(), stdin=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW) as process:
            try:
                with listener.accept()[0] as conn:
                    assert state(trial)["dash"] == 1
                    trial.suspend()
                    with closing(sqlite3.connect(trial.path)) as db:
                        db.execute("BEGIN IMMEDIATE")
                        with pytest.raises(ExternalHeld):
                            trial.restrict(trial.started)
                    assert not state(trial)["stopped"]
                    process.communicate(b"resume\n", timeout=10)
                    assert process.returncode == 0 and not conn.recv(100)
            finally:
                if process.poll() is None:
                    process.kill()
    trial.restrict(trial.started)
    assert state(trial)["stopped"] == 1


@pytest.mark.parametrize("status", [401, 403, 429])
def test_dash_denial_during_ledger_lock(trial, monkeypatch, status):
    trial.record("700")
    child = Trial(trial.path, trial.generation)
    exits = []
    with closing(sqlite3.connect(trial.path)) as lock:
        def reply(*args, **kwargs):
            lock.execute("BEGIN IMMEDIATE")
            return SimpleNamespace(status_code=status, headers={"Retry-After": "900", "Content-Length": "12"},
                                   close=lambda: None)

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", reply)
        adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=child, abort=exits.append)
        with pytest.raises(ExternalHeld):
            adapter.send(requests.Request("GET", "http://127.0.0.1:9900/700/seg").prepare())
    assert exits == [{401: 41, 403: 43, 429: 45}[status]]
    with pytest.raises(ExternalHeld):
        trial.charge("api")
    if status == 401:
        trial.rotate()
        trial.check("700")
    else:
        with pytest.raises(ExternalHeld):
            trial.rotate()
    if status == 429:
        with trial._db() as db:
            assert db.execute("SELECT until FROM cooldown WHERE scope='instagram'").fetchone()[0] > time.time() + 880


def test_suspend_serializes_admitted_write(trial):
    from threading import Event

    other = Trial(trial.path, trial.generation)
    entered = Event()
    order = []

    def cancel():
        entered.set()
        trial.suspend()
        order.append("cancel")

    with ThreadPoolExecutor(1) as pool:
        with other.sending(trial.generation):
            pending = pool.submit(cancel)
            assert entered.wait(3)
            # 送信許可を得た書込は取消の確定前に完了する。
            with pytest.raises(TimeoutError):
                pending.result(0.15)
            order.append("write")
        pending.result(3)
    assert order == ["write", "cancel"]
    with pytest.raises(ExternalHeld), other.sending(trial.generation):
        pytest.fail("取消後に送信")


def test_cross_process_write_gate(trial, tmp_path):
    import subprocess
    import sys
    from threading import Event

    from live_recorder_windows.media import child_environment

    script = """
import sys
from pathlib import Path
from live_recorder_windows.instagram_trial import Trial
lease = Trial(Path.cwd() / "external-budget.sqlite3", sys.argv[1])
with lease.sending(lease.generation):
    print("ready", flush=True)
    assert sys.stdin.readline().strip() == "commit"
    lease.ensure_permitted()
"""
    entered = Event()

    def cancel():
        entered.set()
        trial.suspend()

    with subprocess.Popen([sys.executable, "-I", "-c", script, trial.generation], cwd=tmp_path,
                          env=child_environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as process, ThreadPoolExecutor(2) as pool:
        try:
            assert pool.submit(process.stdout.readline).result(15).strip() == b"ready"
            task = pool.submit(cancel)
            assert entered.wait(3)
            with pytest.raises(TimeoutError):
                task.result(0.15)
            process.communicate(b"commit\n", timeout=10)
            assert process.returncode == 0
            task.result(3)
        finally:
            if process.poll() is None:
                process.kill()


@pytest.mark.parametrize("scenario", ["cooldown", "suspended", "slow_denial", "header_crash", "wire_crash", "early_429"])
def test_child_exit_keeps_pending_cooldown(trial, tmp_path, scenario):
    import socket
    import subprocess
    import sys

    from live_recorder_windows.media import child_environment

    trial.record("700")
    script = """
import os, sys, requests
from pathlib import Path
from live_recorder_windows.instagram_trial import Trial
from live_recorder_windows.streamlink_child import DashAdapter
port = int(sys.argv[1])
lease = Trial(Path.cwd() / "external-budget.sqlite3", sys.argv[2])
adapter = DashAdapter(port, "/700/", None, 0, 0, trial=lease, abort=os._exit)
if sys.argv[3] in ("header_crash", "wire_crash", "early_429"):
    def interrupted(*args):
        os._exit(81)
    adapter.build_response = interrupted
adapter.send(requests.Request("GET", f"http://127.0.0.1:{port}/700/seg").prepare(), timeout=5)
"""
    with socket.socket() as server, closing(sqlite3.connect(trial.path)) as lock:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(15)
        with subprocess.Popen([sys.executable, "-I", "-c", script, str(server.getsockname()[1]), trial.generation, scenario],
                              cwd=tmp_path, env=child_environment(), creationflags=subprocess.CREATE_NO_WINDOW) as child:
            try:
                with server.accept()[0] as conn:
                    conn.settimeout(5)
                    assert conn.recv(4096).startswith(b"GET /700/seg ")
                    if scenario in ("header_crash", "wire_crash"):
                        with trial._wire() if scenario == "wire_crash" else nullcontext():
                            conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 42\r\n\r\n")
                            assert child.wait(timeout=10) == 81
                        with pytest.raises(ExternalHeld):
                            trial.charge("api")
                        with pytest.raises(ExternalHeld), trial.sending(trial.generation):
                            pytest.fail("応答構築前の子の終了後に送信")
                        with pytest.raises(ExternalHeld):
                            trial.rotate()
                        trial.release()
                        with pytest.raises(ExternalHeld):
                            Trial.acquire(tmp_path, time.time() + 600).release()
                        return
                    if scenario == "suspended":
                        trial.suspend()
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\na")
                        assert child.wait(timeout=10) == 46
                        assert not state(trial)["stopped"]
                        return
                    if scenario == "slow_denial":
                        from live_recorder_windows.instagram_trial import DenialPending, LedgerUnavailable

                        body = b'{"message":"private_account"}'
                        conn.sendall(f"HTTP/1.1 401 Unauthorized\r\nContent-Length: {len(body)}\r\n\r\n".encode())
                        end = time.monotonic() + 4
                        with pytest.raises(DenialPending):
                            while time.monotonic() < end:
                                try:
                                    trial.check()
                                except DenialPending:
                                    raise
                                except LedgerUnavailable:
                                    pass  # 子が拒否記録を作り終える前の一時的な保留
                                time.sleep(0.02)
                        with pytest.raises(DenialPending):
                            trial.charge("fbns")
                        conn.sendall(body)
                        assert child.wait(timeout=10) == 43
                        with pytest.raises(ExternalHeld):
                            trial.rotate()
                        return
                    lock.execute("BEGIN IMMEDIATE")
                    conn.sendall(b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: 900\r\nContent-Length: 0\r\n\r\n")
                    assert child.wait(timeout=10) == (81 if scenario == "early_429" else 45)
            finally:
                if child.poll() is None:
                    child.kill()
    with pytest.raises(ExternalHeld):
        trial.charge("api")
    with trial._db() as db:
        assert db.execute("SELECT until FROM cooldown WHERE scope='instagram'").fetchone()[0] > time.time() + 880


def test_pending_cooldown_survives_restart(tmp_path, monkeypatch):
    from live_recorder_windows import instagram_trial as ledger

    wall, mono = time.time(), time.monotonic()
    monkeypatch.setattr(ledger, "time", SimpleNamespace(time=lambda: wall))
    monkeypatch.setattr(ledger, "monotonic", lambda: mono)
    trial = Trial.acquire(tmp_path, wall + 600)
    with closing(sqlite3.connect(trial.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        trial.rate_limited(900)
        with pytest.raises(ExternalHeld):
            trial.release()
    wall += 1000
    mono += 601
    with pytest.raises(ExternalHeld):
        Trial.acquire(tmp_path, wall + 600)
    mono += 299
    Trial.acquire(tmp_path, wall + 600).release()


def test_denial_before_dash_body(trial, monkeypatch):
    from threading import Event

    trial.record("700")
    child = Trial(trial.path, trial.generation)
    entered, resume = Event(), Event()

    def read():
        entered.set()
        assert resume.wait(10)
        return {"message": "private_account"}

    response = SimpleNamespace(status_code=401, headers={"Content-Length": "32"}, json=read, close=lambda: None)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *a, **kw: response)
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=child)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(adapter.send, requests.Request("GET", "http://127.0.0.1:9900/700/seg").prepare())
        try:
            assert entered.wait(5)
            with pytest.raises(ExternalHeld):
                trial.charge("api")
        finally:
            resume.set()
        with pytest.raises(ExternalHeld):
            task.result()
    assert state(trial)["stopped"] == 1


def test_dash_suspend_not_budget(trial):
    trial.record("700")
    child = Trial(trial.path, trial.generation)
    exits = []
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=child, abort=exits.append)
    trial.suspend()
    with pytest.raises(ExternalHeld):
        adapter.send(requests.Request("GET", "http://127.0.0.1:9900/700/seg").prepare())
    assert exits == [46]
    assert state(trial)["stopped"] == 0


@pytest.mark.parametrize("code", [44, 47, 48, 49, 50, 51, 52])
def test_dash_exit_reason(trial, monkeypatch, code):
    from live_recorder_windows.instagram_trial import LedgerUnavailable

    trial.record("700")
    child = Trial(trial.path, trial.generation)
    exits = []
    if code == 44:
        trial.charge("media_bytes", CAPS["media_bytes"])
    elif code == 47:
        def unavailable(*args, **kwargs):
            raise LedgerUnavailable()
        monkeypatch.setattr(child, "charge", unavailable)
    elif code == 48:
        with trial._db() as db:
            db.execute("UPDATE instagram_owner SET record_mono=0")
    elif code == 49:
        with trial._db() as db:
            db.execute("UPDATE instagram_owner SET created=0")
    elif code == 51:
        trial.stop()
    elif code == 52:
        with trial._db() as db:
            db.execute("UPDATE instagram_trial SET bid='701'")
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=child, abort=exits.append)
    response = SimpleNamespace(status_code=200, headers={}, close=lambda: None)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *a, **kw: response)
    with pytest.raises(ExternalHeld):
        adapter.send(requests.Request("GET", "http://127.0.0.1:9900/700/seg").prepare())
    assert exits == [code]
    assert state(trial)["stopped"] == int(code in (44, 50, 51, 52))


def test_parallel_denial_and_cancel(trial):
    trial.record("700")
    child = Trial(trial.path, trial.generation)
    with child.inspect_denial(401, trial.started):
        with trial.inspect_denial(403, trial.started) as denial:
            denial.reason = "instagram_expired"
        with pytest.raises(ExternalHeld):
            trial.rotate()
        trial.suspend()
        trial.restrict(trial.started)
    assert state(trial)["stopped"] == 1


def test_orphan_denial_cannot_resume(tmp_path):
    first = Trial.acquire(tmp_path, time.time() + 600)
    first._queue("checking:abandoned", first.started, 0)
    first.release()
    with pytest.raises(ExternalHeld):
        Trial.acquire(tmp_path, time.time() + 600)


@pytest.mark.parametrize("dash", [False, True])
@pytest.mark.parametrize("status", [401, 403, 429])
def test_denial_survives_missing_wire(tmp_path, monkeypatch, dash, status):
    from live_recorder_windows.instagram_trial import LedgerUnavailable

    parent = Trial.acquire(tmp_path, time.time() + 600)
    child = Trial(parent.path, parent.generation)
    receiver = child if dash else parent

    def unavailable():
        receiver._permit[0] = 0
        raise LedgerUnavailable()

    try:
        with monkeypatch.context() as m:
            m.setattr(receiver, "_wire", unavailable)
            try:
                with receiver.response_headers(parent.started, dash=dash) as received:
                    denial = received(status, "900")
                    if status == 401:
                        denial.reason = "instagram_restricted"
            except LedgerUnavailable:
                pass
        with pytest.raises(ExternalHeld):
            parent.rotate()
        with pytest.raises(ExternalHeld):
            child.charge("api")
    finally:
        parent.release()
    with pytest.raises(ExternalHeld):
        Trial.acquire(tmp_path, time.time() + 600).release()
    if status == 429:
        with closing(sqlite3.connect(parent.path)) as db:
            assert db.execute("SELECT until FROM cooldown WHERE scope='instagram'").fetchone()[0] > time.time() + 880


@pytest.mark.parametrize("operation", ["charge", "rotate", "dash"])
@pytest.mark.parametrize("status", [401, 403, 429])
def test_denial_during_admission(trial, monkeypatch, status, operation):
    from threading import Event

    trial.record("700")
    child = Trial(trial.path, trial.generation)
    sender, receiver = (child, trial) if operation == "dash" else (trial, child)
    generation = sender.generation
    active = sender._active
    ready, saved, finish = Event(), Event(), Event()

    def inspect(*args, **kwargs):
        row = active(*args, **kwargs)
        ready.set()
        assert saved.wait(3)
        return row

    def deny():
        assert ready.wait(3)
        with receiver.response_headers(trial.started, dash=receiver is child) as received:
            received(status, "900")
            saved.set()
            assert finish.wait(3)

    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as m:
        m.setattr(sender, "_active", inspect)
        task = pool.submit(deny)
        try:
            with pytest.raises(ExternalHeld):
                if operation == "charge":
                    sender.charge("api")
                elif operation == "rotate":
                    sender.rotate()
                else:
                    with sender.sending(generation, "700"):
                        pytest.fail("拒否保存後にDASH書込を受理")
        finally:
            finish.set()
            task.result(4)
    assert state(trial)["api"] == 0 and state(trial)["generation"] == generation
    with pytest.raises(ExternalHeld):
        trial.check()
    if status == 401:
        trial.rotate()
    else:
        with pytest.raises(ExternalHeld):
            trial.rotate()


def test_shutdown_during_last_denial_read(trial, monkeypatch):
    from live_recorder_windows.instagram_trial import TrialHalt

    trial.expire_media()
    trial.rotate()
    child = Trial(trial.path, trial.generation)
    connect = sqlite3.connect

    def stop(path, **kwargs):
        if path == child._pending and kwargs.get("timeout") == 0:
            trial.begin_shutdown(time.monotonic() + 5)
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", stop)
    with pytest.raises(TrialHalt), child.sending(trial.generation):
        pytest.fail("停止検出後に書込を受理")


def test_denial_at_dash_socket_and_after_admission(trial):
    from unittest.mock import Mock

    from live_recorder_windows.instagram_trial import DenialPending

    trial.record("700")
    child = Trial(trial.path, trial.generation)
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=child)
    conn = adapter.poolmanager.pool_classes_by_scheme["http"].ConnectionCls("127.0.0.1", 9900)
    conn.sock = Mock()

    def timeout():
        trial.rate_limited(900)
        return 3

    conn.sock.gettimeout.side_effect = timeout
    with pytest.raises(DenialPending):
        conn.send(b"test")
    conn.sock.sendall.assert_not_called()
    with pytest.raises(ExternalHeld):
        trial.charge("api")
    with trial._db() as db:
        assert db.execute("SELECT until FROM cooldown WHERE scope='instagram'").fetchone()[0] > time.time() + 880


def test_denial_does_not_wait_for_admitted_write(trial):
    child = Trial(trial.path, trial.generation)
    with ThreadPoolExecutor(1) as pool:
        with child.sending(child.generation):
            pool.submit(trial.rate_limited, 900).result(3)
            with closing(sqlite3.connect(trial._pending)) as db:
                assert db.execute("SELECT reason FROM pending").fetchone() == ("429",)
    with pytest.raises(ExternalHeld), child.sending(child.generation):
        pytest.fail("後続書込を受理")


def test_pending_write_failure_blocks_restart(tmp_path, monkeypatch):
    from live_recorder_windows.instagram_trial import LedgerUnavailable

    parent = Trial.acquire(tmp_path, time.time() + 600)
    child = Trial(parent.path, parent.generation)
    connect = sqlite3.connect

    def broken(path, **kwargs):
        if path == child._pending:
            raise sqlite3.OperationalError()
        return connect(path, **kwargs)

    try:
        with monkeypatch.context() as m:
            m.setattr(sqlite3, "connect", broken)
            with pytest.raises(LedgerUnavailable):
                child.rate_limited(900)
        assert not parent._permit[0]
        with pytest.raises(LedgerUnavailable):
            parent.rotate()
    finally:
        with pytest.raises(LedgerUnavailable):
            parent.release()
    with pytest.raises(LedgerUnavailable):
        Trial.acquire(tmp_path, time.time() + 600).release()


def test_dash_busy_ledger_before_send(trial, monkeypatch):
    from live_recorder_windows.instagram_trial import LedgerUnavailable
    from live_recorder_windows.streamlink_child import sl_logger

    trial.record("700")
    child = Trial(trial.path, trial.generation)
    exits, reasons = [], []
    monkeypatch.setattr(sl_logger.root, "error", reasons.append)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *_a, **_kw: pytest.fail("台帳競合中に送信"))
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=child, abort=exits.append)
    with closing(sqlite3.connect(trial.path)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with pytest.raises(LedgerUnavailable):
            adapter.send(requests.Request("GET", "http://127.0.0.1:9900/700/seg").prepare())
    assert exits == [47] and reasons == ["ledger_busy"]
    assert state(trial)["dash"] == 0


def test_dash_failure_categories(monkeypatch):
    from live_recorder_windows.instagram_trial import DenialPending, LedgerUnavailable
    from live_recorder_windows.streamlink_child import _dash_exit, _mux_eof, sl_logger

    messages = []
    monkeypatch.setattr(sl_logger.root, "error", messages.append)
    assert _dash_exit(DenialPending()) == _dash_exit(LedgerUnavailable()) == 47
    for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR):
        exc = LedgerUnavailable()
        exc.__cause__ = sqlite3.OperationalError("private")
        exc.__cause__.sqlite_errorcode = code
        assert _dash_exit(exc) == 47
    assert messages == ["denial_pending", "ledger_unavailable", "ledger_busy", "ledger_busy", "ledger_sqlite"]
    for rc, reason in [(None, "mux_eof_pending"), (0, "mux_eof"), (1, "mux_failed")]:
        assert _mux_eof(SimpleNamespace(poll=lambda: rc)) == reason


def test_dash_warning_output_allowlist():
    import io
    import logging

    from live_recorder_windows.media import _child_warnings
    from live_recorder_windows.streamlink_child import _DashWarnings

    output = io.StringIO()
    handler = _DashWarnings(output)
    for text in ("video/mp4 segment 7: failed (%s)", "audio/mp4 segment %s: aborted", "Sequence gap %s",
                 "No new segments %s", "Failed to find matching DASH %s", "audio/%s manifest_reload_failed", "%s"):
        secret = "https://private.invalid/path?signature=fixture\nCookie: sessionid=private"
        handler.handle(logging.LogRecord(secret, logging.ERROR, secret, 1, text, (secret,), (ValueError, ValueError(secret), None)))
    raw = output.getvalue().encode()
    assert all(token not in raw for token in (b"private", b"signature", b"Cookie", b"fixture", b"Traceback"))
    warnings, omitted = _child_warnings(io.BytesIO(raw))
    assert omitted == 0
    assert [w["message"] for w in warnings] == [
        "segment_failed", "segment_aborted", "sequence_gap", "no_new_segments", "representation_missing",
        "manifest_reload_failed", "warning",
    ]


def test_interval_survives_crash_inside_write(tmp_path):
    import subprocess
    import sys

    from live_recorder_windows.media import child_environment

    script = """
import os, time
from pathlib import Path
from live_recorder_windows.instagram_trial import Trial
lease = Trial.acquire(Path.cwd(), time.time() + 900)
interval = ("poll:100", 300)
lease.charge("api", interval=interval)
time.sleep(0.2)
print(time.time(), time.monotonic(), flush=True)
with lease.sending(lease.generation, interval=interval):
    os._exit(73)
"""
    crashed = subprocess.run([sys.executable, "-I", "-c", script], cwd=tmp_path,
                             env=child_environment(), stdout=subprocess.PIPE, timeout=20,
                             creationflags=subprocess.CREATE_NO_WINDOW)
    assert crashed.returncode == 73
    wall, mono = map(float, crashed.stdout.split())
    lease = Trial.acquire(tmp_path, time.time() + 900)
    try:
        assert state(lease)["api"] == 1
        with lease._db() as db:
            due = db.execute("SELECT next,next_mono FROM instagram_interval WHERE name='poll:100'").fetchone()
            assert due[0] >= wall + 300 and due[1] >= mono + 300
    finally:
        lease.release()


@pytest.mark.parametrize("name", ["comment", "heartbeat", "profile:100", "poll:100"])
def test_interval_is_durable_before_write(trial, name):
    interval = (name, 12)
    trial.charge("api", interval=interval)
    time.sleep(0.02)
    wall, mono = time.time(), time.monotonic()
    with trial.sending(trial.generation, interval=interval), closing(sqlite3.connect(trial.path)) as db:
        due = db.execute("SELECT next,next_mono FROM instagram_interval WHERE name=?", (name,)).fetchone()
        assert due[0] >= wall + 12 and due[1] >= mono + 12


@pytest.mark.parametrize("clock", ["wall", "mono"])
@pytest.mark.parametrize("deadline", ["record", "trial", "sync"])
def test_deadline_after_admission_checks(trial, monkeypatch, deadline, clock):
    from live_recorder_windows import instagram_trial as ledger

    if deadline == "record":
        trial.record("700")
    interval = ("comment", 3) if deadline == "sync" else None
    trial.charge("api", interval=interval)
    wall, mono = time.time(), time.monotonic()
    confirm = trial.confirm_admission

    def delayed():
        nonlocal wall, mono
        confirm()
        delay = {"record": 301, "trial": 601, "sync": 3}[deadline]
        if clock == "wall":
            wall += delay
        else:
            mono += delay

    with monkeypatch.context() as m:
        m.setattr(ledger, "time", SimpleNamespace(time=lambda: wall))
        m.setattr(ledger, "monotonic", lambda: mono)
        m.setattr(trial, "confirm_admission", delayed)
        with pytest.raises(ExternalHeld), trial.sending(trial.generation, interval=interval):
            pytest.fail("期限超過後に書込を受理")
    assert state(trial)["api"] == 1


def test_durable_interval_covers_final_check_and_settles_on_success(trial, monkeypatch):
    from live_recorder_windows import instagram_trial as ledger

    interval = ("poll:100", 300)
    trial.charge("api", interval=interval)
    wall, mono = time.time(), time.monotonic()
    confirm = trial.confirm_admission

    def delayed():
        nonlocal wall, mono
        wall += 0.5
        mono += 0.5
        confirm()

    monkeypatch.setattr(ledger, "time", SimpleNamespace(time=lambda: wall))
    monkeypatch.setattr(ledger, "monotonic", lambda: mono)
    monkeypatch.setattr(trial, "confirm_admission", delayed)
    with trial.sending(trial.generation, interval=interval), closing(sqlite3.connect(trial.path)) as db:
        due = db.execute("SELECT next,next_mono FROM instagram_interval WHERE name='poll:100'").fetchone()
        assert due[0] >= wall + 300 and due[1] >= mono + 300
    assert trial.interval_remaining("poll:100") == 300


def test_interval_commit_failure_before_write(trial):
    interval = ("comment", 3)
    trial.charge("api", interval=interval)
    with trial._db() as db:
        db.execute("""CREATE TRIGGER reject_interval BEFORE UPDATE ON instagram_interval
                      BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
    with pytest.raises(ExternalHeld), trial.sending(trial.generation, interval=interval):
        pytest.fail("台帳障害後に書込を受理")
    assert state(trial)["api"] == 1 and trial.interval_remaining("comment") > 0


@pytest.mark.parametrize("reason", ["lock", "expired", "cooldown", "clock", "limit"])
def test_local_dash_53_classifies_budget_hold(tmp_path, monkeypatch, reason):
    import io
    import logging

    from live_recorder_windows import external
    from live_recorder_windows.streamlink_child import _DashWarnings, sl_logger

    lock = tmp_path / "local.lock"
    budget = Budget(tmp_path / "budget.sqlite3", lock_path=lock)
    now = time.time()
    if reason == "cooldown":
        budget.cooldown("instagram", now + 300)
    if reason in {"clock", "limit"}:
        budget.reserve("instagram", maximum=1, seconds=86400, expires=now + 300)
    if reason == "clock":
        monkeypatch.setattr(external, "time", SimpleNamespace(time=lambda: now - 1, monotonic=time.monotonic))
    output = io.StringIO()
    logger = logging.Logger("synthetic")
    logger.addHandler(_DashWarnings(output))
    monkeypatch.setattr(sl_logger.root, "error", logger.error)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda *_a, **_kw: pytest.fail("保留中に送信"))
    exits = []
    adapter = DashAdapter(9900, "/700/", budget, 1, now - 1 if reason == "expired" else now + 300, abort=exits.append)
    with exclusive(lock, create=True) if reason == "lock" else nullcontext(), pytest.raises(ExternalHeld):
        adapter.send(requests.Request("GET", "http://127.0.0.1:9900/700/seg").prepare())
    assert exits == [53]
    assert output.getvalue().split()[-1] == "local_budget_" + reason


@pytest.mark.parametrize("clock", ["mono", "wall"])
def test_dash_socket_final_deadline(trial, monkeypatch, clock):
    from unittest.mock import Mock

    from live_recorder_windows import instagram_trial as ledger

    trial.record("700")
    child = Trial(trial.path, trial.generation)
    adapter = DashAdapter(9900, "/700/", None, 0, trial.expires, trial=child)
    conn = adapter.poolmanager.pool_classes_by_scheme["http"].ConnectionCls("127.0.0.1", 9900)
    conn.sock = Mock()

    def expire():
        now, mono = time.time(), time.monotonic()
        if clock == "wall":
            monkeypatch.setattr(ledger, "time", SimpleNamespace(time=lambda: now + 301))
        else:
            monkeypatch.setattr(ledger, "monotonic", lambda: mono + 301)
        return 3

    conn.sock.gettimeout.side_effect = expire
    with pytest.raises(ExternalHeld):
        conn.send(b"test")
    conn.sock.sendall.assert_not_called()
