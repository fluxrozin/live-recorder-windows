"""採用UI（再設計B）のページ・部分更新・操作API。業務処理は共通サービスを呼ぶ。"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import json
import logging
import math
import os
import re
import stat
import subprocess
import threading
import time
import unicodedata
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import sqlalchemy as sa
import tomlkit
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, pass_context, select_autoescape
from starlette.datastructures import Headers
from starlette.responses import FileResponse
from starlette.staticfiles import NotModifiedResponse

from . import comment_stats, health
from . import maintenance as maint_svc
from . import retitle as retitle_svc
from . import settings_meta as meta
from . import streamers as streamer_svc
from .comment_srt import (
    COMMENT_DONE_STATES,
    EXTERNAL_RAW_AUTHOR,
    group_media_gaps,
    parse_media_gap_reason,
    parse_timeline_shifts,
)
from .configuration import CHOICES, configured_path, normalize_operating_config, read_toml, validate
from .database import (
    EXTERNAL_ORIGIN,
    EXTERNAL_PLATFORMS,
    STORAGE_MANAGED,
    STORAGE_REFERENCE,
    app_state,
    broadcasts,
    collection_gaps,
    comments,
    segments,
    sessions,
    source_platform,
    speaker_profiles,
    streamers,
)
from .extended_ass_view import EVENT_SPEAKERS, EVENT_TAGS, is_valid_speaker_filter
from .external_videos import ExternalVideoError
from .files import checked_local_path, file_failure_reason, owned_file_mtime
from .folder_dialog import FolderDialogBusy, pick_folder
from .host_resources import sample_resources
from .logs import LEVELS as LOG_LEVELS
from .logs import LOG_ORIGINS, read_logs
from .media_ops import srt_generation
from .models import ModelStopping, UnknownModelError
from .monitor import max_patrol_interval_seconds
from .reasons import LOG_HINT, stored_reason_label
from .recorder import MODE_LABEL, REQUEST_ID, SERVICE_LABEL, Rejected
from .runtime import Busy
from .secrets_env import ALL_LABELS, LABELS, SecretEnvironmentLocked, SecretUnavailable
from .stream_quality import reconnect_label
from .streamers import StreamerError
from .subtitles import (
    EXTENDED_ASS_SAMPLE_SHORT_MS,
    TIMELINE_KINDS,
    TIMELINE_TAGS,
    SubtitleStopping,
    _parse_json_dict,
    extended_ass_coverage,
    extended_ass_generation,
    read_transcript,
)
from .tiktok import USER_NOT_FOUND_REASON
from .voice_profiles import OVERLAP_LIMIT, VoiceError, profile_sessions_condition
from .webui import stage_filters
from .webui.status import STREAMER_VIEWS, streamer_view_match


def _capacity_shares(sizes: list[int], total: int, units: int = 10000) -> list[int]:
    """保存容量の内訳を1本のゲージへ割り当てる。区間の合計は units。"""
    if total <= 0:
        return [0 for _ in sizes]
    widths = [size * units // total for size in sizes]
    remainder = units - sum(widths)
    if remainder > 0:
        largest = max(range(len(sizes)), key=lambda index: (sizes[index], -index))
        if sizes[largest] > 0:
            widths[largest] += remainder
    return widths


def _span_seconds(value: float | None) -> str:
    if value is None:
        return "—"
    rounded = round(float(value), 1)
    if abs(rounded - round(rounded)) < 0.05:
        return f"{round(rounded):.0f}秒"
    return f"{rounded:.1f}秒"


logger = logging.getLogger("live_recorder_windows")

ROOT = Path(__file__).with_name("webui")
GIB = 1024**3
MAX_BODY = 1024 * 1024
SESSION_ID = re.compile(r"[0-9a-f]{32}")
VOICE_ID = re.compile(r"[0-9a-f]{32}")
# 実区間IDはセッション32桁 + "_" + 試行32桁で65文字。
SEGMENT_ID = re.compile(r"[A-Za-z0-9_-]{8,65}")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
LOG_WHEN_RE = re.compile(
    r"(?P<y>\d{4})[-/](?P<m>\d{2})[-/](?P<d>\d{2})(?:[T ](?P<h>\d{2}):(?P<min>\d{2})(?::(?P<s>\d{2}))?)?"
)
SRT_STATES = ("unexported", "pending", "running", "held", "valid", "none", "failed")
ASS_STATES = ("pending", "running", "blocked", "failed", "completed", "partial", "empty")
SPEECH_STATES = ("needs_transcription", "pending", "running", "blocked", "failed", "completed", "empty")
EXTENDED_ASS_STATES = ("none", "pending", "running", "completed", "partial", "failed", "blocked")
EXT_EVENT_SPEAKERS = EVENT_SPEAKERS
EXT_EVENT_TAGS = EVENT_TAGS
REC_LABEL = {"valid": "保存済み", "held": "保留", "active": "録画中"}
QUALITY_FILTERS = {
    "failed": "録画失敗", "video": "動画の欠損あり", "comment": "コメントの欠損あり",
    "shift": "時間の飛びあり", "subtitle": "字幕の問題あり",
}
# 選択欄「欠損」に出す値。failed・subtitle は旧URL用に受け付けだけを続ける。
LOSS_FILTERS = ("video", "comment", "shift")
SRT_LABEL = {
    "unexported": "未出力", "valid": "完了", "none": "対象なし", "held": "保留", "pending": "待機中",
    "running": "処理中", "failed": "失敗", None: "—",
}
SPEECH_LABEL = {"needs_transcription": "再文字起こしが必要", "pending": "待機中", "running": "処理中", "completed": "完了", "empty": "発話なし", "failed": "失敗", "blocked": "保留", None: "—"}
ASS_LABEL = {"pending": "待機中", "running": "処理中", "completed": "完了", "partial": "部分結果", "empty": "対象なし",
             "failed": "失敗", "blocked": "保留", "needs_regen": "再生成必要", None: "—"}
EXTENDED_ASS_LABEL = {
    "none": "未生成", "pending": "待機中", "running": "処理中", "completed": "完了",
    "partial": "部分結果", "failed": "失敗", "blocked": "保留", None: "未生成",
}
COMMENT_LABEL = {"complete": "収集完了", "partial": "一部のみ", "failed": "収集失敗", "active": "収集中", "restricted": "アクセス制限",
                 "changed_broadcast": "配信変更", "unsynced": "同期未確定"}
# 録画一覧・詳細・タイムラインで共通の、区間ごとのコメントの処理状態。
COMMENT_SEGMENT_LABEL = {
    "active": "収集中", "assigned": "完了", "empty": "対象なし", "failed": "収集失敗", "partial": "一部のみ",
    "restricted": "アクセス制限", "changed_broadcast": "配信変更", "unsynced": "同期不能", "unknown": "状態不明",
    None: "—",
}
MONITOR_LABEL = {"LIVE": "配信中", "OFFLINE": "オフライン", "UNKNOWN": "状態不明", "ERROR": "エラー", "DISABLED": "監視OFF"}
MONITOR_KIND = {"LIVE": "live", "OFFLINE": "idle", "DISABLED": "idle", "ERROR": "error"}
AUTO_HOLD_LABEL = {
    "end_state_unpersisted": "終了未保存",
    "max_concurrent_recordings": "録画枠待ち",
    "media_unavailable": "保存先未成立",
    "twitcasting_auth": "認証未設定",
    "scheduler_disabled": "保守モード",
}
SUPPRESS_BADGE = {
    "manual_stop": "手動停止で自動録画停止",
    "ended_unconfirmed": "終了未確認で自動録画停止",
}
SUPPRESS_NOTICE = {
    "ended_unconfirmed": "終了を確認できないため、この配信の自動録画は止めています。続きは手動録画で開始できます。",
    "manual_stop": "手動停止により、この配信の自動録画は止めています。確定後は手動録画で開始できます。",
}


def suppressed_reasons(connection) -> dict[tuple[str, str], str]:
    """終了未確認を優先して、配信が終わっていない抑止理由を返す。

    抑止した配信（手動停止・終了未確認）は終了時刻が記録されないことがあるため、同じ配信者の新しい配信が
    記録された時点で終わったものとみなす（新しい配信の録画中に、前の配信の抑止を出し続けない）。
    表示だけの判定で、自動録画を止める判定（capture）は配信ごとの抑止をそのまま使う。"""
    newer = broadcasts.alias("newer")
    rows = connection.execute(sa.select(
        broadcasts.c.platform, broadcasts.c.account, broadcasts.c.auto_suppressed_reason,
    ).where(
        broadcasts.c.auto_suppressed_at.is_not(None),
        broadcasts.c.platform_ended_at.is_(None),
        ~sa.exists().where(
            newer.c.platform == broadcasts.c.platform, newer.c.account == broadcasts.c.account,
            newer.c.id > broadcasts.c.id,
        ),
    )).all()
    found: dict[tuple[str, str], str] = {}
    for row in rows:
        key = (row.platform, row.account)
        reason = row.auto_suppressed_reason or ""
        if found.get(key) == "ended_unconfirmed":
            continue
        if key not in found or reason == "ended_unconfirmed":
            found[key] = reason
    return found


# 投稿者の検索方法。既定（空）は従来どおり表示名・ID・旧表記のいずれかに部分一致。
AUTHOR_MODES = {"": "表示名・IDのどれか", "id": "IDだけ", "id_exact": "IDの完全一致", "name": "表示名だけ"}
SEARCH_AUTHOR_MODES = {**AUTHOR_MODES, "regular_name": "IDなし・表示名の完全一致"}


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def comment_author_condition(author: str, mode: str):
    """コメントの投稿者条件。IDは先頭の@を外し、完全一致は大文字小文字を区別しない。"""
    if mode in {"id", "id_exact"}:
        handle = author.lstrip("@")
        if mode == "id_exact":
            return sa.func.lower(sa.func.ltrim(comments.c.author_id, "@")) == handle.lower()
        return comments.c.author_id.like(f"%{_like_escape(handle)}%", escape="\\")
    pattern = f"%{_like_escape(author)}%"
    legacy = sa.func.nullif(comments.c.author, EXTERNAL_RAW_AUTHOR).like(pattern, escape="\\")
    if mode == "name":
        # 旧データは表示名を author にだけ持つため、author_name が空の行は author で照合する。
        return sa.or_(
            comments.c.author_name.like(pattern, escape="\\"),
            sa.and_(comments.c.author_name.is_(None), legacy),
        )
    return sa.or_(
        legacy,
        comments.c.author_id.like(pattern, escape="\\"),
        comments.c.author_name.like(pattern, escape="\\"),
    )


# 取得時間と再生時間の差がこれ以上なら、時間の飛びの検出とは別に注記する。
WALL_GAP_NOTICE_MS = 10_000


def elapsed_label(ms) -> str:
    """処理時間などの短い経過表示（例: 45秒、2分31秒、1時間02分）。"""
    if ms is None:
        return "—"
    total = max(0, int(round(float(ms) / 1000)))
    if total < 60:
        return f"{total}秒"
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}時間{minutes:02}分" if hours else f"{minutes}分{seconds:02}秒"


def segment_wall_timing(part: dict) -> dict | None:
    """取得開始・終了時刻と、取得時間から録画ファイルの再生時間を引いた差を返す。"""
    started, ended, duration = part.get("wall_started_at"), part.get("wall_ended_at"), part.get("duration_ms")
    if not started or not ended:
        return None
    try:
        wall_ms = int((datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds() * 1000)
    except (TypeError, ValueError):
        return None
    if wall_ms < 0:
        return None
    gap_ms = wall_ms - int(duration) if isinstance(duration, int) else None
    return {
        "started_at": started, "ended_at": ended, "wall_ms": wall_ms, "gap_ms": gap_ms,
        "notice": gap_ms is not None and gap_ms >= WALL_GAP_NOTICE_MS,
    }


def _wall_to_media_ms(wall_ms: int, shifts) -> int:
    """区間開始からの経過（壁時計）を録画ファイル内の位置へ戻す。詰められた時間の飛びの中は飛びの位置にする。"""
    cumulative = 0
    for shift in shifts:
        at = shift.media_ms + cumulative
        if wall_ms < at:
            break
        if wall_ms < at + shift.wall_gap_ms:
            return shift.media_ms
        cumulative += shift.wall_gap_ms
    return wall_ms - cumulative


def log_positions(entries: list[dict], parts: list[dict]) -> None:
    """録画のログタブの「位置」。ログの時刻から区間の開始時刻を引き、区間の外は付けない（2026-12-15 利用者判断）。"""
    spans = []
    for part in parts:
        try:
            started = datetime.fromisoformat(part["started_at"])
        except (TypeError, ValueError):
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        enabled = True if part.get("timeline_shift_enabled") is None else bool(part["timeline_shift_enabled"])
        shifts = parse_timeline_shifts(part.get("timeline_shifts_json")) if enabled else ()
        spans.append((started, int(part["duration_ms"]), shifts, part))
    for entry in entries:
        moment = entry.get("sort_time")
        entry["pos"] = None
        if moment is None:
            continue
        for started, duration, shifts, part in spans:
            wall_ms = int((moment - started).total_seconds() * 1000)
            if wall_ms < 0:
                continue
            media_ms = _wall_to_media_ms(wall_ms, shifts)
            if media_ms > duration:
                continue
            hours, rest = divmod(media_ms // 1000, 3600)
            minutes, seconds = divmod(rest, 60)
            entry["pos"] = {
                "segment_id": part["id"], "segment_no": part["segment_no"], "at": media_ms,
                "label": f"区間{part['segment_no']} {hours}:{minutes:02}:{seconds:02}",
            }
            break


def _gap_elapsed_ms(start: str | None, end: str | None) -> int | None:
    if start and end:
        try:
            elapsed = datetime.fromisoformat(end) - datetime.fromisoformat(start)
            if elapsed.total_seconds() > 0:
                return round(elapsed.total_seconds() * 1000)
        except (TypeError, ValueError):
            pass
    return None


def _history_quality(gaps, duration_ms: int | None) -> list[tuple[str, bool]]:
    """表示用の文言と注意の有無。再接続の試行間隔はファイル内の欠落率に含めない。"""
    media_ms = 0
    reconnects = []
    other = False
    for gap in gaps:
        media = parse_media_gap_reason(gap.reason)
        if media:
            _, interval = media
            if interval.end_ms > interval.start_ms:
                media_ms += interval.end_ms - interval.start_ms
            else:
                other = True
        elif gap.reason.partition(":")[0] == "recording_reconnect":
            reconnects.append(_gap_elapsed_ms(gap.started_at, gap.ended_at))
        else:
            other = True

    def length(ms: int) -> str:
        if ms >= 60_000:
            return elapsed_label(ms)
        # 丸めで 0秒・60秒になり、注意の有無と食い違う場合だけ精度を残す。
        seconds = ms / 1000
        return _span_seconds(seconds) if 0 < round(seconds, 1) < 60 else f"{seconds:g}秒"

    notes = []
    if media_ms:
        ratio = media_ms / duration_ms if duration_ms and duration_ms > 0 else 0
        warn = media_ms >= 60_000 or ratio >= 0.02
        notes.append((f"欠落 {length(media_ms)}", warn))
    if reconnects:
        known_ms = sum(ms or 0 for ms in reconnects)
        label = f"{len(reconnects)}回" if None in reconnects else length(known_ms)
        notes.append((f"再接続 {label}", known_ms >= 60_000))
    if other or not notes:
        notes.append(("その他の欠損" if notes else "欠損あり", False))
    return notes


def _recording_quality(detail: dict) -> None:
    """概要と部分更新で共通の表示。媒体時刻・再接続・コメントの秒数は混ぜない。"""
    valid = {p["segment_no"]: p for p in detail["segments"] if p["state"] == "valid"}
    groups: dict[str, list[int | None]] = {}
    media_gaps = []
    failure = ""
    for gap in detail["gaps"]:
        reason = gap["reason"]
        code = reason.split(":", 1)[0]
        gap["label"] = {
            "manual_stop": "利用者による停止", "worker_restart": "アプリの再起動",
            "preroll_only": "配信前映像のみ",
            "written_media_start_unconfirmed": "録画の開始位置を確認できません",
            "media_gap": "録画ファイル内の欠落", "capacity_exceeded": "録画先の空き容量不足",
            "tiktok_comment": "コメント接続の中断" if reason == "tiktok_comment:disconnect" else "コメントの境界未確認",
        }.get(code) or stored_reason_label(code, "詳細はログを確認")
        if code == "recording_reconnect":
            gap["label"] = reconnect_label(reason)
        if code == "empty_recording_attempt":
            # 子プロセスの本文やURLは表示せず、判別できる理由だけを示す。
            if match := re.search(r"\b([45]\d{2}) (?:Client|Server) Error\b", reason):
                status = match[1]
                gap["label"] = "アクセスが拒否されました（HTTP 403）" if status == "403" else f"動画の取得失敗（HTTP {status}）"
            elif ":startup_timeout" in reason:
                gap["label"] = "時間内に動画の受信を開始できませんでした"
        gap["duration_ms"] = None
        media = gap["media"]
        if media and media["end_ms"] > media["start_ms"]:
            gap["label"] = media["label"]
            gap["duration_ms"] = media["end_ms"] - media["start_ms"]
            if part := valid.get(media["segment_no"]):
                gap["segment_id"] = part["id"]
                gap["at"] = max(0, media["start_ms"] - 5000)
        else:
            gap["duration_ms"] = _gap_elapsed_ms(gap["started_at"], gap["ended_at"])
        if gap["gap_kind"] != "confirmed":
            continue
        if gap["job_kind"] == "comment":
            label = "コメント中断" if code == "tiktok_comment" else "コメント欠損"
        elif detail["recording_failed"]:
            failure = gap["label"]
            continue
        elif media:
            media_gaps.append(media)
            continue
        elif code == "recording_reconnect":
            label = "再接続時の中断"
        else:
            label = "その他の録画欠損"
        groups.setdefault(label, []).append(gap["duration_ms"])
    summary = []
    if detail["recording_failed"]:
        summary.append(failure or "動画を保存できませんでした")
    for item in group_media_gaps(media_gaps):
        label = item["label"] if item["track"] else "ファイル内の欠落"
        if item["count"] == 1:
            groups.setdefault(label, []).append(item["duration_ms"])
        else:
            span = _span_seconds((item["end_ms"] - item["start_ms"]) / 1000)
            total = _span_seconds(item["duration_ms"] / 1000)
            prefix = f"区間{item['segment_no']}の" if len(valid) > 1 else ""
            summary.append(f"{prefix}断続的な{label}（{span}間に{item['count']}回、計{total}）")
    detail["audio_suspect_count"] = sum(bool(item.get("audio_suspect")) for item in media_gaps)
    for label, durations in groups.items():
        total = f"（{_span_seconds(sum(durations) / 1000)}）" if None not in durations else ""
        summary.append(f"{label} {len(durations)}件{total}")
    for part in valid.values():
        shifts = parse_timeline_shifts(part.get("timeline_shifts_json"))
        if shifts:
            prefix = f"区間{part['segment_no']}の" if len(valid) > 1 else ""
            duration = _span_seconds(sum(x.wall_gap_ms for x in shifts) / 1000)
            state = "適用中" if part["timeline_shift_enabled"] else "無効"
            summary.append(f"{prefix}時間の飛び {duration}（字幕補正{state}）")
    detail["quality_summary"] = summary


def recording_next_action(detail: dict) -> dict | None:
    """概要の「次の操作」の1件（2026-12-15 利用者判断）。文字起こしの失敗＞標準ASSの失敗＞拡張ASSのない区間。"""
    if detail.get("active") or not detail.get("ended_at"):
        return None
    if detail.get("archive", {}).get("state") in ("running", "incomplete", "unknown", "deleted"):
        return None
    valid = [p for p in detail["segments"] if p["state"] == "valid"]
    redo = [
        p for p in valid
        if p["speech_state"] in ("failed", "needs_transcription") or (p["speech_state"] == "completed" and not p["transcript_generation"])
    ]
    # 失敗を先に示す（やり直しが必要なだけの区間より優先）。
    if redo:
        part = min(redo, key=lambda p: p["speech_state"] != "failed")
        failed = part["speech_state"] == "failed"
        label = f"区間{part['segment_no']}の" if len(valid) > 1 else ""
        text = f"{label}文字起こしが失敗しました" if failed else f"{label}文字起こしのやり直しが必要です"
        if failed and part.get("speech_error"):
            text += f"（{part['speech_error']}）"
        return {"kind": "speech", "cls": "err" if failed else "warn", "text": text + "。", "part": part}
    for part in valid:
        if part["ass_state"] == "failed" and part["ass_kind"] != "extended" and part["ass_attempt_kind"] != "extended":
            label = f"区間{part['segment_no']}の" if len(valid) > 1 else ""
            return {"kind": "ass", "cls": "err", "text": f"{label}標準ASSの作成が失敗しました。", "part": part}
    coverage = detail.get("ext_coverage") or {}
    if coverage.get("generated") and coverage.get("missing"):
        missing = "・".join(f"区間{p['segment_no']}" for p in coverage["missing"])
        source = coverage["generated"][0]
        return {
            "kind": "ext", "cls": "ext", "part": source,
            "text": f"{missing}に拡張ASSがありません。区間{source['segment_no']}のサンプルで全{len(valid)}区間を作成できます。",
        }
    return None


def _user_message(exc: BaseException) -> str:
    """サービス層の例外を画面に出す文にする。アプリが書いた日本語はそのまま、ほかは定型文にして詳細はログに残す。"""
    message = file_failure_reason(exc, fallback=f"処理を完了できませんでした。{LOG_HINT}")
    if message != str(exc):
        logger.warning("request failed", exc_info=exc)
    return message


def monitor_badge(state: str, reason: str | None = None) -> tuple[str, str]:
    """配信バッジの種類と文言。LIVE資格のない応答だけ「配信不可」にする。

    旧画面の判定。新しい画面は webui.status.monitor_status を使い、これは試験の比較元としてだけ残す
    （tests/test_webui_status.py・test_coverage_targets.py）。"""
    if state == "UNKNOWN" and reason == USER_NOT_FOUND_REASON:
        return "idle", "配信不可"
    return MONITOR_KIND.get(state, "warn"), MONITOR_LABEL.get(state, "状態不明")


def _checked_log_when(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if LOG_WHEN_RE.fullmatch(text) is None:
        raise Rejected(422, "日時は YYYY/MM/DD または YYYY/MM/DD HH:MM[:SS] で指定してください")
    _parse_log_when(text)
    return text


def _parse_log_when(value: str) -> tuple[datetime, str] | None:
    """空なら None。値があれば壁時計と精度（day / minute / second）を返す。"""
    if not value:
        return None
    match = LOG_WHEN_RE.fullmatch(value)
    if match is None:
        raise Rejected(422, "存在しない日時です")
    try:
        day = date(int(match["y"]), int(match["m"]), int(match["d"]))
        if match["h"] is None:
            return datetime(day.year, day.month, day.day), "day"
        second = int(match["s"]) if match["s"] is not None else 0
        wall = datetime(day.year, day.month, day.day, int(match["h"]), int(match["min"]), second)
    except ValueError:
        raise Rejected(422, "存在しない日時です") from None
    return wall, "minute" if match["s"] is None else "second"


def _first_valid_utc(wall: datetime, zone) -> datetime:
    """壁時計をUTCへ。曖昧なら最初の出現、欠落なら最初の有効時刻。"""
    def matches(moment: datetime) -> datetime | None:
        aware = moment.replace(tzinfo=zone, fold=0)
        utc = aware.astimezone(UTC)
        back = utc.astimezone(zone)
        same = (
            back.year, back.month, back.day, back.hour, back.minute, back.second, back.fold,
        ) == (
            moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second, 0,
        )
        return utc if same else None

    found = matches(wall)
    if found is not None:
        return found
    cursor = wall
    for _ in range(3 * 60 * 60):
        cursor += timedelta(seconds=1)
        found = matches(cursor)
        if found is not None:
            return found
    raise Rejected(422, "存在しない日時です")


def _log_inclusive(parsed: tuple[datetime, str], zone) -> datetime:
    wall, _precision = parsed
    return _first_valid_utc(wall, zone)


def _log_exclusive(parsed: tuple[datetime, str], zone) -> datetime:
    wall, precision = parsed
    if precision == "day":
        try:
            nxt = wall.date() + timedelta(days=1)
        except OverflowError:
            raise Rejected(422, "日付が扱える範囲を超えています") from None
        return _first_valid_utc(datetime(nxt.year, nxt.month, nxt.day), zone)
    start = _first_valid_utc(wall, zone)
    try:
        return start + (timedelta(minutes=1) if precision == "minute" else timedelta(seconds=1))
    except OverflowError:
        raise Rejected(422, "日付が扱える範囲を超えています") from None


def log_when_input(value: str, *, end: bool) -> str:
    """入力欄に出せる値。日付だけ・分だけの指定は、同じ範囲になる秒へ広げる。"""
    parsed = _parse_log_when(value)
    if parsed is None:
        return ""
    wall, precision = parsed
    if precision == "second":
        return wall.strftime("%Y/%m/%d %H:%M:%S")
    if precision == "minute":
        return wall.strftime("%Y/%m/%d %H:%M:") + ("59" if end else "00")
    return wall.strftime("%Y/%m/%d ") + ("23:59:59" if end else "00:00:00")


# 字幕3種のマトリクス。元データの収録とASSの出力を区別し、失敗＞保留・部分＞処理中の順に優先する。
# 「コメ」はコメントSRTを出力したかではなく、区間ごとのコメントの処理状態（2026-12-13 利用者決定）。
# コメントSRTの状態は録画詳細のファイル表とタイムラインの状態チップに出す（subtitle_kind_cell の "srt_list"）。
SUBTITLE_KINDS = (
    ("comment_list", "コメント", COMMENT_SEGMENT_LABEL),
    ("speech_list", "文字起こし", SPEECH_LABEL),
    ("ass_list", "ASS", ASS_LABEL),
)
_KIND_LABELS = {"srt_list": SRT_LABEL, **{column: labels for column, _, labels in SUBTITLE_KINDS}}
_SUB_DONE = {"valid", "completed", "empty", "assigned"}
_SUB_NONE = {"none", None}


def subtitle_cell(states: list[str | None], labels: dict) -> dict:
    """1種類の字幕の状態（区間ごと）から、マトリクスの1セルを作る。"""
    total = len(states)
    if not total:
        return {"cls": "none", "text": "対象の動画なし"}
    # 対象なし・発話なしは処理済みだが、元データを収録した区間数には含めない。
    if labels is COMMENT_SEGMENT_LABEL or labels is SPEECH_LABEL:
        recorded = states.count("assigned" if labels is COMMENT_SEGMENT_LABEL else "completed")
        empty = states.count("empty")
        if empty == total:
            return {"cls": "none", "text": labels["empty"]}
        if recorded + empty == total:
            text = f"収録済み {recorded}/{total}" if total > 1 else "収録済み"
            if empty:
                text += f"（{labels['empty']} {empty}）"
            return {"cls": "ok", "text": text}
    if labels is SRT_LABEL and all(state == "none" for state in states):
        return {"cls": "none", "text": labels["none"]}
    # コメントSRTで「対象なし」と未生成（None）が混ざるときは、下の集計で「一部未生成」にする。
    if all(state in _SUB_NONE for state in states) and not (labels is SRT_LABEL and "none" in states):
        return {"cls": "none", "text": "未生成"}
    done_states = _SUB_DONE | {"none"} if labels is SRT_LABEL else _SUB_DONE
    done = sum(state in done_states for state in states)
    worst = None
    for cls, members in (
        ("fail", {"failed"}),
        ("part", {"held", "blocked", "partial", "needs_transcription", "needs_regen", "restricted", "changed_broadcast", "unsynced", "unknown"}),
        ("run", {"running", "pending", "active"}), ("none", {"unexported"}),
    ):
        hit = next((state for state in states if state in members), None)
        if hit:
            worst = (cls, labels.get(hit, hit))
            break
    if worst is None:
        cls, label = ("ok", "完了") if done == total else ("none", "一部未生成")
    else:
        cls, label = worst
    text = f"{label} {done}/{total}" if total > 1 else (labels.get(states[0], states[0]) if worst is None and done else label)
    return {"cls": cls, "text": text}


def subtitle_kind_cell(state: str | None, key: str) -> dict:
    """区間1つ・字幕1種の状態（録画詳細の「ファイル」表）。key は "srt_list" か SUBTITLE_KINDS の列名。"""
    return subtitle_cell([state], _KIND_LABELS[key])


def srt_output_cell(segment, kind: str) -> dict:
    """ファイルの出力状態と、再出力や前回版の確認が必要な場合の案内。"""
    speech = kind == "speech"
    path = segment[kind + "_path"]
    state = segment["speech_export_state"] if speech else segment["srt_state"]
    state = state or ("valid" if path else "unexported")
    cell = subtitle_kind_cell(state, "srt_list")
    note = ""
    if path and state in ("failed", "held"):
        note = "再出力が必要"
    elif path and state == "none":
        note = "前回版を保持"
    elif speech and path and state == "valid":
        # 自動更新導入前に、出力後の再文字起こしが成功していた録画。
        saved, latest = segment["speech_srt_saved_at"], segment["speech_last_good_at"]
        if saved and latest and latest > saved:
            cell = {"cls": "part", "text": "再出力が必要"}
    return {**cell, "note": note}


def srt_sources(segment, comment_state: str | None) -> tuple[dict, dict]:
    """概要とタイムラインで、区間内の元データの収録とファイル出力を区別する。"""
    speech_state = segment["speech_state"]
    if speech_state == "completed" and not segment["transcript_generation"]:
        speech_state = "needs_transcription"

    def source(state, key, ready):
        return {**subtitle_kind_cell(state, key), "recorded": state == ready}

    return source(comment_state, "comment_list", "assigned"), source(speech_state, "speech_list", "completed")


def subtitle_matrix(row) -> list[dict]:
    """録画1件の字幕3種（コメント・文字起こし・ASS）のセル。"""
    cells = []
    raw_kinds = row.get("ass_kind_list") if isinstance(row, dict) else getattr(row, "ass_kind_list", None)
    ass_kinds = [None if part in {"", "-"} else part for part in raw_kinds.split(",")] if raw_kinds else []
    for key, name, labels in SUBTITLE_KINDS:
        raw = row.get(key) if isinstance(row, dict) else getattr(row, key, None)
        # 未生成は recorder.history が "-" で返す（"" は旧形式・試験用）。
        states = [None if part in {"", "-"} else part for part in raw.split(",")] if raw else []
        cell = subtitle_cell(states, labels)
        if key == "ass_list" and ass_kinds and cell["cls"] in ("ok", "part"):
            ext_count = sum(kind == "extended" for kind in ass_kinds)
            std_count = sum(kind == "standard" for kind in ass_kinds)
            if ext_count == len(ass_kinds):
                cell["text"] = f"{cell['text']}（拡張）"
            elif ext_count > 0:
                cell["text"] = f"{cell['text']}（拡張 {ext_count}/{len(ass_kinds)}）"
            elif std_count > 0:
                cell["text"] = f"{cell['text']}（標準）"
        cells.append({**cell, "name": name})
    return cells


# 録画一覧の「処理の流れ」（2026-12-15 利用者判断）。段の名前・記号・優先順。
FLOW_STAGES = (("video", "動画", "動画"), ("comment", "コメ", "コメント"), ("speech", "音声", "音声"), ("ass", "ASS", "ASS"))
FLOW_MARK = {"ok": "✓", "ext": "◆", "part": "!", "fail": "×", "run": "↻", "rec": "●", "none": "–"}
_WEEKDAYS = "月火水木金土日"


def video_stage(row: dict, active: dict | None) -> dict:
    """録画一覧の動画の段（保存結果）。録画中・取得中の行は進行中として示す。"""
    if active and not row.get("ended_at"):
        if active.get("stopping"):
            return {"cls": "run", "text": "停止処理中"}
        if active.get("receiving", active.get("recording")):
            return {"cls": "rec", "text": "取得中"}
        return {"cls": "run", "text": active.get("recording_label") or "取得中"}
    if not row.get("ended_at"):
        return {"cls": "part", "text": "中断"}
    if row.get("recording_failed"):
        return {"cls": "fail", "text": "録画失敗"}
    if row.get("held_count") and not row.get("file_count"):
        return {"cls": "part", "text": "保留"}
    if row.get("unverified_count") and row.get("file_count"):
        return {"cls": "part", "text": "一部のみ"}
    if row.get("file_count"):
        return {"cls": "ok", "text": "保存済み"}
    if row.get("comments"):
        return {"cls": "none", "text": "コメントのみ"}
    return {"cls": "part", "text": "録画なし"}


def _segment_breakdown(numbers: list[int], states: list[str | None], key: str, kinds: list[str | None] | None = None) -> str:
    """複数区間のときのツールチップの内訳（保存された区間番号）。"""
    parts = []
    for index, (number, state) in enumerate(zip(numbers, states)):
        text = subtitle_kind_cell(state, key)["text"]
        if key == "ass_list" and kinds and kinds[index] == "extended":
            text += "（拡張）"
        parts.append(f"区間{number} {text}")
    return "・".join(parts)


def _history_comment(row: dict, cell: dict, states: list[str]) -> dict:
    """確定動画がない間も、セッションの収集状態と確定欠損を表示する。"""
    state = row.get("comment_state")
    if row.get("origin") == "external" and state == "unsynced":
        # 取り込んだコメントの時刻の基準が未確定（通常録画の「同期不能」とは別。利用者が確定すると解消する）
        return {"cls": "part", "text": COMMENT_LABEL["unsynced"]}
    if not states and state:
        if state in COMMENT_DONE_STATES:
            cell = {"cls": "ok", "text": "収集完了"} if row.get("comments") else {"cls": "none", "text": "対象なし"}
        else:
            cell = subtitle_cell([state if state in COMMENT_SEGMENT_LABEL else "unknown"], COMMENT_SEGMENT_LABEL)
    if row.get("comment_gap") or state == "partial":
        if cell["cls"] in ("ok", "none"):
            return {"cls": "part", "text": COMMENT_LABEL["partial"]}
        # 同じ優先度の区間は先頭の状態が代表になる。欠損と同期不能が混在したら両方を残す。
        if cell["cls"] == "part":
            primary = states[0] if states else state
            if primary != "partial":
                cell["note"] = COMMENT_LABEL["partial"]
            elif "unsynced" in states:
                cell["note"] = COMMENT_SEGMENT_LABEL["unsynced"]
    return cell


def history_flow(row: dict, active: dict | None, segs: list | None = None) -> list[dict]:
    """「処理の流れ」の4段。各段は状態の分類・表示語・ツールチップ（読み上げと同じ文言）を持つ。

    旧画面の判定。新しい画面は webui.status.pipeline（5段）を使い、これは試験の比較元としてだけ残す
    （tests/test_webui_status.py・test_recordings_comment_matrix.py）。"""
    segs = segs or []
    ass_states = [
        "needs_regen" if seg.ass_needs_regen and seg.ass_state == "completed" else seg.ass_state
        for seg in segs
    ]
    if "needs_regen" in ass_states:
        row = {**row, "ass_list": ",".join(state or "-" for state in ass_states)}
    cells = subtitle_matrix(row)
    comment_states = row["comment_list"].split(",") if row.get("comment_list") else []
    cells[0] = _history_comment(row, cells[0], comment_states)
    stages = [video_stage(row, active), *cells]
    flow = []
    breakdowns = {}
    missing = []
    if len(segs) > 1:
        numbers = [seg.segment_no for seg in segs]
        if any(seg.ass_path and seg.ass_kind == "extended" for seg in segs):
            missing = [
                seg.segment_no for seg in segs
                if not (seg.ass_path and seg.ass_kind == "extended")
                and seg.speech_state not in ("empty", "pending", "running")
            ]
        if len(comment_states) == len(segs):
            breakdowns["comment"] = _segment_breakdown(numbers, comment_states, "comment_list")
        breakdowns["speech"] = _segment_breakdown(numbers, [seg.speech_state for seg in segs], "speech_list")
        breakdowns["ass"] = _segment_breakdown(numbers, ass_states, "ass_list", [seg.ass_kind for seg in segs])
    for (key, short, full), cell in zip(FLOW_STAGES, stages):
        cls = cell["cls"]
        if key == "ass" and cls == "ok" and "拡張" in cell["text"]:
            cls = "ext"
        tip = f"{full}：{cell['text']}"
        if key in breakdowns:
            tip += f"（{breakdowns[key]}）"
        # 元データの状態はそのままに、出力の問題だけを同じ段に添える。
        notes = []
        if cell.get("note"):
            notes.append(("warn", cell["note"]))
        if key in ("comment", "speech"):
            states = {seg.srt_state if key == "comment" else seg.speech_export_state for seg in segs}
            for state, tone in (("failed", "err"), ("held", "warn")):
                if state in states:
                    notes.append((tone, f"SRT出力{SRT_LABEL[state]}"))
        if notes:
            tip += "・" + "・".join(text for _, text in notes)
        if key == "ass" and missing:
            detail = "・".join(f"区間{no}" for no in missing) + "は拡張ASSなし"
            tip += f"・{detail}"
            notes.append(("muted", detail if len(missing) <= 2 else f"拡張ASSなし {len(missing)}区間"))
        flow.append({
            "key": key, "short": short, "cls": cls, "mark": FLOW_MARK[cls], "text": cell["text"], "notes": notes,
            # 対象の動画がない段は記号と段名だけにし、コメント収集状態は残す。
            "word": "" if cls in ("ok", "ext") or cell["text"] == "対象の動画なし" else cell["text"], "tip": tip,
        })
    return flow


def duration_bar(segs: list, gaps: list) -> dict | None:
    """長さの列の細い帯：区間の境界・ファイル内の欠落・時間の飛びの位置（0〜1000）。"""
    total = sum(max(seg.duration_ms or 0, 0) for seg in segs)
    if total <= 0:
        return None
    offsets: dict[int, int] = {}
    cuts, shifts = [], []
    position = 0
    for index, seg in enumerate(segs):
        if index:
            cuts.append(round(position * 1000 / total, 1))
        offsets[seg.segment_no] = position
        for shift in parse_timeline_shifts(seg.timeline_shifts_json):
            shifts.append(round((position + shift.media_ms) * 1000 / total, 1))
        position += max(seg.duration_ms or 0, 0)
    marks = []
    for gap in gaps:
        media = parse_media_gap_reason(gap.reason)
        if media and media[0] in offsets and media[1].end_ms > media[1].start_ms:
            start = offsets[media[0]] + media[1].start_ms
            marks.append((round(start * 1000 / total, 1), round((media[1].end_ms - media[1].start_ms) * 1000 / total, 1)))
    return {"cuts": cuts, "gaps": marks, "shifts": shifts}


def health_services(rows: list[dict], monitor: dict) -> dict:
    """取得の健全性をサービス1行・処理の列へ畳む（サービスが増えても行は1つずつ）。

    対象外の処理（ツイキャスの署名など）は None。連続失敗のあるサービスを先頭へ、次に失敗の残るサービス。
    """
    kinds = [(kind, health.KIND_LABEL[kind]) for kind in health.KINDS if any(row["kind"] == kind for row in rows)]
    order: list[str] = []
    cells: dict[str, dict] = {}
    for row in rows:
        if row["platform"] not in cells:
            order.append(row["platform"])
            cells[row["platform"]] = {}
        cells[row["platform"]][row["kind"]] = row
    services = []
    for index, platform in enumerate(order):
        own = cells[platform]
        services.append({
            "platform": platform,
            "cells": [own.get(kind) for kind, _ in kinds],
            "degraded": any(row["degraded"] for row in own.values()),
            "failing": any(row["streak"] for row in own.values()),
            "monitor": monitor.get(platform),
            "index": index,
        })
    services.sort(key=lambda s: (not s["degraded"], not s["failing"], s["index"]))
    return {
        "kinds": kinds,
        "services": services,
        "degraded": [row for row in rows if row["degraded"]],
        "failures": [row for row in rows if row["last_failure_at"] and not row["degraded"]],
    }


def monitor_resolved(state: str, reason: str | None = None) -> bool:
    """配信中件数を未確認にしないでよいか。配信不可は配信していない事実として扱う。"""
    return state in {"LIVE", "OFFLINE"} or (state == "UNKNOWN" and reason == USER_NOT_FOUND_REASON)


def watch_url(platform: str, normalized_id: str) -> str:
    """配信サービスの視聴ページ。未対応のサービスでは空文字（リンクを出さない）。"""
    try:
        return streamer_svc.canonical_watch_url(platform, normalized_id)
    except ValueError:
        return ""


def asset_version() -> str:
    digest = hashlib.sha256()
    for path in sorted((ROOT / "static").rglob("*")):
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


class _AssetBuffer:
    def __init__(self, data):
        self.file = BytesIO(data)

    async def seek(self, position):
        return self.file.seek(position)

    async def read(self, size):
        return self.file.read(size)


class _AssetResponse(FileResponse):
    @asynccontextmanager
    async def _open_file(self):
        # 同梱の小さなWeb資産だけ。取消時も開閉を含む1回の同期処理を管理側が回収する。
        yield _AssetBuffer(await asyncio.to_thread(Path(self.path).read_bytes))


class _WebAssets(StaticFiles):
    """Starletteのパス制約・条件付き応答・Rangeを使い、ファイル操作は管理対象に限る。"""

    async def check_config(self):
        if not await asyncio.to_thread(Path(self.directory).is_dir):
            raise RuntimeError("Web資産のディレクトリがありません")

    async def get_response(self, path, scope):
        if scope["method"] not in ("GET", "HEAD"):
            raise HTTPException(405, headers={"Allow": "GET, HEAD"})
        return await asyncio.to_thread(self._lookup, path, scope)

    def _lookup(self, path, scope):
        try:
            name, info = self.lookup_path(path)
        except PermissionError:
            raise HTTPException(401) from None
        except ValueError:
            raise HTTPException(404) from None
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
            raise HTTPException(404) from None
        if not info or not stat.S_ISREG(info.st_mode):
            raise HTTPException(404)
        response = _AssetResponse(name, stat_result=info)
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response


class Web:
    def __init__(self, service):
        self.service = service
        self._config_lock = threading.Lock()
        self._credential_locks = {ref: asyncio.Lock() for ref in ALL_LABELS}
        self.instagram_enabled = getattr(getattr(service, "recorder", None), "instagram", None) is not None
        viewer = self.recorder.instagram if self.instagram_enabled else None
        self.instagram_credentials = viewer.credentials if viewer else {}
        self.preparation = None
        self.instagram_login = None
        if not viewer and getattr(service, "allow_external", False) and not service.target.dedicated:
            from .instagram_trial import LOGIN_ENABLED

            if LOGIN_ENABLED:
                from .instagram_login import InstagramLogin

                self.instagram_login = InstagramLogin(service)
        if (getattr(getattr(service, "target", None), "dedicated", False)
                and not getattr(service, "allow_external", True)
                and (getattr(viewer, "web_required", False)
                     or (not viewer and service.settings["runtime"]["disable_scheduler"]))):
            from .instagram_preparation import CREDENTIALS, Preparation

            self.preparation = Preparation(service, viewer)
            if self.preparation.auth_only:
                self.instagram_enabled = False
            else:
                self.instagram_credentials = CREDENTIALS
        for ref in self.instagram_credentials:
            self._credential_locks[ref] = asyncio.Lock()
        self._sync_saves: dict[str, asyncio.Event] = {}
        self._diagnostic_lock = asyncio.Lock()
        self._diagnostic_snapshot = None
        self._diagnostic_expires = 0.0
        self._dashboard_diagnostics_lock = asyncio.Lock()
        self._dashboard_diagnostics_cache = None
        self._dashboard_diagnostics_expires = 0.0
        self._shell_capacity_cache = None
        self._shell_capacity_expires = 0.0
        self.asset_v = asset_version()
        self.pick_folder = pick_folder
        self.env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
        self.env.globals["instagram_enabled"] = self.instagram_enabled
        self.env.filters.update(
            dt=self.dt, dtms=self.dtms, ago=self.ago, reason_label=stored_reason_label, size=self.size, hms=self.hms, cue=self.cue_clock,
            svc=lambda v: SERVICE_LABEL.get(v, v),
            rec=lambda v: REC_LABEL.get(v, v),
            sp=lambda v: SPEECH_LABEL.get(v, v), ass=lambda v: ASS_LABEL.get(v, v),
            ext_ass=lambda v: EXTENDED_ASS_LABEL.get(v, v),
            cmt=lambda v: COMMENT_LABEL.get(v, v), mon=lambda v: MONITOR_LABEL.get(v, v),
            fname=lambda v: Path(v).name if v else "—",
            num=lambda v: "—" if v is None else f"{v:,}", iso=lambda v: v.isoformat(),
            show=lambda v: ("有効" if v else "無効") if isinstance(v, bool) else meta.display_token(v),
        )
        self.env.filters["who"] = self.who
        self.env.filters["elapsed"] = elapsed_label
        self.env.globals["author_modes"] = AUTHOR_MODES
        self.env.globals["external_raw_author"] = EXTERNAL_RAW_AUTHOR
        self.env.globals["external_platforms"] = EXTERNAL_PLATFORMS
        self.env.globals["wall_timing"] = segment_wall_timing
        self.env.globals["qs"] = lambda params, **extra: urlencode({k: v for k, v in {**params, **extra}.items() if v is not None and v != ""})
        self.env.globals["sub_cell"] = subtitle_kind_cell
        self.env.globals["srt_sources"] = srt_sources
        self.env.globals["srt_output_cell"] = srt_output_cell
        self.env.globals["srt_generation"] = srt_generation
        self.env.globals["extended_ass_generation"] = extended_ass_generation
        self.env.filters["dt_recent"] = self.dt_recent
        app = service.app
        # 新しい画面（webui/pages.py）の ES モジュールは相対 import で読み合うため、版ごとの URL から配る。
        app.mount(f"/static/v-{self.asset_v}", _WebAssets(directory=ROOT / "static"), name="static-versioned")
        app.mount("/static", _WebAssets(directory=ROOT / "static"), name="static")
        # 画面と部分更新はすべて webui/pages.py（ゼロベース再設計 R1）。ここは SSE・ライブ計測・API の経路だけを登録する。
        from .webui.pages import Pages
        self.pages = Pages(self)
        for path, handler in {
            "/partials/live-metrics": self.partial_live_metrics,
            "/api/v1/events": self.events_stream,
            "/api/v1/dashboard": self.api_dashboard, "/api/v1/system": self.api_system,
            "/api/v1/sessions": self.api_sessions, "/api/v1/sessions/{session_id}": self.api_session,
            "/api/v1/streamers": self.api_streamers_list, "/api/v1/speech": self.api_speech_list,
            "/api/v1/models": self.api_models_list, "/api/v1/setup/status": self.api_setup_status,
            "/api/v1/settings": self.api_settings,
            "/api/v1/credentials/{ref}/state": self.api_secret_state,
            "/api/v1/storage/reconcile/latest": self.api_reconcile_latest,
            "/api/v1/storage/migrations/latest": self.api_migration_latest,
            "/api/v1/diagnose": self.api_diagnose,
        }.items():
            app.add_api_route(path, handler, methods=["GET"], response_class=HTMLResponse if not path.startswith("/api") else JSONResponse)
        app.add_api_route("/api/v1/sessions/instant", self.api_instant, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/sessions/instant/{request_id}", self.api_instant_result, methods=["GET"])
        app.add_api_route("/api/v1/sessions/{session_id}/stop", self.api_stop, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/sessions/{session_id}", self.api_session_delete, methods=["DELETE"])
        app.add_api_route("/api/v1/sessions/{session_id}/retitle", self.api_session_retitle, methods=["POST"])
        app.add_api_route("/api/v1/storage/reconcile", self.api_reconcile_start, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/storage/reconcile/cancel", self.api_reconcile_cancel, methods=["POST"])
        app.add_api_route("/api/v1/backups", self.api_backup_create, methods=["POST"], status_code=201)
        app.add_api_route("/api/v1/backups/restore", self.api_backup_restore, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/backups/restore", self.api_backup_restore_cancel, methods=["DELETE"])
        app.add_api_route("/api/v1/storage/migrations", self.api_migration_start, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/storage/migrations/cancel", self.api_migration_cancel, methods=["POST"])
        app.add_api_route("/api/v1/streamers", self.api_streamer_create, methods=["POST"], status_code=201)
        app.add_api_route("/api/v1/streamers/{streamer_id}", self.api_streamer_update, methods=["PATCH"])
        app.add_api_route("/api/v1/streamers/{streamer_id}", self.api_streamer_delete, methods=["DELETE"])
        app.add_api_route("/api/v1/streamers/order", self.api_streamers_order, methods=["PUT"])
        app.add_api_route("/api/v1/streamers/order-mode", self.api_streamers_order_mode, methods=["PUT"])
        app.add_api_route("/api/v1/streamers/{streamer_id}/check", self.api_streamer_check, methods=["POST"])
        app.add_api_route("/api/v1/voice-profiles", self.api_profile_create, methods=["POST"], status_code=201)
        app.add_api_route("/api/v1/voice-profiles/{profile_id}", self.api_profile_rename, methods=["PATCH"])
        app.add_api_route("/api/v1/voice-profiles/{profile_id}", self.api_profile_delete, methods=["DELETE"])
        app.add_api_route("/api/v1/voice-profiles/{profile_id}/samples/{sample_id}", self.api_sample_delete, methods=["DELETE"])
        app.add_api_route("/api/v1/voice-profiles/{profile_id}/reextract", self.api_profile_reextract, methods=["POST"])
        app.add_api_route("/api/v1/streamers/{streamer_id}/profile", self.api_streamer_link, methods=["PUT"])
        app.add_api_route("/api/v1/streamers/{streamer_id}/profile", self.api_streamer_unlink, methods=["DELETE"])
        app.add_api_route("/api/v1/segments/{segment_id}/voice-samples", self.api_voice_register, methods=["POST"])
        app.add_api_route("/api/v1/segments/{segment_id}/voice-overlap", self.api_voice_overlap, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/segments/{segment_id}/voice-candidates", self.api_voice_candidates, methods=["POST"], status_code=202)
        app.add_api_route(
            "/api/v1/voice-samples/{sample_id}/preview", self.api_voice_sample_preview,
            methods=["GET"], response_class=Response,
        )
        app.add_api_route("/api/v1/segments/{segment_id}/comment-srt", self.api_regen_comment_srt, methods=["POST"])
        app.add_api_route("/api/v1/segments/{segment_id}/comment-sync", self.api_save_comment_sync, methods=["POST"])
        app.add_api_route("/api/v1/segments/{segment_id}/speech-srt", self.api_export_speech_srt, methods=["POST"])
        app.add_api_route("/api/v1/segments/{segment_id}/comment-srt", self.api_delete_srt, methods=["DELETE"])
        app.add_api_route("/api/v1/segments/{segment_id}/speech-srt", self.api_delete_srt, methods=["DELETE"])
        app.add_api_route("/api/v1/segments/{segment_id}/speech", self.api_regen_speech, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/segments/{segment_id}/ass", self.api_ass, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/segments/{segment_id}/ass", self.api_delete_ass, methods=["DELETE"])
        app.add_api_route("/api/v1/segments/{segment_id}/speech/cancel", self.api_cancel_speech, methods=["POST"])
        app.add_api_route("/api/v1/segments/{segment_id}/ass/cancel", self.api_cancel_ass, methods=["POST"])
        app.add_api_route(
            "/api/v1/segments/{segment_id}/speech-cues/{cue_id}/preview", self.api_speech_preview,
            methods=["GET"], response_class=Response,
        )
        app.add_api_route(
            "/api/v1/segments/{segment_id}/ass/events/{event_id}/preview", self.api_ass_event_preview,
            methods=["GET"], response_class=Response,
        )
        app.add_api_route("/api/v1/speech/retry-failed", self.api_retry_failed_speech, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/models/{model_name}/download", self.api_model_download, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/setup/prepare", self.api_setup_prepare, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/setup/cancel", self.api_setup_cancel, methods=["POST"])
        app.add_api_route("/api/v1/settings", self.api_save_settings, methods=["PUT"])
        app.add_api_route("/api/v1/ui/page-size", self.api_save_page_size, methods=["PUT"])
        app.add_api_route("/api/v1/settings/recording-root/browse", self.api_browse_recording_root, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/browse", self.api_browse_recording_root, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/scan", self.api_external_scan, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/import", self.api_external_import, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/external-videos/import", self.api_external_import_status, methods=["GET"])
        app.add_api_route("/api/v1/external-videos/import/cancel", self.api_external_import_cancel, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/{session_id}/profile", self.api_external_profile, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/{session_id}/comment-sync/preview", self.api_external_sync_preview, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/{session_id}/comment-sync", self.api_external_sync_confirm, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/regeneration/plan", self.api_external_regen_plan, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/regeneration/cancel", self.api_external_regen_cancel, methods=["POST"])
        app.add_api_route("/api/v1/external-videos/regeneration", self.api_external_regen, methods=["POST"], status_code=202)
        if self.preparation:
            app.add_api_route("/api/v1/instagram/trial", self.api_instagram_status, methods=["GET"])
            app.add_api_route("/api/v1/instagram/trial", self.api_instagram_trial, methods=["POST"])
        if self.instagram_login:
            app.add_api_route("/api/v1/instagram/login", self.instagram_login.status, methods=["GET"])
            app.add_api_route("/api/v1/instagram/login", self.api_instagram_login, methods=["POST"])
        app.add_api_route("/api/v1/credentials/{ref}", self.api_secret_write, methods=["PUT"])
        app.add_api_route("/api/v1/credentials/{ref}", self.api_secret_delete, methods=["DELETE"])

    # ------------------------------------------------------------ 共通変換器
    @property
    def settings(self):
        return self.service.settings

    @property
    def recorder(self):
        return self.service.recorder

    def zone(self):
        return ZoneInfo(self.settings["web"]["display_timezone"])

    def dt(self, value, fmt="%m/%d %H:%M:%S"):
        if not value:
            return "—"
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        return value.astimezone(self.zone()).strftime(fmt)

    def dt_recent(self, value, now=None):
        """表示タイムゾーンで今日なら時刻だけ、それより前は月日も付ける（狭いセル向け）。"""
        if not value:
            return "—"
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        zone = self.zone()
        local = value.astimezone(zone)
        today = (now or datetime.now(UTC)).astimezone(zone).date()
        return local.strftime("%H:%M" if local.date() == today else "%m/%d %H:%M")

    def ago(self, value, now=None):
        """新しさが大事な時刻の相対表記。1日以上前・未来は空文字（呼び出し側が絶対日時だけを出す）。"""
        if not value:
            return "未確認"
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        seconds = ((now or datetime.now(UTC)) - value).total_seconds()
        if seconds < 0 or seconds >= 86400:
            return ""
        if seconds < 60:
            return f"{int(seconds)}秒前"
        if seconds < 3600:
            return f"{int(seconds // 60)}分前"
        return f"{int(seconds // 3600)}時間前"

    @staticmethod
    def probe_reason(reason):
        """配信確認の失敗理由（短い内部コードまたは文）を利用者向けにする。"""
        if not reason:
            return ""
        if reason == USER_NOT_FOUND_REASON:
            return "ユーザーが見つかりません"
        return stored_reason_label(reason, "応答を確認できませんでした")

    def dtms(self, value, fmt="%H:%M:%S"):
        if not value:
            return "—"
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        local = value.astimezone(self.zone())
        return f"{local.strftime(fmt)}.{local.microsecond // 1000:03d}"

    @staticmethod
    def cue_clock(value):
        if value is None:
            return "—"
        milliseconds = int(value)
        sign = "-" if milliseconds < 0 else ""
        milliseconds = abs(milliseconds)
        hours, rem = divmod(milliseconds, 3_600_000)
        minutes, rem = divmod(rem, 60_000)
        seconds, millis = divmod(rem, 1000)
        return f"{sign}{hours:02}:{minutes:02}:{seconds:02}.{millis:03}"

    @staticmethod
    def size(value):
        if value is None:
            return "—"
        if value < 1024**2:
            return f"{value / 1024:.0f} KiB"
        if value < GIB:
            return f"{value / 1024**2:.1f} MiB"
        return f"{value / GIB:.2f} GiB" if value < 1024 * GIB else f"{value / 1024**4:.2f} TiB"

    @staticmethod
    def hms(seconds, *, ms=False):
        if seconds is None:
            return "—"
        total = int(seconds / 1000 if ms else seconds)
        return f"{total // 3600:02}:{total % 3600 // 60:02}:{total % 60:02}"

    @pass_context
    def who(self, context, row, with_id: bool = False) -> str:
        """配信者の表示名。登録の表示名を主とし、無ければ正規ID（UI§8.1.1、要求§5.1.1）。

        with_id は「表示名 @ID」。表示名が未設定・IDと同じならIDだけ。
        """
        getattr_ = context.environment.getattr
        platform, account = getattr_(row, "platform"), getattr_(row, "account")
        cache = context.get("_names")
        if cache is None:
            return account
        if "map" not in cache:
            # 一覧から外した配信者も表示名を残すため、論理削除行も含める。描画ごとに1回だけ読む。
            with self.service.engine.connect() as connection:
                cache["map"] = {
                    (row.platform, row.normalized_id): row.display_name
                    for row in connection.execute(sa.select(
                        streamers.c.platform, streamers.c.normalized_id, streamers.c.display_name,
                    )).all()
                }
        name = (cache["map"].get((platform, account)) or "").strip()
        if not name or name == account:
            return account
        return f"{name} @{account}" if with_id else name

    def render(self, name: str, status: int = 200, **context):
        context.setdefault("_names", {})
        body = self.env.get_template(name).render(**context)
        return HTMLResponse(body, status_code=status)

    def nav_counts(self) -> dict:
        """ナビの件数（配信者の登録数・録画の件数）。読めないときは出さない。1回の問い合わせで両方を数える。"""
        try:
            with self.service.engine.connect() as connection:
                users, films = connection.execute(sa.select(
                    sa.select(sa.func.count()).select_from(streamers).where(
                        streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
                    ).scalar_subquery(),
                    # 録画一覧と同じ条件（終了した録画、または録画中でないもの）で数える。
                    sa.select(sa.func.count()).select_from(sessions).where(
                        sa.or_(sessions.c.ended_at.is_not(None), sessions.c.recording_state != "active"),
                    ).scalar_subquery(),
                )).one()
                users, films = users or 0, films or 0
        except Exception:
            logger.debug("nav counts failed", exc_info=True)
            return {}
        return {"users": users, "film": films}

    def shell_capacity(self) -> dict | None:
        """サイドバー下部の1行メーター（保存先の空き）。内訳はシステム画面だけに置く。
        容量の集計は字幕ファイルを1件ずつ調べるため、画面の描画や部分更新のたびには行わず、
        保存先・最低空き容量が同じ間は容量確認の間隔（maintenance.disk_check_interval_seconds）だけ使い回す。"""
        key = (str(self.recorder.recording), self.settings["storage"]["min_free_gib"])
        now = time.monotonic()
        if self._shell_capacity_cache is not None and self._shell_capacity_cache[0] == key and now < self._shell_capacity_expires:
            return self._shell_capacity_cache[1]
        try:
            cap = self.capacity()
        except Exception:
            logger.debug("shell capacity failed", exc_info=True)
            return None
        cap["low"] = cap["free"] is not None and cap["free"] < cap["min_free"] * GIB
        self._shell_capacity_cache = (key, cap)
        self._shell_capacity_expires = now + self.settings["maintenance"]["disk_check_interval_seconds"]
        return cap

    def _filter_platforms(self) -> tuple[str, ...]:
        """ローカル試験入力は専用試験対象だけ。"""
        if self.service.target.dedicated:
            return tuple(SERVICE_LABEL)
        return tuple(key for key in SERVICE_LABEL if key != "fixture")

    def _split_broadcaster(self, raw: str) -> tuple[str, str]:
        """配信者の選択値は「サービス/ID」。空は絞り込みなし。"""
        text = (raw or "").strip()
        if not text:
            return "", ""
        platform, sep, account = text.partition("/")
        if not sep or platform not in self._filter_platforms() or not account or "/" in account or len(account) > 100:
            raise Rejected(422, "配信者の指定が不正です")
        return platform, account

    def _narrow_broadcaster(self, platform: str, raw_account: str) -> tuple[str, str, bool]:
        """サービス欄と配信者の選択を重ねる。食い違うときは結果なし。"""
        chosen_platform, account = self._split_broadcaster(raw_account)
        if chosen_platform and platform and chosen_platform != platform:
            return platform, account, True
        return (chosen_platform or platform), account, False

    def profile_choices(self) -> list[dict]:
        """外部動画だけを持つ配信者も選べるようにする。"""
        with self.service.engine.connect() as connection:
            rows = connection.execute(sa.select(speaker_profiles.c.id, speaker_profiles.c.name).order_by(speaker_profiles.c.name))
            return [{"value": f"profile/{row.id}", "label": row.name} for row in rows]

    def broadcaster_choices(self, selected: str = "", *, show_platform: bool = False) -> list[dict]:
        """セッションが残る配信者。登録、一覧から外した人、インスタント録画だけの人をサービスとIDで一件にする。"""
        stmt = (
            sa.select(broadcasts.c.platform, broadcasts.c.account, sa.func.max(streamers.c.display_name))
            .select_from(
                broadcasts.join(sessions, sessions.c.broadcast_id == broadcasts.c.id).outerjoin(
                    streamers, sa.and_(
                        streamers.c.platform == broadcasts.c.platform,
                        streamers.c.normalized_id == broadcasts.c.account,
                    ),
                )
            )
            .group_by(broadcasts.c.platform, broadcasts.c.account)
        )
        allowed = self._filter_platforms()
        stmt = stmt.where(broadcasts.c.platform.in_(allowed))
        with self.service.engine.connect() as connection:
            rows = [tuple(row) for row in connection.execute(stmt).all()]
            if selected and not selected.startswith("profile/") and selected not in {f"{p}/{a}" for p, a, _ in rows}:
                # 配信者一覧の「履歴」など、録画の無い配信者が選ばれたときも登録の表示名で一件にする。
                try:
                    platform, account = self._split_broadcaster(selected)
                except Rejected:
                    platform, account = "", ""
                if platform:
                    name = connection.execute(
                        sa.select(sa.func.max(streamers.c.display_name)).where(
                            streamers.c.platform == platform, streamers.c.normalized_id == account,
                        )
                    ).scalar()
                    rows.append((platform, account, name))
        choices = []
        for platform, account, name in rows:
            label = (name or "").strip() or account
            if show_platform:
                label += f"（{SERVICE_LABEL[platform]}）"
            choices.append({"value": f"{platform}/{account}", "label": label})
        choices.sort(key=lambda item: (item["label"].casefold(), item["value"]))
        return choices

    # ------------------------------------------------------------ 読取モデル
    def capacity(self):
        totals = self.recorder.totals()
        managed = totals["managed_bytes"]
        free = totals["free_bytes"]
        span = None if free is None else managed + free
        percent = None if not span else min(100, round(managed / span * 100))
        return {"managed": managed, "percent": percent, "free": free,
                "min_free": self.settings["storage"]["min_free_gib"], "totals": totals}

    def dashboard_activity(self):
        rows = self.recorder.active_rows()
        now = datetime.now(UTC)
        for row in rows:
            row["elapsed"] = (now - row["started"]).total_seconds()
        sizes = [row["size_bytes"] for row in rows if row["size_bytes"] is not None]
        recording = [row for row in rows if row["receiving"]]
        with self.service.engine.connect() as connection:
            registered = connection.execute(sa.select(
                streamers.c.platform, streamers.c.normalized_id, streamers.c.monitor_state, streamers.c.last_error,
            ).where(streamers.c.registered.is_(True), streamers.c.archived_at.is_(None), streamers.c.monitoring_enabled.is_(True))).all()
            registered_total = connection.scalar(sa.select(sa.func.count()).select_from(streamers).where(
                streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
            )) or 0
            speech_counts = dict(connection.execute(
                sa.select(segments.c.speech_state, sa.func.count()).where(segments.c.state == "valid").group_by(segments.c.speech_state)
            ).all())
            ext_counts = dict(connection.execute(
                sa.select(segments.c.ass_state, sa.func.count())
                .where(segments.c.state == "valid", segments.c.ass_attempt_kind == "extended")
                .group_by(segments.c.ass_state)
            ).all())
            suppressed = suppressed_reasons(connection)
        live = {(r.platform, r.normalized_id) for r in registered if r.monitor_state == "LIVE"}
        live.update((r["platform"], r["account"]) for r in rows if r["broadcast_id"] is not None and not r["broadcast_ended"])
        monitored = None if self.settings["runtime"]["disable_scheduler"] else len(registered)
        live_count = len(live) if live or (monitored and all(monitor_resolved(r.monitor_state, r.last_error) for r in registered)) else None
        kpi = {"recording": len(recording), "elapsed": sum(row["elapsed"] for row in recording),
               "size": sum(sizes) if sizes else None, "comments": sum(row["comments"] for row in rows),
               "monitored": monitored, "registered": registered_total, "live": live_count,
               "collecting": sum(row["comment_state"] == "active" and not row["stopping"] for row in rows),
               "speech_pending": speech_counts.get("pending", 0) + ext_counts.get("pending", 0),
               "speech_running": speech_counts.get("running", 0) + ext_counts.get("running", 0),
               "extended_ass_active": ext_counts.get("pending", 0) + ext_counts.get("running", 0)}
        # ホームの要対応に出す字幕の失敗件数（音声字幕と拡張ASSの失敗・保留）。公開APIの kpi には含めない。
        subtitle_failed = sum(counts.get(key, 0) for counts in (speech_counts, ext_counts) for key in ("failed", "blocked"))
        suppressed_live = [
            {"platform": platform, "account": account, "message": SUPPRESS_NOTICE.get(reason, "この配信の自動録画は止めています。")}
            for (platform, account), reason in suppressed.items()
            if (platform, account) in live
        ]
        return {"rows": rows, "kpi": kpi, "suppressed_live": suppressed_live, "subtitle_failed": subtitle_failed}

    def _active_voice_job(self) -> dict | None:
        voices = getattr(self.service, "voices", None)
        return voices.active_job() if voices is not None else None

    def _annotate_voice_rows(self, rows: list[dict], voice_job: dict | None = None) -> list[dict]:
        job = voice_job if voice_job is not None else self._active_voice_job()
        if job and job.get("session_id"):
            for row in rows:
                if row.get("id") == job["session_id"]:
                    row["voice_activity"] = job["label"]
        return rows

    def dashboard_model(self):
        # ホームの直近の録画は通常録画だけ。外部動画（取り込んだ過去の動画）は録画一覧で扱う。
        history, _ = self.recorder.history(1, 5, None, None, origin="recording")
        self._annotate_voice_rows(history)
        available, reason = self.recorder.availability()
        return {**self.dashboard_activity(), "history": history, "capacity": self.capacity(),
                "available": available, "reason": reason, "failures": list(self.recorder.failures)[:3],
                "system": self.system_model()}

    def home_head(self, activity: dict | None = None) -> dict:
        """ホームの見出し行（監視・配信の件数と最大監視間隔）と、保存先が使えないときの帯。"""
        available, reason = self.recorder.availability()
        activity = activity or self.dashboard_activity()
        return {"available": available, "reason": reason, "kpi": activity["kpi"],
                "media_ready": self.service.recording_ready, "recording_root": str(self.recorder.recording),
                "monitor_span": self.monitor_span()}

    def home_attention(self, summary: dict | None, activity: dict | None = None, cap: dict | None = None) -> dict:
        """ホームの「要対応」。原因と次の操作を1か所へ集める。初回は同じ位置に「はじめに」を出す。
        activity・cap は同じリクエストで求めた値を使い回す（無ければここで求める）。
        字幕の失敗件数は区間の状態の集計（activity）から数え、容量の集計（cap、間隔ごとに使い回す）に頼らない。"""
        system = self.system_model(with_retry=False)
        activity = activity or self.dashboard_activity()
        cap = cap or self.shell_capacity()
        available, reason = self.recorder.availability()
        ready_models = [m for m in system["models"] if m.get("state") == "ready"]
        with self.service.engine.connect() as connection:
            by_platform = dict(connection.execute(sa.select(streamers.c.platform, sa.func.count()).where(
                streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
            ).group_by(streamers.c.platform)).all())
            has_history = connection.scalar(sa.select(sa.func.count()).select_from(sessions)) or 0
        registered = sum(by_platform.values())
        first_run = not registered and not has_history
        items = self._attention_items(system, activity, cap, available, reason, ready_models, by_platform, summary)
        if first_run:
            setup_st = self.service.models.setup_status()
            core_pack = next((p for p in setup_st["packs"] if p["id"] == "speech_core"), None)
            align_pack = next((p for p in setup_st["packs"] if p["id"] == "alignment"), None)
            setup_ready = bool(ready_models) and (core_pack is None or core_pack["state"] == "ready")
            setup_running = bool(setup_st.get("active") and (setup_st["active"]["running"] or setup_st["active"]["waiting"]))
            setup_detail_parts = []
            if setup_st["environment"]["has_gpu"]:
                gpu_label = setup_st["environment"]["gpu_name"] or "NVIDIA GPU"
                setup_detail_parts.append(f"{gpu_label} 検出")
            if core_pack and core_pack["remaining_bytes"] > 0:
                total_need = core_pack["remaining_bytes"] + (
                    align_pack["remaining_bytes"] if align_pack and align_pack["default_checked"] else 0
                )
                setup_detail_parts.append(f"目安 {self.size(total_need)}")
            setup_detail = " · ".join(setup_detail_parts) if setup_detail_parts else "話した言葉を字幕にするのに必要です"
            default_packs = [p["id"] for p in setup_st["packs"] if p["default_checked"]] or ["speech_core"]
            steps = [
                {"done": bool(system["media_ready"]), "title": "保存先を確認する" if not system["media_ready"] else "保存先を確認しました",
                 "detail": system["root"] + (f" · 空き {self.size(cap['free'])}" if cap and cap["free"] is not None else ""),
                 "href": "/settings#cat-0", "label": "変更" if system["media_ready"] else "設定する"},
                {"done": False, "title": "監視する配信者を追加する", "detail": "配信が始まると自動で録画します",
                 "href": "/streamers", "label": "配信者を追加", "primary": True},
                {"done": setup_ready,
                 "title": "AI機能の準備が完了しました" if setup_ready else ("AI機能を準備しています" if setup_running else "AI機能を準備する（音声字幕など）"),
                 "detail": setup_detail, "href": "/settings#models",
                 "label": "確認" if setup_ready else ("進捗を見る" if setup_running else "詳細"),
                 "prepare_packs": [] if setup_ready or setup_running else default_packs},
                {"done": bool(system["twitcasting"]), "title": "ツイキャスの認証情報を登録する" if not system["twitcasting"] else "ツイキャスの認証情報を登録しました",
                 "detail": "ツイキャスの配信者を監視するときだけ必要です", "href": "/settings#credentials", "label": "登録する" if not system["twitcasting"] else "確認"},
            ]
            # 初回は手順と重なるお知らせ（認証情報・モデル）を出さず、実際の失敗・警告だけを添える。
            return {"setup": steps, "entries": [item for item in items if item["level"] != "info"]}
        return {"setup": None, "entries": items}

    def _attention_items(self, system, activity, cap, available, reason, ready_models, by_platform, summary) -> list[dict]:
        items: list[dict] = []
        for row in system["health"]:
            if row["degraded"]:
                items.append({
                    "level": "err", "title": f"{SERVICE_LABEL.get(row['platform'], row['platform'])}の{row['kind_label']}が {row['streak']} 回続けて失敗しています",
                    "detail": stored_reason_label(row["last_reason"]) + (f" · 最終 {self.dt(row['last_failure_at'], '%H:%M')}" if row["last_failure_at"] else ""),
                    "links": [("ログ", f"/system/logs?{urlencode({'level': 'WARNING'})}", "ghost"), ("システム", "/system#acq-title", "")],
                })
        for failure in list(self.recorder.failures)[:3]:
            items.append({
                "level": "err", "title": f"{SERVICE_LABEL.get(failure['platform'], failure['platform'])}（{failure['account']}）の録画を開始できませんでした",
                "detail": f"{failure['reason']} · {self.dt(failure['at'], '%H:%M:%S')}", "links": [],
            })
        failed = activity["subtitle_failed"]
        if failed:
            items.append({
                "level": "err", "title": f"字幕 {failed:,} 件が失敗しました",
                "detail": "失敗した録画を開いて原因を確認し、再生成できます",
                "links": [("録画を見る", "/recordings?need=attention", "")],
            })
        if not available and reason and "保守モード" in reason:
            items.append({"level": "warn", "title": "新規録画を止めています（保守モード）", "detail": reason, "links": []})
        for item in activity["suppressed_live"]:
            items.append({
                "level": "warn", "title": f"{SERVICE_LABEL.get(item['platform'], item['platform'])}（{item['account']}）の自動録画を止めています",
                "detail": item["message"], "links": [],
            })
        if cap and cap["low"]:
            items.append({
                "level": "warn", "title": "保存先の空きが最低空き容量を下回っています",
                "detail": f"空き {self.size(cap['free'])} · 最低 {cap['min_free']} GiB",
                "links": [("保存先", "/system#storage-title", "")],
            })
        alerts = (summary or {}).get("recent_alerts") or {}
        if alerts.get("errors"):
            since = alerts["since_local"]
            items.append({
                "level": "warn", "title": f"直近24時間にエラーが {alerts['errors']:,} 件あります",
                "detail": f"警告 {alerts['warnings']:,} 件" if alerts.get("warnings") is not None else "",
                "links": [("ログ", f"/system/logs?{urlencode({'level': 'ERROR', 'date_from': since})}", "")],
            })
        if by_platform.get("twitcasting") and not system["twitcasting"]:
            items.append({
                "level": "info", "title": "ツイキャスの認証情報が未登録です",
                "detail": f"ツイキャスの配信者は監視できません（{by_platform['twitcasting']:,}名）",
                "links": [("登録する", "/settings#credentials", "")],
            })
        if not ready_models:
            items.append({
                "level": "info", "title": "音声字幕のモデルが未取得です", "detail": "話した言葉を字幕にするのに必要です",
                "links": [("取得", "/settings#models", "")],
            })
        return items

    def monitor_span(self) -> dict:
        """監視ONの登録者から、サービス別の確認間隔と、その最長を返す。"""
        mon = self.settings["monitoring"]
        with self.service.engine.connect() as connection:
            counted = connection.execute(sa.select(streamers.c.platform, sa.func.count()).where(
                streamers.c.registered.is_(True),
                streamers.c.archived_at.is_(None),
                streamers.c.monitoring_enabled.is_(True),
            ).group_by(streamers.c.platform)).all()
        counts = {row[0]: int(row[1]) for row in counted}
        with self.recorder.lock:
            twitcasting_live = any(item.platform == "twitcasting" for item in self.recorder.active.values())
        services = []
        longest = None
        for platform, label in (("tiktok", "TikTok"), ("twitcasting", "ツイキャス")):
            count = counts.get(platform, 0)
            halved = platform == "twitcasting" and twitcasting_live and count > 0
            seconds = max_patrol_interval_seconds(
                mon[f"{platform}_monitor_rate"],
                mon[f"{platform}_per_streamer_interval_seconds"],
                count,
                halved=halved,
            )
            if count == 0 or seconds is None:
                text = "対象なし"
            else:
                note = f"{count}人" + ("・録画中" if halved else "")
                text = f"{_span_seconds(seconds)}（{note}）"
            item = {"label": label, "text": text, "seconds": seconds}
            services.append(item)
            if seconds is not None and (longest is None or seconds > longest["seconds"]):
                longest = item
        if longest is None:
            closed = "対象なし"
        else:
            closed = f"{longest['label']} {longest['text']}"
        return {"closed": closed, "services": services}

    def system_model(self, *, with_retry: bool = True):
        """with_retry=False は失敗の一括再試行の件数（区間の集計）を省く。既定（True）で呼ぶのはシステム画面本体と _system_body。省くのは再試行の件数を使わない呼び出し（ダッシュボードの活動・システムの保存先／設定の部分更新・api_system）。"""
        service = self.service
        names = self.settings["credentials"]
        tools = service.tools
        return {
            "uptime": time.monotonic() - service.started, "instance_id": service.instance_id, "root": str(service.target.root),
            "dedicated": service.target.dedicated, "tools": tools, "tools_error": service.tools_error,
            "streamlink": version("streamlink"), "media_ready": service.recording_ready,
            "scheduler_disabled": self.settings["runtime"]["disable_scheduler"],
            "twitcasting": all(service.secrets.get(names[k]) for k in ("twitcasting_client_id_env", "twitcasting_client_secret_env")),
            "interrupted": service.interrupted,
            "speech_retryable": service.subtitles.list_segments(page=1, size=1)[2]["failed"] if with_retry else None,
            "retention": service.last_retention,
            "monitor": service.monitor.diagnostics(),
            "models": service.models.list_models(),
            "speech_device": self.settings["subtitles"]["speech"]["speech_device"],
            "speech_model": self.settings["subtitles"]["speech"]["speech_model"],
            "health": self._health_rows(),
            # 必須の認証情報（ツイキャス・署名）だけを未登録として示す。任意のトークンは設定で確認する。
            "missing_secrets": [
                s for s in self.secret_states(LABELS) if s["state"] in ("unset", "unreadable")
            ],
        }

    def _health_rows(self) -> list[dict]:
        try:
            return health.snapshot(self.service.engine)
        except Exception:
            logger.debug("health snapshot failed", exc_info=True)
            return []

    def _saved_page_size(self) -> int | None:
        try:
            with self.service.engine.connect() as connection:
                raw = connection.scalar(sa.select(app_state.c.value).where(app_state.c.key == "ui_page_size"))
            if raw is None:
                return None
            value = int(raw)
            limit = self.settings["web"]["max_page_size"]
            return value if 1 <= value <= limit else None
        except (OSError, ValueError, sa.exc.SQLAlchemyError):
            return None

    def _page_params(self, request: Request):
        params = request.query_params
        size_limit = self.settings["web"]["max_page_size"]
        try:
            page = int(params.get("page", "1"))
            if "page_size" in params or "size" in params:
                size = int(params.get("page_size", params.get("size", "")))
            else:
                size = self._saved_page_size() or int(self.settings["web"]["default_page_size"])
        except ValueError:
            raise Rejected(422, "ページ指定が不正です") from None
        if page < 1 or not 1 <= size <= size_limit or page > 10**6:
            raise Rejected(422, "ページ指定が範囲外です")
        return page, size

    async def api_save_page_size(self, request: Request):
        """一覧の共通表示件数を app_state へ保存する（TOML 既定値は変えない）。"""
        body = await self.read_json(request)
        if set(body) != {"page_size"} or type(body.get("page_size")) is not int:
            raise Rejected(422, "page_size は整数で指定してください")
        size = body["page_size"]
        size_limit = self.settings["web"]["max_page_size"]
        if not 1 <= size <= size_limit:
            raise Rejected(422, f"page_size は 1〜{size_limit} の範囲で指定してください")
        return await asyncio.to_thread(self._save_page_size, size)

    def _save_page_size(self, size):
        with self.service.engine.begin() as connection:
            updated = connection.execute(
                app_state.update().where(app_state.c.key == "ui_page_size").values(value=str(size))
            ).rowcount
            if not updated:
                connection.execute(app_state.insert().values(key="ui_page_size", value=str(size)))
        return {"page_size": size}

    def _date_param(self, value: str | None) -> str:
        if not value:
            return ""
        text = value.strip().replace("/", "-")
        if not DATE_RE.fullmatch(text):
            raise Rejected(422, "日付は YYYY/MM/DD で指定してください")
        try:
            parsed = date.fromisoformat(text)
        except ValueError:
            raise Rejected(422, "存在しない日付です") from None
        return parsed.isoformat()

    def _log_range_utc(self, date_from: str, date_to: str) -> tuple[str | None, str | None]:
        """ログの日付または日時を、表示タイムゾーンのUTC境界へ変換する。終了は指定した単位の終わり未満。"""
        start = _parse_log_when(date_from)
        end = _parse_log_when(date_to)
        zone = self.zone()
        start_at = _log_inclusive(start, zone) if start else None
        end_bound = _log_exclusive(end, zone) if end else None
        if start_at is not None and end_bound is not None and start_at >= end_bound:
            raise Rejected(422, "開始は終了以前を指定してください")
        return (
            start_at.isoformat() if start_at is not None else None,
            end_bound.isoformat() if end_bound is not None else None,
        )

    def _date_range_utc(self, date_from: str, date_to: str) -> tuple[str | None, str | None]:
        """表示タイムゾーンのYYYY-MM-DDを厳密解釈し、[from 00:00, (to+1d) 00:00) のUTC境界へ変換する。"""
        d_from = date.fromisoformat(date_from) if date_from else None
        d_to = date.fromisoformat(date_to) if date_to else None
        if d_from and d_to and d_from > d_to:
            raise Rejected(422, "開始日は終了日以前を指定してください")
        tz = self.zone()
        start_utc = datetime(d_from.year, d_from.month, d_from.day, tzinfo=tz).astimezone(UTC).isoformat() if d_from else None
        end_utc = None
        if d_to:
            try:
                next_day = d_to + timedelta(days=1)
            except OverflowError:
                raise Rejected(422, "日付が扱える範囲を超えています") from None
            end_utc = datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz).astimezone(UTC).isoformat()
        return start_utc, end_utc

    # ------------------------------------------------------------ ページ
    def _dashboard_diagnostics(self):
        now = datetime.now(UTC)
        with self.service.engine.connect() as connection:
            assets = connection.execute(sa.select(
                broadcasts.c.platform, broadcasts.c.account, segments.c.path, segments.c.size_bytes,
                segments.c.srt_path, segments.c.speech_path, segments.c.ass_path,
            ).select_from(segments.join(sessions).join(broadcasts)).where(segments.c.state == "valid")).all()
        totals: dict[tuple[str, str], int] = {}
        seen = set()
        unknown = 0
        for row in assets:
            key = (row.platform, row.account)
            for raw_path, recorded_size in (
                (row.path, row.size_bytes),
                (row.srt_path, None),
                (row.speech_path, None),
                (row.ass_path, None),
            ):
                if not raw_path:
                    continue
                normalized = os.path.normcase(os.path.normpath(raw_path))
                if normalized in seen:
                    continue
                seen.add(normalized)
                try:
                    size = recorded_size if recorded_size is not None else Path(raw_path).stat().st_size
                except OSError:
                    unknown += 1
                    continue
                totals[key] = totals.get(key, 0) + size
        today = now.astimezone(self.zone()).date()
        since, until = self._date_range_utc(today.isoformat(), today.isoformat())
        with self.service.engine.connect() as connection:
            names = {
                (row.platform, row.normalized_id): row.profile_name or row.display_name
                for row in connection.execute(sa.select(
                    streamers.c.platform, streamers.c.normalized_id, streamers.c.display_name,
                    speaker_profiles.c.name.label("profile_name"),
                ).select_from(streamers.outerjoin(
                    speaker_profiles, streamers.c.speaker_profile_id == speaker_profiles.c.id,
                ))).all()
            }
            today_records = connection.scalar(sa.select(sa.func.count()).select_from(sessions).where(
                sessions.c.started_at >= since, sessions.c.started_at < until, sessions.c.recording_state == "valid",
            ))
            today_comments = connection.scalar(sa.select(sa.func.count()).select_from(comments).where(
                comments.c.received_at >= since, comments.c.received_at < until,
            ))
        groups: dict[str, dict] = {}
        for (platform, account), size in totals.items():
            name = names.get((platform, account)) or account
            bucket = groups.get(name)
            if bucket is None:
                bucket = {"name": name, "size": 0, "members": []}
                groups[name] = bucket
            bucket["size"] += size
            bucket["members"].append({"platform": platform, "account": account})
        for bucket in groups.values():
            bucket["members"].sort(key=lambda item: (item["platform"], item["account"]))
        ordered = sorted(groups.values(), key=lambda item: (-item["size"], item["name"]))
        top = ordered[:5]
        other = sum(item["size"] for item in ordered[5:])
        total = sum(item["size"] for item in ordered)
        shares = _capacity_shares([item["size"] for item in top] + [other], total)
        for item, share in zip(top, shares):
            item["share"] = share
        return {"top": top, "other": other, "other_share": shares[-1] if shares else 0, "total": total,
                "unknown": unknown, "checked_at": now, "recording_root": str(self.recorder.recording),
                "today_records": today_records, "today_comments": today_comments,
                "recent_alerts": self._recent_alerts(now)}

    def _recent_alerts(self, now: datetime) -> dict:
        """直近24時間の警告・エラー件数（ログとセッションの記録）。読めないときは None として未確認を出す。"""
        since = now - timedelta(hours=24)
        since_local = since.astimezone(self.zone()).strftime("%Y/%m/%d %H:%M")
        counts: dict[str, int | None] = {}
        for level in ("WARNING", "ERROR", "CRITICAL"):
            try:
                _entries, total, _files, _report = read_logs(
                    self.service.state_dir, level=level, date_from_utc=since.isoformat(),
                    page=1, size=1, data_dir=self.service.data_dir,
                )
                counts[level] = total
            except Exception:
                logger.debug("recent alert count failed level=%s", level, exc_info=True)
                counts[level] = None
        errors = None if counts["ERROR"] is None or counts["CRITICAL"] is None else counts["ERROR"] + counts["CRITICAL"]
        return {"warnings": counts["WARNING"], "errors": errors, "since_local": since_local}

    @property
    def dashboard_summary(self) -> dict | None:
        """最後に集計した診断（未集計なら None）。集計し直さない。"""
        return self._dashboard_diagnostics_cache

    async def dashboard_diagnostics(self):
        async with self._dashboard_diagnostics_lock:
            if self._dashboard_diagnostics_cache is None or time.monotonic() >= self._dashboard_diagnostics_expires:
                self._dashboard_diagnostics_cache = await asyncio.to_thread(self._dashboard_diagnostics)
                self._dashboard_diagnostics_expires = time.monotonic() + self.settings["maintenance"]["disk_check_interval_seconds"]
            return self._dashboard_diagnostics_cache

    def _resource_sample(self):
        return sample_resources(include_gpu=self.settings["subtitles"]["speech"]["speech_device"] == "cuda")

    def history_segments(self, rows: list[dict]) -> dict[str, list]:
        """録画の行の有効区間（保存動画のある行だけ・区間番号順）。長さの帯と処理の流れ（status.pipeline）の両方が使う。"""
        parts: dict[str, list] = {r["id"]: [] for r in rows if r["file_count"]}
        if parts:
            s = segments.c
            with self.service.engine.connect() as connection:
                for seg in connection.execute(sa.select(
                    s.session_id, s.segment_no, s.duration_ms, s.timeline_shifts_json,
                    s.srt_state, s.speech_export_state, s.speech_state, s.ass_state, s.ass_kind, s.ass_path, s.ass_needs_regen,
                    s.srt_path, s.speech_path,
                ).where(s.session_id.in_(tuple(parts)), s.state == "valid").order_by(s.segment_no.asc(), s.id.asc())):
                    parts[seg.session_id].append(seg)
        return parts

    def _history_for_table(self, *args, **kwargs):
        rows, total = self.recorder.history(*args, **kwargs)
        # 表示中の保存動画だけを一括取得する。APIには表示文言・欠損理由を追加しない（/api/v1 は recorder.history を直接返す）。
        gaps = {r["id"]: [] for r in rows if r["file_count"] and r["recording_gap"]}
        parts = self.history_segments(rows)
        if gaps:
            c = collection_gaps.c
            with self.service.engine.connect() as connection:
                for gap in connection.execute(sa.select(c.session_id, c.reason, c.started_at, c.ended_at).where(
                    c.session_id.in_(tuple(gaps)), c.job_kind == "recording", c.gap_kind == "confirmed",
                )):
                    gaps[gap.session_id].append(gap)
            for row in rows:
                if row["id"] in gaps:
                    row["quality_notes"] = _history_quality(gaps[row["id"]], row["duration_ms"])
        active = {row["id"]: row for row in self.recorder.active_rows()}
        for row in rows:
            segs = parts.get(row["id"], [])
            act = active.get(row["id"])
            row["live"] = bool(act and not row["ended_at"] and act.get("receiving", act.get("recording")))
            row["bar"] = duration_bar(segs, gaps.get(row["id"], []))
            row["_segments"] = segs  # 画面サーバー層の presenters.recordings._rows が読み直さずに使う
        return rows, total

    def history_days(self, rows: list[dict]) -> list[dict]:
        """録画一覧の日ごとの見出し（取得開始の日。年が今年と異なる場合は年も）。表示中のページの行だけを数える。"""
        zone = self.zone()
        this_year = datetime.now(zone).year
        days: list[dict] = []
        for row in rows:
            try:
                local = datetime.fromisoformat(row["started_at"]).astimezone(zone)
            except (TypeError, ValueError):
                local = None
            if row.get("started_at_known") is False:
                local = None  # 外部動画の配信日が不明なとき、取り込んだ日を配信日として扱わない
            key = local.date() if local else None
            if not days or days[-1]["key"] != key:
                if local is None:
                    label = "日付不明" if row.get("started_at_known") is False else "開始日時不明"
                else:
                    label = f"{local.month}月{local.day}日（{_WEEKDAYS[local.weekday()]}）"
                    if local.year != this_year:
                        label = f"{local.year}年" + label
                days.append({"key": key, "label": label, "rows": [], "duration_ms": 0, "size_bytes": 0, "live": False})
            day = days[-1]
            day["rows"].append(row)
            day["duration_ms"] += row.get("duration_ms") or 0
            day["size_bytes"] += row.get("size_bytes") or 0
            day["live"] = day["live"] or row.get("live", False)
        return days

    async def partial_live_metrics(self):
        """稼働中のサイズとコメント件数だけ。バッジDOMは置き換えない。"""
        rows = await asyncio.to_thread(self.recorder.active_rows)
        sizes = [row["size_bytes"] for row in rows if row["size_bytes"] is not None]
        total = sum(sizes) if sizes else None
        comments = sum(row["comments"] or 0 for row in rows)

        def num(value: int | None) -> str:
            return "—" if value is None else f"{value:,}"

        return JSONResponse({
            "sessions": [
                {
                    "id": row["id"], "size": self.size(row["size_bytes"]), "comments": num(row["comments"]),
                    "received": num(row["comment_received"]), "duplicates": num(row["comment_duplicates"]),
                    "saved": num(row["comment_saved"]),
                    "last_received": self.dt(row["comment_last_received_at"], "%Y/%m/%d %H:%M:%S"),
                }
                for row in rows
            ],
            "kpi": {"size": self.size(total), "comments": num(comments)},
        })

    # ------------------------------------------------------------ 配信者一覧
    def streamers_model(self, request: Request):
        params = request.query_params
        platform = params.get("platform") or ""
        monitoring = params.get("monitoring") or ""
        query = (params.get("q") or "").strip()[:100]
        if platform not in ("", "tiktok", "twitcasting", "instagram") or monitoring not in ("", "on", "off"):
            raise Rejected(422, "絞り込み条件が不正です")
        view = params.get("view") or ""
        if view not in (*STREAMER_VIEWS, "profiles"):
            raise Rejected(422, "絞り込み条件が不正です")
        order_mode = self.settings["web"]["streamer_order_mode"]
        rows, revision = streamer_svc.list_streamers(
            self.service.engine, order_mode=order_mode, platform=platform or None,
            monitoring=monitoring or None, query=query or None,
        )
        profiles = self.service.voices.list_profiles()
        needle = unicodedata.normalize("NFKC", query).casefold()

        def matches_profile(profile: dict) -> bool:
            accounts = [a for a in profile["accounts"] if not platform or a["platform"] == platform]
            if platform and not accounts:
                return False
            return (needle in unicodedata.normalize("NFKC", profile["name"]).casefold()
                    or any(needle in a["search_key"] for a in accounts))

        matching_profiles = [p for p in profiles if matches_profile(p)]
        # 各表示の件数は、サービス・検索で絞った一覧から数える。
        counts = {key: sum(1 for row in rows if streamer_view_match(row, key)) for key in STREAMER_VIEWS}
        counts["profiles"] = len(matching_profiles)
        rows = [] if view == "profiles" else [row for row in rows if streamer_view_match(row, view)]
        if rows:
            self._decorate_streamers(rows, profiles)
        filtered = bool(platform or monitoring or query or view)
        return {
            "rows": rows, "profiles": matching_profiles if view == "profiles" else [],
            "order_revision": revision, "order_mode": order_mode,
            "platform": platform, "monitoring": monitoring, "q": query, "view": view, "view_counts": counts,
            "can_reorder": (order_mode == "custom" and not filtered and len(rows) > 1),
            "filtered": filtered,
            "config_revision": hashlib.sha256(self.service.target.config.read_bytes()).hexdigest(),
        }

    def _decorate_streamers(self, rows: list[dict], profiles: list[dict] | None = None) -> None:
        """一覧と詳細で同じ稼働状態（進行中セッション・自動録画の保留理由）を行に付ける。"""
        active_map = {(r["platform"], r["account"]): r for r in self.recorder.active_rows()}
        with self.service.engine.connect() as connection:
            open_auto = {
                (row.platform, row.account)
                for row in connection.execute(sa.select(broadcasts.c.platform, broadcasts.c.account).select_from(
                    sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)
                ).where(sessions.c.ended_at.is_(None), sessions.c.mode == "auto")).all()
            }
            suppressed = suppressed_reasons(connection)
            recordings = {
                (row.platform, row.account): int(row.n)
                for row in connection.execute(sa.select(
                    broadcasts.c.platform, broadcasts.c.account, sa.func.count(sessions.c.id).label("n"),
                ).select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)).group_by(
                    broadcasts.c.platform, broadcasts.c.account,
                )).all()
            }
        if profiles is None:
            profiles = self.service.voices.list_profiles()
        profile_names = {item["id"]: item["name"] for item in profiles}
        warn_failures = self.settings["monitoring"]["warning_consecutive_failures"]
        for row in rows:
            row["profile_name"] = profile_names.get(row.get("speaker_profile_id"))
            # 確認の失敗・状態不明が警告の回数まで続いた行だけ、最終確認を警告色にする（古い確認）
            row["check_stale"] = bool(
                row.get("monitoring_enabled") and row.get("monitor_state") in ("ERROR", "UNKNOWN")
                and (row.get("consecutive_failures") or 0) >= warn_failures
            )
            row["recordings"] = recordings.get((row["platform"], row["normalized_id"]), 0)
            act = active_map.get((row["platform"], row["normalized_id"]))
            row["active_session"] = act
            row["recording_active"] = bool(act and act["receiving"])
            row["recording_stopping"] = bool(act and act["stopping"])
            row["active_session_id"] = act["id"] if act else None
            row["auto_open"] = (row["platform"], row["normalized_id"]) in open_auto
            hold = None if act else self.recorder.auto_hold(row["platform"], row["normalized_id"])
            row["auto_hold"] = AUTO_HOLD_LABEL.get(hold) if hold else None
            if not act and not row["auto_hold"] and row["monitor_state"] == "LIVE":
                reason = suppressed.get((row["platform"], row["normalized_id"]))
                if reason:
                    row["auto_hold"] = SUPPRESS_BADGE.get(reason, "自動録画停止")

    def _streamer_detail_model(self, streamer_id: str) -> dict | None:
        """一覧に載る正式登録の配信者だけを対象にする。"""
        if not (streamer_id.isascii() and streamer_id.isdigit() and len(streamer_id) <= 18):
            return None
        with self.service.engine.connect() as connection:
            found = connection.execute(sa.select(streamers).where(
                streamers.c.id == int(streamer_id), streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
            )).first()
        if found is None:
            return None
        row = dict(found._mapping)
        self._decorate_streamers([row])
        history, _ = self._history_for_table(1, 5, row["platform"], None, account=row["normalized_id"])
        profiles = self.service.voices.list_profiles()
        return {
            "r": row, "history": history,
            "profile": next((item for item in profiles if item["id"] == row["speaker_profile_id"]), None),
            "profiles": profiles,
            # 正規IDか表示名が同じアカウントを持つ配信者は、候補として示すだけにする
            "profile_hints": [] if row["speaker_profile_id"] else [
                item for item in profiles if any(
                    other["normalized_id"].casefold() == row["normalized_id"].casefold()
                    or other["display_name"].casefold() == row["display_name"].casefold()
                    for other in item["accounts"]
                )
            ],
            "stats": self.recorder.broadcaster_stats(row["platform"], row["normalized_id"]),
            "regulars": [] if row["speaker_profile_id"] else comment_stats.regulars(self.service.engine, row["platform"], row["normalized_id"]),
        }

    def _profile_model(self, profile_id: str) -> dict | None:
        if not VOICE_ID.fullmatch(profile_id):
            return None
        try:
            profile = self.service.voices.profile(profile_id)
        except VoiceError:
            return None
        accounts = profile["accounts"]
        self._decorate_streamers(accounts)
        scope = profile_sessions_condition(profile_id, listed_only=False)
        total = self.recorder.session_stats(scope)
        for account in accounts:
            account["stats"] = self.recorder.broadcaster_stats(account["platform"], account["normalized_id"])
        listed, _ = streamer_svc.list_streamers(self.service.engine)
        suggestions = self.service.voices.suggestions(accounts)
        suggested = {row["id"] for row in suggestions}
        return {
            "p": profile, "total": total, "suggestions": suggestions,
            "regulars": comment_stats.regulars_for_sessions(self.service.engine, scope),
            "heatmap": self.recorder.activity_heatmap(self.zone(), scope),
            "linkable": [row for row in listed if row["speaker_profile_id"] is None and row["id"] not in suggested],
        }

    # ------------------------------------------------------------ 録画履歴
    def list_query(self, request: Request):
        page, size = self._page_params(request)
        params = request.query_params
        platform, mode = params.get("platform") or None, params.get("mode") or None
        if platform not in (None, "unknown", *self._filter_platforms()) or mode not in (None, *MODE_LABEL):
            raise Rejected(422, "絞り込み条件が不正です")
        return page, size, platform, mode

    def _history_filters(self, request: Request) -> dict:
        page, size, platform, mode = self.list_query(request)
        params = request.query_params
        quality = params.get("quality") or ""
        if quality and quality not in QUALITY_FILTERS:
            raise Rejected(422, "録画品質の絞り込みが不正です")
        state = params.get("state") or ""
        if state not in ("", "valid", "held"):
            raise Rejected(422, "状態の絞り込みが不正です")
        need = params.get("need") or ""
        if need not in ("", "attention", "active"):
            raise Rejected(422, "表示の切替が不正です")
        origin = params.get("origin") or ""
        if origin not in ("", "recording", "external"):
            raise Rejected(422, "由来の絞り込みが不正です")
        storage_mode = params.get("storage_mode") or ""
        if storage_mode not in ("", "managed", "reference"):
            raise Rejected(422, "保存方式の絞り込みが不正です")
        return {
            "origin": origin, "storage_mode": storage_mode,
            "page": page, "page_size": size, "platform": platform or "", "mode": mode or "",
            "account": (params.get("account") or "").strip()[:100], "state": state, "need": need, "quality": quality,
            "q": (params.get("q") or "").strip()[:100],
            "date_from": self._date_param(params.get("date_from")),
            "date_to": self._date_param(params.get("date_to")),
        }

    def _stage_params(self, request: Request) -> dict[str, str]:
        selected = {stage: request.query_params.get(stage) or "" for stage, _ in stage_filters.STAGES}
        if any(value and value not in stage_filters.OPTIONS[stage] for stage, value in selected.items()):
            raise Rejected(422, "工程の絞り込みが不正です")
        return selected

    def _recordings_model(self, request: Request, *, facets: bool = True) -> dict:
        """facets は「絞り込み」の工程ごとの選択肢と件数（部分更新はフォームを置き換えないので省く）。"""
        filters = self._history_filters(request)
        selected = self._stage_params(request)
        from_utc, to_utc = self._date_range_utc(filters["date_from"], filters["date_to"])
        page, size = filters["page"], filters["page_size"]
        profile_filter = filters["account"].removeprefix("profile/") if filters["account"].startswith("profile/") else ""
        if profile_filter:
            if not VOICE_ID.fullmatch(profile_filter):
                raise Rejected(422, "配信者の指定が不正です")
            query_platform, account_id, blocked = filters["platform"], "", False
        else:
            query_platform, account_id, blocked = self._narrow_broadcaster(filters["platform"], filters["account"])
        narrowed = {
            "account": account_id or None, "state": filters["state"] or None, "q": filters["q"] or None,
            "quality": filters["quality"], "origin": filters["origin"] or None,
            "storage_mode": filters["storage_mode"] or None,
            "date_from_utc": from_utc, "date_to_utc": to_utc,
        }
        if profile_filter:
            narrowed["profile_id"] = profile_filter
            narrowed["accounts"] = [
                (row["platform"], row["normalized_id"])
                for item in self.service.voices.list_profiles() if item["id"] == profile_filter
                for row in item["accounts"]
            ]
        voice_job = self._active_voice_job()
        extra_active = (voice_job["session_id"],) if (voice_job and voice_job.get("session_id")) else ()
        classified, ids = {}, []
        if not blocked and (facets or any(selected.values())):
            where = (query_platform or None, filters["mode"] or None)
            classified = stage_filters.classify(
                self.service.engine, self.recorder._history_conditions(*where, **narrowed),
                {row["id"] for row in self.recorder.active_rows()},
            )
            ids = list(classified)
            if facets and filters["need"]:
                shown = stage_filters.session_ids(self.service.engine, self.recorder._history_conditions(
                    *where, need=filters["need"], extra_active_sessions=extra_active, **narrowed,
                ))
                ids = [session_id for session_id in ids if session_id in shown]
            if any(selected.values()):
                narrowed["session_ids"] = [
                    session_id for session_id, found in classified.items() if stage_filters.matches(found, selected)
                ]
        if blocked:
            rows, total, need_counts = [], 0, {"": 0, "attention": 0, "active": 0}
        else:
            rows, total = self._history_for_table(
                page, size, query_platform or None, filters["mode"] or None,
                need=filters["need"] or None, extra_active_sessions=extra_active, **narrowed,
            )
            self._annotate_voice_rows(rows, voice_job)
            need_counts = self.recorder.history_need_counts(
                query_platform or None, filters["mode"] or None, extra_active_sessions=extra_active, **narrowed,
            )
        return {
            **filters, **selected, "size": size, "rows": rows, "days": self.history_days(rows), "total": total,
            "quality_filters": QUALITY_FILTERS, "loss_filters": {key: QUALITY_FILTERS[key] for key in LOSS_FILTERS},
            "stages": stage_filters.options(classified, ids, selected) if facets else [],
            "pages": max(1, math.ceil(total / size)), "need_counts": need_counts,
            "filtered": bool(filters["platform"] or filters["mode"] or filters["account"] or filters["state"] or filters["quality"]
                             or filters["q"] or filters["need"] or filters["date_from"] or filters["date_to"]
                             or filters["origin"] or filters["storage_mode"] or any(selected.values())),
            "broadcasters": [*self.profile_choices(), *self.broadcaster_choices(filters["account"], show_platform=True)],
        }

    @staticmethod
    def _recording_files(detail: dict) -> None:
        """ファイル表の実体を個別に照合する。旧版で保存日時が不明なら更新日時だけを示す。"""
        for part in detail["segments"]:
            if part["state"] == "valid":
                part["timeline_shifts"] = parse_timeline_shifts(part.get("timeline_shifts_json"))
                part["file_mtimes"] = {}
                # 自動更新導入前の出力も保存時刻から判別する。
                speech_saved = part["speech_srt_saved_at"]
                transcript = part["speech_last_good_at"]
                part["previous_speech_srt"] = (
                    part["speech_export_state"] != "valid" or part["speech_state"] in ("failed", "blocked")
                    or bool(speech_saved and transcript and transcript > speech_saved)
                )
                # 部分結果が未公開のときは、保存済みの完全版と最新試行を区別する。
                part["previous_ass"] = (
                    part["ass_needs_regen"] or part["ass_state"] not in ("completed", "partial")
                    or (part["ass_state"] == "partial" and not part["ass_partial"])
                )
                for prefix in ("", "srt_", "speech_", "ass_"):
                    raw = part.get(prefix + "path")
                    if not raw:
                        continue
                    try:
                        path = Path(raw)
                        identity = int(part[prefix + "volume_id"]), int(part[prefix + "file_id"])
                        modified = owned_file_mtime(path, identity)
                        if modified is not None:
                            part["file_mtimes"][prefix] = datetime.fromtimestamp(modified, UTC)
                            if not prefix:
                                part["folder_for_display"] = str(path.parent)
                    except (OSError, TypeError, ValueError, OverflowError):
                        continue
                continue
            try:
                if part["state"] != "held":
                    continue
                raw = part.get("temporary_path") or part.get("path")
                if not raw:
                    continue
                path = checked_local_path(Path(raw))
                if path.is_file():
                    part["folder_for_display"] = str(path.parent)
            except (OSError, TypeError, ValueError):
                continue

    def _comment_activity(self, detail: dict) -> dict | None:
        """コメント統計。取得中・削除処理中・確定した動画が無い録画では出さない。"""
        if detail["active"] or detail["archive"].get("state") in ("running", "incomplete", "unknown", "deleted"):
            return None
        if not any(part["state"] == "valid" for part in detail["segments"]):
            return None
        return comment_stats.session_activity(self.service.engine, self.service.subtitles.settings, detail["id"])

    async def _recording_overview_extras(self, detail: dict) -> None:
        """概要の「次の操作」と「関連ログ N件」。ログの件数は読み直しを抑えるため短い間だけ覚える。"""
        detail["ext_coverage"] = extended_ass_coverage(detail["segments"])
        detail["next_action"] = recording_next_action(detail)
        detail["log_count"] = None
        if detail.get("quality_summary") and not detail.get("active"):
            cache = self.__dict__.setdefault("_log_count_cache", {})
            hit = cache.get(detail["id"])
            if hit and time.monotonic() - hit[0] < 60:
                detail["log_count"] = hit[1]
            else:
                try:
                    _entries, total, _files, _report = await asyncio.to_thread(
                        read_logs, self.service.state_dir, query=detail["id"], page=1, size=1, data_dir=self.service.data_dir,
                    )
                except Exception:
                    logger.debug("session log count failed session=%s", detail["id"], exc_info=True)
                    total = None
                if len(cache) > 64:
                    cache.clear()
                cache[detail["id"]] = (time.monotonic(), total)
                detail["log_count"] = total

    def _annotate_voice_detail(self, detail: dict) -> None:
        job = self._active_voice_job()
        parts = detail.get("segments") or ()
        # 登録先は録画全体で共通。自動選択ボタン用の版と利用可否は1回だけ取得する。
        detail["auto_voice"] = None
        if detail.get("ended_at") and not any(
            p.get("ass_attempt_kind") == "extended" and p.get("ass_state") in ("pending", "running") for p in parts
        ):
            first = next((p for p in parts if p.get("state") == "valid" and p.get("transcript_generation")), None)
            if first:
                try:
                    detail["auto_voice"] = self.service.voices.segment_state(first["id"])
                except VoiceError:
                    pass  # 部分更新中に録画が削除された場合は操作を出さない
        for part in parts:
            if part.get("ass_kind") == "extended":
                snapshot = _parse_json_dict(part.get("ass_published_snapshot_json")) or {}
                part["auto_selection"] = snapshot.get("auto_selection")
            if job and job.get("session_id") == detail.get("id") and part.get("id") == job.get("segment_id"):
                part["voice_activity"] = job["label"]

    # ------------------------------------------------------------ コメント
    def _listed_page(self, params, name: str) -> int:
        try:
            page = int(params.get(name, "1"))
        except ValueError:
            raise Rejected(422, "ページ指定が不正です") from None
        if page < 1 or page > 10**6:
            raise Rejected(422, "ページ指定が範囲外です")
        return page

    def _comment_filters(self, params, *, order_default: str, search: bool = False) -> dict:
        q = (params.get("q") or "").strip()[:200]
        author_mode = params.get("author_mode") or ""
        author_q = (params.get("author") or "").strip()[:500 if search and author_mode in ("regular_name", "id_exact") else 100]
        platform = params.get("platform") or ""
        if platform not in ("", *self._filter_platforms()) and not (search and platform == "unknown"):
            raise Rejected(422, "サービス指定が不正です")
        account = (params.get("account") or "").strip()[:100]
        date_from = self._date_param(params.get("date_from"))
        date_to = self._date_param(params.get("date_to"))
        order = params.get("order") or order_default
        if order not in {"asc", "desc"}:
            raise Rejected(422, "並び順が不正です")
        if author_mode not in (SEARCH_AUTHOR_MODES if search else AUTHOR_MODES):
            raise Rejected(422, "投稿者の検索方法が不正です")
        return {
            "q": q, "author": author_q, "author_mode": author_mode, "platform": platform, "account": account,
            "date_from": date_from, "date_to": date_to, "order": order,
        }

    def _session_comments(self, session_id: str, request: Request) -> dict | None:
        page, size = self._page_params(request)
        filters = self._comment_filters(request.query_params, order_default="asc")
        if not SESSION_ID.fullmatch(session_id):
            return None
        engine = self.service.engine
        ts_expr = sa.func.coalesce(comments.c.posted_at, comments.c.received_at)
        from_utc, to_utc = self._date_range_utc(filters["date_from"], filters["date_to"])
        date_conditions = []
        if from_utc:
            date_conditions.append(ts_expr >= from_utc)
        if to_utc:
            date_conditions.append(ts_expr < to_utc)
        order = filters["order"]
        ord_cols = (ts_expr.asc(), comments.c.id.asc()) if order == "asc" else (ts_expr.desc(), comments.c.id.desc())

        def _esc(val: str) -> str:
            return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        with engine.connect() as connection:
            # 外部動画は配信（broadcasts）を持たない。名称は取り込み時のタイトル、サービスは「外部動画」として扱う。
            info = connection.execute(sa.select(
                sa.func.coalesce(broadcasts.c.platform, "外部動画").label("platform"),
                sa.func.coalesce(broadcasts.c.account, sessions.c.external_title, "外部動画").label("account"),
                sessions.c.started_at, sessions.c.comment_state, sessions.c.origin,
            ).select_from(sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)).where(sessions.c.id == session_id)).first()
            if info is None:
                return None
            if info.comment_state == "unsynced":
                # 同期未確定のコメントは時刻が確定していない（内部は1970年の印）。取り込んだ元の時刻の順に並べる。
                ord_cols = (comments.c.recording_offset_ms.asc(), comments.c.id.asc()) if order == "asc" else (comments.c.recording_offset_ms.desc(), comments.c.id.desc())
                date_conditions = []
            base = sa.select(comments).where(comments.c.session_id == session_id)
            cnt = sa.select(sa.func.count()).select_from(comments).where(comments.c.session_id == session_id)
            if filters["q"]:
                cond = comments.c.body.like(f"%{_esc(filters['q'])}%", escape="\\")
                base, cnt = base.where(cond), cnt.where(cond)
            if filters["author"]:
                cond = comment_author_condition(filters["author"], filters["author_mode"])
                base, cnt = base.where(cond), cnt.where(cond)
            total = connection.scalar(cnt.where(*date_conditions)) or 0
            rows = connection.execute(
                base.where(*date_conditions).order_by(*ord_cols).limit(size).offset((page - 1) * size)
            ).all()
        return {
            "rows": rows, "total": total, "info": info, "session_id": session_id,
            **filters, "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
        }

    def _search_comments(self, request: Request) -> dict:
        page, size = self._page_params(request)
        params = request.query_params
        filters = self._comment_filters(params, order_default="desc", search=True)
        session_id = params.get("session_id") or ""
        if session_id and not SESSION_ID.fullmatch(session_id):
            raise Rejected(422, "セッションIDが不正です")
        engine = self.service.engine
        ts_expr = sa.func.coalesce(comments.c.posted_at, comments.c.received_at)
        from_utc, to_utc = self._date_range_utc(filters["date_from"], filters["date_to"])
        date_conditions = []
        if from_utc:
            date_conditions.append(ts_expr >= from_utc)
        if to_utc:
            date_conditions.append(ts_expr < to_utc)
        order = filters["order"]
        kind = params.get("kind") or "all"
        if kind not in {"all", "comment", "speech"}:
            raise Rejected(422, "種別の指定が不正です")
        profile = filters["account"].startswith("profile/")
        scope = []
        if profile:
            profile_id = filters["account"].removeprefix("profile/")
            if not VOICE_ID.fullmatch(profile_id):
                raise Rejected(422, "配信者の指定が不正です")
            scope.append(profile_sessions_condition(profile_id, listed_only=False))
            query_platform, account_id, blocked = filters["platform"], "", False
        else:
            query_platform, account_id, blocked = self._narrow_broadcaster(filters["platform"], filters["account"])
        if query_platform and not blocked:
            scope.append(source_platform() == query_platform)
        ord_cols = (ts_expr.asc(), comments.c.id.asc()) if order == "asc" else (ts_expr.desc(), comments.c.id.desc())
        no_id = filters["author_mode"] == "regular_name" and bool(filters["author"])
        # speech_hits は表示順の先頭からこのページの終わりまでを必ず含む。件数は speech_total。
        speech_hits, speech_total = [], 0
        if not (kind == "comment" or blocked or no_id):
            target = {"author": filters["author"], "author_mode": filters["author_mode"], "platform": "", "scope": scope,
                      "account": account_id, "session_id": session_id}
            if filters["q"] or from_utc or to_utc:
                speech_hits = self.service.subtitles.search_speech_hits(
                    query=filters["q"], from_utc=from_utc, to_utc=to_utc, **target,
                )
                speech_total = len(speech_hits)
            else:
                speech_hits, speech_total = self.service.subtitles.search_speech_page(
                    limit=page * size, newest=order == "desc", **target,
                )

        def _esc(val: str) -> str:
            return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        joined = comments.join(sessions, comments.c.session_id == sessions.c.id).outerjoin(
            broadcasts, sessions.c.broadcast_id == broadcasts.c.id,
        )
        columns = sa.select(
            comments.c.id, comments.c.session_id, comments.c.posted_at, comments.c.received_at,
            comments.c.author, comments.c.author_id, comments.c.author_name, comments.c.is_anonymous,
            comments.c.anonymous_number, comments.c.body, comments.c.recording_offset_ms, sessions.c.comment_state,
            sa.func.coalesce(broadcasts.c.platform, "外部動画").label("platform"),
            sa.func.coalesce(broadcasts.c.account, sessions.c.external_title, "外部動画").label("account"),
        ).select_from(joined)
        counted = sa.select(sa.func.count()).select_from(joined)
        conds = list(scope)
        if filters["q"]:
            conds.append(comments.c.body.like(f"%{_esc(filters['q'])}%", escape="\\"))
        if no_id:
            conds.extend([comment_stats.countable_author(), comment_stats.person_key() == "n:" + filters["author"]])
        elif filters["author"]:
            conds.append(comment_author_condition(filters["author"], filters["author_mode"]))
            if profile and filters["author_mode"] == "id_exact":
                conds.append(comment_stats.countable_author())
        if account_id and not blocked:
            conds.append(broadcasts.c.account == account_id)
        if blocked:
            conds.append(sa.false())
        if session_id:
            conds.append(comments.c.session_id == session_id)
        conds.extend(date_conditions)
        for cond in conds:
            columns, counted = columns.where(cond), counted.where(cond)

        if kind == "speech":
            speech_hits.sort(key=lambda hit: (hit["sort_at"], hit["cue_index"], hit["segment_id"]), reverse=(order == "desc"))
            total = speech_total
            rows = speech_hits[(page - 1) * size:(page - 1) * size + size]
            return {
                "rows": rows, "placements": {}, "total": total, "session_id": session_id, "kind": kind,
                "broadcasters": self.broadcaster_choices(filters["account"]),
                **filters, "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
            }

        if not speech_hits:
            with engine.connect() as connection:
                total = connection.scalar(counted) or 0
                rows = connection.execute(columns.order_by(*ord_cols).limit(size).offset((page - 1) * size)).all()
            placements = self.service.subtitles.comment_placements(rows)
            return {
                "rows": rows, "placements": placements, "total": total, "session_id": session_id, "kind": kind,
                "broadcasters": self.broadcaster_choices(filters["account"]),
                **filters, "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
            }

        key_query = sa.select(comments.c.id, ts_expr.label("ts")).select_from(joined)
        for cond in conds:
            key_query = key_query.where(cond)
        with engine.connect() as connection:
            keys = connection.execute(key_query.order_by(*ord_cols)).all()
        comment_rank = 0 if order == "asc" else 1
        speech_rank = 1 if order == "asc" else 0
        merged = [(row.ts or "", comment_rank, row.id, "", ("comment", row.id)) for row in keys]
        merged.extend(
            (hit["sort_at"], speech_rank, hit["cue_index"], hit["segment_id"], ("speech", hit))
            for hit in speech_hits
        )
        merged.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=(order == "desc"))
        total = len(keys) + speech_total
        chosen = merged[(page - 1) * size:(page - 1) * size + size]
        comment_ids = [payload[1] for *_, payload in chosen if payload[0] == "comment"]
        by_id = {}
        if comment_ids:
            with engine.connect() as connection:
                fetched = connection.execute(columns.where(comments.c.id.in_(comment_ids))).all()
            by_id = {row.id: row for row in fetched}
        rows = []
        for *_, payload in chosen:
            if payload[0] == "comment":
                row = by_id.get(payload[1])
                if row is not None:
                    rows.append(row)
            else:
                rows.append(payload[1])
        placements = self.service.subtitles.comment_placements([row for row in rows if not isinstance(row, dict)])
        return {
            "rows": rows, "placements": placements, "total": total, "session_id": session_id, "kind": kind,
            "broadcasters": self.broadcaster_choices(filters["account"]),
            **filters, "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
        }

    def subtitles_model(self, request: Request):
        page, size = self._page_params(request)
        params = request.query_params
        platform = params.get("platform") or ""
        state = params.get("state") or ""
        srt_state = params.get("srt") or ""
        ass_state = params.get("ass") or ""
        ass_kind = params.get("ass_kind") or ""
        account = params.get("account") or ""
        session_id = params.get("session_id") or ""
        need = params.get("need") or ""
        if platform not in ("", *self._filter_platforms()) or state not in ("", *SPEECH_STATES):
            raise Rejected(422, "絞り込み条件が不正です")
        if need not in ("", "attention", "active"):
            raise Rejected(422, "絞り込み条件が不正です")
        if srt_state not in ("", *SRT_STATES) or ass_state not in ("", *ASS_STATES) or ass_kind not in ("", "standard", "extended"):
            raise Rejected(422, "絞り込み条件が不正です")
        if session_id and not SESSION_ID.fullmatch(session_id):
            raise Rejected(422, "セッションIDが不正です")
        query_platform, account_id, blocked = self._narrow_broadcaster(platform, account)
        collect_page = self._listed_page(params, "collect_page")
        bare_page = self._listed_page(params, "bare_page")
        if blocked:
            rows, total = [], 0
            _, _, summary = self.service.subtitles.list_segments(page=1, size=1)
        else:
            rows, total, summary = self.service.subtitles.list_segments(
                page=page, size=size, platform=query_platform or None, state=state or None,
                session_id=session_id or None, account=account_id or None,
                srt_state=srt_state or None, ass_state=ass_state or None,
                ass_kind=ass_kind or None, need=need or None,
            )
        collecting, collect_total = self.service.subtitles.list_bare_sessions(collecting=True, page=collect_page, size=size)
        bare, bare_total = self.service.subtitles.list_bare_sessions(collecting=False, page=bare_page, size=size)
        return {
            "rows": rows, "total": total, "summary": summary, "page": page, "size": size,
            "pages": max(1, math.ceil(total / size)), "platform": platform, "state": state,
            "srt_state": srt_state, "ass_state": ass_state, "ass_kind": ass_kind,
            "account": account, "session_id": session_id, "need": need,
            "detail_filtered": bool(state or srt_state or ass_state or ass_kind or session_id),
            "broadcasters": self.broadcaster_choices(account),
            "collecting": collecting, "collect_total": collect_total, "collect_page": collect_page,
            "collect_pages": max(1, math.ceil(collect_total / size)),
            "bare": bare, "bare_total": bare_total, "bare_page": bare_page,
            "bare_pages": max(1, math.ceil(bare_total / size)),
        }

    def _viewer_model(
        self, segment_id: str, request: Request, *, include_rows: bool = True, include_comment_count: bool = False,
    ) -> dict | None:
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(422, "区間IDが不正です")
        page, size = self._page_params(request)
        params = request.query_params
        q = (params.get("q") or "").strip()[:200]
        view = params.get("view") or "combined"
        if view not in {"combined", "extended"}:
            raise Rejected(422, "表示の指定が不正です")
        kind = params.get("kind") or "all"
        if kind not in TIMELINE_KINDS:
            raise Rejected(422, "種別の指定が不正です")
        speaker = params.get("speaker") or "all"
        if not is_valid_speaker_filter(speaker):
            raise Rejected(422, "話者の指定が不正です")
        tag = params.get("tag") or "all"
        allowed_tags = EXT_EVENT_TAGS if view == "extended" else TIMELINE_TAGS
        if tag not in allowed_tags:
            raise Rejected(422, "タグの指定が不正です")
        raw_offset = params.get("sync_offset_ms")
        preview = None
        if raw_offset not in (None, ""):
            if not re.fullmatch(r"-?\d+", raw_offset):
                raise Rejected(422, "時刻補正は -600000〜600000 の整数ミリ秒で指定してください")
            preview = int(raw_offset)
            if preview < -600_000 or preview > 600_000:
                raise Rejected(422, "時刻補正は -600000〜600000 の整数ミリ秒で指定してください")
        raw_at = params.get("at")
        at_ms = None
        if raw_at not in (None, ""):
            if not re.fullmatch(r"\d{1,10}", raw_at):
                raise Rejected(422, "再生位置は0以上の整数ミリ秒で指定してください")
            at_ms = int(raw_at)
        raw_shifts = params.get("use_timeline_shifts")
        preview_use_shifts = None
        if raw_shifts not in (None, ""):
            lowered = raw_shifts.strip().lower()
            if lowered in {"1", "true"}:
                preview_use_shifts = True
            elif lowered in {"0", "false"}:
                preview_use_shifts = False
            else:
                raise Rejected(422, "区分補正の指定は 0 または 1 で指定してください")
        extended = view == "extended"
        if extended:
            # 拡張ASSはファイルの固定値を表示するため、補正プレビューは適用しない
            preview = preview_use_shifts = None
        voice_loaded: dict | None = None

        def load_voice_marks(generation: str | None) -> tuple[dict[int, int], dict[int, int]]:
            nonlocal voice_loaded
            voice_loaded = self._voice_model(segment_id, generation)
            return voice_loaded["blocked"], voice_loaded["suspect"]

        timeline = self.service.subtitles.read_timeline(
            segment_id, query="" if extended else q, kind="all" if extended else kind,
            tag="all" if extended else tag,
            page=1 if extended else page, size=1 if extended else size,
            preview_offset=preview, preview_use_shifts=preview_use_shifts,
            at_ms=None if extended else at_ms,
            include_rows=(include_rows and not extended),
            include_comment_count=include_comment_count,
            voice_marks=None if extended else load_voice_marks,
        )
        if timeline is None:
            return None
        if not extended:
            page = timeline["page"]
        ext_view = {}
        if extended:
            ext_view = self.service.subtitles.read_extended_timeline(
                segment_id, query=q, kind=kind, speaker=speaker, tag=tag, page=page, size=size,
            ) or {"ext_reason": "unavailable", "ext_header": {}, "ext_rows": [], "ext_total": 0,
                  "ext_speech_total": 0, "ext_comment_total": 0, "ext_other_speakers": [],
                  "ext_filter_counts": {}, "ext_op_counts": {}}
            for row in ext_view["ext_rows"]:
                if row["kind"] == "comment" and row.get("author_row") is not None:
                    source = row["author_row"]
                    for key in ("author", "author_id", "author_name", "is_anonymous", "anonymous_number", "platform"):
                        if hasattr(source, key):
                            row[key] = getattr(source, key)
                row.pop("author_row", None)
        voice = voice_loaded if voice_loaded is not None else self._voice_model(segment_id, timeline.get("speech_generation"))
        segment = timeline["segment"]
        try:
            segment_start = datetime.fromisoformat(segment["started_at"])
        except ValueError:
            segment_start = None
        segment_day = self.dt(segment_start, "%Y/%m/%d") if segment_start else ""
        for row in timeline["rows"]:
            row["show_date"] = bool(row["absolute_at"] and self.dt(row["absolute_at"], "%Y/%m/%d") != segment_day)
        can_save = bool(segment["session_ended_at"])
        previewing_offset = preview is not None and preview != timeline["saved_offset"]
        previewing_shifts = (
            bool(timeline["timeline_shifts"])
            and preview_use_shifts is not None
            and preview_use_shifts != timeline["saved_use_shifts"]
        )
        if timeline["timebar"]:
            bar = timeline["timebar"]
            bar["comments"] = comment_stats.comment_density(bar.pop("comment_starts"), bar["duration_ms"])
            bar["shifts"] = [
                item["media_ms"] for item in timeline["timeline_shifts"]
                if timeline["preview_use_shifts"] and 0 <= item["media_ms"] <= bar["duration_ms"]
            ]
        siblings = timeline["siblings"]
        position = next((i for i, item in enumerate(siblings) if item["id"] == segment_id), None)
        total = ext_view["ext_total"] if extended else timeline["total"]
        return {
            **timeline, **ext_view, "segment_id": segment_id, "q": q, "kind": kind, "tag": tag, "page": page, "size": size,
            "view": view, "speaker": speaker, "voice": voice,
            "prev_segment": siblings[position - 1] if position else None,
            "next_segment": siblings[position + 1] if position is not None and position + 1 < len(siblings) else None,
            "pages": max(1, math.ceil(total / size)), "can_save": can_save,
            "previewing": previewing_offset or previewing_shifts,
            "previewing_offset": previewing_offset,
            "previewing_shifts": previewing_shifts,
            "jump": {
                "seg": segment_id, "page_size": size,
                "sync_offset_ms": preview if previewing_offset else "",
                "use_timeline_shifts": ("1" if preview_use_shifts else "0") if previewing_shifts else "",
            },
        }

    def _voice_model(self, segment_id: str, generation: str | None) -> dict:
        """配信者プロファイルの状況と候補。推論はせず、利用者が始めた結果だけを表示する。"""
        voices = self.service.voices
        voice = voices.segment_state(segment_id)
        job = voices.candidate_state(segment_id, generation)
        # blocked は登録時の実測、suspect は事前の注意だけ。候補順位用の1秒窓とは区別する。
        check = voices.overlap_state(segment_id, generation) if voice["profile_id"] else None
        measured = (check or {}).get("register", {})
        blocked = {
            cue_id: round(ratio * 100) for cue_id, ratio in sorted(measured.items())
            if ratio >= OVERLAP_LIMIT and cue_id not in voice["registered_cues"]
        }
        suspect = {
            cue_id: round(ratio * 100) for cue_id, ratio in sorted((check or {}).get("ratios", {}).items())
            if ratio >= OVERLAP_LIMIT and cue_id not in measured and cue_id not in voice["registered_cues"]
        }
        sources = (check or {}).get("sources", {})
        names = {"clip": "手動・発話別", "timeline": "自動・区間全体"}
        suspect_labels = {
            cid: f"{names.get(sources.get(cid), '経路不明')}：声の混線の疑い（{pct}%）"
            for cid, pct in suspect.items()
        }
        voice.update(job=job, candidates=[], overlap=check, blocked=blocked, suspect=suspect, suspect_labels=suspect_labels)
        if job and job["state"] == "done":
            with self.service.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
            cues = {int(cue["index"]): cue for cue in read_transcript(seg) or []}
            for cue_id in job["cue_ids"]:
                cue = cues.get(cue_id)
                if cue is None:
                    continue
                start, end = int(cue["start_ms"]), int(cue["end_ms"])
                voice["candidates"].append({
                    "cue_index": cue_id, "start_ms": start, "end_ms": end, "duration_ms": end - start,
                    "short_for_sample": end - start < EXTENDED_ASS_SAMPLE_SHORT_MS,
                    "text": str(cue["text"]).replace("\r", " ").replace("\n", " "),
                    "registered": cue_id in voice["registered_cues"],
                    "blocked_pct": blocked.get(cue_id),
                    "peak": cue_id in job["peak_ids"],
                    "switched": cue_id in job["switch_ids"],
                })
        return voice

    # ------------------------------------------------------------ 録画詳細：タイムライン
    def _timeline_segments(self, session_id: str) -> list[dict] | None:
        """タイムラインで選べる区間（有効な区間だけ、番号順）。セッションが無ければ None。"""
        with self.service.engine.connect() as connection:
            if connection.scalar(sa.select(sessions.c.id).where(sessions.c.id == session_id)) is None:
                return None
            rows = connection.execute(
                sa.select(segments.c.id, segments.c.segment_no)
                .where(segments.c.session_id == session_id, segments.c.state == "valid")
                .order_by(segments.c.segment_no.asc())
            ).all()
        return [{"id": row.id, "segment_no": row.segment_no} for row in rows]

    def _timeline_model(
        self, session_id: str, request: Request, *, include_rows: bool = True, include_comment_count: bool = False,
    ) -> dict | None:
        """録画1件のタイムライン。seg で区間を選ぶ（既定は最初の有効な区間）。
        seg=all と有効な区間の無い録画は、セッション全体のコメントだけを示す。"""
        if not SESSION_ID.fullmatch(session_id):
            return None
        parts = self._timeline_segments(session_id)
        if parts is None:
            return None
        seg = request.query_params.get("seg") or ""
        if seg and seg != "all" and seg not in {part["id"] for part in parts}:
            raise Rejected(404, "対象の録画区間が見つかりません")
        if seg == "all" or not parts:
            model = self._session_comments(session_id, request)
            if model is None:
                return None
            return {**model, "mode": "comments", "parts": parts, "seg": "all" if parts else ""}
        seg = seg or parts[0]["id"]
        model = self._viewer_model(seg, request, include_rows=include_rows, include_comment_count=include_comment_count)
        if model is None:
            raise Rejected(404, "対象の録画区間が見つかりません")
        return {**model, "mode": "segment", "parts": parts, "seg": seg}

    # ------------------------------------------------------------ システム状態・ログ
    async def diagnostic_snapshot(self):
        async with self._diagnostic_lock:
            if self._diagnostic_snapshot is None or time.monotonic() >= self._diagnostic_expires:
                self._diagnostic_snapshot, _ = await asyncio.to_thread(maint_svc.diagnose, self.service.target)
                self._diagnostic_expires = time.monotonic() + self.settings["maintenance"]["disk_check_interval_seconds"]
            return self._diagnostic_snapshot

    def backup_model(self) -> dict:
        """システム画面のDBバックアップ欄：保存先・世代一覧（要約付き）・直近の結果・復元の待ち状態。"""
        settings, target = self.service.settings, self.service.target
        error = None
        try:
            items = maint_svc.list_backups(
                maint_svc.backup_directory(target, settings), summarize=True, config_revision=self.service.config_generation,
            )
        except (OSError, ValueError):
            items, error = [], "バックアップ先を確認できません。設定の「DBのバックアップ先」を確かめてください"
        staged = maint_svc.read_maintenance_request(target)
        staged = staged if staged and staged.get("kind") == "restore" else None
        staged_label = None
        if staged:
            created = next((item["created_at"] for item in items if item["name"] == staged.get("backup_name")), None)
            staged_label = f"{self.dt(created)} のバックアップ" if created else "選んだバックアップ"
        return {
            # 表示は %LOCALAPPDATA% などを展開した実際の場所にする（設定値そのものは変えない）
            "dir": os.path.expandvars(settings["paths"]["backup_dir"]), "entries": items, "keep": maint_svc.BACKUP_KEEP,
            "recovery_failures": self.service.backup_recovery_failures,
            "last": self.service.last_backup, "error": error, "staged": staged, "staged_label": staged_label,
            "restore_pending": target.has_pending_restore(),
        }

    async def api_backup_create(self, request: Request):
        try:
            result = await asyncio.to_thread(self.service.run_backup)
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None
        return result

    async def api_backup_restore(self, request: Request):
        body = await self.read_json(request)
        name = body.get("name")
        selection = body.get("selection")
        if set(body) != {"name", "selection"} or type(name) is not str or not (
            isinstance(selection, str) and re.fullmatch(r"[0-9a-f]{64}", selection)
        ):
            raise Rejected(422, "復元するバックアップを指定してください")
        if self.service.stopping:
            raise Rejected(409, "停止処理中のため復元を受け付けられません")
        if self.service.migrator.running:
            raise Rejected(409, "保存先の移行中は復元を受け付けられません。完了してからやり直してください")
        target = self.service.target
        try:
            await asyncio.to_thread(
                maint_svc.stage_backup_restore, target, self.service.settings,
                instance_id=self.service.instance_id, config_revision=self.service.config_generation or "", name=name,
                active_data_dir=self.service.data_dir, selection=selection,
            )
        except FileNotFoundError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except ValueError as exc:
            raise Rejected(422, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None
        except OSError as exc:
            raise Rejected(409, "復元候補または復元先の実体を確認できません。状態を確認して再試行してください") from exc
        logger.info("database restore staged backup=%s", name)
        self.service.events.notify("system")
        return {"state": "staged", "name": name}

    async def api_backup_restore_cancel(self, request: Request):
        try:
            cancelled = await asyncio.to_thread(maint_svc.cancel_staged_restore, self.service.target)
        except (OSError, ValueError) as exc:
            raise Rejected(409, "復元要求を取り消せませんでした。最新の状態を確認してください") from exc
        if cancelled:
            logger.info("database restore request cancelled")
            self.service.events.notify("system")
        return {"cancelled": cancelled}

    async def _logs_model(self, request: Request, session: str | None = None) -> dict:
        return await asyncio.to_thread(self._read_logs_model, request, session)

    def _read_logs_model(self, request, session):
        page, size = self._page_params(request)
        params = request.query_params
        level = (params.get("level") or "").upper()
        if level not in ("", *LOG_LEVELS):
            raise Rejected(422, "ログレベルが不正です")
        if session is None:
            session = (params.get("session") or "").strip()
        if session and not SESSION_ID.fullmatch(session):
            raise Rejected(422, "セッションIDが不正です")
        # 録画のログはセッションIDを含む行（ログ本文の session= と失敗記録）に絞る。IDは32桁で他の語と重ならない。
        q = session or (params.get("q") or "").strip()[:200]
        source = (params.get("source") or "").strip()[:100]
        origin = (params.get("origin") or "").strip()
        if origin not in ("", *[key for key, _label in LOG_ORIGINS]):
            raise Rejected(422, "ログのソースが不正です")
        date_from = _checked_log_when(params.get("date_from"))
        date_to = _checked_log_when(params.get("date_to"))
        from_utc, to_utc = self._log_range_utc(date_from, date_to)
        entries, total, files, report = read_logs(
            self.service.state_dir, level=level, query=q, source=source, origin=origin,
            date_from=date_from, date_to=date_to, date_from_utc=from_utc, date_to_utc=to_utc,
            page=page, size=size, data_dir=self.service.data_dir,
        )
        if session:
            # 録画のログタブだけ、位置（区間N H:MM:SS）と「前後のログ」（システムのログでその時刻の前後2分）を付ける。
            with self.service.engine.connect() as connection:
                parts = [dict(row._mapping) for row in connection.execute(sa.select(
                    segments.c.id, segments.c.segment_no, segments.c.started_at, segments.c.duration_ms,
                    segments.c.timeline_shifts_json, segments.c.timeline_shift_enabled,
                ).where(
                    segments.c.session_id == session, segments.c.state == "valid",
                    segments.c.started_at.is_not(None), segments.c.duration_ms.is_not(None),
                ).order_by(segments.c.segment_no.asc()))]
            log_positions(entries, parts)
            zone = self.zone()
            for entry in entries:
                moment = entry.get("sort_time")
                if moment is not None:
                    local = moment.astimezone(zone)
                    entry["around"] = urlencode({
                        "date_from": (local - timedelta(minutes=2)).strftime("%Y/%m/%d %H:%M:%S"),
                        "date_to": (local + timedelta(minutes=2)).strftime("%Y/%m/%d %H:%M:%S"),
                    })
        return {
            "entries": entries, "total": total, "files": files, "report": report,
            "session": session, "logs_url": f"/recordings/{session}/logs" if session else "/system/logs",
            "level": level, "q": "" if session else q, "source": source, "origin": origin, "origins": LOG_ORIGINS,
            "date_from": date_from, "date_to": date_to,
            "date_from_input": log_when_input(date_from, end=False),
            "date_to_input": log_when_input(date_to, end=True),
            "levels": LOG_LEVELS,
            "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
        }

    def error_page(self, status: int, message: str):
        return self.pages.page("error", None, "エラー", status=status, code=status, message=message)

    # ------------------------------------------------------------ 設定・秘密・モデル管理
    def secret_states(self, mapping=LABELS):
        names = self.settings["credentials"]
        return [{"ref": ref, "label": label, "state": self.service.secrets.state(names[ref])} for ref, label in mapping.items()]

    def settings_model(self):
        service = self.service
        raw, saved = service.target.load()
        defaults = read_toml(service.target.root / "config.toml")[1]
        rows = []
        for key, label, help_, category, kind, unit, when, live in meta.FIELDS:
            saved_value, effective = meta.lookup(saved, key), meta.lookup(service.effective, key)
            rows.append({"key": key, "label": label, "help": help_, "category": category, "kind": kind, "unit": unit, "when": when,
                         "value": saved_value, "effective": effective, "default": meta.lookup(defaults, key), "pending": saved_value != effective,
                         "choices": [(c, meta.CHOICE_LABELS.get(c, c)) for c in sorted(CHOICES.get(key, ()))],
                         "range": meta.range_of(key), "id": key.replace(".", "-"), "ident": key in meta.IDENTIFIER_KEYS})
        return {"revision": hashlib.sha256(raw).hexdigest(), "rows": rows}

    async def api_settings(self, request: Request):
        model = await asyncio.to_thread(self.settings_model)
        return {"revision": model["revision"], "values": {row["key"]: row["value"] for row in model["rows"]},
                "effective": {row["key"]: row["effective"] for row in model["rows"]}}

    def _browse_start(self, initial: str) -> str | None:
        if not initial:
            return None
        try:
            path = checked_local_path(configured_path(initial))
        except ValueError:
            return None
        if path.is_dir():
            return str(path)
        if path.parent.is_dir():
            return str(path.parent)
        return None

    async def api_browse_recording_root(self, request: Request):
        body = await self.read_json(request)
        initial = body.get("initial", "")
        if not set(body).issubset({"initial"}) or type(initial) is not str or len(initial) > 32767:
            raise Rejected(422, "保存先の選択要求が不正です")
        try:
            start = await asyncio.to_thread(self._browse_start, initial)
            chosen = await asyncio.to_thread(self.pick_folder, start)
        except FolderDialogBusy as exc:
            raise Rejected(409, "フォルダの選択を完了してください") from exc
        except OSError as exc:
            logger.warning("folder dialog failed winerror=%s", getattr(exc, "winerror", None))
            raise Rejected(503, "フォルダを選択できませんでした") from exc
        if chosen is None:
            return {"cancelled": True}
        if type(chosen) is not str or not chosen or len(chosen) > 32767:
            raise Rejected(422, "選んだフォルダは保存先に使えません")
        return await asyncio.to_thread(self._checked_folder, chosen)

    @staticmethod
    def _checked_folder(chosen):
        try:
            path = checked_local_path(configured_path(chosen))
        except (ValueError, OSError) as exc:  # 構文不正・長すぎるパスは OSError(WinError 123 等) になる
            raise Rejected(422, "選んだフォルダは保存先に使えません") from exc
        if not path.is_dir() or len(str(path)) > 260:
            raise Rejected(422, "選んだフォルダは保存先に使えません")
        return {"cancelled": False, "path": str(path)}

    def _atomic_update_toml(self, updater) -> dict:
        with self._config_lock:
            return self._atomic_update_toml_locked(updater)

    def _atomic_update_toml_locked(self, updater, *, retention_changed: bool = False) -> dict:
        target = self.service.target
        raw = target.config.read_bytes()
        current = hashlib.sha256(raw).hexdigest()
        if current != getattr(self.service, "config_generation", current):
            raise Rejected(409, "設定ファイルがプロセス外で変更されています。停止して内容を確認してから再起動してください")
        document = tomlkit.parse(raw.decode("utf-8"))
        defaults = read_toml(target.root / "config.toml")[1]
        normalize_operating_config(document, defaults)
        updater(document, raw)
        merged = document.unwrap()
        validate(merged, defaults)
        target.directories(merged)
        content = tomlkit.dumps(document).encode("utf-8")
        try:
            maint_svc.save_operating_config(target, content, merged, retention_changed=retention_changed)
        finally:
            if target.config.read_bytes() == content:
                self.service.config_generation = hashlib.sha256(content).hexdigest()
        return merged

    async def api_save_settings(self, request: Request):
        body = await self.read_json(request)
        revision, values = body.get("revision"), body.get("values")
        confirm_expansion = body.get("confirm_retention_expansion", False)
        if (
            not set(body).issubset({"revision", "values", "confirm_retention_expansion"})
            or "revision" not in body or "values" not in body
            or not isinstance(revision, str) or not isinstance(values, dict) or not values
            or type(confirm_expansion) is not bool
        ):
            raise Rejected(422, "設定の保存要求が不正です")
        unknown = [key for key in values if key not in meta.KEYS]
        if unknown:
            raise Rejected(422, "編集できない設定キーが含まれています", fields={key: "編集できません" for key in unknown})
        if "paths.recording_root" in values and (
            self.service.migrator.running or (self.service.reconciler.latest() or {}).get("state") == "running"
        ):
            raise Rejected(409, "保存先の移行または照合の実行中は、保存先を変更できません。完了してからやり直してください")
        return await asyncio.to_thread(self._save_settings, revision, values, confirm_expansion)

    def _save_settings(self, revision, values, confirm_expansion):
        with self.service.retention_lock, self._config_lock:
            return self._save_settings_locked(revision, values, confirm_expansion)

    def _save_settings_locked(self, revision, values, confirm_expansion):
        retention_changed = bool(maint_svc.RETENTION_KEYS.intersection(values))
        errors: dict[str, str] = {}
        expanding = False

        def _apply(document, raw: bytes) -> None:
            nonlocal expanding
            if hashlib.sha256(raw).hexdigest() != revision:
                raise Rejected(409, "設定が別の操作で更新されています。最新の値を確認してください")
            before = document.unwrap()
            for key, value in values.items():
                kind = meta.KEYS[key][4]
                current = meta.lookup(before, key)
                try:
                    meta.assign(document, key, coerce(value, kind, current))
                except (TypeError, ValueError):
                    errors[key] = "値の形式が不正です"
            if errors:
                raise Rejected(422, "入力を確認してください", fields=errors)
            after = document.unwrap()
            expanding = maint_svc.is_retention_expansion(
                before["storage"]["auto_delete_enabled"], before["storage"]["archive_retention_days"],
                after["storage"]["auto_delete_enabled"], after["storage"]["archive_retention_days"],
                old_min=before["storage"]["min_free_gib"], new_min=after["storage"]["min_free_gib"],
            )
            approved, _ = maint_svc.check_retention_approval(self.service.target.control, before) if retention_changed else (True, "")
            if (expanding or (after["storage"]["auto_delete_enabled"] and not approved)) and not confirm_expansion:
                raise Rejected(409, "自動削除の対象が広がるため明示確認が必要です",
                               fields={"confirm_retention_expansion": "保存期限または容量条件を確認してください"})
            for path_key in ("paths.recording_root", "paths.backup_dir"):
                if path_key in values:
                    try:
                        if path_key == "paths.backup_dir":
                            maint_svc.backup_directory(self.service.target, after)
                        else:
                            checked_local_path(configured_path(meta.lookup(after, path_key)))
                    except (ValueError, OSError) as exc:
                        logger.warning("settings path rejected key=%s", path_key, exc_info=True)
                        reason = file_failure_reason(
                            exc, action="確認でき", fallback="このフォルダは使えません。パスとアクセス権を確認してください",
                        )
                        raise Rejected(422, "入力を確認してください", fields={path_key: reason}) from exc

        try:
            merged = self._atomic_update_toml_locked(_apply, retention_changed=retention_changed)
        except Rejected:
            raise
        except ValueError as exc:
            raise Rejected(422, "設定値が条件を満たしません", fields=field_errors(str(exc), values)) from exc

        previous_device = meta.lookup(self.service.settings, "subtitles.speech.speech_device")
        for key, *_, live in (meta.KEYS[key] for key in values):
            if live:
                meta.assign(self.service.settings, key, meta.lookup(merged, key))
        if "paths.recording_root" in values:
            new_root = configured_path(merged["paths"]["recording_root"])
            self.recorder.recording = new_root
            self.service.reconciler.recording_root = new_root
            self.service.external.recording_root = new_root  # 以降の管理コピーの取り込み先も新しい保存先に追従させる
            self.service.recording_ready = self.service.target.media_ready(self.service.settings, new_root)
            self.recorder.ready_media = self.service.recording_ready
        if "logging.log_level" in values:
            logging.getLogger("live_recorder_windows").setLevel(getattr(logging, self.service.settings["logging"]["log_level"], logging.INFO))
        speech_changed = (
            "subtitles.speech.speech_device" in values
            and previous_device != meta.lookup(merged, "subtitles.speech.speech_device")
        )
        logger.info("settings saved keys=%s", sorted(values))
        self._diagnostic_expires = 0.0
        self._dashboard_diagnostics_expires = 0.0
        if speech_changed:
            self.service.subtitles.release_environment_blocked()
        if "setup.pause_during_recording" in values or "setup.auto_prepare_policy" in values:
            self.service.models.notify_activity_changed()
            if self.service.settings.get("setup", {}).get("auto_prepare_policy") == "eager":
                self.service.models.trigger_eager_on_startup()
        self.service.events.notify("settings", "dashboard", "system")
        model = self.settings_model()
        result = {"revision": model["revision"], "pending_restart": [row["key"] for row in model["rows"] if row["pending"]]}
        if "paths.recording_root" in values:
            result["migration_pending"] = self.service.migrator.pending()
        return result

    async def api_instagram_status(self):
        return await asyncio.to_thread(self.preparation.status)

    async def api_instagram_trial(self, request: Request):
        return await asyncio.to_thread(self.preparation.act, await self.read_json(request))

    async def api_instagram_login(self, request: Request):
        return await asyncio.to_thread(self.instagram_login.act, await self.read_json(request))

    def _write_secret(self, ref, name, value):
        if self.preparation and ref in self.instagram_credentials:
            with self.preparation.lock:
                self.preparation.cancel()
                if self.preparation.viewer:
                    self.preparation.viewer.blocked = "instagram_unset"
                self.service.secrets.write(name, value)
        else:
            self.service.secrets.write(name, value)

    async def api_secret_state(self, ref: str):
        """応答喪失時の照合用。同じ参照名の保存中は完了を待ち、値は返さない。"""
        name = self.secret_name(ref)
        async with self._credential_locks[ref]:
            try:
                state = await asyncio.to_thread(self.service.secrets.checked_state, name)
            except (OSError, UnicodeError, SecretUnavailable) as exc:
                raise Rejected(503, "設定状態を確認できません。しばらくしてから再確認してください") from exc
            return {"ref": ref, "state": state}

    async def api_secret_write(self, ref: str, request: Request):
        name = self.secret_name(ref)
        body = await self.read_json(request)
        value = body.get("value")
        if set(body) != {"value"} or not isinstance(value, str) or not value:
            raise Rejected(422, "値が空です。変更しない場合は送信しないでください")
        try:
            async with self._credential_locks[ref]:
                await asyncio.to_thread(self._write_secret, ref, name, value)
        except SecretEnvironmentLocked as exc:
            raise Rejected(409, _user_message(exc)) from exc
        except Busy as exc:  # 別プロセスが .env を更新中
            raise Rejected(409, "認証情報を別の処理が更新中です。少し待ってから再度保存してください") from exc
        except ValueError as exc:
            raise Rejected(422, _user_message(exc)) from exc
        except (SecretUnavailable, OSError, subprocess.SubprocessError) as exc:
            logger.warning("secret write unavailable ref=%s error=%s", ref, type(exc).__name__)
            raise Rejected(503, "認証情報の保存先を利用できません。しばらくしてから再度お試しください") from None
        logger.info("credential updated ref=%s", ref)
        return {"ref": ref, "state": await asyncio.to_thread(self.service.secrets.state, name),
                "restart_required": not (self.preparation and ref in self.instagram_credentials)}

    async def api_secret_delete(self, ref: str, request: Request):
        name = self.secret_name(ref)
        try:
            async with self._credential_locks[ref]:
                await asyncio.to_thread(self._write_secret, ref, name, None)
        except SecretEnvironmentLocked as exc:
            raise Rejected(409, _user_message(exc)) from exc
        except Busy as exc:  # 別プロセスが .env を更新中
            raise Rejected(409, "認証情報を別の処理が更新中です。少し待ってから再度削除してください") from exc
        except ValueError as exc:
            raise Rejected(422, _user_message(exc)) from exc
        except (SecretUnavailable, OSError, subprocess.SubprocessError) as exc:
            logger.warning("secret write unavailable ref=%s error=%s", ref, type(exc).__name__)
            raise Rejected(503, "認証情報の保存先を利用できません。しばらくしてから再度お試しください") from None
        if not self.preparation and self.instagram_enabled and ref in self.instagram_credentials:
            self.recorder.instagram.blocked = "instagram_unset"
            await asyncio.to_thread(self.recorder._instagram_denied, None, "instagram_unset")
            if trial := self.recorder.instagram.trial:
                await asyncio.to_thread(trial.stop)
        logger.info("credential deleted ref=%s", ref)
        return {"ref": ref, "state": await asyncio.to_thread(self.service.secrets.state, name),
                "restart_required": not (self.preparation and ref in self.instagram_credentials)}

    def secret_name(self, ref: str) -> str:
        if ref in self.instagram_credentials:
            return self.instagram_credentials[ref][0]
        if ref not in ALL_LABELS:
            raise Rejected(404, "対象の認証情報が見つかりません")
        return self.settings["credentials"][ref]

    # ------------------------------------------------------------ 配信者・字幕・モデルAPI
    async def api_streamers_list(self, request: Request):
        model = await asyncio.to_thread(self.streamers_model, request)
        return {"as_of": datetime.now(UTC).isoformat(), "order_mode": model["order_mode"],
                "order_revision": model["order_revision"], "items": model["rows"]}

    async def api_streamer_create(self, request: Request):
        body = await self.read_json(request)
        allowed = {"platform", "identifier", "display_name", "monitoring_enabled", "recording_enabled"}
        if not set(body).issubset(allowed) or "platform" not in body or "identifier" not in body:
            raise Rejected(422, "platform と identifier は必須です")
        if body["platform"] == "instagram":
            body.setdefault("monitoring_enabled", False)
            body.setdefault("recording_enabled", False)
            if not self.instagram_enabled and (body["monitoring_enabled"] or body["recording_enabled"]):
                raise Rejected(409, "Instagram Liveの監視・自動録画は現在無効です")
        try:
            created = await asyncio.to_thread(
                streamer_svc.create_streamer, self.service.engine,
                platform=body["platform"],
                identifier=body["identifier"],
                display_name=body.get("display_name"),
                monitoring_enabled=body.get("monitoring_enabled", True),
                recording_enabled=body.get("recording_enabled", True),
            )
        except StreamerError as exc:
            raise Rejected(exc.status, exc.message, fields=exc.fields) from None
        logger.info("streamer created id=%s platform=%s account=%s", created["id"], created["platform"], created["normalized_id"])
        self.service.events.notify("streamers", "dashboard")
        self._instagram_watch(created, started=True)
        return created

    def _instagram_watch(self, row, *, started=False):
        if self.instagram_enabled and row["platform"] == "instagram" and row["monitoring_enabled"]:
            viewer = self.recorder.instagram
            if changed := getattr(viewer, "watch_changed", None):
                with self.recorder.lock:
                    changed(row["normalized_id"], started)
            else:
                viewer.notifications.put(("changed", row["normalized_id"]))

    def _disable_watch(self, row):
        # 監視OFFと登録解除は、同じ配信者IDが直ちに再利用されても旧通知を引き継がない。
        if row["platform"] == "instagram" and (disabled := getattr(self.recorder.instagram, "monitor_disabled", None)):
            disabled(row["normalized_id"])
        self.recorder.close_unmonitored_instant(row["platform"], row["normalized_id"])

    async def api_streamer_update(self, streamer_id: int, request: Request):
        body = await self.read_json(request)
        allowed = {"display_name", "monitoring_enabled", "recording_enabled"}
        if not body or not set(body).issubset(allowed):
            raise Rejected(422, "更新できる項目のみ指定してください")
        def update():
            with self.recorder.lock:
                row, stop_auto = streamer_svc.update_streamer(
                    self.service.engine, streamer_id,
                    display_name=body.get("display_name"),
                    instagram_enabled=self.instagram_enabled,
                    monitoring_enabled=body.get("monitoring_enabled"),
                    recording_enabled=body.get("recording_enabled"),
                )
                if stop_auto:
                    self.recorder.stop_auto_for_streamer(row["platform"], row["normalized_id"])
                if not row["monitoring_enabled"]:
                    self._disable_watch(row)
                self._instagram_watch(row, started=row.pop("_watch_started", False))
                return row

        try:
            updated = await asyncio.to_thread(update)
        except StreamerError as exc:
            raise Rejected(exc.status, exc.message, fields=exc.fields) from None
        logger.info("streamer updated id=%s monitoring=%s recording=%s", streamer_id, updated["monitoring_enabled"], updated["recording_enabled"])
        self.service.events.notify("streamers", "dashboard")
        return updated

    async def api_streamer_delete(self, streamer_id: int, request: Request):
        def archive():
            with self.recorder.lock:
                archived, revision = streamer_svc.archive_streamer(self.service.engine, streamer_id)
                self.recorder.stop_auto_for_streamer(archived["platform"], archived["normalized_id"])
                self._disable_watch(archived)
                return revision, archived

        try:
            revision, archived = await asyncio.to_thread(archive)
        except StreamerError as exc:
            raise Rejected(exc.status, exc.message) from None
        if self.preparation and archived["platform"] == "instagram":
            await asyncio.to_thread(self.preparation.archived, archived["normalized_id"])
        logger.info("streamer archived id=%s", streamer_id)
        self.service.events.notify("streamers", "dashboard")
        return {"id": streamer_id, "archived": True, "order_revision": revision}

    async def api_streamers_order(self, request: Request):
        body = await self.read_json(request)
        if set(body) != {"ordered_ids", "revision"}:
            raise Rejected(422, "ordered_ids と revision を指定してください")
        try:
            new_rev = await asyncio.to_thread(
                streamer_svc.reorder_streamers, self.service.engine, body["ordered_ids"], body["revision"],
            )
        except StreamerError as exc:
            raise Rejected(exc.status, exc.message) from None
        self.service.events.notify("streamers")
        return {"order_revision": new_rev}

    async def api_streamers_order_mode(self, request: Request):
        body = await self.read_json(request)
        mode = body.get("mode")
        revision = body.get("revision")
        config_revision = body.get("config_revision")
        if (
            set(body) != {"mode", "revision", "config_revision"}
            or mode not in {"default", "custom"} or type(revision) is not int
            or not isinstance(config_revision, str)
        ):
            raise Rejected(422, "mode と revision と config_revision を指定してください")
        await asyncio.to_thread(self._save_order_mode, mode, revision, config_revision)
        self.service.events.notify("streamers")
        return {"mode": mode}

    def _save_order_mode(self, mode, revision, config_revision):
        with self.service.engine.connect() as connection:
            current = streamer_svc.get_order_revision(connection)
        if current != revision:
            raise Rejected(409, "配信者の並びが別の操作で更新されています。画面を更新してください")
        with self._config_lock:
            file_revision = hashlib.sha256(self.service.target.config.read_bytes()).hexdigest()
            if config_revision != file_revision or config_revision != getattr(self.service, "config_generation", file_revision):
                raise Rejected(409, "設定が別の操作で更新されています。最新の値を確認してください")
            merged = self._atomic_update_toml_locked(lambda doc, _: meta.assign(doc, "web.streamer_order_mode", mode))
            meta.assign(self.service.settings, "web.streamer_order_mode", merged["web"]["streamer_order_mode"])

    async def api_streamer_check(self, streamer_id: int, request: Request):
        return await asyncio.to_thread(self._check_streamer, streamer_id)

    def _check_streamer(self, streamer_id):
        with self.service.engine.connect() as connection:
            row = connection.execute(
                sa.select(streamer_svc.streamers).where(
                    streamer_svc.streamers.c.id == streamer_id,
                    streamer_svc.streamers.c.registered.is_(True),
                    streamer_svc.streamers.c.archived_at.is_(None),
                )
            ).first()
        if row is None:
            raise Rejected(404, "対象の配信者が見つかりません")
        probe = self.service.monitor.check_streamer(dict(row._mapping))
        return {"id": streamer_id, "state": probe.state, "reason": probe.reason}

    async def api_speech_list(self, request: Request):
        model = await asyncio.to_thread(self.subtitles_model, request)
        items = []
        for row in model["rows"]:
            data = dict(row)
            items.append({key: value for key, value in data.items() if key != "path" and not key.endswith("_path")})
        return {"as_of": datetime.now(UTC).isoformat(), "summary": model["summary"], "total": model["total"], "items": items}

    async def api_regen_comment_srt(self, segment_id: str, request: Request):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の区間が見つかりません")
        if request.headers.get("content-length", "0") != "0" and await self.read_json(request):
            raise Rejected(422, "同期補正は comment-sync で保存してください")
        try:
            return await asyncio.to_thread(self.service.subtitles.regenerate_comment_srt, segment_id)
        except ValueError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def api_export_speech_srt(self, segment_id: str, request: Request):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の区間が見つかりません")
        try:
            return await asyncio.to_thread(self.service.subtitles.export_speech_srt, segment_id)
        except ValueError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def wait_comment_sync(self, segment_id: str) -> None:
        # ブラウザーの切断後も保存処理が続く。同じ区間の状態照合と次の保存は完了を待つ。
        while pending := self._sync_saves.get(segment_id):
            await pending.wait()

    async def api_save_comment_sync(self, segment_id: str, request: Request):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の区間が見つかりません")
        body = await self.read_json(request) if request.headers.get("content-length", "0") != "0" else {}
        offset = body.get("sync_offset_ms")
        expected = body.get("expected_sync_offset_ms")
        use_shifts = body.get("use_timeline_shifts")
        expected_use_shifts = body.get("expected_use_timeline_shifts")
        if any(value is not None and (type(value) is not int or not -600_000 <= value <= 600_000)
               for value in (offset, expected)):
            raise Rejected(422, "時刻補正は -600000〜600000 ms の整数で指定してください")
        if any(value is not None and type(value) is not bool for value in (use_shifts, expected_use_shifts)):
            raise Rejected(422, "区分補正の有効指定は真偽値で指定してください")
        await self.wait_comment_sync(segment_id)
        self._sync_saves[segment_id] = asyncio.Event()
        try:
            return await self._submit_subtitle(
                self.service.subtitles.save_comment_sync, segment_id,
                sync_offset_ms=offset, expected_sync_offset_ms=expected,
                use_timeline_shifts=use_shifts, expected_use_timeline_shifts=expected_use_shifts,
            )
        except ValueError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None
        finally:
            self._sync_saves.pop(segment_id).set()

    @staticmethod
    async def _submit_subtitle(action, *args, **kwargs):
        try:
            return await asyncio.to_thread(action, *args, **kwargs)
        except SubtitleStopping as exc:
            raise Rejected(503, str(exc)) from None

    async def api_regen_speech(self, segment_id: str, request: Request):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の区間が見つかりません")
        try:
            return await self._submit_subtitle(self.service.subtitles.request_speech_regen, segment_id)
        except ValueError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def api_cancel_speech(self, segment_id: str):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の区間が見つかりません")
        try:
            return await asyncio.to_thread(self.service.subtitles.cancel_speech, segment_id)
        except ValueError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def api_cancel_ass(self, segment_id: str):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の録画区間が見つかりません")
        try:
            return await asyncio.to_thread(self.service.subtitles.cancel_extended_ass, segment_id)
        except LookupError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def api_ass(self, segment_id: str, request: Request):
        """単一ASS生成要求。拡張ASSは手動サンプルか、この区間での自動選択を指定する。"""
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の録画区間が見つかりません")
        raw = await request.body()
        if not raw or not raw.strip():
            body: dict = {}
        else:
            body = await self.read_json(request)
        mode = body.get("mode")
        if mode is not None and mode not in ("standard", "extended"):
            raise Rejected(422, "mode は standard または extended を指定してください")
        is_extended = mode == "extended" or bool(set(body) - {"mode"})
        if not is_extended:
            try:
                return await self._submit_subtitle(self.service.subtitles.request_ass_regen, segment_id)
            except ValueError as exc:
                raise Rejected(404, _user_message(exc)) from None
            except RuntimeError as exc:
                raise Rejected(409, _user_message(exc)) from None
        allowed = {"mode", "speech_generation", "cue_ids", "samples", "allow_partial_overwrite", "all_segments"}
        generation = body.get("speech_generation")

        def valid_generation(value) -> bool:
            return type(value) is str and re.fullmatch(r"[0-9]{1,40}-[0-9]{1,40}", value) is not None

        if not valid_generation(generation):
            raise Rejected(422, "音声字幕の世代が不正です")
        auto_select = body.get("auto_select")
        if "auto_select" in body:
            if (mode != "extended" or set(body) != {"mode", "speech_generation", "auto_select"}
                    or not isinstance(auto_select, dict)
                    or set(auto_select) != {"profile_id", "profile_version", "overwrite_generation"}
                    or not isinstance(auto_select["profile_id"], str) or not VOICE_ID.fullmatch(auto_select["profile_id"])
                    or type(auto_select["profile_version"]) is not int or auto_select["profile_version"] < 1
                    or (auto_select["overwrite_generation"] is not None and not valid_generation(auto_select["overwrite_generation"]))):
                raise Rejected(422, "自動選択には配信者の登録先・版と上書き対象の世代だけを指定してください")
        elif not set(body).issubset(allowed) or ("cue_ids" in body) == ("samples" in body):
            raise Rejected(422, "speech_generation と、samples か cue_ids のどちらかを指定してください")
        allow_partial = body.get("allow_partial_overwrite", False)
        if type(allow_partial) is not bool:
            raise Rejected(422, "allow_partial_overwrite は真偽値で指定してください")
        all_segments = body.get("all_segments", False)
        if type(all_segments) is not bool:
            raise Rejected(422, "all_segments は真偽値で指定してください")
        cue_ids = body.get("cue_ids")
        samples = body.get("samples")
        if "cue_ids" in body and (
            not isinstance(cue_ids, list)
            or not (1 <= len(cue_ids) <= 20)
            or any(type(cid) is not int or cid < 1 for cid in cue_ids)
            or len(set(cue_ids)) != len(cue_ids)
        ):
            raise Rejected(422, "cue_ids は重複のない 1〜20 件の正整数で指定してください")
        if "samples" in body and (
            not isinstance(samples, list)
            or not (1 <= len(samples) <= 20)
            or any(
                not isinstance(item, dict)
                or set(item) != {"segment_id", "cue_id", "speech_generation"}
                or type(item["segment_id"]) is not str or not SEGMENT_ID.fullmatch(item["segment_id"])
                or type(item["cue_id"]) is not int or item["cue_id"] < 1
                or not valid_generation(item["speech_generation"])
                for item in samples
            )
            or len({(item["segment_id"], item["cue_id"]) for item in samples}) != len(samples)
        ):
            raise Rejected(422, "samples は segment_id・cue_id・speech_generation を持つ、重複のない 1〜20 件で指定してください")
        try:
            return await self._submit_subtitle(
                self.service.subtitles.request_extended_ass,
                segment_id,
                speech_generation_id=generation,
                cue_ids=cue_ids,
                samples=samples,
                allow_partial_overwrite=allow_partial,
                all_segments=all_segments,
                auto_select=auto_select,
            )
        except LookupError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except ValueError as exc:
            raise Rejected(422, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def api_delete_srt(self, segment_id: str, request: Request):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の録画区間が見つかりません")
        body = await self.read_json(request)
        generation = body.get("generation")
        if set(body) != {"generation"} or not isinstance(generation, str) or not re.fullmatch("[0-9a-f]{64}", generation):
            raise Rejected(422, "削除対象のSRTの世代を指定してください")
        if await asyncio.to_thread(self.service.target.has_pending_restore):
            raise Rejected(409, "復元処理中は削除できません")
        kind = "speech" if request.url.path.endswith("/speech-srt") else "srt"
        try:
            return await asyncio.to_thread(self.service.subtitles.delete_srt, segment_id, kind, generation)
        except LookupError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def api_delete_ass(self, segment_id: str, request: Request):
        """公開済み拡張ASSを削除し、標準ASS（フォールバック）を再生成して `.ass` へ戻す。"""
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の録画区間が見つかりません")
        body = await self.read_json(request)
        generation = body.get("generation")
        if (set(body) != {"generation"} or not isinstance(generation, str)
                or not re.fullmatch(r"[0-9]{1,40}-[0-9]{1,40}", generation)):
            raise Rejected(422, "削除対象の拡張ASSの世代を指定してください")
        if await asyncio.to_thread(self.service.target.has_pending_restore):
            raise Rejected(409, "復元処理中は削除できません")
        try:
            return await asyncio.to_thread(self.service.subtitles.delete_extended_ass, segment_id, generation)
        except LookupError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def api_speech_preview(self, segment_id: str, cue_id: str, request: Request):
        """発話試聴（拡張ASS設計のHTTP契約）。字幕世代を照合し、cueの前後を含む短いWAVだけを返す。"""
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の録画区間が見つかりません")
        if not re.fullmatch(r"\d{1,7}", cue_id):
            raise Rejected(422, "発話の指定が不正です")
        generation = request.query_params.get("generation") or ""
        if not re.fullmatch(r"[0-9]{1,40}-[0-9]{1,40}", generation):
            raise Rejected(422, "音声字幕の世代が指定されていません")
        return await self._preview_response(
            request, self.service.subtitles.speech_preview, segment_id, int(cue_id), generation,
        )

    async def api_ass_event_preview(self, segment_id: str, event_id: str, request: Request):
        """拡張ASSの発話イベント試聴。公開済みファイルの世代を照合し、実在するイベント範囲だけを返す。"""
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の録画区間が見つかりません")
        if not re.fullmatch(r"E\d{1,7}", event_id):
            raise Rejected(422, "発話の指定が不正です")
        generation = request.query_params.get("generation") or ""
        if not re.fullmatch(r"[0-9]{1,40}-[0-9]{1,40}", generation):
            raise Rejected(422, "拡張ASSの世代が指定されていません")
        return await self._preview_response(
            request, self.service.subtitles.extended_event_preview, segment_id, event_id, generation,
        )

    async def _preview_response(self, request: Request, fn, *args):
        """試聴の共通応答。Accept: application/json は切り出しを伴わない検証だけを行い204を返す。"""
        accept = request.headers.get("accept", "").lower()
        check_only = any(part.split(";", 1)[0].strip() == "application/json" for part in accept.split(","))
        try:
            audio = await asyncio.to_thread(fn, *args, check_only=check_only)
        except LookupError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except ValueError as exc:
            raise Rejected(422, _user_message(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, _user_message(exc)) from None
        if check_only:
            return Response(status_code=204)
        return Response(audio, media_type="audio/wav", headers={"Accept-Ranges": "none"})

    # ------------------------------------------------------------ 配信者プロファイル
    async def _voice(self, fn, *args):
        try:
            return await asyncio.to_thread(fn, *args)
        except VoiceError as exc:
            raise Rejected(exc.status, exc.message) from None

    @staticmethod
    def _voice_id(value: str) -> str:
        if not VOICE_ID.fullmatch(value):
            raise Rejected(404, "対象が見つかりません")
        return value

    async def _voice_body(self, request: Request, required: set[str], optional: set[str] = frozenset()) -> dict:
        body = await self.read_json(request)
        if not required <= set(body) or not set(body) <= required | optional:
            raise Rejected(422, "指定できない項目があるか、必要な項目がありません")
        return body

    async def api_profile_create(self, request: Request):
        body = await self._voice_body(request, {"streamer_id"}, {"name"})
        if type(body["streamer_id"]) is not int:
            raise Rejected(422, "アカウントの指定が不正です")
        profile_id = await self._voice(self.service.voices.create, body.get("name"), body["streamer_id"])
        return {"id": profile_id}

    async def api_profile_rename(self, profile_id: str, request: Request):
        body = await self._voice_body(request, {"name"})
        await self._voice(self.service.voices.rename, self._voice_id(profile_id), body["name"])
        return {"id": profile_id}

    async def api_profile_delete(self, profile_id: str, request: Request):
        await self._voice(self.service.voices.delete, self._voice_id(profile_id))
        return {"deleted": True}

    async def api_sample_delete(self, profile_id: str, sample_id: str, request: Request):
        await self._voice(self.service.voices.delete_sample, self._voice_id(profile_id), self._voice_id(sample_id))
        return {"deleted": True}

    async def api_profile_reextract(self, profile_id: str, request: Request):
        return await self._voice(self.service.voices.reextract, self._voice_id(profile_id))

    async def api_streamer_link(self, streamer_id: int, request: Request):
        body = await self._voice_body(request, {"profile_id"})
        if not isinstance(body["profile_id"], str):
            raise Rejected(422, "配信者の指定が不正です")
        await self._voice(self.service.voices.link, streamer_id, self._voice_id(body["profile_id"]))
        return {"profile_id": body["profile_id"]}

    async def api_streamer_unlink(self, streamer_id: int, request: Request):
        await self._voice(self.service.voices.unlink, streamer_id)
        return {"profile_id": None}

    async def api_voice_register(self, segment_id: str, request: Request):
        body = await self._voice_body(request, {"speech_generation", "cue_ids", "profile_id"})
        if not SEGMENT_ID.fullmatch(segment_id) or not isinstance(body["speech_generation"], str):
            raise Rejected(422, "区間か発話の指定が不正です")
        if not isinstance(body["profile_id"], str) or not VOICE_ID.fullmatch(body["profile_id"]):
            raise Rejected(422, "登録先の配信者の指定が不正です")
        return await self._voice(
            self.service.voices.register, segment_id, body["speech_generation"], body["cue_ids"], body["profile_id"],
        )

    async def api_voice_overlap(self, segment_id: str, request: Request):
        body = await self._voice_body(request, {"speech_generation"})
        if not SEGMENT_ID.fullmatch(segment_id) or not isinstance(body["speech_generation"], str):
            raise Rejected(422, "入力形式が不正です")
        state = await self._voice(self.service.voices.start_overlap_check, segment_id, body["speech_generation"])
        return {"state": state["state"]}

    async def api_voice_candidates(self, segment_id: str, request: Request):
        body = await self._voice_body(request, {"speech_generation"})
        if not SEGMENT_ID.fullmatch(segment_id) or not isinstance(body["speech_generation"], str):
            raise Rejected(422, "区間の指定が不正です")
        state = await self._voice(self.service.voices.start_candidates, segment_id, body["speech_generation"])
        return {"state": state["state"]}

    async def api_voice_sample_preview(self, sample_id: str, request: Request):
        source = await self._voice(self.service.voices.sample_source, self._voice_id(sample_id))
        return await self._preview_response(request, self.service.subtitles.range_preview, *source)

    async def api_retry_failed_speech(self, request: Request):
        return await self._submit_subtitle(self.service.subtitles.retry_failed_speech)

    def persist_setup_fields(self, updates: dict) -> None:
        """同意状態や有効パックを運用 config.toml へ原子的に反映する。"""
        def _apply(document, _raw: bytes) -> None:
            setup_tbl = document.get("setup")
            if setup_tbl is None:
                setup_tbl = tomlkit.table()
                document["setup"] = setup_tbl
            for key, value in updates.items():
                setup_tbl[key] = value

        merged = self._atomic_update_toml(_apply)
        self.service.settings["setup"] = dict(merged["setup"])
        self.service.effective["setup"] = dict(merged["setup"])

    async def api_models_list(self, request: Request):
        status = await asyncio.to_thread(self.service.models.setup_status)
        return {
            "as_of": status["as_of"],
            "models": status["models"],
            "runtime": status["runtime"],
            "packs": status["packs"],
            "environment": status["environment"],
            "policy": status["policy"],
            "active": status["active"],
        }

    async def api_setup_status(self, request: Request):
        return await asyncio.to_thread(self.service.models.setup_status)

    async def api_setup_prepare(self, request: Request):
        body = await self.read_json(request)
        allowed = {"packs", "components", "record_consent", "ignore_metered"}
        if not set(body).issubset(allowed):
            raise Rejected(422, "準備要求の項目が不正です")
        packs = body.get("packs")
        components = body.get("components")
        record_consent = body.get("record_consent", False)
        ignore_metered = body.get("ignore_metered", False)
        if (
            (packs is not None and (not isinstance(packs, list) or not all(isinstance(p, str) for p in packs)))
            or (components is not None and (not isinstance(components, list) or not all(isinstance(c, str) for c in components)))
            or type(record_consent) is not bool
            or type(ignore_metered) is not bool
            or (not packs and not components)
        ):
            raise Rejected(422, "準備するパックまたは部品を指定してください")
        previous_revision = self.service.config_generation
        try:
            result = await asyncio.to_thread(
                self.service.models.queue_prepare,
                packs=packs,
                components=components,
                record_consent=record_consent,
                ignore_metered=ignore_metered,
            )
            return {
                **result,
                "previous_config_revision": previous_revision,
                "config_revision": self.service.config_generation,
            }
        except ModelStopping as exc:
            raise Rejected(503, str(exc)) from None
        except ValueError as exc:
            raise Rejected(422, _user_message(exc)) from None
        except PermissionError as exc:
            raise Rejected(409, _user_message(exc)) from None

    async def api_setup_cancel(self, request: Request):
        body = await self.read_json(request) if request.headers.get("content-length", "0") != "0" else {}
        if not set(body).issubset({"component"}):
            raise Rejected(422, "中止要求の項目が不正です")
        comp = body.get("component")
        if comp is not None and not isinstance(comp, str):
            raise Rejected(422, "部品の指定が不正です")
        return await asyncio.to_thread(self.service.models.cancel, comp)

    async def api_model_download(self, model_name: str, request: Request):
        try:
            return await asyncio.to_thread(self.service.models.request_download, model_name)
        except ModelStopping as exc:
            raise Rejected(503, str(exc)) from None
        except UnknownModelError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except ValueError as exc:
            raise Rejected(422, _user_message(exc)) from None
        except PermissionError as exc:
            raise Rejected(409, _user_message(exc)) from None

    # ------------------------------------------------------------ 既存API
    async def read_json(self, request: Request) -> dict:
        if "application/json" not in request.headers.get("content-type", "").lower():
            raise Rejected(415, "JSONで送信してください")
        received = bytearray()
        async for chunk in request.stream():
            received.extend(chunk)
            if len(received) > MAX_BODY:
                raise Rejected(413, "本文が大きすぎます")
        def _pairs(pairs):
            seen = set()
            body_map = {}
            for key, value in pairs:
                if key in seen:
                    raise ValueError("duplicate key")
                seen.add(key)
                body_map[key] = value
            return body_map

        try:
            body = json.loads(
                received.decode("utf-8"), object_pairs_hook=_pairs,
                parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("non-finite")),
            )
        except (UnicodeDecodeError, ValueError):
            raise Rejected(400, "JSONを解釈できません") from None
        if not isinstance(body, dict):
            raise Rejected(422, "JSONオブジェクトが必要です")
        return body

    async def api_instant(self, request: Request):
        body = await self.read_json(request)
        if set(body) != {"url", "request_id"}:
            raise Rejected(422, "url と request_id のみ指定できます")
        res = await asyncio.to_thread(self.recorder.start_instant, body["url"], body["request_id"])
        logger.info("instant recording accepted session_id=%s platform=%s", res["session_id"], res["platform"])
        return res

    async def api_instant_result(self, request_id: str):
        return await asyncio.to_thread(self._instant_result, request_id)

    def _instant_result(self, request_id: str):
        if REQUEST_ID.fullmatch(request_id):
            with self.recorder.lock:
                result = self.recorder.requests.get(request_id)
            if result:
                return result
        raise Rejected(404, "この開始要求の受付を確認できません")

    async def api_stop(self, session_id: str, request: Request):
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected(404, "対象のセッションが見つかりません")
        res = await asyncio.to_thread(self.recorder.stop, session_id)
        logger.info("manual stop accepted session_id=%s", session_id)
        return res

    # ------------------------------------------------------------ 外部動画
    async def _external_run(self, fn, *args, **kwargs):
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except ExternalVideoError as exc:
            raise Rejected(exc.status, exc.message) from None
        except OSError as exc:
            # ディスク・ドライブの失敗は500にせず、状態を変えていない旨を返す
            raise Rejected(409, f"ファイル操作に失敗しました：{exc.strerror or exc}。登録は変えていません。原因を解消してもう一度実行してください") from None

    async def _external_guard(self) -> None:
        if await asyncio.to_thread(self.service.target.has_pending_restore):
            raise Rejected(409, "復元処理中は外部動画を操作できません")

    async def api_external_scan(self, request: Request):
        body = await self.read_json(request)
        folder, recursive, mode = body.get("folder"), body.get("recursive", True), body.get("storage_mode")
        estimate = body.get("estimate_air_date", False)
        if (set(body) - {"folder", "recursive", "storage_mode", "estimate_air_date"} or type(folder) is not str or not folder
                or len(folder) > 32767 or type(recursive) is not bool or type(mode) is not str or type(estimate) is not bool):
            raise Rejected(422, "取り込む動画のフォルダと保存方式を指定してください")
        return await self._external_run(
            self.service.external.scan, folder, recursive=recursive, storage_mode=mode, estimate_air_date=estimate,
        )

    _EXTERNAL_ITEM_KEYS = {
        "platform",
        "path", "profile_id", "air_date", "air_date_unknown", "air_date_estimated", "title", "comment_basis", "sync_offset_ms", "import_comments", "accept_collision",
    }

    async def api_external_import(self, request: Request):
        body = await self.read_json(request)
        items, mode = body.get("items"), body.get("storage_mode")
        if set(body) != {"items", "storage_mode"} or not isinstance(items, list) or type(mode) is not str:
            raise Rejected(422, "取り込む動画と保存方式を指定してください")
        for item in items:
            if not isinstance(item, dict) or set(item) - self._EXTERNAL_ITEM_KEYS or type(item.get("path")) is not str:
                raise Rejected(422, "取り込む動画の指定が不正です")
            profile = item.get("profile_id")
            if item.get("platform") is not None and item["platform"] not in EXTERNAL_PLATFORMS:
                raise Rejected(422, "配信サービスの指定が不正です")
            if profile is not None and (type(profile) is not str or not VOICE_ID.fullmatch(profile)):
                raise Rejected(422, "配信者の指定が不正です")
            if item.get("sync_offset_ms") is not None and type(item["sync_offset_ms"]) is not int:
                raise Rejected(422, "コメントの補正値は整数のミリ秒で指定してください")
            for key in ("import_comments", "accept_collision", "air_date_unknown", "air_date_estimated"):
                if key in item and type(item[key]) is not bool:
                    raise Rejected(422, "取り込む動画の指定が不正です")
        await self._external_guard()
        return await self._external_run(self.service.external.start_import, items, storage_mode=mode)

    async def api_external_import_status(self):
        return await asyncio.to_thread(self.service.external.job_status)

    async def api_external_import_cancel(self):
        return await asyncio.to_thread(self.service.external.cancel_import)

    def _regeneration_body(self, body: dict, allowed: set[str]) -> tuple[str, str, bool]:
        profile, condition, include_manual = body.get("profile_id"), body.get("condition"), body.get("include_manual", False)
        if (set(body) - allowed or type(profile) is not str or not VOICE_ID.fullmatch(profile)
                or type(condition) is not str or type(include_manual) is not bool):
            raise Rejected(422, "配信者と条件を指定してください")
        return profile, condition, include_manual

    async def api_external_profile(self, session_id: str, request: Request):
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected(404, "対象の動画が見つかりません")
        body = await self._voice_body(request, {"expected_profile_id", "profile_id"}, {"expected_platform", "platform"})
        if ("expected_platform" in body) != ("platform" in body):
            raise Rejected(422, "変更前と変更後の配信サービスを指定してください")
        change = (body.pop("expected_platform"), body.pop("platform")) if "platform" in body else None
        if any(v is not None and (not isinstance(v, str) or not VOICE_ID.fullmatch(v)) for v in body.values()):
            raise Rejected(422, "配信者の指定が不正です")
        await self._external_guard()
        return await self._voice(self.service.voices.assign_external, session_id, body["expected_profile_id"], body["profile_id"], change)

    async def api_external_sync(self, session_id: str, request: Request, *, confirm: bool):
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected(404, "対象の動画が見つかりません")
        body = await self.read_json(request)
        basis, origin, offset = body.get("basis"), body.get("origin"), body.get("offset_ms", 0)
        if set(body) - {"basis", "origin", "offset_ms"} or type(basis) is not str or (origin is not None and type(origin) is not str):
            raise Rejected(422, "時刻基準と補正を指定してください")
        if confirm:
            await self._external_guard()
            result = await self._external_run(
                self.service.external.confirm_comment_sync, session_id, basis=basis, origin=origin, offset_ms=offset,
            )
            self.service.events.notify("history", "speech", "comments")
            return result
        return await self._external_run(
            self.service.external.comment_sync_preview, session_id, basis=basis, origin=origin, offset_ms=offset,
        )

    async def api_external_sync_preview(self, session_id: str, request: Request):
        return await self.api_external_sync(session_id, request, confirm=False)

    async def api_external_sync_confirm(self, session_id: str, request: Request):
        return await self.api_external_sync(session_id, request, confirm=True)
    async def api_external_regen_cancel(self, request: Request):
        body = await self.read_json(request)
        profile = body.get("profile_id")
        if set(body) != {"profile_id"} or type(profile) is not str or not VOICE_ID.fullmatch(profile):
            raise Rejected(422, "配信者を指定してください")
        result = await self._external_run(self.service.external.cancel_regeneration, profile)
        self.service.events.notify("history", "speech", "dashboard")
        return result
    async def api_external_regen_plan(self, request: Request):
        body = await self.read_json(request)
        profile, condition, include_manual = self._regeneration_body(body, {"profile_id", "condition", "include_manual"})
        return await self._external_run(
            self.service.external.regeneration_plan, profile, condition, include_manual=include_manual,
        )

    async def api_external_regen(self, request: Request):
        body = await self.read_json(request)
        profile, condition, include_manual = self._regeneration_body(
            body, {"profile_id", "condition", "include_manual", "confirm_overwrite_manual", "expected_segments"},
        )
        expected = body.get("expected_segments")
        if (type(expected) is not list or len(expected) > 5000
                or any(type(item) is not str or not VOICE_ID.fullmatch(item) for item in expected)):
            raise Rejected(422, "確認した対象の区間を指定してください")
        confirm = body.get("confirm_overwrite_manual", False)
        if type(confirm) is not bool:
            raise Rejected(422, "手動版の上書き確認は真偽値で指定してください")
        await self._external_guard()
        result = await self._external_run(
            self.service.external.start_regeneration, profile, condition,
            include_manual=include_manual, confirm_overwrite_manual=confirm, expected_segments=expected,
        )
        self.service.events.notify("history", "speech", "dashboard")
        return result
    async def api_session_delete(self, session_id: str, request: Request):
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected(404, "対象のセッションが見つかりません")
        external = await asyncio.to_thread(self._external_storage_mode, session_id)
        if external is not None:
            # 外部動画：参照は登録解除（原本は消さない）、管理コピーはコピーごと削除する。
            await self._external_guard()
            keep = request.query_params.get("keep_subtitles") == "1"
            result = await self._external_run(
                self.service.external.remove, session_id,
                mode="unregister" if external == STORAGE_REFERENCE else "delete_copy", keep_subtitles=keep,
            )
            self.service.events.notify("history", "dashboard", "speech", "system")
            return result
        try:
            res = await asyncio.to_thread(
                maint_svc.delete_archive, self.service.engine, self.service.target.control,
                session_id, active_session_ids=set(self.recorder.active),
            )
        except LookupError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except (RuntimeError, ValueError, OSError) as exc:
            logger.warning("archive delete failed session_id=%s", session_id, exc_info=True)
            self.service.events.notify("history", "speech", "system")
            reason = file_failure_reason(exc, action="削除でき")
            raise Rejected(409, reason) from None
        logger.info(
            "archive deleted session_id=%s files=%s directories=%s",
            session_id, res["removed_files"], res.get("removed_directories", 0),
        )
        self.service.events.notify("history", "dashboard", "speech", "system")
        self._dashboard_diagnostics_expires = 0.0
        return res

    def _external_storage_mode(self, session_id: str) -> str | None:
        with self.service.engine.connect() as connection:
            row = connection.execute(sa.select(sessions.c.origin, sessions.c.storage_mode).where(sessions.c.id == session_id)).first()
        return (row.storage_mode or STORAGE_MANAGED) if row is not None and row.origin == EXTERNAL_ORIGIN else None

    def _maintenance_busy(self, session_id: str) -> bool:
        """保存先の移行・ストレージ照合・アーカイブ削除のいずれかが動いている（付け直しを待たせる）。"""
        latest = self.service.reconciler.latest() or {}
        return bool(
            self.service.migrator.running or latest.get("state") == "running"
            or maint_svc.archive_delete_phase(self.service.target.control, session_id)
        )

    def retitle_status(self, session_id: str) -> dict | None:
        """録画詳細に出す付け直しの可否。「無題」で決まったセッション以外は None（表示しない）。"""
        try:
            plan = retitle_svc.plan_retitle(
                self.service.engine, session_id, active_ids=set(self.recorder.active),
                busy=self._maintenance_busy(session_id),
            )
        except LookupError:
            return None
        except retitle_svc.RetitleRefused as exc:
            if exc.code == "not_applicable":
                return None
            return {"allowed": False, "reason": _user_message(exc)}
        except (OSError, ValueError) as exc:
            logger.warning("retitle check failed session_id=%s", session_id, exc_info=True)
            return {"allowed": False, "reason": file_failure_reason(
                exc, action="確認でき", fallback="付け直せるかを確認できません。ログを確認してください",
            )}
        example = next((item for item in plan["files"] if item["column"] == "path"), plan["files"][0])
        return {"allowed": True, "reason": None, "files": len(plan["files"]),
                "old_name": Path(example["src"]).name, "new_name": Path(example["dst"]).name}

    async def api_session_retitle(self, session_id: str, request: Request):
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected(404, "対象のセッションが見つかりません")
        try:
            result = await asyncio.to_thread(
                retitle_svc.retitle_session, self.service.engine, self.service.target.control, session_id,
                active_ids=set(self.recorder.active), busy=await asyncio.to_thread(self._maintenance_busy, session_id),
            )
        except LookupError as exc:
            raise Rejected(404, _user_message(exc)) from None
        except retitle_svc.RetitleRefused as exc:
            raise Rejected(409, _user_message(exc)) from None
        except (RuntimeError, ValueError, OSError) as exc:
            logger.warning("session retitle failed session_id=%s: %s", session_id, exc)
            if getattr(exc, "retitle_rollback_incomplete", False):
                raise Rejected(409, "付け直しを完了できず、元の名前にも戻し切れていません。再起動して復旧してください。ログを確認してください") from None
            raise Rejected(409, "付け直しを完了できませんでした。元の名前に戻しています。ログを確認してください") from None
        finally:
            self.service.events.notify("history", "speech", "system")
        return result

    def _check_storage_start(self):
        # 認可後に停止・回収が先行し得る。停止と同じイベントループで start() まで await を挟まない。
        if self.service.stopping:
            raise Rejected(503, "停止処理中のため操作を受け付けません")

    async def api_reconcile_start(self, request: Request):
        self._check_storage_start()
        return self.service.reconciler.start()

    async def api_reconcile_cancel(self, request: Request):
        run_id = request.query_params.get("run_id")
        if run_id is not None and not SESSION_ID.fullmatch(run_id):
            raise Rejected(422, "照合実行IDが不正です")
        return self.service.reconciler.cancel(run_id)

    async def api_reconcile_latest(self, request: Request):
        return {"result": self.service.reconciler.latest()}

    async def api_migration_start(self, request: Request):
        self._check_storage_start()
        if not self.service.recording_ready:
            raise Rejected(409, "新しい保存先を使用できないため移行できません")
        return self.service.migrator.start()

    async def api_migration_cancel(self, request: Request):
        run_id = request.query_params.get("run_id")
        if run_id is not None and not SESSION_ID.fullmatch(run_id):
            raise Rejected(422, "移行実行IDが不正です")
        return self.service.migrator.cancel(run_id)

    async def api_migration_latest(self, request: Request):
        return {"result": self.service.migrator.latest(), "pending": await asyncio.to_thread(self.service.migrator.pending)}

    async def api_diagnose(self, request: Request):
        payload, _ = await asyncio.to_thread(maint_svc.diagnose, self.service.target)
        return payload

    async def api_dashboard(self, request: Request):
        model = await asyncio.to_thread(self.dashboard_model)
        return {"as_of": datetime.now(UTC).isoformat(), "kpi": model["kpi"], "capacity": {k: v for k, v in model["capacity"].items() if k != "totals"},
                "sessions": [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()} for row in model["rows"]]}

    async def api_system(self, request: Request):
        model = await asyncio.to_thread(self.system_model, with_retry=False)
        return {"as_of": datetime.now(UTC).isoformat(), "instance_id": model["instance_id"], "uptime_seconds": round(model["uptime"]),
                "media_root_ready": model["media_ready"], "scheduler_disabled": model["scheduler_disabled"], "streamlink": model["streamlink"],
                "ffmpeg": None if not model["tools"] else model["tools"].release, "twitcasting_credentials": model["twitcasting"],
                "monitor": model["monitor"], "speech_device": model["speech_device"], "speech_model": model["speech_model"]}

    async def api_sessions(self, request: Request):
        page, size, platform, mode = await asyncio.to_thread(self.list_query, request)
        rows, total = await asyncio.to_thread(self.recorder.history, page, size, platform, mode)
        active = await asyncio.to_thread(self.recorder.active_rows)
        return {"as_of": datetime.now(UTC).isoformat(), "total": total, "page": page, "page_size": size, "has_next": page * size < total,
                "items": [{k: v for k, v in row.items()} for row in rows],
                "active": [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()} for row in active]}

    async def api_session(self, session_id: str, request: Request):
        def active_session():
            with self.recorder.lock:
                active = self.recorder.active.get(session_id)
                if active:
                    return {"id": session_id, "active": True, "stopping": active.stopping, "state": "accepted"}

        detail = await asyncio.to_thread(self.recorder.detail, session_id) if SESSION_ID.fullmatch(session_id) else None
        if detail is None:
            if active := await asyncio.to_thread(active_session):
                return active
            if SESSION_ID.fullmatch(session_id):
                phase = await asyncio.to_thread(maint_svc.archive_delete_phase, self.service.target.control, session_id)
                if phase == "completed":
                    return {"id": session_id, "deleted": True, "archive": {"state": "deleted", "allowed": False}}
                if phase == "started":
                    return {"id": session_id, "archive": {"state": "incomplete", "allowed": False}}
            raise Rejected(404, "対象のセッションが見つかりません")
        detail["archive"] = await asyncio.to_thread(maint_svc.archive_delete_status, self.service.target.control, detail)
        for part in detail["segments"]:
            for k in list(part):
                if k.endswith("_path") or k in {
                    "path", "transcript_json", "segment_comment_state", "segment_comment_saved_at",
                    "video_saved_at", "srt_saved_at", "speech_srt_saved_at",
                }:
                    part.pop(k, None)
        return {k: v for k, v in detail.items() if k != "external_id"}

    async def events_stream(self, request: Request):
        queue = self.service.events.subscribe()
        interval = self.settings["web"]["sse"]["heartbeat_interval_seconds"]

        async def stream():
            try:
                yield f"retry: {self.settings['web']['sse']['reconnect_interval_ms']}\nevent: ready\ndata: {{}}\n\n".encode()
                last = time.monotonic()
                while not self.service.stopping and not await request.is_disconnected():
                    try:
                        regions = await asyncio.wait_for(queue.get(), timeout=1.0)
                    except TimeoutError:
                        if time.monotonic() - last >= interval:
                            last = time.monotonic()
                            yield b"event: heartbeat\ndata: {}\n\n"
                        continue
                    last = time.monotonic()
                    yield f"event: change\ndata: {json.dumps({'regions': list(regions)})}\n\n".encode()
            finally:
                self.service.events.unsubscribe(queue)

        return StreamingResponse(stream(), media_type="text/event-stream")

    # ------------------------------------------------------------ 防御・エラー
    def authorize(self, request: Request):
        token = request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(token.encode(), self.service.csrf.encode()):
            raise Rejected(403, "操作の確認に失敗しました。画面を再読み込みしてください")


def coerce(value, kind: str, current):
    if kind == "bool":
        if type(value) is not bool:
            raise TypeError
        return value
    if kind in {"select", "text", "path"}:
        if type(value) is not str or not value or len(value) > 260:
            raise TypeError
        return value
    if type(value) is bool or not isinstance(value, int | float):
        raise TypeError
    if not math.isfinite(value):
        raise ValueError
    if kind == "int":
        if type(value) is not int:
            raise TypeError
        return value
    return float(value) if type(current) is float else value


def field_errors(message: str, values: dict) -> dict:
    key = message.split(":", 1)[0].strip()
    return {key: "範囲または組合せが条件を満たしません"} if key in values else {}


def install(service) -> Web:
    return Web(service)
