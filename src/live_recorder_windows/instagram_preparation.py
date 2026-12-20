"""専用Webの試験許可。実認証は起動時に注入された単発許可に限定する。"""

import json
import math
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

from .database import streamers
from .external import ExternalHeld
from .instagram_trial import TRIAL_SECONDS, LedgerUnavailable, ReauthRequired
from .recorder import Rejected
from .runtime import Busy
from .secrets_env import TRIAL_SESSION, SecretEnvironmentLocked, SecretUnavailable
from .streamers import StreamerError, validate_account

USER = "LIVE_RECORDER_INSTAGRAM_TEST_USER"
PASSWORD = "LIVE_RECORDER_INSTAGRAM_TEST_PASSWORD"
CREDENTIALS = {"instagram_user": (USER, "試験専用・架空のユーザー名"),
               "instagram_password": (PASSWORD, "試験専用・架空のパスワード")}
AUTH_CREDENTIALS = {
    "instagram_user": ("LIVE_RECORDER_INSTAGRAM_AUTH_USER", "実認証専用・視聴者ユーザー名"),
    "instagram_password": ("LIVE_RECORDER_INSTAGRAM_AUTH_PASSWORD", "実認証専用・視聴者パスワード"),
}
AUTH_TEXT = {
    "sample_offline": "対象は配信中ではありません。再照会はしません。",
    "sample_saved": "専用録画先に映像・音声を確認したMP4を保存しました。",
    "sample_failed": "単発録画を確定できませんでした。再接続はしません。",
    "two_factor": "二段階認証が必要です。確認コードを一度だけ入力してください。",
    "authenticated": "認証成功。視聴者IDを自動取得しました。Web用Cookieは揃っています。Web接続は未確認です。",
    "cookies_missing": "認証成功。視聴者IDを自動取得しました。Web用Cookieが不足しています。",
    "challenge": "追加承認が必要なため終了しました。再送はしません。",
    "stopped": "認証を確認できず終了しました。再送はしません。",
}

TEXT = {
    "unset": "未発行",
    "issued": "発行済み（未使用）",
    "authenticating": "認証中です。許可を取り消すことができます。",
    "active": "試験中（ローカルのみ）",
    "two_factor": "二段階認証が必要です。架空の確認コードを入力してください。",
    "challenge": "追加認証が必要です。承認の試験応答を準備してから再認証してください。",
    "reauth": "認証を確認できません。設定を確認し、再認証してください。",
    "revoked": "取消済み",
    "revoke_failed": "取得を停止しました。取消を台帳に保存できません。もう一度許可を取り消してください。",
    "expired": "期限切れ",
    "unavailable": "試験状態を確認できません。再確認するか、許可を取り消してください。",
    "stopped": "試験終了。再開には残枠の確認と専用環境の再起動が必要です。",
    "reclaiming": "試験終了。録画子と試験枠の回収を確認しています。",
}


def login_name(username):
    try:
        return validate_account("instagram", username.strip().removeprefix("@"))
    except StreamerError as exc:
        raise Rejected(422, exc.message) from None


