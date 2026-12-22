"""外部動画（HDD上の過去配信動画）の取り込み、字幕処理への接続、登録解除・削除、配信者単位の一括再生成。

外部動画は既存の sessions / segments に `origin='external'` で入り、文字起こし・標準ASS・拡張ASSは
通常の録画と同じ字幕パイプラインで処理する。原本・入力コメント・既存字幕は読み取り専用で、
参照登録では原本を決して削除しない。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from .comment_srt import SHARED_ANON_ID_RE, UNSYNCED_INSTANT, external_comment_fields
from .database import (
    EXTERNAL_ORIGIN,
    EXTERNAL_PLATFORMS,
    STORAGE_MANAGED,
    STORAGE_REFERENCE,
    broadcasts,
    collection_gaps,
    comments,
    segments,
    sessions,
    speaker_profiles,
    streamers,
)
from .files import (
    checked_local_path,
    file_identity,
    publish_new,
    read_owned_for_check,
    remove_owned,
    require_ntfs,
    session_work_lock,
    volume_mounted,
)
from .media import MediaTools
from .media_ops import reconcile_subtitle_replacements, subtitle_hold_message
from .streamers import INSTAGRAM_HOSTS, TIKTOK_HOSTS, TWITCASTING_HOSTS
from .subtitles import extended_ass_generation, speech_generation
from .voice_profiles import profile_sessions_condition

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".m4v", ".ts", ".flv", ".webm", ".avi"})
SUBTITLE_EXTENSIONS = frozenset({".srt", ".ass", ".ssa", ".vtt"})
SCAN_LIMIT = 2000
COMMENT_LIMIT = 200_000
TEXT_LIMIT_BYTES = 32 * 1024 * 1024
COPY_CHUNK = 8 * 1024 * 1024
MANAGED_DIRECTORY = "external"
UNASSIGNED_DIRECTORY = "未割当"
UNDATED_DIRECTORY = "日付不明"

COMMENT_BASIS_VIDEO = "video"
COMMENT_BASIS_UNSYNCED = "unsynced"

REFERENCE_REQUIRES_NTFS = "参照登録はWindowsローカルのNTFSにある動画だけです。ほかのドライブは管理コピーを選んでください"

_COMMENT_SRT_SUFFIXES = ("_comment.srt", ".comment.srt", "_comments.srt")
_ASS_SUFFIXES = (".ass", "_extended.ass", "_normal.ass")
_AIR_DATE = re.compile(
    r"(?<!\d)(20\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:[ T_-]?([01]\d|2[0-3])(?P<sep>[-_.]?)([0-5]\d)(?:(?P=sep)([0-5]\d))?)?(?!\d)"
)
_JAPANESE_AIR_DATE = re.compile(
    r"(?<!\d)(20\d{2})年(\d{1,2})月(\d{1,2})日"
    r"(?:\s*(\d{1,2})時(\d{1,2})分(?:(\d{1,2})秒)?)?"
)
_SRT_TIME = re.compile(
    r"(\d{1,3}):([0-5]\d):([0-5]\d)[,.](\d{1,3})\s*-->\s*(\d{1,3}):([0-5]\d):([0-5]\d)[,.](\d{1,3})"
)
_ASS_TIME = re.compile(r"(\d+):([0-5]\d):([0-5]\d)[.](\d{1,2})")
_ASS_TAG = re.compile(r"\{[^}]*\}")
_TXT_AUTHOR = re.compile(r"(（|\()\s*@?((?:[A-Za-z0-9_]+:)?[A-Za-z0-9_][A-Za-z0-9_.-]{0,99})\s*(）|\))$")


class ExternalVideoError(Exception):
    """利用者へそのまま見せられる理由を持つ失敗。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ------------------------------------------------------------------ 純粋関数（日付・コメント解析）
def parse_air_date(name: str, zone: ZoneInfo) -> datetime | None:
    """ファイル名の日付から配信日時（UTC）を返す。更新日時は使わない。日付だけなら現地 00:00。"""
    return _filename_air_date(name, zone)[0]


def _filename_air_date(name: str, zone: ZoneInfo) -> tuple[datetime | None, bool]:
    """日時と時刻表記の有無を返す。日付のみと明示された午前0時を区別する。"""
    match = _AIR_DATE.search(name) or _JAPANESE_AIR_DATE.search(name)
    if match is None:
        return None, False
    year, month, day, hour, *_, minute, second = match.groups()
    try:
        local = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0), tzinfo=zone)
    except ValueError:
        return None, False
    return local.astimezone(UTC), hour is not None


def parse_user_date(value: str, zone: ZoneInfo) -> datetime:
    """配信日と任意の時刻（分または秒まで）を表示タイムゾーンからUTCに変換する。"""
    text = (value or "").strip()
    for pattern in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=zone).astimezone(UTC)
        except ValueError:
            continue
    raise ExternalVideoError(422, "配信日の形式が不正です（例：2026-12-20 または 2026-12-20 13:57:13）")


def read_text_file(path: Path) -> tuple[str, str | None]:
    """コメント・字幕の読込。UTF-8を優先し、読めなければCP932で読んで注記を返す。原本は変更しない。"""
    data = read_owned_for_check(path, file_identity(path), TEXT_LIMIT_BYTES + 1)
    if len(data) > TEXT_LIMIT_BYTES:
        raise ExternalVideoError(422, "コメントファイルが大きすぎます")
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return data.decode("cp932", errors="replace"), "文字コードをShift_JISとして読みました"


def parse_comment_srt(text: str) -> tuple[list[tuple[int, str]], int]:
    """動画先頭からの相対時刻のコメントSRT。（開始ms, 本文）と、読めなかったブロック数を返す。"""
    events: list[tuple[int, str]] = []
    skipped = 0
    for block in re.split(r"\r?\n\s*\r?\n", text.replace("\ufeff", "").strip()):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        index = next((i for i, line in enumerate(lines[:2]) if _SRT_TIME.search(line)), None)
        if index is None:
            skipped += 1
            continue
        match = _SRT_TIME.search(lines[index])
        h, m, s = (int(match.group(i)) for i in range(1, 4))
        body = " ".join(line.strip() for line in lines[index + 1:]).strip()
        if not body:
            skipped += 1
            continue
        events.append(((h * 3600 + m * 60 + s) * 1000 + _fraction_ms(match.group(4)), body))
    return events, skipped


