"""独立横断レビュー（f8c7dcd）指摘の修正に対する回帰試験。"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import sqlalchemy as sa

from live_recorder_windows import models
from live_recorder_windows.capture import Comment, save_comments
from live_recorder_windows.database import broadcasts, open_database, sessions
from live_recorder_windows.extended_ass_audio import agglomerative_cosine_clusters, l2_normalize
from live_recorder_windows.monitor import Broadcast
from live_recorder_windows.recorder import Active, Events, Recorder, Rejected
from live_recorder_windows.twitcasting import _HelperStop

_RUNTIME = {
    "recording_shutdown_timeout_seconds": 1, "comment_shutdown_timeout_seconds": 1,
    "force_stop_boundary_seconds": 1, "disable_scheduler": False,
}


def _recorder() -> Recorder:
    target = SimpleNamespace(dedicated=True, media_ready=lambda settings, recording: True)
    return Recorder(target, {"runtime": dict(_RUNTIME)}, None, Path("."), None, Events())


# --- X-1 停止中の新規受付 -------------------------------------------------------------------
def test_shutdown_closes_admission_for_instant_and_auto_and_reports_unreclaimed():
    recorder = _recorder()
    assert recorder.availability() == (True, "")
    release = threading.Event()
    item = Active("a" * 32, "fixture", "x", "instant", datetime.now(UTC), threading.Event())
    item.thread = threading.Thread(target=release.wait, daemon=True)
    item.thread.start()
    recorder.active[item.id] = item
    try:
        assert recorder.shutdown(0.05) == 1  # 期限内に回収できなかった数
    finally:
        release.set()
        item.thread.join(2)
    ok, reason = recorder.availability()
    assert not ok and "停止処理中" in reason
    with pytest.raises(Rejected) as refused:
        recorder.start_instant("https://www.tiktok.com/@someone/live", "r" * 16)
    assert refused.value.status == 409
    assert recorder.start_auto(Broadcast("tiktok", "someone", "s", "live"), 1) is None
    assert set(recorder.active) == {item.id}  # 停止後に新しい取得が増えない


def test_close_admission_blocks_before_shutdown_copy():
    recorder = _recorder()
    recorder.close_admission()
    assert not recorder.availability()[0]
    assert recorder.start_auto(Broadcast("tiktok", "someone", "s", "live"), 1) is None


# --- R-8 収束済みセッションへの後着コメント -------------------------------------------------
def _comment(event_id: str) -> Comment:
    return Comment(event_id, "hello", "u", datetime.now(UTC))


def test_save_comments_rejects_late_batch_after_convergence(tmp_path):
    engine = open_database(tmp_path / "db.sqlite3", 5000)
    try:
        now = datetime.now(UTC).isoformat()
        with engine.begin() as connection:
            bid = connection.execute(broadcasts.insert().values(
                platform="tiktok", external_id="s:1", account="a", title="t",
            )).inserted_primary_key[0]
            connection.execute(sessions.insert().values(id="s" * 32, broadcast_id=bid, started_at=now, recording_state="active", comment_state="active",
            ))
        assert save_comments(engine, "s" * 32, [_comment("1")]) == 1
        with engine.begin() as connection:
            connection.execute(sessions.update().values(ended_at=now, converged_at=now))
        assert save_comments(engine, "s" * 32, [_comment("2"), _comment("3")]) == 0
        with engine.connect() as connection:
            row = connection.execute(sa.select(sessions.c.comment_saved, sessions.c.comment_received)).one()
        assert (row.comment_saved, row.comment_received) == (1, 1)
    finally:
        engine.dispose()


# --- R-10 匿名番号補助の専用停止 -------------------------------------------------------------
def test_helper_stop_ends_independently_of_collection_stop():
    outer = threading.Event()
    local = threading.Event()
    stop = _HelperStop(outer, local)
    assert not stop.is_set()
    local.set()
    assert stop.is_set() and not outer.is_set()
    local2 = threading.Event()
    outer.set()
    assert _HelperStop(outer, local2).is_set()


# --- R-12 モデル取得の残骸 -------------------------------------------------------------------
def test_model_residue_cleanup_removes_only_matching_leftovers(tmp_path):
    manager = models.ModelManager(tmp_path, {"credentials": {}}, None, Events())
    name = next(iter(models.ALLOWED_MODELS))
    root = manager.models_dir
    root.mkdir(parents=True)
    (root / name).mkdir()
    partial = root / f".{name}.downloading-0123abcd"
    old = root / f".{name}.replaced-89abcdef"
    other = root / ".unrelated.downloading-0123abcd"
    keep_file = root / f".{name}.downloading-zzzzzzzz"
    for directory in (partial, old, other, keep_file):
        directory.mkdir()
        (directory / "x.bin").write_bytes(b"x")
    assert manager.cleanup_residue() == 2
    assert not partial.exists() and not old.exists()
    assert other.exists() and keep_file.exists() and (root / name).is_dir()


def test_model_residue_cleanup_restores_replaced_when_final_missing(tmp_path):
    manager = models.ModelManager(tmp_path, {"credentials": {}}, None, Events())
    name = next(iter(models.ALLOWED_MODELS))
    backup = manager.models_dir / f".{name}.replaced-89abcdef"
    backup.mkdir(parents=True)
    (backup / "model.bin").write_bytes(b"old")
    assert manager.cleanup_residue() == 1
    assert (manager.models_dir / name / "model.bin").read_bytes() == b"old"


# --- R-14 凝集クラスタリング ---------------------------------------------------------------
def _reference_clusters(embeddings: np.ndarray, threshold: float) -> list[list[int]]:
    """併合ごとに全類似度行列を再計算する従来方式（結果の基準）。"""
    n = embeddings.shape[0]
    normed = np.stack([l2_normalize(embeddings[i]) for i in range(n)])
    clusters = [[i] for i in range(n)]
    centroids = [normed[i] for i in range(n)]
    while len(clusters) > 1:
        mat = np.stack(centroids)
        sim = mat @ mat.T
        np.fill_diagonal(sim, -2.0)
        i, j = divmod(int(np.argmax(sim)), len(clusters))
        if float(sim[i, j]) < threshold:
            break
        if i > j:
            i, j = j, i
        clusters[i] = clusters[i] + clusters[j]
        centroids[i] = l2_normalize(np.mean(normed[clusters[i]], axis=0))
        clusters.pop(j)
        centroids.pop(j)
    clusters.sort(key=len, reverse=True)
    return clusters


@pytest.mark.parametrize("threshold", [0.5, 0.3])
def test_incremental_clustering_matches_full_recompute_and_is_faster(threshold):
    rng = np.random.default_rng(7)
    centers = rng.normal(size=(5, 48))
    data = centers[rng.integers(0, 5, 500)] + rng.normal(scale=0.6, size=(500, 48))
    started = time.perf_counter()
    expected = _reference_clusters(data, threshold)
    reference_s = time.perf_counter() - started
    started = time.perf_counter()
    actual = agglomerative_cosine_clusters(data, threshold)
    incremental_s = time.perf_counter() - started
    assert actual == expected
    assert incremental_s < reference_s
