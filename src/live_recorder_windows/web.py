"""採用UI（C2 Telemetry Console）のページ・部分更新・操作API。業務処理は共通サービスを呼ぶ。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import sqlalchemy as sa
import tomlkit
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import __version__
from . import maintenance as maint_svc
from . import settings_meta as meta
from . import streamers as streamer_svc
from .configuration import CHOICES, apply_optional_defaults, configured_path, read_toml, validate
from .database import broadcasts, comments, sessions
from .logs import LEVELS as LOG_LEVELS
from .logs import read_logs
from .recorder import MODE_LABEL, SERVICE_LABEL, Rejected
from .secrets_env import ALL_LABELS, LABELS, SPEECH_LABELS
from .streamers import StreamerError

logger = logging.getLogger("live_recorder_windows")

ROOT = Path(__file__).with_name("webui")
GIB = 1024**3
MAX_BODY = 1024 * 1024
SESSION_ID = re.compile(r"[0-9a-f]{32}")
SEGMENT_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
NAV = [
    ("運用・データ", [("/", "dash", "ダッシュボード"), ("/streamers", "users", "配信者一覧"), ("/recordings", "film", "録画履歴"),
                  ("/comments", "chat", "コメント"), ("/speech", "mic", "音声字幕")]),
    ("管理", [("/system", "pulse", "システム状態"), ("/logs", "list", "ログ"), ("/settings", "gear", "設定")]),
]
REC_LABEL = {"valid": "確定済み", "held": "保留", "active": "録画中"}
SRT_LABEL = {"valid": "生成済み", "none": "対象なし", "held": "保留", "pending": "待機中", None: "—"}
SPEECH_LABEL = {"pending": "待機中", "running": "処理中", "completed": "完了", "empty": "発話なし", "failed": "失敗", "blocked": "保留", None: "—"}
ASS_LABEL = {"pending": "待機中", "running": "処理中", "completed": "完了", "partial": "部分結果", "empty": "対象なし", "failed": "失敗", "blocked": "保留", None: "—"}
COMMENT_LABEL = {"complete": "収集完了", "partial": "一部のみ", "failed": "収集失敗", "active": "収集中", "restricted": "アクセス制限",
                 "changed_broadcast": "配信変更"}
MONITOR_LABEL = {"LIVE": "配信中", "OFFLINE": "オフライン", "UNKNOWN": "状態不明", "ERROR": "エラー", "DISABLED": "監視OFF"}


def asset_version() -> str:
    digest = hashlib.sha256()
    for path in sorted((ROOT / "static").rglob("*")):
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


class Web:
    def __init__(self, service):
        self.service = service
        self.asset_v = asset_version()
        self.env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
        self.env.filters.update(
            dt=self.dt, size=self.size, hms=self.hms,
            svc=lambda v: SERVICE_LABEL.get(v, v), mode=lambda v: MODE_LABEL.get(v, v),
            rec=lambda v: REC_LABEL.get(v, v), srt=lambda v: SRT_LABEL.get(v, v),
            sp=lambda v: SPEECH_LABEL.get(v, v), ass=lambda v: ASS_LABEL.get(v, v),
            cmt=lambda v: COMMENT_LABEL.get(v, v), mon=lambda v: MONITOR_LABEL.get(v, v),
            fname=lambda v: Path(v).name if v else "—",
            num=lambda v: "—" if v is None else f"{v:,}", iso=lambda v: v.isoformat(),
            show=lambda v: ("有効" if v else "無効") if isinstance(v, bool) else v,
        )
        self.env.globals["qs"] = lambda params, **extra: urlencode({k: v for k, v in {**params, **extra}.items() if v is not None and v != ""})
        app = service.app
        app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
        for path, handler in {
            "/": self.dashboard, "/streamers": self.streamers_page, "/recordings": self.recordings,
            "/comments": self.comments_page, "/speech": self.speech_page, "/speech/cues": self.speech_cues_page,
            "/system": self.system, "/logs": self.logs_page, "/settings": self.settings_page,
            "/recordings/{session_id}": self.recording_detail,
            "/partials/dashboard/{region}": self.partial, "/partials/recordings": self.partial_recordings,
            "/partials/recordings/{session_id}": self.partial_recording_detail,
            "/partials/streamers": self.partial_streamers, "/partials/speech": self.partial_speech,
            "/partials/speech/cues": self.partial_speech_cues,
            "/partials/comments": self.partial_comments,
            "/partials/system": self.partial_system,
            "/partials/logs": self.partial_logs,
            "/api/v1/events": self.events_stream,
            "/api/v1/dashboard": self.api_dashboard, "/api/v1/system": self.api_system,
            "/api/v1/sessions": self.api_sessions, "/api/v1/sessions/{session_id}": self.api_session,
            "/api/v1/streamers": self.api_streamers_list, "/api/v1/speech": self.api_speech_list,
            "/api/v1/models": self.api_models_list, "/api/v1/settings": self.api_settings,
            "/api/v1/storage/reconcile/latest": self.api_reconcile_latest,
            "/api/v1/diagnose": self.api_diagnose,
        }.items():
            app.add_api_route(path, handler, methods=["GET"], response_class=HTMLResponse if not path.startswith("/api") else JSONResponse)
        app.add_api_route("/api/v1/sessions/instant", self.api_instant, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/sessions/{session_id}/stop", self.api_stop, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/sessions/{session_id}", self.api_session_delete, methods=["DELETE"])
        app.add_api_route("/api/v1/storage/reconcile", self.api_reconcile_start, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/storage/reconcile/cancel", self.api_reconcile_cancel, methods=["POST"])
        app.add_api_route("/api/v1/maintenance/backup", self.api_maintenance_backup, methods=["POST"])
        app.add_api_route("/api/v1/maintenance/restore/inspect", self.api_restore_inspect, methods=["POST"])
        app.add_api_route("/api/v1/maintenance/restore/stage", self.api_restore_stage, methods=["POST"])
        app.add_api_route("/api/v1/maintenance/restart/stage", self.api_restart_stage, methods=["POST"])
        app.add_api_route("/api/v1/settings/protection", self.api_protection_confirm, methods=["PUT"])
        app.add_api_route("/api/v1/streamers", self.api_streamer_create, methods=["POST"], status_code=201)
        app.add_api_route("/api/v1/streamers/{streamer_id}", self.api_streamer_update, methods=["PATCH"])
        app.add_api_route("/api/v1/streamers/{streamer_id}", self.api_streamer_delete, methods=["DELETE"])
        app.add_api_route("/api/v1/streamers/order", self.api_streamers_order, methods=["PUT"])
        app.add_api_route("/api/v1/streamers/order-mode", self.api_streamers_order_mode, methods=["PUT"])
        app.add_api_route("/api/v1/streamers/{streamer_id}/check", self.api_streamer_check, methods=["POST"])
        app.add_api_route("/api/v1/segments/{segment_id}/comment-srt", self.api_regen_comment_srt, methods=["POST"])
        app.add_api_route("/api/v1/segments/{segment_id}/speech", self.api_regen_speech, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/segments/{segment_id}/ass", self.api_regen_ass, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/speech/retry-failed", self.api_retry_failed_speech, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/models/{model_name}/download", self.api_model_download, methods=["POST"], status_code=202)
        app.add_api_route("/api/v1/settings", self.api_save_settings, methods=["PUT"])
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

    def render(self, name: str, status: int = 200, **context):
        body = self.env.get_template(name).render(**context)
        return HTMLResponse(body, status_code=status)

    def frame(self, active: str, title: str, **extra):
        s = self.settings
        group = next(g for g, items in NAV for _, key, _ in items if key == active)
        return dict(
            nav=NAV, active=active, title=title, group=group, font=s["web"]["display_font"], csrf=self.service.csrf, v=self.asset_v,
            fast=s["web"]["refresh_fast_ms"], normal=s["web"]["refresh_normal_ms"], slow=s["web"]["refresh_slow_ms"],
            reconnect=s["web"]["sse"]["reconnect_interval_ms"], timeout=s["web"]["sse"]["heartbeat_timeout_seconds"],
            rec_count=len(self.recorder.active), observed=self.dt(datetime.now(UTC), "%H:%M:%S"), port=s["server"]["web_port"],
            app_version=__version__,
            **extra,
        )

    # ------------------------------------------------------------ 読取モデル
    def capacity(self):
        totals = self.recorder.totals()
        limit = self.settings["storage"]["max_recording_gib"]
        managed = totals["managed_bytes"]
        percent = None if not limit else min(100, round(managed / (limit * GIB) * 100))
        return {"managed": managed, "limit": limit, "percent": percent, "free": totals["free_bytes"],
                "min_free": self.settings["storage"]["min_free_gib"], "totals": totals}

    def dashboard_model(self):
        rows = self.recorder.active_rows()
        now = datetime.now(UTC)
        for row in rows:
            row["elapsed"] = (now - row["started"]).total_seconds()
        sizes = [row["size_bytes"] for row in rows if row["size_bytes"] is not None]
        recording = [row for row in rows if row["registered"] and not row["stopping"]]
        kpi = {"recording": len(recording), "elapsed": sum(row["elapsed"] for row in recording),
               "size": sum(sizes) if sizes else None, "comments": sum(row["comments"] for row in rows)}
        history, _ = self.recorder.history(1, 5, None, None)
        available, reason = self.recorder.availability()
        return {"rows": rows, "kpi": kpi, "history": history, "capacity": self.capacity(),
                "available": available, "reason": reason, "failures": list(self.recorder.failures)[:3],
                "system": self.system_model()}

    def system_model(self):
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
            "monitor": service.monitor.diagnostics(),
            "models": service.models.list_models(),
            "speech_device": self.settings["subtitles"]["speech"]["speech_device"],
            "speech_model": self.settings["subtitles"]["speech"]["speech_model"],
        }

    def _page_params(self, request: Request):
        params = request.query_params
        size_limit = self.settings["web"]["max_page_size"]
        try:
            page = int(params.get("page", "1"))
            size = int(params.get("page_size", str(self.settings["web"]["default_page_size"])))
        except ValueError:
            raise Rejected(422, "ページ指定が不正です") from None
        if page < 1 or not 1 <= size <= size_limit or page > 10**6:
            raise Rejected(422, "ページ指定が範囲外です")
        return page, size

    def _date_param(self, value: str | None) -> str:
        if not value:
            return ""
        if not DATE_RE.fullmatch(value):
            raise Rejected(422, "日付は YYYY-MM-DD 形式で指定してください")
        try:
            date.fromisoformat(value)
        except ValueError:
            raise Rejected(422, "存在しない日付です") from None
        return value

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
            next_day = d_to + timedelta(days=1)
            end_utc = datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz).astimezone(UTC).isoformat()
        return start_utc, end_utc

    # ------------------------------------------------------------ ページ
    async def dashboard(self, request: Request):
        return self.render("dashboard.html", **self.frame("dash", "ダッシュボード"), **self.dashboard_model())

    async def partial(self, region: str, request: Request):
        if region not in {"kpi", "sessions", "side", "history"}:
            return self.error_page(404, "領域が見つかりません")
        return self.render(f"_dash_{region}.html", **self.dashboard_model())

    # ------------------------------------------------------------ 配信者一覧
    def streamers_model(self, request: Request):
        params = request.query_params
        platform = params.get("platform") or ""
        monitoring = params.get("monitoring") or ""
        query = (params.get("q") or "").strip()[:100]
        if platform not in ("", "tiktok", "twitcasting") or monitoring not in ("", "on", "off"):
            raise Rejected(422, "絞り込み条件が不正です")
        order_mode = self.settings["web"]["streamer_order_mode"]
        rows, revision = streamer_svc.list_streamers(
            self.service.engine, order_mode=order_mode, platform=platform or None,
            monitoring=monitoring or None, query=query or None,
        )
        active_map = {(r["platform"], r["account"]): r for r in self.recorder.active_rows()}
        for row in rows:
            act = active_map.get((row["platform"], row["normalized_id"]))
            row["recording_active"] = bool(act)
            row["recording_stopping"] = bool(act and act["stopping"])
            row["active_session_id"] = act["id"] if act else None
        filtered = bool(platform or monitoring or query)
        return {
            "rows": rows, "order_revision": revision, "order_mode": order_mode,
            "platform": platform, "monitoring": monitoring, "q": query,
            "can_reorder": (order_mode == "custom" and not filtered and len(rows) > 1),
            "filtered": filtered,
        }

    async def streamers_page(self, request: Request):
        return self.render("streamers.html", **self.frame("users", "配信者一覧"), **self.streamers_model(request))

    async def partial_streamers(self, request: Request):
        return self.render("_streamers_table.html", **self.streamers_model(request))

    # ------------------------------------------------------------ 録画履歴
    def list_query(self, request: Request):
        page, size = self._page_params(request)
        params = request.query_params
        platform, mode = params.get("platform") or None, params.get("mode") or None
        if platform not in (None, *SERVICE_LABEL) or mode not in (None, *MODE_LABEL):
            raise Rejected(422, "絞り込み条件が不正です")
        return page, size, platform, mode

    async def recordings(self, request: Request):
        page, size, platform, mode = self.list_query(request)
        params = request.query_params
        account = (params.get("account") or "").strip()[:100]
        state = params.get("state") or ""
        if state not in ("", "valid", "held"):
            raise Rejected(422, "状態の絞り込みが不正です")
        date_from = self._date_param(params.get("date_from"))
        date_to = self._date_param(params.get("date_to"))
        from_utc, to_utc = self._date_range_utc(date_from, date_to)
        rows, total = self.recorder.history(
            page, size, platform, mode, account=account or None, state=state or None,
            date_from=date_from or None, date_to=date_to or None,
            date_from_utc=from_utc, date_to_utc=to_utc,
        )
        return self.render(
            "recordings.html", **self.frame("film", "録画履歴"),
            rows=rows, total=total, page=page, size=size, platform=platform or "", mode=mode or "",
            account=account, state=state, date_from=date_from, date_to=date_to,
            pages=max(1, math.ceil(total / size)), running=self.recorder.active_rows(),
        )

    async def partial_recordings(self, request: Request):
        page, size, platform, mode = self.list_query(request)
        params = request.query_params
        account = (params.get("account") or "").strip()[:100]
        state = params.get("state") or ""
        date_from = self._date_param(params.get("date_from"))
        date_to = self._date_param(params.get("date_to"))
        from_utc, to_utc = self._date_range_utc(date_from, date_to)
        rows, total = self.recorder.history(
            page, size, platform, mode, account=account or None, state=state or None,
            date_from=date_from or None, date_to=date_to or None,
            date_from_utc=from_utc, date_to_utc=to_utc,
        )
        return self.render(
            "_rec_table.html", rows=rows, total=total, page=page, size=size,
            platform=platform or "", mode=mode or "", account=account, state=state,
            date_from=date_from, date_to=date_to, pages=max(1, math.ceil(total / size)),
        )

    async def recording_detail(self, session_id: str, request: Request):
        detail = self.recorder.detail(session_id) if SESSION_ID.fullmatch(session_id) else None
        if detail is None:
            return self.error_page(404, "対象のセッションが見つかりません")
        return self.render("recording_detail.html", **self.frame("film", "録画セッション"), s=detail)

    async def partial_recording_detail(self, session_id: str, request: Request):
        detail = self.recorder.detail(session_id) if SESSION_ID.fullmatch(session_id) else None
        if detail is None:
            raise Rejected(404, "対象のセッションが見つかりません")
        return self.render("_recording_detail_body.html", s=detail)

    # ------------------------------------------------------------ コメント
    def _comments_model(self, request: Request) -> dict | None:
        page, size = self._page_params(request)
        params = request.query_params
        session_id = params.get("session_id") or ""
        mode = params.get("mode") or ("session" if session_id else "index")
        if mode not in {"index", "session", "all"}:
            raise Rejected(422, "表示モードが不正です")
        q = (params.get("q") or "").strip()[:200]
        author_q = (params.get("author") or "").strip()[:100]
        platform = params.get("platform") or ""
        if platform not in ("", *SERVICE_LABEL):
            raise Rejected(422, "サービス指定が不正です")
        account = (params.get("account") or "").strip()[:100]
        date_from = self._date_param(params.get("date_from"))
        date_to = self._date_param(params.get("date_to"))
        order = params.get("order") or ("asc" if mode == "session" else "desc")
        if order not in {"asc", "desc"}:
            raise Rejected(422, "並び順が不正です")
        engine = self.service.engine

        def _esc(val: str) -> str:
            return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        with engine.connect() as connection:
            if mode == "session":
                if not SESSION_ID.fullmatch(session_id):
                    return None
                info = connection.execute(sa.select(
                    broadcasts.c.platform, broadcasts.c.account, sessions.c.started_at, sessions.c.comment_state,
                ).select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)).where(sessions.c.id == session_id)).first()
                if info is None:
                    return None
                base = sa.select(comments).where(comments.c.session_id == session_id)
                cnt = sa.select(sa.func.count()).select_from(comments).where(comments.c.session_id == session_id)
                if q:
                    cond = comments.c.body.like(f"%{_esc(q)}%", escape="\\")
                    base, cnt = base.where(cond), cnt.where(cond)
                if author_q:
                    pat = f"%{_esc(author_q)}%"
                    cond = sa.or_(
                        comments.c.author.like(pat, escape="\\"),
                        comments.c.author_id.like(pat, escape="\\"),
                        comments.c.author_name.like(pat, escape="\\"),
                    )
                    base, cnt = base.where(cond), cnt.where(cond)
                total = connection.scalar(cnt) or 0
                order_col = comments.c.id.asc() if order == "asc" else comments.c.id.desc()
                rows = connection.execute(base.order_by(order_col).limit(size).offset((page - 1) * size)).all()
                return {
                    "mode": "session", "rows": rows, "total": total, "info": info, "session_id": session_id,
                    "q": q, "author": author_q, "platform": "", "account": "", "date_from": "", "date_to": "",
                    "order": order, "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
                }

            if mode == "all":
                base = sa.select(
                    comments.c.id, comments.c.session_id, comments.c.posted_at, comments.c.received_at,
                    comments.c.author, comments.c.author_id, comments.c.author_name, comments.c.is_anonymous,
                    comments.c.anonymous_number, comments.c.body, broadcasts.c.platform, broadcasts.c.account,
                ).select_from(
                    comments.join(sessions, comments.c.session_id == sessions.c.id)
                    .join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)
                )
                cnt = sa.select(sa.func.count()).select_from(
                    comments.join(sessions, comments.c.session_id == sessions.c.id)
                    .join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)
                )
                conds = []
                if q:
                    conds.append(comments.c.body.like(f"%{_esc(q)}%", escape="\\"))
                if author_q:
                    pat = f"%{_esc(author_q)}%"
                    conds.append(sa.or_(
                        comments.c.author.like(pat, escape="\\"),
                        comments.c.author_id.like(pat, escape="\\"),
                        comments.c.author_name.like(pat, escape="\\"),
                    ))
                if platform:
                    conds.append(broadcasts.c.platform == platform)
                if account:
                    conds.append(broadcasts.c.account.like(f"%{_esc(account)}%", escape="\\"))
                if session_id and SESSION_ID.fullmatch(session_id):
                    conds.append(comments.c.session_id == session_id)
                from_utc, to_utc = self._date_range_utc(date_from, date_to)
                if from_utc:
                    conds.append(sa.func.coalesce(comments.c.posted_at, comments.c.received_at) >= from_utc)
                if to_utc:
                    conds.append(sa.func.coalesce(comments.c.posted_at, comments.c.received_at) < to_utc)
                for cond in conds:
                    base, cnt = base.where(cond), cnt.where(cond)
                total = connection.scalar(cnt) or 0
                ts_expr = sa.func.coalesce(comments.c.posted_at, comments.c.received_at)
                ord_cols = (ts_expr.asc(), comments.c.id.asc()) if order == "asc" else (ts_expr.desc(), comments.c.id.desc())
                rows = connection.execute(base.order_by(*ord_cols).limit(size).offset((page - 1) * size)).all()
                return {
                    "mode": "all", "rows": rows, "total": total, "info": None, "session_id": session_id,
                    "q": q, "author": author_q, "platform": platform, "account": account,
                    "date_from": date_from, "date_to": date_to, "order": order,
                    "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
                }

            count = sa.select(sa.func.count()).select_from(comments).where(comments.c.session_id == sessions.c.id).scalar_subquery()
            total = connection.scalar(sa.select(sa.func.count()).select_from(sessions)) or 0
            rows = connection.execute(sa.select(
                sessions.c.id, sessions.c.started_at, sessions.c.comment_state, broadcasts.c.platform,
                broadcasts.c.account, count.label("comments"),
            ).select_from(sessions.join(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
                .order_by(sessions.c.started_at.desc(), sessions.c.id.desc()).limit(size).offset((page - 1) * size)).all()
        return {
            "mode": "index", "rows": rows, "total": total, "info": None, "session_id": "",
            "q": "", "author": "", "platform": "", "account": "", "date_from": "", "date_to": "",
            "order": "desc", "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
        }

    async def comments_page(self, request: Request):
        model = self._comments_model(request)
        if model is None:
            return self.error_page(404, "対象のセッションが見つかりません")
        return self.render("comments.html", **self.frame("chat", "コメント"), **model)

    async def partial_comments(self, request: Request):
        model = self._comments_model(request)
        if model is None:
            raise Rejected(404, "対象のセッションが見つかりません")
        return self.render("_comments_table.html", **model)

    # ------------------------------------------------------------ 音声字幕
    def speech_model(self, request: Request):
        page, size = self._page_params(request)
        params = request.query_params
        platform = params.get("platform") or ""
        state = params.get("state") or ""
        account = (params.get("account") or "").strip()[:100]
        session_id = params.get("session_id") or ""
        if platform not in ("", *SERVICE_LABEL) or state not in ("", "pending", "running", "blocked", "failed", "completed", "empty"):
            raise Rejected(422, "絞り込み条件が不正です")
        if session_id and not SESSION_ID.fullmatch(session_id):
            raise Rejected(422, "セッションIDが不正です")
        rows, total, summary = self.service.subtitles.list_segments(
            page=page, size=size, platform=platform or None, state=state or None,
            session_id=session_id or None, account=account or None,
        )
        return {
            "rows": rows, "total": total, "summary": summary, "page": page, "size": size,
            "pages": max(1, math.ceil(total / size)), "platform": platform, "state": state,
            "account": account, "session_id": session_id,
        }

    async def speech_page(self, request: Request):
        return self.render("speech.html", **self.frame("mic", "音声字幕"), **self.speech_model(request))

    async def partial_speech(self, request: Request):
        return self.render("_speech_table.html", **self.speech_model(request))

    def _speech_cues_model(self, request: Request) -> dict:
        page, size = self._page_params(request)
        params = request.query_params
        segment_id = params.get("segment_id") or ""
        session_id = params.get("session_id") or ""
        q = (params.get("q") or "").strip()[:200]
        order = params.get("order") or "asc"
        if order not in {"asc", "desc"}:
            raise Rejected(422, "並び順が不正です")
        if segment_id and not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(422, "区間IDが不正です")
        if session_id and not SESSION_ID.fullmatch(session_id):
            raise Rejected(422, "セッションIDが不正です")
        cues, total, available = self.service.subtitles.read_cues(
            segment_id=segment_id or None, session_id=session_id or None, query=q, order=order, page=page, size=size,
        )
        return {
            "cues": cues, "total": total, "available": available, "segment_id": segment_id,
            "session_id": session_id, "q": q, "order": order, "page": page, "size": size,
            "pages": max(1, math.ceil(total / size)),
        }

    async def speech_cues_page(self, request: Request):
        return self.render("speech_cues.html", **self.frame("mic", "発話本文"), **self._speech_cues_model(request))

    async def partial_speech_cues(self, request: Request):
        return self.render("_speech_cues_table.html", **self._speech_cues_model(request))

    # ------------------------------------------------------------ システム状態・ログ
    async def system(self, request: Request):
        diag_payload, _ = maint_svc.diagnose(self.service.target)
        return self.render(
            "system.html", **self.frame("pulse", "システム状態"), sys=self.system_model(),
            cap=self.capacity(), failures=list(self.recorder.failures),
            secrets=self.secret_states(ALL_LABELS),
            reconcile=self.service.reconciler.latest(),
            diag=diag_payload,
            existing_roots="\n".join(self.settings["paths"]["existing_recording_roots"]),
            existing_roots_confirmed=bool(self.settings["paths"]["existing_roots_confirmed"]),
            default_backup_path=str(self.service.target.control / f"backup-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.sqlite3"),
        )

    async def partial_system(self, request: Request):
        diag_payload, _ = maint_svc.diagnose(self.service.target)
        return self.render(
            "_system_body.html", sys=self.system_model(), cap=self.capacity(),
            failures=list(self.recorder.failures), diag=diag_payload,
        )

    def _logs_model(self, request: Request) -> dict:
        page, size = self._page_params(request)
        params = request.query_params
        level = (params.get("level") or "").upper()
        if level not in ("", *LOG_LEVELS):
            raise Rejected(422, "ログレベルが不正です")
        q = (params.get("q") or "").strip()[:200]
        date_from = self._date_param(params.get("date_from"))
        date_to = self._date_param(params.get("date_to"))
        from_utc, to_utc = self._date_range_utc(date_from, date_to)
        entries, total, files = read_logs(
            self.service.state_dir, level=level, query=q, date_from=date_from, date_to=date_to,
            date_from_utc=from_utc, date_to_utc=to_utc, page=page, size=size,
        )
        return {
            "entries": entries, "total": total, "files": files, "level": level, "q": q,
            "date_from": date_from, "date_to": date_to, "levels": LOG_LEVELS,
            "page": page, "size": size, "pages": max(1, math.ceil(total / size)),
        }

    async def logs_page(self, request: Request):
        return self.render("logs.html", **self.frame("list", "ログ"), **self._logs_model(request))

    async def partial_logs(self, request: Request):
        return self.render("_logs_table.html", **self._logs_model(request))

    def error_page(self, status: int, message: str):
        return self.render("error.html", status=status, **self.frame("dash", "エラー"), message=message, code=status)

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
                         "range": meta.range_of(key), "id": key.replace(".", "-")})
        return {"revision": hashlib.sha256(raw).hexdigest(), "rows": rows, "toml_path": str(service.target.config)}

    async def settings_page(self, request: Request):
        model = self.settings_model()
        return self.render(
            "settings.html", **self.frame("gear", "設定"), categories=meta.CATEGORIES,
            secrets=self.secret_states(LABELS), speech_secrets=self.secret_states(SPEECH_LABELS),
            models=self.service.models.list_models(), **model,
        )

    async def api_settings(self, request: Request):
        model = self.settings_model()
        return {"revision": model["revision"], "values": {row["key"]: row["value"] for row in model["rows"]},
                "effective": {row["key"]: row["effective"] for row in model["rows"]}}

    def _atomic_update_toml(self, updater) -> dict:
        target = self.service.target
        raw = target.config.read_bytes()
        document = tomlkit.parse(raw.decode("utf-8"))
        defaults = read_toml(target.root / "config.toml")[1]
        updater(document, raw)
        apply_optional_defaults(document, defaults)
        merged = document.unwrap()
        validate(merged, defaults)
        target.directories(merged)
        content = tomlkit.dumps(document).encode("utf-8")
        handle, tmp_name = tempfile.mkstemp(dir=target.config.parent, prefix=".config-pending-")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, target.config)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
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
            )
            if expanding and not confirm_expansion:
                raise Rejected(409, "自動削除の有効化または保存期限の短縮には明示確認が必要です")

        try:
            merged = self._atomic_update_toml(_apply)
        except Rejected:
            raise
        except ValueError as exc:
            raise Rejected(422, "設定値が条件を満たしません", fields=field_errors(str(exc), values)) from exc

        for key, *_, live in (meta.KEYS[key] for key in values):
            if live:
                meta.assign(self.service.settings, key, meta.lookup(merged, key))
        if "paths.recording_root" in values:
            new_root = configured_path(merged["paths"]["recording_root"])
            self.recorder.recording = new_root
            self.service.recording_ready = self.service.target.media_ready(self.service.settings, new_root)
            self.recorder.ready_media = self.service.recording_ready
        if expanding or "storage.auto_delete_enabled" in values or "storage.archive_retention_days" in values:
            maint_svc.record_retention_approval(
                self.service.target.control,
                merged["storage"]["auto_delete_enabled"],
                merged["storage"]["archive_retention_days"],
            )
        if "logging.log_level" in values:
            logging.getLogger("live_recorder_windows").setLevel(getattr(logging, self.service.settings["logging"]["log_level"], logging.INFO))
        logger.info("settings saved keys=%s", sorted(values))
        self.service.events.notify("settings", "dashboard", "system")
        model = self.settings_model()
        return {"revision": model["revision"], "pending_restart": [row["key"] for row in model["rows"] if row["pending"]]}

    async def api_secret_write(self, ref: str, request: Request):
        name = self.secret_name(ref)
        body = await self.read_json(request)
        value = body.get("value")
        if set(body) != {"value"} or not isinstance(value, str) or not value:
            raise Rejected(422, "値が空です。変更しない場合は送信しないでください")
        try:
            self.service.secrets.write(name, value)
        except ValueError as exc:
            raise Rejected(422, str(exc)) from exc
        logger.info("credential updated ref=%s", ref)
        return {"ref": ref, "state": "stored", "restart_required": True}

    async def api_secret_delete(self, ref: str, request: Request):
        name = self.secret_name(ref)
        self.service.secrets.write(name, None)
        logger.info("credential deleted ref=%s", ref)
        return {"ref": ref, "state": "unset", "restart_required": True}

    def secret_name(self, ref: str) -> str:
        if ref not in ALL_LABELS:
            raise Rejected(404, "対象の認証情報が見つかりません")
        return self.settings["credentials"][ref]

    # ------------------------------------------------------------ 配信者・字幕・モデルAPI
    async def api_streamers_list(self, request: Request):
        model = self.streamers_model(request)
        return {"as_of": datetime.now(UTC).isoformat(), "order_mode": model["order_mode"],
                "order_revision": model["order_revision"], "items": model["rows"]}

    async def api_streamer_create(self, request: Request):
        body = await self.read_json(request)
        allowed = {"platform", "identifier", "display_name", "monitoring_enabled", "recording_enabled"}
        if not set(body).issubset(allowed) or "platform" not in body or "identifier" not in body:
            raise Rejected(422, "platform と identifier は必須です")
        try:
            created = streamer_svc.create_streamer(
                self.service.engine,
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
        return created

    async def api_streamer_update(self, streamer_id: int, request: Request):
        body = await self.read_json(request)
        allowed = {"display_name", "monitoring_enabled", "recording_enabled"}
        if not body or not set(body).issubset(allowed):
            raise Rejected(422, "更新できる項目のみ指定してください")
        try:
            updated, stop_auto = streamer_svc.update_streamer(
                self.service.engine, streamer_id,
                display_name=body.get("display_name"),
                monitoring_enabled=body.get("monitoring_enabled"),
                recording_enabled=body.get("recording_enabled"),
            )
        except StreamerError as exc:
            raise Rejected(exc.status, exc.message, fields=exc.fields) from None
        if stop_auto:
            self.recorder.stop_auto_for_streamer(updated["platform"], updated["normalized_id"])
        logger.info("streamer updated id=%s monitoring=%s recording=%s", streamer_id, updated["monitoring_enabled"], updated["recording_enabled"])
        self.service.events.notify("streamers", "dashboard")
        return updated

    async def api_streamer_delete(self, streamer_id: int, request: Request):
        try:
            archived, revision = streamer_svc.archive_streamer(self.service.engine, streamer_id)
        except StreamerError as exc:
            raise Rejected(exc.status, exc.message) from None
        self.recorder.stop_auto_for_streamer(archived["platform"], archived["normalized_id"])
        logger.info("streamer archived id=%s", streamer_id)
        self.service.events.notify("streamers", "dashboard")
        return {"id": streamer_id, "archived": True, "order_revision": revision}

    async def api_streamers_order(self, request: Request):
        body = await self.read_json(request)
        if set(body) != {"ordered_ids", "revision"}:
            raise Rejected(422, "ordered_ids と revision を指定してください")
        try:
            new_rev = streamer_svc.reorder_streamers(self.service.engine, body["ordered_ids"], body["revision"])
        except StreamerError as exc:
            raise Rejected(exc.status, exc.message) from None
        self.service.events.notify("streamers")
        return {"order_revision": new_rev}

    async def api_streamers_order_mode(self, request: Request):
        body = await self.read_json(request)
        mode = body.get("mode")
        if set(body) != {"mode"} or mode not in {"default", "custom"}:
            raise Rejected(422, "mode は default または custom を指定してください")
        merged = self._atomic_update_toml(lambda doc, _: meta.assign(doc, "web.streamer_order_mode", mode))
        meta.assign(self.service.settings, "web.streamer_order_mode", merged["web"]["streamer_order_mode"])
        self.service.events.notify("streamers")
        return {"mode": mode}

    async def api_streamer_check(self, streamer_id: int, request: Request):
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
        probe = await asyncio.to_thread(self.service.monitor.check_streamer, dict(row._mapping))
        return {"id": streamer_id, "state": probe.state, "reason": probe.reason}

    async def api_speech_list(self, request: Request):
        model = self.speech_model(request)
        items = [{k: v for k, v in r.items() if not k.endswith("_path") and k != "path"} for r in model["rows"]]
        return {"as_of": datetime.now(UTC).isoformat(), "summary": model["summary"], "total": model["total"], "items": items}

    async def api_regen_comment_srt(self, segment_id: str, request: Request):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の区間が見つかりません")
        body = await self.read_json(request) if request.headers.get("content-length", "0") != "0" else {}
        offset = body.get("sync_offset_ms")
        if offset is not None and (type(offset) is not int or not -600_000 <= offset <= 600_000):
            raise Rejected(422, "時刻補正は -600000〜600000 ms の整数で指定してください")
        try:
            return await asyncio.to_thread(self.service.subtitles.regenerate_comment_srt, segment_id, sync_offset_ms=offset)
        except ValueError as exc:
            raise Rejected(404, str(exc)) from None

    async def api_regen_speech(self, segment_id: str, request: Request):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の区間が見つかりません")
        try:
            return await asyncio.to_thread(self.service.subtitles.request_speech_regen, segment_id)
        except ValueError as exc:
            raise Rejected(404, str(exc)) from None
        except RuntimeError as exc:
            raise Rejected(409, str(exc)) from None

    async def api_regen_ass(self, segment_id: str, request: Request):
        if not SEGMENT_ID.fullmatch(segment_id):
            raise Rejected(404, "対象の区間が見つかりません")
        try:
            return await asyncio.to_thread(self.service.subtitles.request_ass_regen, segment_id)
        except ValueError as exc:
            raise Rejected(404, str(exc)) from None

    async def api_retry_failed_speech(self, request: Request):
        return await asyncio.to_thread(self.service.subtitles.retry_failed_speech)

    async def api_models_list(self, request: Request):
        return {"as_of": datetime.now(UTC).isoformat(), "models": self.service.models.list_models()}

    async def api_model_download(self, model_name: str, request: Request):
        try:
            return await asyncio.to_thread(self.service.models.request_download, model_name)
        except ValueError as exc:
            raise Rejected(404, str(exc)) from None
        except PermissionError as exc:
            raise Rejected(409, str(exc)) from None

    # ------------------------------------------------------------ 既存API
    async def read_json(self, request: Request) -> dict:
        if "application/json" not in request.headers.get("content-type", "").lower():
            raise Rejected(415, "JSONで送信してください")
        received = bytearray()
        async for chunk in request.stream():
            received.extend(chunk)
            if len(received) > MAX_BODY:
                raise Rejected(413, "本文が大きすぎます")
        try:
            body = json.loads(received.decode("utf-8"))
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

    async def api_stop(self, session_id: str, request: Request):
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected(404, "対象のセッションが見つかりません")
        res = await asyncio.to_thread(self.recorder.stop, session_id)
        logger.info("manual stop accepted session_id=%s", session_id)
        return res

    async def api_session_delete(self, session_id: str, request: Request):
        if not SESSION_ID.fullmatch(session_id):
            raise Rejected(404, "対象のセッションが見つかりません")
        try:
            res = await asyncio.to_thread(
                maint_svc.delete_archive, self.service.engine, self.service.target.control,
                session_id, active_session_ids=set(self.recorder.active),
            )
        except LookupError as exc:
            raise Rejected(404, str(exc)) from None
        except (RuntimeError, ValueError, OSError) as exc:
            raise Rejected(409, str(exc)) from None
        logger.info("archive deleted session_id=%s files=%s", session_id, res["removed_files"])
        self.service.events.notify("history", "dashboard", "speech", "system")
        return res

    async def api_reconcile_start(self, request: Request):
        return self.service.reconciler.start()

    async def api_reconcile_cancel(self, request: Request):
        return self.service.reconciler.cancel()

    async def api_reconcile_latest(self, request: Request):
        return {"result": self.service.reconciler.latest()}

    async def api_diagnose(self, request: Request):
        payload, _ = await asyncio.to_thread(maint_svc.diagnose, self.service.target)
        return payload

    async def api_maintenance_backup(self, request: Request):
        body = await self.read_json(request)
        dest = body.get("destination")
        if set(body) != {"destination"} or not isinstance(dest, str) or not dest.strip() or len(dest) > 260:
            raise Rejected(422, "保存先パスをWindowsローカル絶対パスで指定してください")
        try:
            res = await asyncio.to_thread(
                maint_svc.backup_database, self.service.data_dir / "live-recorder.sqlite3", Path(dest.strip()),
            )
        except FileExistsError as exc:
            raise Rejected(409, str(exc)) from None
        except (ValueError, OSError) as exc:
            raise Rejected(422, str(exc)) from None
        logger.info("database backup created size=%s", res["size_bytes"])
        return res

    async def api_restore_inspect(self, request: Request):
        body = await self.read_json(request)
        cand = body.get("candidate_path")
        if set(body) != {"candidate_path"} or not isinstance(cand, str) or not cand.strip() or len(cand) > 260:
            raise Rejected(422, "復元候補パスを指定してください")
        try:
            return await asyncio.to_thread(maint_svc.inspect_restore_candidate, Path(cand.strip()))
        except (FileNotFoundError, ValueError, OSError) as exc:
            raise Rejected(422, str(exc)) from None

    async def api_restore_stage(self, request: Request):
        body = await self.read_json(request)
        cand = body.get("candidate_path")
        if set(body) != {"candidate_path"} or not isinstance(cand, str) or not cand.strip() or len(cand) > 260:
            raise Rejected(422, "復元候補パスを指定してください")
        rev = self.settings_model()["revision"]
        try:
            staged = await asyncio.to_thread(
                maint_svc.stage_restore_request, self.service.target,
                instance_id=self.service.instance_id, config_revision=rev, candidate_path=Path(cand.strip()),
            )
        except (FileNotFoundError, ValueError, OSError) as exc:
            raise Rejected(422, str(exc)) from None
        logger.info("restore request staged candidate=%s", Path(cand.strip()).name)
        return {**staged, "next_step": "バックエンドを安全停止した状態でトレイの「復旧・保守」または共通保守CLIから復元を完了してください。"}

    async def api_restart_stage(self, request: Request):
        rev = self.settings_model()["revision"]
        staged = await asyncio.to_thread(
            maint_svc.stage_restart_request, self.service.target,
            instance_id=self.service.instance_id, config_revision=rev,
        )
        logger.info("restart request staged instance_id=%s", self.service.instance_id)
        return {**staged, "next_step": "トレイクライアントが稼働中であれば安全停止のうえ自動で再起動します。トレイ不在時はトレイを起動するかCLIで再起動してください。"}

    async def api_protection_confirm(self, request: Request):
        body = await self.read_json(request)
        roots = body.get("existing_recording_roots")
        confirmed = body.get("existing_roots_confirmed")
        if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots) or type(confirmed) is not bool:
            raise Rejected(422, "保護対象パスの形式が不正です")
        try:
            def _apply(doc, _raw):
                meta.assign(doc, "paths.existing_recording_roots", [r.strip() for r in roots if r.strip()])
                meta.assign(doc, "paths.existing_roots_confirmed", confirmed)
            merged = self._atomic_update_toml(_apply)
        except ValueError as exc:
            raise Rejected(422, str(exc)) from None
        meta.assign(self.service.settings, "paths.existing_recording_roots", merged["paths"]["existing_recording_roots"])
        meta.assign(self.service.settings, "paths.existing_roots_confirmed", merged["paths"]["existing_roots_confirmed"])
        _, _, rec = self.service.target.directories(self.service.settings)
        self.service.recording_ready = self.service.target.media_ready(self.service.settings, rec)
        self.recorder.ready_media = self.service.recording_ready
        self.service.events.notify("system", "dashboard", "settings")
        return {"existing_roots_confirmed": confirmed, "media_ready": self.service.recording_ready}

    async def api_dashboard(self, request: Request):
        model = self.dashboard_model()
        return {"as_of": datetime.now(UTC).isoformat(), "kpi": model["kpi"], "capacity": {k: v for k, v in model["capacity"].items() if k != "totals"},
                "sessions": [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()} for row in model["rows"]]}

    async def api_system(self, request: Request):
        model = self.system_model()
        return {"as_of": datetime.now(UTC).isoformat(), "instance_id": model["instance_id"], "uptime_seconds": round(model["uptime"]),
                "media_root_ready": model["media_ready"], "scheduler_disabled": model["scheduler_disabled"], "streamlink": model["streamlink"],
                "ffmpeg": None if not model["tools"] else model["tools"].release, "twitcasting_credentials": model["twitcasting"],
                "monitor": model["monitor"], "speech_device": model["speech_device"], "speech_model": model["speech_model"]}

    async def api_sessions(self, request: Request):
        page, size, platform, mode = self.list_query(request)
        rows, total = self.recorder.history(page, size, platform, mode)
        return {"as_of": datetime.now(UTC).isoformat(), "total": total, "page": page, "page_size": size, "has_next": page * size < total,
                "items": [{k: v for k, v in row.items()} for row in rows],
                "active": [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()} for row in self.recorder.active_rows()]}

    async def api_session(self, session_id: str, request: Request):
        detail = self.recorder.detail(session_id) if SESSION_ID.fullmatch(session_id) else None
        if detail is None:
            raise Rejected(404, "対象のセッションが見つかりません")
        for part in detail["segments"]:
            for k in list(part):
                if k == "path" or k.endswith("_path"):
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
    return int(value) if kind == "int" else (float(value) if type(current) is float else value)


def field_errors(message: str, values: dict) -> dict:
    key = message.split(":", 1)[0].strip()
    return {key: "範囲または組合せが条件を満たしません"} if key in values else {}


def install(service) -> Web:
    return Web(service)
