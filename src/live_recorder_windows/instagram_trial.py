"""Instagram 初回試験。排他は親が子回収まで保持し、消費は送信前に親子で直列化する。"""

import ctypes
import hashlib
import math
import mmap
import os
import re
import sqlite3
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from ctypes import wintypes
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from .configuration import configured_path
from .external import ExternalHeld
from .files import checked_local_path, overlaps, write_new
from .runtime import Busy, Target, exclusive, process_creation_time, read_json

TRIAL_SECONDS = 600
AUTH_PER_MINUTE = 20
SAMPLE_SCOPE = "instagram-sample-30s"
REUSE_SCOPE = "instagram-sample-saved-30s"
DETAIL_SCOPE = "instagram-sample-detail-30s"
VISIBILITY_SCOPE = "instagram-sample-visibility-30s"
PUBLIC_SCOPE = "instagram-sample-public-30s"
MANUAL_SCOPE = "instagram-sample-manual"
SAMPLE_SCOPES = (SAMPLE_SCOPE, REUSE_SCOPE, DETAIL_SCOPE, VISIBILITY_SCOPE, PUBLIC_SCOPE, MANUAL_SCOPE)
DIAGNOSTIC_SCOPE = "instagram-auth-diagnostic"
FRESH_SCOPE = "instagram-auth-diagnostic-fresh"
# 専用環境での実証と独立レビューの両方が完了するまで通常送信を閉じる。
LOGIN_ENABLED = False
RECORD_SECONDS = 300
POLL_SECONDS = 300
COMMENT_SECONDS = 3
HEARTBEAT_SECONDS = 12
PING_SECONDS = 45
SOCKET_TIMEOUT = 75
RECONNECT_DELAYS = (10, 20)
DETAIL_DELAY = 30
CAPS = {"api": 200, "fbns": 40, "dash": 1000, "media_bytes": 256 * 1024**2, "connections": 3}
AUTH_PENDING = 2  # stopped=1 は取消・制限等の終端。認証失効だけは親が世代交代できる。


class LedgerUnavailable(ExternalHeld):
    """台帳の照会失敗は試験終了の証拠にならない。"""


class ReauthRequired(ExternalHeld):
    pass


class DenialPending(LedgerUnavailable):
    """拒否本文の分類中。受信中の処理を打ち切らず新しい送信だけを拒否する。"""


@dataclass
class Denial:
    reason: str
    delay: float = 0


class TrialHalt(ExternalHeld):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def require_live():
    # 監視・通知・媒体・コメントの実接続は認証単独の許可では開かない。
    # 設定・環境変数・Web入力で解除できない。
    raise ExternalHeld("Instagram Liveの実接続は無効です")


@dataclass(frozen=True)
class AuthGrant:
    """確認済みの許可を専用起動時だけ注入。Web・設定・再起動では生成しない。"""

    account: str
    expires: float | None
    shared_per_minute: int | None
    signing_confirmed: bool
    reviewed: bool
    record_once: bool = False
    diagnose: bool = False
    fresh: bool = False
    reuse: bool = False
    detail_once: bool = False
    visibility_once: bool = False
    public_once: bool = False
    manual: bool = False

    @classmethod
    def manual_sample(cls, account, *, signing_confirmed, reviewed):
        # 専用Webの待機中は未発行。各手続きの有効期限は本人の確認時に設定する。
        return cls(account, None, AUTH_PER_MINUTE, signing_confirmed, reviewed, record_once=True,
                   reuse=True, detail_once=True, visibility_once=True, public_once=True, manual=True)

    @property
    def scope(self):
        if self.manual:
            return MANUAL_SCOPE
        if self.public_once:
            return PUBLIC_SCOPE
        if self.visibility_once:
            return VISIBILITY_SCOPE
        if self.detail_once:
            return DETAIL_SCOPE
        if self.reuse:
            return REUSE_SCOPE
        if self.fresh:
            return FRESH_SCOPE
        if self.diagnose:
            return DIAGNOSTIC_SCOPE
        return SAMPLE_SCOPE if self.record_once else "instagram-auth-only"

    def check(self, target):
        from .streamers import validate_account

        root = Path(__file__).resolve().parents[2] / "build" / "ig-live"
        if (not target.dedicated or target.root != root or target != Target.resolve(root)
                or type(self.manual) is not bool or (self.manual and not self.public_once)
                or (self.expires is None) != self.manual
                or (not self.manual and (not math.isfinite(self.expires) or time.time() >= self.expires))
                or self.signing_confirmed is not True or self.reviewed is not True or type(self.record_once) is not bool
                or type(self.diagnose) is not bool or (self.diagnose and self.record_once)
                or type(self.fresh) is not bool or (self.fresh and not self.diagnose)
                or type(self.reuse) is not bool or (self.reuse and not self.record_once)
                or type(self.detail_once) is not bool or (self.detail_once and not self.reuse)
                or type(self.visibility_once) is not bool or (self.visibility_once and not self.detail_once)
                or type(self.public_once) is not bool or (self.public_once and not self.visibility_once)
                or type(self.shared_per_minute) is not int or self.shared_per_minute != AUTH_PER_MINUTE
                or validate_account("instagram", self.account) != self.account):
            raise ExternalHeld("認証試験の専用環境・対象・期限・署名・共有枠・レビューを確認できません")
        target.check_owner()


@dataclass(frozen=True)
class LoginGrant:
    """通常の手動ログイン1手続き。配信者や専用試験の許可とは共有しない。"""

    instance_id: str
    expires: float
    account = "instagram-login"
    scope = "instagram-login"

    def check(self, target):
        if not math.isfinite(self.expires) or time.time() >= self.expires:
            raise ExternalHeld("通常ログインは利用できません")
        self.check_owner(target)

    def check_owner(self, target):
        if not LOGIN_ENABLED or target.dedicated:
            raise ExternalHeld("通常ログインは利用できません")
        try:
            target.check_owner()
            endpoint = read_json(target.endpoint)
            pid = os.getpid()
            created = process_creation_time(pid)
            if (not created or endpoint.get("pid") != pid or endpoint.get("pid_created_at") != created
                    or endpoint.get("instance_id") != self.instance_id
                    or endpoint.get("project_root") != str(target.root)):
                raise ValueError
        except (OSError, ValueError):
            raise ExternalHeld("通常環境の起動世代を確認できません") from None


