import asyncio
import hashlib
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import __version__, health, web
from .database import open_database
from .external_videos import ExternalVideos
from .files import write_new
from .logs import configure_file_logging, redact
from .maintenance import (
    BackupNameCollision,
    StorageReconciler,
    backup_directory,
    compute_code_revision,
    create_backup,
    read_maintenance_request,
    reconcile_committed_deletions,
    resume_backup_publications,
    run_retention_sweep,
    run_scheduled_backup,
)
from .media import MediaTools
from .migration import StorageMigrator, recover_migration
from .models import ALLOWED_MODELS, ModelManager
from .monitor import MonitorScheduler, make_probe_fn
from .notices import Notices
from .reasons import media_tools_reason
from .recorder import Events, Recorder, Rejected, recording_activity_label
from .recovery import save_last_good
from .retitle import recover_retitle
from .runtime import (
    Target,
    _release_dead_runtime_locked,
    bound_socket,
    exclusive,
    json_bytes,
    process_creation_time,
    read_json,
)
from .secrets_env import Secrets
from .subtitles import SubtitlePipeline
from .voice_profiles import VoiceProfiles
from .workers import ServiceSelectorLoop

logger = logging.getLogger("live_recorder_windows")
# Windows closes an app that does not answer shutdown in about 5 seconds.
SESSION_STOP_BUDGET_SECONDS = 5.0
_SESSION_CONTROL_TYPES = {2, 5, 6}  # CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT


def session_control_handler(ctrl_type: int, flag: threading.Event) -> bool:
    """Note Windows session end. Other control events stay with their existing handlers."""
    if ctrl_type in _SESSION_CONTROL_TYPES:
        flag.set()
        return True
    return False


def install_session_stop_handler(flag: threading.Event):
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    prototype = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def _on_ctrl(ctrl_type):
        return session_control_handler(int(ctrl_type), flag)

    callback = prototype(_on_ctrl)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel32.SetConsoleCtrlHandler(callback, True):
        return None
    return callback

MAX_BODY = 1024 * 1024
MUTATIONS = [
    ("POST", re.compile(r"/partials/url-check")),
    ("POST", re.compile(r"/api/v1/sessions/instant")),
    ("POST", re.compile(r"/api/v1/instagram/trial")),
    ("POST", re.compile(r"/api/v1/instagram/login")),
    ("POST", re.compile(r"/api/v1/sessions/[0-9a-f]{32}/stop")),
    ("POST", re.compile(r"/api/v1/sessions/[0-9a-f]{32}/retitle")),
    ("DELETE", re.compile(r"/api/v1/sessions/[0-9a-f]{32}")),
    ("POST", re.compile(r"/api/v1/storage/reconcile")),
    ("POST", re.compile(r"/api/v1/storage/reconcile/cancel")),
    ("POST", re.compile(r"/api/v1/storage/migrations")),
    ("POST", re.compile(r"/api/v1/storage/migrations/cancel")),
    ("POST", re.compile(r"/api/v1/backups")),
    ("POST", re.compile(r"/api/v1/backups/restore")),
    ("DELETE", re.compile(r"/api/v1/backups/restore")),
    ("POST", re.compile(r"/api/v1/streamers")),
    ("PATCH", re.compile(r"/api/v1/streamers/[1-9][0-9]{0,9}")),
    ("DELETE", re.compile(r"/api/v1/streamers/[1-9][0-9]{0,9}")),
    ("PUT", re.compile(r"/api/v1/streamers/order")),
    ("PUT", re.compile(r"/api/v1/streamers/order-mode")),
    ("POST", re.compile(r"/api/v1/streamers/[1-9][0-9]{0,9}/check")),
    ("POST", re.compile(r"/api/v1/segments/[A-Za-z0-9_-]{8,65}/(?:comment-srt|comment-sync|speech-srt)")),
    ("DELETE", re.compile(r"/api/v1/segments/[A-Za-z0-9_-]{8,65}/(?:comment-srt|speech-srt)")),
    ("POST", re.compile(r"/api/v1/segments/[A-Za-z0-9_-]{8,65}/speech")),
    ("POST", re.compile(r"/api/v1/segments/[A-Za-z0-9_-]{8,65}/ass")),
    ("DELETE", re.compile(r"/api/v1/segments/[A-Za-z0-9_-]{8,65}/ass")),
    ("POST", re.compile(r"/api/v1/segments/[A-Za-z0-9_-]{8,65}/(?:speech|ass)/cancel")),
    ("POST", re.compile(r"/api/v1/speech/retry-failed")),
    ("POST", re.compile(r"/api/v1/external-videos/(?:browse|scan|import|import/cancel|regeneration|regeneration/plan|regeneration/cancel)")),
    ("POST", re.compile(r"/api/v1/external-videos/[0-9a-f]{32}/(?:profile|comment-sync(?:/preview)?)")),
    ("POST", re.compile(r"/api/v1/voice-profiles")),
    ("PATCH", re.compile(r"/api/v1/voice-profiles/[0-9a-f]{32}")),
    ("DELETE", re.compile(r"/api/v1/voice-profiles/[0-9a-f]{32}")),
    ("DELETE", re.compile(r"/api/v1/voice-profiles/[0-9a-f]{32}/samples/[0-9a-f]{32}")),
    ("POST", re.compile(r"/api/v1/voice-profiles/[0-9a-f]{32}/reextract")),
    ("PUT", re.compile(r"/api/v1/streamers/[1-9][0-9]{0,9}/profile")),
    ("DELETE", re.compile(r"/api/v1/streamers/[1-9][0-9]{0,9}/profile")),
    ("POST", re.compile(r"/api/v1/segments/[A-Za-z0-9_-]{8,65}/(?:voice-samples|voice-candidates|voice-overlap)")),
    ("POST", re.compile(r"/api/v1/models/[a-z0-9-]{2,40}/download")),
    ("POST", re.compile(r"/api/v1/setup/prepare")),
    ("POST", re.compile(r"/api/v1/setup/cancel")),
    ("PUT", re.compile(r"/api/v1/settings")),
    ("PUT", re.compile(r"/api/v1/ui/page-size")),
    ("POST", re.compile(r"/api/v1/settings/recording-root/browse")),
    ("PUT", re.compile(r"/api/v1/credentials/[a-z_]{1,40}")),
    ("DELETE", re.compile(r"/api/v1/credentials/[a-z_]{1,40}")),
]
ERROR_CODES = {
    400: "BAD_REQUEST", 403: "FORBIDDEN", 404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT", 413: "PAYLOAD_TOO_LARGE", 415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_ERROR", 503: "UNAVAILABLE",
}


