"""通常用の手動ログイン。試験の資格情報、監視、録画には接続しない。"""

import asyncio
import json
import logging
import re
import threading
import time
from uuid import uuid4

from aiograpi import Client

from . import instagram_trial
from .external import ExternalHeld
from .instagram_connection import InstagramViewer
from .instagram_preparation import login_name
from .instagram_trial import TRIAL_SECONDS, LoginGrant
from .recorder import Rejected
from .runtime import Busy
from .secrets_env import INSTAGRAM_SESSION

MESSAGES = {
    "empty": "未ログイン",
    "saved": "セッションを復元しました。Instagram での有効性は未確認です。",
    "authenticated": "ログインしました。このPCにセッションを保存しました。",
    "unreadable": "保存したセッションを読み取れません。再ログインするか、このPCから削除してください。",
    "authenticating": "Instagram にログインしています…",
    "two_factor": "二段階認証の確認コードを入力してください。",
    "challenge": "追加の承認が必要です。Instagram で確認してください。",
    "cookies_missing": "認証に必要なセッション情報が不足しています。",
    "expired": "認証の期限が切れました。もう一度ログインしてください。",
    "cancelled": "ログインをキャンセルしました。",
    "failed": "ログインできませんでした。入力内容と Instagram の制限を確認してください。",
    "unavailable": "起動状態または通信枠を確認できません。時間をおいてお試しください。",
    "storage_error": "セッションの変更を確認できません。状態を再確認してください。",
    "revoke_failed": "送信を停止しました。台帳の解除をもう一度お試しください。",
}


async def _restore_sdk(settings):
    silent = logging.Logger("instagram-session")
    silent.disabled = True
    # 初期化のbase_headers生成時にUSDID鍵があるとSDKが自動署名する。
    initial = settings.copy()
    initial.pop("usdid", None)
    client = Client(settings=initial, logger=silent, private_transport="requests", public_transport="requests")
    try:
        apply_session(client, settings)
        return settings
    finally:
        await asyncio.gather(*(transport._client.aclose() for transport in (client.private, client.public, client.graphql)))


def apply_session(client, settings):
    usdid = settings.get("usdid")
    if usdid is not None:
        client.set_usdid_settings(usdid)
        if client.get_usdid_settings() != usdid:
            raise ValueError("端末情報の復元結果が一致しません")
    # aiograpi 2.1.25 は初期化中のTLS設定でHTTPXクライアントを再作成する。
    # その後でCookieを戻す。login_by_sessionid は外部照会を伴うため使用しない。
    cookies = settings["cookies"]
    client.private.set_cookies(cookies)
    if (str(client.user_id) != cookies["ds_user_id"] or client.sessionid != cookies["sessionid"]
            or client.cookie_dict.get("csrftoken") != cookies["csrftoken"]
            or client.uuid != settings["uuids"]["uuid"]
            or client.android_device_id != settings["uuids"]["android_device_id"]):
        raise ValueError("セッションの復元結果が一致しません")


def restore_session(secrets):
    raw = secrets.instagram_session()
    if raw is None:
        return None
    return validate_session(json.loads(raw))


def check_session(session):
    cookies = session["cookies"]
    if (set(session) - {"cookies", "authorization_data", "uuids", "mid", "device_settings", "user_agent", "usdid"}
            or not session["uuids"] or not session["device_settings"]
            or not re.fullmatch("[1-9][0-9]{0,39}", cookies["ds_user_id"])
            or not cookies["sessionid"] or not cookies["csrftoken"]
            or str(session["authorization_data"].get("ds_user_id", cookies["ds_user_id"])) != cookies["ds_user_id"]):
        raise ValueError("セッションを確認できません")


def validate_session(session):
    check_session(session)
    return asyncio.run(_restore_sdk(session))


