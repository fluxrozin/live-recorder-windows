"""再試行予算・欠損記録・外部配信自動抑止の永続管理（要求§6.5.2・§6.5.3・§8.3）。"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import sqlalchemy as sa

from .database import broadcasts, collection_gaps, retry_budgets
from .logs import stored_reason


def budget_owner_key(mode: str, broadcast_id: int, session_id: str, job_kind: str) -> str:
    if mode == "auto":
        return f"auto:{broadcast_id}:{job_kind}"
    return f"instant:{session_id}:{job_kind}"


def reserve_attempt(
    engine, *, owner_key: str, job_kind: str, max_attempts: int, now: datetime | None = None,
) -> tuple[bool, str | None, str | None]:
    """ネットワーク接続・子起動前に短期取引で試行IDと予算を原子予約する。

    戻り値: (allowed, attempt_id, reason_if_denied)
    """
    current = now or datetime.now(UTC)
    now_iso = current.isoformat()
    attempt_id = uuid4().hex
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        row = connection.execute(
            sa.select(retry_budgets).where(retry_budgets.c.owner_key == owner_key)
        ).first()
        if row is None:
            connection.execute(retry_budgets.insert().values(
                owner_key=owner_key, job_kind=job_kind, max_attempts=max_attempts,
                initial_used=True, consumed=0, last_attempt_id=attempt_id,
                suppression_reason=None, next_allowed_at=None, updated_at=now_iso,
            ))
            return True, attempt_id, None
        if row.suppression_reason:
            return False, None, row.suppression_reason
        if row.next_allowed_at:
            allowed_at = datetime.fromisoformat(row.next_allowed_at)
            # Clock rollback safety: if updated_at is in the future, hold conservatively.
            updated_at = datetime.fromisoformat(row.updated_at)
            if current < allowed_at or updated_at > current + timedelta(seconds=60):
                return False, None, "backoff_waiting"
        if not row.initial_used:
            connection.execute(retry_budgets.update().where(retry_budgets.c.owner_key == owner_key).values(
                initial_used=True, last_attempt_id=attempt_id, next_allowed_at=None, updated_at=now_iso,
            ))
            return True, attempt_id, None
        if row.consumed >= row.max_attempts:
            connection.execute(retry_budgets.update().where(retry_budgets.c.owner_key == owner_key).values(
                suppression_reason="retry_exhausted", updated_at=now_iso,
            ))
            return False, None, "retry_exhausted"
        connection.execute(retry_budgets.update().where(retry_budgets.c.owner_key == owner_key).values(
            consumed=row.consumed + 1, last_attempt_id=attempt_id, next_allowed_at=None, updated_at=now_iso,
        ))
        return True, attempt_id, None


def record_backoff(
    engine, *, owner_key: str, delay_seconds: float, suppression_reason: str | None = None,
    now: datetime | None = None,
) -> None:
    current = now or datetime.now(UTC)
    next_at = (current + timedelta(seconds=max(0.0, delay_seconds))).isoformat() if delay_seconds > 0 else None
    with engine.begin() as connection:
        connection.execute(retry_budgets.update().where(retry_budgets.c.owner_key == owner_key).values(
            next_allowed_at=next_at, suppression_reason=suppression_reason, updated_at=current.isoformat(),
        ))


def get_budget(engine, owner_key: str) -> dict | None:
    with engine.connect() as connection:
        row = connection.execute(sa.select(retry_budgets).where(retry_budgets.c.owner_key == owner_key)).first()
    return dict(row._mapping) if row else None


def is_auto_recording_blocked(
    engine, broadcast_id: int, *, now: datetime | None = None, connection=None,
) -> tuple[bool, str | None]:
    """同一外部配信の自動録画が再試行予算枯渇またはバックオフ待機中かを判定する。"""
    owner_key = f"auto:{broadcast_id}:recording"
    current = now or datetime.now(UTC)
    with (engine.connect() if connection is None else nullcontext(connection)) as db:
        row = db.execute(
            sa.select(retry_budgets).where(retry_budgets.c.owner_key == owner_key)
        ).first()
    if row is None:
        return False, None
    if row.suppression_reason:
        return True, row.suppression_reason
    if row.next_allowed_at:
        allowed_at = datetime.fromisoformat(row.next_allowed_at)
        updated_at = datetime.fromisoformat(row.updated_at)
        if current < allowed_at or updated_at > current + timedelta(seconds=60):
            return True, "backoff_waiting"
    if row.initial_used and row.consumed >= row.max_attempts:
        return True, "retry_exhausted"
    return False, None


def suppress_broadcast_auto(engine, broadcast_id: int, reason: str = "manual_stop", connection=None) -> None:
    """外部配信単位の自動録画抑止を永続化する（設定変更・再起動後も維持）。

    呼び出し中の書込取引があればそれを使う。ファイルSQLiteで内側に別の begin() を開くと自己デッドロックする。
    """
    now = datetime.now(UTC).isoformat()
    statement = broadcasts.update().where(broadcasts.c.id == broadcast_id).values(
        auto_suppressed_at=now, auto_suppressed_reason=reason,
    )
    if reason != "manual_stop":
        statement = statement.where(sa.or_(
            broadcasts.c.auto_suppressed_reason.is_(None), broadcasts.c.auto_suppressed_reason != "manual_stop",
        ))
    if connection is not None:
        connection.execute(statement)
        return
    with engine.begin() as owned:
        owned.execute(statement)


def is_broadcast_auto_suppressed(engine, broadcast_id: int) -> tuple[bool, str | None]:
    with engine.connect() as connection:
        row = connection.execute(
            sa.select(broadcasts.c.auto_suppressed_at, broadcasts.c.auto_suppressed_reason)
            .where(broadcasts.c.id == broadcast_id)
        ).first()
    if row is None or row.auto_suppressed_at is None:
        return False, None
    return True, row.auto_suppressed_reason or "manual_stop"


def record_gap(
    engine, *, session_id: str, job_kind: str, gap_kind: str, reason: str,
    started_at: str | None = None, ended_at: str | None = None,
) -> None:
    """欠損・中断区間を追記する（後続成功で既存欠損を消さない）。"""
    with engine.begin() as connection:
        insert_gap(connection, session_id=session_id, job_kind=job_kind, gap_kind=gap_kind, reason=reason,
                   started_at=started_at, ended_at=ended_at)


def insert_gap(
    connection, *, session_id: str, job_kind: str, gap_kind: str, reason: str,
    started_at: str | None = None, ended_at: str | None = None,
) -> None:
    """`record_gap` と同じ追記を、呼び出し側の取引の中で行う。"""
    connection.execute(collection_gaps.insert().values(
        session_id=session_id, job_kind=job_kind, gap_kind=gap_kind, started_at=started_at, ended_at=ended_at,
        reason=stored_reason(reason), created_at=datetime.now(UTC).isoformat(),
    ))


def list_gaps(engine, session_id: str) -> list[dict]:
    with engine.connect() as connection:
        rows = connection.execute(
            sa.select(collection_gaps).where(collection_gaps.c.session_id == session_id)
            .order_by(collection_gaps.c.id.asc())
        ).all()
    return [dict(row._mapping) for row in rows]