def error_body(status: int, message: str, fields: dict | None = None) -> dict:
    body = {"code": ERROR_CODES.get(status, "ERROR"), "message": message}
    if fields:
        body["fields"] = fields
    return {"error": body}


class Service:
    def __init__(
        self, target, settings, engine, recording_ready, recording_root, *,
        data_dir=None, state_dir=None, allow_external: bool | None = None, probe_fn=None, instagram=None,
    ):
        self.target = target
        self.settings = settings
        self.effective = settings  # ライブ反映できる設定は同じ辞書へ反映し、再起動が必要な値は旧値のまま残す
        self.engine = engine
        self.recording_ready = recording_ready
        self.allow_external = (not target.dedicated) if allow_external is None else allow_external
        if getattr(instagram, "auth_only", False) and (self.allow_external or not settings["runtime"]["disable_scheduler"]):
            raise ValueError("実認証試験では通常の外部接続と監視を無効にしてください")
        default_data, default_state, _ = target.directories(settings)
        self.data_dir = data_dir or default_data
        self.state_dir = state_dir or default_state
        self.log_file = configure_file_logging(self.state_dir, settings)
        try:
            reconcile_committed_deletions(target.control, self.data_dir / "live-recorder.sqlite3")
        except (OSError, sqlite3.Error, ValueError) as exc:
            logger.warning("archive deletion reconciliation deferred: %s", type(exc).__name__)
        self.instance_id = str(uuid4())
        self.stopping = False
        self._stop_lock = threading.Lock()
        self.retention_lock = threading.Lock()
        self.backup_lock = threading.Lock()
        self.last_backup: dict | None = None  # 直近のバックアップ試行の結果（成功・失敗）。画面の表示用
        self._backup_retry_at = 0.0
        self.backup_recovery_failures = 0
        self._backup_recovery_retry_at = 0.0
        self._backup_recovery_directory: Path | None = None
        self._workers_stopped = False
        self._worker_deadline = math.inf
        self._shutdown_incomplete = False
        self.started = time.monotonic()
        self.last_heartbeat = self.started
        self.csrf = secrets.token_urlsafe(32)
        self.secrets = Secrets(target.root)
        self.events = Events()
        self.models = ModelManager(self.data_dir, settings, self.secrets, self.events, allow_download=self.allow_external)
        self.subtitles = SubtitlePipeline(
            engine, settings, self.models, self.events, archive_control=target.control, work_dir=self.state_dir,
        )
        self.models.on_ready = lambda name: (
            self.subtitles.release_environment_blocked()
            if ALLOWED_MODELS.get(name, {}).get("purpose") == "speech"
            else None
        )
        self.config_generation = hashlib.sha256(target.config.read_bytes()).hexdigest()
        self._tiktok_http = None
        if self.allow_external and probe_fn is None:
            import httpx

            self._tiktok_http = httpx.Client(trust_env=False, follow_redirects=False)
        self.recorder = Recorder(
            target, settings, engine, recording_root, self.secrets, self.events,
            on_converged=self.subtitles.enqueue_session, allow_external=self.allow_external,
            tiktok_http_client=self._tiktok_http, instagram=instagram,
        )
        if instagram is not None:
            instagram.stopping = lambda: self.stopping or self.recorder.admission_closed
        self.recorder.ready_media = recording_ready
        self.notices = Notices(settings)
        self.recorder.notices = self.notices
        self.reconciler = StorageReconciler(engine, settings, recording_root, self.instance_id, self.recorder, self.events)
        try:
            recover_migration(engine, target.control)
        except Exception as exc:  # 復旧できなくても起動は続け、途中経過は次回に再試行する
            logger.warning("storage migration recovery failed: %s", exc)
        try:
            recover_retitle(engine, target.control)
        except Exception as exc:  # 同上。照合できない物は動かさず、途中経過を残す
            logger.warning("retitle recovery failed: %s", exc)
        self.migrator = StorageMigrator(
            engine, target.control, settings, self.recorder, self.events, lambda: self.recorder.recording,
        )
        self.subtitles.migration_running = lambda: self.migrator.running
        self.voices = VoiceProfiles(
            engine, settings, self.models, self.events, control_dir=target.control, work_dir=self.state_dir,
            migration_running=lambda: self.migrator.running,
        )
        self.subtitles.voices = self.voices
        self.external = ExternalVideos(engine, settings, recording_root, self.subtitles, self.voices, self.events)
        self.code_revision = compute_code_revision()
        self.started_at_utc = datetime.now(UTC).isoformat()
        self.interrupted = self.recorder.recover_interrupted()
        effective_probe = probe_fn if probe_fn is not None else (
            make_probe_fn(target, settings, self.secrets, tiktok_http_client=self._tiktok_http) if self.allow_external else None
        )
        self.monitor = MonitorScheduler(settings, engine, self.recorder, self.events, probe_fn=effective_probe)
        self._maint_stop = threading.Event()
        self._session_stop = threading.Event()
        self._session_handler = None
        self._maint_thread: threading.Thread | None = None
        self.last_retention: dict | None = None
        self.tools, self.tools_error = None, None
        try:
            self.tools = MediaTools.resolve(settings["paths"]["ffmpeg_bin"])
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning("media tools unavailable", exc_info=True)
            self.tools_error = media_tools_reason(exc)
        port = settings["server"]["web_port"]
        self.origin_for = {f"{host}:{port}": f"http://{host}:{port}" for host in ("127.0.0.1", "localhost")}
        self.app = FastAPI(
            title="LiveRecorder API", version=__version__,
            docs_url=None, redoc_url=None, swagger_ui_oauth2_redirect_url=None,
        )
        self.app.middleware("http")(self.security)
        self.app.add_exception_handler(Rejected, self.rejected)
        self.app.add_api_route("/api/v1/health", self._health_response)
        self.app.add_api_route("/docs", self.swagger_docs, methods=["GET"], include_in_schema=False)
        self.web = web.install(self)
        self.models.is_busy_fn = lambda: self.recorder.has_active_recordings() or self.recorder.processing_active()
        self.recorder.on_activity_changed = self.models.notify_activity_changed
        self.models.persist_setup_fn = self.web.persist_setup_fields
        logger.info("service initialized instance_id=%s port=%s media_ready=%s", self.instance_id, port, recording_ready)

    def swagger_docs(self):
        v = self.web.asset_v
        html = (
            "<!doctype html><html lang='ja'><head><meta charset='utf-8'>"
            "<title>LiveRecorder API Docs</title>"
            f"<link rel='icon' type='image/svg+xml' href='/static/icons/favicon-monitoring.svg?v={v}'>"
            f"<link rel='stylesheet' href='/static/vendor/swagger-ui/swagger-ui.css?v={v}'>"
            "</head><body><div id='swagger-ui'></div>"
            f"<script src='/static/vendor/swagger-ui/swagger-ui-bundle.js?v={v}' defer></script>"
            f"<script src='/static/vendor/swagger-ui/swagger-init.js?v={v}' defer></script>"
            "</body></html>"
        )
        return HTMLResponse(html)

    def _maintenance_loop(self) -> None:
        interval = max(1, int(self.settings["maintenance"]["disk_check_interval_seconds"]))
        self._check_low_disk()
        self.run_backup(automatic=True)
        while not self._maint_stop.wait(interval):
            self._check_low_disk()
            self.run_backup(automatic=True)
            try:
                with self.retention_lock:
                    previous = self.last_retention
                    self.last_retention = run_retention_sweep(
                        self.engine, self.target.control, self.settings,
                        active_session_ids=set(self.recorder.active),
                    )
                if self.last_retention.get("state") == "held" and self.last_retention != previous:
                    self.events.notify("dashboard", "system")
                deleted = self.last_retention.get("deleted", 0)
                deferred = self.last_retention.get("deferred", 0)
                # 保留が続くだけの周期では通知せず、削除が起きたか保留件数が変わったときだけ知らせる。
                if deleted or (deferred and deferred != (previous or {}).get("deferred", 0)):
                    self.events.notify("history", "dashboard", "speech", "system")
            except Exception as exc:
                logger.warning("maintenance loop error: %s", exc)

    def run_backup(self, *, automatic: bool = False) -> dict | None:
        """DBのバックアップを1つ作る。自動では前回から24時間たったときだけ。復元待ち・停止中は取らない。"""
        if self.stopping or self.target.has_pending_restore() or self.target.maint_request_file.exists():
            if automatic:
                return None
            raise RuntimeError("復元の実行待ちまたは停止処理中のため、バックアップを作成できません")
        if not self.backup_lock.acquire(blocking=False):
            if automatic:
                return None
            raise RuntimeError("バックアップを作成中です")
        try:
            # 自動で失敗したら1時間は再試行しない（ログを毎分埋めない）
            now = time.monotonic()
            creation_wait = automatic and now < self._backup_retry_at
            if creation_wait and not (self.backup_recovery_failures and now >= self._backup_recovery_retry_at):
                return None
            try:
                directory = backup_directory(self.target, self.settings)
                db_path = self.data_dir / "live-recorder.sqlite3"
                if automatic:
                    if directory != self._backup_recovery_directory or now >= self._backup_recovery_retry_at:
                        failed = resume_backup_publications(directory, self.target.root)
                        self._backup_recovery_directory = directory
                        self._backup_recovery_retry_at = now + 3600 if failed else 0.0
                        if failed:
                            logger.warning("interrupted database backup recovery failed count=%d", failed)
                        if failed != self.backup_recovery_failures:
                            self.backup_recovery_failures = failed
                            self.events.notify("system")
                    if creation_wait:
                        return None
                    result = run_scheduled_backup(db_path, directory, self.target.root)
                    if result is None:
                        return None
                else:
                    result = create_backup(db_path, directory, owner=self.target.root)
            except BackupNameCollision as exc:
                if automatic:
                    return None
                raise RuntimeError("同じ時刻のバックアップ名は使用中です。少し待ってからやり直してください") from exc
            except (OSError, ValueError, sqlite3.Error) as exc:
                self._backup_retry_at = time.monotonic() + 3600
                logger.warning("database backup failed automatic=%s error=%s", automatic, type(exc).__name__)
                self.last_backup = {
                    "state": "failed", "at": datetime.now(UTC).isoformat(), "automatic": automatic,
                    "reason": "バックアップ先に書き込めません" if isinstance(exc, OSError) else "データベースを読み取れません",
                }
                self.events.notify("system")
                if not automatic:
                    raise RuntimeError(self.last_backup["reason"]) from exc
                return self.last_backup
            logger.info("database backup created automatic=%s removed=%d", automatic, result["removed"])
            self.last_backup = {"state": "ok", "at": result["created_at"], "automatic": automatic, "name": result["name"]}
            if result["prune_failed"]:
                self._backup_retry_at = time.monotonic() + 3600
                self.last_backup.update(state="failed", prune_failed=result["prune_failed"],
                                        reason="バックアップは作成済みですが、古い世代の整理に失敗しました")
                logger.warning("database backup pruning failed count=%d", result["prune_failed"])
            self.events.notify("system")
            if result["prune_failed"] and not automatic:
                raise RuntimeError(self.last_backup["reason"])
            return self.last_backup
        finally:
            self.backup_lock.release()

    LOW_DISK_KEY = "low_disk_space"

    def _check_low_disk(self) -> None:
        """録画先の空きが最低空き容量を下回ったら1回通知し、回復したら次の不足を通知できるようにする。"""
        if not self.recording_ready:
            return
        root = self.recorder.recording
        try:
            free = shutil.disk_usage(root).free
        except (OSError, ValueError):
            return
        minimum = math.ceil(float(self.settings["storage"]["min_free_gib"]) * 1024**3)
        if free < minimum:
            self.notices.add(
                "low_disk_space", "録画先の空き容量が不足しています",
                f"空き {free / 1024**3:.1f} GiB（最低 {self.settings['storage']['min_free_gib']} GiB）。新しい録画を始めません。",
                key=self.LOW_DISK_KEY,
            )
        else:
            self.notices.forget(self.LOW_DISK_KEY)

    async def rejected(self, request: Request, exc: Rejected):
        if request.url.path.startswith("/api/"):
            payload = error_body(exc.status, exc.message, exc.extra.get("fields"))
            if exc.extra.get("session_id"):
                payload["error"]["session_id"] = exc.extra["session_id"]
            return JSONResponse(payload, status_code=exc.status)
        return await asyncio.to_thread(self.web.error_page, exc.status, exc.message)

    def _secure(self, response, request: Request):
        static = request.url.path.startswith("/static/")
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if static else "no-store"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path == "/docs":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                "object-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
            )
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; object-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
            )
        return response

    async def security(self, request: Request, call_next):
        if len(request.url.query.encode("utf-8")) > 8192:
            return self._secure(JSONResponse(error_body(413, "クエリが大きすぎます"), status_code=413), request)
        hosts = request.headers.getlist("host")
        origins = request.headers.getlist("origin")
        allowed = self.origin_for.get(hosts[0]) if len(hosts) == 1 else None
        if allowed is None or (origins and origins != [allowed]):
            return self._secure(JSONResponse(error_body(403, "許可されていない接続元です"), status_code=403), request)
        is_preview = request.url.path.startswith("/api/v1/segments/") and request.url.path.endswith("/preview")
        if (request.url.path == "/api/v1/events" or is_preview) and request.headers.get("sec-fetch-site") == "cross-site":
            return self._secure(JSONResponse(error_body(403, "別サイトからの接続は受け付けません"), status_code=403), request)
        if request.method not in {"GET", "HEAD"}:
            if request.headers.get("sec-fetch-site") == "cross-site":
                return self._secure(JSONResponse(error_body(403, "別サイトからの操作は受け付けません"), status_code=403), request)
            if not any(request.method == method and pattern.fullmatch(request.url.path) for method, pattern in MUTATIONS):
                return self._secure(JSONResponse(error_body(405, "この操作は公開されていません"), status_code=405), request)
            if self.stopping:
                return self._secure(JSONResponse(error_body(503, "停止処理中のため操作を受け付けません"), status_code=503), request)
            try:
                self.web.authorize(request)
                length = request.headers.get("content-length", "0")
                if not length.isascii() or not length.isdecimal() or int(length) > MAX_BODY:
                    raise Rejected(413, "本文が大きすぎます")
            except Rejected as exc:
                return self._secure(JSONResponse(error_body(exc.status, exc.message), status_code=exc.status), request)
        if (self.stopping and getattr(asyncio.get_running_loop(), "workers", None)
                and request.url.path != "/api/v1/health"):
            return self._secure(JSONResponse(error_body(503, "停止処理中です"), status_code=503), request)
        return self._secure(await call_next(request), request)

    def processing_status(self) -> tuple[bool, str | None]:
        """字幕・拡張ASSまたは声の処理が実行中か、および左下バッジ向けの表示文言を返す。"""
        try:
            subtitle_active = self.recorder.processing_active()
        except Exception:
            logger.debug("processing state read failed", exc_info=True)
            subtitle_active = False
        voice_job = self.voices.active_job() if getattr(self, "voices", None) is not None else None
        if subtitle_active:
            return True, "字幕処理中"
        if voice_job:
            return True, str(voice_job.get("label") or "声の処理中")
        return False, None

    async def _health_response(self):
        if self.stopping:
            return self._health_status()
        return await asyncio.to_thread(self.health)

    def health(self):
        count = None
        receiving_count = None
        activity_label = None
        try:
            with self.engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1")
            rows = self.recorder.active_rows()
            count = sum(row["recording"] for row in rows)
            receiving_count = sum(row["receiving"] for row in rows)
            activity_label = recording_activity_label(rows)
        except Exception:
            pass
        ready = count is not None and not self.stopping
        streamlink_warning_services = None
        if ready:
            try:
                streamlink_warning_services = [
                    row["platform"] for row in health.degraded(self.engine) if row["kind"] == "recording"
                ]
            except Exception:
                logger.debug("streamlink health read failed", exc_info=True)
        if not ready:
            count = None
        processing_active, processing_label = self.processing_status()
        recording_ok = self.recorder.availability()[0]
        maint_req = read_maintenance_request(self.target)
        maint_kind = maint_req.get("kind") if isinstance(maint_req, dict) else None
        if self.stopping:
            return self._health_status()
        return self._health_status(ready, count, receiving_count, activity_label, streamlink_warning_services,
                                   processing_active, processing_label, recording_ok, maint_kind)

    def _health_status(self, ready=False, count=None, receiving_count=None, activity_label=None,
                       streamlink_warning_services=None, processing_active=None, processing_label=None,
                       recording_ok=False, maint_kind=None):
        hb_age = max(0.0, time.monotonic() - self.last_heartbeat)
        rt = self.settings["runtime"]
        if hb_age >= float(rt["heartbeat_unhealthy_seconds"]):
            hb_state = "unhealthy"
        elif hb_age >= float(rt["heartbeat_stale_seconds"]):
            hb_state = "stale"
        else:
            hb_state = "ok"
        return JSONResponse({
            "instance_id": self.instance_id, "project_root": str(self.target.root),
            "checked_at": datetime.now(UTC).isoformat(), "alive": True, "ready": ready,
            "stopping": self.stopping, "recording_active": None if count is None else count > 0,
            "recording_count": count,
            "receiving_count": receiving_count if ready else None,
            "recording_activity_label": activity_label if ready else None,
            "streamlink_warning_services": streamlink_warning_services,
            "refresh_slow_ms": self.settings["web"]["refresh_slow_ms"],
            "processing_active": processing_active,
            "processing_label": processing_label,
            "maintenance_pending": maint_kind is not None,
            "maintenance_kind": maint_kind,
            "heartbeat_state": hb_state,
            "notices": self.notices.snapshot(),
            "features": {"media_root_ready": self.recording_ready, "recording": "ready" if recording_ok else "held"},
        }, status_code=200 if ready else 503)

    def _session_budget(self) -> bool:
        if self._session_stop.is_set():
            return True
        try:
            if self.target.stop_intent_file.is_file():
                body = read_json(self.target.stop_intent_file)
                return body.get("intent") == "session_stop" and body.get("instance_id") == self.instance_id
        except (OSError, ValueError):
            return False
        return False

    def _stop_file_requested(self) -> bool:
        """自分宛ての停止要求ファイルがあるか。空・書きかけ・不正JSONは「まだ無い」として次周期で読み直す。"""
        try:
            if not self.target.stop_file.exists():
                return False
            request = read_json(self.target.stop_file)
        except (OSError, ValueError):
            return False
        return isinstance(request, dict) and request.get("instance_id") == self.instance_id

    async def serve(self, sock):
        self._session_handler = install_session_stop_handler(self._session_stop)
        self.events.loop = asyncio.get_running_loop()
        config = uvicorn.Config(
            self.app, lifespan="off", access_log=False, log_config=None,
            timeout_graceful_shutdown=self.settings["runtime"]["shutdown_timeout_seconds"],
        )
        deadline = None
        workers = []
        fallback = False
        drain = None
        web_workers = getattr(self.events.loop, "workers", None)

        def collect_workers():
            try:
                self._stop_workers(deadline=deadline)
            except BaseException as exc:
                # スレッドの終了だけでは回収の完了を確認できない。
                self._shutdown_incomplete = True
                logger.error("worker cleanup interrupted instance_id=%s error=%s", self.instance_id, type(exc).__name__)

        def begin_stop(session):
            nonlocal deadline, fallback
            limit = self._stop_deadline(SESSION_STOP_BUDGET_SECONDS if session else None)
            if deadline is not None and limit < deadline:
                deadline = self._worker_deadline = limit
                self.recorder.begin_shutdown(deadline)
                if drain is not None and not drain.expired():
                    drain.reschedule(self.events.loop.time() + max(0, deadline - time.monotonic()))
            if deadline is None:
                deadline = self._worker_deadline = limit
                self.stopping = True
                # 実行中の同期Web要求も、停止担当の起動を待たずに新規ジョブの受付を閉じる。
                self.voices._stop.set()
                self.models._shutdown.set()
                self.subtitles._stop.set()
                self.recorder.begin_shutdown(deadline)
                self.monitor.stop_event.set()
                self._maint_stop.set()
                self.recorder.ticker_stop.set()
                if web_workers:
                    web_workers.shutdown(wait=False, cancel_futures=True)
                # HTTP同期処理の空きを待たず、停止専用のスレッドで回収を開始する。
                if coordinator := self._start_stop_thread("service-stop", collect_workers):
                    workers.append(coordinator)
                else:
                    # 起動失敗は未完了のまま。イベントループでは個別の停止を開始し、join はしない。
                    fallback = True
                    self._stop_workers(deadline=deadline, poll_in_loop=workers)
            # Uvicornもワーカーと同じ期限で終了する。接続の終了通知後に100ms待つ。
            config.timeout_graceful_shutdown = max(0, deadline - time.monotonic() - 0.1)

        def workers_pending():
            if any(thread.is_alive() for thread in workers):
                return True
            if not fallback:
                return False
            if self.reconciler._running or self.migrator._running:
                return True
            # 停止担当も起動できない場合、受付済みでまだ登録中の処理を見落とさない。
            # 受付は閉じているので、登録の排他が空いた後に実スレッドを確認できる。
            if self.voices._state_lock.locked() or not self.models.lock.acquire(blocking=False):
                return True
            try:
                return bool(self._pending_background_workers())
            finally:
                self.models.lock.release()

        async def wait_workers():
            while workers_pending() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)

        class ServiceServer(uvicorn.Server):
            async def shutdown(web, sockets=None):
                nonlocal drain
                # シグナル・Uvicorn内部の終了でも、HTTP処理の排出より先に送信を閉じる。
                begin_stop(self._session_budget())
                # 接続終了の通知・待受の解放も含める。lifespan は off。
                remaining = max(0, deadline - time.monotonic())
                try:
                    async with asyncio.timeout(remaining) as drain:
                        await super().shutdown(sockets=sockets)
                except TimeoutError:
                    logger.error("HTTP shutdown budget exhausted instance_id=%s", self.instance_id)
                    for task in list(web.server_state.tasks):
                        task.cancel()
                finally:
                    drain = None

        server = ServiceServer(config)
        self.recorder.start_ticker()
        try:
            self.models.cleanup_residue()
        except Exception:
            logger.warning("model residue cleanup failed", exc_info=True)
        try:
            self.models.trigger_eager_on_startup()
        except Exception:
            logger.warning("eager setup trigger failed", exc_info=True)
        self.subtitles.start()
        try:
            self.external.orphan_report()  # 管理コピーの置き場に残ったファイルを報告だけする（削除はしない）
        except OSError:
            logger.warning("external orphan scan failed", exc_info=True)
        self.monitor.start()
        self._maint_thread = threading.Thread(target=self._maintenance_loop, name="maintenance", daemon=True)
        self._maint_thread.start()

        async def watch_stop():
            hb_interval = max(0.5, float(self.settings["runtime"]["heartbeat_interval_seconds"]))
            next_hb = time.monotonic()
            while True:
                now_m = time.monotonic()
                if now_m >= next_hb:
                    self.last_heartbeat = now_m
                    next_hb = now_m + hb_interval
                session = self._session_budget()
                lost = server.started and not server.should_exit and sock.fileno() == -1
                if session or lost or server.should_exit or self._stop_file_requested():
                    begin_stop(session)
                    if lost:
                        logger.error("listening socket unexpectedly closed; initiating shutdown instance_id=%s", self.instance_id)
                    logger.info(
                        "graceful stop requested instance_id=%s session=%s", self.instance_id, session,
                    )
                    if session:
                        await wait_workers()
                        server.force_exit = True
                    server.should_exit = True
                    # 通常停止中に届くログオフでも残り期限を短縮する。
                    while not session:
                        await asyncio.sleep(0.05)
                        session = self._session_budget()
                        if session:
                            begin_stop(True)
                    return
                await asyncio.sleep(0.1)

        async with asyncio.TaskGroup() as tasks:
            watcher = tasks.create_task(watch_stop())
            try:
                await server.serve(sockets=[sock])
            finally:
                begin_stop(self._session_budget())
                await wait_workers()
                if workers_pending():
                    self._shutdown_incomplete = True
                    logger.error("shutdown budget exhausted: worker cleanup still running instance_id=%s", self.instance_id)
                if web_workers:
                    while web_workers.remaining() and time.monotonic() < deadline:
                        await asyncio.sleep(0.01)
                    if pending := web_workers.remaining():
                        self._shutdown_incomplete = True
                        logger.error("shutdown budget exhausted instance_id=%s unreclaimed_web=%d", self.instance_id, pending)
                watcher.cancel()

    def _stop_deadline(self, budget: float | None) -> float:
        runtime = self.settings["runtime"]
        allowance = min(
            float(runtime["shutdown_timeout_seconds"]),
            float(runtime["force_stop_boundary_seconds"]),
        )
        if budget is not None:
            allowance = min(allowance, budget)
        return time.monotonic() + allowance

    def _start_stop_thread(self, name, target, *args) -> threading.Thread | None:
        try:
            thread = threading.Thread(target=target, args=args, name=name, daemon=True)
            thread.start()
            return thread
        except Exception as exc:
            self._shutdown_incomplete = True
            logger.error("stop thread start failed instance_id=%s thread=%s error=%s",
                         self.instance_id, name, type(exc).__name__)
            return None

    def _signal_failed_stops(self, failed, poll_in_loop):
        # 新規スレッドを続けて作れないときも、DB・処理中の排他・join を待たずに通知する。
        # 監視と録画の停止通知は済んでいる。ここで見える回収先だけで完了とは判定しない。
        if "subtitles" in failed:
            self.subtitles.request_stop()
        if "models" in failed:
            self.models._queue_wake.set()
            for cancel in self.models._cancel_events.copy().values():
                cancel.set()
        if "reconcile" in failed:
            self.reconciler._cancel.set()
        if "migration" in failed:
            self.migrator._cancel.set()
        if poll_in_loop is None:
            return
        # 回収担当も起動できなかった場合に限り、停止処理を代行できない分を直接待つ。
        if "monitor" in failed:
            poll_in_loop.extend(self.monitor._threads)
        if "recorder" in failed:
            recording = {item.thread for item in self.recorder.active.copy().values() if item.thread}
            poll_in_loop.extend(recording.union(self.recorder._finishing.copy()))
        if "subtitles" in failed and (subtitle := self.subtitles._thread):
            poll_in_loop.append(subtitle)

    def _pending_background_workers(self) -> list[str]:
        pending = []
        if (voice := self.voices._thread) and voice.is_alive():
            pending.append("voices")
        if (queue_thread := self.models._queue_thread) and queue_thread.is_alive():
            pending.append("model-queue")
        if any(t.is_alive() for t in self.models._threads.copy().values()):
            pending.append("model-download")
        return pending

    def _stop_workers(self, budget: float | None = None, *, deadline: float | None = None,
                      poll_in_loop: list[threading.Thread] | None = None) -> None:
        if deadline is None:
            deadline = self._stop_deadline(budget)
        with self._stop_lock:
            if self._workers_stopped:
                return
            self._workers_stopped = True
        self.recorder.begin_shutdown(deadline)
        self.monitor.stop_event.set()
        self._maint_stop.set()
        self.recorder.ticker_stop.set()
        errors: list[BaseException] = []

        def _join(label: str, fn) -> None:
            try:
                fn()
            except BaseException as exc:
                errors.append(exc)
                logger.error("%s stop failed: %s", label, redact(str(exc)))

        unreclaimed = {"monitor": 0, "recorder": 0, "subtitles": 0}

        def _monitor_stop() -> None:
            unreclaimed["monitor"] = int(self.monitor.stop() or 0)

        def _recorder_stop() -> None:
            remaining = min(deadline, self._worker_deadline) - time.monotonic()
            unreclaimed["recorder"] = int(self.recorder.shutdown(max(0, remaining)) or 0)

        def _login_stop() -> None:
            if not self.web.instagram_login.shutdown(min(deadline, self._worker_deadline)):
                raise TimeoutError("Instagramログインを停止できません")

        def _subtitles_stop() -> None:
            remaining = min(deadline, self._worker_deadline) - time.monotonic()
            unreclaimed["subtitles"] = int(self.subtitles.stop(max(0, remaining)) or 0)

        def stop_storage(worker):
            worker.cancel()
            while worker._running and time.monotonic() < min(deadline, self._worker_deadline):
                time.sleep(0.02)
            if worker._running:
                raise TimeoutError("保守処理を回収できません")

        actions = {
            "monitor": _monitor_stop, "recorder": _recorder_stop, "subtitles": _subtitles_stop,
            "voices": self.voices.stop, "models": self.models.shutdown,
            "reconcile": lambda: stop_storage(self.reconciler), "migration": lambda: stop_storage(self.migrator),
        }
        if self.web.instagram_login:
            actions["instagram-login"] = _login_stop
        threads = poll_in_loop if poll_in_loop is not None else []
        failed = {}
        for name, action in actions.items():
            if thread := self._start_stop_thread(f"stop-{name}", _join, name, action):
                threads.append(thread)
            else:
                failed[name] = action
        if failed:
            self._signal_failed_stops(failed, poll_in_loop)
        threads.extend(t for t in (self._maint_thread, self.recorder.ticker_thread) if t)
        # FLV照合は録画猶予やInstagram試験排他から独立して、共通の回収期限まで待つ。
        _join("flv", lambda: threads.extend(self.recorder.cancel_flv_probes()))
        if poll_in_loop is not None:
            return
        # 他の停止・取消を開始してから、起動できなかった処理を回収担当自身が引き受ける。
        for name, action in failed.items():
            if time.monotonic() < min(deadline, self._worker_deadline):
                _join(name, action)
        for thread in threads:
            while thread.is_alive() and (left := min(deadline, self._worker_deadline) - time.monotonic()) > 0:
                thread.join(min(0.05, left))
        pending = [thread.name for thread in threads if thread.is_alive()]
        pending.extend(self._pending_background_workers())
        if pending or errors or any(unreclaimed.values()):
            self._shutdown_incomplete = True
            logger.error(
                "shutdown budget exhausted or a worker stop failed instance_id=%s unreclaimed_recorder=%d "
                "unreclaimed_subtitles=%d unreclaimed_monitor=%d stop_errors=%d pending=%s",
                self.instance_id, unreclaimed["recorder"], unreclaimed["subtitles"], unreclaimed["monitor"], len(errors),
                ",".join(pending),
            )


