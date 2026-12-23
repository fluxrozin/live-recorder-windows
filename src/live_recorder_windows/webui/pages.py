"""画面サーバー層（ゼロベース再設計 R1）：HTMLのページと部分更新（/partials/*）。

JSON・SSE・業務の API は web.py のまま。ここは presenters が返す素のデータをテンプレートへ渡すだけにする。
"""

from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import HTMLResponse

from ..recorder import SERVICE_LABEL, Rejected
from ..streamers import StreamerError, parse_instant_url
from .presenters import detail, home, logs, recordings, search, settings, shell, streamers, system, timeline


class Pages:
    def __init__(self, web):
        self.web = web
        routes = {
            "/": self.home_page,
            "/streamers": self.streamers_page,
            "/streamers/profiles/{profile_id}": self.profile_page,
            "/streamers/{streamer_id}": self.streamer_page,
            "/settings": self.settings_page,
            "/recordings": self.recordings_page,
            "/recordings/import": self.recording_import_page,
            "/search": self.search_page,
            "/partials/recordings": self.partial_recordings,
            "/partials/search": self.partial_search,
            "/system": self.system_page,
            "/system/logs": self.system_logs_page,
            "/partials/system": self.partial_system,
            "/partials/system/meters": self.partial_system_meters,
            "/partials/logs": self.partial_logs,
            "/recordings/{session_id}": self.recording_page,
            "/recordings/{session_id}/logs": self.recording_logs_page,
            "/recordings/{session_id}/timeline": self.timeline_page,
            "/partials/timeline/{session_id}": self.partial_timeline,
            "/partials/recordings/{session_id}": self.partial_recording,
            "/partials/recordings/{session_id}/head": self.partial_recording_head,
            "/partials/shell/nav": self.partial_nav,
            "/partials/shell/dock": self.partial_dock,
            "/partials/dashboard/{region}": self.partial_home,
            "/partials/streamers": self.partial_streamers,
            "/partials/streamers/profiles/{profile_id}/panel": self.partial_profile_panel,
            "/partials/streamers/{streamer_id}/panel": self.partial_streamer_panel,
            "/partials/settings/models": self.partial_models,
        }
        for path, handler in routes.items():
            web.service.app.add_api_route(path, handler, methods=["GET"], response_class=HTMLResponse)
        web.service.app.add_api_route("/partials/url-check", self.partial_url_check, methods=["POST"], response_class=HTMLResponse)

    async def partial_url_check(self, request: Request):
        """URLから録画：貼ったURLのサービス・配信者・登録の有無・録画中かを示す（解析だけで通信しない）。"""
        body = await self.web.read_json(request)
        if set(body) != {"url"} or not isinstance(body["url"], str):
            raise Rejected(422, "配信のURLだけを文字列で指定してください")
        return await asyncio.to_thread(self._url_check, body["url"].strip())

    def _url_check(self, url):
        check = None
        available, reason = self.web.recorder.availability()
        if url:
            rec = self.web.recorder
            try:
                platform, account, _ = parse_instant_url(url, dedicated=rec.target.dedicated)
            except StreamerError as exc:
                check = {"error": exc.message}
            else:
                names = recordings.display_names(self.web)
                with rec.lock:
                    live = next((s for s in rec.active.values() if s.platform == platform and s.account == account), None)
                check = {"target": f"{platform}:{account}", "service": SERVICE_LABEL.get(platform, platform), "account": account,
                         "registered": (platform, account) in names, "name": names.get((platform, account)) or "",
                         "live": live.id if live else "", "stopping": bool(live and live.stopping)}
                if platform == "instagram" and not self.web.instagram_enabled:
                    from ..instagram import DISABLED

                    check["unavailable"] = DISABLED
                elif not available and not live:
                    check["unavailable"] = reason or "いまは録画を開始できません"
        return self.web.render("app/partials/url_check.html", check=check)

    # ------------------------------------------------------------ 共通
    def page(self, name: str, active: str | None, title: str, *, page_title: str | None = None, status: int = 200,
             dock: dict | None = None, **context):
        return self.web.render(f"app/pages/{name}.html", status=status,
                               shell=shell.shell(self.web, active, title, page_title=page_title, dock_data=dock), **context)

    def part(self, name: str, **context):
        return self.web.render(f"app/partials/{name}.html", **context)

    def not_found(self, active: str | None, message: str):
        return self.page("error", active, "見つかりません", status=404, code=404, message=message)


    async def partial_nav(self, request: Request):
        active = request.query_params.get("active") or ""
        return await asyncio.to_thread(self.part, "nav", shell=await asyncio.to_thread(shell.shell, self.web, active, ""))

    async def partial_dock(self):
        return await asyncio.to_thread(self.part, "dock", dock=await asyncio.to_thread(shell.dock, self.web),
                         observed=(await asyncio.to_thread(shell.shell, self.web, None, ""))["observed"])

    # ------------------------------------------------------------ ホーム
    async def _home(self):
        return await asyncio.to_thread(self._home_model, await self.web.dashboard_diagnostics())

    def _home_model(self, summary):
        web = self.web
        activity = web.dashboard_activity()
        cap = web.shell_capacity()
        model = home.model(web, summary, activity, cap)
        dock = shell.dock(web, activity, len(model["attention"]["entries"]) + sum(
            1 for step in model["attention"]["setup"] or () if not step["done"]))
        return model, dock

    async def home_page(self):
        model, dock = await self._home()
        return await asyncio.to_thread(self.page, "home", "home", "ホーム", dock=dock, **model)

    async def partial_home(self, region: str):
        summary = await self.web.dashboard_diagnostics() if region == "attention" else None
        return await asyncio.to_thread(self._home_part, region, summary)

    def _home_part(self, region, summary):
        web = self.web
        if region == "head":
            return self.part("home_head", head=home.head(web, web.dashboard_activity()))
        if region == "live":
            return self.part("home_live", live=home.live_sessions(web, web.dashboard_activity()["rows"]))
        if region == "attention":
            activity = web.dashboard_activity()
            found = home.attention(web, summary, activity, web.shell_capacity())
            return self.part("home_attention", attention=found)
        if region == "recent":
            return self.part("home_recent", recent=recordings.recent(web, 5))
        return HTMLResponse("", status_code=404)

    # ------------------------------------------------------------ 配信者
    async def _streamers(self, request: Request, panel: dict | None):
        model = await asyncio.to_thread(streamers.list_model, self.web, request)
        title = f"{panel['name']} | 配信者" if panel else None
        return await asyncio.to_thread(self.page, "streamers", "users", "配信者", page_title=title, list=model, panel=panel)

    async def streamers_page(self, request: Request):
        return await self._streamers(request, None)

    async def streamer_page(self, streamer_id: str, request: Request):
        panel = await asyncio.to_thread(streamers.account_panel, self.web, streamer_id)
        if panel is None:
            return await asyncio.to_thread(self.not_found, "users", "対象の配信者が見つかりません")
        return await self._streamers(request, panel)

    async def profile_page(self, profile_id: str, request: Request):
        panel = await asyncio.to_thread(streamers.profile_panel, self.web, profile_id)
        if panel is None:
            return await asyncio.to_thread(self.not_found, "users", "対象の配信者が見つかりません")
        return await self._streamers(request, panel)

    async def partial_streamers(self, request: Request):
        model = await asyncio.to_thread(streamers.list_model, self.web, request)
        return await asyncio.to_thread(self.part, "streamer_list", list=model)

    async def partial_streamer_panel(self, streamer_id: str, request: Request):
        panel = await asyncio.to_thread(streamers.account_panel, self.web, streamer_id)
        return await asyncio.to_thread(self.part, "streamer_panel", panel=panel, gone="この配信者は一覧にありません")

    async def partial_profile_panel(self, profile_id: str, request: Request):
        panel = await asyncio.to_thread(streamers.profile_panel, self.web, profile_id)
        return await asyncio.to_thread(self.part, "streamer_panel", panel=panel, gone="この配信者はありません")

    # ------------------------------------------------------------ 録画一覧・検索
    async def recordings_page(self, request: Request):
        model = await asyncio.to_thread(recordings.list_model, self.web, request)
        return await asyncio.to_thread(self.page, "recordings", "film", "録画", list=model)

    async def recording_import_page(self):
        model = await asyncio.to_thread(recordings.import_model, self.web)
        return await asyncio.to_thread(self.page, "recording_import", "film", "外部動画を取り込む", imp=model)

    async def partial_recordings(self, request: Request):
        model = await asyncio.to_thread(recordings.list_model, self.web, request)
        return await asyncio.to_thread(self.part, "recordings_list", list=model)

    async def search_page(self, request: Request):
        model = await asyncio.to_thread(search.model, self.web, request)
        return await asyncio.to_thread(self.page, "search", "search", "検索", found=model)

    async def partial_search(self, request: Request):
        model = await asyncio.to_thread(search.model, self.web, request)
        return await asyncio.to_thread(self.part, "search_results", found=model)

    # ------------------------------------------------------------ システム・ログ
    async def system_page(self):
        model = await system.overview(self.web)
        return await asyncio.to_thread(self.page, "system", "pulse", "システム", **model)

    async def partial_system(self, request: Request):
        # 概要は左右の列ごとに部分更新する（状態のカードの下に保守のカードを続け、列ごとに上から詰める）
        col = request.query_params.get("col") or "main"
        if col not in ("main", "side"):
            return HTMLResponse("", status_code=422)
        return await asyncio.to_thread(self.part, "system_col", col=col, **(await system.overview(self.web)))

    async def partial_system_meters(self):
        return await asyncio.to_thread(self.part, "system_meters", meters=await system.meters_only(self.web))

    async def system_logs_page(self, request: Request):
        model = await logs.model(self.web, request, session="")
        return await asyncio.to_thread(self.page, "system_logs", "pulse", "ログ", page_title="ログ | システム", logs=model)

    async def partial_logs(self, request: Request):
        return await asyncio.to_thread(self.part, "logs_list", logs=await logs.model(self.web, request))

    # ------------------------------------------------------------ 録画の詳細（概要・ログ）
    def _gone(self):
        return self.not_found("film", "対象のセッションが見つかりません")

    async def recording_page(self, session_id: str):
        model = await detail.overview(self.web, session_id)
        if model is None:
            return await asyncio.to_thread(self._gone)
        return await asyncio.to_thread(self.page, "recording", "film", "録画", page_title=f"{model['h']['title']} | 録画", tab="overview", **model)

    async def recording_logs_page(self, session_id: str, request: Request):
        s = await detail.load(self.web, session_id, files=False)
        if s is None:
            return await asyncio.to_thread(self._gone)
        h = await asyncio.to_thread(detail.head, self.web, s)
        found = await logs.model(self.web, request, session=session_id)
        return await asyncio.to_thread(self.page, "recording", "film", "録画", page_title=f"ログ | {h['title']} | 録画", tab="logs", s=s, h=h, logs=found)

    async def _removed(self, session_id: str, quiet: bool = False):
        """削除済みの録画：本体の領域だけが「削除しました」を出し、見出しなど副の領域は空で返す（二重に出さない）。"""
        from .. import maintenance as maint_svc
        phase = await asyncio.to_thread(maint_svc.archive_delete_phase, self.web.service.target.control, session_id) \
            if detail.SESSION_ID.fullmatch(session_id) else None
        if phase in {"started", "completed"}:
            return HTMLResponse("") if quiet else await asyncio.to_thread(self.part, "recording_removed", completed=phase == "completed")
        return HTMLResponse("", status_code=404)

    async def partial_recording(self, session_id: str, request: Request):
        model = await detail.overview(self.web, session_id)
        if model is None:
            return await self._removed(session_id, quiet=request.query_params.get("part") == "status")
        return await asyncio.to_thread(self.part, "recording_overview", **model)

    async def partial_recording_head(self, session_id: str, request: Request):
        s = await detail.load(self.web, session_id, files=False)
        if s is None:
            return await self._removed(session_id, quiet=True)
        tab = request.query_params.get("tab") or "overview"
        return await asyncio.to_thread(self.part, "recording_head", h=await asyncio.to_thread(detail.head, self.web, s), tab=tab if tab in ("overview", "timeline", "logs") else "overview")

    # ------------------------------------------------------------ 録画の字幕（読む／仕上げる）
    TL_PARTS = ("rows", "view", "status", "steps", "read", "sync", "ext", "cands", "voice", "out")

    async def timeline_page(self, session_id: str, request: Request):
        s = await detail.load(self.web, session_id, files=False)
        if s is None:
            return await asyncio.to_thread(self._gone)
        model = await asyncio.to_thread(timeline.load, self.web, session_id, request, counts=True)
        if model is None:
            return await asyncio.to_thread(self._gone)
        side = None
        if model["mode"] == "segment" and model["scr"]["mode"] == "read":
            side = await asyncio.to_thread(timeline.read_side, self.web, session_id, model["segment_id"])
        h = await asyncio.to_thread(detail.head, self.web, s)
        return await asyncio.to_thread(self.page, "timeline", "film", "録画", page_title=f"字幕 | {h['title']} | 録画", tab="timeline",
                         s=s, h=h, side=side, steps=timeline.STEP_LABEL, **model)

    async def partial_timeline(self, session_id: str, request: Request):
        part = request.query_params.get("part") or "rows"
        if part not in self.TL_PARTS:
            return HTMLResponse("", status_code=422)
        if part == "status":
            await self.web.wait_comment_sync(request.query_params.get("seg", ""))
        model = await asyncio.to_thread(timeline.load, self.web, session_id, request,
                                        rows=part in ("rows", "sync", "read"), counts=part == "status")
        if model is None:
            return await self._removed(session_id, quiet=part != "rows")
        if part == "rows":
            return await asyncio.to_thread(self.part, "timeline_rows", **model)
        if model["mode"] != "segment":
            return HTMLResponse("")
        side = None
        if part == "read":
            side = await asyncio.to_thread(timeline.read_side, self.web, session_id, model["segment_id"])
        return await asyncio.to_thread(self.part, f"timeline_{part}", side=side, steps=timeline.STEP_LABEL, **model)

    # ------------------------------------------------------------ 設定
    async def settings_page(self):
        return await asyncio.to_thread(self._settings_page)

    def _settings_page(self):
        model = settings.model(self.web)
        return self.page("settings", "gear", "設定", models=settings.models(self.web), **model)

    async def partial_models(self):
        return await asyncio.to_thread(self.part, "settings_models", models=await asyncio.to_thread(settings.models, self.web))
