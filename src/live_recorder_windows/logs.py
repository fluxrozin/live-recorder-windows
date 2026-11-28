"""サーバー側限定ログ読取・検索（要求§11.7・Web仕様§10.1.1.2）。"""

from __future__ import annotations

import logging
import re
import traceback
from collections.abc import Iterator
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
    r"(\s*[:=]\s*|\s+)(?!\[REDACTED\])\S+",
    re.IGNORECASE,
)
DIAGNOSTIC_URL_RE = re.compile(r"(?:https?|wss?)://[^\s\"'<>]+", re.IGNORECASE)
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class _RedactFilter(logging.Filter):
    """記録段階でメッセージとトレースバックの秘密をマスクする。"""

    def filter(self, record: logging.LogRecord) -> bool:
        # 書式文字列の % を先に壊すと logging が引数を展開できない。引数があるときは引数だけをマスクする。
        if not record.args and isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {key: redact(value) if isinstance(value, str) else value for key, value in record.args.items()}
            else:
                record.args = tuple(redact(value) if isinstance(value, str) else value for value in record.args)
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


def _reverse_log_lines(path: Path) -> Iterator[tuple[int, str]]:
    """Read the newest physical lines without reading the whole log file."""
    with path.open("rb") as stream:
        offset = stream.seek(0, 2)
        remainder = b""
        at_end = True
        while offset:
            size = min(offset, 65536)
            offset -= size
            stream.seek(offset)
            data = stream.read(size) + remainder
            remainder, *lines = data.split(b"\n")
            end = offset + len(data)
            for line in reversed(lines):
                start = end - len(line)
                end = start - 1
                if at_end and not line:
                    at_end = False
                    continue
                at_end = False
                yield start, line.removesuffix(b"\r").decode("utf-8", errors="replace")
        if remainder:
            yield 0, remainder.removesuffix(b"\r").decode("utf-8", errors="replace")


def read_logs(
    state_dir: Path, *, level: str = "", query: str = "", source: str = "",
    date_from: str = "", date_to: str = "", date_from_utc: str | None = None,
    date_to_utc: str | None = None, page: int = 1, size: int = 50,
    max_scan_lines: int = 4000,
) -> tuple[list[dict], int, list[str], dict]:
    log_dir = checked_local_path(state_dir / "logs")
    files: list[Path] = []
    entries: list[dict] = []
    processed: list[str] = []
    unavailable: list[str] = []
    report: dict = {"limited": False, "unavailable": unavailable, "oldest": "", "newest": ""}
    try:
        files = sorted(
            (p for p in log_dir.iterdir() if re.fullmatch(r"app\.log(?:\.\d+)?", p.name)),
            key=lambda item: int(item.suffix[1:]) if item.suffix[1:].isdigit() else 0,
        )
    except FileNotFoundError:
        return [], 0, [], report
    except OSError:
        unavailable.append("ログフォルダー")
        return [], 0, [], report

    needle = query.strip().casefold()
    source_needle = source.strip().casefold()
    from_dt = datetime.fromisoformat(date_from_utc) if date_from_utc else None
    to_dt = datetime.fromisoformat(date_to_utc) if date_to_utc else None
    scanned = 0
    oldest = newest = None
    for file in files:
        continuation: list[str] = []
        try:
            file_id = file.stat().st_ino or file.name
            for position, raw in _reverse_log_lines(file):
                if scanned == max_scan_lines:
                    report["limited"] = True
                    break
                scanned += 1
                match = LOG_LINE_RE.match(raw)
                if match is None:
                    continuation.append(raw)
                    continue
                timestamp, record_level, record_source, first_line = match.groups()
                record_level = record_level.upper()
                raw_body = "\n".join([first_line, *reversed(continuation)])
                continuation.clear()
                try:
                    record_time = datetime.fromisoformat(timestamp).astimezone(UTC)
                except ValueError:
                    continue
                if oldest is None or record_time < oldest:
                    oldest, report["oldest"] = record_time, timestamp
                if newest is None or record_time > newest:
                    newest, report["newest"] = record_time, timestamp
                message = redact(raw_body)
                safe_source = redact(record_source)
                if level and record_level != level.upper():
                    continue
                if source_needle and source_needle not in safe_source.casefold():
                    continue
                if from_dt and record_time < from_dt or to_dt and record_time >= to_dt:
                    continue
                if not from_dt and date_from and timestamp[:10] < date_from:
                    continue
                if not to_dt and date_to and timestamp[:10] > date_to:
                    continue
                searchable = f"{timestamp} {record_level} {safe_source} {message}"
                if needle and needle not in searchable.casefold():
                    continue
                entries.append({
                    "timestamp": timestamp, "level": record_level, "source": safe_source,
                    "message": message, "summary": message.split("\n", 1)[0],
                    "file": file.name, "position": f"{file_id}-{position}", "sort_time": record_time,
                })
            if continuation and not report["limited"]:
                report["unparsed"] = True
            processed.append(file.name)
        except OSError:
            unavailable.append(file.name)
        if report["limited"]:
            break
    entries.sort(key=lambda entry: entry["sort_time"], reverse=True)
    total = len(entries)
    start = (page - 1) * size
    return entries[start:start + size], total, processed, report
