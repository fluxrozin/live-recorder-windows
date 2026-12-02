"""サーバー側限定ログ読取・検索（要求§11.7・Web仕様§10.1.1.2）。"""

from __future__ import annotations

import logging
import re
import sys
import threading
import traceback
from array import array
from collections import OrderedDict
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .files import checked_local_path

LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\s]*)\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\[([^\]]+)\]\s*(.*)$",
    re.IGNORECASE,
)
AUTH_HEADER_RE = re.compile(r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)\S+")
QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:token|sig|signature|api[_-]?key|access[_-]?token|expires)=)[^&\s]+")
SECRET_REDACT_RE = re.compile(
    r"(LIVE_RECORDER_[A-Z0-9_]+|api[_-]?key|client[_-]?secret|access[_-]?token|"
    r"Authorization|Bearer|Basic|Cookie|Set-Cookie|token|secret|password)"
    r"(?:[\"']?\s*[:=]\s*[\"']?|\s+)(?!\[REDACTED\])\S+",
    re.IGNORECASE,
)
DIAGNOSTIC_URL_RE = re.compile(r"(?:https?|wss?)://[^\s\"'<>]+", re.IGNORECASE)
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class _RedactFilter(logging.Filter):
    """記録段階でメッセージとトレースバックの秘密をマスクする。"""

    def filter(self, record: logging.LogRecord) -> bool:
        # 展開後の全文をマスクする。例外オブジェクトや JSON の引用符付きキーも取りこぼさない。
        try:
            if record.args:
                record.msg = record.getMessage()
                record.args = None
        except Exception:
            record.args = None
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        elif record.msg is not None:
            record.msg = redact(str(record.msg))
        if record.exc_info:
            record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        return True