def parse_comment_txt(text: str) -> tuple[list[tuple[int, str, str | None]], int]:
    """録画開始からの経過ms、本文、末尾の括弧内の視聴者IDを返す。"""
    blocks = re.split(r"(?m)^(?=\[\d{4}/)", text.lstrip("\ufeff"))
    header = re.search(r"^【録画開始時間】([^\r\n]+)", blocks[0], re.M)
    if header is None:
        return [], 0
    try:
        start = datetime.strptime(header.group(1).strip(), "%Y年%m月%d日%H時%M分%S秒")
    except ValueError:
        return [], 0

    events: list[tuple[int, str, str | None]] = []
    skipped = 0
    for block in blocks[1:]:
        stamp, _, content = block.partition("]")
        try:
            posted = datetime.strptime(stamp[1:], "%Y/%m/%d %H:%M:%S")
        except ValueError:
            skipped += 1
            continue
        body = " ".join(line.strip() for line in content.splitlines() if line.strip())
        if not body or posted < start:
            skipped += 1
            continue
        author_id = None
        match = _TXT_AUTHOR.search(body)
        if match and (match[1], match[3]) in {("（", "）"), ("(", ")")}:
            author_id = match[2]
            body = body[:match.start()].rstrip()
        events.append(((posted - start) // timedelta(milliseconds=1), body, author_id))
    return events, skipped


def _fraction_ms(digits: str) -> int:
    return int(digits.ljust(3, "0")[:3])


def is_liverecorder_ass(text: str) -> bool:
    """LiveRecorderが出力したASS（Speech／Commentの2スタイル）か。他のASSはコメントとして読み込まない。"""
    return bool(re.search(r"^Style:\s*Speech,", text, re.M) and re.search(r"^Style:\s*Comment,", text, re.M))


def parse_liverecorder_ass(text: str) -> tuple[list[tuple[int, str]], int]:
    """LiveRecorderのASSからコメントイベントだけを読む。発話・補完・隠しCommentは読まない。"""
    events: list[tuple[int, str]] = []
    skipped = 0
    for raw in text.splitlines():
        if not raw.startswith("Dialogue:"):
            continue
        fields = raw[len("Dialogue:"):].lstrip().split(",", 9)
        if len(fields) < 10 or fields[3] != "Comment":
            continue
        match = _ASS_TIME.fullmatch(fields[1].strip())
        if match is None:
            skipped += 1
            continue
        h, m, s, cs = int(match.group(1)), int(match.group(2)), int(match.group(3)), match.group(4)
        body = _ASS_TAG.sub("", fields[9]).replace("\\N", " ").replace("\\n", " ").strip()
        if not body:
            skipped += 1
            continue
        events.append(((h * 3600 + m * 60 + s) * 1000 + int(cs.ljust(2, "0")[:2]) * 10, body))
    return events, skipped


def _parse_comments(text: str, kind: str) -> tuple[list[tuple[int, str, str | None]], int]:
    """取り込み前の件数確認と登録で同じ形式判定・解析を使う。"""
    if kind == "txt":
        return parse_comment_txt(text)
    if kind == "srt":
        events, skipped = parse_comment_srt(text)
    elif kind == "ass" and is_liverecorder_ass(text):
        events, skipped = parse_liverecorder_ass(text)
    else:
        return [], 0
    return [(ms, body, None) for ms, body in events], skipped


def _txt_metadata(text: str) -> dict:
    """再生成用の配信情報だけを残す。ライブURLはサービス判定後に破棄する。"""
    metadata = {}
    fields = {"タイトル": "title", "ユーザー名": "streamer", "ユーザーID": "account"}
    for line in text.splitlines():
        if line.startswith("["):
            break
        match = re.fullmatch(r"【([^】]+)】(.+)", line)
        if not match:
            continue
        key, value = match[1], match[2].strip()
        if key in fields:
            metadata[fields[key]] = value[:500]
        if key != "ライブURL":
            continue
        try:
            url = urlsplit(value)
        except ValueError:
            continue
        if url.scheme not in ("http", "https"):
            continue
        for platform, hosts in (("twitcasting", TWITCASTING_HOSTS), ("tiktok", TIKTOK_HOSTS), ("instagram", INSTAGRAM_HOSTS)):
            if url.hostname in hosts:
                metadata["platform"] = platform
                break
    return metadata


def _identity_key(path: Path) -> str:
    return hashlib.sha1(os.path.normcase(str(path)).encode("utf-8")).hexdigest()[:16]


def _safe_name(value: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", value).strip(" .")
    return cleaned[:60] or UNASSIGNED_DIRECTORY


# ------------------------------------------------------------------ サービス
class ExternalVideos:
    def __init__(
        self, engine, settings: dict, recording_root: Path, subtitles, voices, events, *,
        probe_fn=None,
    ):
        self.engine = engine
        self.settings = settings
        self.recording_root = recording_root
        self.subtitles = subtitles
        self.voices = voices
        self.events = events
        self.probe_fn = probe_fn  # (path) -> 長さms | None。試験で差し替える
        self._probe_tools: MediaTools | None = None
        self._lock = threading.Lock()
        self._job: dict | None = None

    # -------------------------------------------------------------- 共通
    def zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.settings["web"]["display_timezone"])
        except (KeyError, ValueError, OSError):
            return ZoneInfo("UTC")

    def _notify(self) -> None:
        try:
            self.events.notify("history", "dashboard", "speech", "system")
        except Exception:
            logger.debug("external video notify failed", exc_info=True)

    def _probe_duration(self, path: Path) -> int | None:
        if self.probe_fn is not None:
            return self.probe_fn(path)
        # 大量の動画を走査するときも、FFmpeg一式の版・機能確認は一度だけ行う。
        if self._probe_tools is None:
            self._probe_tools = MediaTools.resolve(self.settings["paths"]["ffmpeg_bin"])
        try:
            _codec, _fmt, duration = self._probe_tools.probe(path, 20.0)
        except subprocess.SubprocessError as exc:
            raise ExternalVideoError(422, "動画の録画時間を確認できませんでした") from exc
        return duration

    def _profile_names(self) -> dict[str, str]:
        with self.engine.connect() as connection:
            return {row.id: row.name for row in connection.execute(sa.select(speaker_profiles.c.id, speaker_profiles.c.name))}

    # -------------------------------------------------------------- 走査
    def scan(self, folder: str, *, recursive: bool, storage_mode: str, estimate_air_date: bool = False) -> dict:
        if storage_mode not in (STORAGE_MANAGED, STORAGE_REFERENCE):
            raise ExternalVideoError(422, "保存方式が不正です")
        try:
            root = checked_local_path(Path(folder))
        except (OSError, ValueError) as exc:
            raise ExternalVideoError(422, "フォルダはローカルの絶対パスで指定してください（UNCや再解析ポイントは使えません）") from exc
        if not root.is_dir():
            raise ExternalVideoError(404, "フォルダが見つかりません")
        paths: list[Path] = []
        truncated = False
        walker = os.walk(root) if recursive else [(str(root), [], [p.name for p in root.iterdir() if p.is_file()])]
        for current, dirs, files in walker:
            dirs.sort()
            for name in sorted(files):
                if Path(name).suffix.lower() in VIDEO_EXTENSIONS and not name.startswith("."):
                    paths.append(Path(current) / name)
                    if len(paths) >= SCAN_LIMIT:
                        truncated = True
                        break
            if truncated:
                break
        items = [self.inspect(path, storage_mode=storage_mode, estimate_air_date=estimate_air_date) for path in paths]
        free = None
        try:
            free = shutil.disk_usage(self.recording_root).free
        except OSError:
            pass
        return {
            "folder": str(root), "recursive": recursive, "storage_mode": storage_mode, "items": items,
            "truncated": truncated, "free_bytes": free,
            "reserve_bytes": int(float(self.settings["storage"]["min_free_gib"]) * 1024**3),
        }

    def inspect(self, path: Path, *, storage_mode: str, estimate_air_date: bool = False) -> dict:
        """1本の動画について、取り込み前の確認事項（同名コメント・既存字幕・重複・出力衝突・遮断理由）を集める。"""
        zone = self.zone()
        item: dict = {
            "id": _identity_key(path), "path": str(path), "name": path.name, "size": 0,
            "air_date": None, "air_date_known": False, "air_date_estimated": False, "air_date_has_time": False,
            "comment_source": None,
            "existing_subtitles": [], "duplicates": [], "collision": False, "blockers": [], "warnings": [],
        }
        try:
            checked = checked_local_path(path)
            info = checked.stat()
            identity = file_identity(checked)
        except FileNotFoundError:
            item["blockers"].append("動画が見つかりません")
            return item
        except (OSError, ValueError):
            item["blockers"].append("動画を確認できません（再解析ポイント・リンク数2以上・ローカル以外のパスは取り込めません）")
            return item
        item["size"] = info.st_size
        if info.st_size <= 0:
            item["blockers"].append("動画が空です")
        if storage_mode == STORAGE_REFERENCE:
            try:
                require_ntfs(checked)
            except (OSError, ValueError):
                item["blockers"].append(REFERENCE_REQUIRES_NTFS)
        source, subtitles_found, collision = self._companions(checked, storage_mode)
        item["comment_source"], item["existing_subtitles"], item["collision"] = source, subtitles_found, collision
        if collision:
            item["warnings"].append(
                "動画と同じ名前のASSが既にあるため、字幕は公開されません（既存の字幕は変更しません）。"
                "管理コピーで取り込むと公開できます"
            )
        item["duplicates"] = self._duplicates(checked, identity, info.st_size)
        if any(entry["exact"] for entry in item["duplicates"]):
            item["blockers"].append("この動画は取り込み済みです")
        parsed, has_time = _filename_air_date(path.stem, zone)
        if estimate_air_date and not has_time and not item["blockers"]:
            try:
                duration_ms = self._probe_duration(checked)
                if not duration_ms or duration_ms < 0:
                    raise ValueError("録画時間が不明です")
                estimated = datetime.fromtimestamp(info.st_mtime, UTC) - timedelta(milliseconds=duration_ms)
                if file_identity(checked) != identity or checked.stat().st_mtime_ns != info.st_mtime_ns:
                    raise ValueError("確認中に動画が変わりました")
                parsed = estimated
                item["air_date_estimated"] = True
            except (OSError, ValueError, OverflowError, RuntimeError, subprocess.SubprocessError, ExternalVideoError):
                item["warnings"].append("更新日時と録画時間から配信日時を推定できませんでした。配信日を確認してください。")
        if parsed is not None:
            item["air_date"] = parsed.astimezone(zone).strftime("%Y-%m-%dT%H:%M:%S")
            item["air_date_known"] = True
            item["air_date_has_time"] = has_time or item["air_date_estimated"]
        elif not item["blockers"]:
            item["warnings"].append("配信日が不明です。空欄のまま取り込むと「日付不明」になります。")
        return item

    def _companions(self, video: Path, storage_mode: str) -> tuple[dict | None, list[str], bool]:
        stem = video.stem
        folder = video.parent
        source = None
        others: list[str] = []
        try:
            siblings = {p.name.casefold(): p for p in folder.iterdir() if p.is_file()}
        except OSError:
            return None, [], False
        # 同じコメントを重ねないよう、専用SRT、同名TXT、生成済みASSから1つだけ選ぶ。
        for suffix in (*_COMMENT_SRT_SUFFIXES, ".txt", *_ASS_SUFFIXES):
            hit = siblings.get((stem + suffix).casefold())
            if hit is not None:
                source = self._comment_source(hit, hit.suffix[1:].lower())
                if source is not None:
                    break
        prefix = stem.casefold()
        for lowered, found in siblings.items():
            if lowered.startswith(prefix) and found.suffix.lower() in SUBTITLE_EXTENSIONS:
                if source is None or found != Path(source["path"]):
                    others.append(found.name)
        collision = storage_mode == STORAGE_REFERENCE and (stem + ".ass").casefold() in siblings
        return source, sorted(others), collision

    def _comment_source(self, path: Path, kind: str) -> dict | None:
        try:
            text, note = read_text_file(path)
            events, skipped = _parse_comments(text, kind)
        except (OSError, ValueError, ExternalVideoError):
            return None
        if not events:
            return None
        if kind == "txt":
            note = " ".join(filter(None, (note, "TXTの【録画開始時間】を動画の先頭として、投稿日時から位置を計算しました。")))
        return {
            "path": str(path), "name": path.name, "kind": kind, "count": len(events), "skipped": skipped,
            "note": note, "platform": _txt_metadata(text).get("platform") if kind == "txt" else None,
        }

    def _duplicates(self, video: Path, identity: tuple[int, int], size: int) -> list[dict]:
        found: list[dict] = []
        key = os.path.normcase(str(video))
        with self.engine.connect() as connection:
            rows = connection.execute(
                sa.select(segments.c.session_id, segments.c.path, segments.c.volume_id, segments.c.file_id,
                          segments.c.size_bytes, sessions.c.source_path, sessions.c.origin)
                .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id))
                .where(segments.c.state == "valid")
            ).all()
        for row in rows:
            exact = (
                (row.volume_id, row.file_id) == (str(identity[0]), str(identity[1]))
                or (row.path and os.path.normcase(row.path) == key)
                or (row.source_path and os.path.normcase(row.source_path) == key)
            )
            same_name = (
                row.origin == EXTERNAL_ORIGIN and row.path and Path(row.path).name.casefold() == video.name.casefold()
                and row.size_bytes == size
            )
            if exact or same_name:
                found.append({"session_id": row.session_id, "exact": bool(exact)})
        return found

    # -------------------------------------------------------------- 取り込み
    def start_import(self, items: list[dict], *, storage_mode: str) -> dict:
        if storage_mode not in (STORAGE_MANAGED, STORAGE_REFERENCE):
            raise ExternalVideoError(422, "保存方式が不正です")
        if not items or len(items) > SCAN_LIMIT:
            raise ExternalVideoError(422, "取り込む動画を選んでください")
        with self._lock:
            if self._job is not None and self._job["state"] == "running":
                raise ExternalVideoError(409, "別の取り込みを実行中です")
            job = {
                "id": uuid4().hex, "state": "running", "storage_mode": storage_mode, "total": len(items), "done": 0,
                "results": [], "cancel": False, "started_at": datetime.now(UTC).isoformat(),
            }
            self._job = job
        thread = threading.Thread(target=self._run_import, args=(job, items), name="external-import", daemon=True)
        thread.start()
        return self.job_status()

    def cancel_import(self) -> dict:
        with self._lock:
            if self._job is not None and self._job["state"] == "running":
                self._job["cancel"] = True
        return self.job_status()

    def job_status(self) -> dict:
        with self._lock:
            job = self._job
            if job is None:
                return {"state": "idle"}
            return {k: (list(v) if isinstance(v, list) else v) for k, v in job.items() if k != "cancel"}

    def wait_idle(self, timeout: float = 30.0) -> None:
        """試験用。取り込み処理の完了を待つ。"""
        deadline = threading.Event()
        for _ in range(int(timeout * 20)):
            if self.job_status().get("state") != "running":
                return
            deadline.wait(0.05)

    def _run_import(self, job: dict, items: list[dict]) -> None:
        try:
            for entry in items:
                if job["cancel"]:
                    result = {"path": entry.get("path"), "state": "skipped", "reason": "取り込みを中止しました"}
                else:
                    result = self._import_one(entry, job["storage_mode"])
                with self._lock:
                    job["results"].append(result)
                    job["done"] += 1
            with self._lock:
                job["state"] = "cancelled" if job["cancel"] else "completed"
        except Exception:
            logger.exception("external import failed")
            with self._lock:
                job["state"] = "failed"
        finally:
            self._notify()

    def import_now(self, entry: dict, storage_mode: str) -> dict:
        """試験・内部用。1本を同期で取り込む。"""
        return self._import_one(entry, storage_mode)

    def _import_one(self, entry: dict, storage_mode: str) -> dict:
        raw = entry.get("path")
        result = {"path": raw, "state": "failed", "reason": ""}
        try:
            if not isinstance(raw, str) or Path(raw).suffix.lower() not in VIDEO_EXTENSIONS:
                raise ExternalVideoError(422, "動画ファイルではありません")
            path = Path(raw)
            item = self.inspect(path, storage_mode=storage_mode)  # 画面の値は信用せず、サーバー側で確認し直す
            if item["blockers"]:
                raise ExternalVideoError(409, item["blockers"][0])
            if item["collision"] and not entry.get("accept_collision"):
                raise ExternalVideoError(409, "動画と同じ名前のASSが既にあります。確認のうえ取り込む場合は出力衝突を承諾してください")
            profile_id = entry.get("profile_id") or None
            if profile_id is not None:
                with self.engine.connect() as connection:
                    if connection.scalar(sa.select(speaker_profiles.c.id).where(speaker_profiles.c.id == profile_id)) is None:
                        raise ExternalVideoError(422, "指定した配信者が見つかりません")
            air = self._anchor(entry, item)
            sync_offset = int(entry.get("sync_offset_ms") or 0)
            if abs(sync_offset) > 24 * 3600 * 1000:
                raise ExternalVideoError(422, "コメントの補正値が範囲外です")
            basis = entry.get("comment_basis") or COMMENT_BASIS_VIDEO
            if basis not in (COMMENT_BASIS_VIDEO, COMMENT_BASIS_UNSYNCED):
                raise ExternalVideoError(422, "コメントの時刻基準が不正です")
            platform = entry.get("platform", (item.get("comment_source") or {}).get("platform"))
            if platform is not None and platform not in EXTERNAL_PLATFORMS:
                raise ExternalVideoError(422, "配信サービスの指定が不正です")
            events, comment_note, metadata = self._load_comments(
                item.get("comment_source"), bool(entry.get("import_comments", True)), platform,
            )
            if platform:
                metadata["platform"] = platform
            else:
                metadata.pop("platform", None)
            title = str(entry.get("title") or "").strip()[:200]
            if title:
                metadata["title"] = title
            session_id = self._register(
                path, item, air, profile_id=profile_id, storage_mode=storage_mode, events=events,
                sync_offset=sync_offset, basis=basis, title=title or path.stem, metadata=metadata,
            )
            result.update(state="done", session_id=session_id, reason=comment_note or "")
            self.subtitles.enqueue_session(session_id)
        except ExternalVideoError as exc:
            result["reason"] = exc.message
        except (OSError, ValueError, sa.exc.SQLAlchemyError) as exc:
            logger.warning("external import failed path=%s", raw, exc_info=True)
            from .files import file_failure_reason

            result["reason"] = file_failure_reason(exc, action="取り込め")
        return result

    def _anchor(self, entry: dict, item: dict) -> tuple[datetime, str]:
        """配信日時（UTC）とその根拠。不明なら取り込み時刻を内部の基準にだけ使う。"""
        override = (entry.get("air_date") or "").strip()
        zone = self.zone()
        if not override and (entry.get("air_date_unknown") or not item["air_date_known"]):
            return datetime.now(UTC), "unknown"
        start = parse_user_date(override or item["air_date"], zone)
        if override and entry.get("air_date_estimated") and ":" in override:
            return start, "mtime-duration"
        if override and (not item["air_date_known"] or start != parse_user_date(item["air_date"], zone)
                         or (":" in override) != item["air_date_has_time"]):
            return start, "manual" if ":" in override else "manual-date"
        return start, "filename" if item["air_date_has_time"] else "filename-date"

    def _known_viewer_names(self, platform: str | None, ids: set[str]) -> dict[str, str]:
        """同じサービスの通常録画で最後に保存した非匿名の表示名をIDごとに取得する。"""
        if not platform or not ids:
            return {}
        key = sa.func.lower(sa.func.ltrim(comments.c.author_id, "@"))
        history = comments.join(sessions).join(broadcasts)
        names = {}
        with self.engine.connect() as conn:
            for batch in batched(ids, 10000):
                latest = sa.select(sa.func.max(comments.c.id)).select_from(history).where(
                    broadcasts.c.platform == platform, key.in_(batch), comments.c.is_anonymous.is_(False),
                    sa.func.trim(comments.c.author_name) != "", comments.c.author_name != "匿名コメント",
                ).group_by(key)
                rows = conn.execute(sa.select(key, comments.c.author_name).where(comments.c.id.in_(latest)))
                names.update(rows.all())
        return names

    def _load_comments(self, source: dict | None, wanted: bool, platform: str | None) -> tuple[list[tuple[int, str, str | None, str | None]], str | None, dict]:
        if not wanted or not source:
            return [], None, {}
        text, note = read_text_file(Path(source["path"]))
        metadata = _txt_metadata(text) if source["kind"] == "txt" else {}
        events, _ = _parse_comments(text, source["kind"])
        events = events[:COMMENT_LIMIT]
        ids = {uid.lower() for _, _, uid in events if uid and not SHARED_ANON_ID_RE.fullmatch(uid.lower())}
        names = self._known_viewer_names(platform, ids)
        return [(ms, body, uid, names.get(uid.lower()) if uid else None) for ms, body, uid in events], note, metadata

    def _register(
        self, path: Path, item: dict, air: tuple[datetime, str], *, profile_id, storage_mode, events, sync_offset,
        basis, title, metadata,
    ) -> str:
        anchor, date_source = air
        known = date_source != "unknown"
        checked = checked_local_path(path)
        before = checked.stat()
        identity = file_identity(checked)
        copy_path: Path | None = None
        if storage_mode == STORAGE_MANAGED:
            copy_path = self._copy_into_root(checked, before, profile_id, anchor if known else None)
            media_path = copy_path
        else:
            require_ntfs(checked)
            media_path = checked
        try:
            media_id = file_identity(media_path)
            duration = self._probe_duration(media_path)
            session_id, segment_id = uuid4().hex, uuid4().hex
            now = datetime.now(UTC)
            now_iso = now.isoformat()
            anchor_iso = anchor.isoformat()
            unsynced = bool(events) and basis == COMMENT_BASIS_UNSYNCED
            rows = []
            for index, (start_ms, body, uid, name) in enumerate(events, start=1):
                instant = UNSYNCED_INSTANT if unsynced else (anchor + timedelta(milliseconds=start_ms)).isoformat()
                rows.append({
                    "session_id": session_id, "event_id": f"external-{index:06d}-{start_ms}", "posted_at": instant,
                    "received_at": instant, **external_comment_fields(body, uid, name),
                    "recording_offset_ms": start_ms, "saved_at": now_iso,
                })
            with self.engine.begin() as connection:
                connection.execute(sessions.insert().values(
                    id=session_id, broadcast_id=None, started_at=anchor_iso, ended_at=now_iso, recording_state="valid",
                    comment_state="unsynced" if unsynced else "complete", mode="external", origin=EXTERNAL_ORIGIN,
                    storage_mode=storage_mode, speaker_profile_id=profile_id, started_at_known=known,
                    external_metadata={**metadata, "date_source": date_source},
                    source_path=str(checked), external_title=title, converged_at=now_iso,
                    comment_received=len(rows), comment_saved=len(rows),
                ))
                connection.execute(segments.insert().values(
                    id=segment_id, session_id=session_id, state="valid", temporary_path=None, path=str(media_path),
                    volume_id=str(media_id[0]), file_id=str(media_id[1]), duration_ms=duration, started_at=anchor_iso,
                    sync_method="external", size_bytes=media_path.stat().st_size, raw_retained=False, segment_no=1,
                    sync_offset_ms=sync_offset, video_saved_at=now_iso,
                ))
                if rows:
                    connection.execute(comments.insert(), rows)
            if file_identity(checked) != identity:
                logger.warning("external source changed while registering")
            return session_id
        except BaseException:
            if copy_path is not None:
                self._discard_copy(copy_path)
            raise

    def _copy_into_root(self, source: Path, before, profile_id, anchor: datetime | None) -> Path:
        root = checked_local_path(self.recording_root)
        require_ntfs(root)
        reserve = int(float(self.settings["storage"]["min_free_gib"]) * 1024**3)
        if shutil.disk_usage(root).free < before.st_size + reserve:
            raise ExternalVideoError(409, "録画先の空き容量が足りません")
        owner = UNASSIGNED_DIRECTORY
        if profile_id:
            owner = _safe_name(self._profile_names().get(profile_id, UNASSIGNED_DIRECTORY))
        zone = self.zone()
        day = anchor.astimezone(zone).strftime("%Y-%m-%d") if anchor is not None else UNDATED_DIRECTORY
        directory = root / MANAGED_DIRECTORY / owner / day
        directory.mkdir(parents=True, exist_ok=True)
        directory = checked_local_path(directory)
        part = directory / f".{uuid4().hex}.part"
        try:
            with source.open("rb") as reader, part.open("xb") as writer:
                while chunk := reader.read(COPY_CHUNK):
                    writer.write(chunk)
                writer.flush()
                os.fsync(writer.fileno())
            after = source.stat()
            if part.stat().st_size != before.st_size or (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                raise ExternalVideoError(409, "コピー中に元の動画が変更されました。取り込み直してください")
            identity = file_identity(part)
            for number in range(1, 1000):
                name = source.name if number == 1 else f"{source.stem} ({number}){source.suffix}"
                target = directory / name
                if target.exists():
                    continue
                try:
                    publish_new(part, target, expected_id=identity)
                    return target
                except FileExistsError:
                    continue
            raise ExternalVideoError(409, "管理コピーの保存名を決められません")
        except BaseException:
            try:
                if part.exists():
                    remove_owned(part, file_identity(part))
            except (OSError, ValueError):
                logger.warning("external copy cleanup failed", exc_info=True)
            raise

    def _discard_copy(self, copy_path: Path) -> None:
        try:
            remove_owned(copy_path, file_identity(copy_path))
            _rmdir_if_empty(copy_path.parent)
        except (OSError, ValueError):
            logger.warning("external copy cleanup failed", exc_info=True)

    def orphan_report(self) -> list[dict]:
        """管理コピーの置き場に残った、DBに登録されていないファイルと `.part` を検出して報告する（削除はしない）。
        コピーの公開からDBへの書込みの間に中断した場合などに残る。"""
        managed_root = self.recording_root / MANAGED_DIRECTORY
        if not managed_root.is_dir():
            return []
        with self.engine.connect() as connection:
            known = {_resolved(raw) for raw in connection.scalars(
                sa.select(segments.c.path).select_from(segments.join(sessions, segments.c.session_id == sessions.c.id))
                .where(sessions.c.origin == EXTERNAL_ORIGIN, segments.c.path.is_not(None))
            )}
        found: list[dict] = []
        for current, _dirs, files in os.walk(managed_root):
            for name in files:
                path = Path(current) / name
                if name.endswith(".part"):
                    found.append({"path": str(path), "kind": "part"})
                elif path.suffix.lower() in VIDEO_EXTENSIONS and _resolved(path) not in known:
                    found.append({"path": str(path), "kind": "unregistered_copy"})
        for item in found:
            logger.warning("external managed leftover (not deleted): kind=%s path=%s", item["kind"], item["path"])
        return found

    # -------------------------------------------------------------- 削除・登録解除
    def remove(self, session_id: str, *, mode: str, keep_subtitles: bool = False) -> dict:
        """参照＝登録解除（原本は削除しない）、管理コピー＝コピーと生成字幕を含めて削除。"""
        if mode not in ("unregister", "delete_copy"):
            raise ExternalVideoError(422, "削除方法が不正です")
        with session_work_lock(session_id):
            if not reconcile_subtitle_replacements(self.engine, session_id):
                raise ExternalVideoError(409, subtitle_hold_message(
                    self.engine, session_id, "字幕置換の状態を照合できないため削除を保留しています",
                ))
            with self.engine.connect() as connection:
                sess = connection.execute(sa.select(sessions).where(sessions.c.id == session_id)).first()
                if sess is None or sess.origin != EXTERNAL_ORIGIN:
                    raise ExternalVideoError(404, "外部動画が見つかりません")
                segs = connection.execute(sa.select(segments).where(segments.c.session_id == session_id)).all()
            if (mode == "unregister") != (sess.storage_mode == STORAGE_REFERENCE):
                raise ExternalVideoError(
                    422, "参照登録は登録解除、管理コピーは「管理コピーを含めて削除」を使ってください",
                )
            busy = {"pending", "running", "publishing"}
            if any(seg.speech_state in busy or seg.ass_state in busy for seg in segs):
                raise ExternalVideoError(409, "字幕の生成中は削除できません。完了または中止してから実行してください")
            columns = [("srt_path", "srt_volume_id", "srt_file_id"), ("speech_path", "speech_volume_id", "speech_file_id"),
                       ("ass_path", "ass_volume_id", "ass_file_id")]
            if sess.storage_mode == STORAGE_MANAGED:
                columns.insert(0, ("path", "volume_id", "file_id"))
            elif keep_subtitles:
                columns = []
            targets: list[tuple[Path, tuple[int, int]]] = []
            for seg in segs:
                # 管理コピーの削除範囲は、取り込み時の構造 `<保存先>/external/<配信者>/<日付>/<動画>` から区間ごとに決める。
                # 保存先を変更しても旧保存先の管理コピーを消せる。構造に合わない記録や所有世代が合わないファイルは消さない。
                managed_root = root = None
                if sess.storage_mode == STORAGE_MANAGED:
                    managed_root, root = self._managed_areas(seg)
                for path_col, vol_col, fid_col in columns:
                    raw = getattr(seg, path_col)
                    if not raw:
                        continue
                    target = checked_local_path(Path(raw))
                    # 参照の生成字幕は原本の隣にあるため、範囲の確認は管理コピーだけに適用する
                    if sess.storage_mode == STORAGE_MANAGED:
                        area = managed_root if path_col == "path" else root
                        if not _is_within(target, area):
                            raise ExternalVideoError(409, f"管理領域の外にあるため削除しません: {target.name}")
                    if not volume_mounted(target):
                        raise ExternalVideoError(
                            409, f"保存先のドライブ（{target.anchor or str(target.parent)}）に接続できないため、削除できません。"
                                 "接続してからもう一度実行してください（登録は変えていません）",
                        )
                    try:
                        actual = file_identity(target)
                    except FileNotFoundError:
                        continue
                    expected = (getattr(seg, vol_col), getattr(seg, fid_col))
                    if not all(expected) or actual != (int(expected[0]), int(expected[1])):
                        raise ExternalVideoError(409, f"ファイルの所有世代を確認できないため削除しません: {target.name}")
                    targets.append((target, actual))
            removed = 0
            for target, identity in targets:
                try:
                    remove_owned(target, identity)
                except OSError as exc:
                    # 途中で失敗しても登録は変えない。削除済みの分は再実行で飛ばして続きを消せる。
                    raise ExternalVideoError(
                        409, f"ファイルを削除できませんでした（{target.name}）：{exc.strerror or exc}。"
                             f"{removed}件は削除済みです。原因を解消してもう一度実行してください（登録は変えていません）",
                    ) from exc
                removed += 1
            with self.engine.begin() as connection:
                connection.execute(collection_gaps.delete().where(collection_gaps.c.session_id == session_id))
                connection.execute(comments.delete().where(comments.c.session_id == session_id))
                connection.execute(segments.delete().where(segments.c.session_id == session_id))
                connection.execute(sessions.delete().where(sessions.c.id == session_id))
            if sess.storage_mode == STORAGE_MANAGED:
                for target, _identity in targets[:1]:
                    _rmdir_if_empty(target.parent)
                    _rmdir_if_empty(target.parent.parent)
        self._notify()
        return {"session_id": session_id, "removed_files": removed, "mode": mode, "deleted": True}

    @staticmethod
    def _managed_areas(seg) -> tuple[Path, Path]:
        """管理コピーの動画の位置から、外部動画用ディレクトリと、その保存先を求める（構造が合わなければ409）。"""
        raw = getattr(seg, "path", None)
        if not raw:
            raise ExternalVideoError(409, "管理コピーの場所が記録されていないため削除しません")
        video = checked_local_path(Path(raw))
        managed_root = video.parent.parent.parent
        if managed_root.name != MANAGED_DIRECTORY or managed_root.parent == managed_root:
            raise ExternalVideoError(409, f"管理領域の外にあるため削除しません: {video.name}")
        return managed_root, managed_root.parent

    # -------------------------------------------------------------- 同期未確定コメントの確定
    SYNC_BASES = ("video", "broadcast", "absolute")

    @staticmethod
    def _clock_ms(text, label: str) -> int:
        """`H:MM:SS` / `HH:MM:SS.mmm`（先頭の符号なし）をミリ秒へ。"""
        match = re.fullmatch(r"(\d{1,3}):([0-5]\d):([0-5]\d)(?:[.,](\d{1,3}))?", str(text or "").strip())
        if match is None:
            raise ExternalVideoError(422, f"{label}は「時:分:秒」で指定してください（例 0:12:30）")
        hours, minutes, seconds, frac = match.groups()
        return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int((frac or "0").ljust(3, "0"))

    def _sync_origin(self, basis: str, origin, offset_ms) -> tuple[int, int]:
        if basis not in self.SYNC_BASES:
            raise ExternalVideoError(422, "コメントの時刻基準が不正です")
        if type(offset_ms) is not int or abs(offset_ms) > 24 * 3600 * 1000:
            raise ExternalVideoError(422, "コメントの補正値は整数のミリ秒で、範囲内で指定してください")
        if basis == "video":
            return 0, offset_ms
        label = "動画の開始までの経過" if basis == "broadcast" else "動画の先頭の実時刻"
        return self._clock_ms(origin, label), offset_ms

    def _unsynced_session(self, connection, session_id: str):
        sess = connection.execute(sa.select(sessions).where(sessions.c.id == session_id)).first()
        if sess is None or sess.origin != EXTERNAL_ORIGIN:
            raise ExternalVideoError(404, "外部動画が見つかりません")
        if sess.comment_state != "unsynced":
            raise ExternalVideoError(409, "この動画のコメントは同期未確定ではありません")
        seg = connection.execute(sa.select(segments).where(segments.c.session_id == session_id, segments.c.state == "valid")).first()
        if seg is None:
            raise ExternalVideoError(409, "動画の区間がありません")
        return sess, seg

    def comment_sync_preview(self, session_id: str, *, basis: str, origin=None, offset_ms: int = 0) -> dict:
        """確定前の確認。保存しない。元の時刻（取り込んだ値）に基準と補正を1回だけ適用した結果を返す。"""
        origin_ms, offset = self._sync_origin(basis, origin, offset_ms)
        with self.engine.connect() as connection:
            _sess, seg = self._unsynced_session(connection, session_id)
            rows = connection.execute(
                sa.select(comments.c.recording_offset_ms, comments.c.body).where(comments.c.session_id == session_id)
                .order_by(comments.c.recording_offset_ms)
            ).all()
        known = seg.duration_ms is not None
        duration = int(seg.duration_ms or 0)
        placed = [(int(r.recording_offset_ms) - origin_ms + offset, r.body) for r in rows]
        # 動画の長さを確認できないときは、全件を範囲外にせず、先頭（0秒）より前かどうかだけで判定する
        inside = [item for item in placed if 0 <= item[0] and (not known or item[0] < duration)]

        def show(item):
            return {"at_ms": item[0], "text": (item[1] or "")[:60]}

        return {
            "session_id": session_id, "segment_id": seg.id, "basis": basis, "origin_ms": origin_ms, "offset_ms": offset,
            "duration_ms": duration if known else None, "duration_known": known,
            "note": None if known else "動画の長さを確認できないため、動画の終わりを超えるかどうかは判定していません（先頭より前かどうかだけを数えています）",
            "total": len(placed), "inside": len(inside), "outside": len(placed) - len(inside),
            "first": show(inside[0]) if inside else None, "last": show(inside[-1]) if inside else None,
            "samples": [show(item) for item in inside[:3]],
        }

    def confirm_comment_sync(self, session_id: str, *, basis: str, origin=None, offset_ms: int = 0) -> dict:
        """基準と補正を確定し、コメントを動画へ重ねて標準ASSだけを作り直す（音声認識はやり直さない）。
        元の時刻（recording_offset_ms）は保持し、補正は区間の補正値に1か所だけ置く（コメント自体の時刻には含めない）。"""
        origin_ms, offset = self._sync_origin(basis, origin, offset_ms)
        with session_work_lock(session_id):
            with self.engine.connect() as connection:
                sess, seg = self._unsynced_session(connection, session_id)
            busy = {"pending", "running", "publishing"}
            if seg.speech_state in busy or seg.ass_state in busy:
                raise ExternalVideoError(409, "字幕の生成中は確定できません。完了または中止してから実行してください")
            anchor = datetime.fromisoformat(seg.started_at)
            with self.engine.begin() as connection:
                rows = connection.execute(
                    sa.select(comments.c.id, comments.c.recording_offset_ms).where(comments.c.session_id == session_id)
                ).all()
                updates = []
                for row in rows:
                    instant = (anchor + timedelta(milliseconds=int(row.recording_offset_ms) - origin_ms)).isoformat()
                    updates.append({"row_id": row.id, "instant": instant})
                if updates:
                    connection.execute(
                        comments.update().where(comments.c.id == sa.bindparam("row_id"))
                        .values(posted_at=sa.bindparam("instant"), received_at=sa.bindparam("instant")),
                        updates,
                    )
                connection.execute(segments.update().where(segments.c.id == seg.id).values(sync_offset_ms=offset))
                connection.execute(sessions.update().where(sessions.c.id == session_id).values(comment_state="complete"))
        regenerated, note = False, None
        with self.engine.connect() as connection:
            fresh = connection.execute(sa.select(segments).where(segments.c.id == seg.id)).one()
            profile = connection.execute(
                sa.select(speaker_profiles).where(speaker_profiles.c.id == sess.speaker_profile_id)
            ).first() if sess.speaker_profile_id else None
        try:
            if fresh.ass_kind == "extended" and fresh.ass_path:
                regenerated, note = self._regenerate_extended_after_sync(fresh, profile)
            elif sess.speaker_profile_id and fresh.speech_state == "completed":
                # 同期の確定まで保留していた自動の拡張ASSを再開する（既定は自動生成）。照合できないときは標準ASSだけ作り直す
                reason = self.subtitles.resume_auto_extended_ass(seg.id)
                if reason is None:
                    regenerated = True
                else:
                    self.subtitles.request_ass_regen(seg.id)
                    regenerated, note = True, reason
            else:
                self.subtitles.request_ass_regen(seg.id)
                regenerated = True
        except (RuntimeError, LookupError, ValueError) as exc:
            note = str(exc)
        self._notify()
        return {"session_id": session_id, "segment_id": seg.id, "confirmed": len(rows), "ass_requested": regenerated, "note": note}

    def _regenerate_extended_after_sync(self, seg, profile) -> tuple[bool, str | None]:
        """公開済みの拡張ASSがコメント同期前の版なので、自動選択版なら確定済みの文字起こしを再利用して作り直す。手動版は置き換えない。"""
        published = _snapshot(seg.ass_published_snapshot_json)
        if published.get("selection_mode") != "auto":
            return False, "手動で選んだ拡張ASSは置き換えません。コメントを重ねるには、タイムラインから拡張ASSを作り直してください"
        if profile is None:
            return False, "配信者が指定されていないため、拡張ASSは作り直していません"
        self.subtitles.request_extended_ass(
            seg.id, speech_generation_id=speech_generation(seg),
            auto_select={
                "profile_id": profile.id, "profile_version": profile.version,
                "overwrite_generation": extended_ass_generation(seg),
            },
        )
        return True, None

    # -------------------------------------------------------------- 一括再生成（配信者単位）
    CONDITIONS = ("standard_only", "skipped", "stale_profile")

    def regeneration_plan(self, profile_id: str, condition: str, *, include_manual: bool = False) -> dict:
        """対象と除外理由。開始前に示し、開始時に世代・配信者ID・プロファイル版を固定する。"""
        if condition not in self.CONDITIONS:
            raise ExternalVideoError(422, "条件が不正です")
        with self.engine.connect() as connection:
            profile = connection.execute(sa.select(speaker_profiles).where(speaker_profiles.c.id == profile_id)).first()
            if profile is None:
                raise ExternalVideoError(404, "配信者が見つかりません")
            rows = connection.execute(
                sa.select(segments, sessions.c.origin, sessions.c.ended_at, sessions.c.recording_state, sessions.c.comment_state,
                          sessions.c.external_title, sessions.c.started_at.label("session_started"),
                          streamers.c.display_name, broadcasts.c.title.label("broadcast_title"))
                .select_from(
                    segments.join(sessions, segments.c.session_id == sessions.c.id)
                    .outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)
                    .outerjoin(streamers, broadcasts.c.streamer_id == streamers.c.id)
                )
                .where(segments.c.state == "valid", profile_sessions_condition(profile_id, listed_only=False))
                .order_by(sessions.c.started_at.desc(), segments.c.segment_no)
            ).all()
            listed = set(connection.scalars(sa.select(sessions.c.id).where(profile_sessions_condition(profile_id))))
        targets: list[dict] = []
        excluded: list[dict] = []
        for row in rows:
            label = row.external_title or row.broadcast_title or row.id
            published = _snapshot(row.ass_published_snapshot_json)
            manual = row.ass_kind == "extended" and published.get("selection_mode") != "auto"
            reason = self._exclusion(row, condition, profile, published, manual, include_manual, listed=row.session_id in listed)
            entry = {
                "segment_id": row.id, "session_id": row.session_id, "title": label, "origin": row.origin,
                "manual": manual,
            }
            if reason:
                excluded.append({**entry, "reason": reason})
            else:
                targets.append({
                    **entry,
                    "speech_generation": speech_generation(row),
                    "overwrite_generation": extended_ass_generation(row),
                    "profile_version": profile.version,
                })
        return {
            "profile_id": profile_id, "profile_name": profile.name, "profile_version": profile.version,
            "condition": condition, "include_manual": include_manual, "targets": targets, "excluded": excluded,
        }

    def _exclusion(self, row, condition, profile, published, manual, include_manual, *, listed: bool = True) -> str | None:
        if row.ended_at is None or row.recording_state == "active":
            return "録画中です"
        if not listed:
            return "アカウントが配信者の一覧から外れているため、声を照合できません"
        if row.origin == EXTERNAL_ORIGIN and row.comment_state == "unsynced":
            return "コメントの同期が未確定です（確定すると拡張ASSの対象になります）"
        if self.subtitles.migration_running and self.subtitles.migration_running():
            return "移行中です"
        if self.subtitles._archive_deletion_recorded(row.session_id):
            return "削除中です（アーカイブの削除処理が始まっています）"
        if row.ass_state in ("pending", "running") or row.speech_state in ("pending", "running", None):
            return "字幕を処理中です"
        if row.speech_state != "completed" or not row.speech_cue_count:
            return "確定した発話がありません"
        if not row.path:
            return "動画の所有情報がありません"
        try:
            if not volume_mounted(Path(row.path)) or file_identity(Path(row.path)) != (int(row.volume_id), int(row.file_id)):
                return "動画を照合できません（移動・差し替え・未接続）"
        except (OSError, TypeError, ValueError):
            return "動画を照合できません（移動・差し替え・未接続）"
        if manual and not include_manual:
            return "手動で選んだ版は対象外です"
        if condition == "standard_only":
            if row.ass_kind != "standard" or not row.ass_path:
                return "標準ASSのみの区間ではありません"
        elif condition == "skipped":
            if not (row.ass_state == "blocked" and row.ass_attempt_kind == "extended"):
                return "自動選択を見送った区間ではありません"
        elif condition == "stale_profile":
            snapshot_version = published.get("profile_version")
            if row.ass_kind != "extended" or published.get("selection_mode") != "auto" or snapshot_version == profile.version:
                return "現在と異なるプロファイル版で生成した自動版ではありません"
        try:
            state = self.voices.segment_state(row.id)
        except Exception:
            return "配信者の照合状態を確認できません"
        if state["status"]["state"] != "ready":
            return "配信者の登録が不足しています"
        if state["profile_id"] != profile.id or state["generation"] != speech_generation(row):
            return "配信者または字幕世代が一致しません"
        return None

    def _active_regeneration(self, profile_id: str) -> list:
        """配信者の通常録画・外部動画のうち、一括再生成で起動した待機中・生成中の拡張ASS（区間ID・状態）。個別の再生成や自動生成は含めない。"""
        with self.engine.connect() as connection:
            rows = connection.execute(
                sa.select(segments.c.id, segments.c.ass_state, segments.c.ass_attempt_snapshot_json)
                .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id))
                .where(
                    segments.c.state == "valid", segments.c.ass_attempt_kind == "extended",
                    segments.c.ass_state.in_(("pending", "running")), profile_sessions_condition(profile_id),
                )
            ).all()
        return [row for row in rows if _snapshot(row.ass_attempt_snapshot_json).get("batch_id")]

    def pending_regeneration_count(self, profile_id: str) -> int:
        """取消の対象になる待機中の区間数（パネルの取消ボタンの有効・無効に使う）。"""
        return sum(1 for row in self._active_regeneration(profile_id) if row.ass_state == "pending")

    def cancel_regeneration(self, profile_id: str) -> dict:
        """配信者の一括再生成のうち、まだ始まっていない（待機中の）区間だけを取り消す。実行中は通常の中止に従う。"""
        with self.engine.connect() as connection:
            if connection.scalar(sa.select(speaker_profiles.c.id).where(speaker_profiles.c.id == profile_id)) is None:
                raise ExternalVideoError(404, "配信者が見つかりません")
        rows = self._active_regeneration(profile_id)
        cancelled = sum(1 for row in rows if row.ass_state == "pending" and self.subtitles.cancel_pending_extended_ass(row.id))
        running = sum(1 for row in rows if row.ass_state == "running")
        self._notify()
        return {"profile_id": profile_id, "cancelled": cancelled, "running": running}
    def start_regeneration(self, profile_id: str, condition: str, *, include_manual: bool = False,
                           confirm_overwrite_manual: bool = False, expected_segments: list[str] | None = None) -> dict:
        if include_manual and not confirm_overwrite_manual:
            raise ExternalVideoError(422, "手動版を含める場合は、手動版への上書きを確認してください")
        plan = self.regeneration_plan(profile_id, condition, include_manual=include_manual)
        if expected_segments is not None and set(expected_segments) != {target["segment_id"] for target in plan["targets"]}:
            # 確認ダイアログで示した対象と今の対象が違う（状態が変わった）。何も始めず、確認し直してもらう。
            raise ExternalVideoError(409, "作り直す対象が確認したときから変わりました。もう一度「対象を確認…」から実行してください")
        accepted, skipped = [], []
        batch_id = uuid4().hex
        for target in plan["targets"]:
            try:
                self.subtitles.request_extended_ass(
                    target["segment_id"], speech_generation_id=target["speech_generation"],
                    auto_select={
                        "profile_id": profile_id, "profile_version": target["profile_version"],
                        "overwrite_generation": target["overwrite_generation"], "batch_id": batch_id,
                    },
                )
                accepted.append(target["segment_id"])
            except (RuntimeError, LookupError, ValueError) as exc:
                skipped.append({"segment_id": target["segment_id"], "title": target["title"], "reason": str(exc)})
        return {"accepted": accepted, "skipped": skipped, "excluded": plan["excluded"], "batch_id": batch_id}


def _snapshot(raw: str | None) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _resolved(path) -> str:
    """パスの比較用。シンボリックリンク・短縮名・大小文字の違いをそろえる（解決できなければ元の表記）。"""
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _is_within(path: Path, area: Path) -> bool:
    try:
        path.resolve().relative_to(area.resolve())
        return True
    except (ValueError, OSError):
        return False


def _rmdir_if_empty(path: Path) -> None:
    try:
        if path.parent != path and path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass
