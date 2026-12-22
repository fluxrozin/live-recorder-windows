"""配信者プロファイル（段階1：候補の提示）。

配信者（サービス横断の人物単位）に、利用者が確認した本人の声の特徴量だけを保存し、
録画の区間でプロファイルに近い試聴候補を混在の兆候に応じて並べる。音声は保存せず、自動では追加しない。
候補は参照サンプルではない。利用者が聴いて選んだ発話だけが従来どおり `T01:sample` になる。
特徴量は DB と作業用の一時領域以外（ログ・API応答・画面）へ出さない。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import sqlalchemy as sa

from .database import (
    EXTERNAL_ORIGIN,
    EXTERNAL_PLATFORMS,
    broadcasts,
    segments,
    sessions,
    speaker_profile_samples,
    speaker_profiles,
    streamers,
)
from .extended_ass_audio import evaluate_sample_quality, l2_normalize
from .files import checked_local_path, file_identity, session_work_lock
from .logs import stored_reason
from .maintenance import archive_delete_phase, list_deleted_voice, record_deleted_voice
from .media import Job, MediaInterrupted, MediaTools, child_environment
from .models import ALLOWED_MODELS, EXTENDED_ASS_REQUIRED_MODELS
from .profile_worker import decode_vector, encode_vector
from .streamers import MAX_DISPLAY_NAME, StreamerError, validate_display_name
from .subtitles import (
    _cut_wav,
    _overlapping_cue_indices,
    read_register_overlaps,
    read_transcript,
    read_transcript_overlaps,
    save_transcript_overlaps,
    speech_generation,
)

logger = logging.getLogger("live_recorder.voice")

WESPEAKER = "wespeaker-resnet34-lm"
PYANNOTE = "pyannote-seg-3"
MODEL_SHA256 = ALLOWED_MODELS[WESPEAKER]["sha256"]["voxceleb_resnet34_LM.onnx"]
FEATURE_VERSION = "kaldi-fbank80-v1"
# 照合に使えるのは、現在のモデルで検査を通った本人の発話がこの件数以上あるとき（段階0の実測）
MIN_SAMPLES = 10
MAX_SAMPLES = 100
MAX_BATCH = 20
MAX_SOURCE_MS = 30_000
MAX_CANDIDATE_RESULTS = 20
# 登録時の品質検査（evaluate_sample_quality）が「混線」とする重なり率。事前の表示にだけ使う
OVERLAP_LIMIT = 0.35
WORK_PREFIX = ".voice-profile-"


# 声のサンプル分布図（配信者パネル・DESIGN。契約は docs/extended-ass-design.md#speaker-profile-map）
MAP_MIN = 3  # 図を描くのに要る現行モデルのサンプル件数
RARE_MIN = 5  # 「珍しい声」の印の判定に要る現行モデルのサンプル件数
RARE_K = 4.0  # leave-one-out 類似が 中央値 − K×MAD 未満を「珍しい声」の印とする（絶対の下限は使わない。取り違えの判定ではない）
RARE_MAD_FLOOR = 0.01  # MAD がほぼ0のとき、わずかな差を外れ値にしないための下限
BIAS_SHARE = 0.5  # 1本の録画の占める割合がこれを超えたら偏りの警告（占有率の計算は件数）
MAP_SOURCES = 8  # 色を割り当てる出典録画の数。残りは「その他」にまとめる
MAP_W, MAP_H, MAP_PAD = 360, 220, 24  # SVG の viewBox と余白


def _mds_layout(unit: np.ndarray) -> tuple[np.ndarray, float | None]:
    """L2正規化済みの行から、コサイン距離の古典的MDSで2次元の座標と寄与率を作る。

    コサイン距離 `1 - cos` は単位ベクトルの距離の二乗の半分なので、B = -J·D·J がそのまま
    二重中心化のグラム行列になる。符号は各軸の絶対値が最大の成分を正にして固定する。
    原点は全サンプルの平均（重心と同じ向き）になる。"""
    n = len(unit)
    dist = np.clip(1.0 - unit @ unit.T, 0.0, None)
    centering = np.eye(n) - np.ones((n, n)) / n
    gram = -centering @ dist @ centering
    values, vectors = np.linalg.eigh((gram + gram.T) / 2)
    coords = np.zeros((n, 2))
    for slot, index in enumerate(np.argsort(values)[::-1][:2]):
        if values[index] <= 1e-9:
            continue
        axis = vectors[:, index] * np.sqrt(values[index])
        if axis[int(np.argmax(np.abs(axis)))] < 0:
            axis = -axis
        coords[:, slot] = axis
    positive = float(values[values > 1e-9].sum())
    fit = float(np.sort(values)[::-1][:2].clip(min=0).sum()) / positive if positive > 0 else None
    return coords, fit


def _leave_one_out(unit: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """各サンプルと、(a) 全体の重心 (b) そのサンプルを除いた重心 とのコサイン類似。"""
    total = unit.sum(axis=0)
    rest = total - unit
    norm = np.linalg.norm(rest, axis=1)
    loo = np.einsum("ij,ij->i", unit, rest) / np.where(norm > 1e-12, norm, 1.0)
    center = unit @ l2_normalize(total).astype(np.float64)
    return center, loo


def _rare_flags(loo: np.ndarray) -> tuple[np.ndarray, float | None]:
    """中央値 − K×MAD 未満を「珍しい声」とする（網羅の目安）。元の次元の類似度で判定し、2次元配置の距離は使わない。"""
    if len(loo) < RARE_MIN:
        return np.zeros(len(loo), dtype=bool), None
    median = float(np.median(loo))
    mad = float(np.median(np.abs(loo - median)))
    threshold = median - RARE_K * max(mad, RARE_MAD_FLOOR)
    return loo < threshold, threshold


def sample_distribution(samples: list[dict], vectors: dict[str, np.ndarray]) -> dict:
    """声のサンプル分布図の内容。特徴量は返さず、座標・類似度・件数だけにする。

    samples は `VoiceProfiles.profile` のサンプル一覧、vectors はサンプルIDごとの特徴量。
    現行モデルのサンプルだけを使う（旧モデルは同じ空間で比べられない）。"""
    current = [s for s in samples if s["current"]]
    result = {
        "state": "none" if not current else "few" if len(current) < MAP_MIN else "ok",
        "current": len(current), "stale": len(samples) - len(current), "required": MIN_SAMPLES,
        "map_min": MAP_MIN, "rare_min": RARE_MIN, "width": MAP_W, "height": MAP_H, "points": [], "sources": [], "other": None, "center": None,
        "bias": None, "top_pct": None, "rare": 0, "rare_judged": False, "fit": None,
    }
    if len(current) < MAP_MIN:
        return result
    unit = np.stack([l2_normalize(vectors[s["id"]]).astype(np.float64) for s in current])
    coords, fit = _mds_layout(unit)
    center_sim, loo = _leave_one_out(unit)
    rare, _threshold = _rare_flags(loo)
    extent = np.abs(coords).max(axis=0)
    scale = min(
        ((MAP_W / 2 - MAP_PAD) / extent[0]) if extent[0] > 1e-9 else float("inf"),
        ((MAP_H / 2 - MAP_PAD) / extent[1]) if extent[1] > 1e-9 else float("inf"),
    )
    scale = 0.0 if scale == float("inf") else scale

    groups: dict[str, list[int]] = {}
    for index, sample in enumerate(current):
        groups.setdefault(sample["session_id"], []).append(index)
    ordered = sorted(groups.items(), key=lambda item: (
        -len(item[1]), current[item[1][0]]["recorded_at"] is None, current[item[1][0]]["recorded_at"] or "", item[0],
    ))
    color_of = {key: slot for slot, (key, _) in enumerate(ordered[:MAP_SOURCES])}
    total = len(current)
    for key, members in ordered[:MAP_SOURCES]:
        head = current[members[0]]
        result["sources"].append({
            "session_id": key, "color": color_of[key], "count": len(members), "share": len(members) / total,
            "pct": round(100 * len(members) / total), "recorded_at": head["recorded_at"],
            "platform": head["platform"], "account": head["account"],
            "external_title": head.get("external_title"), "date_only": head.get("date_only"),
        })
    rest = ordered[MAP_SOURCES:]
    if rest:
        count = sum(len(members) for _, members in rest)
        result["other"] = {"recordings": len(rest), "count": count, "share": count / total, "pct": round(100 * count / total)}

    for index, sample in enumerate(current):
        result["points"].append({
            "id": sample["id"], "cue": sample["cue"], "session_id": sample["session_id"],
            "x": round(MAP_W / 2 + scale * float(coords[index, 0]), 1),
            "y": round(MAP_H / 2 - scale * float(coords[index, 1]), 1),
            "r": round(3.5 + 4.5 * min(sample["speech_ms"], 8000) / 8000, 1),
            "color": color_of.get(sample["session_id"]),
            "center_sim": round(float(center_sim[index]), 2), "loo_sim": round(float(loo[index]), 2),
            "rare": bool(rare[index]),
            "recorded_at": sample["recorded_at"], "platform": sample["platform"],
            "external_title": sample.get("external_title"), "date_only": sample.get("date_only"),
        })
    result["center"] = {"x": MAP_W / 2, "y": MAP_H / 2}
    result["rare"] = int(rare.sum())
    result["rare_judged"] = total >= RARE_MIN
    result["fit"] = None if fit is None else round(100 * fit)
    top = ordered[0][1]
    result["top_pct"] = round(100 * len(top) / total)
    if len(ordered) == 1:
        result["bias"] = "single"
    elif len(top) / total > BIAS_SHARE:
        result["bias"] = "dominant"
    return result


def profile_sessions_condition(profile_id: str, *, listed_only: bool = True):
    """配信者に属する録画の条件。通常録画は録画のアカウント経由、外部動画は直接指定。
    既定（listed_only=True）は `_account_of_session` と同じ解決で、登録中・未アーカイブの streamers 行だけを辿る
    （声の照合・一括再生成の起動・取消の対象）。listed_only=False は、一覧から外した（登録解除・アーカイブした）
    アカウントの録画も含める（パネルの録画一覧と一括再生成の計画で、対象外の理由を示すため）。"""
    broadcast, account, owner = broadcasts.alias(), streamers.alias(), sessions.alias()
    linked = sa.select(owner.c.id).select_from(
        owner.join(broadcast, owner.c.broadcast_id == broadcast.c.id).join(
            account, sa.and_(account.c.platform == broadcast.c.platform, account.c.normalized_id == broadcast.c.account),
        )
    ).where(account.c.speaker_profile_id == profile_id)
    if listed_only:
        linked = linked.where(account.c.registered.is_(True), account.c.archived_at.is_(None))
    return sa.or_(
        sa.and_(sessions.c.origin == EXTERNAL_ORIGIN, sessions.c.speaker_profile_id == profile_id),
        sa.and_(sessions.c.origin != EXTERNAL_ORIGIN, sessions.c.id.in_(linked)),
    )


class VoiceError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _is_current(row) -> bool:
    return row.model_sha256 == MODEL_SHA256 and row.feature_version == FEATURE_VERSION


def _vector(row) -> np.ndarray:
    return np.frombuffer(row.embedding, dtype="<f4").astype(np.float32)


def _centroid(vectors: list[np.ndarray]) -> np.ndarray:
    return l2_normalize(np.mean(vectors, axis=0))


def profile_status(rows: list) -> dict:
    """サンプル一覧から、画面と照合可否に使う状態を作る。"""
    usable = sum(1 for row in rows if _is_current(row))
    total = len(rows)
    if usable >= MIN_SAMPLES:
        state = "ready"
    elif total == 0:
        state = "none"
    elif usable < total:
        state = "mismatch"
    else:
        state = "building"
    return {"state": state, "usable": usable, "total": total, "stale": total - usable, "required": MIN_SAMPLES}


class VoiceProfiles:
    def __init__(
        self, engine, settings: dict, models, events, *, control_dir: Path, work_dir: Path | None,
        migration_running=None, worker_fn=None, tools_fn=None,
    ):
        self.engine = engine
        self.settings = settings
        self.models = models
        self.events = events
        self.control_dir = Path(control_dir)
        self.work_dir = Path(work_dir) if work_dir else Path(tempfile.gettempdir())
        self.migration_running = migration_running or (lambda: False)
        self.worker_fn = worker_fn
        self.tools_fn = tools_fn or self._resolve_tools
        self._job = threading.Lock()  # 推論は同時に1件
        self._state_lock = threading.Lock()
        # 削除の記録・物理削除と、登録の書込を直列にする
        self._store_lock = threading.Lock()
        self._candidates: dict[str, dict] = {}
        self._overlaps: dict[str, dict] = {}  # 区間ごとの重なり率（事前検査と登録時の実測。メモリだけ）
        self._active: dict | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cleanup_residue()

    def _cleanup_residue(self) -> None:
        """前回の異常終了で残った作業フォルダ（特徴量の一時ファイルを含みうる）を消す。"""
        if not self.work_dir.is_dir():
            return
        for entry in self.work_dir.glob(f"{WORK_PREFIX}*"):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)

    def _set_active(
        self, kind: str, label: str, *, session_id: str | None = None, segment_id: str | None = None,
    ) -> None:
        with self._state_lock:
            self._active = {"kind": kind, "label": label, "session_id": session_id, "segment_id": segment_id}

    def _clear_active(self) -> None:
        with self._state_lock:
            self._active = None

    def active_job(self) -> dict | None:
        """実行中の声の処理（重なり検査・候補照合・登録・再抽出）。無ければ None。"""
        with self._state_lock:
            return dict(self._active) if self._active is not None else None

    def stop(self) -> None:
        self._stop.set()
        with self._state_lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=15)

    def _start_background_locked(self, kind, label, segment_id, session_id, target, args):
        """_job 取得済み。停止担当と同じ _state_lock 内で起動し、成功時だけ実行中にする。"""
        if self._stop.is_set():
            raise VoiceError(503, "停止処理中のため操作を受け付けません")
        thread = threading.Thread(target=target, args=args, name=f"voice-{kind}", daemon=True)
        thread.start()
        self._thread = thread
        self._active = {"kind": kind, "label": label, "session_id": session_id, "segment_id": segment_id}

    # ------------------------------------------------------------------ 参照

    def _sample_rows(self, connection, profile_id: str) -> list:
        deleted = list_deleted_voice(self.control_dir, "sample")
        rows = connection.execute(
            sa.select(speaker_profile_samples)
            .where(speaker_profile_samples.c.profile_id == profile_id)
            .order_by(
                speaker_profile_samples.c.verified_at, speaker_profile_samples.c.source_session_id,
                speaker_profile_samples.c.source_segment_no, speaker_profile_samples.c.source_start_ms,
                speaker_profile_samples.c.id,
            )
        ).all()
        return [row for row in rows if row.id not in deleted]

    def list_profiles(self) -> list[dict]:
        with self.engine.connect() as connection:
            profiles = connection.execute(sa.select(speaker_profiles).order_by(speaker_profiles.c.name)).all()
            accounts = connection.execute(
                sa.select(streamers).where(streamers.c.speaker_profile_id.is_not(None)).order_by(streamers.c.id)
            ).all()
            result = []
            for profile in profiles:
                result.append({
                    "id": profile.id, "name": profile.name,
                    "accounts": [dict(row._mapping) for row in accounts if row.speaker_profile_id == profile.id],
                    "status": profile_status(self._sample_rows(connection, profile.id)),
                })
        return result

    def profile(self, profile_id: str) -> dict:
        """配信者パネル用の内容。特徴量は含めない。"""
        with self.engine.connect() as connection:
            profile = self._require_profile(connection, profile_id)
            accounts = [dict(row._mapping) for row in connection.execute(
                sa.select(streamers).where(streamers.c.speaker_profile_id == profile_id)
                .order_by(streamers.c.platform, streamers.c.id)
            )]
            rows = self._sample_rows(connection, profile_id)
            sources = {
                row.id: row for row in connection.execute(
                    sa.select(
                        segments.c.id, segments.c.state, segments.c.path, segments.c.session_id,
                        sessions.c.started_at, sessions.c.started_at_known, sessions.c.origin,
                        sessions.c.external_title, sessions.c.external_metadata, broadcasts.c.platform, broadcasts.c.account,
                    ).select_from(
                        segments.join(sessions, segments.c.session_id == sessions.c.id)
                        .outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)
                    ).where(segments.c.id.in_({row.source_segment_id for row in rows}))
                )
            }
        samples = []
        for row in rows:
            source = sources.get(row.source_segment_id)
            external = source is not None and source.origin == EXTERNAL_ORIGIN
            samples.append({
                "id": row.id, "session_id": row.source_session_id, "segment_id": row.source_segment_id,
                "segment_no": row.source_segment_no, "cue": row.source_cue,
                "start_ms": row.source_start_ms, "end_ms": row.source_end_ms,
                "speech_ms": row.effective_speech_ms, "verified_at": row.verified_at,
                "current": _is_current(row),
                "available": bool(source and source.state == "valid" and source.path),
                "recorded_at": source.started_at if source and source.started_at_known else None,
                "external_title": (source.external_title or "無題") if external else None,
                "date_only": external and (source.external_metadata or {}).get("date_source") in ("filename-date", "manual-date"),
                "platform": source.platform if source else None,
                "account": source.account if source else None,
            })
        return {
            "id": profile.id, "name": profile.name, "accounts": accounts, "samples": samples,
            "status": profile_status(rows),
            "distribution": sample_distribution(samples, {row.id: _vector(row) for row in rows if _is_current(row)}),
            "recording_count": len({row.source_session_id for row in rows}),
            "speech_ms": sum(row.effective_speech_ms for row in rows),
        }

    def suggestions(self, accounts: list[dict]) -> list[dict]:
        """未所属で、正規IDか表示名が同じアカウント。候補として示すだけで、結び付けない。"""
        ids = {str(row["normalized_id"]).casefold() for row in accounts}
        names = {str(row["display_name"]).casefold() for row in accounts}
        own = {row["id"] for row in accounts}
        with self.engine.connect() as connection:
            rows = connection.execute(sa.select(streamers).where(
                streamers.c.speaker_profile_id.is_(None), streamers.c.registered.is_(True),
                streamers.c.archived_at.is_(None),
            ).order_by(streamers.c.platform, streamers.c.id)).all()
        return [
            dict(row._mapping) for row in rows
            if row.id not in own and (row.normalized_id.casefold() in ids or row.display_name.casefold() in names)
        ]

    def _require_profile(self, connection, profile_id: str):
        row = connection.execute(sa.select(speaker_profiles).where(speaker_profiles.c.id == profile_id)).first()
        if row is None or profile_id in list_deleted_voice(self.control_dir, "profile"):
            raise VoiceError(404, "配信者が見つかりません")
        return row

    def _linkable_account(self, connection, streamer_id: int):
        row = connection.execute(sa.select(streamers).where(streamers.c.id == streamer_id)).first()
        if row is None or not row.registered or row.archived_at is not None:
            raise VoiceError(404, "登録中のアカウントが見つかりません")
        return row

    def _account_of_session(self, connection, session_id: str):
        """録画のアカウント（登録中・未アーカイブの streamers 行）と録画の行。"""
        recorded = connection.execute(
            sa.select(
                sessions.c.ended_at, sessions.c.recording_state, sessions.c.origin, sessions.c.speaker_profile_id,
                broadcasts.c.platform, broadcasts.c.account,
            )
            .select_from(sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
            .where(sessions.c.id == session_id)
        ).first()
        if recorded is None:
            raise VoiceError(404, "録画が見つかりません")
        if recorded.origin == EXTERNAL_ORIGIN:
            # 外部動画は架空のアカウントを持たない。利用者が直接指定した配信者を、録画のアカウントと同じ形で返す。
            return recorded, SimpleNamespace(id=None, speaker_profile_id=recorded.speaker_profile_id)
        account = connection.execute(sa.select(streamers).where(
            streamers.c.platform == recorded.platform, streamers.c.normalized_id == recorded.account,
            streamers.c.registered.is_(True), streamers.c.archived_at.is_(None),
        )).first()
        return recorded, account

    # ------------------------------------------------------------------ 配信者とアカウント

    @staticmethod
    def _name(raw, fallback: str = "") -> str:
        if raw is not None and not isinstance(raw, str):
            raise VoiceError(422, "配信者名が不正です")
        try:
            name = validate_display_name(raw, fallback)
        except StreamerError:
            raise VoiceError(422, f"配信者名は制御文字を含めず{MAX_DISPLAY_NAME}文字以内で入力してください") from None
        if not name:
            raise VoiceError(422, "配信者名を入力してください")
        return name

    def create(self, name, streamer_id: int) -> str:
        profile_id = uuid.uuid4().hex
        with self.engine.begin() as connection:
            account = self._linkable_account(connection, streamer_id)
            if account.speaker_profile_id is not None:
                raise VoiceError(409, "このアカウントは別の配信者に結び付いています")
            now = _now()
            connection.execute(speaker_profiles.insert().values(
                id=profile_id, name=self._name(name, account.display_name), version=1, created_at=now, updated_at=now,
            ))
            connection.execute(streamers.update().where(streamers.c.id == streamer_id).values(
                speaker_profile_id=profile_id,
            ))
        self.events.notify("streamers", "speech")
        return profile_id

    def rename(self, profile_id: str, name) -> None:
        with self.engine.begin() as connection:
            self._require_profile(connection, profile_id)
            connection.execute(speaker_profiles.update().where(speaker_profiles.c.id == profile_id).values(
                name=self._name(name), updated_at=_now(),
            ))
        self.events.notify("streamers", "speech")

    def link(self, streamer_id: int, profile_id: str) -> None:
        with self.engine.begin() as connection:
            self._require_profile(connection, profile_id)
            account = self._linkable_account(connection, streamer_id)
            if account.speaker_profile_id not in (None, profile_id):
                raise VoiceError(409, "このアカウントは別の配信者に結び付いています。先に解除してください")
            connection.execute(streamers.update().where(streamers.c.id == streamer_id).values(
                speaker_profile_id=profile_id,
            ))
        self.events.notify("streamers", "speech")

    def unlink(self, streamer_id: int) -> None:
        with self._store_lock, self.engine.begin() as connection:
            connection.execute(streamers.update().where(streamers.c.id == streamer_id).values(speaker_profile_id=None))
        self.events.notify("streamers", "speech")

    def assign_external(
        self, session_id: str, expected_profile_id: str | None, profile_id: str | None,
        platform_change: tuple[str | None, str | None] | None = None,
    ) -> dict:
        """配信者と配信サービスをまとめて変更する。確認済みの声や公開済みの字幕は移さない。"""
        self._require_idle_storage()
        with session_work_lock(session_id), self._store_lock, self.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            current = connection.execute(sa.select(sessions.c.speaker_profile_id, sessions.c.external_metadata).where(
                sessions.c.id == session_id, sessions.c.origin == EXTERNAL_ORIGIN,
            )).first()
            if current is None:
                raise VoiceError(404, "外部動画が見つかりません")
            if current.speaker_profile_id != expected_profile_id:
                raise VoiceError(409, "配信者の指定が変わりました。画面を開き直してください")
            changes = {"speaker_profile_id": profile_id}
            if platform_change is not None:
                expected, platform = platform_change
                if any(p is not None and p not in EXTERNAL_PLATFORMS for p in platform_change):
                    raise VoiceError(422, "配信サービスの指定が不正です")
                metadata = dict(current.external_metadata or {})
                if metadata.get("platform") != expected:
                    raise VoiceError(409, "配信サービスが変わりました。画面を開き直してください")
                if platform:
                    metadata["platform"] = platform
                else:
                    metadata.pop("platform", None)
                changes["external_metadata"] = metadata
            if profile_id is not None:
                self._require_profile(connection, profile_id)
            busy = ("pending", "running", "publishing")
            if connection.scalar(sa.select(segments.c.id).where(
                segments.c.session_id == session_id,
                sa.or_(segments.c.speech_state.in_(busy), segments.c.ass_state.in_(busy)),
            )):
                raise VoiceError(409, "字幕の処理が完了するか中止してから、配信者・配信サービスを変更してください")
            connection.execute(sessions.update().where(sessions.c.id == session_id).values(**changes))
        self.events.notify("streamers", "history", "speech")
        return {"session_id": session_id, "profile_id": profile_id}

    # ------------------------------------------------------------------ 削除

    def delete(self, profile_id: str) -> None:
        """削除の最小記録を先に残してから物理削除する（DBを復元しても戻らない）。"""
        with self._store_lock:
            with self.engine.connect() as connection:
                self._require_profile(connection, profile_id)
                sample_ids = list(connection.scalars(sa.select(speaker_profile_samples.c.id).where(
                    speaker_profile_samples.c.profile_id == profile_id,
                )))
            record_deleted_voice(self.control_dir, "sample", sample_ids)
            record_deleted_voice(self.control_dir, "profile", [profile_id])
            with self.engine.begin() as connection:
                connection.exec_driver_sql("PRAGMA secure_delete=ON")
                connection.execute(streamers.update().where(streamers.c.speaker_profile_id == profile_id).values(
                    speaker_profile_id=None,
                ))
                connection.execute(sessions.update().where(sessions.c.speaker_profile_id == profile_id).values(
                    speaker_profile_id=None,
                ))
                connection.execute(speaker_profile_samples.delete().where(
                    speaker_profile_samples.c.profile_id == profile_id,
                ))
                connection.execute(speaker_profiles.delete().where(speaker_profiles.c.id == profile_id))
            self._truncate_wal()
        with self._state_lock:
            for key in [k for k, v in self._candidates.items() if v.get("profile_id") == profile_id]:
                del self._candidates[key]
        self.events.notify("streamers", "speech")

    def delete_sample(self, profile_id: str, sample_id: str) -> None:
        with self.engine.connect() as connection:
            self._require_profile(connection, profile_id)
            found = connection.scalar(sa.select(speaker_profile_samples.c.id).where(
                speaker_profile_samples.c.id == sample_id, speaker_profile_samples.c.profile_id == profile_id,
            ))
        if found is None:
            raise VoiceError(404, "サンプルが見つかりません")
        with self._store_lock:
            record_deleted_voice(self.control_dir, "sample", [sample_id])
            with self.engine.begin() as connection:
                connection.exec_driver_sql("PRAGMA secure_delete=ON")
                connection.execute(speaker_profile_samples.delete().where(speaker_profile_samples.c.id == sample_id))
                self._bump(connection, profile_id)
            self._truncate_wal()
        self.events.notify("streamers", "speech")

    def _truncate_wal(self) -> None:
        """削除した特徴量の古いページがWALに残らないようにする（読取中なら次の契機に回る）。"""
        with self.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")

    @staticmethod
    def _bump(connection, profile_id: str) -> None:
        connection.execute(speaker_profiles.update().where(speaker_profiles.c.id == profile_id).values(
            version=speaker_profiles.c.version + 1, updated_at=_now(),
        ))

    def sample_source(self, sample_id: str) -> tuple[str, int, int]:
        """試聴に使う出典の (区間ID, 開始ms, 終了ms)。"""
        if sample_id in list_deleted_voice(self.control_dir, "sample"):
            raise VoiceError(404, "サンプルが見つかりません")
        with self.engine.connect() as connection:
            row = connection.execute(sa.select(speaker_profile_samples).where(
                speaker_profile_samples.c.id == sample_id,
            )).first()
        if row is None:
            raise VoiceError(404, "サンプルが見つかりません")
        return row.source_segment_id, row.source_start_ms, row.source_end_ms

    # ------------------------------------------------------------------ 録画の区間

    def _require_models(self) -> None:
        missing = [name for name in EXTENDED_ASS_REQUIRED_MODELS if self.models is None or not self.models.is_ready(name)]
        if missing:
            if self.models is not None and hasattr(self.models, "trigger_on_demand") and self.models.trigger_on_demand(missing):
                raise VoiceError(409, f"声の照合用モデルを準備しています（{', '.join(missing)}）。完了後にもう一度実行してください")
            raise VoiceError(409, f"声の照合用モデルが未取得です（{', '.join(missing)}：設定＞モデルから取得してください）")

    def _require_idle_storage(self) -> None:
        if self.migration_running():
            raise VoiceError(409, "保存先の移行中は実行できません。移行の完了後に試してください")

    def _owned_video(self, seg) -> Path:
        """所有を確認できる確定済みの録画ファイル。"""
        try:
            if seg is None or seg.state != "valid" or not seg.path or not seg.volume_id or not seg.file_id:
                raise ValueError
            video = checked_local_path(Path(seg.path))
            if file_identity(video) != (int(seg.volume_id), int(seg.file_id)):
                raise ValueError
        except (OSError, TypeError, ValueError):
            raise VoiceError(409, "出典の録画を利用できません") from None
        return video

    def _deletion_recorded(self, session_id: str) -> bool:
        return bool(archive_delete_phase(self.control_dir, session_id))

    def _segment_target(self, connection, segment_id: str, generation: str):
        """区間・世代・配信者の結び付きをまとめて確かめる。"""
        seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
        if seg is None or seg.state != "valid":
            raise VoiceError(404, "録画の区間が見つかりません")
        if not generation or speech_generation(seg) != generation:
            raise VoiceError(409, "音声字幕が更新されています。画面を開き直してください")
        recorded, account = self._account_of_session(connection, seg.session_id)
        if recorded.ended_at is None and recorded.recording_state == "active":
            raise VoiceError(409, "録画中は実行できません")
        if account is None or account.speaker_profile_id is None:
            if recorded.origin == EXTERNAL_ORIGIN:
                raise VoiceError(409, "この外部動画には配信者が指定されていません")
            raise VoiceError(409, "この録画のアカウントは配信者に結び付いていません")
        profile = self._require_profile(connection, account.speaker_profile_id)
        return seg, account, profile

    def segment_state(self, segment_id: str) -> dict:
        """録画詳細・タイムラインと自動選択の照合用。字幕本文の読込や推論はしない。"""
        with self.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            seg = connection.execute(sa.select(
                segments.c.session_id, segments.c.transcript_generation,
            ).where(segments.c.id == segment_id)).first()
            if seg is None:
                raise VoiceError(404, "録画の区間が見つかりません")
            recorded, account = self._account_of_session(connection, seg.session_id)
            profile = None
            if account is not None and account.speaker_profile_id is not None:
                profile = connection.execute(sa.select(speaker_profiles).where(
                    speaker_profiles.c.id == account.speaker_profile_id,
                )).first()
            rows = self._sample_rows(connection, profile.id) if profile is not None else []
        return {
            "external": recorded.origin == EXTERNAL_ORIGIN,
            "session_id": seg.session_id,
            "streamer_id": account.id if account is not None else None,
            "profile_id": profile.id if profile is not None else None,
            "profile_version": profile.version if profile is not None else None,
            "generation": speech_generation(seg),
            "profile_name": profile.name if profile is not None else None,
            "status": profile_status(rows),
            "registered_cues": sorted({
                row.source_cue for row in rows
                if row.source_segment_id == segment_id
                and row.source_transcript_generation == speech_generation(seg)
            }),
        }

    # ------------------------------------------------------------------ 推論

    def _worker_request(self, request: dict) -> dict:
        return {
            **request,
            "pyannote_model_file": str(self.models.model_file_path(PYANNOTE)),
            "pyannote_sha256": ALLOWED_MODELS[PYANNOTE]["sha256"]["onnx/model.onnx"],
            "wespeaker_model_file": str(self.models.model_file_path(WESPEAKER)),
            "wespeaker_sha256": MODEL_SHA256,
        }

    def _timeout(self) -> float:
        return float(self.settings["subtitles"]["speech"]["advanced"]["worker_timeout_seconds"])

    def _log_level(self) -> str:
        return self.settings["recording"]["ffmpeg"]["log_level"]

    def _run_worker(self, request: dict, base: Path) -> dict:
        """隔離子プロセス（完全オフライン・CPU・低優先度）で推論する。"""
        request = self._worker_request(request)
        if self.worker_fn is not None:
            status, payload, reason = self.worker_fn(request)
        else:
            status, payload, reason = self._run_subprocess(request, base)
        if status != "ok" or payload is None:
            raise VoiceError(409 if status == "blocked" else 500, reason or "声の照合に失敗しました")
        return payload

    def _run_subprocess(self, request: dict, base: Path) -> tuple[str, dict | None, str]:
        req_file, out_file, err_file = base / "request.json", base / "result.json", base / "stderr.txt"
        req_file.write_text(json.dumps(request), encoding="utf-8")
        timeout = self._timeout()
        deadline = time.monotonic() + timeout
        if self._stop.is_set():
            return "failed", None, "停止要求により中断しました"
        with err_file.open("wb") as stderr_fp, Job.worker(
            [sys.executable, "-I", "-X", "utf8", "-m", "live_recorder_windows.profile_worker",
             str(req_file), str(out_file)],
            stdout=subprocess.DEVNULL, stderr=stderr_fp, env=child_environment(),
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS,
        ) as proc:
            while proc.poll() is None:
                if self._stop.is_set():
                    return "failed", None, "停止要求により中断しました"
                if time.monotonic() >= deadline:
                    return "failed", None, f"声の照合が期限（{int(timeout)}秒）を超過しました"
                self._stop.wait(0.1)
        err_text = err_file.read_text(encoding="utf-8", errors="replace").strip() if err_file.is_file() else ""
        if proc.returncode == 3:
            return "blocked", None, stored_reason(err_text or "推論環境またはモデルが利用できません")
        if proc.returncode != 0 or not out_file.is_file():
            return "failed", None, stored_reason(err_text or f"声の照合エラー（終了コード {proc.returncode}）")
        return "ok", json.loads(out_file.read_text(encoding="utf-8")), ""

    def _work_area(self):
        self.work_dir.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(dir=self.work_dir, prefix=WORK_PREFIX, ignore_cleanup_errors=True)

    def _resolve_tools(self):
        try:
            return MediaTools.resolve(self.settings["paths"]["ffmpeg_bin"], stop=self._stop)
        except MediaInterrupted:
            raise VoiceError(409, "停止要求により中断しました") from None

    def _extract(self, items: list[dict]) -> dict[int, dict]:
        """`items`（key・seg・start_ms・end_ms）を切り出して特徴量を取る。出典を使えない件は結果に含めない。"""
        results: dict[int, dict] = {}
        tools = self.tools_fn()
        with self._work_area() as tmpdir:
            base = Path(tmpdir)
            clips = []
            for item in items:
                seg = item["seg"]
                clip = base / f"clip_{item['key']}.wav"
                # 削除中の録画を開かないよう、試聴と同じくセッションのロック内で切り出す
                with session_work_lock(seg.session_id):
                    if self._deletion_recorded(seg.session_id):
                        continue
                    try:
                        video = self._owned_video(seg)
                        tools.extract_wav_slice(
                            video, clip, item["start_ms"], item["end_ms"], 60.0, self._log_level(), stop=self._stop,
                        )
                    except MediaInterrupted:
                        raise VoiceError(409, "停止要求により中断しました") from None
                    except (VoiceError, OSError, RuntimeError, ValueError):
                        continue
                clips.append({"key": item["key"], "wav": str(clip)})
            if not clips:
                return results
            payload = self._run_worker({"op": "extract", "clips": clips}, base)
        for entry in payload.get("items", []):
            results[int(entry["key"])] = entry
        return results

    def _extract_segment_wav(self, seg, wav: Path) -> None:
        """区間全体の音声を取り出す。削除中の録画を開かないよう、切り出し音声と同じくセッションのロック内で行う。"""
        with session_work_lock(seg.session_id):
            if self._deletion_recorded(seg.session_id):
                raise VoiceError(409, "アーカイブの削除処理が開始されたため中止しました")
            self.tools_fn().extract_wav(
                self._owned_video(seg), wav, min(self._timeout(), 300.0), self._log_level(), stop=self._stop,
            )

    # ------------------------------------------------------------------ 登録・再抽出

    def register(self, segment_id: str, generation: str, cue_ids: list[int], profile_id: str) -> dict:
        """利用者が試聴して確認した発話だけを、品質検査を通してプロファイルへ登録する。"""
        if (not isinstance(cue_ids, list) or not 1 <= len(cue_ids) <= MAX_BATCH
                or any(type(cid) is not int for cid in cue_ids) or len(set(cue_ids)) != len(cue_ids)):
            raise VoiceError(422, f"登録する発話は1〜{MAX_BATCH}件を指定してください")
        self._require_idle_storage()
        self._require_models()
        if not self._job.acquire(blocking=False):
            raise VoiceError(409, "別の声の処理を実行中です。完了後に試してください")
        notified = False
        try:
            with self.engine.connect() as connection:
                seg_row = connection.execute(
                    sa.select(segments.c.session_id).where(segments.c.id == segment_id)
                ).first()
            self._set_active(
                "register", "声の特徴を処理中",
                session_id=seg_row.session_id if seg_row else None, segment_id=segment_id,
            )
            self.events.notify("speech")
            notified = True
            return self._register(segment_id, generation, cue_ids, profile_id)
        finally:
            self._clear_active()
            self._job.release()
            if notified:
                self.events.notify("speech")

    def _register(self, segment_id: str, generation: str, cue_ids: list[int], profile_id: str) -> dict:
        with self.engine.connect() as connection:
            seg, account, profile = self._segment_target(connection, segment_id, generation)
            if profile.id != profile_id:
                raise VoiceError(409, "配信者の結び付きが変わりました。画面を開き直してください")
            existing = self._sample_rows(connection, profile.id)
        self._owned_video(seg)
        cues = {int(cue["index"]): cue for cue in read_transcript(seg) or []}
        known = {(row.source_segment_id, row.source_start_ms, row.source_end_ms) for row in existing}
        rejected: list[dict] = []
        items: list[dict] = []
        for cue_id in cue_ids:
            cue = cues.get(cue_id)
            if cue is None:
                rejected.append({"cue_id": cue_id, "reason": "発話が見つかりません"})
                continue
            start, end = int(cue["start_ms"]), int(cue["end_ms"])
            if (segment_id, start, end) in known:
                rejected.append({"cue_id": cue_id, "reason": "登録済みです"})
            elif not 0 < end - start <= MAX_SOURCE_MS:
                rejected.append({"cue_id": cue_id, "reason": "長すぎる発話は登録できません（30秒まで）"})
            elif len(existing) + len(items) >= MAX_SAMPLES:
                rejected.append({"cue_id": cue_id, "reason": f"登録できるサンプルは{MAX_SAMPLES}件までです"})
            else:
                items.append({"key": cue_id, "seg": seg, "start_ms": start, "end_ms": end})
        if not items:
            return {"accepted": [], "rejected": rejected}

        results = self._extract(items)
        self._remember_register_overlaps(segment_id, generation, {
            key: float(entry["overlap_ratio"]) for key, entry in results.items()
        })
        quality_cues, embeddings, halves, speech_ms, overlaps = {}, {}, {}, {}, {}
        for item in items:
            key = item["key"]
            entry = results.get(key)
            if entry is None:
                rejected.append({"cue_id": key, "reason": "音声を取得できませんでした"})
                continue
            quality_cues[key] = {"start_ms": item["start_ms"], "end_ms": item["end_ms"]}
            embeddings[key] = decode_vector(entry["embedding"])
            speech_ms[key] = int(entry["speech_ms"])
            overlaps[key] = float(entry["overlap_ratio"])
            if entry.get("halves"):
                halves[key] = (decode_vector(entry["halves"][0]), decode_vector(entry["halves"][1]))
        new_keys = list(embeddings)
        if not new_keys:
            return {"accepted": [], "rejected": rejected}
        # 一貫性は同じ録画の登録済みサンプルと比べる（録画が違うと本人でも類似度が下がるため）
        current = [row for row in existing if _is_current(row)]
        peers = [row for row in current if row.source_session_id == seg.session_id]
        for offset, row in enumerate(peers, start=1):
            key = -offset
            quality_cues[key] = {"start_ms": 0, "end_ms": row.effective_speech_ms}
            embeddings[key] = _vector(row)
            speech_ms[key] = row.effective_speech_ms
            overlaps[key] = row.overlap_ratio
        issues = evaluate_sample_quality(
            cues_by_id=quality_cues, sample_ids=list(embeddings), embeddings=embeddings, other_centroids=[],
            subwindow_embeddings=halves,
            ref_target=_centroid([_vector(row) for row in current]) if current else embeddings[new_keys[0]],
            speech_ms=speech_ms, overlap_ratios=overlaps,
        )
        failed = {issue["cue_id"]: issue["reason"] for issue in issues if issue["cue_id"] in new_keys}
        rejected += [{"cue_id": key, "reason": reason} for key, reason in failed.items()]
        accepted = [key for key in new_keys if key not in failed]
        if not accepted:
            return {"accepted": [], "rejected": rejected}

        by_key = {item["key"]: item for item in items}
        now = _now()
        with session_work_lock(seg.session_id), self._store_lock:
            if self._deletion_recorded(seg.session_id):
                raise VoiceError(409, "アーカイブの削除処理が開始されているため登録できません")
            with self.engine.begin() as connection:
                # 最終照合から保存までの間に別の操作で登録先が変わらないようにする。
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                # 特徴量を書くページの移し替えでも、古い内容を空き領域に残さない
                connection.exec_driver_sql("PRAGMA secure_delete=ON")
                fresh, _account, linked = self._segment_target(connection, segment_id, generation)
                if linked.id != profile_id:
                    raise VoiceError(409, "配信者の結び付きが変わりました。画面を開き直してください")
                if (fresh.volume_id, fresh.file_id) != (seg.volume_id, seg.file_id):
                    raise VoiceError(409, "出典の録画が変わりました。画面を開き直してください")
                self._owned_video(fresh)
                for key in accepted:
                    blob = np.asarray(embeddings[key], dtype="<f4").tobytes()
                    connection.execute(speaker_profile_samples.insert().values(
                        id=uuid.uuid4().hex, profile_id=profile.id, embedding=blob,
                        embedding_sha256=hashlib.sha256(blob).hexdigest(),
                        model_sha256=MODEL_SHA256, feature_version=FEATURE_VERSION,
                        source_streamer_id=account.id, source_session_id=fresh.session_id,
                        source_segment_id=segment_id, source_segment_no=fresh.segment_no, source_cue=key,
                        source_start_ms=by_key[key]["start_ms"], source_end_ms=by_key[key]["end_ms"],
                        source_transcript_generation=generation, effective_speech_ms=speech_ms[key],
                        overlap_ratio=overlaps[key], verified_at=now,
                    ))
                self._bump(connection, profile.id)
        self.events.notify("streamers", "speech")
        return {"accepted": accepted, "rejected": rejected}

    def reextract(self, profile_id: str) -> dict:
        """モデルが変わったサンプルを、出典の録画があるものだけ取り直す。"""
        self._require_idle_storage()
        self._require_models()
        if not self._job.acquire(blocking=False):
            raise VoiceError(409, "別の声の処理を実行中です。完了後に試してください")
        self._set_active("reextract", "声の特徴を処理中")
        self.events.notify("speech")
        try:
            with self.engine.connect() as connection:
                self._require_profile(connection, profile_id)
                stale = [row for row in self._sample_rows(connection, profile_id) if not _is_current(row)]
                sources = {
                    row.id: row for row in connection.execute(sa.select(segments).where(
                        segments.c.id.in_({row.source_segment_id for row in stale}),
                    ))
                }
            items = [
                {"key": index, "seg": sources[row.source_segment_id],
                 "start_ms": row.source_start_ms, "end_ms": row.source_end_ms}
                for index, row in enumerate(stale) if row.source_segment_id in sources
            ]
            results = self._extract(items) if items else {}
            if results:
                with self.engine.begin() as connection:
                    connection.exec_driver_sql("PRAGMA secure_delete=ON")
                    self._require_profile(connection, profile_id)
                    for index, entry in results.items():
                        blob = np.asarray(decode_vector(entry["embedding"]), dtype="<f4").tobytes()
                        connection.execute(speaker_profile_samples.update().where(
                            speaker_profile_samples.c.id == stale[index].id,
                        ).values(
                            embedding=blob, embedding_sha256=hashlib.sha256(blob).hexdigest(),
                            model_sha256=MODEL_SHA256, feature_version=FEATURE_VERSION,
                            effective_speech_ms=int(entry["speech_ms"]),
                            overlap_ratio=float(entry["overlap_ratio"]),
                        ))
                    self._bump(connection, profile_id)
                self.events.notify("streamers", "speech")
            return {"updated": len(results), "unavailable": len(stale) - len(results)}
        finally:
            self._clear_active()
            self._job.release()
            self.events.notify("speech")

    # ------------------------------------------------------------------ 登録前の重なり検査

    def _overlap_entry(self, segment_id: str, generation: str) -> dict:
        """区間の重なり率の置き場。世代が変わっていれば作り直す。`_state_lock` を持って呼ぶ。"""
        entry = self._overlaps.get(segment_id)
        if entry is None or entry["generation"] != generation:
            self._overlaps.pop(segment_id, None)
            while len(self._overlaps) >= MAX_CANDIDATE_RESULTS:
                del self._overlaps[next(iter(self._overlaps))]
            entry = {"generation": generation, "state": None, "ratios": {}, "register": {}, "error": None}
            self._overlaps[segment_id] = entry
        return entry

    def _remember_register_overlaps(self, segment_id: str, generation: str, ratios: dict[int, float]) -> None:
        with self._state_lock:
            self._overlap_entry(segment_id, generation)["register"].update(ratios)
        save_transcript_overlaps(self.engine, segment_id, generation, ratios, "register_overlap_ratio")

    def overlap_state(self, segment_id: str, generation: str | None) -> dict | None:
        """区間の発話の重なり率。保存済みとメモリ結果を併せる。

        ratios と sources は事前検査の目安と測定経路、register は登録時の実測。
        登録の可否は register だけで決める。
        """
        if not generation:
            return None
        with self._state_lock:
            entry = self._overlaps.get(segment_id)
            mem = (
                {**entry, "ratios": dict(entry["ratios"]), "register": dict(entry["register"])}
                if (entry and entry["generation"] == generation) else None
            )
        with self.engine.connect() as connection:
            seg = connection.execute(
                sa.select(segments.c.transcript_json, segments.c.transcript_generation).where(segments.c.id == segment_id)
            ).mappings().first()
        if seg and seg["transcript_generation"] == generation:
            stored, sources, all_measured = read_transcript_overlaps(seg)
            register = read_register_overlaps(seg)
        else:
            stored, sources, all_measured, register = {}, {}, False, {}
        if mem is None:
            if not stored and not register:
                return None
            return {
                "generation": generation, "state": "done" if all_measured else None,
                "ratios": stored, "sources": sources, "register": register, "error": None,
            }
        merged = {**stored, **mem["ratios"]}
        sources.update(dict.fromkeys(mem["ratios"], "clip"))
        state = mem["state"] if mem["state"] is not None else ("done" if all_measured else None)
        return {**mem, "state": state, "ratios": merged, "sources": sources, "register": {**register, **mem["register"]}}

    def start_overlap_check(self, segment_id: str, generation: str) -> dict:
        """区間の発話の重なり率を、登録より前に背景で測る。特徴量は取らず、重なり率だけを保存する。"""
        self._require_idle_storage()
        self._require_models()
        with self.engine.connect() as connection:
            seg, _account, _profile = self._segment_target(connection, segment_id, generation)
        self._owned_video(seg)
        if self._deletion_recorded(seg.session_id):
            raise VoiceError(409, "アーカイブの削除処理が開始されているため実行できません")
        if not self._job.acquire(blocking=False):
            state = self.overlap_state(segment_id, generation)
            if state and state["state"] == "running":
                return state
            raise VoiceError(409, "別の声の処理を実行中です。完了後に試してください")
        try:
            with self._state_lock:
                self._start_background_locked(
                    "overlap", "重なり検査中", segment_id, seg.session_id, self._check_overlaps, (segment_id, generation, seg),
                )
                self._overlap_entry(segment_id, generation).update(state="running", error=None)
        except (RuntimeError, VoiceError):
            self._job.release()
            raise
        self.events.notify("speech")
        return self.overlap_state(segment_id, generation)

    def _check_overlaps(self, segment_id: str, generation: str, seg) -> None:
        ratios: dict[int, float] = {}
        try:
            targets = [
                cue for cue in read_transcript(seg) or []
                if 0 < int(cue["end_ms"]) - int(cue["start_ms"]) <= MAX_SOURCE_MS
            ]
            with self._work_area() as tmpdir:
                base = Path(tmpdir)
                wav = base / "segment_16k_mono.wav"
                if self.work_dir.is_dir():
                    # 区間全体のWAVと、そこから切り出す発話ごとのWAV
                    needed = int(max(1, seg.duration_ms or 0)) * 64 + 64 * 1024 * 1024
                    if shutil.disk_usage(self.work_dir).free < needed:
                        raise VoiceError(409, "一時作業領域の空き容量が不足しています")
                self._extract_segment_wav(seg, wav)
                clips = []
                for cue in targets:
                    clip = base / f"clip_{int(cue['index'])}.wav"
                    _cut_wav(wav, clip, int(cue["start_ms"]), int(cue["end_ms"]))
                    clips.append({"key": int(cue["index"]), "wav": str(clip)})
                payload = self._run_worker({"op": "overlap", "clips": clips}, base) if clips else {}
            if self._deletion_recorded(seg.session_id):
                raise VoiceError(409, "アーカイブの削除処理が開始されたため中止しました")
            ratios = {int(item["key"]): float(item["overlap_ratio"]) for item in payload.get("items", [])}
            save_transcript_overlaps(self.engine, segment_id, generation, ratios, "clip_overlap_ratio")
            update = {"state": "done", "error": None}
        except VoiceError as exc:
            update = {"state": "failed", "error": exc.message}
        except Exception as exc:  # 背景処理は画面へ理由を返して終わる
            logger.warning("voice overlap check failed: %s", type(exc).__name__)
            update = {"state": "failed", "error": "重なりの検査に失敗しました"}
        finally:
            self._clear_active()
            self._job.release()
        with self._state_lock:
            entry = self._overlap_entry(segment_id, generation)
            entry["ratios"].update(ratios)
            entry.update(update)
        self.events.notify("speech")

    # ------------------------------------------------------------------ 候補の提示

    @contextmanager
    def automatic_reference(self, seg, snapshot, halt):
        """字幕ワーカーが声の処理枠を取得してから、固定した登録先・版の重心だけを渡す。"""
        while not self._job.acquire(timeout=0.25):
            if halt.is_set() or self._stop.is_set():
                raise VoiceError(409, "本人音声の自動選択を中止しました")
        try:
            self._require_idle_storage()
            with self.engine.connect() as connection:
                connection.exec_driver_sql("BEGIN")
                fresh, _, profile = self._segment_target(connection, seg.id, snapshot["speech_generation"])
                if (profile.id != snapshot["profile_id"] or profile.version != snapshot["profile_version"]
                        or (fresh.volume_id, fresh.file_id) != (seg.volume_id, seg.file_id)):
                    raise VoiceError(409, "録画または配信者プロファイルが変更されました")
                rows = [r for r in self._sample_rows(connection, profile.id) if _is_current(r)]
            if len(rows) < MIN_SAMPLES or self._deletion_recorded(seg.session_id) or halt.is_set() or self._stop.is_set():
                raise VoiceError(409, "本人音声の自動選択を開始できません")
            cues = read_transcript(fresh)
            known = {(r.source_start_ms, r.source_end_ms) for r in rows if r.source_segment_id == seg.id}
            excluded = _overlapping_cue_indices(cues) | {
                c["index"] for c in cues if (c["start_ms"], c["end_ms"]) in known
            }
            yield {"centroid": encode_vector(_centroid([_vector(r) for r in rows])), "excluded": sorted(excluded)}
        finally:
            self._job.release()

    def auto_binding_current(self, segment_id, snapshot):
        state = self.segment_state(segment_id)
        return (state["status"]["state"] == "ready" and all(
            state[key] == snapshot[key] for key in ("profile_id", "profile_version")
        ) and state["generation"] == snapshot["speech_generation"])

    def start_candidates(self, segment_id: str, generation: str) -> dict:
        """プロファイルに近い候補の抽出と並べ替えを背景で1件だけ始める。"""
        self._require_idle_storage()
        self._require_models()
        with self.engine.connect() as connection:
            # 参照する版とサンプルを同じ時点で読む。
            connection.exec_driver_sql("BEGIN")
            seg, _account, profile = self._segment_target(connection, segment_id, generation)
            rows = [row for row in self._sample_rows(connection, profile.id) if _is_current(row)]
        if len(rows) < MIN_SAMPLES:
            raise VoiceError(409, f"照合には確認済みのサンプルが{MIN_SAMPLES}件以上必要です（現在{len(rows)}件）")
        self._owned_video(seg)
        if self._deletion_recorded(seg.session_id):
            raise VoiceError(409, "アーカイブの削除処理が開始されているため実行できません")
        if not self._job.acquire(blocking=False):
            state = self.candidate_state(segment_id, generation)
            if state and state["state"] == "running":
                return state
            raise VoiceError(409, "別の声の処理を実行中です。完了後に試してください")
        state = {
            "state": "running", "generation": generation, "profile_id": profile.id,
            "profile_version": profile.version, "cue_ids": [], "error": None,
        }
        try:
            known = {(row.source_start_ms, row.source_end_ms) for row in rows if row.source_segment_id == segment_id}
            centroid = _centroid([_vector(row) for row in rows])
            with self._state_lock:
                self._start_background_locked(
                    "candidates", "候補を照合中", segment_id, seg.session_id, self._rank, (seg, centroid, known, state),
                )
                self._candidates.pop(segment_id, None)
                while len(self._candidates) >= MAX_CANDIDATE_RESULTS:
                    del self._candidates[next(iter(self._candidates))]
                self._candidates[segment_id] = state
        except (RuntimeError, ValueError):
            self._job.release()
            raise
        self.events.notify("speech")
        return dict(state)

    def _rank(self, seg, centroid: np.ndarray, known: set[tuple[int, int]], state: dict) -> None:
        try:
            cues = read_transcript(seg) or []
            overlapping = _overlapping_cue_indices(cues)
            targets = [
                {"index": int(cue["index"]), "start_ms": int(cue["start_ms"]), "end_ms": int(cue["end_ms"])}
                for cue in cues
                if int(cue["index"]) not in overlapping
                and (int(cue["start_ms"]), int(cue["end_ms"])) not in known
            ]
            with self._work_area() as tmpdir:
                base = Path(tmpdir)
                wav = base / "segment_16k_mono.wav"
                if self.work_dir.is_dir():
                    needed = int(max(1, seg.duration_ms or 0)) * 32 + 64 * 1024 * 1024
                    if shutil.disk_usage(self.work_dir).free < needed:
                        raise VoiceError(409, "一時作業領域の空き容量が不足しています")
                self._extract_segment_wav(seg, wav)
                payload = self._run_worker(
                    {"op": "rank", "wav": str(wav), "cues": targets, "centroid": encode_vector(centroid)}, base,
                )
            if self._deletion_recorded(seg.session_id):
                raise VoiceError(409, "アーカイブの削除処理が開始されたため中止しました")
            update = {"state": "done"}
            for key in ("cue_ids", "peak_ids", "switch_ids"):
                update[key] = [int(cid) for cid in payload.get(key, [])]
        except VoiceError as exc:
            update = {"state": "failed", "error": exc.message}
        except Exception as exc:  # 背景処理は画面へ理由を返して終わる
            logger.warning("voice candidate search failed: %s", type(exc).__name__)
            update = {"state": "failed", "error": "候補の抽出に失敗しました"}
        finally:
            self._clear_active()
            self._job.release()
        with self._state_lock:
            state.update(update)
        self.events.notify("speech")

    def candidate_state(self, segment_id: str, generation: str | None) -> dict | None:
        """抽出中も含め、字幕世代・配信者・サンプルの版が現在と一致する候補だけを返す。"""
        with self._state_lock:
            state = self._candidates.get(segment_id)
            state = dict(state) if state else None
        if state is None or state["generation"] != generation:
            return None
        try:
            current = self.segment_state(segment_id)
        except VoiceError:
            return None
        if (current["generation"] != generation or current["profile_id"] != state["profile_id"]
                or current["profile_version"] != state["profile_version"] or current["status"]["state"] != "ready"):
            return None
        return state
