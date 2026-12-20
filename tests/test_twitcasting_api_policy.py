"""ツイキャス公式API：許可枠・レート制限・配信終了判定・アクセス制限の扱い（外部通信なし）。"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from live_recorder_windows import twitcasting
from live_recorder_windows.capture import Broadcast
from live_recorder_windows.configuration import read_toml
from live_recorder_windows.external import Budget, ExternalHeld
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.twitcasting import (
    ApiResponse,
    LiveGrant,
    Restricted,
    TwitCasting,
    comment_collection_floor,
    parse_current_live,
    probe_current_live_response,
    probe_live,
)


def _movie(**over):
    base = {"id": "123456", "title": "配信", "is_live": True, "is_protected": False,
            "is_membership": False, "is_premier": False, "created": 1_767_225_600}
    return {"movie": {**base, **over}}


@pytest.fixture
def settings() -> dict:
    return read_toml(Path("config.toml"))[1]


def _adapter(tmp_path, settings, handler, *, requests=5) -> TwitCasting:
    grant = LiveGrant("loop_user", time.time() + 600, requests, 30, True)
    http = httpx.Client(base_url="https://apiv2.twitcasting.tv", transport=httpx.MockTransport(handler))
    settings["monitoring"]["twitcasting_min_gap_seconds"] = 0
    return TwitCasting(http, Budget(tmp_path / "b.sqlite3"), grant, settings)


def _ok(payload, **headers):
    return httpx.Response(200, json=payload, headers=headers)


@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize("expired", [False, True])
def test_comment_position_respects_shutdown(tmp_path, settings, monkeypatch, final, expired):
    import sqlalchemy as sa

    from live_recorder_windows.capture import Comment, _LinkedStop, save_comments
    from live_recorder_windows.database import broadcasts, comments, open_database, sessions

    engine = open_database(tmp_path / "comments.sqlite3", 1000)
    outer = threading.Event()
    linked = _LinkedStop(outer, threading.Event())
    adapter = _adapter(tmp_path, settings, lambda _: pytest.fail("unexpected request"))
    started = datetime.now(UTC)
    try:
        with engine.begin() as db:
            bid = db.execute(broadcasts.insert().values(platform="twitcasting", account="loop_user",
                                                       external_id="123456")).inserted_primary_key[0]
            db.execute(sessions.insert().values(id="s", broadcast_id=bid, started_at=started.isoformat(),
                                                recording_state="active", comment_state="active", comment_cursor="12"))
        if final:
            outer.end_reason = "manual_stop"
            outer.set()

        def page(movie, save, *args):
            save([Comment("13", "saved", "test", started, started, is_anonymous=True)])
            outer.comment_shutdown_deadline = time.monotonic() + 5
            return "13", True, None

        @sa.event.listens_for(engine, "after_cursor_execute")
        def shorten(conn, cursor, sql, *args):
            if expired and sql.startswith(("UPDATE sessions SET comment_cursor", "UPDATE comments SET anonymous_number")):
                outer.comment_shutdown_deadline = time.monotonic()

        monkeypatch.setattr(adapter, "_broadcast_ended", lambda *a, **kw: False)
        monkeypatch.setattr(adapter, "_comment_pages", page)
        try:
            adapter.collect(_movie_b(), lambda events: save_comments(engine, "s", events, stop=outer),
                            started, time.monotonic()+10, linked, engine=engine, session_id="s")
        except TimeoutError:
            assert expired
        outer.comment_shutdown_deadline = time.monotonic() + 5
        helper = twitcasting._HelperStop(linked, threading.Event())
        if expired:
            with pytest.raises(TimeoutError):
                twitcasting.apply_anonymous_number(engine, "s", "13", 99, helper)
        else:
            assert twitcasting.apply_anonymous_number(engine, "s", "13", 99, helper) == 1
        with engine.connect() as db:
            assert db.execute(sa.select(comments.c.event_id, comments.c.anonymous_number)).one() == (
                "13", None if expired else 99)
            assert db.execute(sa.select(sessions.c.comment_saved, sessions.c.comment_cursor)).one() == (
                1, "12" if expired else "13")
    finally:
        engine.dispose()


@pytest.mark.parametrize("reason", ["manual_stop", "broadcast_ended"])
@pytest.mark.parametrize("when", ["before", "during_gap"])
def test_no_final_request_after_shutdown(tmp_path, settings, monkeypatch, reason, when):
    from live_recorder_windows.capture import _LinkedStop

    adapter = _adapter(tmp_path, settings, lambda _: pytest.fail("request after shutdown"))
    outer = threading.Event()
    outer.end_reason = reason
    outer.set()
    local = threading.Event()
    local.set()

    def shutdown(*args):
        outer.comment_shutdown_deadline = time.monotonic() - 1

    if when == "before":
        shutdown()
    else:
        monkeypatch.setattr(twitcasting, "wait_twitcasting_api_gap", shutdown)
    adapter.collect(_movie_b(), lambda _: 0, datetime.now(UTC), time.monotonic()+10, _LinkedStop(outer, local))
    assert hasattr(outer, "comment_shutdown_deadline")


# ---------------------------------------------------------------- 応答の解釈


@pytest.mark.parametrize("phase", ["reserve", "resolve", "receive", "save"])
def test_anonymous_helper_stops_before_next_step(settings, monkeypatch, phase):
    stop = threading.Event()
    steps = []

    def step(name):
        steps.append(name)
        if name == phase:
            stop.set()

    class Ledger:
        def reserve(self, *args, **kwargs):
            step("reserve")

    class Connection:
        async def __aenter__(self):
            step("connect")
            return self

        async def __aexit__(self, *args):
            pass

        async def recv(self):
            step("receive")
            if steps.count("receive") > 1:
                raise RuntimeError("unexpected retry")
            return [{"id": 1, "isAnonymous": True, "author": {"name": "匿名コメント#42"}}] * 2

    def resolve(_):
        step("resolve")
        return "local"

    monkeypatch.setattr(twitcasting, "apply_anonymous_number", lambda *_: step("save"))
    twitcasting.run_anonymous_ws_helper(None, "s", "1", None, settings, stop, budget=Ledger(),
                                        resolve_fn=resolve, connect_fn=lambda _: Connection(), max_attempts=0)
    order = ["reserve", "resolve", "connect", "receive", "save"]
    assert steps == order[:order.index(phase) + 1]
    assert not any(t.name == "tc-anon" for t in threading.enumerate())


def test_current_live_parsing_accepts_only_confirmed_public_live():
    b = parse_current_live("loop_user", _movie())
    assert (b.platform, b.account, b.external_id, b.title) == ("twitcasting", "loop_user", "123456", "配信")
    assert b.platform_started_at == datetime.fromtimestamp(1_767_225_600, UTC).isoformat()
    assert parse_current_live("u", _movie(created=None, title=5)).platform_started_at is None
    with pytest.raises(ExternalHeld, match="形式"):
        parse_current_live("u", {"movie": "x"})
    with pytest.raises(ExternalHeld, match="配信中"):
        parse_current_live("u", _movie(is_live=False))
    with pytest.raises(ExternalHeld, match="Movie ID"):
        parse_current_live("u", _movie(id="0123"))


@pytest.mark.parametrize("flag", ["is_protected", "is_membership", "is_premier"])
def test_protected_streams_are_restricted_and_never_recorded(flag):
    with pytest.raises(Restricted):
        parse_current_live("u", _movie(**{flag: True}))
    with pytest.raises(ExternalHeld, match="アクセス可否") as caught:
        parse_current_live("u", _movie(**{flag: None}))
    assert not isinstance(caught.value, Restricted)  # 不明は制限と断定せず保留


@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (429, None, ("UNKNOWN", "rate_limited_429")),
        (503, None, ("ERROR", "http_503")),
        (404, {"error": {"code": 404, "message": "Not Found"}}, ("OFFLINE", "official_404_not_live")),
        (404, {"error": {"code": 404, "message": "forbidden"}}, ("UNKNOWN", "http_404_unconfirmed")),
        (404, None, ("UNKNOWN", "http_404_unconfirmed")),  # 単なる404は終了根拠にしない
        (401, {}, ("UNKNOWN", "http_401")),
        (200, [], ("UNKNOWN", "http_200")),
        (200, {}, ("UNKNOWN", "missing_movie")),
        (200, _movie(is_live=False), ("OFFLINE", "is_live_false")),
        (200, _movie(is_protected=True), ("RESTRICTED", "アクセス制限を確認しました")),
        (200, _movie(id="bad"), ("UNKNOWN", "Movie IDが不明です")),
    ],
)
def test_live_decision_table(status, payload, expected):
    kind, broadcast, reason = probe_current_live_response("u", status, payload)
    assert (kind, reason) == expected and broadcast is None
    live = probe_current_live_response("u", 200, _movie())
    assert live[0] == "LIVE" and live[1].external_id == "123456"


def test_comment_floor_uses_platform_start_only_for_auto_recording():
    acquired = datetime(2026, 1, 1, 12, tzinfo=UTC)
    assert comment_collection_floor("instant", acquired, "2026-01-01T11:00:00+00:00") == acquired
    assert comment_collection_floor("auto", acquired, None) == acquired
    assert comment_collection_floor("auto", acquired, "garbage") == acquired
    assert comment_collection_floor("auto", acquired, "2026-01-01T09:00:00+09:00") == datetime(2026, 1, 1, tzinfo=UTC)
    assert comment_collection_floor("auto", acquired, "2026-01-01T10:00:00") == datetime(2026, 1, 1, 10, tzinfo=UTC)


# ---------------------------------------------------------------- HTTP境界


def test_request_budget_and_deadline_are_enforced_per_grant(tmp_path, settings):
    adapter = _adapter(tmp_path, settings, lambda r: _ok(_movie()), requests=2)
    deadline = time.monotonic() + 30
    assert adapter.current(deadline).external_id == "123456"
    adapter.current(deadline)
    with pytest.raises(ExternalHeld, match="上限"):
        adapter.current(deadline)
    assert adapter.requests == 2
    fresh = _adapter(tmp_path, settings, lambda r: _ok(_movie()))
    with pytest.raises(ExternalHeld, match="上限または期限"):
        fresh.current(time.monotonic() - 1)
    assert fresh.requests == 0  # 期限切れでは通信しない


def test_expired_grant_makes_no_request(tmp_path, settings):
    seen = []
    adapter = _adapter(tmp_path, settings, lambda r: seen.append(r) or _ok(_movie()))
    adapter.grant = LiveGrant("loop_user", time.time() - 1, 5, 30, True)
    with pytest.raises(ExternalHeld):
        adapter.current(time.monotonic() + 30)
    assert seen == []


def test_account_is_quoted_into_the_request_path(tmp_path, settings):
    seen = []
    adapter = _adapter(tmp_path, settings, lambda r: seen.append(str(r.url)) or _ok(_movie()))
    adapter.grant = LiveGrant("c:tw123/../x", time.time() + 600, 5, 30, True)
    adapter.current(time.monotonic() + 30)
    assert seen[0].endswith("/users/c%3Atw123%2F..%2Fx/current_live")


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(401), "認証"),
        (httpx.Response(403), "アクセス制限"),
        (httpx.Response(200, content=b"<html>", headers={"Content-Type": "text/html"}), "応答形式"),
        (httpx.Response(200, content=b"{}" + b" " * 1_000_001, headers={"Content-Type": "application/json"}), "応答形式"),
    ],
)
def test_authentication_restriction_and_malformed_bodies_are_held(tmp_path, settings, response, message):
    adapter = _adapter(tmp_path, settings, lambda r: response)
    with pytest.raises(ExternalHeld, match=message):
        adapter.current(time.monotonic() + 30)


def test_non_success_status_keeps_the_status_and_json_payload(tmp_path, settings):
    adapter = _adapter(tmp_path, settings, lambda r: httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}}))
    with pytest.raises(ApiResponse) as caught:
        adapter.current(time.monotonic() + 30)
    assert caught.value.status == 404 and caught.value.payload["error"]["code"] == 404
    broken = _adapter(tmp_path, settings, lambda r: httpx.Response(404, content=b"not json"))
    with pytest.raises(ApiResponse) as caught:
        broken.current(time.monotonic() + 30)
    assert caught.value.payload is None
    assert ApiResponse(500, [1]).payload is None


@pytest.mark.parametrize(
    "headers",
    [{"X-RateLimit-Remaining": "0"}, {"X-RateLimit-Remaining": "2"}],
)
def test_low_rate_limit_headroom_starts_a_shared_cooldown(tmp_path, settings, headers):
    adapter = _adapter(tmp_path, settings, lambda r: _ok(_movie(), **headers))
    adapter.current(time.monotonic() + 30)
    with pytest.raises(ExternalHeld, match="待機中") as caught:
        adapter.budget.reserve(twitcasting.API_SCOPE, maximum=60, seconds=60, expires=time.time() + 600)
    assert caught.value.transient is True


def test_plenty_of_rate_limit_headroom_does_not_cool_down(tmp_path, settings):
    adapter = _adapter(tmp_path, settings, lambda r: _ok(_movie(), **{"X-RateLimit-Remaining": "50"}))
    adapter.current(time.monotonic() + 30)
    adapter.budget.reserve(twitcasting.API_SCOPE, maximum=60, seconds=60, expires=time.time() + 600)


def test_429_with_retry_after_extends_the_cooldown(tmp_path, settings):
    adapter = _adapter(tmp_path, settings, lambda r: httpx.Response(429, headers={"Retry-After": "300"}))
    with pytest.raises(ApiResponse):
        adapter.current(time.monotonic() + 30)
    with pytest.raises(ExternalHeld) as caught:
        adapter.budget.reserve(twitcasting.API_SCOPE, maximum=60, seconds=60, expires=time.time() + 600)
    assert "残り約" in str(caught.value) and int("".join(c for c in str(caught.value).split("残り約")[1] if c.isdigit())) > 120


def test_untrusted_rate_limit_headers_are_ignored_when_malformed(tmp_path, settings):
    handler = lambda r: httpx.Response(429, headers={"Retry-After": "9x9", "X-RateLimit-Reset": "abc"})  # noqa: E731
    adapter = _adapter(tmp_path, settings, handler)
    with pytest.raises(ApiResponse):
        adapter.current(time.monotonic() + 30)
    with pytest.raises(ExternalHeld) as caught:
        adapter.budget.reserve(twitcasting.API_SCOPE, maximum=60, seconds=60, expires=time.time() + 600)
    seconds = int("".join(c for c in str(caught.value).split("残り約")[1] if c.isdigit()))
    assert 50 <= seconds <= 61  # 既定の窓だけ待機する


# ---------------------------------------------------------------- 配信継続・終了の判定


def _movie_b(external_id="123456") -> Broadcast:
    return Broadcast("twitcasting", "loop_user", external_id, "t")


def _stub(adapter, outcome):
    def current(_deadline):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    adapter.current = current
    return adapter


def test_cancelled_progress_probe_does_not_send_after_rate_wait(tmp_path, settings, monkeypatch):
    cancel = threading.Event()
    adapter = _adapter(tmp_path, settings, lambda r: pytest.fail("取り消した照合で通信"))
    monkeypatch.setattr(twitcasting, "wait_twitcasting_api_gap", lambda gap: cancel.set())
    assert adapter.same_live(_movie_b(), time.monotonic() + 5, cancel=cancel) is None


def test_same_live_is_conservative_about_declaring_an_end(tmp_path, settings):
    adapter = _adapter(tmp_path, settings, lambda r: _ok(_movie()))
    deadline = time.monotonic() + 30
    assert _stub(adapter, _movie_b("1")).same_live(_movie_b("1"), deadline) is True
    assert _stub(adapter, _movie_b("2")).same_live(_movie_b("1"), deadline) is False  # 別配信
    assert _stub(adapter, ExternalHeld("対象が配信中であることを確認できません")).same_live(_movie_b(), deadline) is False
    assert _stub(adapter, ExternalHeld("timeout")).same_live(_movie_b(), deadline) is None
    for held in (ExternalHeld("busy", transient=True), ApiResponse(429, None)):
        with pytest.raises(ExternalHeld) as exc:
            _stub(adapter, held).same_live(_movie_b(), deadline)
        assert exc.value.transient
    assert _stub(adapter, ApiResponse(500, None)).same_live(_movie_b(), deadline) is None
    assert _stub(adapter, ApiResponse(404, None)).same_live(_movie_b(), deadline) is None  # 404だけでは断定しない
    official = {"error": {"code": 404, "message": "Not Found"}}
    assert _stub(adapter, ApiResponse(404, official)).same_live(_movie_b(), deadline) is False
    with pytest.raises(Restricted):
        _stub(adapter, Restricted("x")).same_live(_movie_b(), deadline)


def test_broadcast_ended_distinguishes_end_continuation_and_unknown(tmp_path, settings):
    adapter = _adapter(tmp_path, settings, lambda r: _ok(_movie()))
    deadline = time.monotonic() + 30
    assert _stub(adapter, _movie_b("1"))._broadcast_ended(_movie_b("1"), deadline) is False
    assert _stub(adapter, _movie_b("2"))._broadcast_ended(_movie_b("1"), deadline) is True
    assert _stub(adapter, ExternalHeld("対象が配信中であることを確認できません"))._broadcast_ended(_movie_b(), deadline) is True
    official = {"error": {"code": 404, "message": "Not Found"}}
    assert _stub(adapter, ApiResponse(404, official))._broadcast_ended(_movie_b(), deadline) is True
    assert _stub(adapter, ApiResponse(404, None))._broadcast_ended(_movie_b(), deadline) is None
    with pytest.raises(ApiResponse):
        _stub(adapter, ApiResponse(500, None))._broadcast_ended(_movie_b(), deadline)
    with pytest.raises(ExternalHeld):
        _stub(adapter, ExternalHeld("network"))._broadcast_ended(_movie_b(), deadline)
    with pytest.raises(Restricted):
        _stub(adapter, Restricted("x"))._broadcast_ended(_movie_b(), deadline)


# ---------------------------------------------------------------- 実通信試験の許可ゲート


@pytest.fixture
def dedicated(tmp_path) -> Target:
    root = tmp_path.resolve() / "inst"
    prepare_dedicated(Path.cwd(), root, 18999)
    return Target.resolve(root)


def _grant(**over) -> LiveGrant:
    values = {"account": "loop_user", "expires": time.time() + 3600, "api_requests": 5, "duration": 30,
              "shared_budget_confirmed": True, **over}
    return LiveGrant(**values)


@pytest.mark.parametrize(
    "grant",
    [
        _grant(shared_budget_confirmed=False),
        _grant(expires=float("inf")),
        _grant(expires=float("nan")),
        _grant(api_requests=0),
        _grant(api_requests=twitcasting.API_LIMIT + 1),
        _grant(duration=4),
        _grant(duration=twitcasting.API_WINDOW_SECONDS + 1),
        _grant(expires=time.time() + 10, duration=30),  # 期間が許可期限を超える
        "not-a-grant",
    ],
)
def test_live_probe_refuses_incomplete_or_overbroad_grants_without_any_io(dedicated, grant, monkeypatch):
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: pytest.fail("network client must not be created"))
    with pytest.raises(ExternalHeld, match="許可"):
        probe_live(dedicated, grant)


def test_live_probe_refuses_a_non_dedicated_target(dedicated):
    import dataclasses

    target = dataclasses.replace(dedicated, dedicated=False)
    assert not target.dedicated
    with pytest.raises(ExternalHeld, match="許可"):
        probe_live(target, _grant())


def test_live_probe_validates_the_account_and_requires_a_stopped_isolated_target(dedicated, monkeypatch):
    with pytest.raises(ExternalHeld, match="アカウント"):
        probe_live(dedicated, _grant(account="bad id"))
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: pytest.fail("network client must not be created"))
    monkeypatch.setattr(Target, "media_ready", lambda *_a: False)
    with pytest.raises(ExternalHeld, match="停止確認"):
        probe_live(dedicated, _grant())