class Preparation:
    def __init__(self, service, viewer):
        self.service = service
        self.viewer = viewer
        self.lock = threading.RLock()
        self.revision = uuid4().hex
        self._closing_revision = uuid4().hex
        self._closed_revision = uuid4().hex
        self.state = "unset"
        self.account = ""
        self.deadline = self.mono = 0
        self.viewer_id = None
        self.host_id = None
        self.auth_only = getattr(viewer, "auth_only", False)
        self.record_once = getattr(viewer, "record_once", False)
        self.diagnose = getattr(viewer, "diagnostic", None) is not None
        self.fresh = getattr(viewer, "fresh", False)
        self.reuse = getattr(viewer, "reuse", False)
        self.manual = self.reuse and viewer.grant.manual
        self._next_wall = self._next_mono = 0
        self.session_saved = False
        if self.record_once:
            viewer.save_sample = self._save_sample
        self._finished = False
        self._pending_release = None
        self._expiry = None
        if self.auth_only:
            viewer.auth_targets = self.targets

    def _save_sample(self, bid, manifest):
        from .capture import check_capacity
        from .instagram_trial import check_media_url
        from .media import FinalizationBudget, LocalDash, MediaTools, capture_stream

        host = urlsplit(manifest).hostname
        check_media_url(manifest, (host,))
        viewer = self.viewer
        service = self.service
        trial = viewer.trial
        stop = viewer.cancelled
        root = service.recorder.recording
        if not service.target.media_ready(service.settings, root):
            return "sample_failed"
        tools = MediaTools.resolve()
        check_capacity(service.engine, service.settings, root, 0)
        directory = root / ("instagram-" + uuid4().hex)
        directory.mkdir()
        raw, pending = directory / "source.ts", directory / "checking.mp4"
        expires = trial.record(bid, sample_host=host)
        end = min(trial.until_mono, time.monotonic() + min(30, expires - time.time()))
        source = LocalDash(bid, None, tools.ffmpeg, viewer.budget, viewer.maximum, expires,
                           lambda reason: stop.set(), generation=trial.generation, manifest=manifest, hosts=(host,))
        try:
            capture_stream(source, "best", raw, service.settings["recording"]["streamlink"], end, stop, None,
                           lambda size: check_capacity(service.engine, service.settings, directory, size), platform="instagram")
            if stop.is_set() or not raw.stat().st_size:
                return "sample_failed"
            check_capacity(service.engine, service.settings, directory, raw.stat().st_size, remux=True)
            budget = FinalizationBudget(time.monotonic() + 20, interrupt=stop)
            tools.remux(raw, pending, budget, "error")
            tools.probe(pending, budget, require_audio=True)
            if stop.is_set() or service.stopping:
                return "sample_failed"
            pending.rename(directory / "sample.mp4")
            return "sample_saved"
        except Exception:
            if reap := getattr(stop, "reap_child", None):
                trial.begin_shutdown(time.monotonic() + 5)
                # 子回収前は外側のSDK操作と共通排他を解放しない。サービスの停止側は共通期限で打ち切る。
                while True:
                    try:
                        reap(time.monotonic() + 0.2)
                        break
                    except (OSError, subprocess.TimeoutExpired):
                        time.sleep(0.05)
            return "sample_failed"

    def targets(self):
        with self.service.engine.connect() as db:
            query = streamers.select().with_only_columns(streamers.c.normalized_id).where(
                streamers.c.platform == "instagram", streamers.c.registered.is_(True),
                streamers.c.archived_at.is_(None))
            if self.auth_only:
                query = query.where(streamers.c.normalized_id == self.viewer.grant.account)
            return list(db.scalars(query.order_by(streamers.c.normalized_id)))

    def _finish_auth(self, result):
        if self._expiry:
            self._expiry.cancel()
        self._finished = True
        self._set(result)
        trial = self.viewer.trial
        try:
            if not self.viewer.close():
                self._pending_release = trial
                self._set("revoke_failed")
        except (ExternalHeld, OSError):
            self._pending_release = trial
            self._set("revoke_failed")

    def _new_manual_viewer(self):
        # 前のSDK、イベントループ、取消信号、台帳世代を再利用しない。
        from .instagram_connection import InstagramViewer

        old = self.viewer
        if (old.stopping() or old.trial or self._pending_release or not old.shutting_down
                or self.service.recorder.instagram is not old):
            raise Rejected(409, "前の試験の終了を確認できません")
        viewer = InstagramViewer(hosts={old.grant.account: None}, expires=None, grant=old.grant)
        viewer.bind(self.service.target, self.service.secrets, old.on_denied, engine=self.service.engine)
        viewer.stopping = old.stopping
        viewer.auth_targets = self.targets
        viewer.save_sample = self._save_sample
        self.service.recorder.instagram = self.viewer = viewer
        self._finished = False
        if viewer.stopping():
            viewer.close()
            raise Rejected(409, "専用Webを終了しています")

    def _retry_release(self):
        try:
            self._pending_release.retry_auth_release()
        except (Busy, ExternalHeld, OSError, ValueError):
            self._set("revoke_failed")
            raise Rejected(503, TEXT[self.state]) from None
        self._pending_release = None
        self._set("revoked")

    def _expire_code(self):
        with self.lock:
            if self.state == "two_factor":
                self._finish_auth("expired")

    def _set(self, state):
        self.revision = uuid4().hex
        self.state = state

    def cancel(self, state="revoked"):
        with self.lock:
            if self.auth_only:
                if self._finished:
                    return
                if self.viewer.trial:
                    self._finish_auth(state)
                    if self._pending_release:
                        raise Rejected(503, TEXT["revoke_failed"])
                    return
                self._set(state if self.account else "unset")
                return
            self._set(state if self.account else "unset")
            if self.viewer:
                self.viewer.blocked = "instagram_revoked"
                try:
                    if trial := self.viewer.trial:
                        self.viewer.suspend()
                        trial.restrict(trial.started)
                except ExternalHeld:
                    self._set("revoke_failed")
                    raise Rejected(503, TEXT[self.state]) from None
                finally:
                    self.viewer.invalidate_login()
                    if self.viewer.trial:
                        self.viewer.on_denied(None, self.viewer.blocked)

    def archived(self, account):
        with self.lock:
            if self.account == account:
                self.cancel()

    def status(self):
        # GET は状態の投影だけ。期限は各送信境界でも独立に適用する。
        with self.lock:
            state = self.state
            if (not (self.viewer and self.viewer.shutting_down)
                    and state in {"issued", "active", "authenticating", "challenge", "two_factor", "reauth"}):
                if time.time() >= self.deadline or time.monotonic() >= self.mono:
                    state = "expired"
                elif self.account not in self.targets():
                    state = "revoked"
                elif state != "authenticating" and self.viewer and (trial := self.viewer.trial):
                    if state == "active" and self.viewer.blocked == "instagram_expired":
                        state = "reauth"
                    try:
                        trial.check()
                    except ReauthRequired:
                        # 追加承認の案内と旧世代の送信禁止は両立する。
                        if state != "challenge":
                            state = "reauth"
                    except LedgerUnavailable:
                        state = "unavailable"
                    except ExternalHeld:
                        state = "stopped"
            # 台帳や対象の読取中に閉鎖・回収が進む。閉鎖確認後に旧状態と混ぜない。
            trial = self.viewer and self.viewer.trial
            revision = self.revision
            can_issue = not trial and state != "issued" and not self._finished
            if self.auth_only and not self.manual and self.viewer.expires <= time.time() and not self._finished:
                state, can_issue = "expired", False
            if self.manual:
                wait = math.ceil(max(0, self._next_wall - time.time(), self._next_mono - time.monotonic()))
                saved = self.service.secrets.state(TRIAL_SESSION) == "stored"
                can_issue = (saved and not trial and not self._pending_release and not self.viewer.stopping()
                             and state not in {"issued", "authenticating"} and not wait)
            if self.viewer and self.viewer.shutting_down and not self._finished:
                pending = self.viewer.trial is not None
                state = "reclaiming" if pending else "stopped"
                revision = self._closing_revision if pending else self._closed_revision
                can_issue = False
            message = AUTH_TEXT.get(state, TEXT.get(state)) if self.auth_only else TEXT[state]
            if self.record_once and state == "authenticating":
                message = "認証・配信照会・最長30秒の録画を処理中です。許可を取り消せます。"
            extra = {}
            if self.reuse:
                stage = self.viewer.sample_stage
                extra = {"reuse": True, "sample_stage": stage}
                if self.manual:
                    extra.update(manual=True, retry_after=wait, session_saved=saved)
                    if state == "unset":
                        message = ("専用セッションは保存済みです。有効性は開始時に確認します。" if saved
                                   else "使用できる専用セッションがありません。")
                if self.viewer.detail_once:
                    extra["sample_checks"] = self.viewer.sample_checks
                if state == "authenticating":
                    message = "保存済みセッションで配信照会・最長30秒の録画を処理中です。許可を取り消せます。"
                elif state == "stopped":
                    step = {"idle": "開始前", "session": "専用セッションの復元", "profile": "プロフィールの確認",
                            "broadcast": "配信情報の確認", "detail": "配信詳細の確認", "recording": "録画"}[stage]
                    message = f"{step}の段階で停止しました。再ログイン・再送は行いません。"
                    check = self.viewer.sample_checks.get(stage, {})
                    if "http" in check:
                        message += f" HTTP {check['http']}。"
                    if self.manual and stage == "broadcast" and check.get("http") == 404:
                        message = "配信情報が見つかりませんでした（HTTP 404）。録画は開始していません。"
                    if self.manual and (stage == "session" or check.get("http") == 401):
                        message = "保存済みの専用セッションを確認できませんでした。自動で再ログインは行いません。"
                    for field, value in check.get("access", {}).items():
                        if field == "visibility" and value == "zero":
                            continue  # 他の公開情報を照合した結果をmissingで示す。
                        if value == "restricted":
                            message += f" {field} は制限ありです。"
                        elif value not in ("clear", "public"):
                            message += f" {field} の形式から公開範囲を確認できません。"
                    if check.get("missing"):
                        labels = {"public": "公開範囲", "manifest": "映像の取得先", "owner": "配信者",
                                  "live_state": "配信状態"}
                        message += "・".join(labels[k] for k in check["missing"]) + "を確認できません。"
            if self.diagnose:
                signals = self.viewer.diagnostic.copy()
                extra = {"diagnostic": signals, "session_saved": self.session_saved}
                if self.fresh:
                    extra["fresh"] = True
                    if state == "issued":
                        message = "開始待ちです。送信が中断された場合は許可を取り消してください。"
                if state == "authenticated":
                    message += (" 専用セッションを暗号化して保存しました。" if self.session_saved
                                else " 専用セッションの保存を確認できません。")
                if signals["stage"] != "none" and state != "authenticating":
                    stage = {"setup": "端末準備", "login": "ログイン", "two_step": "二段階認証",
                             "code": "コード入力"}[signals["stage"]]
                    labels = (("number", "照合番号候補"), ("matching", "番号照合の案内"), ("approval", "承認待ち"),
                              ("two_step", "二段階認証"), ("code", "コード入力"))
                    found = "・".join(label for key, label in labels if signals[key]) or "既知の兆候を検出できません"
                    message += f" 最後の応答は{stage}です。認証応答の診断結果は「{found}」。"
                    if self.fresh:
                        refs = [label for key, label in (("approval_check", "承認確認"), ("notification_status", "通知状態"),
                                                         ("numeric_label", "短い数字の表示項目")) if signals[key]]
                        if refs:
                            message += " 参考情報に「" + "・".join(refs) + "」があります。承認待ちや照合番号とは限りません。"
                    if not signals["parsed"]:
                        message += " 最後の本文は未解析です。"
            return {**extra, "revision": revision, "state": state, "message": message,
                    "record_once": self.record_once,
                    "account": self.account, "deadline": 0 if self.manual and self._finished else self.deadline,
                    "can_issue": can_issue,
                    "auth_only": self.auth_only, "replay": bool(self.viewer) and not self.auth_only}

    def act(self, body):
        with self.lock:
            if self._pending_release and body == {"action": "revoke", "revision": self.revision}:
                self._retry_release()
                return self.status()
            renewing = self.manual and self._finished and body.get("action") == "issue"
            if (self.viewer and self.viewer.shutting_down and not renewing) or body.get("revision") != self.revision:
                raise Rejected(409, "試験状態が変わりました。最新の状態を確認してください")
            action = body.get("action")
            keys = set(body) - {"action", "revision"}
            if action == "revoke" and not keys:
                self.cancel()
                return self.status()
            state = self.status()["state"]
            issue_keys = {"account", "confirmed"}
            if self.manual:
                issue_keys.add("manual")
                if action == "issue" and body.get("manual") is not True:
                    raise Rejected(422, "今回の単発録画の確認が必要です")
            start_keys = {"username", "password"} if self.fresh else set()
            if self.reuse:
                issue_keys.add("reuse")
                if action == "issue" and body.get("reuse") is not True:
                    raise Rejected(422, "保存済みセッションの使用確認が必要です")
            if self.fresh:
                issue_keys.add("fresh")
                if action == "issue" and body.get("fresh") is not True:
                    raise Rejected(422, "別アカウントでの試験の確認が必要です")
            if self.diagnose:
                issue_keys.add("diagnose")
                if action == "issue" and body.get("diagnose") is not True:
                    raise Rejected(422, "認証診断と専用セッション保存の確認が必要です")
            if self.record_once:
                issue_keys.add("record_once")
                if action == "issue" and body.get("record_once") is not True:
                    raise Rejected(422, "単発録画の確認が必要です")
            if not self.auth_only:
                issue_keys.update({"host_id", "viewer_id"})
            if action == "issue" and (keys == issue_keys or (
                    self.auth_only and not (self.fresh or self.reuse) and keys == issue_keys | {"username", "password"})):
                self.issue(body)
                return self.status()
            elif self.viewer and ((action == "start" and state == "issued" and keys == start_keys)
                                  or (not self.auth_only and action == "reauth" and state in {"challenge", "reauth"} and not keys)
                                  or (not self.reuse and action == "verify" and state == "two_factor" and keys == {"code"})):
                if action == "reauth" and self.service.recorder.has_active_recordings():
                    raise Rejected(409, "録画停止処理の完了後に再認証してください")
                code = body.get("code", "")
                if self.fresh and action == "start":
                    user, password = body.pop("username"), body.pop("password")
                    if (not isinstance(user, str) or not isinstance(password, str) or not 0 < len(password) <= 512
                            or any(c in password for c in "\r\n\0")):
                        raise Rejected(422, "ユーザー名とパスワードを入力してください")
                    user = login_name(user)
                if action == "verify" and (not isinstance(code, str) or not re.fullmatch("[0-9]{6,8}", code)):
                    raise Rejected(422, "確認コードは半角数字6〜8桁で入力してください")
                # 同じ画面からの取消だけを受け付け、認証要求の再送を拒否する。
                revision = self.revision
                self.state = "authenticating"
                try:
                    self.service.target.check_owner()
                    if action == "start":
                        if self.manual:
                            self._check_manual_target()
                        if self.viewer.hosts != {self.account: self.host_id}:
                            self._set("stopped")
                            raise Rejected(409, "試験対象が変わりました")
                        self.viewer.expires = self.deadline
                        self.viewer.viewer_id = self.viewer_id
                        trial = self.viewer.acquire(mono_limit=self.mono)
                        if self.manual:
                            self._next_wall = time.time() + TRIAL_SECONDS
                            self._next_mono = time.monotonic() + TRIAL_SECONDS
                        self.deadline = trial.expires
                        self.mono = min(self.mono, trial.until_mono)
                except LedgerUnavailable:
                    # 取得前なら利用者の開始操作から、取得済みなら明示再認証から再開する。
                    self._set("reauth" if self.viewer.trial else "issued")
                    return {**self.status(), "state": "unavailable", "message": TEXT["unavailable"]}
                except (Busy, ExternalHeld, ValueError, OSError):
                    self._set("stopped")
                    raise Rejected(409, "試験環境・期限・残枠を確認できません") from None
            else:
                raise Rejected(409, "現在の状態ではこの試験操作を実行できません")
            viewer = self.viewer

        # SDKを待つ間は取消・認証情報変更・対象削除を妨げない。
        try:
            if self.fresh and action == "start":
                try:
                    result = viewer.authenticate_fresh(user, password)
                finally:
                    user = password = None
            else:
                result = viewer.authenticate(code)
        except LedgerUnavailable:
            # コードを送信済みか判断できない。古い手続きを再送しない。
            viewer.invalidate_login()
            result = "reauth"
        except ExternalHeld:
            result = "stopped"
        with self.lock:
            if self.auth_only:
                if self._finished or self.viewer is not viewer:
                    raise Rejected(409, "試験許可が無効になりました")
                if self.revision != revision or self.status()["state"] != "authenticating":
                    expired = time.monotonic() >= self.mono or time.time() >= self.deadline
                    self._finish_auth("expired" if expired else "revoked")
                    raise Rejected(409, "試験許可が無効になりました")
                if result == "two_factor" and not code:
                    self._set(result)
                    self._expiry = threading.Timer(max(0, self.mono - time.monotonic()), self._expire_code)
                    self._expiry.daemon = True
                    self._expiry.start()
                else:
                    allowed = {"authenticated", "cookies_missing", "challenge"}
                    if self.record_once:
                        allowed.update({"sample_offline", "sample_failed", "sample_saved"})
                    if self.diagnose and result == "authenticated":
                        self._finish_diagnostic()
                    else:
                        self._finish_auth(result if result in allowed else "stopped")
                return self.status()
            if self.revision != revision or self.status()["state"] != "authenticating":
                self.viewer.discard_login()
                raise Rejected(409, "試験許可が無効になりました")
            if result == "active":
                try:
                    self.viewer.activate_login(self.account)
                except LedgerUnavailable:
                    self.viewer.discard_login()
                    result = "reauth"
                except ExternalHeld:
                    self.viewer.discard_login()
                    result = "stopped"
            self._set(result)
            return self.status()

    def _check_manual_target(self):
        from .capture import check_capacity
        from .instagram_trial import CAPS
        from .maintenance import compute_code_revision

        service = self.service
        root = service.recorder.recording
        if (service.code_revision != compute_code_revision() or self.account not in self.targets()
                or not service.settings["runtime"]["disable_scheduler"] or service.allow_external
                or not service.target.media_ready(service.settings, root)):
            raise ExternalHeld("専用試験の対象・環境を確認できません")
        check_capacity(service.engine, service.settings, root, CAPS["media_bytes"], remux=True)

    def _finish_diagnostic(self):
        from .instagram_login import validate_session

        try:
            session = validate_session(self.viewer.login_settings())
        except Exception:
            session = None
        self._finish_auth("authenticated")
        if session is None or self.state != "authenticated":
            return
        try:
            target = self.service.target
            self.viewer.grant.check(target)
            # 正常な close でも viewer.shutting_down は真。サービス自体の停止を照合する。
            if (self.viewer.stopping() or time.monotonic() >= self.mono
                    or time.time() >= self.deadline or self.account not in self.targets()
                    or self.service.secrets.path != target.root / ".env"):
                return
            self.service.secrets.save_instagram_session(json.dumps(session), trial=True)
            self.session_saved = True
        except Exception:
            # 認証の成否と保存結果を分け、SDKやファイルの例外内容を外へ出さない。
            self.session_saved = False

    def issue(self, body):
        account = body["account"]
        if not self.status()["can_issue"] or body["confirmed"] is not True or account not in self.targets():
            raise Rejected(409, "登録済みのホストと試験の許可を確認してください")
        if not self.auth_only and not all(isinstance(body[k], str) and re.fullmatch("[1-9][0-9]{0,39}", body[k])
                                          for k in ("host_id", "viewer_id")):
            raise Rejected(422, "視聴者とホストのIDは正の整数で入力してください")
        if self.viewer and self.viewer.hosts != {account: body.get("host_id")}:
            raise Rejected(409, "試験用のホストと一致しません")
        self.service.target.check_owner()
        secrets = self.service.secrets
        if self.auth_only:
            try:
                self.viewer.grant.check(self.service.target)
            except ExternalHeld:
                raise Rejected(409, "実認証の許可条件を確認できません") from None
            if not (self.fresh or self.reuse) and "username" in body:
                self._save_login(body["username"], body["password"])
            if self.manual and self._finished:
                self._new_manual_viewer()
        if not (self.fresh or self.reuse) and not secrets.activate_instagram_test(auth_only=self.auth_only):
            raise Rejected(409, "専用のユーザー名とパスワードを登録してください")
        self.account = account
        self.viewer_id = body.get("viewer_id")
        self.host_id = body.get("host_id")
        self.deadline = time.time() + TRIAL_SECONDS
        if self.viewer and not self.manual:
            self.deadline = min(self.deadline, self.viewer.expires)
        self.mono = time.monotonic() + self.deadline - time.time()
        self._set("issued")

    def _save_login(self, username, password):
        if not isinstance(username, str) or not isinstance(password, str) or not password:
            raise Rejected(422, "ユーザー名とパスワードを入力してください")
        try:
            login = login_name(username)
            self.service.secrets.write_many({
                AUTH_CREDENTIALS["instagram_user"][0]: login,
                AUTH_CREDENTIALS["instagram_password"][0]: password,
            })
        except (SecretEnvironmentLocked, Busy):
            raise Rejected(409, "環境変数または他の処理が使用中のため保存できません") from None
        except (SecretUnavailable, OSError, subprocess.SubprocessError):
            raise Rejected(503, "保存結果を確認できません。認証情報の設定状態を再確認してください") from None
        except ValueError:
            raise Rejected(422, "パスワードに使用できない文字が含まれているか、長すぎます") from None
