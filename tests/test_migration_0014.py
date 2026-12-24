"""0013 → 0014 の移行（batch recreate の経路）。生のDDLで本物の0013スキーマと既存行を作り、行・制約・indexを保ったまま上げる。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import sqlalchemy as sa

from live_recorder_windows.database import SCHEMA_REVISION, open_database

SCHEMA_0013 = Path(__file__).with_name("schema_0013.sql")
TABLES = ("streamers", "broadcasts", "sessions", "segments", "comments", "collection_gaps",
          "speaker_profiles", "speaker_profile_samples")


def _insert(raw: sqlite3.Connection, table: str, **given) -> None:
    """NOT NULL で既定値の無い列は、型に応じた合成値で埋める。"""
    values = dict(given)
    for _cid, name, kind, notnull, default, pk in raw.execute(f"PRAGMA table_info({table})").fetchall():
        if name in values or default is not None or not notnull:
            continue
        if pk and "INT" in kind.upper():
            continue
        values[name] = b"\x00" * 8 if kind.upper() == "BLOB" else (1 if kind.upper() in ("INTEGER", "FLOAT", "BOOLEAN") else "x")
    raw.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' * len(values))})", list(values.values()))


def _legacy_db(path: Path) -> None:
    with closing(sqlite3.connect(path)) as raw:
        raw.executescript(SCHEMA_0013.read_text(encoding="utf-8"))
        raw.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        raw.execute("INSERT INTO alembic_version VALUES ('0013')")
        _insert(raw, "streamers", platform="twitcasting", normalized_id="acc", display_name="配信者")
        _insert(raw, "broadcasts", platform="twitcasting", external_id="b1", account="acc", title="t", streamer_id=1)
        _insert(raw, "speaker_profiles", id="p" * 32, name="配信者A")
        for n in (1, 2):
            session = f"{n}" * 32
            _insert(raw, "sessions", id=session, broadcast_id=1, started_at=f"2026-12-0{n}T00:00:00+00:00",
                    recording_state="valid", comment_state="complete")
            _insert(raw, "segments", id=f"g{n}" * 16, session_id=session, state="valid", segment_no=1,
                    temporary_path=f"C:/rec/{n}.part", path=f"C:/rec/{n}.mp4")
            _insert(raw, "comments", session_id=session, event_id="e1", received_at="2026-12-01T00:00:01+00:00",
                    author="a", body=f"こんにちは{n}")
            _insert(raw, "collection_gaps", session_id=session)
        # 声のサンプルは出典の区間を値で参照する（移行で値が変わらないこと）
        _insert(raw, "speaker_profile_samples", id="a" * 32, profile_id="p" * 32, embedding=b"\x01\x02\x03",
                source_session_id="1" * 32, source_segment_id="g1" * 16, source_segment_no=1)
        raw.commit()


def _state(path: Path) -> dict:
    with closing(sqlite3.connect(path)) as raw:
        raw.row_factory = sqlite3.Row
        rows = {table: [dict(row) for row in raw.execute(f"SELECT * FROM {table} ORDER BY 1")] for table in TABLES}
        shape = {}
        for table in TABLES:
            indexes = set()
            for _seq, name, unique, _origin, _partial in raw.execute(f"PRAGMA index_list({table})").fetchall():
                columns = tuple(row[2] for row in raw.execute(f"PRAGMA index_info({name})"))
                indexes.add((unique, columns))
            shape[table] = indexes
        return {"rows": rows, "indexes": shape}


def _nullable(path: Path, table: str) -> dict[str, bool]:
    with closing(sqlite3.connect(path)) as raw:
        return {row[1]: not row[3] for row in raw.execute(f"PRAGMA table_info({table})")}


def test_real_0013_schema_upgrades_through_batch_recreate(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    _legacy_db(path)
    # 本物の0013の形：broadcast_id と temporary_path は NOT NULL、新しい列は無い
    assert _nullable(path, "sessions")["broadcast_id"] is False and "origin" not in _nullable(path, "sessions")
    assert _nullable(path, "segments")["temporary_path"] is False
    before = _state(path)
    engine = open_database(path, 5000)
    try:
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == SCHEMA_REVISION
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        engine.dispose()
    sessions = _nullable(path, "sessions")
    assert sessions["broadcast_id"] is True  # NOT NULL を外した
    assert {"origin", "storage_mode", "speaker_profile_id", "started_at_known", "source_path", "external_title"} <= set(sessions)
    assert _nullable(path, "segments")["temporary_path"] is True
    after = _state(path)
    for table in TABLES:
        assert len(after["rows"][table]) == len(before["rows"][table]) > 0, table
        for old, new in zip(before["rows"][table], after["rows"][table], strict=True):
            assert {key: new[key] for key in old} == old, table  # 既存の列の値は変わらない
        assert before["indexes"][table] <= after["indexes"][table], table  # 一意制約・indexは失われない
    assert after["rows"]["sessions"][0]["origin"] == "recording" and after["rows"]["sessions"][0]["started_at_known"] == 1
    assert (0, ("origin",)) in after["indexes"]["sessions"]
    assert any(unique and columns == ("session_id", "segment_no") for unique, columns in after["indexes"]["segments"])
    assert any(unique and columns == ("session_id", "event_id") for unique, columns in after["indexes"]["comments"])
    # もう一度開いても何も変わらない（冪等）
    open_database(path, 5000).dispose()
    assert _state(path) == after


def test_shared_schema_matches_real_migration(tmp_path):
    """conftest が2回目以降の新規DBへ写すスキーマは、移行を順に実行した結果と同じである。"""
    from alembic import command
    from alembic.config import Config

    from live_recorder_windows import database

    config = Config()
    config.set_main_option("script_location", str(Path(database.__file__).with_name("migrations")))
    real = sa.create_engine(f"sqlite:///{(tmp_path / 'real.sqlite3').as_posix()}")
    with real.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    real.dispose()
    for name in ("first", "copied"):
        open_database(tmp_path / f"{name}.sqlite3", 5000).dispose()

    def contents(name):
        with closing(sqlite3.connect(tmp_path / f"{name}.sqlite3")) as raw:
            tables = [row[0] for row in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            return (raw.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall(),
                    raw.execute("PRAGMA user_version").fetchone(),
                    {table: raw.execute(f'SELECT * FROM "{table}"').fetchall() for table in tables})

    expected = contents("real")
    assert expected[2]["alembic_version"] == [(SCHEMA_REVISION,)]
    assert contents("first") == expected and contents("copied") == expected
