"""画面・APIの理由に出す失敗の文言。例外文は出さず、詳細は呼び出し側がログに残す。"""

from __future__ import annotations

import re
import socket

import httpx

from .files import file_failure_reason

LOG_HINT = "詳しくはログを確認してください"

# 保存済みの短い理由コード（先頭の ":" より前）の表示名。
_CODE_LABELS = {
    "instagram_unset": "認証未設定です。設定の認証情報を確認してください",
    "instagram_expired": "認証が失効しました。設定の認証情報から再認証してください",
    "instagram_revoked": "試験許可が無効または期限切れです",
    "instagram_restricted": "公開範囲またはホストの権限により停止しました",
    "instagram_unknown": "配信状態の確認待ちです",
    "instagram_budget": "通信枠の回復待ちです",
    "instagram_poll_wait": "配信状態を確認できる次の時刻まで待機しています",
    "instagram_disconnected": "通知切断中・配信状態の確認待ちです",
    "instagram_follow_unknown": "フォロー状態を確認できないため監視を保留しています",
    "instagram_poll_unset": "未フォローの配信者を個別に確認する通信間隔が未設定です",
    "instagram_detail_pending": "配信開始を検知しました。30秒後に配信情報を再確認します",
    "instagram_detail_unavailable": "配信情報を再確認しましたが、録画用の映像を確認できません",
    "instagram_guest": "ゲスト参加中です。録画はホストに帰属します",
    "instagram_comment": "Instagramのコメント収集が中断しました",
    "rate_limited_429": "アクセスが制限されています（429）",
    "http_403_unconfirmed": "アクセスが拒否されました（403）",
    "external_probe_not_enabled": "外部への確認が無効です",
    "identity_unconfirmed": "IDを確認できません",
    "twitcasting_credentials_unset": "ツイキャスの認証情報が未設定です",
    "empty_recording_attempt": "録画データがありません",
    "recording_attempt_failed": "録画を開始できませんでした",
    "finalize_failed": "録画ファイルを確定できませんでした",
    "retry_denied": "再試行の上限に達しました",
    "signing_connect_error": "署名サービスに接続できません",
    "sign_rejected": "署名サービスに拒否されました",
    "connect_timeout": "接続が時間内に終わりませんでした",
    "preroll_only": "配信前の映像だけでした",
    "failed": LOG_HINT,
    "comment_failed": LOG_HINT,
}
_CODE = re.compile(r"([a-z0-9_]+)(?::.*)?", re.DOTALL)


def network_failure_reason(exc: BaseException, peer: str) -> str | None:
    """通信の失敗なら原因の文を返す。通信以外は None。"""
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return f"{peer}との通信が時間内に終わりませんでした。接続を確認して再試行してください"
    if isinstance(exc, (httpx.TransportError, ConnectionError, socket.gaierror)):
        return f"{peer}に接続できません。インターネット接続を確認して再試行してください"
    return None


def capture_failure_reason(exc: BaseException) -> str:
    """録画・コメント取得・配信確認の例外を、画面に出す文にする。"""
    return network_failure_reason(exc, "配信サービス") or file_failure_reason(
        exc, action="書き込め", fallback=LOG_HINT,
    )


def stored_reason_label(reason: str | None, fallback: str | None = None) -> str:
    """保存してある理由（短いコード、または診断用の文）を画面に出す文にする。

    表示名のない内部コードは、`fallback` が無ければコードのまま出す。コードの後ろの診断文は出さない。
    """
    if not reason:
        return ""
    if match := re.fullmatch(r"http_(\d{3})", reason):
        return f"HTTP {match[1]} エラー"
    if code := _CODE.fullmatch(reason):
        if label := _CODE_LABELS.get(code[1]):
            return label
        return fallback or (reason if re.fullmatch(r"[a-z0-9_:]+", reason) else code[1])
    # 文は、アプリが書いた日本語だけを残す（OSの例外文は落とし、フルパスは取り除く）。
    return file_failure_reason(RuntimeError(reason), fallback=fallback or LOG_HINT)


def media_tools_reason(exc: BaseException) -> str:
    """FFmpeg/ffprobe を使えない理由。"""
    if isinstance(exc, OSError):
        return "実行ファイルが見つからないか起動できません。設定のFFmpegの場所を確認してください"
    return file_failure_reason(exc, fallback="設定のFFmpegの場所を確認してください")
