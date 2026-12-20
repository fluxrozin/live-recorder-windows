"""Instagram の視聴者プロトコル。専用環境で HTTP 応答と FBNS パケットを再生する。

認証単独の許可は監視・録画を有効にしない。SDKのログイン、端末登録、
APIの要求生成・応答処理も、すべて送信直前に許可と予算を照合する。
"""

import asyncio
import json
import logging
import math
import queue
import re
import select
import socket
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from aiograpi import Client
from aiograpi import exceptions as ig
from aiograpi.mixins.bloks import AP_2SV_CODE_ENTRY, AP_2SV_CODE_ENTRY_ASYNC, AP_2SV_ENTRYPOINT, CAA_API_DOMAIN
from aiograpi.realtime.mqttot import SocketMQTToTTransport, write_pingreq_packet

from .capture import Comment
from .external import Budget, ExternalHeld
from .instagram import Live, LocalViewer, Page, ViewerError
from .instagram_preparation import AUTH_CREDENTIALS, CREDENTIALS
from .instagram_preparation import PASSWORD as PASSWORD
from .instagram_preparation import USER as USER
from .instagram_trial import (
    CAPS,
    COMMENT_SECONDS,
    DETAIL_DELAY,
    HEARTBEAT_SECONDS,
    PING_SECONDS,
    POLL_SECONDS,
    SOCKET_TIMEOUT,
    TRIAL_SECONDS,
    AuthGrant,
    DenialPending,
    Grant,
    LedgerUnavailable,
    LoginGrant,
    ReauthRequired,
    Trial,
    check_media_url,
    denial_reason,
    require_live,
    retry_delay,
    shared_control,
)
from .monitor import InstagramWatchChange, ProbeResult
from .streamers import instagram_watch_epoch
from .workers import ServiceSelectorLoop

MOBILE = "i.instagram.com"
WEB = "www.instagram.com"
API = "/api/v1/"
AUTH_PATH = re.compile(
    r"/graphql_www|/api/v1/(?:launcher/sync|attestation/create_android_keystore|"
    r"bloks/(?:async_action|apps)/com\.bloks\.www\.[a-z0-9_.]+)/"
)
READ_PATH = re.compile(
    r"/api/v1/(?:users/[0-9]+/info|friendships/show/[0-9]+|live/web_info|live/[0-9]+/info|feed/user/[0-9]+/story)/"
)
LOGIN_ACTIONS = {
    "bloks.caa.login.process_client_data_and_redirect", "caa.login.oauth.token.fetch.async",
    "bloks.caa.login.async.send_login_request", "ap.two_step_verification.entrypoint_async",
    "ap.two_step_verification.code_entry", "ap.two_step_verification.code_entry_async",
    "two_step_verification.entrypoint", "two_step_verification.method_picker",
    "two_step_verification.method_picker.navigation.async", "two_step_verification.verify_code.async",
}


def _auth_signals(path, data, previous):
    """専用の単発診断。応答にある既知の兆候だけを累積し、値や本文は返さない。"""
    if "two_step_verification" in path:
        stage = "code" if "code" in path else "two_step"
    elif "send_login_request" in path:
        stage = "login"
    else:
        stage = "setup"
    result = {**previous, "stage": stage, "parsed": isinstance(data, dict)}
    if stage == "setup" or not result["parsed"]:
        return result
    # Bloks の action には多重にエスケープされた JSON や表示文が含まれる。
    # 数字だけ、汎用の challenge、コード入力画面だけでは番号照合と判定しない。
    try:
        text = json.dumps(data, ensure_ascii=False)
        if "truncated" in result:
            result["truncated"] |= len(text) > 1_000_000
        text = text[:1_000_000].lower()
        text = re.sub(r"\\u([0-9a-f]{4})", lambda m: chr(int(m[1], 16)), text).replace("\\", "")
        result["number"] |= bool(re.search(
            r'"(?:number_matching_code|matching_number|number_to_match|approval_number|number_match_code)"'
            r'\s*:\s*"?[0-9]{1,4}"?(?=[,}\s])|'
            r'(?:tap|select|choose|match) (?:the )?(?:following )?number\s*[:：]?\s*[0-9]{1,4}\b|'
            r'(?:照合番号|次の番号)\s*[:：]?\s*[0-9]{1,4}\b', text))
        result["matching"] |= result["number"] or bool(re.search(
            r'"number_match(?:ing)?"\s*:\s*true\b|\.number_matching\b', text)) or any(s in text for s in (
            "tap the number", "select the number", "match the number",
            "番号をタップ", "番号を選択", "番号を照合", "照合番号"))
        result["approval"] |= bool(re.search(
            r'"(?:pending_approval|approval_pending|awaiting_approval|waiting_for_approval)"\s*:\s*true\b|'
            r'"(?:status|state)"\s*:\s*"(?:pending_approval|approval_pending|awaiting_approval|waiting_for_approval)"',
            text)) or any(s in text for s in (
            "trusted_notification_poll", "poll_trusted_notification",
            "check your notifications", "we sent a notification", "approve this login", "approve your login",
            "承認待ち", "ログインを承認", "通知を確認", "承認を待"))
        result["two_step"] |= "two_step_verification" in text or bool(re.search(r'"two_factor_required"\s*:\s*true\b', text))
        result["code"] |= AP_2SV_CODE_ENTRY in text or "two_step_verification.verify_code" in text
        if "approval_check" in result:
            # 公開診断例の参照先を区別する。未選択の分岐にも現れるので送信判断には使わない。
            for key, app in (("approval_check", "com.bloks.www.two_step_verification.has_been_allowed.async"),
                             ("notification_status", "com.bloks.www.caa.notif_status.async")):
                result[key] |= bool(re.search(r"(?<![\w.])" + re.escape(app) + r"(?![\w.])", text))
            result["profile_entry"] |= path.endswith("/" + AP_2SV_ENTRYPOINT + "/")
            result["standard_entry"] |= path.endswith("/com.bloks.www.two_step_verification.entrypoint/")
            result["layout_action"] |= "bloks_payload" in text and '"action"' in text
            result["numeric_label"] |= bool(re.search(
                r'"(?:text|label|title|accessibility_label)"\s*:\s*"[0-9]{2,3}"', text))
    except (ValueError, RecursionError):
        result["parsed"] = False
    return result


def _id(value):
    if not re.fullmatch(r"[1-9][0-9]{0,39}", str(value)):
        raise ViewerError("identity_unconfirmed")
    return str(value)


def _check_denial(data):
    if not isinstance(data, dict):
        raise ViewerError("instagram_unknown")
    if reason := denial_reason(data):
        raise ViewerError(reason)


def _challenge_required(data):
    return isinstance(data, dict) and any(
        data.get(key) in ("challenge_required", "checkpoint_required") for key in ("message", "error_type")
    )


def _sdk_reason(exc):
    if isinstance(exc, (ig.ClientThrottledError, ig.PleaseWaitFewMinutes, ig.RateLimitError)):
        return "rate_limited_429"
    if isinstance(exc, (ig.PrivateAccount, ig.ClientForbiddenError, ig.FeedbackRequired, ig.ConsentRequired, ig.GeoBlockRequired,
                        ig.AccountSuspended, ig.SentryBlock)):
        return "instagram_restricted"
    if isinstance(exc, (ig.LoginRequired, ig.ClientLoginRequired, ig.TwoFactorRequired, ig.ChallengeError,
                        ig.CheckpointRequired, ig.BadPassword, ig.BadCredentials, ig.ClientUnauthorizedError)):
        return "instagram_expired"
    if isinstance(exc, ig.ClientStatusFail):
        try:
            _check_denial(vars(exc))
        except ViewerError as denial:
            return denial.reason
    return "instagram_unknown"


def _result(data):
    _check_denial(data)
    if data.get("status") != "ok":
        raise ViewerError("instagram_unknown")
    return data


def _comment_page(bid, data, cursor):
    now = datetime.now(UTC)
    events = []
    latest = int(cursor)
    for key in ("comments", "system_comments"):
        items = data.get(key, [] if key == "system_comments" else None)
        if not isinstance(items, list):
            raise ViewerError("instagram_unknown")
        for item in items:
            body = item.get("text")
            user = item.get("user") or {}
            if key == "system_comments" and not (user and body):
                continue
            author = user.get("username")
            if not isinstance(body, str) or not isinstance(author, str) or not body.strip() or not author.strip():
                raise ViewerError("instagram_unknown")
            stamp = item.get("created_at")
            posted = None
            if stamp is not None:
                if type(stamp) is not int or not 0 < stamp <= now.timestamp() + 60:
                    raise ViewerError("instagram_unknown")
                posted = datetime.fromtimestamp(stamp, UTC)
                latest = max(latest, stamp)
            uid = user.get("pk") or user.get("id")
            events.append(Comment(_id(item.get("pk") or item.get("strong_id__")), body, author, now,
                                  posted, author_id=_id(uid) if uid is not None else None))
    events.sort(key=lambda c: c.posted_at or c.received_at)
    # 同じ秒の後着を含める。再受信したIDはセッション内で既存の保存処理が除く。
    return Page(bid, tuple(events), str(max(int(cursor), latest - 1)))