@dataclass(frozen=True)
class Grant:
    account: str
    host_id: str
    viewer_id: str
    login: str = field(repr=False)
    expires: float
    cdn_hosts: frozenset[str]
    shared_confirmed: bool
    signing_confirmed: bool

    @property
    def scope(self):
        return hashlib.sha256(f"{self.viewer_id}/{self.host_id}".encode("ascii")).hexdigest()

    def check(self):
        if (self.shared_confirmed is not True or self.signing_confirmed is not True
                or not self.cdn_hosts or not self.account or not self.login or not math.isfinite(self.expires)
                or self.expires <= time.time() or not re.fullmatch(r"[1-9][0-9]{0,39}", self.host_id)
                or not re.fullmatch(r"[1-9][0-9]{0,39}", self.viewer_id)):
            raise ExternalHeld("試験対象・期限・署名・共有枠を確認できません")
        for host in self.cdn_hosts:
            check_media_url(f"https://{host}/", self.cdn_hosts)


def denial_reason(data):
    if not isinstance(data, dict):
        return None
    challenge = data.get("challenge")
    if isinstance(challenge, dict) and "/suspended/" in str(challenge.get("url", "")):
        return "instagram_restricted"
    reasons = (data.get("message"), data.get("error_type"))
    if "rate_limit_error" in reasons or "Please wait a few minutes" in str(data.get("message", "")):
        return "rate_limited_429"
    if any(isinstance(value, str) and ("not authorized to view user" in value.casefold()
           or value.casefold() in {"privateaccount", "private_account"}) for value in reasons):
        return "instagram_restricted"
    if any(key in reasons for key in ("feedback_required", "consent_required", "geoblock_required",
                                      "account_suspended", "sentry_block")):
        return "instagram_restricted"
    if any(key in reasons for key in ("login_required", "challenge_required", "checkpoint_required",
                                      "two_factor_required", "bad_password", "invalid_two_factor_code")):
        return "instagram_expired"


def retry_delay(value):
    if re.fullmatch(r"[0-9]{1,10}", value):
        return max(1, int(value))
    try:
        stamp = parsedate_to_datetime(value)
        if stamp.tzinfo is not None:
            return max(1, math.ceil(stamp.timestamp() - time.time()))
    except (ValueError, OverflowError, OSError):
        pass
    return 60


def check_media_url(url, hosts):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.netloc != parts.hostname
            or parts.hostname not in hosts or not re.fullmatch(
                r"(?:[a-z0-9][a-z0-9-]*\.)+(?:cdninstagram\.com|fbcdn\.net)", parts.hostname)
            or parts.fragment or "\\" in url or any(ord(c) <= 32 for c in url)):
        raise ExternalHeld("Instagramの媒体取得先が許可範囲外です")


def shared_control(target, auth=None):
    if type(auth) is AuthGrant:
        auth.check(target)
    else:
        require_live()
    target.check_owner()
    root = Path(__file__).resolve().parents[2]
    local = checked_local_path(configured_path(os.environ["LOCALAPPDATA"]))
    control = checked_local_path(local / "live-recorder-windows" / "control")
    if (not target.dedicated or overlaps(target.root, control)
            or (local / "live-recorder-windows-shared").exists()):
        raise ExternalHeld("試験環境と共通領域を確認できません")
    Target(root, control.parent / "config.toml", control, False).check_owner()
    return control


def _boot_id():
    # Windows SystemBootEnvironmentInformation の先頭は起動ごとの GUID。
    info = ctypes.create_string_buffer(64)
    if ctypes.windll.ntdll.NtQuerySystemInformation(90, info, len(info), None) or not any(info.raw[:16]):
        raise ExternalHeld("起動世代を確認できません")
    return info.raw[:16]


