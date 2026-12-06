"""トレイのWindows通知に渡す直近の通知（要求§18.3）。

状態が確定した箇所で `add` を呼び、`/api/v1/health` の `notices` でトレイへ渡す。メモリ上の直近分だけを持ち、
DBには保存しない（ログ・録画詳細が正本）。種類ごとのON/OFFは主要設定 `notifications.*` を追加時に読む。
"""

import threading
from collections import deque
from datetime import UTC, datetime

KINDS = ("recording_started", "recording_failed", "comment_failed", "low_disk_space")
MAX_ITEMS = 20
MAX_KEYS = 256


class Notices:
    def __init__(self, settings: dict):
        self.settings = settings
        self._lock = threading.Lock()
        self._items: deque[dict] = deque(maxlen=MAX_ITEMS)
        self._seq = 0
        self._keys: deque[str] = deque(maxlen=MAX_KEYS)

    def enabled(self, kind: str) -> bool:
        try:
            return bool(self.settings["notifications"][kind])
        except (KeyError, TypeError):
            return False

    def add(self, kind: str, title: str, body: str, *, key: str | None = None) -> bool:
        """通知を1件加える。OFFの種類と、同じ key の2回目は捨てる。加えたら True。"""
        if kind not in KINDS:
            raise ValueError(f"unknown notice kind: {kind}")
        with self._lock:
            if key is not None:
                if key in self._keys:
                    return False
                # OFFで捨てた分も記録し、あとでONにしても過去の出来事を通知しない。
                self._keys.append(key)
            if not self.enabled(kind):
                return False
            self._seq += 1
            self._items.append({
                "seq": self._seq, "kind": kind, "title": title[:60], "body": body[:200],
                "at": datetime.now(UTC).isoformat(),
            })
            return True

    def forget(self, key: str) -> None:
        """回復した状態（容量不足の解消など）を、次に起きたとき再び通知できるようにする。"""
        with self._lock:
            try:
                self._keys.remove(key)
            except ValueError:
                pass

    def snapshot(self) -> dict:
        with self._lock:
            return {"seq": self._seq, "items": list(self._items)}