def start(target: Target, *, auto_restart: bool = False, instagram_auth=None):
    viewer = None
    if instagram_auth is not None:
        from .instagram_connection import InstagramViewer
        from .instagram_trial import AuthGrant

        if auto_restart or type(instagram_auth) is not AuthGrant:
            raise ValueError("実認証は専用環境の明示起動に限ります")
        instagram_auth.check(target)
        viewer = InstagramViewer(hosts={instagram_auth.account: None}, expires=instagram_auth.expires, grant=instagram_auth)
    target.initialize()
    target.check_owner(allow_pending_restore=False)
    with exclusive(target.run_lock, create=True):
        if target.has_pending_restore() or target.recovery_marker.exists():
            raise ValueError("未完了の復旧または復元記録があるため起動できません")
        req = read_maintenance_request(target)
        if auto_restart and req is not None:
            raise ValueError("保守要求が保留中のため自動再起動を抑止しました")
        if req and req.get("kind") == "restart":
            # 再起動要求はこの明示起動で受領する。残すと安全停止後の実行情報の整理が保守中として保留され、起動できない
            target.maint_request_file.unlink(missing_ok=True)
        released = _release_dead_runtime_locked(target)
        if released["reason"] == "stop_intent_only":
            if auto_restart:
                raise ValueError("正常停止後のため自動再起動を抑止しました")
        elif released["state"] == "held":
            reason = released["reason"]
            if auto_restart and reason == "stop_intent":
                raise ValueError("正常停止後のため自動再起動を抑止しました")
            if auto_restart and reason == "stop_request":
                raise ValueError("停止要求が残っているため自動再起動を抑止しました")
            if auto_restart and reason == "ownership":
                raise ValueError("残存実行情報の所有が一致しないため自動再起動できません")
            raise ValueError("前回の停止が確認できません。限定復旧で確認してください")
        raw, settings = target.load()
        data, state, recording = target.directories(settings)
        with bound_socket(settings["server"]["web_port"]) as sock:
            for directory in (data, state):
                expected = {"project_root": str(target.root), "path": str(directory)}
                marker = directory / ".live-recorder-owner.json"
                if directory.exists():
                    if read_json(marker) != expected:
                        raise ValueError("データまたは状態ディレクトリの所有を確認できません")
                else:
                    directory.mkdir(parents=True)
                    write_new(marker, json_bytes(expected))
            engine = open_database(data / "live-recorder.sqlite3", settings["database"]["busy_timeout_ms"])
            service = None
            try:
                save_last_good(target, raw)
                target.stop_intent_file.unlink(missing_ok=True)
                service = Service(
                    target, settings, engine, target.media_ready(settings, recording), recording,
                    data_dir=data, state_dir=state, instagram=viewer,
                )
                pid = os.getpid()
                write_new(target.endpoint, json_bytes({
                    "project_root": str(target.root), "instance_id": service.instance_id,
                    "pid": pid, "pid_created_at": process_creation_time(pid),
                    "code_revision": service.code_revision, "started_at": service.started_at_utc,
                    "settings": settings,
                }))
                try:
                    # Windows の ProactorEventLoop は AcceptEx の一時 OSError で listen ソケットを
                    # sock.close() してしまいプロセスだけ残る既知挙動があるため SelectorEventLoop を使う。
                    asyncio.run(service.serve(sock), loop_factory=ServiceSelectorLoop)
                    if service._shutdown_incomplete:
                        raise RuntimeError("Webまたはワーカーの停止が未完了です。停止状態を確認してください")
                except BaseException:
                    logger.exception("backend serve exited with error instance_id=%s", service.instance_id)
                    raise
            finally:
                engine.dispose()
                if service is not None and not service._shutdown_incomplete:
                    try:
                        if target.stop_file.exists() and read_json(target.stop_file) == {"instance_id": service.instance_id}:
                            target.stop_file.unlink()
                        # A remaining stop request needs the endpoint for generation-checked recovery.
                        if (not target.stop_file.exists() and target.endpoint.exists()
                                and read_json(target.endpoint).get("instance_id") == service.instance_id):
                            target.endpoint.unlink()
                    except (OSError, ValueError) as exc:
                        logger.warning("runtime cleanup held instance_id=%s error=%s",
                                       service.instance_id, type(exc).__name__)