def configure_file_logging(state_dir: Path, settings: dict) -> Path:
    log_dir = checked_local_path(state_dir / "logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "app.log"
    logger = logging.getLogger("live_recorder_windows")
    level = getattr(logging, settings["logging"]["log_level"], logging.INFO)
    logger.setLevel(level)
    handler = next(
        (h for h in logger.handlers if isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == log_file),
        None,
    )
    if handler is None:
        handler = RotatingFileHandler(
            log_file,
            maxBytes=int(settings["logging"]["max_file_mib"]) * 1024 * 1024,
            backupCount=max(0, int(settings["logging"]["max_files"]) - 1),
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s", "%Y-%m-%dT%H:%M:%S%z"))
        handler.addFilter(_RedactFilter())
        logger.addHandler(handler)
    if not any(isinstance(item, _RedactFilter) for item in handler.filters):
        handler.addFilter(_RedactFilter())
    for extra_name in ("uvicorn.error", "asyncio"):
        extra_logger = logging.getLogger(extra_name)
        extra_logger.setLevel(level)
        if handler not in extra_logger.handlers:
            extra_logger.addHandler(handler)
        extra_logger.propagate = False
    return log_file


def redact(text: str) -> str:
    masked = AUTH_HEADER_RE.sub(r"\1[REDACTED]", text)
    masked = QUERY_SECRET_RE.sub(r"\1[REDACTED]", masked)
    return SECRET_REDACT_RE.sub(lambda match: f"{match.group(1)}=[REDACTED]", masked)


def redact_diagnostic(text: str) -> str:
    """診断文字列から秘密情報と外部URLを秘匿する。"""
    masked = DIAGNOSTIC_URL_RE.sub("[REDACTED URL]", text)
    return redact(masked)


class _FileIndex:
    """ログ1ファイルの行位置。本文は持たず、追記分だけ後から足す。"""

    __slots__ = (
        "name", "path", "ino", "size", "mtime_ns", "file_id", "offsets", "times", "days",
        "levels", "sources", "valid", "stable_end", "unparsed", "valid_count", "invalid_count",
        "oldest_ts", "newest_ts", "oldest_unix", "newest_unix",
    )

    def __init__(self, path: Path, ino: int):
        self.name = path.name
        self.path = path
        self.ino = ino
        self.size = 0
        self.mtime_ns = 0
        self.file_id: str | int = ino or path.name
        self.offsets = array("q")
        self.times = array("q")
        self.days = array("I")
        self.levels = array("B")
        self.sources: list[str] = []
        self.valid = array("B")
        self.stable_end = 0
        self.unparsed = False
        self.valid_count = 0
        self.invalid_count = 0
        self.oldest_ts = ""
        self.newest_ts = ""
        self.oldest_unix = 0
        self.newest_unix = 0

    def clone_for_append(self) -> _FileIndex:
        copied = _FileIndex(self.path, self.ino)
        copied.size = self.size
        copied.mtime_ns = self.mtime_ns
        copied.file_id = self.file_id
        copied.offsets = array("q", self.offsets)
        copied.times = array("q", self.times)
        copied.days = array("I", self.days)
        copied.levels = array("B", self.levels)
        copied.sources = list(self.sources)
        copied.valid = array("B", self.valid)
        copied.stable_end = self.stable_end
        copied.unparsed = self.unparsed
        copied.valid_count = self.valid_count
        copied.invalid_count = self.invalid_count
        copied.oldest_ts = self.oldest_ts
        copied.newest_ts = self.newest_ts
        copied.oldest_unix = self.oldest_unix
        copied.newest_unix = self.newest_unix
        return copied


_LEVEL_CODE = {name: index for index, name in enumerate(LEVELS)}
_INDEX_LOCK = threading.Lock()
_INDEXES: OrderedDict[str, dict[str, _FileIndex]] = OrderedDict()
_QUERY_CACHE: OrderedDict[str, tuple] = OrderedDict()
_INDEX_DIRS = 8


def _file_stat(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _consume_complete_lines(index: _FileIndex, data: bytes, base: int) -> int:
    """完了した行だけ索引へ足し、未完了の末尾は次回へ残す。"""
    if not data:
        return base
    if not data.endswith(b"\n"):
        cut = data.rfind(b"\n")
        if cut < 0:
            return base
        data = data[:cut + 1]
    cursor = base
    for raw_line in data.splitlines(keepends=True):
        line_start = cursor
        cursor += len(raw_line)
        text = raw_line.rstrip(b"\r\n").decode("utf-8", "replace")
        if not text or text[0] not in "0123456789":
            if not index.offsets:
                index.unparsed = True
            continue
        match = LOG_LINE_RE.match(text)
        if match is None:
            if not index.offsets:
                index.unparsed = True
            continue
        timestamp, record_level, record_source, _first = match.groups()
        try:
            record_time = datetime.fromisoformat(timestamp).astimezone(UTC)
            day = int(timestamp[0:4]) * 10000 + int(timestamp[5:7]) * 100 + int(timestamp[8:10])
        except ValueError:
            index.offsets.append(line_start)
            index.times.append(0)
            index.days.append(0)
            index.levels.append(0)
            index.sources.append("")
            index.valid.append(0)
            index.invalid_count += 1
            continue
        unix = int(record_time.timestamp())
        index.offsets.append(line_start)
        index.times.append(unix)
        index.days.append(day)
        index.levels.append(_LEVEL_CODE[record_level.upper()])
        index.sources.append(sys.intern(redact(record_source)))
        index.valid.append(1)
        index.valid_count += 1
        if not index.oldest_ts:
            index.oldest_ts = timestamp
            index.oldest_unix = unix
        index.newest_ts = timestamp
        index.newest_unix = unix
    return cursor


def _load_file(path: Path, previous: _FileIndex | None) -> tuple[_FileIndex, bool]:
    """同じファイルの追記は増分だけ読み、置換・縮小は作り直す。"""
    limited = False
    for attempt in (1, 2):
        stamp = _file_stat(path)
        if stamp is None:
            if attempt == 1:
                previous = None
                continue
            raise OSError(path)
        ino, size, mtime_ns = stamp
        if (
            previous is not None and previous.ino == ino and previous.size == size
            and previous.mtime_ns == mtime_ns and previous.stable_end == size
        ):
            return previous, False
        if previous is not None and previous.ino == ino and size > previous.stable_end:
            built = previous.clone_for_append()
            start = previous.stable_end
        else:
            built = _FileIndex(path, ino)
            start = 0
        try:
            with path.open("rb") as stream:
                if start:
                    stream.seek(start)
                chunk = stream.read(max(0, size - start))
        except OSError:
            if attempt == 1:
                previous = None
                continue
            raise
        built.stable_end = _consume_complete_lines(built, chunk, start)
        built.size = built.stable_end
        built.mtime_ns = mtime_ns
        built.ino = ino
        after = _file_stat(path)
        replaced = after is None or after[0] != ino or after[1] < size
        if replaced and attempt == 1:
            previous = None
            continue
        if replaced:
            limited = True
        return built, limited
    raise OSError(path)


def _indexes_for(log_dir: Path, files: list[Path]) -> tuple[list[_FileIndex], bool, list[str], list[str]]:
    key = str(log_dir)
    limited = False
    unavailable: list[str] = []
    processed: list[str] = []
    result: list[_FileIndex] = []
    with _INDEX_LOCK:
        cached = _INDEXES.get(key, {})
        updated: dict[str, _FileIndex] = {}
        for path in files:
            try:
                index, file_limited = _load_file(path, cached.get(path.name))
            except OSError:
                unavailable.append(path.name)
                continue
            limited = limited or file_limited
            updated[path.name] = index
            result.append(index)
            processed.append(path.name)
        _INDEXES[key] = updated
        _INDEXES.move_to_end(key)
        while len(_INDEXES) > _INDEX_DIRS:
            _INDEXES.popitem(last=False)
        if limited:
            _QUERY_CACHE.pop(key, None)
    return result, limited, unavailable, processed


def _span(index: _FileIndex, record: int) -> tuple[int, int]:
    start = index.offsets[record]
    end = index.offsets[record + 1] if record + 1 < len(index.offsets) else index.stable_end
    return start, end


def _entry_from_blob(blob: bytes, index: _FileIndex, position: int) -> dict | None:
    lines = blob.decode("utf-8", "replace").splitlines()
    if not lines:
        return None
    match = LOG_LINE_RE.match(lines[0])
    if match is None:
        return None
    timestamp, record_level, record_source, first_line = match.groups()
    record_level = record_level.upper()
    message = redact("\n".join([first_line, *lines[1:]]))
    try:
        record_time = datetime.fromisoformat(timestamp).astimezone(UTC)
    except ValueError:
        return None
    return {
        "timestamp": timestamp, "level": record_level, "source": redact(record_source),
        "message": message, "summary": message.split("\n", 1)[0],
        "file": index.name, "position": f"{index.file_id}-{position}", "sort_time": record_time,
    }


def _load_entries(chosen: list[tuple[_FileIndex, int]]) -> list[dict]:
    entries: list[dict | None] = [None] * len(chosen)
    grouped: dict[str, list[tuple[int, int]]] = {}
    indexes: dict[str, _FileIndex] = {}
    for slot, (index, record) in enumerate(chosen):
        grouped.setdefault(index.name, []).append((slot, record))
        indexes[index.name] = index
    for name, slots in grouped.items():
        index = indexes[name]
        try:
            with index.path.open("rb") as stream:
                for slot, record in sorted(slots, key=lambda item: index.offsets[item[1]]):
                    start, end = _span(index, record)
                    stream.seek(start)
                    entries[slot] = _entry_from_blob(stream.read(max(0, end - start)), index, start)
        except OSError:
            continue
    return [entry for entry in entries if entry is not None]


def _slice_plain(files: list[_FileIndex], window_from: int, window_to: int) -> tuple[list[tuple[_FileIndex, int]], int]:
    total = 0
    chosen: list[tuple[_FileIndex, int]] = []
    seen = 0
    for index in files:
        count = index.valid_count
        take_from = max(window_from, seen)
        take_to = min(window_to, seen + count)
        for global_index in range(take_from, take_to):
            chosen.append((index, count - 1 - (global_index - seen)))
        seen += count
        total += count
    return chosen, total


def _slice_filtered(
    files: list[_FileIndex], predicate, window_from: int, window_to: int,
) -> tuple[list[tuple[_FileIndex, int]], int]:
    matched = 0
    chosen: list[tuple[_FileIndex, int]] = []
    for index in files:
        for record in range(len(index.offsets) - 1, -1, -1):
            if not predicate(index, record):
                continue
            if window_from <= matched < window_to:
                chosen.append((index, record))
            matched += 1
    return chosen, matched


def _query_hits(
    log_dir: Path, files: list[_FileIndex], predicate, needle: str,
    cache_key: tuple,
) -> list[tuple[str, int]]:
    key = str(log_dir)
    with _INDEX_LOCK:
        cached = _QUERY_CACHE.get(key)
        if cached is not None and cached[0] == cache_key:
            _QUERY_CACHE.move_to_end(key)
            return cached[1]
    hits: list[tuple[str, int]] = []
    for index in files:
        matched_in_file: list[int] = []
        try:
            with index.path.open("rb") as stream:
                for record in range(len(index.offsets)):
                    if not predicate(index, record):
                        continue
                    start, end = _span(index, record)
                    stream.seek(start)
                    entry = _entry_from_blob(stream.read(max(0, end - start)), index, start)
                    if entry is None:
                        continue
                    searchable = f"{entry['timestamp']} {entry['level']} {entry['source']} {entry['message']}"
                    if needle in searchable.casefold():
                        matched_in_file.append(record)
        except OSError:
            continue
        hits.extend((index.name, record) for record in reversed(matched_in_file))
    with _INDEX_LOCK:
        _QUERY_CACHE[key] = (cache_key, hits)
        _QUERY_CACHE.move_to_end(key)
        while len(_QUERY_CACHE) > _INDEX_DIRS:
            _QUERY_CACHE.popitem(last=False)
    return hits


def _remember_cache_key(log_dir: Path, files: list[_FileIndex], filters: tuple) -> tuple:
    return (tuple((index.name, index.ino, index.size, index.mtime_ns) for index in files), filters)


def read_logs(
    state_dir: Path, *, level: str = "", query: str = "", source: str = "",
    date_from: str = "", date_to: str = "", date_from_utc: str | None = None,
    date_to_utc: str | None = None, page: int = 1, size: int = 50,
) -> tuple[list[dict], int, list[str], dict]:
    """現行とローテーション済みの app.log を新しい順に返し、該当ページだけ本文を読む。"""
    log_dir = checked_local_path(state_dir / "logs")
    paths: list[Path] = []
    unavailable: list[str] = []
    report: dict = {"limited": False, "unavailable": unavailable, "oldest": "", "newest": ""}
    try:
        paths = sorted(
            (item for item in log_dir.iterdir() if re.fullmatch(r"app\.log(?:\.\d+)?", item.name)),
            key=lambda item: int(item.suffix[1:]) if item.suffix[1:].isdigit() else 0,
        )
    except FileNotFoundError:
        return [], 0, [], report
    except OSError:
        unavailable.append("ログフォルダー")
        return [], 0, [], report

    indexed, limited, missing, processed = _indexes_for(log_dir, paths)
    unavailable.extend(missing)
    report["limited"] = limited
    if any(index.unparsed for index in indexed):
        report["unparsed"] = True
    oldest = newest = None
    for index in indexed:
        if not index.oldest_ts:
            continue
        if oldest is None or index.oldest_unix < oldest[0]:
            oldest = (index.oldest_unix, index.oldest_ts)
        if newest is None or index.newest_unix > newest[0]:
            newest = (index.newest_unix, index.newest_ts)
    if oldest is not None:
        report["oldest"] = oldest[1]
    if newest is not None:
        report["newest"] = newest[1]
    if not indexed:
        return [], 0, processed, report

    page = max(1, page)
    size = max(1, size)
    window_from = (page - 1) * size
    window_to = window_from + size
    level = level.upper()
    needle = query.strip().casefold()
    source_needle = source.strip().casefold()
    from_dt = datetime.fromisoformat(date_from_utc) if date_from_utc else None
    to_dt = datetime.fromisoformat(date_to_utc) if date_to_utc else None
    from_unix = int(from_dt.timestamp()) if from_dt is not None else None
    to_unix = int(to_dt.timestamp()) if to_dt is not None else None
    from_day = int(date_from.replace("-", "")) if date_from and from_dt is None else 0
    to_day = int(date_to.replace("-", "")) if date_to and to_dt is None else 0

    def matches(index: _FileIndex, record: int) -> bool:
        if not index.valid[record]:
            return False
        if level and LEVELS[index.levels[record]] != level:
            return False
        if source_needle and source_needle not in index.sources[record].casefold():
            return False
        unix = index.times[record]
        if from_unix is not None and unix < from_unix:
            return False
        if to_unix is not None and unix >= to_unix:
            return False
        if from_day and index.days[record] < from_day:
            return False
        if to_day and index.days[record] > to_day:
            return False
        return True

    plain = (
        not level and not needle and not source_needle and from_unix is None and to_unix is None
        and not from_day and not to_day and all(index.invalid_count == 0 for index in indexed)
    )
    if needle:
        hits = _query_hits(
            log_dir, indexed, matches, needle,
            _remember_cache_key(log_dir, indexed, (level, needle, source_needle, from_unix, to_unix, from_day, to_day)),
        )
        by_name = {index.name: index for index in indexed}
        chosen = []
        for name, record in hits[window_from:window_to]:
            index = by_name.get(name)
            if index is not None and record < len(index.offsets):
                chosen.append((index, record))
        total = len(hits)
    elif plain:
        chosen, total = _slice_plain(indexed, window_from, window_to)
    else:
        chosen, total = _slice_filtered(indexed, matches, window_from, window_to)
    return _load_entries(chosen), total, processed, report