def _http_trace(sending, begin, headers, body, received=None):
    # HTTPX/httpcore HTTP/1.1 のヘッダーと SDK の単一本文をそれぞれ送信直前に検査する。
    async def trace(event, info):
        if event == "http11.send_request_headers.started":
            begin(sending, headers)
        elif event == "http11.send_request_body.started":
            begin(sending, body)
        elif event in ("http11.send_request_headers.complete", "http11.send_request_headers.failed",
                       "http11.send_request_body.complete", "http11.send_request_body.failed"):
            sending.close()
        elif event == "http11.receive_response_headers.complete" and received:
            _, status, _, fields = info["return_value"]
            received(status, httpx.Headers(fields).get("retry-after", "") if status == 429 else "")

    return trace


class _Mobile(Client):
    code_context = None
    two_step = None
    auto_id = False
    login_id = None

    def bloks_apply_login_response(self, result):
        if not self.auto_id:
            return super().bloks_apply_login_response(result)
        # 通常・二段階認証の最終応答だけを採用。事前処理のCookieだけでは本人を確定しない。
        parsed = result if "cookies" in result or "headers" in result else self.bloks_extract_login_response(result)
        if not parsed or not super().bloks_apply_login_response(parsed):
            return False
        user = (parsed.get("login_response") or {}).get("logged_in_user") or {}
        if "username" in user and str(user["username"]).casefold() != self.username.lstrip("@").casefold():
            raise ViewerError("identity_unconfirmed")
        headers = parsed.get("headers") or {}
        ids = [user[key] for key in ("pk", "id", "pk_id") if key in user]
        # CAA内のSet-CookieはSDKが同名の末尾1件に集約する前の値もすべて照合する。
        raw = parsed.get("raw_cookies", "")
        if not isinstance(raw, str):
            raise ViewerError("identity_unconfirmed")
        for name in re.finditer(r"(?<![\w-])ds_user_id\b", raw, re.IGNORECASE):
            # カンマはCookie値の一部になり得るため、数字の接頭辞だけを採用しない。
            value = re.match(r'[ \t]*=[ \t]*("[0-9]+"|[0-9]+)[ \t]*(?=;|\r?\n|\Z)', raw[name.end():])
            if not value:
                raise ViewerError("identity_unconfirmed")
            ids.append(value[1].strip('"'))
        if "ds_user_id" in (cookies := parsed.get("cookies") or {}):
            ids.append(cookies["ds_user_id"])
        if headers.get("IG-Set-Authorization") or headers.get("ig-set-authorization"):
            if "ds_user_id" in self.authorization_data:
                ids.append(self.authorization_data["ds_user_id"])
        if not ids:
            raise ViewerError("identity_unconfirmed")
        self.login_id = _id(ids[0])
        if any(_id(value) != self.login_id for value in ids[1:]):
            raise ViewerError("identity_unconfirmed")
        return True

    async def bloks_caa_resolve_two_step_verification(self, send_result, *args, **kwargs):
        # SDK は空白だけの文字列でも AP 入口へ進む。最初の要求より前に止める。
        context = self.bloks_extract_context_data(send_result, AP_2SV_ENTRYPOINT)
        if not isinstance(context, str) or not context.strip():
            raise ig.TwoFactorRequired()
        outcome = await super().bloks_caa_resolve_two_step_verification(send_result, *args, **kwargs)
        # 継続情報が揃う場合は challenge_code_handler でWeb入力へ移る。
        # APが途中で終了した場合は、SDKの別方式へのフォールバックに進ませない。
        if not outcome.get("logged_in"):
            raise ig.TwoFactorRequired()
        return outcome

    async def bloks_caa_login(self, **kwargs):
        outcome = await super().bloks_caa_login(**kwargs)
        context = outcome.get("two_step_verification_context")
        if not outcome.get("logged_in"):
            # 8桁をバックアップコードと推測するSDKの自動選択を使わない。
            methods = [name for name in ("sms", "totp") if self._login_response_bool(outcome, name + "_two_factor_on")]
            if methods and (not isinstance(context, str) or not context.strip()):
                raise ig.TwoFactorRequired()
            if len(methods) == 1:
                self.two_step = context, methods[0]
        return outcome

    async def submit(self, code):
        context, self.code_context = self.code_context, None
        step, self.two_step = self.two_step, None
        if context:
            result = await self.bloks_ap_two_step_verification_submit_code(context, code, domain=CAA_API_DOMAIN)
        elif step:
            context, method = step
            await self.bloks_two_step_verification_entrypoint(context)
            await self.bloks_two_step_verification_method_picker(context)
            await self.bloks_two_step_verification_select_method(context, selected_method=method)
            result = await self.bloks_two_step_verification_verify_code(context, code, challenge=method)
        else:
            raise ig.TwoFactorRequired()
        return self.bloks_apply_login_response(result)

    async def challenge_code_handler(self, *args, **kwargs):
        # CAA は with_challenge_flow=False でも既定の端末入力を呼ぶ。
        self.code_context = self.bloks_extract_context_data(self.last_json, AP_2SV_CODE_ENTRY_ASYNC)
        raise ig.TwoFactorRequired("Web verification required")

    async def change_password_handler(self, *args, **kwargs):
        raise ig.ChallengeError("Manual confirmation required")

    async def login_flow(self):
        # SDK既定の投稿タイムライン・全フォロー一覧取得を行わない。
        return True

    async def login_legacy(self, *args, **kwargs):
        raise ViewerError("instagram_expired")  # 認証失敗時の別方式への自動切替は禁止


class _Frames:
    """aiograpi の MQTToT transport。受信キュー以外の入力・出力先を持たない。"""

    def __init__(self, packets, charge):
        self.packets = packets
        self.charge = charge
        self.connected = False

    def connect(self):
        with self.charge():
            self.connected = True

    def disconnect(self):
        self.connected = False

    def send(self, packet):
        if not self.connected:
            raise ConnectionError()
        with self.charge():
            pass

    def recv_packet(self):
        if not self.connected:
            raise ConnectionError()
        return self.packets.get_nowait()


class _PushTLS(SocketMQTToTTransport):
    def __init__(self, charge, check=require_live):
        super().__init__("mqtt-mini.facebook.com", timeout=10)
        self.charge = charge
        self.check = check

    def connect(self):
        require_live()
        # 名前解決・TLS応答待ちは台帳の外。接続開始だけを取消と直列化。
        gate = self.charge()
        family, kind, proto, _, address = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)[0]
        with socket.socket(family, kind, proto) as raw:
            raw.setblocking(False)
            with gate:
                require_live()
                try:
                    raw.connect(address)
                except BlockingIOError:
                    pass
            if not select.select([], [raw], [raw], self.timeout)[1] or raw.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                raise ConnectionError()
            raw.settimeout(self.timeout)
            self.check()
            self.sock = self.tls_context.wrap_socket(raw, server_hostname=self.host)

    def send(self, packet):
        require_live()
        previous = self.sock.gettimeout()
        try:
            self.sock.settimeout(1)
            self.check()
            with self.charge():
                require_live()
                super().send(packet)
        finally:
            self.sock.settimeout(previous)

    def ready(self):
        try:
            return self.sock is not None and (self.sock.pending() or select.select([self.sock], [], [], 0)[0])
        except (OSError, ValueError):
            raise ViewerError("instagram_disconnected") from None


