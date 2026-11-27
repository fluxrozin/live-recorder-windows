import math
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .files import checked_local_path
from .runtime import Busy, exclusive


class ExternalHeld(RuntimeError):
    pass


class Budget:
    """Durable pre-charge shared across targets and business-database restores."""

    def __init__(self, path: Path, *, lock_path: Path | None = None):
        self.path = checked_local_path(path)
        self.lock_path = checked_local_path(lock_path) if lock_path else None

    @contextmanager
    def _locked(self):
        if self.lock_path is None:
            yield
            return
        deadline = time.monotonic() + 2.0
        while True:
            try:
                with exclusive(self.lock_path, create=True):
                    yield
                    return
            except Busy:
                if time.monotonic() >= deadline:
                    raise ExternalHeld("共有外部通信ロックが競合しています") from None
                time.sleep(0.025)

    def reserve(self, scope: str, *, maximum: int, seconds: float, expires: float) -> None:
        with self._locked(), closing(sqlite3.connect(self.path, timeout=5.0)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE IF NOT EXISTS consumption(scope TEXT, attempted REAL)")
            db.execute("CREATE INDEX IF NOT EXISTS consumption_window ON consumption(scope, attempted)")
            db.execute("CREATE TABLE IF NOT EXISTS cooldown(scope TEXT PRIMARY KEY, until REAL)")
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            if now >= expires:
                raise ExternalHeld("許可期限を超えています")
            blocked = db.execute("SELECT until FROM cooldown WHERE scope = ?", (scope,)).fetchone()
            if blocked and blocked[0] > now:
                remaining = max(1, math.ceil(blocked[0] - now))
                raise ExternalHeld(f"共有外部枠は待機中です（残り約{remaining}秒）")
            count, latest = db.execute(
                "SELECT COUNT(*), MAX(attempted) FROM consumption WHERE scope = ? AND attempted > ?",
                (scope, now - seconds),
            ).fetchone()
            if latest is not None and latest > now:
                raise ExternalHeld("時計の不整合を検出しました")
            if count >= maximum:
                raise ExternalHeld("共有外部枠の上限に達しています（待機中）")
            db.execute("INSERT INTO consumption VALUES (?, ?)", (scope, now))

    def cooldown(self, scope: str, until: float) -> None:
        with self._locked(), closing(sqlite3.connect(self.path, timeout=5.0)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE IF NOT EXISTS cooldown(scope TEXT PRIMARY KEY, until REAL)")
            db.execute(
                "INSERT INTO cooldown VALUES (?, ?) ON CONFLICT(scope) DO UPDATE SET until = MAX(cooldown.until, excluded.until)",
                (scope, until),
            )