class Trial:
    def __init__(self, path, generation):
        self.path = checked_local_path(Path(path))
        self.generation = generation
        self._locks = ExitStack()
        self._login = None
        key = hashlib.sha256(os.path.normcase(str(self.path)).encode()).hexdigest()
        self._mutex = "Local\\LiveRecorder-Instagram-write-" + key
        self._pending = checked_local_path(self.path.with_name("instagram-denials.sqlite3"))
        self._unknown = checked_local_path(self.path.with_name("instagram-denial-unknown"))
        self._permit = self._mapping(generation)
        self._shutdown_deadline = math.inf

    def begin_shutdown(self, deadline):
        # 新規書込を直ちに禁止する。受理済みの書込の完了は suspend で待つ。
        # 共通期限の末尾100msは排他の解放と回収結果の報告に残す。
        self._shutdown_deadline = min(self._shutdown_deadline, deadline - 0.1)
        self._permit[0] = 0

    @staticmethod
    def _mapping(generation):
        # Windows の名前付き共有メモリ。親が明示的に開くまでは 0（親消失時の再作成も拒否）。
        return mmap.mmap(-1, 1, tagname="Local\\LiveRecorder-Instagram-" + generation)

    @contextmanager
    def _wire(self):
        # Windows mutex は同じスレッドの再入を許す。親・DASH子の間でも
        # 許可の確定から有限の書込完了までを取消と直列化する。
        kernel = ctypes.windll.kernel32
        kernel.CreateMutexW.restype = wintypes.HANDLE
        handle = wintypes.HANDLE(kernel.CreateMutexW(None, False, self._mutex))
        if not handle:
            self._permit[0] = 0
            raise LedgerUnavailable("送信排他を確認できません")
        try:
            wait_ms = int(max(0, min(5, self._shutdown_deadline - monotonic())) * 1000)
            if kernel.WaitForSingleObject(handle, wait_ms) not in (0, 0x80):
                self._permit[0] = 0
                raise LedgerUnavailable("送信排他を取得できません")
            try:
                yield
            finally:
                kernel.ReleaseMutex(handle)
        finally:
            kernel.CloseHandle(handle)

    def suspend(self):
        with self._wire():
            self._permit[0] = 0

    def ensure_permitted(self):
        if self._permit[0] != 1:
            raise TrialHalt("送信許可が無効です", 46)

    def confirm_admission(self, *, receiving=False):
        # 主台帳と送信排他を保持中でも、受信側は独立して拒否を保存できる。
        # 最後の新しい読取を受理時点とする。保留行の削除には主台帳が必要で、
        # checking から確定理由への置換は不可分。書込中まで保留DBを占有しない。
        if self._unknown.exists():
            raise LedgerUnavailable("拒否記録が未確定のため試験を再開できません")
        if self._pending.exists():
            with closing(sqlite3.connect(self._pending, timeout=0)) as pending:
                query = "SELECT 1 FROM pending"
                if receiving:
                    query += " WHERE reason NOT LIKE 'checking:%'"
                if pending.execute(query).fetchone():
                    raise DenialPending("拒否応答を確認中です", transient=True)
        # 読取中に停止要求が届いていれば、共有許可は既に閉じている。
        self.ensure_permitted()

    @contextmanager
    def _budget_lock(self, timeout):
        # 専用試験は取得時から排他。通常ログインは応答待ち・確認コード待ちに他サービスを止めない。
        if not self._login:
            yield timeout
            return
        deadline = monotonic() + timeout
        with ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(exclusive(self.path.parent / "external.lock", create=True))
                    break
                except Busy:
                    remaining = min(deadline, self._shutdown_deadline) - monotonic()
                    if remaining <= 0:
                        raise LedgerUnavailable("共有外部通信ロックが競合しています") from None
                    time.sleep(min(remaining, 0.025))
            yield max(0, min(deadline, self._shutdown_deadline) - monotonic())

    @contextmanager
    def _db(self, *, timeout=2, receiving=False, recovering=False):
        try:
            timeout = max(0, min(timeout, self._shutdown_deadline - monotonic()))
            with self._budget_lock(timeout) as wait, closing(sqlite3.connect(self.path, timeout=wait)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous=FULL")
                # SQLiteのロック待ちは送信排他の外。先に届いた拒否を必ず反映する。
                while True:
                    db.execute("BEGIN IMMEDIATE")
                    with self._wire():
                        if self._unknown.exists():
                            raise LedgerUnavailable("拒否記録が未確定のため試験を再開できません")
                        if self._pending.exists() and self._drain_denials(db, receiving, recovering):
                            continue
                        yield db
                        break
        except sqlite3.Error as exc:
            raise LedgerUnavailable("Instagramの共有枠を確認できません") from exc

    @classmethod
    def acquire(cls, control, expires, *, scope="replay", mono_limit=math.inf, watch_epoch="", on_acquiring=None,
                login=None):
        if not math.isfinite(expires) or time.time() >= expires:
            raise ExternalHeld("試験期限切れ")
        trial = cls(control / "external-budget.sqlite3", uuid.uuid4().hex)
        with ExitStack() as stack:
            if login is None:
                stack.enter_context(exclusive(control / "runtime.lock", create=True))
                stack.enter_context(exclusive(control / "external.lock", create=True))
            else:
                # 通常プロセス自身が起動から停止まで runtime.lock を保持する。
                grant, target = login
                if type(grant) is not LoginGrant or control != target.control or scope != grant.scope:
                    raise ExternalHeld("通常ログインの管理領域が一致しません")
                grant.check(target)
                trial._login = login
            trial._permit[0] = 1
            if on_acquiring:
                on_acquiring(trial)
            with trial._db(recovering=True) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS instagram_trial(
                    id INTEGER PRIMARY KEY CHECK(id=1), scope TEXT NOT NULL, generation TEXT, started REAL, last REAL,
                    deadline REAL, stopped INTEGER DEFAULT 0, record_until REAL, bid TEXT,
                    api INTEGER DEFAULT 0, fbns INTEGER DEFAULT 0, dash INTEGER DEFAULT 0,
                    media_bytes INTEGER DEFAULT 0, connections INTEGER DEFAULT 0)""")
                db.execute("CREATE TABLE IF NOT EXISTS cooldown(scope TEXT PRIMARY KEY, until REAL)")
                db.execute("""CREATE TABLE IF NOT EXISTS instagram_owner(
                    id INTEGER PRIMARY KEY CHECK(id=1), generation TEXT, pid INTEGER, created INTEGER,
                    until_mono REAL, record_mono REAL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS instagram_detail(
                    bid TEXT PRIMARY KEY, due REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0)""")
                if "watch_epoch" not in {c["name"] for c in db.execute("PRAGMA table_info(instagram_detail)")}:
                    db.execute("ALTER TABLE instagram_detail ADD COLUMN watch_epoch TEXT NOT NULL DEFAULT ''")
                db.execute("""CREATE TABLE IF NOT EXISTS instagram_interval(
                    name TEXT PRIMARY KEY, next REAL NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS instagram_clock(
                    id INTEGER PRIMARY KEY CHECK(id=1), boot BLOB, last_mono REAL)""")
                # 旧台帳も消費済み枠を保ったまま移行する。
                for table, column in (("instagram_clock", "started_mono"), ("instagram_interval", "next_mono"),
                                      ("instagram_detail", "due_mono")):
                    if column not in {c["name"] for c in db.execute(f"PRAGMA table_info({table})")}:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} REAL")
                boot = _boot_id()
                mono = monotonic()
                now = time.time()
                previous = db.execute("SELECT * FROM instagram_owner").fetchone()
                clock = db.execute("SELECT * FROM instagram_clock").fetchone()
                row = db.execute("SELECT * FROM instagram_trial").fetchone()
                if row and now < row["last"]:
                    raise ExternalHeld("試験時計が逆行しました")
                same_boot = clock is not None and clock["boot"] == boot
                if row and (not same_boot or clock["started_mono"] is None):
                    # 壁時計だけで前枠を捨てない。拒否でロールバックして待機が永続しないよう、
                    # 旧枠のまま保守的な起点だけを先に永続化する。
                    if not same_boot:
                        db.execute("UPDATE instagram_owner SET until_mono=0")
                        # 旧起動の単調時刻を新起動と比較しない。各短期待機は新枠までに満了する。
                        db.execute("UPDATE instagram_interval SET next_mono=? WHERE name!='cooldown'",
                                   (mono + POLL_SECONDS,))
                        previous = None
                    cooldown = db.execute("SELECT until FROM cooldown WHERE scope='instagram'").fetchone()
                    if cooldown:
                        delay = max(0, cooldown["until"] - row["last"])
                        old = db.execute("SELECT next_mono FROM instagram_interval WHERE name='cooldown'").fetchone()
                        if old and old[0] is not None and clock:
                            delay = max(delay, old[0] - clock["last_mono"])
                        db.execute("""INSERT OR REPLACE INTO instagram_interval(name,next,next_mono)
                                      VALUES('cooldown',?,?)""", (cooldown["until"], mono + delay))
                    if same_boot and mono < clock["last_mono"]:
                        raise ExternalHeld("試験時計の連続性を確認できません")
                    db.execute("INSERT OR REPLACE INTO instagram_clock VALUES(1,?,?,?)", (boot, mono, mono))
                    db.commit()
                    db.execute("BEGIN IMMEDIATE")
                    clock = db.execute("SELECT * FROM instagram_clock").fetchone()
                    same_boot = True
                fresh = not row or now >= row["started"] + TRIAL_SECONDS
                if scope == MANUAL_SCOPE and not fresh:
                    raise ExternalHeld("前の試験開始から10分経過していません")
                if row and fresh and mono < clock["started_mono"] + TRIAL_SECONDS:
                    raise ExternalHeld("前の試験枠の終了を確認できません")
                if fresh:
                    trial.expires = min(expires, now + TRIAL_SECONDS)
                    db.execute("DELETE FROM instagram_interval WHERE name IN ('fbns','fbns-open')")
                    db.execute("DELETE FROM instagram_detail")
                    db.execute("DELETE FROM instagram_interval WHERE name='following'")
                    db.execute("""INSERT OR REPLACE INTO instagram_trial(id,scope,generation,started,last,deadline)
                                  VALUES(1,?,?,?,?,?)""", (scope, trial.generation, now, now, trial.expires))
                else:
                    if row["scope"] != scope:
                        raise ExternalHeld("試験中に視聴者・ホストを変更できません")
                    if (not previous or not clock or clock["boot"] != boot or mono < clock["last_mono"]
                            or not previous["until_mono"] or (row["record_until"] and not previous["record_mono"])):
                        raise ExternalHeld("試験時計の連続性を確認できません")
                    trial.expires = min(expires, row["deadline"])
                    db.execute("UPDATE instagram_trial SET generation=?, deadline=?, last=?", (trial.generation, trial.expires, now))
                # 旧世代の子は親の異常終了直後から拒否。新しい親も期限・残枠を引き継ぐ。
                created = process_creation_time(os.getpid())
                if not created:
                    raise ExternalHeld("試験プロセスを確認できません")
                until = min(mono_limit, mono + trial.expires - now)
                record = None
                if not fresh:
                    until = min(until, previous["until_mono"])
                    if row["record_until"]:
                        record = min(previous["record_mono"], mono + row["record_until"] - now)
                start_mono = mono if fresh or clock["started_mono"] is None else clock["started_mono"]
                db.execute("INSERT OR REPLACE INTO instagram_clock VALUES(1,?,?,?)", (boot, mono, start_mono))
                # 単調時計の根拠がない旧予約だけは、残り時間を短縮しないよう再待機する。
                db.execute("""UPDATE instagram_interval SET next_mono=? + CASE name
                              WHEN 'comment' THEN ? WHEN 'heartbeat' THEN ? WHEN 'fbns' THEN ? ELSE ? END
                              WHERE next_mono IS NULL AND name NOT IN ('following','fbns-open')""",
                           (mono, COMMENT_SECONDS, HEARTBEAT_SECONDS, max(RECONNECT_DELAYS), POLL_SECONDS))
                db.execute("UPDATE instagram_detail SET due_mono=? WHERE used=0 AND due_mono IS NULL", (mono + DETAIL_DELAY,))
                db.execute("INSERT OR REPLACE INTO instagram_owner VALUES(1,?,?,?,?,?)",
                           (trial.generation, os.getpid(), created, until, record))
                # acquire は新しい親の明示開始。旧子を失効させた後に認証をやり直す。
                active = trial._active(db, now, rotating=True)
                trial.started = active["started"]
                trial.until_mono = until
                trial._recover_connection(db, active["connections"], now)
                db.execute("UPDATE instagram_trial SET stopped=0 WHERE stopped=?", (AUTH_PENDING,))
                # 同じ試験枠で通知の詳細待ち中に再起動した場合だけ復元する。
                db.execute("DELETE FROM instagram_detail WHERE used=0 AND watch_epoch<>?", (watch_epoch,))
                pending = db.execute("SELECT * FROM instagram_detail WHERE used=0 ORDER BY due LIMIT 1").fetchone()
                trial.pending_detail = None
                if pending and not active["bid"]:
                    trial.pending_detail = pending["bid"], max(mono, pending["due_mono"], mono + pending["due"] - now)
                trial.confirm_admission()
            trial._locks = stack.pop_all()
        return trial

    def _active(self, db, now, *, rotating=False):
        self.ensure_permitted()
        row = db.execute("SELECT * FROM instagram_trial WHERE generation=?", (self.generation,)).fetchone()
        owner = db.execute("SELECT * FROM instagram_owner WHERE generation=?", (self.generation,)).fetchone()
        mono = monotonic()
        clock = db.execute("SELECT * FROM instagram_clock").fetchone()
        if not row or not owner or process_creation_time(owner["pid"]) != owner["created"]:
            raise TrialHalt("試験所有者または世代が変わりました", 49)
        if (not clock or clock["boot"] != _boot_id() or mono < clock["last_mono"]
                or mono >= owner["until_mono"] or (owner["record_mono"] is not None and mono >= owner["record_mono"])
                or now < row["last"] or now >= row["deadline"]
                or (row["record_until"] is not None and now >= row["record_until"])):
            raise TrialHalt("Instagramの試験枠を利用できません", 48)
        if (row["stopped"] not in (0, AUTH_PENDING)
                or db.execute("SELECT 1 FROM cooldown WHERE scope='instagram' AND until>?", (now,)).fetchone()
                or self._remaining(db, "cooldown", now)):
            raise TrialHalt("Instagramの試験枠を利用できません", 51)
        if row["stopped"] == AUTH_PENDING and not rotating:
            raise ReauthRequired("Instagramの再認証が必要です")
        db.execute("UPDATE instagram_clock SET last_mono=?", (mono,))
        return row

    @contextmanager
    def sending(self, generation, bid=None, interval=None, *, validate=None, retry=False, check_follow=None,
                check_current=None, auth_headers=False):
        # 計上はコミット済み。書込中は取消・世代交代を待たせ、応答待ちの前に解放する。
        with self._db() as db:
            if validate:
                self.ensure_permitted()
                validate()
            row = self._active(db, time.time())
            if generation != row["generation"]:
                raise TrialHalt("送信世代が変わりました", 49)
            if bid and row["bid"] not in (None, bid):
                raise TrialHalt("送信対象が変わりました", 52)
            owner = db.execute("SELECT until_mono,record_mono FROM instagram_owner").fetchone()
            if interval:
                name, seconds = interval
                # FULL同期・最終照合にも時間がかかる。受理できる最終時刻までの
                # 余裕を先に永続化し、異常終了時も実際の受理からの間隔を守る。
                wall, tick = time.time(), monotonic()
                latest, latest_mono = wall + 2, tick + 2
                if not db.execute("""UPDATE instagram_interval SET next=?, next_mono=?
                                     WHERE name=? AND next<=? AND next_mono<=?""",
                                  (latest + seconds, latest_mono + seconds, name,
                                   wall + seconds, tick + seconds)).rowcount:
                    raise LedgerUnavailable("送信間隔の予約を確認できません")
                db.commit()
            if retry:
                self.consume_detail(db, bid)
            self.confirm_admission()
            # 設定DBは試験台帳と別。同期・保留DB読取中の変更も検出し、
            # 受理時に同じ設定版だったことを確認できなければ消費ごと取り消す。
            if check_current:
                check_current()
                self.ensure_permitted()
            now, mono = time.time(), monotonic()
            if (now < row["last"] or now >= row["deadline"] or mono >= owner["until_mono"]
                    or (row["record_until"] is not None and now >= row["record_until"])
                    or (owner["record_mono"] is not None and mono >= owner["record_mono"])):
                raise TrialHalt("Instagramの試験枠を利用できません", 48)
            if interval and (not wall <= now <= latest or not tick <= mono <= latest_mono):
                raise ExternalHeld("送信間隔の確定に時間がかかったため保留しました", transient=True)
            if check_follow:
                check_follow()
            if auth_headers:
                # 両ホスト・二段階認証で共有。書込直前に予約し、送信失敗でも戻さない。
                for index in range(AUTH_PER_MINUTE):
                    slot = f"auth-http:{index}"
                    if not self._remaining(db, slot, now):
                        self._wait_until(db, slot, now, 62)
                        db.commit()
                        break
                else:
                    raise TrialHalt("認証の毎分上限に達しました", 44)
                if monotonic() - mono >= 2 or time.time() >= row["deadline"] or monotonic() >= owner["until_mono"]:
                    raise TrialHalt("認証の送信予約が失効しました", 48)
                self.ensure_permitted()
            if retry:
                db.commit()  # 受理時だけ消費し、書込後の異常終了で再照合を復活させない。
            yield db
            if interval:
                # 書込完了時だけ余裕分を取り除く。送信排他を持って主台帳を待たない。
                # 他の書込と競合した場合も確定済みの長い待機が残る。
                db.execute("PRAGMA busy_timeout=0")
                try:
                    db.execute("""UPDATE instagram_interval SET next=?,next_mono=?
                                  WHERE name=? AND next=? AND next_mono=?""",
                               (now + seconds, mono + seconds, name, latest + seconds, latest_mono + seconds))
                    db.commit()
                except sqlite3.OperationalError:
                    db.rollback()

    def consume_auth_attempt(self):
        # 手動枠は新規の10分枠ごとに1回。従来の単発許可は再起動後も再発行しない。
        with self._db() as db:
            row = self._active(db, time.time())
            if row["scope"] == MANUAL_SCOPE:
                now = time.time()
                if self._remaining(db, MANUAL_SCOPE, now):
                    raise ExternalHeld("この手動試験の許可は使用済みです")
                self._wait_until(db, MANUAL_SCOPE, now, TRIAL_SECONDS)
                return
            permit = row["scope"] if row["scope"] in (*SAMPLE_SCOPES, DIAGNOSTIC_SCOPE, FRESH_SCOPE) else "initial-auth"
            db.execute("CREATE TABLE IF NOT EXISTS instagram_auth_usage(permit TEXT PRIMARY KEY)")
            if not db.execute("INSERT OR IGNORE INTO instagram_auth_usage VALUES(?)", (permit,)).rowcount:
                raise ExternalHeld("認証試験の許可は使用済みです")

    def expire_media(self):
        self._deny("expired")

    def rotate(self):
        """失効時に子の世代を破棄。親の排他・期限・消費・配信を維持する。"""
        generation = uuid.uuid4().hex
        with self._db() as db:
            now = time.time()
            row = self._active(db, now, rotating=True)
            self._recover_connection(db, row["connections"], now)
            db.execute("UPDATE instagram_trial SET generation=?, last=?, stopped=0", (generation, now))
            db.execute("UPDATE instagram_owner SET generation=?", (generation,))
            permit = self._mapping(generation)
            self.confirm_admission()
            db.commit()
            self._permit[0] = 0
            permit[0] = 1
            self._permit = permit
            self.generation = generation
            if self._shutdown_deadline < math.inf:
                self._permit[0] = 0
                self.ensure_permitted()

    def record(self, bid, *, current=None, sample_host=None):
        with self._db() as db:
            if current and not current():
                return None
            mono = monotonic()
            now = time.time()
            row = self._active(db, now)
            if row["bid"] is not None and row["bid"] != bid:
                raise ExternalHeld("試験対象の配信が変わりました")
            if row["scope"] in SAMPLE_SCOPES:
                if not sample_host or row["bid"] is not None or not re.fullmatch("[1-9][0-9]{0,39}", bid):
                    raise ExternalHeld("単発録画は1配信1回だけです")
                check_media_url(f"https://{sample_host}/", (sample_host,))
                db.execute("CREATE TABLE IF NOT EXISTS instagram_sample(id INTEGER PRIMARY KEY, generation TEXT, host TEXT)")
                db.execute("INSERT OR REPLACE INTO instagram_sample VALUES(1,?,?)", (self.generation, sample_host))
                deadline = min(row["deadline"], now + 30)
            else:
                if sample_host:
                    raise ExternalHeld("単発録画の許可がありません")
                deadline = row["record_until"] or min(row["deadline"], now + RECORD_SECONDS)
            db.execute("UPDATE instagram_trial SET bid=?, record_until=?, last=?", (bid, deadline, now))
            db.execute("UPDATE instagram_owner SET record_mono=coalesce(record_mono,?)",
                       (mono + deadline - now,))
            self.confirm_admission()
            if current and not current():
                db.rollback()
                return None
            return deadline

    def check_sample(self, bid, hosts):
        # 子の入力だけでは許可しない。共通台帳・専用親の起動世代・MPDの配信先を固定する。
        with self._db() as db:
            row = self._active(db, time.time())
            if row["scope"] not in SAMPLE_SCOPES or not bid or row["bid"] != bid or not row["record_until"]:
                require_live()
            root = Path(__file__).resolve().parents[2] / "build" / "ig-live"
            target = Target.resolve(root)
            target.check_owner()
            endpoint = read_json(target.endpoint)
            owner = db.execute("SELECT pid,created FROM instagram_owner WHERE generation=?", (self.generation,)).fetchone()
            control = checked_local_path(configured_path(os.environ["LOCALAPPDATA"]) / "live-recorder-windows" / "control")
            host = db.execute("SELECT host FROM instagram_sample WHERE generation=?", (self.generation,)).fetchone()
            if (not target.dedicated or self.path != control / "external-budget.sqlite3"
                    or not owner or endpoint.get("project_root") != str(root)
                    or tuple(owner) != (endpoint.get("pid"), endpoint.get("pid_created_at"))
                    or not host or tuple(hosts) != (host[0],)):
                require_live()

    def following(self, confirmed):
        with self._db() as db:
            self._active(db, time.time())
            db.execute("DELETE FROM instagram_interval WHERE name='following'")
            if confirmed:
                db.execute("INSERT INTO instagram_interval(name,next) VALUES('following',?)", (monotonic() + POLL_SECONDS,))

    def restored_following(self):
        # 同一試験・同じ視聴者とホストで、再照合待ちに限って直近の確定情報を使う。
        with self._db() as db:
            self._active(db, time.time())
            return db.execute("SELECT next FROM instagram_interval WHERE name='following'").fetchone()

    @staticmethod
    def detail_deadlines():
        return time.time() + DETAIL_DELAY, monotonic() + DETAIL_DELAY

    def schedule_detail(self, bid, deadlines, watch_epoch):
        """予約と両時計の期限を同じ取引で取得する。再試行でも起点を動かさない。"""
        with self._db() as db:
            if self._active(db, time.time())["bid"] not in (None, bid):
                raise ExternalHeld("試験対象の配信が変わりました")
            db.execute("INSERT OR IGNORE INTO instagram_detail(bid,due,due_mono,watch_epoch) VALUES(?,?,?,?)",
                       (bid, *deadlines, watch_epoch))
            row = db.execute("SELECT * FROM instagram_detail WHERE bid=?", (bid,)).fetchone()
            return None if row["used"] else self._detail_due(row)

    def detail(self, bid, *, schedule=False, consume=True, watch_epoch=""):
        """通知の再送・再起動でも同じ配信の再照合は一度だけ。"""
        if schedule:
            due = self.schedule_detail(bid, self.detail_deadlines(), watch_epoch)
            return "finished" if due is None else "pending"
        with self._db() as db:
            now = time.time()
            if self._active(db, now)["bid"] not in (None, bid):
                raise ExternalHeld("試験対象の配信が変わりました")
            row = db.execute("SELECT * FROM instagram_detail WHERE bid=?", (bid,)).fetchone()
            if not row:
                return "initial"
            if row["used"]:
                return "finished"
            if now < row["due"] or monotonic() < row["due_mono"]:
                return "pending"
            if consume:
                self.consume_detail(db, bid)
            return "retry"

    @staticmethod
    def consume_detail(db, bid):
        if not db.execute("""UPDATE instagram_detail SET used=1
                           WHERE bid=? AND used=0 AND due<=? AND due_mono<=?""",
                          (bid, time.time(), monotonic())).rowcount:
            raise ExternalHeld("再照合の予約が無効です")

    def discard_detail(self):
        with self._db() as db:
            db.execute("""DELETE FROM instagram_detail WHERE used=0 AND EXISTS(
                SELECT 1 FROM instagram_trial WHERE generation=?)""", (self.generation,))

    @staticmethod
    def _detail_due(due):
        return max(due["due_mono"], monotonic() + max(0, due["due"] - time.time()))

    def detail_due(self, bid):
        with self._db() as db:
            due = db.execute("SELECT due,due_mono FROM instagram_detail WHERE bid=?", (bid,)).fetchone()
            return self._detail_due(due)

    def check(self, bid=None):
        with self._db() as db:
            row = self._active(db, time.time())
            if bid is not None and bid != row["bid"]:
                raise TrialHalt("媒体の配信IDが一致しません", 52)
            return row["bid"]

    def interval_remaining(self, name):
        with self._db() as db:
            now = time.time()
            row = self._active(db, now)
            if name == "fbns" and row["connections"] >= CAPS["connections"]:
                return math.inf
            return self._remaining(db, name, now)

    @staticmethod
    def _remaining(db, name, now):
        due = db.execute("SELECT next,next_mono FROM instagram_interval WHERE name=?", (name,)).fetchone()
        return max(0, due["next"] - now, due["next_mono"] - monotonic()) if due else 0

    @staticmethod
    def _wait_until(db, name, now, seconds):
        db.execute("INSERT OR REPLACE INTO instagram_interval(name,next,next_mono) VALUES(?,?,?)",
                   (name, now + seconds, monotonic() + seconds))

    @staticmethod
    def _recover_connection(db, count, now):
        # 接続中のまま親が消えたときは復旧検出を切断時刻とする。一度だけ確定。
        if db.execute("DELETE FROM instagram_interval WHERE name='fbns-open'").rowcount:
            if 1 <= count <= len(RECONNECT_DELAYS):
                Trial._wait_until(db, "fbns", now, RECONNECT_DELAYS[count - 1])

    def defer_reconnect(self):
        with self._db() as db:
            now = time.time()
            count = self._active(db, now, rotating=True)["connections"]
            self._recover_connection(db, count, now)
            db.execute("UPDATE instagram_trial SET last=?", (now,))
            if count >= CAPS["connections"]:
                return math.inf
            return monotonic() + self._remaining(db, "fbns", now)

    def charge(self, kind, amount=1, *, limit=None, interval=None, bid=None):
        ceiling = CAPS[kind]
        if limit is not None:
            ceiling = min(ceiling, limit)
        with self._db(receiving=kind == "media_bytes") as db:
            now = time.time()
            row = self._active(db, now)
            if bid is not None and row["bid"] not in (None, bid):
                raise TrialHalt("試験対象の配信が変わりました", 52)
            if kind in {"dash", "media_bytes"} and row["record_until"] is None:
                raise TrialHalt("配信が確定していません", 52)
            full = kind == "dash" and row["media_bytes"] >= CAPS["media_bytes"]
            if row["scope"] in SAMPLE_SCOPES:
                if kind in {"connections", "fbns"}:
                    require_live()
                if kind in {"api", "dash"}:
                    full |= row["api"] + row["dash"] + amount > 200
            if not full and type(amount) is int and 0 <= amount <= ceiling - row[kind]:
                if kind == "connections":
                    if db.execute("SELECT 1 FROM instagram_interval WHERE name='fbns-open'").fetchone():
                        raise ExternalHeld("接続中です。切断確認まで待機中です", transient=True)
                    # 接続中の異常終了でも次の試行を前倒ししない。切断確認時に再設定する。
                    interval = ("fbns", RECONNECT_DELAYS[row[kind]] if row[kind] < len(RECONNECT_DELAYS) else 0)
                if interval:
                    name, seconds = interval
                    if self._remaining(db, name, now):
                        raise ExternalHeld("次の送信時刻まで待機中です", transient=True)
                    self._wait_until(db, name, now, seconds)
                if kind == "connections":
                    db.execute("INSERT OR REPLACE INTO instagram_interval(name,next) VALUES('fbns-open',?)", (now,))
                db.execute(f"UPDATE instagram_trial SET {kind}={kind}+?, last=?", (amount, now))
                self.confirm_admission(receiving=kind == "media_bytes")
                return row["started"]
            db.execute("UPDATE instagram_trial SET stopped=1")
        raise TrialHalt("Instagramの試験上限に達しました", 44)

    @contextmanager
    def response_headers(self, started, *, dash=False, reauth=True):
        # 要求ごとに一つ。下位の受信通知と上位の応答（架空応答を含む）で判定を共有する。
        denial = None
        with ExitStack() as stack:
            def received(status, retry_after=""):
                nonlocal denial
                if denial is None:
                    if status == 429:
                        denial = Denial("rate_limited_429", retry_delay(retry_after))
                        self.rate_limited(denial.delay)
                    elif dash and status == 403:
                        denial = Denial("instagram_restricted")
                        self.restrict(started, require_commit=False)
                    elif status in (401, 403):
                        denial = stack.enter_context(self.inspect_denial(status, started, reauth=reauth))
                return denial

            yield received

    @contextmanager
    def inspect_denial(self, status, started, *, reauth=True):
        # 本文受信中も取消・他の拒否の保存は可能。複数の同時応答を個別に確定する。
        token = "checking:" + uuid.uuid4().hex
        self._queue(token, started, 0)
        result = Denial("instagram_expired" if status == 401 else "instagram_restricted")
        try:
            yield result
        finally:
            reason = "restricted"
            if result.reason == "rate_limited_429":
                reason = "429"
            elif result.reason == "instagram_expired" and reauth:
                reason = "expired"
            self._queue(reason, started, result.delay, replace=token)
            self._flush(False)

    def _queue(self, reason, started, delay, *, replace=None):
        # 主台帳・送信排他を待たず、受信側だけで確定する。保留DBを閉じてから
        # _flush するので、主台帳→送信排他→保留DB の順序を逆転させない。
        try:
            with closing(sqlite3.connect(self._pending)) as pending, pending:
                pending.execute("PRAGMA synchronous=FULL")
                pending.execute("BEGIN IMMEDIATE")
                pending.execute("""CREATE TABLE IF NOT EXISTS pending(
                    reason TEXT, generation TEXT, started REAL, until REAL, mono REAL, boot BLOB, delay REAL)""")
                if replace:
                    pending.execute("DELETE FROM pending WHERE reason=?", (replace,))
                pending.execute("INSERT INTO pending VALUES(?,?,?,?,?,?,?)",
                                (reason, self.generation, started, time.time() + delay,
                                 monotonic() + delay, _boot_id(), delay))
        except (sqlite3.Error, ExternalHeld) as exc:
            self._permit[0] = 0
            # 待機時間すら不明なら次の試験枠でも自動解除しない。
            try:
                write_new(self._unknown, b"denial unresolved\n")
            except FileExistsError:
                pass
            except (OSError, ValueError):
                raise LedgerUnavailable("停止と未確定記録を保存できません") from None
            raise LedgerUnavailable("停止を保存できません") from exc

    def _deny(self, reason, *, started=None, delay=0, require_commit=False):
        self._queue(reason, started, delay)
        self._flush(require_commit)

    def _flush(self, require_commit):
        try:
            with self._db(timeout=2 if require_commit else 0, receiving=True):
                pass
        except LedgerUnavailable:
            if require_commit:
                raise

    def _drain_denials(self, db, receiving, recovering):
        timeout = max(0, min(5, self._shutdown_deadline - monotonic()))
        with closing(sqlite3.connect(self._pending, timeout=timeout)) as pending, pending:
            # 選択後に到着した拒否を確定済みの行と一緒に消さない。
            pending.execute("BEGIN IMMEDIATE")
            if recovering:
                # 親の両排他を再取得した時点で未確定の拒否が残れば、当該試験を再開しない。
                pending.execute("UPDATE pending SET reason='restricted' WHERE reason LIKE 'checking:%'")
            rows = pending.execute("SELECT * FROM pending WHERE reason NOT LIKE 'checking:%'").fetchall()
            if not rows:
                if not receiving and pending.execute("SELECT 1 FROM pending").fetchone():
                    raise DenialPending("拒否応答を確認中です", transient=True)
                return
            for reason, generation, started, until, mono, boot, delay in rows:
                if reason == "expired":
                    db.execute("UPDATE instagram_trial SET stopped=? WHERE generation=? AND stopped=0",
                               (AUTH_PENDING, generation))
                elif reason == "restricted":
                    db.execute("UPDATE instagram_trial SET stopped=1 WHERE started=?", (started,))
                elif reason == "stop":
                    db.execute("UPDATE instagram_trial SET stopped=1 WHERE generation=?", (generation,))
                elif reason == "429":
                    if boot != _boot_id():
                        mono = monotonic() + delay
                    db.execute("UPDATE instagram_trial SET stopped=1")
                    db.execute("""INSERT INTO cooldown(scope,until) VALUES('instagram',?)
                        ON CONFLICT(scope) DO UPDATE SET until=MAX(until,excluded.until)""", (until,))
                    db.execute("""INSERT INTO instagram_interval(name,next,next_mono) VALUES('cooldown',?,?)
                        ON CONFLICT(name) DO UPDATE SET next=MAX(next,excluded.next),
                        next_mono=MAX(next_mono,excluded.next_mono)""", (until, mono))
                else:
                    raise ExternalHeld("停止理由を照合できません")
            db.commit()
            pending.execute("DELETE FROM pending WHERE reason NOT LIKE 'checking:%'")
        return True

    def rate_limited(self, retry_after):
        self._deny("429", delay=max(1, retry_after))

    def stop(self):
        self._deny("stop")

    def restrict(self, started, *, require_commit=True):
        # 送信済み要求への拒否は認証世代をまたぐが、後続の別試験には適用しない。
        self._deny("restricted", started=started, require_commit=require_commit)

    def release(self):
        try:
            if self._permit[0]:
                self.suspend()
            with self._db(receiving=True) as db:
                db.execute("UPDATE instagram_trial SET generation=NULL WHERE generation=?", (self.generation,))
        finally:
            self._locks.close()

    def retry_login_release(self):
        # 期限後も送信を再開せず、この起動世代が残した台帳の解除だけを許す。
        if not self._login or self._permit[0]:
            raise ExternalHeld("通常ログインの終了を確認できません")
        grant, target = self._login
        grant.check_owner(target)
        with self._db(receiving=True) as db:
            db.execute("UPDATE instagram_trial SET generation=NULL WHERE generation=? AND scope=?",
                       (self.generation, grant.scope))

    def retry_auth_release(self):
        # 送信許可・SDK・排他は既に閉鎖済み。再取得できた場合だけ旧世代の後始末を行う。
        if self._permit[0]:
            raise ExternalHeld("認証試験の終了を確認できません")
        root = Path(__file__).resolve().parents[2]
        Target(root, self.path.parent.parent / "config.toml", self.path.parent, False).check_owner()
        with exclusive(self.path.parent / "runtime.lock"), exclusive(self.path.parent / "external.lock"):
            with self._db(receiving=True) as db:
                scopes = ("instagram-auth-only", *SAMPLE_SCOPES, DIAGNOSTIC_SCOPE, FRESH_SCOPE)
                marks = ",".join("?" for _ in scopes)
                db.execute(f"UPDATE instagram_trial SET generation=NULL WHERE generation=? AND scope IN ({marks})",
                           (self.generation, *scopes))
