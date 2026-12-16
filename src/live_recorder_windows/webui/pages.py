"""画面サーバー層（ゼロベース再設計 R1）：HTMLのページと部分更新（/partials/*）。

JSON・SSE・業務の API は web.py のまま。ここは presenters が返す素のデータをテンプレートへ渡すだけにする。
録画の詳細・タイムライン・ログは S6 まで旧ページ（web.py）を使う。
"""

from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import HTMLResponse

from .presenters import home, recordings, settings, shell, streamers

PLACEHOLDERS = {
    "/recordings": ("film", "録画", "録画の一覧と詳細"),
    "/search": ("search", "検索", "字幕・コメントの検索"),
    "/system": ("pulse", "システム", "稼働状況・保存先・バックアップ"),
}


class Pages:
    def __init__(self, web):
        self.web = web
        routes = {
            "/": self.home_page,
            "/streamers": self.streamers_page,
            "/streamers/profiles/{profile_id}": self.profile_page,
            "/streamers/{streamer_id}": self.streamer_page,
            "/settings": self.settings_page,
            "/partials/shell/nav": self.partial_nav,
            "/partials/shell/dock": self.partial_dock,
            "/partials/dashboard/{region}": self.partial_home,
            "/partials/streamers": self.partial_streamers,
            "/partials/streamers/profiles/{profile_id}/panel": self.partial_profile_panel,
            "/partials/streamers/{streamer_id}/panel": self.partial_streamer_panel,
            "/partials/settings/models": self.partial_models,
        }
        for path in PLACEHOLDERS:
            routes[path] = self._placeholder(path)
        for path, handler in routes.items():
            web.service.app.add_api_route(path, handler, methods=["GET"], response_class=HTMLResponse)

    # ------------------------------------------------------------ 共通
    def page(self, name: str, active: str | None, title: str, *, page_title: str | None = None, status: int = 200,
             dock: dict | None = None, **context):
        return self.web.render(f"app/pages/{name}.html", status=status,
                               shell=shell.shell(self.web, active, title, page_title=page_title, dock_data=dock), **context)

    def part(self, name: str, **context):
        return self.web.render(f"app/partials/{name}.html", **context)

    def not_found(self, active: str | None, message: str):
        return self.page("error", active, "見つかりません", status=404, code=404, message=message)

    def _placeholder(self, path: str):
        key, title, what = PLACEHOLDERS[path]

        async def handler():
            return self.page("placeholder", key, title, what=what)
        return handler

    async def partial_nav(self, request: Request):
        active = request.query_params.get("active") or ""
        return self.part("nav", shell=shell.shell(self.web, active, ""))

    async def partial_dock(self):
        return self.part("dock", dock=shell.dock(self.web), observed=shell.shell(self.web, None, "")["observed"])

    # ------------------------------------------------------------ ホーム
    async def _home(self):
        web = self.web
        summary = await web.dashboard_diagnostics()
        activity = web.dashboard_activity()
        cap = web.shell_capacity()
        model = home.model(web, summary, activity, cap)
        dock = shell.dock(web, activity, len(model["attention"]["entries"]) + sum(
            1 for step in model["attention"]["setup"] or () if not step["done"]))
        return model, dock

    async def home_page(self):
        model, dock = await self._home()
        return self.page("home", "home", "ホーム", dock=dock, **model)

    async def partial_home(self, region: str):
        web = self.web
        if region == "head":
            return self.part("home_head", head=home.head(web, web.dashboard_activity()))
        if region == "live":
            return self.part("home_live", live=home.live_sessions(web, web.dashboard_activity()["rows"]))
        if region == "attention":
            activity = web.dashboard_activity()
            found = home.attention(web, await web.dashboard_diagnostics(), activity, web.shell_capacity())
            return self.part("home_attention", attention=found)
        if region == "recent":
            return self.part("home_recent", recent=recordings.recent(web, 5))
        return HTMLResponse("", status_code=404)

    # ------------------------------------------------------------ 配信者
    async def _streamers(self, request: Request, panel: dict | None):
        model = await asyncio.to_thread(streamers.list_model, self.web, request)
        title = f"{panel['name']} | 配信者" if panel else None
        return self.page("streamers", "users", "配信者", page_title=title, list=model, panel=panel)

    async def streamers_page(self, request: Request):
        return await self._streamers(request, None)

    async def streamer_page(self, streamer_id: str, request: Request):
        panel = await asyncio.to_thread(streamers.account_panel, self.web, streamer_id)
        if panel is None:
            return self.not_found("users", "対象の配信者が見つかりません")
        return await self._streamers(request, panel)

    async def profile_page(self, profile_id: str, request: Request):
        panel = await asyncio.to_thread(streamers.profile_panel, self.web, profile_id)
        if panel is None:
            return self.not_found("users", "対象の配信者が見つかりません")
        return await self._streamers(request, panel)

    async def partial_streamers(self, request: Request):
        model = await asyncio.to_thread(streamers.list_model, self.web, request)
        return self.part("streamer_list", list=model)

    async def partial_streamer_panel(self, streamer_id: str, request: Request):
        panel = await asyncio.to_thread(streamers.account_panel, self.web, streamer_id)
        return self.part("streamer_panel", panel=panel, gone="この配信者は一覧にありません")

    async def partial_profile_panel(self, profile_id: str, request: Request):
        panel = await asyncio.to_thread(streamers.profile_panel, self.web, profile_id)
        return self.part("streamer_panel", panel=panel, gone="この配信者はありません")

    # ------------------------------------------------------------ 設定
    async def settings_page(self):
        model = settings.model(self.web)
        return self.page("settings", "gear", "設定", models=settings.models(self.web), **model)

    async def partial_models(self):
        return self.part("settings_models", models=settings.models(self.web))