class InstagramViewer(LocalViewer):
    """専用サービスへの明示注入のみ。URL、秘密、任意の通信先はWebから受け取らない。"""

    credentials = CREDENTIALS
    charge_at_transport = True

    def __init__(self, *, hosts, expires, maximum=CAPS["api"], poll_seconds=POLL_SECONDS,
                 comment_seconds=COMMENT_SECONDS, heartbeat_seconds=HEARTBEAT_SECONDS,
                 http=None, manifests=None, grant: Grant | AuthGrant | LoginGrant | None = None, web_required=True):
        self.web_required = web_required
        self.viewer_id = None
        self.authenticating = False
        self.cancelled = threading.Event()
        self.shutting_down = False
        self._shutdown_failed = False
        self._shutdown_deadline = math.inf
        self._lifecycle = threading.Lock()
        self._acquiring = None
        self._close_requested = False
        self._closed = False
        self.stopping = lambda: False
        if web_required:
            poll_seconds, comment_seconds, heartbeat_seconds = POLL_SECONDS, COMMENT_SECONDS, HEARTBEAT_SECONDS
        self.grant = grant
        self.normal_login = type(grant) is LoginGrant
        self.fresh = type(grant) is AuthGrant and grant.fresh
        self.reuse = type(grant) is AuthGrant and grant.reuse
        self.sample_stage = "idle"
        self.detail_once = type(grant) is AuthGrant and grant.detail_once
        self.sample_checks = {}
        self._detail_path = None
        self._username = self._password = None
        self.record_once = type(grant) is AuthGrant and grant.record_once
        self.diagnostic = None
        if type(grant) is AuthGrant and grant.diagnose:
            self.diagnostic = dict(stage="none", parsed=False, number=False, matching=False,
                                   approval=False, two_step=False, code=False)
            if self.fresh:
                self.diagnostic.update(approval_check=False, notification_status=False, profile_entry=False,
                                       standard_entry=False, layout_action=False, numeric_label=False, truncated=False)
        self._sample_request = None
        self._sample_sent = False
        self.auth_only = self.normal_login or type(grant) is AuthGrant
        self._attempted = False
        self._verified = False
        self._auth_task = None
        if self.auth_only:
            if not web_required or http is not None or manifests or hosts != {grant.account: None}:
                raise ExternalHeld("認証試験の対象が一致しません")
            self.credentials = {} if self.normal_login or self.fresh or self.reuse else AUTH_CREDENTIALS
            if type(grant) is AuthGrant and grant.manual:
                expires = time.time() + TRIAL_SECONDS
            else:
                expires = min(expires, grant.expires)
        elif grant is not None:
            require_live()
            grant.check()
            if hosts != {grant.account: grant.host_id} or http is not None or manifests:
                raise ExternalHeld("試験対象が一致しません")
            expires = min(expires, grant.expires)
            poll_seconds, comment_seconds, heartbeat_seconds = POLL_SECONDS, COMMENT_SECONDS, HEARTBEAT_SECONDS
            self.credentials = {"instagram_user": ("LIVE_RECORDER_INSTAGRAM_USER", "専用試験・ユーザー名"),
                                "instagram_password": ("LIVE_RECORDER_INSTAGRAM_PASSWORD", "専用試験・パスワード")}
        elif type(http) is not httpx.MockTransport:
            raise ValueError("Instagram 実接続は無効です")
        if len(hosts) != 1:
            raise ValueError("初回試験はホスト1件に限ります")
        for seconds in (comment_seconds, heartbeat_seconds):
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("取得間隔が未確定です")
        super().__init__(hosts=hosts, expires=expires, maximum=maximum, poll_seconds=poll_seconds,
                         lookup=self._observe, read_profile=self._profile, read_page=self._comments)
        self.comment_seconds = comment_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self._http = http
        self._manifests = dict(manifests or {})
        self._challenge_generation = None
        # FBNSのto_threadも試験の所有下に置き、最後の操作が回収してから排他を解放する。
        self._runner = asyncio.Runner(loop_factory=lambda: ServiceSelectorLoop("instagram-sdk", join_on_close=True))
        self._lock = threading.RLock()
        self._depth = 0
        self._client = None
        self._account = None
        self._authenticated = False
        self._owners = {}
        self._heartbeat_due = {}
        self.packets = queue.Queue()
        self._push_account = None
        self._next_connect = self._ping = self._received = 0
        self._profile_due = {}
        self._notified = set()
        self._detail_retry = {}
        self._unsaved_detail = None
        self._watch_reset = threading.Event()
        # 専用SDKは1ホスト。旧通知を捨てる処理とは独立に、見送った新しい開始照合を保持する。
        self.watch_change = None
        self._preflight_following = None
        self._monitoring = False
        self._discovering = False
        self._current = None
        self._retried_bid = None
        self._poll_reserved = False
        self._transport = None

    def bind(self, target, secrets, on_denied, *, engine=None):
        if self.normal_login:
            raise ValueError("通常ログインは監視・録画に接続できません")
        if self.auth_only:
            self.grant.check(target)
        super().bind(target, secrets, on_denied)
        self._engine = engine
        self.target = target
        if self.web_required:
            self.blocked = "instagram_revoked"
            return
        self.acquire()

    def bind_login(self, target, username, password, stopping):
        if not self.normal_login:
            raise ExternalHeld("通常ログインの許可がありません")
        self.grant.check(target)
        self.target, self.stopping = target, stopping
        self._engine = None
        self._username, self._password = username, password
        self.blocked = "instagram_revoked"

    @contextmanager
    def _operation(self):
        # 取得・認証・監視・コメントが停止期限を越えたら最外の操作が回収する。
        outermost = False
        try:
            with self._lock:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                    outermost = self._depth == 0
        finally:
            # ロック解放の直前に届いた停止も拾う。close 側との二重解放は防ぐ。
            if self._close_requested and outermost:
                with self._lock:
                    self._close_locked()

    def acquire(self, *, mono_limit=math.inf):
        with self._operation():
            self._require_running()
            try:
                return self._acquire(mono_limit)
            finally:
                with self._lifecycle:
                    if self._acquiring:
                        self._acquiring.begin_shutdown(self._shutdown_deadline)
                    self._acquiring = None

    def _require_running(self):
        if self.cancelled.is_set() or self.stopping():
            raise ExternalHeld("試験許可が取り消されました")

    def _register_acquiring(self, trial):
        # イベントループからはこの短い排他だけで、公開前の許可も直ちに閉じられる。
        with self._lifecycle:
            self._acquiring = trial
            if self.cancelled.is_set() or self.stopping():
                trial.begin_shutdown(self._shutdown_deadline)
                raise ExternalHeld("試験許可が取り消されました")

    def _acquire(self, mono_limit):
        target = self.target
        target.check_owner()
        if self.normal_login:
            self.grant.check(target)
            control = target.control
        elif self.grant:
            control = shared_control(target, self.grant) if self.auth_only else shared_control(target)
        else:
            control = target.control / "instagram-replay"
            control.mkdir(exist_ok=True)
        scope = self.grant.scope if self.grant else f"offline/{self.viewer_id}/{next(iter(self.hosts.values()))}"
        self._watch_epoch = self._read_watch_epoch()
        trial = Trial.acquire(control, self.expires, mono_limit=mono_limit, scope=scope, watch_epoch=self._watch_epoch,
                              on_acquiring=self._register_acquiring,
                              login=(self.grant, target) if self.normal_login else None)
        try:
            self._require_running()
            if type(self.grant) is AuthGrant:
                trial.consume_auth_attempt()
            budget = Budget(trial.path)
            next_connect = time.monotonic() + trial.interval_remaining("fbns")
            with self._lifecycle:
                self._require_running()
                self.trial = trial
                self._acquiring = None
        except BaseException:
            trial.release()
            raise
        self.expires = trial.expires
        self.budget = budget
        self._next_connect = next_connect
        self._detail_retry.clear()
        self._unsaved_detail = None
        if trial.pending_detail:
            account = next(iter(self.hosts))
            self._detail_retry[account] = trial.pending_detail
            self._notified.add(trial.pending_detail[0])
        return trial

    def begin_shutdown(self, deadline):
        with self._lifecycle:
            self.shutting_down = True
            self.cancelled.set()
            if task := self._auth_task:
                task.get_loop().call_soon_threadsafe(task.cancel)
            self._shutdown_deadline = min(self._shutdown_deadline, deadline)
            if trial := self._acquiring or self.trial:
                trial.begin_shutdown(self._shutdown_deadline)

    def suspend(self, *, shutdown=False):
        if shutdown:
            self.begin_shutdown(self._shutdown_deadline)
        else:
            self.cancelled.set()
        if (trial := self.trial) and not (shutdown and self._shutdown_failed):
            try:
                trial.suspend()
            except LedgerUnavailable:
                if not shutdown:
                    raise
                # _wire は取得失敗時にも共有許可を閉じる。ほかのワーカーの回収は続ける。
                self._shutdown_failed = True
                logging.getLogger("live_recorder_windows").error("Instagram shutdown: send mutex unavailable")

    def _check_operation(self):
        if self.cancelled.is_set() or self.stopping():
            raise ViewerError("instagram_revoked")
        if self._current and not self._current():
            raise ViewerError("instagram_unknown")

    def _require_auth(self):
        if (not self.auth_only or not self.authenticating or not self._attempted
                or (self._authenticated and not (self.record_once and self._sample_request))):
            require_live()
        self.grant.check(self.target)
        if self.reuse:
            if (not self._authenticated or not self._sample_request or not self._client or not self.viewer_id
                    or str(self._client.user_id) != self.viewer_id or not self.web_cookies_ready()
                    or self._account != self.grant.account or self._account not in self.auth_targets()):
                raise ExternalHeld("保存済みセッションの照会条件が一致しません")
            return
        if self.normal_login:
            if not self._client or self._client.username != self._username or self._account != self.grant.account:
                raise ExternalHeld("ログイン対象が変わりました")
            return
        login = self._username if self.fresh else self.secrets.stored.get(self.credentials["instagram_user"][0], "").strip()
        if (not login or not self._client or self._client.username != login
                or self._account != self.grant.account or self._account not in self.auth_targets()):
            raise ExternalHeld("認証対象が変わりました")

    def _charge(self, kind="api", interval=None, bid=None):
        self._check_operation()
        if self.authenticating:
            self.trial.check()
        else:
            self._check(self._account)
        if self.auth_only:
            if kind != "api" or bid is not None:
                raise ExternalHeld("実認証の対象外です")
            self._require_auth()
        elif self.grant:
            self.grant.check()
            require_live()
        generation = self.trial.generation
        self.trial.charge(kind, limit=self.maximum if kind == "api" else None, interval=interval, bid=bid)
        return self._sending(generation, bid, interval, notification=kind == "fbns", auth_headers=self.auth_only)

    def _require_following(self):
        self._expire_profile(self._account)
        if self.watch.following.get(self._account) is not True:
            raise ViewerError("instagram_follow_unknown")

    @contextmanager
    def _sending(self, generation, bid, interval, *, notification=False, auth_headers=False):
        def validate():
            self._check_operation()
            if not self.authenticating:
                self._check(self._account)
            if self.auth_only:
                self._require_auth()
            elif self.grant:
                self.grant.check()
                require_live()

        retry = bid and self._detail_retry.get(self._account, (None,))[0] == bid

        def check_follow():
            if bid and self._preflight_following is not None:
                self.check_relationship(self._account, self._preflight_following)
            if retry or (notification and not self.authenticating) or (bid and self._discovering and not self._poll_reserved):
                self._require_following()
            elif bid and self._monitoring:
                # 個別確認でも試験対象確定後は固定IDを使う。通知の再照合とは区別する。
                self._expire_profile(self._account)
                if self.watch.following.get(self._account) is not False:
                    raise ViewerError("instagram_follow_unknown")

        with self.trial.sending(generation, bid, interval, validate=validate, retry=retry, check_follow=check_follow,
                                check_current=self._check_operation, auth_headers=auth_headers):
            if bid:
                self._notice_handled = True
            if retry:
                self._detail_retry.pop(self._account, None)
                self._retried_bid = bid
            yield

    async def _dispatch(self, request, gate, discovery, received):
        generation = self.generation

        def begin(sending, boundary):
            sending.enter_context(boundary)
            # 主台帳・送信排他・設定照合を待つ間にも証拠は失効する。
            # 枠の追加取得はここで行わず、次の単発操作で改めて予約する。
            if discovery:
                self._expire_profile(self._account)
                if (self._monitoring and self._account not in self.watch.following
                        or not self._poll_reserved and self.watch.following.get(self._account) is not True):
                    raise ViewerError("instagram_follow_unknown")
            elif request.url.path in (API + "push/register/", API + "feed/reels_tray/"):
                self._require_following()

        with ExitStack() as sending:
            if not self.grant:
                # 同期の架空応答が保留されても、トランスポート受理後は取消可能。
                def accepted(req):
                    sending.close()
                    return self._http.handler(req)

                begin(sending, gate)
                return await httpx.MockTransport(accepted).handle_async_request(request)

            match = None if self.record_once else re.match(r"/api/v1/live/([0-9]+)/", request.url.path)
            body = self._sending(generation, match[1] if match else None, None)
            request.extensions["trace"] = _http_trace(sending, begin, gate, body, received)
            self._require_auth()
            return await self._http.handle_async_request(request)

    async def _send(self, request):
        url = request.url
        host, path = url.host, url.path
        if url.scheme != "https" or url.port or url.userinfo or url.fragment or b"%" in url.raw_path.split(b"?")[0]:
            raise ViewerError("instagram_restricted")
        sample = self.record_once and self._authenticated
        if self.reuse and not sample:
            raise ViewerError("instagram_restricted")
        if sample:
            self._require_auth()
            expected, uid = self._sample_request
            if self.sample_stage == "detail" and (not self.detail_once or expected != self._detail_path or uid):
                raise ViewerError("instagram_restricted")
            allowed = (not self._sample_sent and request.method == "GET" and host == MOBILE
                       and request.headers.get("host") == MOBILE and path == API + expected
                       and (not uid or url.params.get_list("target_user_id") == [uid]))
            self._sample_sent = True
        elif self.auth_only:
            self._require_auth()
            allowed = (host in {MOBILE, "b.i.instagram.com"} and request.headers.get("host") == host
                       and request.method == "POST" and AUTH_PATH.fullmatch(path)
                       and ("/bloks/" not in path or path.split("com.bloks.www.", 1)[1].rstrip("/") in LOGIN_ACTIONS))
        elif not self._authenticated:
            allowed = host in {MOBILE, "b.i.instagram.com"} and request.method == "POST" and AUTH_PATH.fullmatch(path)
        elif host == MOBILE:
            allowed = (request.method == "GET" and READ_PATH.fullmatch(path)) or (
                request.method == "POST" and path in {API + "push/register/", API + "feed/reels_tray/"})
        else:
            allowed = host == WEB and (
                (request.method == "GET" and re.fullmatch(r"/api/v1/live/[0-9]+/get_comment/", path))
                or (request.method == "POST" and re.fullmatch(r"/api/v1/live/[0-9]+/heartbeat_and_get_viewer_count/", path)))
        if not allowed:
            raise ViewerError("instagram_restricted")
        self._check_operation()
        interval = None
        discovery = not sample and (path == API + "live/web_info/" or path.startswith(API + "feed/user/"))
        if discovery:
            self._expire_profile(self._account)
            if self._monitoring and self._account not in self.watch.following:
                raise ViewerError("instagram_follow_unknown")
            if not self._poll_reserved and self.watch.following.get(self._account) is not True:
                # ストーリーは同じ個別確認の続き。最初の応答待ちで失効したときは、
                # この途中から対象別の予約を作って照会を続けない。
                if path != API + "live/web_info/":
                    raise ViewerError("instagram_follow_unknown")
                self._reserve(self._account, monitoring=self._monitoring, discovery=True)
        if sample:
            kind = "detail" if self.sample_stage == "detail" else "poll" if uid else "profile"
            interval = ("sample:" + kind, POLL_SECONDS)
        elif host == WEB:
            if path.endswith("/get_comment/"):
                interval = ("comment", self.comment_seconds)
            else:
                interval = ("heartbeat", self.heartbeat_seconds)
        elif path.startswith(API + "users/"):
            interval = ("profile:" + self.hosts[self._account], POLL_SECONDS)
        elif self._poll_reserved and (path == API + "live/web_info/" or re.fullmatch(r"/api/v1/live/[0-9]+/info/", path)):
            interval = ("poll:" + self.hosts[self._account], self.watch.poll_seconds)
        # 詳細は対象照合中のAPI要求。媒体枠の配信ID確定は詳細の検査後だけ。
        match = None if sample else re.match(r"/api/v1/live/([0-9]+)/", path)
        gate = self._charge(interval=interval, bid=match[1] if match else None)
        if self.grant:
            self._require_auth()
            if self._http is None:
                self._http = httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)
            request.extensions["timeout"] = {"connect": 10.0, "read": 10.0, "write": 1.0, "pool": 10.0}
        # SDKの private_request は408・途中切断で同じPOSTも再送する。
        # 送信結果不明の認証と、アプリで再照合を管理する詳細取得をSDKに再試行させない。
        with self.trial.response_headers(self.trial.started, reauth=self.web_required) as received:
            try:
                response = await self._dispatch(request, gate, discovery, received)
            except httpx.HTTPError:
                if self.detail_once:
                    self._sample_check(result="transport")
                raise ViewerError("instagram_unknown") from None
            denial = received(response.status_code, response.headers.get("retry-after", ""))
            if self.detail_once:
                self._sample_check(http=response.status_code, result="body" if response.is_success else "http")
            if self.diagnostic is not None:
                self.diagnostic = _auth_signals(path, None, self.diagnostic)
            if response.status_code == 429:
                await response.aclose()
                raise ViewerError(denial.reason, denial.delay)
            if response.is_redirect:
                await response.aclose()
                self._deny_request("instagram_restricted")
            if denial:
                try:
                    await response.aread()
                    data = response.json()
                    if self.diagnostic is not None:
                        self.diagnostic = _auth_signals(path, data, self.diagnostic)
                    denial.reason = denial_reason(data) or denial.reason
                    if denial.reason == "rate_limited_429":
                        denial.delay = retry_delay(response.headers.get("retry-after", ""))
                except (ValueError, httpx.HTTPError):
                    data = None
                finally:
                    await response.aclose()
        if denial:
            if denial.reason == "instagram_expired":
                if self.authenticating and _challenge_required(data):
                    raise ig.ChallengeRequired()
                if self.web_required:
                    self.blocked = denial.reason
                    self.invalidate_login()
            raise ViewerError(denial.reason, denial.delay)
        continuation = {
            API + "bloks/async_action/" + AP_2SV_ENTRYPOINT + "/": AP_2SV_CODE_ENTRY,
            API + "bloks/apps/" + AP_2SV_CODE_ENTRY + "/": AP_2SV_CODE_ENTRY_ASYNC,
        }.get(path) if self.authenticating else None
        try:
            await response.aread()
        except httpx.HTTPError:
            await response.aclose()
            if continuation:
                raise ig.TwoFactorRequired() from None
            raise ViewerError("instagram_unknown") from None
        try:
            data = response.json()
        except ValueError:
            data = None
        if self.diagnostic is not None:
            self.diagnostic = _auth_signals(path, data, self.diagnostic)
        if self.detail_once and response.is_success:
            result = "format"
            if isinstance(data, dict):
                result = "denied" if denial_reason(data) else "sdk" if data.get("status") == "ok" else "status"
            self._sample_check(result=result)
        if isinstance(data, dict):
            try:
                _check_denial(data)
            except ViewerError as exc:
                if exc.reason == "rate_limited_429":
                    exc.retry_after = retry_delay(response.headers.get("retry-after", ""))
                    self.trial.rate_limited(exc.retry_after)
                    raise
                if self.authenticating and exc.reason == "instagram_expired" and _challenge_required(data):
                    raise ig.ChallengeRequired() from None
                self._deny_request(exc.reason)
            if (self.authenticating and (not response.is_success or data.get("status") == "fail")
                    and (any(self._client._login_response_bool(data, key)
                             for key in ("sms_two_factor_on", "totp_two_factor_on"))
                         or any(marker in self._client._bloks_all_text(data)
                                for marker in (AP_2SV_ENTRYPOINT, AP_2SV_CODE_ENTRY, AP_2SV_CODE_ENTRY_ASYNC)))):
                # エラー応答は SDK が CAA の継続情報を取り出す前に例外にする。
                raise ig.TwoFactorRequired()
        if continuation:
            if not response.is_success or not isinstance(data, dict) or data.get("status") == "fail":
                raise ig.TwoFactorRequired()
            context = self._client.bloks_extract_context_data(data, continuation)
            if not isinstance(context, str) or not context.strip():
                raise ig.TwoFactorRequired()
        if response.status_code >= 500 or response.status_code == 408 or ((sample or host == WEB) and not response.is_success):
            raise ViewerError("instagram_unknown")
        self._confirm_response()
        self._check_operation()
        return response

    def _confirm_response(self):
        # 再照合は送信時に消費済み。応答を保持し、台帳の復帰だけを待つ。
        # 初回失敗には従来どおり30秒の予約を使う。取消時にSDKの排他は不要。
        while True:
            try:
                self.trial.check()
                return
            except LedgerUnavailable:
                if not self._retried_bid or not self._current:
                    raise
                self._check_operation()
                self._check(self._account)
                self.trial.ensure_permitted()
                if time.monotonic() >= self.trial.until_mono:
                    raise
                self.cancelled.wait(0.25)
                self._check_operation()

    def _deny_request(self, reason):
        if reason == "instagram_expired" and self.web_required:
            self.trial.expire_media()
            self.blocked = reason
            self.invalidate_login()
        else:
            self.trial.restrict(self.trial.started, require_commit=False)
        raise ViewerError(reason)

    async def _mobile_client(self, settings=None):
        silent = logging.Logger("instagram-private")
        silent.disabled = True
        client = self._client = _Mobile(logger=silent, private_transport="requests", public_transport="requests",
                                        request_timeout=0, push_disabled=False, settings=settings or {})
        client.request_logger = silent
        client.auto_id = self.auth_only
        client.with_challenge_flow = False
        for session in (client.private, client.public, client.graphql):
            await session._client.aclose()
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(self._send),
                                                 follow_redirects=False, trust_env=False)
        return client

    async def _restore_sample(self):
        from .instagram_login import apply_session, check_session

        self.sample_stage = "session"
        self._check_operation()
        self.grant.check(self.target)
        if (not self.reuse or self.secrets.path != self.target.root / ".env"
                or self.grant.account not in self.auth_targets()):
            raise ExternalHeld("専用セッションの対象が一致しません")
        settings = json.loads(self.secrets.instagram_session(trial=True))
        check_session(settings)
        # 保存済みの端末鍵は通信経路を固定した後にだけ復元する。
        initial = {k: v for k, v in settings.items() if k != "usdid"}
        client = await self._mobile_client(initial)
        apply_session(client, settings)
        self.viewer_id = _id(settings["cookies"]["ds_user_id"])
        self._authenticated = True

    async def _login(self):
        self._check_operation()
        if self.reuse:
            raise ViewerError("instagram_restricted")
        if self._authenticated:
            return
        if self._client is not None:
            raise ViewerError("instagram_expired")
        client = await self._mobile_client()
        try:
            transient = self.normal_login or self.fresh
            login = self._username if transient else self.secrets.stored[self.credentials["instagram_user"][0]]
            if self.grant and not self.auth_only and login != self.grant.login:
                raise ViewerError("instagram_unset")
            password = self._password if transient else self.secrets.stored[self.credentials["instagram_password"][0]]
            self._check_operation()
            ok = await client.login(login, password)
            self.trial.check()
            self._accept_login(ok)
        finally:
            client.password = None
            if self.normal_login or self.fresh:
                self._password = None

    def _accept_login(self, ok):
        if self.auth_only:
            if not ok or not self._client.login_id:
                raise ViewerError("identity_unconfirmed")
            viewer_id = self._client.login_id
            auth = self._client.authorization_data
            if "ds_user_id" in auth and _id(auth["ds_user_id"]) != viewer_id:
                raise ViewerError("identity_unconfirmed")
            # 辞書化するとドメインやパスが異なる同名Cookieの矛盾を見落とす。
            for cookie in self._client.private.cookies:
                if cookie.name == "ds_user_id" and _id(cookie.value) != viewer_id:
                    raise ViewerError("identity_unconfirmed")
            if self._client.user_id is not None and _id(self._client.user_id) != viewer_id:
                raise ViewerError("identity_unconfirmed")
            self.viewer_id = viewer_id
        else:
            expected = self.grant.viewer_id if self.grant else self.viewer_id
            if not ok or not self._client.user_id or (expected and str(self._client.user_id) != expected):
                raise ViewerError("instagram_expired")
        self._authenticated = True

    def web_cookies_ready(self):
        cookies = self._client.private.cookies_dict()
        expected = self.viewer_id if self.auth_only else str(self._client.user_id)
        return bool(cookies.get("sessionid") and cookies.get("csrftoken")
                    and expected == cookies.get("ds_user_id"))

    def login_settings(self):
        if (not self.normal_login and self.diagnostic is None) or not self._authenticated or not self.web_cookies_ready():
            raise ExternalHeld("保存可能なセッションがありません")
        self._require_running()
        self.trial.check()
        self.grant.check(self.target)
        settings = self._client.get_settings()
        # SDK全体の設定、FBNS、通信設定、パスワード、確認コードは保存しない。
        values = {k: settings[k] for k in ("uuids", "mid", "device_settings", "user_agent", "usdid") if k in settings}
        values["cookies"] = {k: settings["cookies"][k] for k in ("sessionid", "csrftoken", "ds_user_id")}
        values["authorization_data"] = {k: v for k, v in settings["authorization_data"].items()
                                        if k in {"ds_user_id", "sessionid", "should_use_header_over_cookies"}}
        return values

    async def _authenticate_once(self, code):
        # 読取ごとのtimeoutだけでは、少量ずつ続く応答を期限内に回収できない。
        with self._lifecycle:
            self._require_running()
            self._auth_task = asyncio.current_task()
        try:
            remaining = min(self.trial.until_mono - time.monotonic(), self.expires - time.time())
            if remaining <= 0:
                raise ViewerError("instagram_revoked")
            async with asyncio.timeout(remaining):
                if code:
                    return await self._client.submit(code)
                return await self._login()
        except (TimeoutError, asyncio.CancelledError):
            raise ViewerError("instagram_revoked") from None
        finally:
            with self._lifecycle:
                self._auth_task = None

    def _sample_check(self, **fields):
        # WebにはHTTP結果と固定分類だけを返す。応答の値、識別子、URL、例外本文は渡さない。
        stage = self.sample_stage
        self.sample_checks = {**self.sample_checks, stage: {**self.sample_checks.get(stage, {}), **fields}}

    @staticmethod
    def _sample_access(data, owner):
        # キー・分類は固定値のみ。数値の0/1はJSONの真偽値と区別する。
        def classify(key, value):
            if key in ("visibility", "broadcast_visibility", "audience"):
                if value == "public":
                    return "public"
                if value in ("private", "limited", "close_friends", "subscribers", "followers"):
                    return "restricted"
                if value == "shown":
                    return "shown_unknown"
            elif type(value) is bool:
                if key == "is_public":
                    return "public" if value else "restricted"
                return "restricted" if value else "clear"
            if value is None:
                return "null"
            if type(value) is int and value in (0, 1):
                return "one" if value else "zero"
            return "text" if isinstance(value, str) else "other"

        keys = ("is_close_friends_only", "internal_only", "is_private", "is_subscriber_only", "is_exclusive",
                "visibility", "broadcast_visibility", "audience", "is_public")
        access = {key: classify(key, data[key]) for key in keys if key in data}
        if "is_private" in owner:
            access["owner_private"] = classify("owner_private", owner["is_private"])
        return access

    def _sample_info(self, data, uid, expected=None):
        self._sample_check(result="format")
        if "broadcast" in data:
            if (not isinstance(data["broadcast"], dict)
                    or any(k not in {"status", "broadcast"} for k in data)):
                raise ViewerError("instagram_unknown")
            data = data["broadcast"]
            _check_denial(data)
            if data.get("status", "ok") != "ok":
                raise ViewerError("instagram_unknown")
        status = data.get("broadcast_status")
        state = "active" if status == "active" else "live" if status == "live" else "unknown"
        self._sample_check(live=state, owner=isinstance(data.get("broadcast_owner"), dict),
                           manifest=bool(data.get("dash_abr_playback_url")), visibility="visibility" in data)
        if status in ("ended", "stopped", "hard_stop", "not_live", "offline"):
            self._sample_check(result="ended")
            return None
        self._sample_check(result="broadcast_id")
        bid = _id(data.get("id"))
        if expected and expected != bid:
            raise ViewerError("identity_unconfirmed")
        self._sample_check(result="owner")
        owner = data.get("broadcast_owner")
        if not isinstance(owner, dict) or _id(owner.get("pk")) != uid:
            raise ViewerError("identity_unconfirmed")
        if "username" in owner and str(owner["username"]).casefold() != self.grant.account:
            raise ViewerError("identity_unconfirmed")
        access = self._sample_access(data, owner)
        if self.grant.visibility_once:
            self._sample_check(access=access)
        # visibility の整数0には公開・限定の意味を割り当てない。
        numeric = access.get("visibility") == "zero"
        if any(value not in ("public", "clear") for key, value in access.items()
               if not (numeric and key == "visibility")):
            self._sample_check(result="restricted")
            raise ViewerError("instagram_restricted")
        explicit = access.get("is_public") == "public" or access.get("broadcast_visibility") == "public"
        need_public = numeric and not (access.get("internal_only") == "clear" and explicit)
        if need_public and not (self.grant.public_once and access.get("internal_only") == "clear"
                                and state in ("active", "live")):
            self._sample_check(result="unconfirmed", missing=["public"])
            raise ViewerError("instagram_unknown")
        self._sample_check(result="live_state")
        if status is not None and state == "unknown":
            raise ViewerError("instagram_unknown")
        url = data.get("dash_abr_playback_url")
        if url:
            from .instagram_trial import check_media_url

            self._sample_check(result="cdn")
            check_media_url(url, (urlsplit(url).hostname,))
        missing = []
        if not status:
            missing.append("live_state")
        if "username" not in owner or "is_private" not in owner:
            missing.append("owner")
        if need_public or not any(key in data for key in ("visibility", "broadcast_visibility", "is_public")):
            missing.append("public")
        if not url:
            missing.append("manifest")
        if missing:
            self._sample_check(result="incomplete", missing=missing)
            if expected:
                raise ViewerError("instagram_detail_unavailable")
            return bid, None
        self._sample_check(result="verified")
        return bid, url

    async def _sample_lookup(self):
        async def read(path, uid=None):
            if self.detail_once:
                self._sample_check(result="request")
            self._sample_request = (path, uid)
            self._sample_sent = False
            try:
                return await self._get(path, {"target_user_id": uid} if uid else None)
            finally:
                self._sample_request = None

        with self._lifecycle:
            self._require_running()
            self._auth_task = asyncio.current_task()
        try:
            async with asyncio.timeout(min(20, self.trial.until_mono - time.monotonic())):
                account = self.grant.account
                self.sample_stage = "profile"
                profile = await read(f"users/{account}/usernameinfo/")
                if self.detail_once:
                    self._sample_check(result="profile")
                user = profile["user"]
                if user["username"].casefold() != account or user["is_private"] is not False:
                    raise ViewerError("identity_unconfirmed")
                uid = _id(user["pk"])
                if self.detail_once:
                    self._sample_check(result="verified")
                self.sample_stage = "broadcast"
                data = await read("live/web_info/", uid)
                if self.detail_once:
                    pair = self._sample_info(data, uid)
                    if not pair or pair[1]:
                        return pair
                    bid = pair[0]
                    self.sample_stage = "detail"
                    self._detail_path = f"live/{bid}/info/"
                    detail = await read(self._detail_path)
                    return self._sample_info(detail, uid, expected=bid)
                if data.get("broadcast_status") in {"ended", "stopped", "not_live", "offline"}:
                    return None
                owner = data["broadcast_owner"]
                if (data["broadcast_status"] != "live" or data["visibility"] != "public"
                        or data.get("is_close_friends_only") or owner["is_private"] is not False
                        or owner["username"].casefold() != account or _id(owner["pk"]) != uid):
                    raise ViewerError("identity_unconfirmed")
                return _id(data["id"]), data["dash_abr_playback_url"]
        except asyncio.CancelledError:
            raise ViewerError("instagram_revoked") from None
        finally:
            with self._lifecycle:
                self._auth_task = None

    def authenticate_fresh(self, username, password):
        with self._operation():
            if not self.fresh or self._attempted or self.cancelled.is_set():
                return "stopped"
            self._username, self._password = username, password
            try:
                return self.authenticate("")
            finally:
                self._password = None

    def authenticate(self, code):
        # CAAのコード入力だけは同じチャレンジを一度だけ継続する。
        with self._operation():
            if self.trial is None or self.cancelled.is_set() or self.stopping():
                return "stopped"
            if self.auth_only:
                if code:
                    if not self._attempted or self._verified:
                        return "stopped"
                    self._verified = True
                elif self._attempted:
                    return "stopped"
                else:
                    self._attempted = True
            try:
                self.trial.check()
            except ReauthRequired:
                if self.auth_only:
                    return "stopped"
                self.blocked = "instagram_expired"
                self.trial.rotate()
            self._account = next(iter(self.hosts))
            self.authenticating = True
            try:
                self._check_operation()
                if self.reuse:
                    if code:
                        return "stopped"
                    self._runner.run(self._restore_sample())
                elif code:
                    if not self._client or self._challenge_generation != self.trial.generation:
                        return "reauth"
                    ok = self._runner.run(self._authenticate_once(code) if self.auth_only else self._client.submit(code))
                    self.trial.check()
                    self._accept_login(ok)
                else:
                    self._reset_client()
                    self._check_operation()
                    self._runner.run(self._authenticate_once("") if self.auth_only else self._login())
                self.trial.check()
                self._check_operation()
                if self.record_once and self.web_cookies_ready():
                    pair = self._runner.run(self._sample_lookup())
                    if self.reuse and (not self.web_cookies_ready() or str(self._client.user_id) != self.viewer_id):
                        return "stopped"
                    if not pair:
                        return "sample_offline"
                    self._require_running()
                    self.grant.check(self.target)
                    if self.grant.account not in self.auth_targets():
                        return "stopped"
                    self.sample_stage = "recording"
                    return self.save_sample(*pair)
                if self.reuse:
                    return "stopped"
                if self.auth_only:
                    return "authenticated" if self.web_cookies_ready() else "cookies_missing"
                return "active"
            except ig.TwoFactorRequired:
                if not self.reuse and not code and (self._client.code_context or self._client.two_step):
                    self.trial.check()
                    self._challenge_generation = self.trial.generation
                    return "two_factor"
                return "reauth"
            except (ig.ChallengeError, ig.CheckpointRequired):
                # SDK が本文から追加承認と判定した場合にも、画面に返す前に
                # 旧世代を停止する。401/403 で確定済みの停止・制限は上書きしない。
                self.trial.expire_media()
                return "challenge"
            except LedgerUnavailable:
                raise
            except ig.ClientError as exc:
                reason = _sdk_reason(exc)
                if reason == "instagram_expired":
                    return "reauth"
                if reason == "rate_limited_429":
                    self.trial.rate_limited(60)
                else:
                    self.trial.stop()
                return "stopped"
            except ViewerError as exc:
                if exc.reason == "instagram_expired":
                    return "reauth"
                if not self.shutting_down and not self.stopping():
                    self.trial.stop()
                return "stopped"
            except Exception:
                if not self.shutting_down and not self.stopping():
                    self.trial.stop()
                return "stopped"
            finally:
                if self._client:
                    # SDKの応答は送信済み確認コードを含むリクエストを参照する。
                    self._client.last_response = None
                    self._client.last_json = {}
                    if code:
                        self._challenge_generation = None
                self.authenticating = False
                self._account = None

    def activate_login(self, account):
        if self.auth_only:
            raise ExternalHeld("認証試験では監視を開始できません")
        # 許可の版を照合した親だけが監視を再開できる。
        with self._operation():
            self._require_running()
            self._next_connect = time.monotonic() + self.trial.interval_remaining("fbns")
            with self._lifecycle:
                self._require_running()
                self.blocked = None
                self.notifications.put(("changed", account))

    def invalidate_login(self):
        self._authenticated = False
        if self.auth_only:
            self.viewer_id = None
        self.watch_change = None
        self._challenge_generation = None
        if self._client:
            self._client.code_context = None
            self._client.two_step = None
        self.watch.pending.clear()
        self.pending_starts.clear()
        self._retry_live = None
        self._notified.clear()

    def discard_login(self):
        with self._operation():
            self._reset_client()

    def _reset_client(self):
        if self._client:
            if not self.auth_only:
                self._defer()
            self._runner.run(self._disconnect())
            for session in (self._client.private, self._client.public, self._client.graphql):
                self._runner.run(session._client.aclose())
        self._client = None
        self.invalidate_login()
        self._push_account = None
        self.watch.following.clear()
        self._profile_due.clear()

    def _run(self, account, operation, *args):
        # SDK のセッション・最終応答は共有されるため、録画と監視からの操作も直列化。
        with self._operation():
            self._check(account)
            self._account = account
            try:
                self._runner.run(self._login())
                result = self._runner.run(operation(*args))
                self._confirm_response()
                self._check(account)
                return result
            except (ViewerError, ExternalHeld):
                raise
            except ig.ClientError as exc:
                reason = _sdk_reason(exc)
                if reason in ("instagram_expired", "instagram_restricted"):
                    self._deny_request(reason)
                if reason == "rate_limited_429":
                    self.trial.rate_limited(60)
                raise ViewerError(reason) from None
            except Exception:
                raise ViewerError("instagram_unknown") from None
            finally:
                self._account = None

    async def _get(self, endpoint, params=None):
        return _result(await self._client.private_request(endpoint, params=params))

    def relationship(self, account):
        # 台帳の取引中からも参照する。SDK排他を逆順に取らず、更新中は不明とする。
        relation = self.watch.following.get(account)
        return relation if self._profile_due.get(account, math.inf) > time.monotonic() else None

    def _expire_profile(self, account):
        if self._profile_due.get(account, math.inf) <= time.monotonic():
            self.watch.following.pop(account, None)

    def _reserve(self, account, *, monitoring=False, discovery=False):
        if (discovery and self.trial and account in self.hosts and self.watch.following.get(account) is not True
                and self.trial.interval_remaining("poll:" + self.hosts[account])):
            raise ExternalHeld("次の個別確認まで待機中です", transient=True)
        super()._reserve(account, monitoring=monitoring, discovery=discovery)
        if discovery and self.watch.following.get(account) is not True:
            self._poll_reserved = True

    def resolve(self, account, *, monitoring=False, expected_id=None, current=None):
        # 一つのSDK操作として関係確認、個別枠予約、詳細照合まで直列化。
        with self._operation():
            try:
                self._apply_watch_reset()
            except LedgerUnavailable:
                if not monitoring:
                    raise
                # 旧予約の破棄が完了するまで送信せず、監視の既存タイマーに開始照合を返す。
                return ProbeResult("UNKNOWN", reason="instagram_unknown", budget_wait=True), None
            self._expire_profile(account)
            self._current = current
            self._monitoring = monitoring
            self._discovering = expected_id is None
            self._retried_bid = None
            self._poll_reserved = False
            try:
                probe, live = super().resolve(account, monitoring=monitoring, expected_id=expected_id, current=current)
                if live is not None and expected_id is None and self._retried_bid == live.broadcast_id:
                    self._retry_live = (probe.broadcast, live, self.generation)
                return probe, live
            finally:
                self._monitoring = False
                self._discovering = False
                self._poll_reserved = False
                self._current = None
                self._retried_bid = None

    def _profile(self, account):
        uid = _id(self.hosts[account])
        self.watch.following.pop(account, None)
        remaining = self.trial.interval_remaining("profile:" + uid)
        if remaining and account in self._detail_retry:
            evidence = self.trial.restored_following()
            if evidence and evidence[0] > time.monotonic():
                self._profile_due[account] = min(evidence[0], time.monotonic() + remaining)
                return {"pk": uid, "username": account, "followed_by_viewer": True}
        if remaining:
            self._profile_due[account] = time.monotonic() + remaining
            raise ViewerError("instagram_follow_unknown")
        if account not in self.watch.following and self._profile_due.get(account, 0) > time.monotonic():
            raise ViewerError("instagram_follow_unknown")
        self.trial.following(False)
        try:
            data = self._run(account, self._get, f"users/{uid}/info/")
        finally:
            self._profile_due[account] = time.monotonic() + POLL_SECONDS
        user = data["user"]
        if _id(user.get("pk") or user.get("id")) != uid or str(user.get("username", "")).lower() != account:
            raise ViewerError("identity_unconfirmed")
        if user.get("is_private") is True:
            raise ViewerError("instagram_restricted")
        if "friendship_status" not in user and "followed_by_viewer" not in user:
            relation = self._run(account, self._get, f"friendships/show/{uid}/")
            user = {**user, "friendship_status": relation}
        # 台帳保存が成功するまでは、録画スレッドへ更新途中の関係を公開しない。
        relation = self.watch.read_relationship(account, user)
        if relation is True:
            self.trial.following(True)
        elif relation is False:
            self._discard_notices(account)
        if relation is not None and (pending := self.pending_starts.get(account)) and pending[3] != relation:
            # 未確認の間だけ旧方式の予約を維持。次の個別確認時刻は監視側で守る。
            self.pending_starts.pop(account, None)
        return user

    def watch_changed(self, account, started):
        # Web変更が連続したら最新の通知だけを処理し、未処理の開始要求は引き継ぐ。
        generation = self.generation
        if account not in self.hosts or not generation:
            return
        previous = self.current_change(account)
        change = InstagramWatchChange(account, self.hosts[account], generation, started or bool(previous and previous.start))
        self.watch_change = change
        self.notifications.put(("changed", change))

    def current_change(self, account):
        change = self.watch_change
        if (change and change.account == account and change.host_id == self.hosts.get(account)
                and change.generation == self.generation):
            return change
        return None

    def release_recording(self, item, reason):
        # 録画側から監視・SDKの排他を待たず、解放後の照合だけを監視へ返す。
        if reason in {"shutdown", "restricted"} or not self.still_current(item.initial_broadcast, item.instagram_generation):
            return
        # 見送った新しい開始は旧録画の成否に依存しない。終了未確認でも同じ扱い。
        change = self.current_change(item.account)
        previous = None
        if not (change and change.deferred):
            if reason == "broadcast_ended" or (item.broadcast_id is not None and not item.stopping):
                return super().release_recording(item, reason)
            # 旧予約の関係変更・未処理分だけを引き継ぐ。終了未確認だけで探索は増やさない。
            if reason in {"completed", "failed", "config_disabled", "manual_stop"} and item.instagram_watch:
                if self.relationship(item.account) is not item.instagram_watch[1]:
                    previous = item.instagram_watch[1]
            if previous is None and not self.pending_watch(item.account):
                return
        owner = (item.streamer_id, item.instagram_generation, item.initial_broadcast, previous)
        self.notifications.put(("released", owner))

    def pending_watch(self, account):
        # 予約解放時と監視での受取時に確認。OFF→ON後の旧通知は再開しない。
        change = self.current_change(account)
        if change and change.deferred:
            return True
        return (not self._watch_reset.is_set()
                and (account in self._detail_retry or bool(self.watch.pending.get(account))))

    def _discard_notices(self, account):
        self.watch.pending.pop(account, None)
        self._notified.clear()
        self._retry_live = None
        if account in self._detail_retry:
            self.trial.discard_detail()
            self._detail_retry.pop(account, None)
            self._unsaved_detail = None

    def _read_watch_epoch(self):
        return instagram_watch_epoch(self._engine, next(iter(self.hosts))) if self._engine is not None else ""

    def monitor_disabled(self, account):
        # SDK応答を待たず、次の監視処理までにOFF→ONとなっても旧通知を破棄する。
        if account in self.hosts:
            self.watch_change = None
            self._watch_reset.set()
            if self.trial and self._engine is None:
                self.trial.discard_detail()

    def _apply_watch_reset(self):
        if self._watch_reset.is_set():
            self._watch_reset.clear()
            self.pending_starts.clear()
            try:
                self._discard_notices(next(iter(self.hosts)))
                self._watch_epoch = self._read_watch_epoch()
            except Exception:
                self._watch_reset.set()
                raise

    def _observe(self, account, bid=None):
        uid = _id(self.hosts[account])
        pinned = self.trial.check()
        if pinned:
            if bid and bid != pinned:
                self._notice_handled = True
                raise ViewerError("identity_unconfirmed")
            bid = pinned
        retry, due = self._detail_retry.get(account, (None, 0))
        detail = None
        if retry and bid not in (None, retry) and not pinned:
            raise ViewerError("identity_unconfirmed")
        if retry and bid in (None, retry):
            if self.watch.following.get(account) is not True:
                raise ViewerError("instagram_follow_unknown")
            if self._unsaved_detail:
                due = self._reserve_detail(account, retry, self._unsaved_detail)
            if time.monotonic() < due:
                raise ViewerError("instagram_detail_pending", DETAIL_DELAY)
            bid = retry
        if bid:
            detail = self.trial.detail(_id(bid), consume=False)
            if detail == "pending":
                self._detail_retry[account] = bid, self.trial.detail_due(bid)
                raise ViewerError("instagram_detail_pending", DETAIL_DELAY)
            if detail == "finished" and not pinned:
                self._detail_retry.pop(account, None)
                self._notice_handled = True
                raise ViewerError("instagram_detail_unavailable")
            if detail == "retry" and not retry:
                self._detail_retry[account] = bid, self.trial.detail_due(bid)
            try:
                data = self._run(account, self._get, f"live/{_id(bid)}/info/")
            except LedgerUnavailable:
                # 送信済みで応答の最終照合だけができない場合も、後続通知より先に同じIDを再照合する。
                if (detail != "initial" or not self._notice_handled or pinned
                        or self.watch.following.get(account) is not True
                        or (bid in self._owners and bid not in self._notified)
                        or (self._current and not self._current())):
                    raise
                self._schedule_detail(account, bid)
            except ViewerError as exc:
                if self._current and not self._current():
                    raise
                if exc.reason != "instagram_unknown" or pinned or (bid in self._owners and bid not in self._notified):
                    raise
                self._schedule_detail(account, bid)
            if _id(data.get("id")) != bid:
                raise ViewerError("identity_unconfirmed")
        else:
            data = self._run(account, self._get, "live/web_info/", {"target_user_id": uid})
            if data.get("broadcast_status") in {"ended", "not_live", "offline"}:
                story = self._run(account, self._get, f"feed/user/{uid}/story/")
                if "broadcast" not in story:
                    raise ViewerError("instagram_unknown")
                data = story["broadcast"]
                if data is None:
                    return None
        if data.get("broadcast_status") in {"ended", "stopped"}:
            return None
        if data.get("broadcast_status") != "live":
            raise ViewerError("instagram_unknown")
        owner = data.get("broadcast_owner") or {}
        host = str(owner.get("username", "")).lower()
        owner_id = _id(owner.get("pk"))
        if (not host or self.hosts.get(host) != owner_id or owner.get("is_private") is not False
                or data.get("visibility") != "public" or data.get("is_close_friends_only")):
            raise ViewerError("instagram_restricted")
        bid = _id(data.get("id"))
        if bid in self._owners and self._owners[bid] != host:
            raise ViewerError("identity_unconfirmed")
        url = data.get("dash_abr_playback_url", "")
        if not pinned and not url and self.watch.following.get(account) is True:
            self._schedule_detail(account, bid)
        if not url:
            raise ViewerError("instagram_detail_unavailable")
        if self.grant:
            try:
                check_media_url(url, self.grant.cdn_hosts)
            except (ValueError, ExternalHeld):
                raise ViewerError("instagram_restricted") from None
            port = None
        else:
            port = self._manifests.get((bid, url))
            parts = urlsplit(url)
            if not port or parts.scheme != "https" or parts.username is not None or parts.fragment:
                raise ViewerError("identity_unconfirmed")
        stamp = data.get("published_time")
        started = datetime.fromtimestamp(stamp, UTC) if stamp else None
        self._owners[bid] = host
        live = Live(host, owner_id, bid, True, port, data.get("broadcast_message") or "", started,
                    manifest=url if self.grant else None)
        return live

    def preflight(self, expected, current=None, followed=None):
        with self._operation():
            self._check(expected.account)
            pinned = self.trial.check()
            # 関係の期限と配信の再照合は別。更新待ちでは予約の応答に触れず、
            # SDK排他を解放して監視側のプロフィール照合を進める。
            if followed is not None:
                self.check_relationship(expected.account, followed)
            cached, self._retry_live = self._retry_live, None
            if not pinned and cached and cached[0] is expected and cached[2] == self.generation:
                # 通知用の再照合結果は、有効なフォロー確認と組み合わせてだけ使う。
                if followed is None and self.relationship(expected.account) is not True:
                    return None
                return cached[1] if followed is not False else None
            self._preflight_following = followed
            try:
                return super().preflight(expected, current, followed)
            finally:
                self._preflight_following = None

    def _schedule_detail(self, account, bid):
        self._reserve_detail(account, bid, self.trial.detail_deadlines())
        raise ViewerError("instagram_detail_pending", DETAIL_DELAY)

    def _reserve_detail(self, account, bid, deadlines):
        if self._watch_reset.is_set():
            raise ViewerError("instagram_detail_unavailable")
        try:
            due = self.trial.schedule_detail(bid, deadlines, self._watch_epoch)
        except LedgerUnavailable as exc:
            # 初回試験は1ホスト。予約が確定するまで後続通知と再送を進めない。
            self._unsaved_detail = deadlines
            # 先に台帳だけ再試行する。通信の解禁は保存済みの両時計で改めて判定する。
            self._detail_retry[account] = bid, time.monotonic() + 1
            raise ViewerError("instagram_detail_pending", DETAIL_DELAY) from exc
        self._unsaved_detail = None
        if due is None:
            self._detail_retry.pop(account, None)
            raise ViewerError("instagram_detail_unavailable")
        self._detail_retry[account] = bid, due
        return due

    async def _web(self, bid, cursor):
        cookies = self._client.private.cookies_dict()
        if not self.web_cookies_ready():
            raise ViewerError("instagram_expired")
        headers = {"X-CSRFToken": cookies["csrftoken"], "X-Requested-With": "XMLHttpRequest",
                   "X-IG-App-ID": "936619743392459"}
        base = f"https://{WEB}{API}live/{_id(bid)}/"
        async with httpx.AsyncClient(transport=httpx.MockTransport(self._send), trust_env=False,
                                     headers=headers, cookies={k: cookies[k] for k in ("sessionid", "csrftoken", "ds_user_id")}) as web:
            if cursor is None:
                self._heartbeat_due[bid] = time.monotonic() + self.heartbeat_seconds
                response = await web.post(base + "heartbeat_and_get_viewer_count/")
                status = _result(response.json())
                if str(status.get("broadcast_id", bid)) != bid:
                    raise ViewerError("identity_unconfirmed")
                self._heartbeat_due[bid] = time.monotonic() + self.heartbeat_seconds
                return status.get("broadcast_status") in {"ended", "stopped"}
            data = _result((await web.get(base + "get_comment/", params={"last_comment_ts": cursor})).json())
            if str(data.get("broadcast_id", bid)) != bid:
                raise ViewerError("identity_unconfirmed")
            return _comment_page(bid, data, cursor)

    def check_end(self, bid):
        return time.monotonic() >= self._heartbeat_due.get(bid, 0) and self._run(self._owners[bid], self._web, bid, None)

    def _comments(self, bid, cursor):
        if cursor is not None and not re.fullmatch(r"[0-9]{1,10}", cursor):
            raise ViewerError("instagram_unknown")
        return self._run(self._owners[bid], self._web, bid, cursor or str(int(time.time()) - 1))

    async def _connect(self, monitored):
        client = self._client
        generation = self.generation
        self.trial.charge("connections")

        def charge():
            # SDK の disconnect も旧ソケットへパケットを書こうとする。
            if generation != self.generation:
                raise ExternalHeld("通知接続の認証世代が変わりました")
            return self._charge("fbns")

        self._transport = _PushTLS(charge, self._check_operation) if self.grant else _Frames(self.packets, charge)
        # SDKは登録応答を待つ間にも通知を配送する。受信を始める前に登録する。
        client.fbns = client.fbns_client(transport=self._transport)
        client.fbns_on("push", self._push)
        await client.fbns_connect()
        # 初回の個別確認と購読成立の間の開始を補足。未登録・未許可の配信は捨てる。
        tray = _result(await client.get_reels_tray_feed("cold_start"))
        for info in tray.get("broadcasts") or []:
            owner = info.get("broadcast_owner") or {}
            account = str(owner.get("username", "")).lower()
            if (account in monitored and self.watch.following.get(account) is True
                    and account not in self.denied and str(owner.get("pk")) == self.hosts.get(account)):
                self.watch.enqueue(account, _id(info.get("id")), self._notified)

    def _push(self, payload):
        # 同じ通知の再送では30秒待機を延長せず、既存の配信IDを上書きしない。
        self.watch.push(payload, seen=self._notified, registering=self._push_account is None)

    async def _read(self):
        await self._client.fbns_read_once()

    async def _keepalive(self):
        await self._client.fbns._send(write_pingreq_packet())

    async def _disconnect(self):
        if self._client and self._client.fbns:
            await self._client.fbns_disconnect()

    def refresh_relationship(self, account):
        with self._operation():
            self._refresh_relationship(account)

    def _refresh_relationship(self, account):
        # 配信状態の巡回とは独立。通知障害があっても頻度は上げない。
        previous = self.watch.following.get(account)
        try:
            user = self._profile(account)
        except Exception as exc:
            self._failure(exc, account)
            user = {}
        self.watch.profile(account, user, notify=False)
        if previous is not self.watch.following.get(account):
            self.notifications.put(("relationship", account))

    def pump(self, monitored, *, current=None):
        with self._operation():
            self._current = current
            try:
                # 監視ONのまま設定が更新された場合は、古い処理だけを中止する。
                if monitored and current and not current():
                    return
                self._pump(monitored)
            finally:
                self._current = None

    def _pump(self, monitored):
        """通知読み込みと再接続。失敗中もスケジューラの個別巡回を止めない。"""
        self._apply_watch_reset()
        for name in self.hosts:
            if name not in monitored and not self.blocked:
                self._discard_notices(name)
            elif self.blocked:
                self.watch.pending.pop(name, None)
                self._notified.clear()
                self._retry_live = None
        if self.trial and not self.blocked and (time.time() >= self.expires or time.monotonic() >= self.trial.until_mono):
            self.blocked = "instagram_revoked"
            self.invalidate_login()
            self.trial.stop()
            self.on_denied(None, self.blocked)
        if self.trial and not self.blocked:
            for name in monitored:
                if name in self.hosts and name not in self.denied and self._profile_due.get(name, math.inf) <= time.monotonic():
                    self.refresh_relationship(name)
        if monitored and self._current and not self._current():
            return
        account = next((a for a in monitored if self.watch.following.get(a) is True and a not in self.denied), None)
        now = time.monotonic()
        if not account or self.blocked or now < self._next_connect:
            if self._push_account and (not account or self.blocked):
                self._drop()
            return
        try:
            self._check(account)
            if not self._push_account:
                self._check_operation()
                self._run(account, self._connect, monitored)
                self._check_operation()
                self._push_account = account
                self._received = now
                self._ping = now + PING_SECONDS
                if self.watch.disconnected:
                    self.notifications.put(("connected", None))
                return
            ready = self._transport.ready() if self.grant else not self.packets.empty()
            if ready:
                self._run(account, self._read)
                self._received = now
            if now - self._received >= SOCKET_TIMEOUT:
                raise ViewerError("instagram_disconnected")
            if now >= self._ping:
                self._run(account, self._keepalive)
                self._ping = now + PING_SECONDS
        except DenialPending:
            return
        except (ViewerError, ExternalHeld) as exc:
            if isinstance(exc, ExternalHeld) and exc.transient:
                self._next_connect = time.monotonic() + self.trial.interval_remaining("fbns")
                return
            reason = self._failure(exc, account)
            self._drop()
            if not self.watch.disconnected:
                self.notifications.put(("disconnected", None))
            if reason in {"rate_limited_429", "instagram_budget"}:
                self._next_connect = math.inf

    def _defer(self):
        try:
            self._next_connect = self.trial.defer_reconnect()
        except ExternalHeld:
            self._next_connect = math.inf

    def _drop(self):
        with self._operation():
            self._defer()
            self._account = self._push_account
            self._runner.run(self._disconnect())
            self._account = None
            # 登録応答や一覧の一時障害でも、先に届いた通知を復旧時の照合に使う。
            if self.blocked:
                self.watch.pending.clear()
            self._push_account = None

    def close(self, timeout=-1):
        if timeout >= 0:
            self.begin_shutdown(time.monotonic() + timeout)
        self.suspend(shutdown=True)
        # 認証画面からの同期取消では、この呼出元で台帳解放の成否を受け取る。
        if not self.auth_only or timeout >= 0:
            self._close_requested = True
        self.blocked = "instagram_revoked"
        if self._shutdown_deadline < math.inf:
            timeout = max(0, self._shutdown_deadline - time.monotonic())
        if not self._lock.acquire(timeout=timeout):
            return False
        try:
            self._close_locked()
            return not self._shutdown_failed
        finally:
            self._lock.release()

    def _close_locked(self):
        if self._closed:
            return
        self._closed = True
        if self.normal_login or self.fresh:
            self._username = self._password = None
        self.blocked = "instagram_revoked"
        try:
            try:
                self._reset_client()
            finally:
                if self._http is not None:
                    self._runner.run(self._http.aclose())
        finally:
            try:
                self._runner.close()
            finally:
                self._manifests.clear()
                try:
                    if self.trial:
                        self.trial.release()
                finally:
                    self.trial = None
