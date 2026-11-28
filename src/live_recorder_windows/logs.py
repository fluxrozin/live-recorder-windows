"""サーバー側限定ログ読取・検索（要求§11.7・Web仕様§10.1.1.2）。"""

from __future__ import annotations

import logging
import re
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .files import checked_local_path

LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\s]*)\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\[([^\]]+)\]\s*(.*)$")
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


def read_logs(
    state_dir: Path, *, level: str = "", query: str = "", date_from: str = "", date_to: str = "",
    date_from_utc: str | None = None, date_to_utc: str | None = None,
    page: int = 1, size: int = 50, max_scan_lines: int = 4000,
) -> tuple[list[dict], int, list[str]]:
    from datetime import UTC, datetime

    log_dir = checked_local_path(state_dir / "logs")
    if not log_dir.is_dir():
        return [], 0, []
    files = sorted([p for p in log_dir.iterdir() if p.is_file() and p.name.startswith("app.log")], key=lambda p: p.stat().st_mtime, reverse=True)
    entries: list[dict] = []
    needle = query.strip().casefold()
    level_upper = level.upper() if level.upper() in LEVELS else ""
    from_dt = datetime.fromisoformat(date_from_utc) if date_from_utc else None
    to_dt = datetime.fromisoformat(date_to_utc) if date_to_utc else None
    scanned = 0
    for file in files:
        try:
            lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            scanned += 1
            if scanned > max_scan_lines:
                break
            safe = redact(raw)
            match = LOG_LINE_RE.match(safe)
            if match:
                ts, lvl, source, msg = match.groups()
            else:
                ts, lvl, source, msg = "", "INFO", file.name, safe
            if level_upper and lvl != level_upper:
                continue
            if (from_dt or to_dt) and ts:
                try:
                    ts_dt = datetime.fromisoformat(ts).astimezone(UTC)
                    if from_dt and ts_dt < from_dt:
                        continue
                    if to_dt and ts_dt >= to_dt:
                        continue
                except ValueError:
                    pass
            else:
                if date_from and ts and ts[:10] < date_from:
                    continue
                if date_to and ts and ts[:10] > date_to:
                    continue
            if needle and needle not in safe.casefold():
                continue
            entries.append({"timestamp": ts, "level": lvl, "source": source, "message": msg, "file": file.name})
        if scanned > max_scan_lines:
            break
    total = len(entries)
    start = (page - 1) * size
    return entries[start:start + size], total, [f.name for f in files]