class InstagramLogin:
    def __init__(self, service):
        self.service = service
        self.lock = threading.RLock()
        self.viewer = self.timer = None
        self._pending_release = None
        self.deadline = 0
        self._restore()

    def _restore(self):
        self.session = None
        try:
            self.session = restore_session(self.service.secrets)
            self._storage = "saved" if self.session else "empty"
        except Exception:
            uncertain = self.service.secrets.state(INSTAGRAM_SESSION) == "unverified"
            self._storage = "storage_error" if uncertain else "unreadable"
        if getattr(self, "state", None) != self._storage:
            self._set(self._storage)

    def _stopping(self):
        return (not instagram_trial.LOGIN_ENABLED or self.service.target.dedicated
                or not self.service.allow_external or self.service.stopping
                or self.service.recorder.admission_closed)

    def _set(self, state):
        self.state = state
        self.revision = uuid4().hex

    def status(self):
        with self.lock:
            if self._storage == "storage_error":
                self._restore()
            return {"state": self.state, "message": MESSAGES[self.state], "revision": self.revision,
                    "deadline": self.deadline, "saved": self.session is not None,
                    "can_logout": self._storage in {"saved", "unreadable"}}

    def _close(self, state, timeout=-1):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.deadline = 0
        viewer, self.viewer = self.viewer, None
        self._set(state)
        trial = viewer.trial if viewer else None
        try:
            if viewer is not None and not viewer.close(timeout):
                raise ExternalHeld
            if self._pending_release:
                if timeout >= 0:
                    self._pending_release.begin_shutdown(time.monotonic() + timeout)
                self._pending_release.retry_login_release()
                self._pending_release = None
            return True
        except Exception:
            if trial is not None:
                self._pending_release = trial
            self._set("revoke_failed" if self._pending_release else "unavailable")
            return False

    def _expire(self, viewer):
        with self.lock:
            if self.viewer is viewer and self.state == "two_factor":
                self._close("expired")

    def shutdown(self, deadline):
        if viewer := self.viewer:
            viewer.begin_shutdown(deadline)
        if not self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            return False
        try:
            return self._close("cancelled", max(0, deadline - time.monotonic()))
        finally:
            self.lock.release()

    def _store(self, session):
        try:
            if session:
                asyncio.run(_restore_sdk(session))
                if self._stopping():
                    return
            self.service.target.check_owner()
            self.service.secrets.save_instagram_session(json.dumps(session) if session else None)
            self.session = session
            self._storage = "saved" if session else "empty"
        except Exception:
            self.session = None
            self._storage = "storage_error"
            self._set("storage_error")
            raise Rejected(503, MESSAGES[self.state]) from None
        self._set("authenticated" if session else "empty")

    def act(self, body):
        with self.lock:
            if self._stopping() or body.get("revision") != self.revision or self._storage == "storage_error":
                raise Rejected(409, "ログイン状態が変わりました。再確認してください")
            action = body.get("action")
            keys = set(body) - {"action", "revision"}
            code = ""
            # 開始POSTより先に届いた取消でも版を更新し、遅れて届く同版の開始を拒否する。
            if action == "cancel" and not keys:
                if not self._close("cancelled"):
                    raise Rejected(503, MESSAGES[self.state])
                return self.status()
            if self._pending_release:
                raise Rejected(409, MESSAGES["revoke_failed"])
            if action == "logout" and not keys and not self.viewer:
                self._store(None)
                return self.status()
            if action == "start" and keys == {"username", "password"} and not self.viewer:
                user, password = body["username"], body["password"]
                if (not isinstance(user, str) or not isinstance(password, str) or not 0 < len(password) <= 512
                        or any(c in password for c in "\r\n\0")):
                    raise Rejected(422, "ユーザー名とパスワードを入力してください")
                user = login_name(user)
                self.deadline = time.time() + TRIAL_SECONDS
                grant = LoginGrant(self.service.instance_id, self.deadline)
                viewer = self.viewer = InstagramViewer(hosts={grant.account: None}, grant=grant, expires=self.deadline)
                try:
                    viewer.bind_login(self.service.target, user, password, self._stopping)
                    trial = viewer.acquire(mono_limit=time.monotonic() + TRIAL_SECONDS)
                    self.deadline = trial.expires
                except (Busy, ExternalHeld, ValueError, OSError):
                    self._close("unavailable")
                    return self.status()
            elif action == "verify" and keys == {"code"} and self.state == "two_factor":
                viewer = self.viewer
                code = body["code"]
                if not isinstance(code, str) or not re.fullmatch("[0-9]{6,8}", code):
                    raise Rejected(422, "確認コードは半角数字6〜8桁で入力してください")
            else:
                raise Rejected(409, "現在の状態では操作できません")
            # 取消は開始時の版で受け付ける。SDKの応答待ち中はロックを解放する。
            self.state = "authenticating"

        try:
            result = viewer.authenticate(code)
        except Exception:
            result = "failed"
        with self.lock:
            if self.viewer is not viewer:
                raise Rejected(409, "ログインは取り消されました")
            if self._stopping() or time.time() >= self.deadline or time.monotonic() >= viewer.trial.until_mono:
                self._close("expired")
            elif result == "two_factor" and not code:
                self._set(result)
                self.timer = threading.Timer(viewer.trial.until_mono - time.monotonic(), self._expire, (viewer,))
                self.timer.daemon = True
                self.timer.start()
            elif result == "authenticated":
                try:
                    session = viewer.login_settings()
                except Exception:
                    self._close("failed")
                else:
                    if self._close("cancelled") and not self._stopping():
                        self._store(session)
            else:
                self._close(result if result in {"challenge", "cookies_missing"} else "failed")
            return self.status()
