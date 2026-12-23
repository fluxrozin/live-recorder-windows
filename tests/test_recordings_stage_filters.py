"""録画一覧の工程ごとの絞り込み、適用中の条件、見出しの件数（UI§11.4、2026-12-24）。専用の架空データだけを使う。"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_recorder_windows.database import broadcasts, collection_gaps, comments, open_database, segments, sessions
from live_recorder_windows.runtime import Target, prepare_dedicated
from live_recorder_windows.server import Service
from live_recorder_windows.webui import stage_filters

REPO = Path(__file__).resolve().parents[1]
HOST = "http://127.0.0.1:18097"
BASE = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _seg(state="valid", speech="completed", ass="completed", kind="extended", srt="valid", export="valid", **extra):
    return {"state": state, "speech_state": speech, "ass_state": ass, "ass_kind": kind, "srt_state": srt,
            "speech_export_state": export, **extra}


# 名前: (コメント状態, コメント件数, 区間, セッションの追加列)
CASES = {
    "done_ext": ("complete", 1, [_seg()], {}),
    "done_mixed": ("complete", 1, [_seg(), _seg(kind="standard", speech="empty")], {}),
    "done_nokind": ("complete", 0, [_seg(kind=None, srt="none", export="none")], {}),
    "failed_part": ("complete", 0, [_seg(), _seg(speech="failed", ass="blocked", kind="standard", srt="unexported")], {}),
    "regen": ("complete", 0, [_seg(kind="standard", ass_needs_regen=True)], {}),
    "silent": ("empty", 0, [_seg(speech="empty", ass="empty", kind=None, srt="none", export="none")], {}),
    "fresh": ("active", 1, [_seg(speech=None, ass=None, kind=None, srt=None, export=None)], {}),
    "no_video": ("complete", 1, [], {}),
    "held": ("failed", 0, [_seg(state="held")], {"recording_state": "held"}),
}


def _sid(name: str) -> str:
    return f"{list(CASES).index(name) + 1:032x}"


def _insert(conn, name: str, index: int, comment_state: str, count: int, parts: list, extra: dict, sid: str) -> None:
    start = BASE - timedelta(hours=index + 1)
    bid = conn.execute(broadcasts.insert().values(
        platform="tiktok", external_id=f"x{sid}", account="fixture", title=f"架空 {name}",
    )).inserted_primary_key[0]
    conn.execute(sessions.insert().values(**{
        "id": sid, "broadcast_id": bid, "started_at": start.isoformat(), "ended_at": (start + timedelta(minutes=30)).isoformat(),
        "recording_state": "valid", "comment_state": comment_state, "mode": "auto" if index % 2 else "instant", **extra,
    }))
    for no, part in enumerate(parts, start=1):
        conn.execute(segments.insert().values(
            id=f"{sid}_{no:032x}", session_id=sid, segment_no=no, temporary_path=f"{sid}-{no}.part",
            started_at=start.isoformat(), duration_ms=600_000, **part,
        ))
    for n in range(count):
        conn.execute(comments.insert().values(
            session_id=sid, event_id=f"e{n}", posted_at=start.isoformat(), received_at=start.isoformat(),
            author="a", body="b", saved_at=start.isoformat(),
        ))


@pytest.fixture
def library(tmp_path):
    root = tmp_path.resolve() / "stage-filters"
    prepare_dedicated(REPO, root, 18097)
    target = Target(root=root, config=root / ".local-checks/config.toml", control=root / ".local-checks/control", dedicated=True)
    _, settings = target.load()
    data, state, rec = target.directories(settings)
    for folder in (data, state, rec):
        folder.mkdir(parents=True, exist_ok=True)
    engine = open_database(data / "live-recorder.sqlite3", 5000)
    service = Service(target, settings, engine, True, rec, data_dir=data, state_dir=state, allow_external=False)
    yield engine, TestClient(service.app, base_url=HOST)
    engine.dispose()


def _seed(engine) -> None:
    with engine.begin() as conn:
        for index, (name, case) in enumerate(CASES.items()):
            _insert(conn, name, index, *case, _sid(name))
        conn.execute(collection_gaps.insert().values(
            session_id=_sid("done_nokind"), job_kind="comment", gap_kind="confirmed", reason="comment_reconnect",
            created_at=BASE.isoformat(),
        ))


def _found(client, query: str) -> set[str]:
    response = client.get(f"/recordings?page_size=200&{query}")
    assert response.status_code == 200, (query, response.text[:300])
    return {name for name in CASES if f'id="recording-{_sid(name)}"' in response.text}


@pytest.mark.parametrize(("query", "expected"), [
    ("video=saved", {"done_ext", "done_mixed", "done_nokind", "failed_part", "regen", "silent", "fresh"}),
    ("video=none", set()),
    ("video=comment_only", {"no_video"}),
    ("video=held", {"held"}),
    ("comment=recorded", {"done_ext", "done_mixed", "no_video"}),
    ("comment=empty", {"failed_part", "regen", "silent"}),
    ("comment=partial", {"done_nokind"}),
    ("comment=active", {"fresh"}),
    ("comment=failed", {"held"}),
    ("speech=recorded", {"done_ext", "done_mixed", "done_nokind", "regen"}),
    ("speech=empty", {"silent"}),
    ("speech=failed", {"failed_part"}),
    ("speech=none", {"fresh"}),
    ("ass=completed_extended", {"done_ext", "done_mixed"}),
    ("ass=completed_standard", {"done_mixed"}),
    ("ass=completed", {"done_nokind"}),
    ("ass=blocked_standard", {"failed_part"}),
    ("ass=blocked_extended", set()),
    ("ass=needs_regen_standard", {"regen"}),
    ("ass=empty", {"silent"}),
    ("ass=none", {"fresh"}),
    ("srt=done", {"done_ext", "done_mixed", "regen"}),
    ("srt=none", {"done_nokind", "silent"}),
    ("srt=unexported", {"failed_part", "fresh"}),
    # 複数の工程は AND。旧条件（mode・need・quality・state）とも組み合わせられる。
    ("speech=recorded&ass=completed_extended", {"done_ext", "done_mixed"}),
    ("speech=failed&ass=completed_extended", set()),
    ("speech=recorded&mode=auto", {"done_mixed"}),
    ("need=attention&speech=failed", {"failed_part"}),
    ("need=active&speech=recorded", set()),
    ("quality=comment&comment=partial", {"done_nokind"}),
    ("state=held&video=held", {"held"}),
])
def test_stage_filters_match_list_states(library, query, expected):
    engine, client = library
    _seed(engine)
    assert _found(client, query) == expected


def test_stage_options_counts_applied_chips_and_invalid_values(library):
    engine, client = library
    _seed(engine)
    page = client.get("/recordings").text
    ass = re.search(r'<select class="sel" name="ass">(.*?)</select>', page, re.S).group(1)
    assert '<option value="completed_extended">完了（拡張） 2</option>' in ass
    assert '<option value="blocked_standard">保留（標準） 1</option>' in ass
    assert "blocked_extended" not in ass  # 0件の状態は出さない
    assert '<option value="active">問題あり' not in page
    # 選んだ値は0件でも残し、ほかの工程の件数は選んだ条件で絞る
    page = client.get("/recordings?speech=failed&ass=completed_extended&need=active&mode=auto").text
    assert '<option value="completed_extended" selected>完了（拡張） 0</option>' in page
    chips = re.search(r'<ul class="applied".*?</ul>', page, re.S).group(0)
    assert re.findall(r'aria-label="([^"]+)を解除"', chips) == [
        "表示：処理中", "文字起こし：失敗", "ASS：完了（拡張）", "録画方式：自動"]
    removed = html.unescape(re.search(r'href="([^"]+)" aria-label="文字起こし：失敗を解除"', chips).group(1))
    assert "speech=" not in removed and "ass=completed_extended" in removed and "mode=auto" in removed
    # 画面に無い旧条件も表示し、ほかの条件を変えても送り直す
    page = client.get("/recordings?quality=subtitle&state=valid").text
    assert '<input type="hidden" name="quality" value="subtitle">' in page
    assert '<input type="hidden" name="state" value="valid">' in page
    assert 'aria-label="字幕の問題ありを解除"' in page and 'aria-label="録画の状態：保存済みを解除"' in page
    for stage, _ in stage_filters.STAGES:
        assert client.get(f"/recordings?{stage}=bogus").status_code == 422
        assert client.get(f"/partials/recordings?{stage}=bogus").status_code == 422


def test_heading_counts_and_paging_keep_stage_conditions(library):
    engine, client = library
    _seed(engine)
    with engine.begin() as conn:
        for n in range(60):
            _insert(conn, "extra", 20 + n, "complete", 0, [_seg()], {}, f"{100 + n:032x}")
    page = client.get("/recordings?speech=recorded&page_size=50").text
    head = re.search(r'id="rec-head">(.*?)</p>', page, re.S).group(1)
    assert '<span data-head-total>64件</span>' in head
    assert 'href="/recordings?need=attention&amp;speech=recorded" data-count-key="attention">問題あり<em class="num">' in head
    assert 'href="/recordings?speech=recorded&amp;page=2&amp;page_size=50"' in page
    assert 'data-src="/partials/recordings?speech=recorded&amp;page=1&amp;page_size=50"' in page
    partial = client.get("/partials/recordings?speech=recorded&page=2&page_size=50").text
    assert partial.count('id="recording-') == 14 and 'data-head="64件"' in partial
