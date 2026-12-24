"""3種字幕（コメントSRT・音声SRT・統合ASS）の単一後処理パイプライン（要求§7.7〜§7.10）。"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from . import speech_realign
from .ass_layout import (
    clamp_ass_cs_pair,
    format_ass_cs,
    join_ass_lines,
    line_width_em,
    scaled_border,
    speech_max_lines,
    speech_stack_height,
    split_speech,
    word_breaks,
    wrap_ass_text,
)
from .comment_srt import (
    CommentPlacement,
    SegmentClock,
    _timecode,
    assign_comments,
    media_to_wall_offset,
    parse_timeline_shifts,
    place_comments,
    render_assigned,
    segment_clock_from_row,
    segment_comment_state,
    timeline_gaps,
)
from .database import (
    EXTERNAL_ORIGIN,
    SESSION_ACCOUNT,
    SESSION_PLATFORM,
    SESSION_TITLE,
    broadcasts,
    collection_gaps,
    comments,
    segments,
    sessions,
    source_platform,
    speaker_profiles,
    streamers,
)
from .extended_ass_render import (
    EXTENDED_ASS_FORMAT_VERSION,
    ExtendedAssMeta,
    ExtendedCommentEvent,
    ExtendedNoteEvent,
    ExtendedSpeechEvent,
    render_extended_ass,
)
from .extended_ass_render import allocate_comment_lane as _allocate_comment_lane
from .extended_ass_view import EVENT_KINDS, filter_events, parse_attribution, parse_extended_ass
from .files import (
    checked_local_path,
    file_failure_reason,
    file_identity,
    pin_media_input,
    remove_owned,
    replace_owned,
    session_work_lock,
    volume_mounted,
    write_new,
)
from .gpu_idle import (
    IDLE_SUSTAIN_SECONDS,
    OBSERVATION_STALE_SECONDS,
    WAIT_SETTLE,
    WAIT_UNKNOWN,
    cuda_start_block,
    occupancy_reason,
    query_cuda_occupancy,
)
from .logs import stored_reason
from .maintenance import archive_delete_phase
from .media import Job, MediaInterrupted, MediaTools, child_environment, format_write_delta, media_write_delta_ms
from .media_ops import (
    LEGACY_HOLD_NOTE,
    ass_target,
    delete_owned_srt,
    deleting_owned_ass,
    pin_subtitle_source,
    publish_initial_subtitle,
    reconcile_subtitle_replacements,
    reserve_subtitle_replacement,
    subtitle_content_id,
    subtitle_hold_message,
)
from .models import ALIGN_MODEL, ALLOWED_MODELS, EXTENDED_ASS_REQUIRED_MODELS
from .reasons import media_tools_reason
from .speech_quality import (
    abnormal_cue_summaries,
    asr_uncertain,
    looks_repetitive,
    low_confidence,
    quality_counts,
    reflag_after_retime,
    review_marks,
    tighten_idle_gaps,
)

logger = logging.getLogger("live_recorder_windows")

# 発話試聴（拡張ASS設計「試聴とサンプル選択」）：前後の余白と1回の上限。サンプル範囲には含めない。
PREVIEW_PAD_MS = 1000
PREVIEW_MAX_MS = 30_000
PREVIEW_WAIT_SECONDS = 10.0
PREVIEW_TIMEOUT_SECONDS = 20.0

# 拡張ASSサンプル選択・起動契約の定数（DESIGN / HTTP契約）
EXTENDED_ASS_MIN_SAMPLES = 1
EXTENDED_ASS_MAX_SAMPLES = 20
EXTENDED_ASS_SAMPLE_SHORT_MS = 1_500
EXTENDED_ASS_SAMPLE_MAX_MS = PREVIEW_MAX_MS
# 品質検査（evaluate_sample_quality）と同じ混線しきい値。分析済みでこれ以上の発話は「サンプル向き」から外す
SAMPLE_OVERLAP_LIMIT = 0.35
EXTENDED_ASS_GPU_RETRY_SECONDS = 2.0
# GPU遅延の再投入が続いても recover_pending を飢餓させない最大間隔（通常のキュー待機上限と同じ）
_RECOVER_PENDING_MAX_INTERVAL_SECONDS = 5.0
EXTENDED_ASS_MAX_PATH_LEN = 250
# 別区間から切り出した参照サンプルのワーカー上のキー（extended_ass_audio.EXTERNAL_SAMPLE_KEY_BASE と同じ値。
# 本体プロセスへ numpy を読み込まないよう値を写す）
EXTERNAL_SAMPLE_KEY_BASE = 1_000_000
_ORPHAN_TEMP_PREFIXES = (".extended-ass-", ".speech-", ".preview-")
_QUEUE_PRIORITY = {"__stop__": 0, "extended_ass": 1, "ass": 2, "speech": 3}
# 外部動画の処理は、どの種別でも新規録画の後処理より後に取り出す。実行中の処理は完走させ、次を選ぶ時点で適用する。
_EXTERNAL_PRIORITY_OFFSET = 10
EXTERNAL_ASS_COLLISION = "動画と同じ名前のASSが既にあるため公開しませんでした（既存の字幕は変更していません）"
# 利用者の取消（待機中）・中止（処理中）は新しい状態を作らず failed とこの理由で記録する
USER_CANCELLED_REASON = "利用者が取り消しました"
USER_ABORTED_REASON = "利用者が中止しました"
_ASS_ABORT_REQUESTED = "利用者の中止要求を受け付けました"

TIMELINE_KINDS = EVENT_KINDS
TIMELINE_TAGS = (
    "all",
    "review",
    "low_confidence",
    "unaligned",
    "no_speech",
    "anomaly",
    "sample_recommended",
    "other_speaker",
    "voice_blocked",
    "too_long",
    "short",
    "overlaps",
    "in_gap",
    "used_received",
    "outside",
)


def _matches_timeline_tag(item: dict, tag: str) -> bool:
    if tag == "all":
        return True
    if item["kind"] == "speech":
        if tag == "review":
            return bool(item.get("review"))
        if tag in {"low_confidence", "unaligned", "no_speech", "anomaly"}:
            return tag in (item.get("review") or ())
        if tag == "sample_recommended":
            return bool(item.get("sample_recommended"))
        if tag == "other_speaker":
            return bool(item.get("other_speaker"))
        if tag == "voice_blocked":
            return bool(item.get("voice_blocked_pct") or item.get("voice_suspect_pct"))
        if tag == "too_long":
            return bool(item.get("too_long_for_sample"))
        if tag == "short":
            return bool(item.get("short_for_sample"))
        if tag == "overlaps":
            return bool(item.get("overlaps_other_cue"))
        return False
    if item["kind"] == "comment":
        if tag == "in_gap":
            return bool(item.get("in_gap"))
        if tag == "used_received":
            return bool(item.get("used_received"))
        if tag == "outside":
            return not item.get("in_file") and not item.get("in_gap")
        return False
    return False
_CANCEL_COLUMNS = {
    "speech": ("speech_state", "speech_error", "speech_updated_at"),
    "extended_ass": ("ass_state", "ass_error", "ass_updated_at"),
}


def _alignment_skip_reason(models, device: str, language: str = "ja") -> str | None:
    """時刻合わせを行わない理由。行うときは None。未準備・CPU 選択でも音声字幕の生成は止めない。"""
    if device != "cuda":
        return "CPU選択のため省略"
    if not language or language == "auto":
        return "認識言語が未指定のため省略"
    env_ok = models.is_runtime_ready() if models is not None and hasattr(models, "is_runtime_ready") else speech_realign.environment_ready()
    if not env_ok:
        return "整列用の別実行環境（align-env）が未作成"
    if models is None or not models.is_ready(ALIGN_MODEL):
        return f"モデル {ALIGN_MODEL} が未取得"
    return None


class _Halt:
    """全体停止か当該試行の中止要求で子処理を打ち切る条件（threading.Event の is_set／wait 互換）。"""

    def __init__(self, stop: threading.Event, cancel: threading.Event):
        self._stop = stop
        self._cancel = cancel

    def is_set(self) -> bool:
        return self._stop.is_set() or self._cancel.is_set()

    def wait(self, timeout: float) -> bool:
        self._cancel.wait(timeout)
        return self.is_set()

SRT_TIME_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})$")
ASS_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _overlapping_cue_indices(cues: list[dict]) -> set[int]:
    """全SRTの時刻上で他cueと厳密に重なるcueのindex集合を返す（端点接触は重なりとしない）。"""
    ordered = sorted(cues, key=lambda item: (int(item["start_ms"]), int(item["end_ms"]), int(item["index"])))
    overlaps: set[int] = set()
    max_end = -1
    max_idx: int | None = None
    for cue in ordered:
        start = int(cue["start_ms"])
        end = int(cue["end_ms"])
        idx = int(cue["index"])
        if max_idx is not None and start < max_end:
            overlaps.add(idx)
            overlaps.add(max_idx)
        if end > max_end:
            max_end = end
            max_idx = idx
    return overlaps


def sample_label(item: dict) -> str:
    """参照サンプルの表示名。別区間のサンプルは区間番号を添える。"""
    if item.get("segment_no") is not None:
        return f"区間{item['segment_no']} cue#{item.get('cue_id')}"
    return f"cue#{item.get('cue_id')}"


def _cut_wav(source: Path, destination: Path, start_ms: int, end_ms: int) -> None:
    """PCM WAVの [start_ms, end_ms) を同じ形式の別WAVへ書き出す（範囲は元の長さに丸める）。"""
    with wave.open(str(source), "rb") as reader:
        rate = reader.getframerate()
        total = reader.getnframes()
        first = max(0, min(total, round(start_ms * rate / 1000)))
        last = max(first, min(total, round(end_ms * rate / 1000)))
        reader.setpos(first)
        frames = reader.readframes(last - first)
        params = reader.getparams()
    with wave.open(str(destination), "wb") as writer:
        writer.setparams(params)
        writer.writeframes(frames)


def _parse_json_dict(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _extended_ass_summary(seg: dict, *, speech_cue_total: int, speech_gen: str | None, session_active: bool) -> dict:
    """区間ビューワー向けに公開済み拡張ASSと最新試行の2組を分離してまとめる。"""
    published_exists = bool(seg.get("ass_path") and seg.get("ass_kind") == "extended")
    published_kind = ("partial" if seg.get("ass_partial") else "completed") if published_exists else None
    is_ext_attempt = seg.get("ass_attempt_kind") == "extended"
    attempt_state = (seg.get("ass_state") or "none") if is_ext_attempt else "none"
    allow_partial = bool(seg.get("ass_allow_partial_overwrite")) if is_ext_attempt else False
    published_snapshot = _parse_json_dict(seg.get("ass_published_snapshot_json")) if published_exists else None
    attempt_snapshot = _parse_json_dict(seg.get("ass_attempt_snapshot_json")) if is_ext_attempt else None
    protected_complete = bool(
        published_exists and published_kind == "completed" and attempt_state == "partial" and not allow_partial
    )
    can_generate = True
    cannot_reason: str | None = None
    if not seg.get("session_ended_at"):
        can_generate = False
        cannot_reason = "取得が収束していないため生成できません"
    elif seg.get("speech_state") in ("pending", "running"):
        can_generate = False
        cannot_reason = "音声またはコメント字幕の処理が完了するまでお待ちください"
    elif attempt_state in ("pending", "running"):
        can_generate = False
        cannot_reason = "拡張ASSを待機中または生成中です"
    elif session_active:
        can_generate = False
        cannot_reason = "同じ録画の別の区間で拡張ASSを待機中または生成中です"
    elif not speech_gen or speech_cue_total <= 0:
        can_generate = False
        if published_exists and seg.get("speech_state") == "empty":
            cannot_reason = "発話が0件のため再生成できません"
        else:
            cannot_reason = "有効な音声字幕がないため生成できません"
    return {
        "published": {
            "exists": published_exists,
            "kind": published_kind,
            "published_at": seg.get("ass_last_good_at") if published_exists else None,
            "needs_regen": bool(seg.get("ass_needs_regen")) if published_exists else False,
            "snapshot": published_snapshot,
        },
        "attempt": {
            "state": attempt_state,
            "attempt_id": seg.get("ass_attempt_id") if is_ext_attempt else None,
            "error": seg.get("ass_error") if is_ext_attempt else None,
            "duration_ms": seg.get("ass_duration_ms") if is_ext_attempt else None,
            "updated_at": seg.get("ass_updated_at") if is_ext_attempt else None,
            "allow_partial_overwrite": allow_partial,
            "snapshot": attempt_snapshot,
        },
        "protected_existing_complete": protected_complete,
        "can_generate": can_generate,
        "cannot_generate_reason": cannot_reason,
        # 同じ録画に待機中・生成中があるあいだは、生成の代わりに中止（録画単位）を出す
        "session_active": session_active,
    }


def extended_ass_coverage(rows) -> dict:
    """同じ録画の区間ごとの拡張ASSの有無（区間ビューワーと録画詳細の案内用）。

    `generated` は拡張ASSを公開している有効区間、`missing` はまだ無い有効区間のうち作成できるもの
    （確定した発話があり、音声字幕の処理中・無発話でない）。待機中・生成中の拡張ASSがある間は `missing` を出さない。
    """
    generated: list[dict] = []
    missing: list[dict] = []
    active = False
    for row in rows:
        active = active or (row["ass_attempt_kind"] == "extended" and row["ass_state"] in ("pending", "running"))
        if row["state"] != "valid":
            continue
        item = {"id": row["id"], "segment_no": row["segment_no"]}
        if row["ass_path"] and row["ass_kind"] == "extended":
            generated.append(item)
        elif row["transcript_generation"] and row["speech_state"] not in ("empty", "pending", "running"):
            missing.append(item)
    return {"generated": generated, "missing": [] if active else missing}


def _own_samples(selected, segment_id):
    return [
        {key: item[key] for key in ("cue_id", "start_ms", "end_ms", "duration_ms", "overlaps_other_cue")}
        for item in selected if item["segment_id"] == segment_id
    ]


def _own_sample_ids(snapshot: dict) -> list[int]:
    """試行の記録のうち、その区間自身の発話のサンプル（`segment_no` の無いもの。無ければ `cue_ids`）。"""
    ids = [
        sample["cue_id"] for sample in snapshot.get("samples") or []
        if isinstance(sample, dict) and sample.get("segment_no") is None and isinstance(sample.get("cue_id"), int)
    ]
    if not ids:
        ids = [cid for cid in snapshot.get("cue_ids") or [] if isinstance(cid, int)]
    return sorted(set(ids))


def _restorable_samples(connection, session_id: str, *, published_auto: tuple[str, dict] | None = None) -> dict:
    """開いた区間の自動公開版、または録画で最新の手動試行のサンプルを未編集のタブに渡す。

    所属区間の音声字幕の世代が記録と一致する分だけを `items` に入れ、違う区間の番号を `stale` に入れる。
    """
    rows = {
        row["id"]: row for row in connection.execute(
            sa.select(
                segments.c.id, segments.c.segment_no, segments.c.state, segments.c.transcript_generation,
                segments.c.ass_attempt_kind, segments.c.ass_attempt_snapshot_json, segments.c.ass_updated_at,
            ).where(segments.c.session_id == session_id)
        ).mappings().all()
    }
    attempts = {
        row_id: _parse_json_dict(row["ass_attempt_snapshot_json"]) or {}
        for row_id, row in rows.items() if row["ass_attempt_kind"] == "extended"
    }
    if published_auto:
        # 再生成の失敗・見送り時も、チェックは公開中の版に合わせる。
        latest, snapshot = published_auto
    else:
        if not attempts:
            return {"items": [], "stale": []}
        latest = max(attempts, key=lambda row_id: str(attempts[row_id].get("requested_at") or rows[row_id]["ass_updated_at"] or ""))
        snapshot = attempts[latest]
        if snapshot.get("selection_mode") == "auto":
            return {"items": [], "stale": []}
    refs: dict[tuple[str, int], str | None] = {
        (latest, cue_id): snapshot.get("speech_generation") for cue_id in _own_sample_ids(snapshot)
    }
    for sample in (() if published_auto else snapshot.get("samples") or []):
        if not isinstance(sample, dict) or sample.get("segment_no") is None:
            continue
        source_id, cue_id = sample.get("segment_id"), sample.get("cue_id")
        if not isinstance(source_id, str) or not isinstance(cue_id, int):
            continue
        generation = sample.get("speech_generation")
        if generation is None:
            # 世代を持たない以前の記録は、元区間の試行が同じ発話を選んでいるときだけその世代を使う
            source = attempts.get(source_id) or {}
            generation = source.get("speech_generation") if cue_id in _own_sample_ids(source) else None
        refs[(source_id, cue_id)] = generation
    items: list[dict] = []
    stale: set[int] = set()
    transcripts: dict[str, tuple[dict[int, dict], set[int]]] = {}
    for (source_id, cue_id), generation in refs.items():
        row = rows.get(source_id)
        if row is None or row["state"] != "valid":
            continue
        number = int(row["segment_no"] or 1)
        if not generation or row["transcript_generation"] != generation:
            stale.add(number)
            continue
        if source_id not in transcripts:
            payload = connection.scalar(sa.select(segments.c.transcript_json).where(segments.c.id == source_id))
            cues = json.loads(payload) if payload is not None else []
            transcripts[source_id] = ({int(cue["index"]): cue for cue in cues}, _overlapping_cue_indices(cues))
        by_index, overlapping = transcripts[source_id]
        cue = by_index.get(cue_id)
        if cue is None:
            continue
        duration = int(cue["end_ms"]) - int(cue["start_ms"])
        if duration <= 0 or duration > EXTENDED_ASS_SAMPLE_MAX_MS:
            continue
        items.append({
            "segment_id": source_id,
            "segment_no": number,
            "generation": generation,
            "cue_id": cue_id,
            "start_ms": int(cue["start_ms"]),
            "end_ms": int(cue["end_ms"]),
            "duration_ms": duration,
            "overlaps": cue_id in overlapping,
            "short": duration < EXTENDED_ASS_SAMPLE_SHORT_MS,
            "excerpt": str(cue["text"]).replace("\r", " ").replace("\n", " ")[:48],
        })
    items.sort(key=lambda item: (item["segment_no"], item["cue_id"]))
    return {"items": items, "stale": sorted(stale)}


def _sample_issue_marks(
    header: dict | None, published_snapshot: dict | None, segment_id: str, generation: str | None, siblings: list[dict],
) -> list[dict]:
    """公開版で除外・品質異常になったサンプルを、選択一覧のカードへ結び付ける。世代が変わった区間の分は出さない。"""
    if not header or not header.get("sample_issues"):
        return []
    current = {item["id"]: item["generation"] for item in siblings}
    external = {
        (item.get("segment_no"), item.get("cue_id")): item
        for item in (published_snapshot or {}).get("external_samples") or [] if isinstance(item, dict)
    }
    marks = []
    for issue in header["sample_issues"]:
        if issue.get("segment_no") is None:
            if header.get("speech_generation") != generation:
                continue
            source_id = segment_id
        else:
            source = external.get((issue["segment_no"], issue["cue_id"])) or {}
            source_id = source.get("segment_id")
            if not source.get("speech_generation") or current.get(source_id) != source["speech_generation"]:
                continue
        marks.append({
            "segment_id": source_id, "cue_id": issue["cue_id"], "excluded": issue["excluded"], "reason": issue["reason"],
        })
    return marks


def speech_generation(seg) -> str | None:
    """Return the generation of the committed transcript."""
    row = seg._mapping if hasattr(seg, "_mapping") else seg
    return row.get("transcript_generation")


def read_transcript(seg) -> list[dict] | None:
    """Return the committed cues, including an empty list for confirmed silence."""
    row = seg._mapping if hasattr(seg, "_mapping") else seg
    payload = row.get("transcript_json")
    return json.loads(payload) if payload is not None else None


# 発話ごとの付帯情報。words は [[開始ms, 終了ms, 語], ...]。以前の行には無い。
_CUE_DETAIL_KEYS = (
    "timing_source", "timing_aligner", "quality_flags", "no_speech_prob", "compression_ratio", "words", "overlap_ratio",
    # 旧 overlap_ratio は自動・手動を区別できない。新しい計測は経路ごとに保存する。
    "timeline_overlap_ratio", "clip_overlap_ratio", "register_overlap_ratio",
)


def _precheck_overlap(cue: dict) -> tuple[str, float | None]:
    """手動で確認した発話はその値を優先する。旧値の測定経路は推定しない。"""
    for source, key in (("clip", "clip_overlap_ratio"), ("timeline", "timeline_overlap_ratio"), ("legacy", "overlap_ratio")):
        ratio = cue.get(key)
        if isinstance(ratio, (int, float)):
            return source, float(ratio)
    return "", None


def read_transcript_overlaps(seg) -> tuple[dict[int, float], dict[int, str], bool]:
    """事前検査の重なり率、測定経路、30秒以下の全発話が計測済みかを返す。"""
    cues = read_transcript(seg) or []
    ratios: dict[int, float] = {}
    sources: dict[int, str] = {}
    for cue in cues:
        idx = cue.get("index")
        source, ratio = _precheck_overlap(cue)
        if isinstance(idx, int) and ratio is not None:
            ratios[idx] = ratio
            sources[idx] = source
    measurable = [
        cue for cue in cues
        if isinstance(cue.get("index"), int) and 0 < int(cue.get("end_ms", 0)) - int(cue.get("start_ms", 0)) <= EXTENDED_ASS_SAMPLE_MAX_MS
    ]
    all_measured = bool(measurable) and all(int(cue["index"]) in ratios for cue in measurable)
    return ratios, sources, all_measured


def read_register_overlaps(seg) -> dict[int, float]:
    """保存済みの「登録時の実測」の重なり率。"""
    return {
        cue["index"]: float(cue["register_overlap_ratio"])
        for cue in read_transcript(seg) or []
        if isinstance(cue.get("index"), int) and isinstance(cue.get("register_overlap_ratio"), (int, float))
    }


def save_transcript_overlaps(
    engine, segment_id: str, generation: str, ratios: dict[int, float], key: str,
) -> bool:
    """発話ごとの重なり率を、同一世代の transcript_json へ永続化する（世代番号は変えない）。"""
    if not ratios or not generation:
        return False
    with engine.begin() as connection:
        row = connection.execute(
            sa.select(segments.c.transcript_json, segments.c.transcript_generation).where(segments.c.id == segment_id)
        ).mappings().first()
        if row is None or row["transcript_generation"] != generation or row["transcript_json"] is None:
            return False
        cues = json.loads(row["transcript_json"])
        changed = False
        for cue in cues:
            idx = cue.get("index")
            if isinstance(idx, int) and idx in ratios:
                value = round(float(ratios[idx]), 4)
                if cue.get(key) != value:
                    cue[key] = value
                    changed = True
        if not changed:
            return True
        updated = connection.execute(
            segments.update()
            .where(segments.c.id == segment_id, segments.c.transcript_generation == generation)
            .values(transcript_json=json.dumps(cues, ensure_ascii=False, separators=(",", ":")))
        )
        return updated.rowcount > 0


def _plain_cue(cue: dict) -> dict:
    """付帯情報を除いた発話。検索結果には渡さない。"""
    return {key: value for key, value in cue.items() if key not in _CUE_DETAIL_KEYS}


def _extended_cue(cue: dict) -> dict:
    """拡張ASSの子へ渡す発話。付帯情報は、未認識範囲と反復の判定に使う語時刻と無音確率だけ添える。"""
    return {**_plain_cue(cue), **{key: cue[key] for key in ("no_speech_prob", "words") if key in cue}}


def _other_speaker_cues(seg, speech_gen: str | None) -> dict[int, str]:
    """公開済み拡張ASSが別話者（S0x）だけに帰属した標準cue。番号→話者ラベル。

    話者の推定は拡張ASSにしか無い。所有を照合でき、ファイルの入力世代が現在の確定発話と同じときだけ使う。
    分割などで同じcueに対象話者や話者不明の発話が混じるものは含めない。
    """
    if seg["ass_kind"] != "extended" or not seg["ass_path"] or not speech_gen:
        return {}
    parsed = _read_extended_ass(seg["ass_path"], seg["ass_volume_id"], seg["ass_file_id"])
    if parsed is None or parsed["header"].get("speech_generation") != speech_gen:
        return {}
    speakers: dict[int, set[str]] = {}
    mine: set[int] = set()
    for event in parsed["events"]:
        if event["kind"] != "speech" or event["cue_id"] is None or event["op"] == "new":
            continue
        if event["role"] == "other":
            speakers.setdefault(event["cue_id"], set()).add(event["speaker_id"] or "S01")
        else:
            mine.add(event["cue_id"])
    return {cue_id: "・".join(sorted(ids)) for cue_id, ids in speakers.items() if cue_id not in mine}


def _mark_extended_events(events: list[dict], header: dict, seg) -> None:
    """拡張ASSの発話へ要確認の印を添える。

    認識スコアはファイルの `asr_lp` で判定する。語時刻の対応・無音確率・品質フラグはファイルに無いため、
    ファイルの入力世代が現在の確定発話と同じときだけ、標準cue番号で保存済みの発話から添える。
    """
    cues = read_transcript(seg) if header.get("speech_generation") == speech_generation(seg) else None
    by_index = {int(cue["index"]): cue for cue in cues or ()}
    for event in events:
        if event["kind"] != "speech":
            continue
        marks = review_marks(by_index.get(event["cue_id"], {}))
        if low_confidence(event["asr_logprob"]) and "low_confidence" not in marks:
            marks.insert(0, "low_confidence")
        event["review"] = marks


def new_transcript_generation() -> str:
    token = uuid4().int
    return f"{token >> 64}-{token & ((1 << 64) - 1)}"


def _no_active_extended_ass():
    # 初回の標準ASS待機中は種別がNULL。拡張ASSの実際の競合だけを除外する。
    return sa.or_(segments.c.ass_attempt_kind.is_distinct_from("extended"),
                  segments.c.ass_state.is_(None), segments.c.ass_state.not_in(("pending", "running")))


def _speech_inactive():
    return sa.or_(segments.c.speech_state.is_(None), segments.c.speech_state.not_in(("pending", "running")))


def _environment_block(reason: str | None) -> bool:
    text = (reason or "")
    lowered = text.lower()
    if "未取得" in text or "準備中" in text or "音声推論環境" in text:
        return True
    return any(token in lowered for token in ("cuda", "cublas", "cudnn", "gpu"))


def _processing_failure_reason(exc: BaseException, what: str, *, video: Path | None = None, action: str = "読み込め") -> str:
    """字幕処理の例外を利用者向けの理由にする。詳細は呼び出し側がログへ残す。"""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"{what}が時間内に終わりませんでした。詳しくはログを確認してください"
    return file_failure_reason(
        exc, video=video, action=action, fallback=f"{what}に失敗しました。詳しくはログを確認してください",
    )


def _engine_cause(detail: str) -> str | None:
    """推論子の出力から、利用者が対処できる原因を拾う。分からなければ None。"""
    lowered = detail.lower()
    gpu = _environment_block(lowered)
    if any(token in lowered for token in ("out of memory", "bad allocation", "bad_alloc", "memoryerror", "failed to allocate")):
        return "GPU のメモリが不足しています" if gpu else "メモリが不足しています"
    if any(token in lowered for token in ("cuda", "cublas", "cudnn", "gpu")):
        return "GPU（CUDA）でエラーが発生しました"
    return None


def _worker_detail(stderr: str) -> str:
    """推論子の標準エラーから、最後の失敗行以降を取り出す（前に出る警告を原因と取り違えない）。"""
    start = max(stderr.rfind("BLOCKED:"), stderr.rfind("FAILED:"))
    return stderr[start:] if start >= 0 else stderr


def speech_worker_reason(stderr: str, returncode: int) -> str:
    """音声認識の子プロセスの失敗理由。

    blocked（終了コード3）の文は、環境復旧後の再開判定 `_environment_block` の結果が出力と同じになるようにする。
    """
    detail = _worker_detail(stderr.strip())
    cause = _engine_cause(detail)
    if returncode != 3:
        return (
            f"音声認識に失敗しました：{cause}。GPU を使うほかのアプリやドライバを確認してください" if cause and "GPU" in cause
            else f"音声認識に失敗しました：{cause}" if cause
            else f"音声認識が異常終了しました（終了コード {returncode}）。ログを確認してください"
        )
    if not detail:
        return "音声推論環境が利用できません"
    if _environment_block(detail):
        if "未取得" in detail or "準備中" in detail:
            return "音声認識のモデルが未取得か準備中です。設定＞モデルを確認してください"
        return "GPU（CUDA）で音声認識を開始できません。GPU とドライバの状態を確認してください"
    if "model load failed" in detail:
        return "音声認識モデルを読み込めませんでした。設定＞モデルとログを確認してください"
    if "faster-whisper unavailable" in detail:
        return "音声認識に必要な部品を読み込めませんでした。ログを確認してください"
    return "音声認識を開始できませんでした。ログを確認してください"


def extended_ass_worker_reason(stderr: str, returncode: int) -> str:
    """拡張ASSの子プロセスの失敗理由。"""
    detail = _worker_detail(stderr.strip())
    if returncode == 3:
        if "model file missing" in detail:
            return "拡張ASS用モデルのファイルが見つかりません。設定＞モデルから取得し直してください"
        if "SHA-256 mismatch" in detail:
            return "拡張ASS用モデルのファイルが壊れています。設定＞モデルから取得し直してください"
        if "onnxruntime unavailable" in detail:
            return "拡張ASSの推論に必要な部品を読み込めませんでした。ログを確認してください"
        cause = _engine_cause(detail)
        return f"拡張ASSを開始できません：{cause}" if cause else "拡張ASS推論環境またはモデルが利用できません"
    cause = _engine_cause(detail)
    if cause:
        return f"拡張ASSの生成に失敗しました：{cause}"
    return f"拡張ASSの推論が異常終了しました（終了コード {returncode}）。ログを確認してください"


def _parse_tc(h: str, m: str, s: str, ms: str) -> int:
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms)


def _volume_hidden(path: str | None) -> bool:
    """ファイルが見えないとき、未接続のボリュームを欠落と区別する。"""
    if not path:
        return False
    target = Path(path)
    if target.is_file():
        return False
    try:
        return not volume_mounted(target)
    except (OSError, ValueError):
        return True


def parse_srt(path: Path) -> list[dict]:
    """管理済みSRTを安全に解析し {index, start_ms, end_ms, text} のリストを返す。"""
    text = path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\r?\n+", text.strip())
    cues = []
    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip() != ""]
        if len(lines) < 3:
            continue
        match = SRT_TIME_RE.match(lines[1].strip())
        if not match:
            continue
        start_ms = _parse_tc(*match.groups()[:4])
        end_ms = _parse_tc(*match.groups()[4:])
        if end_ms <= start_ms:
            continue
        cues.append({
            "index": len(cues) + 1,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text": "\n".join(lines[2:]),
        })
    return cues


def _parse_utc(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _segment_outside(started_at: str | None, duration_ms: int | None, window_start: datetime | None, window_end: datetime | None) -> bool:
    """区間の媒体範囲が日付窓の外なら、音声SRTを開かない。"""
    started = _parse_utc(started_at) if started_at else None
    if started is None:
        return False
    if window_end and started >= window_end:
        return True
    if window_start and duration_ms and duration_ms > 0:
        if started + timedelta(milliseconds=int(duration_ms)) <= window_start:
            return True
    return False


def speech_publish_plan(
    cues: list[dict], duration_ms: int, *, word_timestamps_skipped: bool, has_existing: bool,
    raw_cues_dropped: bool = False, empty_audio: bool = False,
) -> tuple[str, str]:
    """publish / empty / keep。正常な無発話は空の文字起こしを保存し、異常時は前回を残す。"""
    if empty_audio:
        return "keep", "抽出した音声が空のため文字起こしを更新できませんでした"
    if raw_cues_dropped:
        return "keep", "認識結果を字幕にできなかったため文字起こしを更新できませんでした"
    if word_timestamps_skipped and has_existing:
        return "keep", "語時刻を取得できなかったため前回の結果を保持しました"
    if duration_ms <= 0:
        return "keep", "媒体長が不明なため文字起こしを更新できませんでした"
    rendered = render_speech_srt(cues, duration_ms)
    if cues and not rendered:
        return "keep", "有効な発話時刻が無かったため文字起こしを更新できませんでした"
    if not rendered:
        return "empty", ""
    return "publish", ""


def _published_speech_cues(cues: list[dict], duration_ms: int):
    """SRTと個別診断で公開順・時刻・除外条件を揃える。"""
    if duration_ms <= 0:
        return
    for cue in sorted(cues, key=lambda c: (c["start_ms"], c["end_ms"])):
        body = ASS_CONTROL_RE.sub("", str(cue.get("text", ""))).strip()
        if not body:
            continue
        start = int(cue["start_ms"])
        end = int(cue["end_ms"])
        if end <= start or end <= 0 or start >= duration_ms:
            continue
        start = max(0, start)
        end = min(duration_ms, end)
        if end <= start:
            continue
        yield {**cue, "start_ms": start, "end_ms": end, "text": body}


def render_speech_srt(cues: list[dict], duration_ms: int) -> bytes:
    """有効な音声cueをUTF-8 SRTへ変換する。"""
    out = [
        f"{index}\n{_timecode(cue['start_ms'])} --> {_timecode(cue['end_ms'])}\n{cue['text']}"
        for index, cue in enumerate(_published_speech_cues(cues, duration_ms), 1)
    ]
    return ("\n\n".join(out) + "\n").encode("utf-8") if out else b""


def _escape_ass(text: str) -> str:
    """ASS制御文字・タグ・改行を安全化する。絵文字は本文に残す（要求§7.10）。"""
    cleaned = ASS_CONTROL_RE.sub("", text)
    cleaned = cleaned.replace("\\", "＼").replace("{", "｛").replace("}", "｝")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\N")
    return cleaned.strip()


_UNALIGNED_SECONDS_PER_CHAR = 0.2
_UNALIGNED_EXTRA_SECONDS = 1.0
# レーンが満杯のときに終了を早めてよいのは、これ以上表示したコメントだけ（10ms単位）。
_COMMENT_MIN_SHOWN_CS = 200


def adjust_speech_cues(cues: list[dict], duration_ms: int, ass_settings: dict) -> list[dict]:
    """音声cueの表示秒数を要求§7.10の規則で調整する。

    開始が同じ・時刻が重なる発話は、ここでは時刻を切り詰めない（`render_ass` が1つの
    表示まとまりにし、各発話を自分の開始時刻から積み上げる）。「次の発話」は自分より後に
    始まる最初のcueとし、それが自分の開始以前（＝重なっている）なら表示時間の上限として使わない。
    返す `start_ms`・`end_ms` はまとまり全体、`own_start_ms`・`own_end_ms` は元の発話の時刻。
    """
    gap_ms = round(float(ass_settings["speech_gap_threshold_seconds"]) * 1000)
    sec_per_char = float(ass_settings["speech_seconds_per_character"])
    min_ms = round(float(ass_settings["speech_min_duration_seconds"]) * 1000)
    max_ms = round(float(ass_settings["speech_max_duration_seconds"]) * 1000)

    # 1) 切り詰め前の元の時刻で、重なる発話・まとめないと最短表示時間を確保できない近接発話を
    #    1つのグループへまとめる（SRTの元の順を `order` として保持する）。
    indexed = []
    for order, cue in enumerate(cues):
        start = max(0, min(duration_ms - 1, cue["start_ms"]))
        end = max(start + 1, min(duration_ms, cue["end_ms"]))
        if end > start:
            indexed.append({
                "order": order, "start_ms": start, "end_ms": end, "text": cue["text"],
                "unaligned": cue.get("timing_source") == "segment", "words": cue.get("words"),
            })
    groups = _chain_merge_near_groups(_group_overlapping_speech_cues(indexed), gap_ms, min_ms)

    def limit_ms(members: list[dict]) -> int:
        """文字数から決める表示の上限。"""
        chars = sum(len("".join(c["text"].split())) for c in members)
        seconds = chars * sec_per_char
        if any(c["unaligned"] for c in members):
            # 語時刻に合わせられなかった発話は終了が声より後まで残りやすいため、話速に近い上限へ締める。
            seconds = min(seconds, chars * _UNALIGNED_SECONDS_PER_CHAR + _UNALIGNED_EXTRA_SECONDS)
        return max(min_ms, min(max_ms, round(seconds * 1000)))

    # 2) 各グループを1発話として表示時間を調整する（既存の近接・遠方の規則を適用）。
    adjusted = []
    for group_idx, group in enumerate(groups):
        group_start = min(c["start_ms"] for c in group)
        group_end = max(c["end_ms"] for c in group)
        newest_start = max(c["start_ms"] for c in group)
        next_start = min(c["start_ms"] for c in groups[group_idx + 1]) if group_idx + 1 < len(groups) else duration_ms
        if next_start - group_end <= gap_ms:
            # 続く発話（グループ）が近い：next_start を超えない範囲で、最後に出る発話も
            # 最短表示時間になるまで延ばす（自身の終了より手前へは縮めない）。
            floor_end = max(group_end, newest_start + min_ms)
            end = min(duration_ms, next_start, floor_end)
        else:
            # 無音へ伸びた過長グループは文字数基準の上限へ短縮し、最後に出る発話の最短表示秒数は保証する。
            newest = [c for c in group if c["start_ms"] == newest_start]
            capped = min(group_end, max(group_start + limit_ms(group), newest_start + limit_ms(newest)))
            visible_end = max(capped, newest_start + min_ms)
            end = min(duration_ms, next_start, visible_end)
        if end <= group_start:
            continue
        for member in sorted(group, key=lambda c: c["order"]):
            adjusted.append({
                "start_ms": group_start, "end_ms": end, "text": member["text"],
                "order": member["order"], "group": group_idx, "own_start_ms": member["start_ms"],
                "own_end_ms": member["end_ms"], "words": member["words"],
            })
    return adjusted


def _group_overlapping_speech_cues(cues: list[dict]) -> list[list[dict]]:
    """時刻が重なる発話を推移的に1つのグループへまとめる（端点接触は重なりとしない）。SRTの元の順を保つ。"""
    ordered = sorted(cues, key=lambda c: (c["start_ms"], c["end_ms"], c["order"]))
    groups: list[list[dict]] = []
    group_end = -1
    for cue in ordered:
        if groups and cue["start_ms"] < group_end:
            groups[-1].append(cue)
            group_end = max(group_end, cue["end_ms"])
        else:
            groups.append([cue])
            group_end = cue["end_ms"]
    return groups


def _chain_merge_near_groups(groups: list[list[dict]], gap_ms: int, min_ms: int) -> list[list[dict]]:
    """間が `gap_ms` 以下で、まとめないと最後の発話が最短表示時間 `min_ms` を確保できないグループを連鎖的に結合する。"""
    merged: list[list[dict]] = []
    idx = 0
    while idx < len(groups):
        current = list(groups[idx])
        newest_start = max(c["start_ms"] for c in current)
        cur_end = max(c["end_ms"] for c in current)
        while idx + 1 < len(groups):
            later = groups[idx + 1]
            later_start = min(c["start_ms"] for c in later)
            if later_start - cur_end <= gap_ms and cur_end - newest_start < min_ms:
                current += later
                newest_start = max(c["start_ms"] for c in later)
                cur_end = max(cur_end, max(c["end_ms"] for c in later))
                idx += 1
            else:
                break
        merged.append(current)
        idx += 1
    return merged


def speech_timing_summary(payload: dict, *, extract_ms: int, child_ms: int) -> dict:
    """推論子の処理内訳を、区間ごとの起動費用（起動・import・モデル読込）と推論本体に分けて集計する。"""
    raw = payload.get("timings_ms") if isinstance(payload, dict) else None
    timings = {key: int(value) for key, value in (raw or {}).items() if isinstance(value, (int, float))}
    inside = sum(timings.values())
    startup = sum(timings.get(key, 0) for key in ("worker_setup", "cuda_setup", "import", "model_load"))
    startup += max(0, child_ms - inside)
    inference = timings.get("vad", 0) + timings.get("transcribe", 0) + timings.get("word_timestamps", 0) + timings.get("retry", 0)
    audio_ms = payload.get("audio_ms") if isinstance(payload, dict) else None
    return {
        "extract_ms": extract_ms, "child_ms": child_ms, "startup_ms": startup, "inference_ms": inference,
        "startup_share": round(startup / child_ms, 3) if child_ms > 0 else None,
        "realtime_factor": round(inference / audio_ms, 3) if isinstance(audio_ms, int) and audio_ms > 0 else None,
        "timings_ms": timings,
    }


def log_speech_timings(segment_id: str, payload: dict, *, extract_ms: int, child_ms: int) -> dict:
    summary = speech_timing_summary(payload, extract_ms=extract_ms, child_ms=child_ms)
    logger.info(
        "音声認識 内訳 segment=%s 抽出=%sms 推論子=%sms 起動費用=%sms（%s） 推論=%sms 実時間比=%s 詳細=%s",
        segment_id, summary["extract_ms"], summary["child_ms"], summary["startup_ms"],
        "—" if summary["startup_share"] is None else f"{summary['startup_share']:.0%}",
        summary["inference_ms"], summary["realtime_factor"], summary["timings_ms"],
    )
    return summary


def _speech_group_pieces(
    group: list[dict], max_lines: int, speech_em: float, start_cs: int, end_cs: int,
) -> list[tuple[int, int, list]]:
    """まとまり内の各発話を自分の開始時刻から出し、前の行を残して積み上げる（要求§7.10）。

    行数の上限を超えるときは古い行から消す。1つの発話、または同時に始まる発話だけで上限を超える
    場合は、本文を落とさず時間順に分ける（`split_speech`。語時刻があれば語の境目で切り替える）。
    """
    # 末尾に 1cs（10ms）の肉眼不可視点滅片を作らないよう、終端直前に達した cue は最大 0.5 秒手前へ寄せる。
    min_tail_cs = min(50, max(1, (end_cs - start_cs) // 2))
    latest_cs = max(start_cs, end_cs - min_tail_cs)
    cues: list[tuple[int, int, int, list, dict | None]] = []  # (開始cs, 順, 元の終了cs, 行, 語の境目)
    for order, cue in enumerate(group):
        text = _escape_ass(cue["text"])
        if not text:
            continue
        breaks = word_breaks(text, cue.get("words"))
        lines = wrap_ass_text(text, speech_em, max_lines, breaks)
        if not lines:
            continue
        own_cs = max(start_cs, min(latest_cs, round(cue["own_start_ms"] / 10)))
        own_end = round(cue.get("own_end_ms", cue["own_start_ms"]) / 10)
        cues.append((own_cs, order, own_end, lines, breaks))
    if not cues:
        return []
    cues.sort(key=lambda item: item[:2])
    # 先頭の発話はまとまりの開始から出す。
    cues = [(start_cs if own == cues[0][0] else own, *rest) for own, *rest in cues]

    arrivals: dict[int, list[tuple[int, list]]] = {}  # 時刻cs → [(順, その時刻に出す行)]
    for own_cs, order, own_end, lines, breaks in cues:
        if len(lines) <= max_lines:
            arrivals.setdefault(own_cs, []).append((order, lines))
            continue
        later = min((item[0] for item in cues if item[0] > own_cs), default=end_cs)
        window_end = end_cs if later == end_cs else min(end_cs, max(own_end, later))
        for page_start, _, page in split_speech(lines, max_lines, own_cs, window_end, breaks):
            arrivals.setdefault(page_start, []).append((order, page))

    out: list[tuple[int, int, list]] = []
    visible: list[tuple[int, tuple]] = []  # (順, 行)
    times = sorted(arrivals)
    for index, time_cs in enumerate(times):
        until = times[index + 1] if index + 1 < len(times) else end_cs
        batch = sorted(arrivals[time_cs], key=lambda item: item[0])
        incoming = [(order, line) for order, lines in batch for line in lines]
        replaced = {order for order, _ in batch}
        visible = [item for item in visible if item[0] not in replaced]
        if len(incoming) > max_lines:
            lines = [line for _, line in incoming]
            out.extend(split_speech(lines, max_lines, time_cs, until))
            visible = incoming[-len(out[-1][2]):]
            continue
        visible = (visible + incoming)[-max_lines:]
        out.append((time_cs, until, [line for _, line in visible]))
    return out

def _ass_recording_info(engine, sess, seg, zone: ZoneInfo) -> tuple[tuple[str, ...], str | None]:
    """両ASSの共通ヘッダー。1ファイルの区間を基準にし、取り込み処理の時刻は使わない。"""
    external = sess.origin == EXTERNAL_ORIGIN
    meta = sess.external_metadata or {}
    if external:
        title = meta.get("title") or sess.external_title
        platform, account = meta.get("platform"), meta.get("account")
        name = meta.get("streamer")
        if not name and sess.speaker_profile_id:
            with engine.connect() as conn:
                name = conn.scalar(sa.select(speaker_profiles.c.name).where(speaker_profiles.c.id == sess.speaker_profile_id))
        date_source = meta.get("date_source", "unknown") if sess.started_at_known else "unknown"
    else:
        with engine.connect() as conn:
            title, platform, account, name = conn.execute(
                sa.select(broadcasts.c.title, broadcasts.c.platform, broadcasts.c.account, streamers.c.display_name)
                .select_from(broadcasts.outerjoin(streamers, sa.and_(
                    broadcasts.c.platform == streamers.c.platform, broadcasts.c.account == streamers.c.normalized_id,
                ))).where(broadcasts.c.id == sess.broadcast_id)
            ).one()
        date_source = seg.sync_method or "recording"

    start = datetime.fromisoformat(seg.started_at) if seg.started_at and sess.started_at_known else None
    end = datetime.fromisoformat(seg.wall_ended_at) if not external and seg.wall_ended_at else None
    duration = None
    if seg.duration_ms is not None:
        seconds, ms = divmod(seg.duration_ms, 1000)
        hours, seconds = divmod(seconds, 3600)
        duration = f"{hours:02d}:{seconds // 60:02d}:{seconds % 60:02d}" + (f".{ms:03d}" if ms else "")
        if start and not end:
            end = start + timedelta(milliseconds=seg.duration_ms)
    if start and date_source in ("filename-date", "manual-date"):
        start_text = start.astimezone(zone).date().isoformat()
        start = end = None
    else:
        start_text = start.astimezone(zone).isoformat() if start else None

    def field(value) -> str:
        # 配信者やTXT由来の改行・制御文字で別のヘッダーや字幕行を作らせない。
        return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", value or "").split()) or "unknown"

    platforms = {"twitcasting": "TwitCasting", "tiktok": "TikTok", "instagram": "Instagram Live"}
    header = (
        f"Title: {field(title)}",
        f"; Platform: {field(platforms.get(platform, platform))}",
        f"; Streamer: {field(name)}",
        f"; Streamer-ID: {field('@' + account.lstrip('@') if account else None)}",
        f"; Recording-Start: {field(start_text)}",
        f"; Recording-End: {field(end.astimezone(zone).isoformat() if end else None)}",
        f"; Duration: {field(duration)}",
        f"; Timezone: {field(zone.key)}",
        f"; Source: {field(sess.origin)}",
        f"; Date-Source: {field(date_source)}",
    )
    return header, start.astimezone(UTC).isoformat() if start else None


def render_ass(
    *, speech_cues: list[dict], comment_cues: list[dict], duration_ms: int,
    width: int, height: int, ass_settings: dict, recording_header: tuple[str, ...] = (),
) -> tuple[bytes, int]:
    """発話とコメントのcueから統合ASSと省略コメント数を返す。"""
    scale = min(width, height) / 1080.0
    speech_fs = max(12, round(int(ass_settings["speech_font_size"]) * scale))
    comment_fs = max(10, round(int(ass_settings["comment_font_size"]) * scale))
    outline = scaled_border(int(ass_settings["outline_width"]), scale)
    shadow = scaled_border(int(ass_settings["shadow_width"]), scale)
    font_name = str(ass_settings["font_name"])
    margin_h = max(20, round(width * 0.04))
    margin_v_speech = max(24, round(height * 0.04))
    top_margin = max(24, round(height * 0.04))
    speech_stack = speech_stack_height(width, height, speech_fs)
    speech_lines = speech_max_lines(width, height)
    speech_em = line_width_em(width, margin_h, speech_fs)
    comment_em = line_width_em(width, margin_h, comment_fs)

    header = "\n".join([
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        # 色を動画の色空間で変換しない（プレイヤーごとの色ずれを避ける）
        "YCbCr Matrix: None",
        *recording_header,
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Speech,{font_name},{speech_fs},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        f"0,0,0,0,100,100,0,0,1,{outline},{shadow},2,{margin_h},{margin_h},{margin_v_speech},1",
        f"Style: Comment,{font_name},{comment_fs},&H0000FFFF,&H000000FF,&H00000000,&H80000000,"
        f"0,0,0,0,100,100,0,0,1,{outline},{shadow},2,{margin_h},{margin_h},{margin_v_speech + speech_stack},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ])

    events: list[tuple[int, int, str]] = []
    speech_groups: dict[int, list[dict]] = {}
    group_order: list[int] = []
    for cue in adjust_speech_cues(speech_cues, duration_ms, ass_settings):
        gid = cue["group"]
        if gid not in speech_groups:
            speech_groups[gid] = []
            group_order.append(gid)
        speech_groups[gid].append(cue)
    for gid in group_order:
        # グループ内はSRTの元の順（入力順）で上下に並べる。全メンバーが同じ表示時間を持つ。
        group = sorted(speech_groups[gid], key=lambda c: c["order"])
        start_cs, end_cs = clamp_ass_cs_pair(group[0]["start_ms"], group[0]["end_ms"], duration_ms)
        for piece_start, piece_end, piece in _speech_group_pieces(group, speech_lines, speech_em, start_cs, end_cs):
            events.append((piece_start * 10, 0, f"Dialogue: 1,{format_ass_cs(piece_start)},{format_ass_cs(piece_end)},Speech,,0,0,0,,{join_ass_lines(piece)}"))

    # コメントのレーン割当（音声の上側へ折返し行数分の連続レーンを確保）。満杯のときは、2秒以上
    # 表示した最も古いコメントの終了を新しいコメントの開始まで縮めて入れる（開始時刻は変えない）。
    # それでも入らない場合と、全レーンでも入らない行数の場合は、決定的に省略数を記録する。
    # 空きの判定は出力と同じ10ms丸め後の時刻で行う（拡張ASSと同じ基準）。
    lane_step = max(24, round(comment_fs * 1.35))
    lane_cap = 12 if height > width else 8
    max_lanes = max(1, min(lane_cap, (height - top_margin - margin_v_speech - speech_stack) // lane_step))
    lane_free_at = [0] * max_lanes
    lane_owner = [0] * max_lanes  # 空きでないレーンだけ意味を持つ（placed の添字）
    placed: list[dict] = []
    omitted = shortened = 0
    for cue in sorted(comment_cues, key=lambda c: (c["start_ms"], c["end_ms"])):
        text = _escape_ass(cue["text"])
        if not text:
            continue
        start = max(0, min(duration_ms - 1, cue["start_ms"]))
        end = max(start + 1, min(duration_ms, cue["end_ms"]))
        lines = wrap_ass_text(text, comment_em)
        span = max(1, len(lines))
        start_cs, end_cs = clamp_ass_cs_pair(start, end, duration_ms)
        lane = None if span > max_lanes else _allocate_comment_lane(lane_free_at, start_cs * 10, span)
        if lane is None and span <= max_lanes:
            candidates = []
            for first in range(max_lanes - span + 1):
                owners = {lane_owner[s] for s in range(first, first + span) if lane_free_at[s] > start_cs * 10}
                if all(start_cs - placed[o]["start_cs"] >= _COMMENT_MIN_SHOWN_CS for o in owners):
                    candidates.append((min(placed[o]["start_cs"] for o in owners), len(owners), first, sorted(owners)))
            if candidates:
                _, _, lane, owners = min(candidates)
                for owner in owners:
                    old = placed[owner]
                    old["end_cs"] = start_cs
                    for slot in range(old["lane"], old["lane"] + old["span"]):
                        if lane_owner[slot] == owner:
                            lane_free_at[slot] = start_cs * 10
                shortened += len(owners)
        if lane is None:
            omitted += 1
            continue
        for slot in range(lane, lane + span):
            lane_free_at[slot] = end_cs * 10
            lane_owner[slot] = len(placed)
        placed.append({
            "start": start, "start_cs": start_cs, "end_cs": end_cs, "lane": lane, "span": span, "lines": lines,
        })

    for item in placed:
        margin_v = margin_v_speech + speech_stack + item["lane"] * lane_step
        events.append((item["start"], 1, (
            f"Dialogue: 0,{format_ass_cs(item['start_cs'])},{format_ass_cs(item['end_cs'])},Comment,,0,0,{margin_v},,"
            f"{join_ass_lines(item['lines'])}"
        )))
    if shortened or omitted:
        logger.info("統合ASSのコメント配置 短縮=%d 省略=%d", shortened, omitted)

    if not events:
        return b"", omitted
    events.sort(key=lambda item: (item[0], item[1]))
    body = header + "\n" + "\n".join(line for _, _, line in events) + "\n"
    return body.encode("utf-8-sig"), omitted


def _preview_window(start: int, end: int, others: list[tuple[int, int]], duration: int) -> tuple[int, int]:
    """試聴の切り出し範囲。発話本体を上限30秒まで最優先で確保し、残り枠で隣の発話に入らない前後余白を配分する。"""
    if end <= start or start < 0 or (duration and start >= duration):
        raise ValueError("発話の時刻範囲が無効です")
    body_end = min(end, start + PREVIEW_MAX_MS)
    if duration:
        body_end = min(body_end, duration)
    slack = max(0, PREVIEW_MAX_MS - (body_end - start))
    before = [o_end for _, o_end in others if o_end <= start]
    after = [o_start for o_start, _ in others if o_start >= end]
    min_start = max([0, start - PREVIEW_PAD_MS, *before])
    max_end = min([body_end + PREVIEW_PAD_MS, *after])
    if duration:
        max_end = min(max_end, duration)
    want_before = max(0, start - min_start)
    want_after = max(0, max_end - body_end)
    if want_before + want_after <= slack:
        pad_before, pad_after = want_before, want_after
    else:
        half = slack // 2
        pad_before = min(want_before, half)
        pad_after = min(want_after, slack - pad_before)
        pad_before = min(want_before, slack - pad_after)
    return start - pad_before, body_end + pad_after


def extended_ass_generation(seg) -> str | None:
    """公開済み拡張ASSの世代（所有識別子）。置換公開でファイル識別子が変わると別世代になる。"""
    get = seg.get if isinstance(seg, dict) else (lambda key: getattr(seg, key, None))
    vol, fid = get("ass_volume_id"), get("ass_file_id")
    if get("ass_kind") != "extended" or not get("ass_path") or not vol or not fid:
        return None
    return f"{int(vol)}-{int(fid)}"


def _auto_ass_target_current(seg, snapshot: dict) -> bool:
    """録画後の自動実行は標準版のみ。ボタンからの再生成は確認した公開世代に限る。"""
    if "overwrite_generation" not in snapshot:
        return seg.ass_kind == "standard" and bool(seg.ass_path)
    expected = snapshot["overwrite_generation"]
    if seg.ass_kind == "extended":
        try:
            return (bool(expected) and extended_ass_generation(seg) == expected
                    and file_identity(checked_local_path(Path(seg.ass_path))) == (int(seg.ass_volume_id), int(seg.ass_file_id)))
        except (OSError, TypeError, ValueError):
            return False
    return expected is None


_EXTENDED_VIEW_MAX_BYTES = 64 * 1024 * 1024
_extended_view_cache: dict[str, tuple[tuple, dict]] = {}


def _read_extended_ass(path: str, volume_id, file_id) -> dict | None:
    """所有世代が一致する拡張ASSだけを読み、解析結果を (識別子, 更新時刻, 大きさ) 単位で再利用する。"""
    if not volume_id or not file_id:
        return None
    try:
        target = checked_local_path(Path(path))
        if not target.is_file() or file_identity(target) != (int(volume_id), int(file_id)):
            return None
        stat = target.stat()
        if stat.st_size > _EXTENDED_VIEW_MAX_BYTES:
            return None
        key = (int(volume_id), int(file_id), stat.st_mtime_ns, stat.st_size)
        cached = _extended_view_cache.get(str(target))
        if cached is not None and cached[0] == key:
            return cached[1]
        parsed = parse_extended_ass(target.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if len(_extended_view_cache) >= 8:
        _extended_view_cache.pop(next(iter(_extended_view_cache)))
    _extended_view_cache[str(target)] = (key, parsed)
    return parsed


def _owned_subtitle(path: str | None, volume_id, file_id) -> bool:
    """DBに記録した所有世代と実ファイルが一致するときだけ字幕入力として使う。"""
    if not path or not volume_id or not file_id:
        return False
    try:
        target = Path(path)
        return target.is_file() and file_identity(target) == (int(volume_id), int(file_id))
    except (OSError, ValueError):
        return False


def _publish_or_replace(
    target: Path, content: bytes, *, existing_path: str | None, existing_id: tuple[int, int] | None,
    operation=None, replace_only: bool = False,
) -> tuple[int, int]:
    """初回は排他的非上書き、再生成時は所有・世代照合のうえ同一ボリューム一時ファイルから原子置換する。"""
    if operation:
        engine, seg, kind, pins = operation
        # 同名フォルダーへの誤公開を防ぐ。呼出側のDB確定と置換の回収まで保持する。
        pins.enter_context(pin_subtitle_source(seg, target))
    target = checked_local_path(target)
    if existing_path and existing_id and Path(existing_path) == target and target.is_file():
        if file_identity(target) != existing_id:
            raise ValueError("既存字幕ファイルの所有・世代が一致しないため置換を拒否しました")
        handle, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}.", suffix=".part")
        temporary = Path(tmp_name)
        parked = None
        identity = None
        try:
            with os.fdopen(handle, "wb") as stream:
                info = os.fstat(stream.fileno())
                identity = (info.st_dev, info.st_ino)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if operation:
                parked = reserve_subtitle_replacement(engine, seg.id, kind, target, temporary, existing_id, identity, content=content)
                replace_owned(temporary, target, existing_id, parked_path=parked, source_id=identity)
            else:
                replace_owned(temporary, target, existing_id, source_id=identity)
            return identity
        except BaseException:
            if parked is None and identity:
                try:
                    remove_owned(temporary, identity)
                except (OSError, ValueError):
                    pass
            raise
    if replace_only:
        raise ValueError("出力済み字幕のパスまたは所有情報を確認できません")
    if operation:
        if kind == "ass" and existing_path and Path(existing_path) != target:
            if not existing_id or checked_local_path(Path(existing_path)) != target.with_name(target.stem + "_extended.ass"):
                raise ValueError("旧名の拡張ASSの保存先を確認できません")
            return publish_initial_subtitle(engine, seg.id, kind, target, content, legacy_id=existing_id)
        return publish_initial_subtitle(engine, seg.id, kind, target, content, missing_id=existing_id)
    write_new(target, content)
    return file_identity(target)


class SubtitleStopping(Exception):
    """停止要求により字幕ジョブを受け付けなかった。"""


class SubtitlePipeline:
    """収集収束後のコメントSRT・音声SRT・統合ASSを単一キュー（推論同時1件・セッション直列化）で管理。"""

    def __init__(
        self, engine, settings: dict, models, events, *, transcribe_fn=None, archive_control: Path | None = None,
        work_dir: Path | None = None, gpu_occupancy=None, extended_ass_fn=None, migration_running=None,
        extended_ass_worker_fn=None,
    ):
        self.engine = engine
        self.settings = settings
        self.models = models
        self.events = events
        self.transcribe_fn = transcribe_fn
        self.extended_ass_fn = extended_ass_fn
        self.extended_ass_worker_fn = extended_ass_worker_fn
        self.voices = None
        self.migration_running = migration_running
        self.archive_control = archive_control
        self.work_dir = work_dir
        self._preview_slot = threading.Semaphore(1)
        # 区間ID → (文字起こしの世代, 発話数, 最後の発話の開始ms)。search_speech_page が使う。
        self._speech_extents: dict[str, tuple[str, int, int]] = {}
        self._gpu_occupancy = gpu_occupancy or query_cuda_occupancy
        self._cuda_block = cuda_start_block if gpu_occupancy is None else None
        self._gpu_idle_since: float | None = None
        self._gpu_observed_at: float | None = None
        self._queue: queue.PriorityQueue[tuple[int, int, str, str]] = queue.PriorityQueue()
        self._seq = 0
        self._queued: set[tuple[str, str]] = set()
        self._deferred_extended_ass: dict[str, float] = {}
        # 処理中の試行ごとの利用者の中止要求（_lock で保護）
        self._cancel: dict[tuple[str, str], threading.Event] = {}
        self._last_recover_at = float("-inf")
        self._session_locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _session_lock(self, session_id: str) -> threading.RLock:
        return session_work_lock(session_id)

    def _archive_deletion_recorded(self, session_id: str) -> bool:
        return bool(self.archive_control and archive_delete_phase(self.archive_control, session_id))

    def _recover_interrupted_extended_ass(self, reason: str) -> int:
        """拡張ASSの未着手pending・処理中runningを前回正常版保護のまま中断失敗へ回収する。"""
        now_iso = datetime.now(UTC).isoformat()
        with self.engine.begin() as connection:
            result = connection.execute(
                segments.update()
                .where(
                    segments.c.ass_attempt_kind == "extended",
                    segments.c.ass_state.in_(("pending", "running")),
                )
                .values(
                    ass_state="failed",
                    ass_error=sa.case(
                        (sa.and_(segments.c.ass_state == "running", segments.c.ass_error == _ASS_ABORT_REQUESTED),
                         USER_ABORTED_REASON),
                        else_=stored_reason(reason),
                    ),
                    ass_updated_at=now_iso,
                )
            )
            return int(result.rowcount or 0)

    def _session_has_active_extended_ass(self, connection, session_id: str) -> bool:
        count = connection.scalar(
            sa.select(sa.func.count())
            .select_from(segments)
            .where(
                segments.c.session_id == session_id,
                segments.c.state == "valid",
                segments.c.ass_attempt_kind == "extended",
                segments.c.ass_state.in_(("pending", "running")),
            )
        )
        return bool(count)

    def _cleanup_orphan_temp_dirs(self) -> int:
        """起動時に残置された .extended-ass-* / .speech-* / .preview-* 一時ディレクトリを安全に清掃する。"""
        if not self.work_dir:
            return 0
        try:
            root = checked_local_path(Path(self.work_dir))
        except ValueError:
            return 0
        if not root.is_dir():
            return 0
        removed = 0
        for entry in root.iterdir():
            if not any(entry.name.startswith(prefix) for prefix in _ORPHAN_TEMP_PREFIXES):
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
        return removed

    def _requeue_deferred_extended_ass(self) -> int:
        """GPU空き待ちで遅延した拡張ASSを有限間隔で再投入する（recover_pending へは載せない）。"""
        now = time.monotonic()
        due: list[str] = []
        with self._lock:
            for seg_id, wake_at in list(self._deferred_extended_ass.items()):
                if now >= wake_at:
                    self._deferred_extended_ass.pop(seg_id, None)
                    due.append(seg_id)
        for seg_id in due:
            self._enqueue("extended_ass", seg_id)
        return len(due)

    def start(self) -> None:
        self._cleanup_orphan_temp_dirs()
        reconcile_subtitle_replacements(self.engine)
        # 中断回収を先に行う。解除は拡張ASSが pending/running の区間を飛ばすため、
        # 逆順だと前回中断した区間の環境起因 blocked が次回起動まで残る（EA-R11）。
        self._recover_interrupted_extended_ass("前回の拡張ASS処理が中断されたため失敗として回収しました")
        self.release_environment_blocked()
        with self.engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.speech_state == "running").values(speech_state="pending"))
        self.recover_pending()
        self._last_recover_at = time.monotonic()
        self._thread = threading.Thread(target=self._worker, name="subtitle-pipeline", daemon=True)
        self._thread.start()

    def _on_queue_idle(self) -> None:
        """キューが空のときの保守処理。遅延再投入があっても recover_pending を一定間隔で必ず実行する（EA-R10）。"""
        requeued = self._requeue_deferred_extended_ass()
        now = time.monotonic()
        if requeued > 0 and now - self._last_recover_at < _RECOVER_PENDING_MAX_INTERVAL_SECONDS:
            return
        self._last_recover_at = now
        try:
            self.recover_pending(include_running=True)
        except Exception:
            logger.exception("subtitle pipeline recover_pending error")

    def _next_queue_timeout(self) -> float:
        """遅延中の拡張ASSがある場合は最短起床時刻に合わせて待機上限を短縮する。"""
        with self._lock:
            if not self._deferred_extended_ass:
                return 5.0
            next_wake = min(self._deferred_extended_ass.values())
        return min(5.0, max(0.1, next_wake - time.monotonic()))

    def request_stop(self) -> None:
        """受付終了が通知済みでも、キュー待ちの字幕処理を起こす。"""
        self._stop.set()
        self._queue.put((0, 0, "__stop__", ""))

    def stop(self, timeout: float | None = None) -> int:
        """字幕処理を止める。期限内に回収できなかったワーカー数（0または1）を返す。"""
        self.request_stop()
        with self._lock:
            self._deferred_extended_ass.clear()
        budget = float(self.settings["runtime"]["speech_shutdown_timeout_seconds"])
        if timeout is not None:
            budget = min(budget, max(0.0, float(timeout)))
        if self._thread:
            self._thread.join(timeout=budget)
        self._recover_interrupted_extended_ass("停止要求により拡張ASS処理を中断しました")
        return 1 if self._thread is not None and self._thread.is_alive() else 0

    def recover_pending(self, *, include_running: bool = True) -> int:
        """未投入・未完了字幕（収束済みセッション）を検出して再投入する（要求§7.8）。"""
        states = ["pending", "running"] if include_running else ["pending"]
        count = 0
        with self.engine.connect() as connection:
            rows = connection.execute(
                sa.select(
                    segments.c.id, segments.c.session_id, segments.c.speech_state,
                    segments.c.ass_state, segments.c.ass_kind, segments.c.ass_attempt_kind,
                )
                .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id))
                .where(
                    sessions.c.ended_at.is_not(None),
                    segments.c.state == "valid",
                    sa.or_(
                        segments.c.speech_state.is_(None),
                        segments.c.speech_state.in_(states),
                        segments.c.ass_state.is_(None),
                        segments.c.ass_state.in_(states),
                    ),
                )
            ).all()
        for row in rows:
            if self._archive_deletion_recorded(row.session_id):
                continue
            if row.speech_state is None or row.speech_state in states:
                if self._enqueue("speech", row.id):
                    count += 1
            elif (
                row.speech_state != "running"
                and row.ass_attempt_kind != "extended"
                and row.ass_kind != "extended"
                and (row.ass_state is None or row.ass_state in states)
            ):
                if self._enqueue("ass", row.id):
                    count += 1
        return count

    def _fail_running(self, kind: str, seg_id: str, exc: BaseException) -> None:
        mapping = {
            "speech": (segments.c.speech_state, "speech_error", "speech_updated_at"),
            "ass": (segments.c.ass_state, "ass_error", "ass_updated_at"),
        }
        if kind not in mapping:
            return
        state_col, error_col, updated_col = mapping[kind]
        reason = _processing_failure_reason(exc, "字幕の処理", action="処理でき")  # 詳細は呼び出し側がログに残している
        now_iso = datetime.now(UTC).isoformat()
        with self.engine.begin() as connection:
            connection.execute(segments.update().where(segments.c.id == seg_id, state_col == "running").values(**{
                state_col.key: "failed", error_col: reason, updated_col: now_iso,
            }))

    def release_environment_blocked(self) -> int:
        """モデル欠落や推論環境の blocked だけを pending に戻して再投入する。"""
        now_iso = datetime.now(UTC).isoformat()
        released = []
        try:
            with self._submission_transaction() as connection:
                rows = connection.execute(sa.select(segments).where(segments.c.speech_state == "blocked")).all()
                for row in rows:
                    if row.ass_attempt_kind == "extended" and row.ass_state in ("pending", "running"):
                        continue
                    if not _environment_block(row.speech_error):
                        continue
                    # 読取後の手動再生成・取消・拡張ASS受付を上書きしない。
                    updated = connection.execute(segments.update().where(
                        segments.c.id == row.id, segments.c.state == "valid",
                        segments.c.speech_state == "blocked", segments.c.speech_error == row.speech_error,
                        segments.c.speech_updated_at == row.speech_updated_at,
                        segments.c.transcript_generation == row.transcript_generation,
                        _no_active_extended_ass(),
                    ).values(
                        speech_state="pending", speech_error=None, speech_updated_at=now_iso,
                    )).rowcount
                    if updated:
                        released.append(row.id)
        except SubtitleStopping:
            return 0  # 次回起動時に再判定する。
        for seg_id in released:
            self._enqueue("speech", seg_id)
        return len(released)

    def _enqueue(self, kind: str, seg_id: str) -> bool:
        key = (kind, seg_id)
        with self._lock:
            if self._stop.is_set() or key in self._queued:
                return False
            self._queued.add(key)
            self._seq += 1
            seq = self._seq
        prio = _QUEUE_PRIORITY.get(kind, 3) + (_EXTERNAL_PRIORITY_OFFSET if self._is_external_segment(seg_id) else 0)
        self._queue.put((prio, seq, kind, seg_id))
        return True

    def _is_external_segment(self, seg_id: str) -> bool:
        """外部動画の区間か。取り出す順で、新規録画の後処理より後ろに回すために使う。"""
        with self.engine.connect() as connection:
            origin = connection.scalar(
                sa.select(sessions.c.origin).select_from(segments.join(sessions, segments.c.session_id == sessions.c.id))
                .where(segments.c.id == seg_id)
            )
        return origin == EXTERNAL_ORIGIN

    def enqueue_session(self, session_id: str) -> int:
        with self.engine.connect() as connection:
            seg_ids = connection.scalars(
                sa.select(segments.c.id).where(segments.c.session_id == session_id, segments.c.state == "valid")
            ).all()
        added = 0
        for seg_id in seg_ids:
            if self._enqueue("speech", seg_id):
                added += 1
        return added

    def _worker(self) -> None:
        while not self._stop.is_set():
            self._requeue_deferred_extended_ass()
            try:
                _prio, _seq, kind, seg_id = self._queue.get(timeout=self._next_queue_timeout())
            except queue.Empty:
                self._on_queue_idle()
                continue
            if kind == "__stop__":
                break
            try:
                if self._stop.is_set():
                    break
                if kind == "extended_ass":
                    # 拡張ASSは取出し後はDBの試行IDと状態で排他する。旧試行の後片付けで
                    # 取消・結果確定直後に再受付した別試行の投入を妨げない。
                    with self._lock:
                        if (kind, seg_id) not in self._queued:
                            continue
                        self._queued.remove((kind, seg_id))
                    self._run_extended_ass_for_segment(seg_id)
                elif kind == "speech":
                    self._start_speech_or_wait(seg_id)
                elif kind == "ass":
                    self.run_ass_for_segment(seg_id)
            except Exception as exc:
                logger.exception("subtitle pipeline worker error kind=%s seg_id=%s", kind, seg_id)
                try:
                    self._fail_running(kind, seg_id, exc)
                except Exception:
                    logger.exception("subtitle pipeline fail-record error kind=%s seg_id=%s", kind, seg_id)
                    self._stop.wait(1.0)
            finally:
                if kind != "extended_ass":
                    with self._lock:
                        self._queued.discard((kind, seg_id))
                self.events.notify("speech", "history", "dashboard", "system")

    # ------------------------------------------------------------ コメントSRT再生成
    def regenerate_comment_srt(self, seg_id: str) -> dict:
        return self._update_comments(seg_id, export=True)

    def save_comment_sync(
        self, seg_id: str, *, sync_offset_ms: int | None = None, expected_sync_offset_ms: int | None = None,
        use_timeline_shifts: bool | None = None, expected_use_timeline_shifts: bool | None = None,
    ) -> dict:
        return self._update_comments(
            seg_id, export=False, sync_offset_ms=sync_offset_ms, expected_sync_offset_ms=expected_sync_offset_ms,
            use_timeline_shifts=use_timeline_shifts, expected_use_timeline_shifts=expected_use_timeline_shifts,
        )

    def _update_comments(
        self, seg_id: str, *, export: bool, sync_offset_ms: int | None = None, expected_sync_offset_ms: int | None = None,
        use_timeline_shifts: bool | None = None, expected_use_timeline_shifts: bool | None = None,
    ) -> dict:
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            if seg is None or seg.state != "valid":
                raise ValueError("保存済みの録画区間が見つかりません")
            sess = connection.execute(sa.select(sessions).where(sessions.c.id == seg.session_id)).first()
            if sess is None:
                raise ValueError("保存済みの録画区間が見つかりません")
            if sess.ended_at is None:
                raise RuntimeError("取得が収束していないため再生成できません")
            session_id = seg.session_id
        with self._session_lock(session_id):
            if self._archive_deletion_recorded(session_id):
                raise RuntimeError("アーカイブの削除処理が開始されているため字幕を更新できません")
            if not reconcile_subtitle_replacements(self.engine, session_id):
                raise RuntimeError(subtitle_hold_message(
                    self.engine, session_id, "字幕の置換状態を照合できません。使用中のファイルを閉じて再試行してください",
                ))
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
                sess = connection.execute(sa.select(sessions).where(sessions.c.id == session_id)).first()
                peers = connection.execute(
                    sa.select(segments).where(segments.c.session_id == session_id, segments.c.state == "valid")
                    .order_by(segments.c.segment_no.asc())
                ).all()
                rows = connection.execute(
                    sa.select(comments).where(comments.c.session_id == session_id).order_by(comments.c.id.asc())
                ).all()
                has_active_extended = self._session_has_active_extended_ass(connection, session_id)
            if seg is None or seg.state != "valid":
                raise ValueError("保存済みの録画区間が見つかりません")
            if sess is None or sess.ended_at is None:
                raise ValueError("取得が収束していないため再生成できません")
            if has_active_extended:
                raise RuntimeError("同じセッションで拡張ASSを生成中のためコメントSRTを更新できません")
            saved_use_shifts = True if seg.timeline_shift_enabled is None else bool(seg.timeline_shift_enabled)
            if expected_sync_offset_ms is not None and expected_sync_offset_ms != seg.sync_offset_ms:
                raise RuntimeError("別の操作で同期補正が変更されました。現在値を確認してください")
            if expected_use_timeline_shifts is not None and expected_use_timeline_shifts != saved_use_shifts:
                raise RuntimeError("別の操作で同期補正が変更されました。現在値を確認してください")
            now_iso = datetime.now(UTC).isoformat()
            if segment_clock_from_row(seg) is None or not seg.path:
                if not export:
                    raise RuntimeError("同期基準が不足しています")
                with self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        srt_state="held", srt_error="同期基準が不足しています", srt_updated_at=now_iso,
                    ))
                return {"segment_id": seg_id, "srt_state": "held"}
            offset = seg.sync_offset_ms if sync_offset_ms is None else sync_offset_ms
            effective_use_shifts = saved_use_shifts if use_timeline_shifts is None else bool(use_timeline_shifts)
            clocks: list[SegmentClock] = []
            usable = []
            for item in peers:
                if not item.path:
                    continue
                clock = segment_clock_from_row(
                    item,
                    sync_offset_ms=offset if item.id == seg_id else None,
                    timeline_shift_enabled=effective_use_shifts if item.id == seg_id else None,
                )
                if clock is None:
                    continue
                clocks.append(clock)
                usable.append(item)
            assignment = assign_comments(rows, clocks)
            display_ms = round(self.settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
            stored = {"segment_id": seg_id, "sibling_failures": []}
            changes = {}
            enqueue_standard = []
            if export:
                targets = [seg]
            else:
                if not _owned_subtitle(seg.path, seg.volume_id, seg.file_id):
                    raise RuntimeError("動画の所有を確認できません")
                before = assign_comments(rows, [segment_clock_from_row(item) for item in usable])
                changed_sync = offset != seg.sync_offset_ms or effective_use_shifts != saved_use_shifts
                changes[seg_id] = {
                    "sync_offset_ms": offset, "timeline_shift_enabled": effective_use_shifts,
                    "ass_needs_regen": bool(seg.ass_needs_regen) or (
                        bool(seg.ass_path and seg.ass_kind == "extended") and changed_sync
                    ),
                }
                targets = []
                for item in usable:
                    if before.cues[item.id] == assignment.cues[item.id]:
                        continue
                    values = changes.setdefault(item.id, {})
                    values["ass_needs_regen"] = True
                    if not (item.ass_path and item.ass_kind == "extended"):
                        values.update(ass_state="pending", ass_attempt_kind="standard")
                        enqueue_standard.append(item.id)
                    if item.srt_path:
                        targets.append(item)
                stored.update(saved=True, sync_offset_ms=offset)

            # 区間をまたぐ移動も、補正値と各ファイルの所有世代を同じトランザクションで確定する。
            if enqueue_standard:
                self._check_submission_open()
            with self._srt_publication(session_id if targets else None) as (pins, outputs):
                for item in targets:
                    content = render_assigned(assignment.cues[item.id], item.duration_ms, display_ms)
                    values, error = self._stage_srt(
                        item, "srt", content, pins=pins, outputs=outputs, replace_only=not export, comment_state=sess.comment_state,
                    )
                    changes.setdefault(item.id, {}).update(values)
                    if item.id == seg_id:
                        stored["srt_state"] = values["srt_state"]
                        if error:
                            stored["error"] = error
                    elif values["srt_state"] in ("failed", "held"):
                        stored["sibling_failures"].append(item.id)
                transaction = self._submission_transaction if enqueue_standard else self.engine.begin
                with transaction() as connection:
                    for item_id, values in changes.items():
                        connection.execute(segments.update().where(segments.c.id == item_id).values(**values))
            for affected_id in enqueue_standard:
                self._enqueue("ass", affected_id)
            stored.update(
                excluded=assignment.excluded, gap_excluded=assignment.gap_excluded.get(seg_id, 0),
                received_fallback=assignment.received_fallback.get(seg_id, 0),
                timeline_shift_enabled=effective_use_shifts,
            )
            self.events.notify("speech", "history", "comments")
            return stored

    @contextmanager
    def _srt_publication(self, session_id: str | None):
        """複数区間の出力でも、すべての元動画をDB確定・中断回収まで保持する。"""
        with ExitStack() as pins:
            try:
                # 全区間の新版をDB確定まで固定する。ロールバック時に戻せるよう照合前に解放する。
                with ExitStack() as outputs:
                    yield pins, outputs
            finally:
                if session_id is not None:
                    reconcile_subtitle_replacements(self.engine, session_id)

    def _stage_srt(
        self, seg, kind: str, content: bytes, *, pins: ExitStack, outputs: ExitStack, replace_only: bool,
        comment_state: str | None = None,
    ) -> tuple[dict, str | None]:
        """置換台帳を残して公開し、呼出元が入力と一緒に確定するDB列を返す。"""
        speech = kind == "speech"
        state_key = "speech_export_state" if speech else "srt_state"
        values = {state_key: "none"}
        error = None
        video = Path(seg.path)
        try:
            if not seg.volume_id or not seg.file_id or file_identity(video) != (int(seg.volume_id), int(seg.file_id)):
                raise ValueError("動画の所有を確認できません")
            if content:
                target = video.with_name(video.stem + ("_speech.srt" if speech else "_comment.srt"))
                volume, file_id = getattr(seg, kind + "_volume_id"), getattr(seg, kind + "_file_id")
                identity = (int(volume), int(file_id)) if volume and file_id else None
                vol, fid = _publish_or_replace(
                    target, content, existing_path=getattr(seg, kind + "_path"), existing_id=identity,
                    operation=(self.engine, seg, kind, pins), replace_only=replace_only,
                )
                outputs.enter_context(pin_media_input(target, (vol, fid), expected_content=subtitle_content_id(content)))
                values.update({
                    state_key: "valid", kind + "_path": str(target),
                    kind + "_volume_id": str(vol), kind + "_file_id": str(fid),
                })
                if speech:
                    values["speech_last_good_path"] = str(target)
            elif not speech and comment_state != "complete":
                values[state_key] = "held"
                error = "コメント収集が未完了のため更新できません"
        except (OSError, ValueError) as exc:
            logger.warning("%sSRTの出力に失敗 segment=%s", "音声" if speech else "コメント", seg.id, exc_info=True)
            values[state_key] = "failed"
            error = file_failure_reason(exc, video=video)
        now = datetime.now(UTC).isoformat()
        if values[state_key] == "valid":
            values["speech_srt_saved_at" if speech else "srt_saved_at"] = now
        if not speech:
            values.update(srt_error=error, srt_updated_at=now)
        return values, error

    def delete_srt(self, seg_id: str, kind: str, generation: str) -> dict:
        """指定区間の出力だけを解除する。コメント・確定発話・ASSには触れない。"""
        with self.engine.connect() as connection:
            session_id = connection.scalar(sa.select(segments.c.session_id).where(segments.c.id == seg_id))
        if not session_id:
            raise LookupError("対象の録画区間が見つかりません")
        with self._session_lock(session_id):
            if self._archive_deletion_recorded(session_id):
                raise RuntimeError("アーカイブの削除処理が開始されています")
            if self.migration_running and self.migration_running():
                raise RuntimeError("保存先の移行中は削除できません")
            if not reconcile_subtitle_replacements(self.engine, session_id):
                raise RuntimeError(subtitle_hold_message(self.engine, session_id, "字幕の状態を照合できません"))
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(
                    segments.c.id == seg_id, segments.c.session_id == session_id,
                )).first()
                ended = connection.scalar(sa.select(sessions.c.ended_at).where(sessions.c.id == session_id))
            if seg is None or seg.state != "valid" or not seg.path or not ended:
                raise RuntimeError("確定済みの録画を確認できません")
            if not seg.volume_id or not seg.file_id:
                raise RuntimeError("元の動画の所有を確認できません")
            try:
                removed = delete_owned_srt(self.engine, seg, kind, generation)
            except (OSError, ValueError) as exc:
                logger.warning("SRTの削除に失敗 segment=%s kind=%s", seg_id, kind, exc_info=True)
                raise RuntimeError(file_failure_reason(exc, action="削除でき", video=Path(seg.path))) from None
        self.events.notify("speech", "history", "dashboard", "system")
        return {"segment_id": seg_id, "export_state": "unexported", "removed": removed}

    def export_speech_srt(self, seg_id: str) -> dict:
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
        if seg is None or seg.state != "valid":
            raise ValueError("保存済みの録画区間が見つかりません")
        with self._session_lock(seg.session_id):
            if self._archive_deletion_recorded(seg.session_id):
                raise RuntimeError("アーカイブの削除処理が開始されているため字幕を出力できません")
            if not reconcile_subtitle_replacements(self.engine, seg.session_id):
                raise RuntimeError(subtitle_hold_message(
                    self.engine, seg.session_id, "字幕の置換状態を照合できません",
                ))
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
                ended_at = connection.scalar(sa.select(sessions.c.ended_at).where(sessions.c.id == seg.session_id)) if seg else None
            if seg is None or seg.state != "valid" or not seg.path or not ended_at:
                raise RuntimeError("確定済みの録画を利用できません")
            transcript = read_transcript(seg)
            if transcript is None:
                raise RuntimeError("音声SRTを出力するには文字起こしが必要です")
            with self._srt_publication(seg.session_id) as (pins, outputs):
                values, error = self._stage_srt(
                    seg, "speech", render_speech_srt(transcript, seg.duration_ms or 0), pins=pins, outputs=outputs, replace_only=False,
                )
                with self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(**values))
            self.events.notify("speech", "history")
            return {"segment_id": seg_id, "export_state": values["speech_export_state"], "error": error}

    # ------------------------------------------------------------ 文字起こし
    def _cuda_wait_reason(self) -> str | None:
        """cuda の新規開始を保留する理由。開始してよいときは None。"""
        if self.settings["subtitles"]["speech"]["speech_device"] != "cuda":
            self._gpu_idle_since = None
            return None
        try:
            sample = self._gpu_occupancy()
        except Exception:
            logger.exception("cuda occupancy query failed")
            self._gpu_idle_since = None
            return WAIT_UNKNOWN
        reason = occupancy_reason(sample)
        now = time.monotonic()
        if reason:
            self._gpu_idle_since = None
            self._gpu_observed_at = now
            return reason
        stale = self._gpu_observed_at is None or now - self._gpu_observed_at > OBSERVATION_STALE_SECONDS
        if self._gpu_idle_since is None or stale:
            self._gpu_idle_since = now
            self._gpu_observed_at = now
            return WAIT_SETTLE
        self._gpu_observed_at = now
        if now - self._gpu_idle_since < IDLE_SUSTAIN_SECONDS:
            return WAIT_SETTLE
        return None

    def _note_gpu_wait(self, seg_id: str, reason: str) -> None:
        now_iso = datetime.now(UTC).isoformat()
        with self.engine.begin() as connection:
            updated = connection.execute(segments.update().where(
                segments.c.id == seg_id,
                sa.or_(segments.c.speech_state.is_(None),
                       sa.and_(segments.c.speech_state == "pending", segments.c.speech_error.is_distinct_from(reason))),
            ).values(
                speech_state="pending", speech_error=stored_reason(reason), speech_updated_at=now_iso,
            )).rowcount
        if updated:
            logger.info("speech waiting for idle gpu seg_id=%s reason=%s", seg_id, reason)

    def _block_unstarted_speech(self, seg_id: str, reason: str) -> bool:
        now_iso = datetime.now(UTC).isoformat()
        with self.engine.begin() as connection:
            return bool(connection.execute(segments.update().where(
                segments.c.id == seg_id,
                sa.or_(segments.c.speech_state.is_(None), segments.c.speech_state == "pending"),
            ).values(
                speech_state="blocked", speech_error=stored_reason(reason), speech_updated_at=now_iso,
            )).rowcount)

    def _start_speech_or_wait(self, seg_id: str) -> None:
        if self._stop.is_set():
            return
        with self.engine.connect() as connection:
            current = connection.execute(sa.select(segments.c.speech_state).where(segments.c.id == seg_id)).first()
        # 取消などで待機でなくなった区間の、キューに残った項目は実行しない
        if current is None or current.speech_state not in (None, "pending"):
            return
        speech_cfg = self.settings["subtitles"]["speech"]
        model_name = speech_cfg["speech_model"]
        device = speech_cfg["speech_device"]
        if self.models is not None and not self.models.is_ready(model_name):
            auto_started = hasattr(self.models, "trigger_on_demand") and self.models.trigger_on_demand([model_name])
            model_state = (
                next((m["state"] for m in self.models.list_models() if m["name"] == model_name), None)
                if hasattr(self.models, "list_models")
                else None
            )
            if auto_started or model_state in ("downloading", "waiting"):
                reason = f"モデル {model_name} を準備中です（完了後に自動で文字起こしを再開します）"
            else:
                reason = f"モデル {model_name} が未取得です（設定＞モデルから取得してください）"
            if self._block_unstarted_speech(seg_id, reason):
                self.run_ass_for_segment(seg_id)
            return
        if device == "cuda" and self._cuda_block is not None and self._cuda_block() == "absent":
            if self._block_unstarted_speech(seg_id, "CUDAデバイスまたはドライバが無いため音声字幕を開始できません"):
                self.run_ass_for_segment(seg_id)
            return
        wait = self._cuda_wait_reason()
        if wait:
            self._note_gpu_wait(seg_id, wait)
            return
        res = self.run_speech_for_segment(seg_id)
        if self.models is not None and hasattr(self.models, "notify_activity_changed"):
            self.models.notify_activity_changed()
        # 中止した試行では統合ASSを作り直さない
        if not self._stop.is_set() and res.get("speech_state") not in ("interrupted", "cancelled"):
            standard = self.run_ass_for_segment(seg_id)
            if (res.get("speech_state") == "completed" and standard.get("ass_state") in ("completed", "partial")
                    and not standard.get("preserved_extended") and self.voices is not None):
                try:
                    self._queue_auto_extended_ass(seg_id, res.get("generation"))
                except SubtitleStopping:
                    return  # 公開済みの標準版を維持する。

    def _queue_auto_extended_ass(self, seg_id, generation) -> str | None:
        """文字起こし直後の標準版を残し、照合可能な区間だけを既存の拡張ASSキューへ送る。
        送れなかったときはその理由（利用者に示せる文）を返し、待機にしたときは None を返す。"""
        if not generation or self._stop.is_set() or (self.migration_running and self.migration_running()):
            return "字幕の処理を停止中か、保存先の移行中のため、拡張ASSは自動では作っていません"
        voice = self.voices.segment_state(seg_id)
        if voice["status"]["state"] != "ready" or generation != voice["generation"]:
            return "配信者の声のプロファイルで照合できる状態ではないため、拡張ASSは自動では作っていません"
        with self.engine.connect() as connection:
            session_id = connection.scalar(sa.select(segments.c.session_id).where(segments.c.id == seg_id))
        if not session_id:
            return "録画区間が見つかりません"
        with self._session_lock(session_id):
            if self._archive_deletion_recorded(session_id):
                return "アーカイブの削除処理が始まっているため、拡張ASSは作っていません"
            with self._submission_transaction() as connection:
                held = connection.execute(
                    sa.select(sessions.c.origin, sessions.c.comment_state).where(sessions.c.id == session_id)
                ).first()
                if held is not None and held.origin == "external" and held.comment_state == "unsynced":
                    # 同期未確定のコメントがある外部動画は、確定するまで拡張ASSの自動生成を保留する（コメントが入らない版を公開しない）。確定時に再開する
                    return "コメントの同期が未確定のため、拡張ASSの自動生成を保留しています"
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
                if (not seg or seg.state != "valid" or seg.speech_state != "completed" or not seg.speech_cue_count
                        or speech_generation(seg) != generation or seg.ass_attempt_kind != "standard"
                        or seg.ass_kind != "standard" or not seg.ass_path or seg.ass_state not in ("completed", "partial")):
                    return "標準ASSが完成していない、または発話が無いため、拡張ASSは自動では作っていません"
                snapshot = self._extended_ass_snapshot(seg, generation, [], [])
                now = datetime.now(UTC).isoformat()
                snapshot.update(selection_mode="auto", requested_at=now, profile_id=voice["profile_id"],
                                profile_version=voice["profile_version"])
                connection.execute(segments.update().where(segments.c.id == seg_id).values(
                    ass_state="pending", ass_attempt_kind="extended", ass_attempt_id=uuid4().hex,
                    ass_attempt_snapshot_json=json.dumps(snapshot), ass_updated_at=now,
                    ass_allow_partial_overwrite=False, ass_duration_ms=None, ass_error=None,
                ))
            self._enqueue("extended_ass", seg_id)
        return None

    def resume_auto_extended_ass(self, seg_id: str) -> str | None:
        """保留していた自動の拡張ASSを再開する（外部動画のコメント同期の確定後）。待機にしたら None、できなければ理由を返す。"""
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
        if seg is None:
            return "録画区間が見つかりません"
        if self.voices is None:
            return "声のプロファイルを使えないため、拡張ASSは自動では作っていません"
        return self._queue_auto_extended_ass(seg_id, speech_generation(seg))
    def _note_legacy_hold(self, session_id: str, seg_id: str, kind: str) -> None:
        """旧ASSの片付け待ちで生成を始められないとき、理由を区間に残す（状態は変えない）。"""
        message = subtitle_hold_message(self.engine, session_id, "")
        if not message:
            return
        query = segments.update().where(segments.c.id == seg_id)
        # ほかの失敗・取消の理由は上書きしない
        if kind == "speech":
            query = query.where(sa.or_(segments.c.speech_state.is_(None), segments.c.speech_state == "pending"))
        else:
            query = query.where(
                sa.or_(segments.c.ass_error.is_(None), segments.c.ass_error.startswith(LEGACY_HOLD_NOTE)),
                sa.or_(segments.c.ass_state.is_(None), segments.c.ass_state.not_in(("failed", "blocked"))),
            )
        with self.engine.begin() as connection:
            connection.execute(query.values(**{kind + "_error": message}))

    def run_speech_for_segment(self, seg_id: str) -> dict:
        try:
            return self._speech_attempt(seg_id)
        except SubtitleStopping:
            return {"segment_id": seg_id, "speech_state": "interrupted"}
        finally:
            with self._lock:
                self._cancel.pop(("speech", seg_id), None)

    def _speech_attempt(self, seg_id: str) -> dict:
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            if seg is None or seg.state != "valid" or not seg.path:
                return {"segment_id": seg_id, "speech_state": "failed"}
            sess = connection.execute(sa.select(sessions).where(sessions.c.id == seg.session_id)).first()
            if sess is None or sess.ended_at is None:
                return {"segment_id": seg_id, "speech_state": "pending"}
        with self._session_lock(seg.session_id):
            if self._archive_deletion_recorded(seg.session_id):
                return {"segment_id": seg_id, "speech_state": "interrupted"}
            if not reconcile_subtitle_replacements(self.engine, seg.session_id):
                self._note_legacy_hold(seg.session_id, seg_id, "speech")
                return {"segment_id": seg_id, "speech_state": "held"}
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            if seg is None or seg.speech_state == "running":
                return {"segment_id": seg_id, "speech_state": "running"}
            if seg.ass_attempt_kind == "extended" and seg.ass_state in ("pending", "running"):
                return {"segment_id": seg_id, "speech_state": seg.speech_state or "pending"}
            if seg.speech_state == "failed" and seg.speech_error in (USER_CANCELLED_REASON, USER_ABORTED_REASON):
                return {"segment_id": seg_id, "speech_state": "cancelled"}
            speech_cfg = self.settings["subtitles"]["speech"]
            model_name = speech_cfg["speech_model"]
            language = speech_cfg["speech_language"]
            device = speech_cfg["speech_device"]
            started_m = time.monotonic()
            now_iso = datetime.now(UTC).isoformat()
            has_existing_committed = seg.transcript_json is not None or bool(seg.speech_path)
            start_values: dict[str, object] = {
                "speech_state": "running", "speech_error": None, "speech_updated_at": now_iso,
            }
            if not has_existing_committed:
                start_values.update(speech_model=model_name, speech_language=language, speech_device=device)
            with self._submission_transaction() as connection:
                connection.execute(segments.update().where(segments.c.id == seg_id).values(**start_values))
            cancel = self._register_cancel("speech", seg_id)
            self.events.notify("speech", "dashboard")
        video_path = Path(seg.path)
        try:
            if file_identity(video_path) != (int(seg.volume_id), int(seg.file_id)):
                raise ValueError("動画の所有を確認できません")
            tools = MediaTools.resolve(self.settings["paths"]["ffmpeg_bin"], stop=_Halt(self._stop, cancel))
            _, _, has_audio = tools.probe_geometry(video_path, 15.0)
            if not has_audio:
                status, cues, reason = "no_audio", [], "音声トラックがありません（対象外）"
            elif self.transcribe_fn is not None:
                status, cues, reason = self.transcribe_fn(video_path, model_name, language, device, self.settings)
            else:
                status, cues, reason = self._run_worker_subprocess(
                    tools, video_path, model_name, language, device, seg_id, cancel=cancel,
                )
        except MediaInterrupted as exc:
            status, cues, reason = "interrupted", [], str(exc)
        except Exception as exc:
            logger.warning("音声認識に失敗 segment=%s", seg_id, exc_info=True)
            status, cues, reason = "failed", [], _processing_failure_reason(exc, "音声認識", video=video_path)

        with self._session_lock(seg.session_id):
            with self.engine.connect() as connection:
                current = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            if (self._archive_deletion_recorded(seg.session_id) or current is None or current.speech_state != "running"
                    or (seg.path, seg.volume_id, seg.file_id) != (current.path, current.volume_id, current.file_id)):
                return {"segment_id": seg_id, "speech_state": "interrupted"}
            if cancel.is_set():
                # 公開直前の再確認。中止した試行は公開せず、最後の正常版を保持する
                with self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        speech_state="failed", speech_error=USER_ABORTED_REASON,
                        speech_duration_ms=round((time.monotonic() - started_m) * 1000),
                        speech_updated_at=datetime.now(UTC).isoformat(),
                    ))
                return {"segment_id": seg_id, "speech_state": "cancelled"}
            try:
                if file_identity(video_path) != (int(seg.volume_id), int(seg.file_id)):
                    raise ValueError("動画の所有を確認できません")
            except (OSError, TypeError, ValueError) as exc:
                logger.warning("音声認識の公開前確認に失敗 segment=%s", seg_id, exc_info=True)
                status, reason = "failed", _processing_failure_reason(exc, "音声認識", video=video_path)
            # 推論中に手動出力されたSRTも、ロック再取得後の所有世代で更新する。
            seg = current
            if status == "no_audio":
                return self._finish_speech_empty(
                    seg, reason, started_m, model_name=model_name, language=language, device=device,
                )
            elapsed_ms = round((time.monotonic() - started_m) * 1000)
            now_iso = datetime.now(UTC).isoformat()
            if status == "interrupted":
                # 停止要求による中断は最後の正常版を保持し、次回起動時に再開可能な pending へ戻す
                with self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        speech_state="pending", speech_error=stored_reason(reason), speech_duration_ms=elapsed_ms,
                        speech_updated_at=now_iso,
                    ))
                return {"segment_id": seg_id, "speech_state": "interrupted", "error": reason}
            if status in {"blocked", "failed"}:
                # 失敗・blocked時は最後の正常版を保持する（要求§7.9・§7.10）
                with self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        speech_state=status, speech_error=stored_reason(reason), speech_duration_ms=elapsed_ms,
                        speech_updated_at=now_iso,
                    ))
                return {"segment_id": seg_id, "speech_state": status, "error": reason}

            has_existing = seg.transcript_json is not None or bool(seg.speech_path)
            plan, hold_reason = speech_publish_plan(
                cues, int(seg.duration_ms or 0),
                word_timestamps_skipped=(reason == "word_timestamps_skipped"),
                has_existing=has_existing,
                raw_cues_dropped=(reason == "raw_cues_dropped"),
                empty_audio=(reason == "empty_audio"),
            )
            if plan == "keep":
                with self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        speech_state="failed", speech_error=stored_reason(hold_reason), speech_duration_ms=elapsed_ms,
                        speech_updated_at=now_iso,
                    ))
                return {"segment_id": seg_id, "speech_state": "failed", "error": hold_reason}
            if plan == "empty":
                return self._finish_speech_empty(
                    seg, None, started_m, model_name=model_name, language=language, device=device,
                )
            published = list(_published_speech_cues(cues, int(seg.duration_ms or 0)))
            transcript = []
            for index, cue in enumerate(published, 1):
                entry = {"index": index, "start_ms": cue["start_ms"], "end_ms": cue["end_ms"], "text": cue["text"]}
                if cue.get("avg_logprob") is not None:
                    entry["avg_logprob"] = cue["avg_logprob"]
                entry.update((key, cue[key]) for key in _CUE_DETAIL_KEYS if key in cue)
                transcript.append(entry)
            # 診断は元時刻（raw_start_ms 等、保存しない）も出すため、保存前のcueを渡す。
            for summary in abnormal_cue_summaries(published):
                logger.info("音声cue診断 segment=%s %s", seg_id, summary)
            return self._commit_transcript(
                seg, transcript, elapsed_ms, now_iso, model_name=model_name, language=language, device=device,
            )

    def _commit_transcript(
        self, seg, cues, elapsed_ms: int, now_iso: str, reason: str | None = None, *,
        model_name: str | None = None, language: str | None = None, device: str | None = None,
    ) -> dict:
        # 削除の中断回収で未出力に戻った場合は、以前の出力先を更新対象に含めない。
        ready = True
        if seg.speech_path:
            ready = reconcile_subtitle_replacements(self.engine, seg.session_id)
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg.id)).one()
        state = "completed" if cues else "empty"
        has_extended = bool(seg.ass_path and seg.ass_kind == "extended")
        values: dict[str, object] = {
            "speech_state": state, "transcript_json": json.dumps(cues, ensure_ascii=False, separators=(",", ":")),
            "transcript_generation": new_transcript_generation(), "speech_cue_count": len(cues),
            "speech_duration_ms": elapsed_ms, "speech_error": reason, "speech_updated_at": now_iso,
            "speech_last_good_at": now_iso, "ass_needs_regen": True,
        }
        if not has_extended:
            values["ass_state"] = "pending"
            values["ass_attempt_kind"] = "standard"
        if model_name is not None:
            values["speech_model"] = model_name
        if language is not None:
            values["speech_language"] = language
        if device is not None:
            values["speech_device"] = device
        result = {"segment_id": seg.id, "speech_state": state, "cues": len(cues), "generation": values["transcript_generation"]}
        with self._srt_publication(seg.session_id if seg.speech_path else None) as (pins, outputs):
            if seg.speech_path:
                if ready:
                    output, _ = self._stage_srt(
                        seg, "speech", render_speech_srt(cues, seg.duration_ms or 0), pins=pins, outputs=outputs, replace_only=True,
                    )
                    values.update(output)
                else:
                    values["speech_export_state"] = "failed"
                result["export_state"] = values["speech_export_state"]
            with self.engine.begin() as connection:
                connection.execute(segments.update().where(segments.c.id == seg.id).values(**values))
        return result

    def _finish_speech_empty(
        self, seg, reason: str | None, started_m: float, *,
        model_name: str | None = None, language: str | None = None, device: str | None = None,
    ) -> dict:
        return self._commit_transcript(
            seg, [], round((time.monotonic() - started_m) * 1000), datetime.now(UTC).isoformat(), reason,
            model_name=model_name, language=language, device=device,
        )

    def _run_worker_subprocess(
        self, tools: MediaTools, video_path: Path, model_name: str, language: str, device: str, segment_id: str,
        *, cancel: threading.Event | None = None,
    ):
        halt = _Halt(self._stop, cancel or threading.Event())
        if not self.models.is_ready(model_name):
            return "blocked", [], f"モデル {model_name} が未取得です（設定＞モデルから取得してください）"
        adv = self.settings["subtitles"]["speech"]["advanced"]
        compute_type = adv["cuda_compute_type"] if device == "cuda" else adv["cpu_compute_type"]
        timeout = float(adv["worker_timeout_seconds"])
        params = {
            "beam_size": adv["beam_size"],
            "temperature": self.settings["subtitles"]["speech"]["temperature"],
            "condition_on_previous_text": self.settings["subtitles"]["speech"]["condition_on_previous_text"],
            "vad_filter": self.settings["subtitles"]["speech"]["vad_filter"],
            "vad_parameters": self.settings["subtitles"]["speech"]["vad"],
        }
        # cue の時刻の付け直し（別実行環境とモデルを明示的に準備した場合だけ。CPU 選択時は行わない）
        align_skip = _alignment_skip_reason(self.models, device, language)
        if align_skip is None:
            params["align_chunks"] = True
        else:
            logger.info("字幕の時刻合わせを行いません segment=%s 理由=%s", segment_id, align_skip)
        # 停止で止めた子（FFmpeg・推論子）がWindows上でまだファイルを掴んでいると削除に失敗する。
        # 残った .speech-* は次回起動の _cleanup_orphan_temp_dirs が消すので、停止結果を例外で潰さない。
        with tempfile.TemporaryDirectory(dir=self.work_dir, prefix=".speech-", ignore_cleanup_errors=True) as tmpdir:
            wav = Path(tmpdir) / "audio.wav"
            out_file = Path(tmpdir) / "stdout.json"
            err_file = Path(tmpdir) / "stderr.txt"
            extract_started = time.monotonic()
            try:
                tools.extract_wav(
                    video_path, wav, min(timeout, 300.0), self.settings["recording"]["ffmpeg"]["log_level"],
                    stop=halt,
                )
            except MediaInterrupted:
                return "interrupted", [], "停止要求により音声抽出を中断しました"
            if halt.is_set():
                return "interrupted", [], "停止要求により音声認識を中断しました"
            child_started = time.monotonic()
            deadline = child_started + timeout
            with out_file.open("wb") as stdout_fp, err_file.open("wb") as stderr_fp, Job.worker(
                [sys.executable, "-I", "-X", "utf8", "-m", "live_recorder_windows.speech_worker",
                 str(wav), str(self.models.model_path(model_name)), language, device, compute_type, json.dumps(params)],
                stdout=stdout_fp, stderr=stderr_fp, env=child_environment(),
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS,
            ) as proc:
                while proc.poll() is None:
                    if halt.is_set():
                        return "interrupted", [], "停止要求により音声認識を中断しました"
                    if time.monotonic() >= deadline:
                        return "failed", [], f"音声認識が期限（{int(timeout)}秒）を超過しました"
                    halt.wait(0.1)
            child_ms = round((time.monotonic() - child_started) * 1000)
            extract_ms = round((child_started - extract_started) * 1000)
            out = out_file.read_bytes() if out_file.is_file() else b""
            err = err_file.read_bytes() if err_file.is_file() else b""
            if proc.returncode != 0:
                text = err.decode("utf-8", errors="replace").strip()
                logger.warning(
                    "音声認識の子プロセスが失敗 segment=%s code=%s stderr=%s",
                    segment_id, proc.returncode, stored_reason(text, 2000),
                )
                status = "blocked" if proc.returncode == 3 else "failed"
                return status, [], speech_worker_reason(text, proc.returncode)
            payload = json.loads(out.decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("cues"), list):
                return "failed", [], "音声認識の応答にcueがありません"
            cues = payload["cues"]
            raw_count = payload.get("raw_cue_count", 0)
            raw_count = raw_count if isinstance(raw_count, int) else 0
            text_count = payload.get("text_count", raw_count)
            text_count = text_count if isinstance(text_count, int) else 0
            filtered_count = payload.get("filtered_count", 0)
            filtered_count = filtered_count if isinstance(filtered_count, int) and filtered_count >= 0 else 0
            filter_counts = payload.get("filter_counts")
            filter_counts = filter_counts if isinstance(filter_counts, dict) else {}
            word_state = payload.get("word_timestamps")
            if payload.get("audio") == "empty":
                reason = "empty_audio"
            elif (text_count > raw_count or max(0, raw_count - filtered_count) > 0) and not cues:
                reason = "raw_cues_dropped"
            elif word_state in {"skipped", "unavailable"}:
                reason = "word_timestamps_skipped"
            else:
                reason = ""
            if reason == "word_timestamps_skipped":
                logger.warning("語時刻を取得できなかったため、文字起こしの前回の結果があれば保持します")
            # 区間ごとに認識したか・区間の数・区間の外へ出て捨てた本文の数（長尺の処理時間との切り分け用）。
            logger.info(
                "音声認識 segment=%s cue=%s raw=%s text=%s filtered=%s words=%s vad=%s %s filter=%s"
                " recognition=%s clips=%s clip_dropped=%s retry=%s",
                segment_id, len(cues), raw_count, text_count, filtered_count, word_state,
                params["vad_parameters"], quality_counts(cues), filter_counts,
                payload.get("recognition", "—"), payload.get("clip_count"), payload.get("clip_dropped", 0),
                payload.get("retry") or {},
            )
            log_speech_timings(segment_id, payload, extract_ms=extract_ms, child_ms=child_ms)
            if align_skip is None and cues and not halt.is_set():
                # 認識の子プロセスは終了済み。GPU は順に使う（音声認識と同時には使わない）。
                try:
                    cues = self._align_cue_times(
                        wav, cues, payload.get("align_chunks"), segment_id, halt, timeout, language=language,
                    )
                except MediaInterrupted as exc:
                    return "interrupted", [], str(exc)
                if reason == "word_timestamps_skipped" and any(
                    c.get("timing_aligner") == speech_realign.ALIGNER_LABEL for c in cues
                ):
                    reason = ""
            # 時刻が決まった後で、長い語の空きをまたぐ cue を分ける（SRT・ASS・拡張ASSはこの確定発話を読む）。
            if cues:
                cues, tightened = tighten_idle_gaps(cues)
                if tightened:
                    logger.info("語の空きで字幕を分割・短縮 segment=%s cues=%s", segment_id, tightened)
            if self.settings["subtitles"]["speech"].get("auto_overlap_check") and cues and not halt.is_set():
                try:
                    cues = self._measure_cue_overlaps(wav, cues, segment_id, halt, timeout)
                except MediaInterrupted as exc:
                    return "interrupted", [], str(exc)
            if halt.is_set():
                return "interrupted", [], "停止要求により音声認識を中断しました"
            return "completed", cues, reason

    def _measure_cue_overlaps(
        self, wav: Path, cues: list[dict], segment_id: str, halt, timeout: float,
    ) -> list[dict]:
        """文字起こし直後の同じWAVへ pyannote-seg-3 を1回通し、各発話の重なり率を付与する。未取得・失敗時はスキップ。"""
        if halt.is_set():
            raise MediaInterrupted("停止要求により重なり自動検査を中断しました")
        if self.models is None or not self.models.is_ready("pyannote-seg-3"):
            logger.info("重なり自動検査をスキップします segment=%s 理由=pyannote-seg-3未取得", segment_id)
            return cues
        targets = [
            {"index": idx, "start_ms": int(cue["start_ms"]), "end_ms": int(cue["end_ms"])}
            for idx, cue in enumerate(cues)
            if "start_ms" in cue and "end_ms" in cue and int(cue["end_ms"]) > int(cue["start_ms"])
        ]
        if not targets:
            return cues
        py_meta = ALLOWED_MODELS["pyannote-seg-3"]
        request_payload = {
            "op": "overlap_timeline",
            "wav": str(wav),
            "cues": targets,
            "pyannote_model_file": str(self.models.model_file_path("pyannote-seg-3")),
            "pyannote_sha256": py_meta["sha256"]["onnx/model.onnx"],
        }
        started = time.monotonic()
        try:
            payload = self._run_overlap_child(wav, request_payload, segment_id, halt, timeout)
        except MediaInterrupted:
            raise
        except Exception as exc:
            logger.warning("重なり自動検査に失敗したためスキップします segment=%s: %s", segment_id, exc)
            return cues
        ratios = {
            int(item["key"]): round(float(item["overlap_ratio"]), 4)
            for item in payload.get("items") or ()
            if isinstance(item, dict) and "key" in item and "overlap_ratio" in item
        }
        elapsed_ms = round((time.monotonic() - started) * 1000)
        logger.info("重なり自動検査 segment=%s cues=%s elapsed_ms=%s", segment_id, len(ratios), elapsed_ms)
        return [{**cue, "timeline_overlap_ratio": ratios[idx]} if idx in ratios else cue for idx, cue in enumerate(cues)]

    def _run_overlap_child(
        self, wav: Path, request_payload: dict, segment_id: str, halt, timeout: float,
    ) -> dict:
        """隔離子プロセス `profile_worker`（CPU・完全オフライン）で区間全体の重なり率を算出する。"""
        req_file = wav.with_name("overlap-request.json")
        res_file = wav.with_name("overlap-result.json")
        err_file = wav.with_name("overlap-stderr.txt")
        req_file.write_text(json.dumps(request_payload, ensure_ascii=False), encoding="utf-8")
        deadline = time.monotonic() + timeout
        if halt.is_set():
            raise MediaInterrupted("停止要求により重なり自動検査を中断しました")
        with err_file.open("wb") as stderr_fp, Job.worker(
            [sys.executable, "-I", "-X", "utf8", "-m", "live_recorder_windows.profile_worker",
             str(req_file), str(res_file)],
            stdout=subprocess.DEVNULL, stderr=stderr_fp, env=child_environment(),
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS,
        ) as proc:
            while proc.poll() is None:
                if halt.is_set():
                    raise MediaInterrupted("停止要求により重なり自動検査を中断しました")
                if time.monotonic() >= deadline:
                    raise RuntimeError("期限を超過しました")
                halt.wait(0.1)
        if proc.returncode != 0 or not res_file.is_file():
            tail = err_file.read_bytes()[-400:].decode("utf-8", errors="replace").strip() if err_file.is_file() else ""
            raise RuntimeError(stored_reason(tail or f"終了コード {proc.returncode}"))
        payload = json.loads(res_file.read_bytes().decode("utf-8"))
        if not isinstance(payload, dict):
            raise RuntimeError("応答形式が不正です")
        return payload

    # ------------------------------------------------------------ 字幕の時刻合わせ（#subtitle-alignment）
    def _align_cue_times(
        self, wav: Path, cues: list[dict], chunks, segment_id: str, halt, timeout: float, *, language: str = "ja",
    ) -> list[dict]:
        """cue の本文と区切りは変えず、開始・終了だけを強制整列の時刻にする。失敗は今の時刻のまま続ける。"""
        if halt.is_set():
            raise MediaInterrupted("停止要求により字幕の時刻合わせを中断しました")
        try:
            if not isinstance(chunks, list) or not chunks:
                raise ValueError("整列の区間を取得できません")
            rows = speech_realign.chunk_rows(cues, chunks)
            targets = [row for row in rows if speech_realign.letters(row["text"])]
            if not targets:
                raise ValueError("整列する本文がありません")
            result = self._run_align_child(wav, targets, segment_id, halt, timeout, language)
            for row, aligned in zip(targets, result["chunks"]):
                row["words"] = aligned.get("words") or []
            retimed, counts = speech_realign.retime(cues, rows)
            retimed = reflag_after_retime(retimed)
        except MediaInterrupted:
            raise
        except Exception as exc:
            logger.warning("字幕の時刻合わせに失敗したため、現在の時刻のままにします segment=%s: %s", segment_id, exc)
            return cues
        logger.info(
            "字幕の時刻合わせ segment=%s %s failed_chunks=%s audio=%ss load=%ss process=%ss vram=%sMiB",
            segment_id, counts, result.get("failed_chunks"), result.get("audio_seconds"),
            result.get("load_seconds"), result.get("process_seconds"), result.get("peak_vram_mib"),
        )
        return retimed

    def _run_align_child(
        self, wav: Path, targets: list[dict], segment_id: str, halt, timeout: float, language: str = "ja",
    ) -> dict:
        """別実行環境の `align_worker` を起動して語時刻を得る。失敗・期限超過は例外、停止要求は MediaInterrupted にする。"""
        request = wav.with_name("align-request.json")
        request.write_text(json.dumps(
            {
                "language": language,
                "chunks": [{"start": r["start"], "end": r["end"], "text": r["text"]} for r in targets],
            },
            ensure_ascii=False,
        ), encoding="utf-8")
        out_file, err_file = wav.with_name("align-stdout.json"), wav.with_name("align-stderr.txt")
        worker = Path(speech_realign.__file__).with_name("align_worker.py")
        deadline = time.monotonic() + timeout
        align_py = (
            self.models.align_python_path()
            if self.models is not None and hasattr(self.models, "align_python_path")
            else speech_realign.align_python()
        )
        if halt.is_set():
            raise MediaInterrupted("停止要求により字幕の時刻合わせを中断しました")
        with out_file.open("wb") as stdout_fp, err_file.open("wb") as stderr_fp, Job.worker(
            [str(align_py), "-I", "-X", "utf8", str(worker), str(wav),
             str(self.models.model_path(ALIGN_MODEL)), str(request)],
            stdout=stdout_fp, stderr=stderr_fp, env=child_environment(),
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS,
        ) as proc:
            while proc.poll() is None:
                if halt.is_set():
                    raise MediaInterrupted("停止要求により字幕の時刻合わせを中断しました")
                if time.monotonic() >= deadline:
                    raise RuntimeError("期限を超過しました")
                halt.wait(0.1)
        if proc.returncode != 0:
            tail = err_file.read_bytes()[-400:].decode("utf-8", errors="replace").strip() if err_file.is_file() else ""
            raise RuntimeError(stored_reason(tail or f"終了コード {proc.returncode}"))
        payload = json.loads(out_file.read_bytes().decode("utf-8"))
        if not isinstance(payload, dict) or len(payload.get("chunks") or ()) != len(targets):
            raise RuntimeError("整列の応答が不正です")
        return payload

    # ------------------------------------------------------------ 統合ASS生成
    def run_ass_for_segment(self, seg_id: str) -> dict:
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            if seg is None or seg.state != "valid" or not seg.path:
                return {"segment_id": seg_id, "ass_state": "failed"}
            sess = connection.execute(sa.select(sessions).where(sessions.c.id == seg.session_id)).first()
            if sess is None or sess.ended_at is None:
                return {"segment_id": seg_id, "ass_state": "pending"}
        with self._session_lock(seg.session_id), ExitStack() as pins:
            if self._stop.is_set():
                return {"segment_id": seg_id, "ass_state": "pending"}
            if self._archive_deletion_recorded(seg.session_id):
                return {"segment_id": seg_id, "ass_state": "blocked"}
            # 再読込して最新状態を取得
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            if seg.speech_state in (None, "pending", "running"):
                return {"segment_id": seg_id, "ass_state": seg.ass_state or "pending"}
            if seg.ass_kind == "extended" and seg.ass_path:
                # 拡張ASS公開中は標準ASSで自動上書きせず保持する（A1）
                return {"segment_id": seg_id, "ass_state": seg.ass_state or "completed", "preserved_extended": True}
            if seg.ass_attempt_kind == "extended" and seg.ass_state in ("pending", "running"):
                return {"segment_id": seg_id, "ass_state": seg.ass_state}
            if not reconcile_subtitle_replacements(self.engine, seg.session_id):
                self._note_legacy_hold(seg.session_id, seg_id, "ass")
                return {"segment_id": seg_id, "ass_state": "held"}
            now_iso = datetime.now(UTC).isoformat()
            with self.engine.connect() as connection:
                clocks = self._clocks_for(connection, [seg.session_id]).get(seg.session_id, [])
                rows = connection.execute(sa.select(comments).where(
                    comments.c.session_id == seg.session_id,
                ).order_by(comments.c.id)).all()
            has_clock = any(clock.segment_id == seg_id for clock in clocks)
            assignment = assign_comments(rows, clocks)
            display_ms = round(self.settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
            comment_cues = [
                {"start_ms": cue.start_ms, "end_ms": min(seg.duration_ms, cue.start_ms + display_ms), "text": cue.text}
                for cue in assignment.cues.get(seg_id, [])
            ]
            cmt_ok = bool(comment_cues)
            cmt_normal_empty = has_clock and sess.comment_state == "complete" and not comment_cues
            transcript = read_transcript(seg)
            speech_cues = transcript or []
            sp_ok = bool(speech_cues) and seg.speech_state == "completed"
            sp_normal_empty = seg.speech_state == "empty"

            if not comment_cues and not speech_cues:
                if cmt_normal_empty and sp_normal_empty:
                    if seg.ass_path and _volume_hidden(seg.ass_path):
                        with self.engine.begin() as connection:
                            connection.execute(segments.update().where(segments.c.id == seg_id).values(
                                ass_state="failed",
                                ass_error="保存先ボリュームが未接続のため管理情報を保全しました",
                                ass_updated_at=now_iso,
                            ))
                        return {"segment_id": seg_id, "ass_state": "failed"}
                    try:
                        with deleting_owned_ass(seg), self.engine.begin() as connection:
                            connection.execute(segments.update().where(segments.c.id == seg_id).values(
                                ass_state="empty", ass_kind=None, ass_path=None, ass_volume_id=None, ass_file_id=None,
                                ass_last_good_at=None, ass_last_good_path=None,
                                ass_partial=False, ass_omitted_comments=0, ass_error=None,
                                ass_updated_at=now_iso, ass_needs_regen=False, ass_attempt_kind="standard",
                            ))
                    except (OSError, ValueError) as exc:
                        # 要求§7.10・§17: 既存ASS削除不成功時はDB管理情報を消さず保全する
                        logger.warning("既存ASSの削除に失敗 segment=%s", seg_id, exc_info=True)
                        reason = file_failure_reason(exc, action="削除でき")
                        with self.engine.begin() as connection:
                            connection.execute(segments.update().where(segments.c.id == seg_id).values(
                                ass_state="failed",
                                ass_error=f"既存ASSの削除に失敗したため管理情報を保全しました: {reason}"[:200],
                                ass_updated_at=now_iso,
                            ))
                        return {"segment_id": seg_id, "ass_state": "failed"}
                    return {"segment_id": seg_id, "ass_state": "empty"}
                # 入力不明・失敗・blocked時は既存ASSを保持（対象なしを偽らない）
                reason = f"入力不足（コメント:{sess.comment_state or '未処理'} / 音声:{seg.speech_state or '未処理'}）"
                state = "blocked" if seg.speech_state == "blocked" else "failed"
                with self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        ass_state=state, ass_attempt_kind="standard", ass_error=reason, ass_updated_at=now_iso, ass_needs_regen=bool(seg.ass_path),
                    ))
                return {"segment_id": seg_id, "ass_state": state}

            partial = not (cmt_ok or cmt_normal_empty) or not (sp_ok or sp_normal_empty)
            video_path = Path(seg.path)
            try:
                existing_path = seg.ass_path
                existing_id = (int(seg.ass_volume_id), int(seg.ass_file_id)) if seg.ass_volume_id and seg.ass_file_id else None
                if partial and existing_path and not seg.ass_partial:
                    # §7.10: 完全版の有無は元動画と親フォルダーを固定してから判定する。
                    previous = Path(existing_path)
                    pins.enter_context(pin_subtitle_source(seg, previous))
                    try:
                        current = file_identity(previous)
                    except FileNotFoundError:
                        # 生成中に完全版が戻っても置換しない。中断回収用の旧世代は残す。
                        existing_path = None
                    else:
                        if current != existing_id:
                            raise ValueError("既存ASSの所有・世代を確認できません")
                        retained_state = "failed" if seg.speech_state == "failed" else "blocked"
                        with self.engine.begin() as connection:
                            connection.execute(segments.update().where(segments.c.id == seg_id).values(
                                ass_state=retained_state,
                                ass_needs_regen=True,
                                ass_error=f"片側入力が不完全（音声:{seg.speech_state or '未処理'} / コメント:{sess.comment_state or '未処理'}）のため前回の正常ASSを保持しています",
                                ass_updated_at=now_iso,
                            ))
                        return {"segment_id": seg_id, "ass_state": retained_state, "preserved_last_good": True}
                if file_identity(video_path) != (int(seg.volume_id), int(seg.file_id)):
                    raise ValueError("動画の所有を確認できません")
                tools = MediaTools.resolve(self.settings["paths"]["ffmpeg_bin"], stop=self._stop)
                width, height, _ = tools.probe_geometry(video_path, 15.0)
                header, _ = _ass_recording_info(self.engine, sess, seg, ZoneInfo(self.settings["web"]["display_timezone"]))
                ass_bytes, omitted = render_ass(
                    speech_cues=speech_cues, comment_cues=comment_cues, duration_ms=seg.duration_ms or 0,
                    width=width, height=height, ass_settings=self.settings["subtitles"]["ass"],
                    recording_header=header,
                )
                if (comment_cues or speech_cues) and not ass_bytes:
                    with self.engine.begin() as connection:
                        connection.execute(segments.update().where(segments.c.id == seg_id).values(
                            ass_state="failed",
                            ass_error="表示できるcueが残らなかったため前回の正常版を保持しています",
                            ass_updated_at=now_iso, ass_needs_regen=True,
                        ))
                    return {"segment_id": seg_id, "ass_state": "failed", "preserved_last_good": True}
                target = ass_target(video_path)
                vol, fid = _publish_or_replace(
                    target, ass_bytes, existing_path=existing_path, existing_id=existing_id,
                    operation=(self.engine, seg, "ass", pins),
                )
                pins.enter_context(pin_media_input(target, (vol, fid), expected_content=subtitle_content_id(ass_bytes)))
            except MediaInterrupted:
                return {"segment_id": seg_id, "ass_state": "pending"}
            except (OSError, ValueError) as exc:
                logger.warning("統合ASSの生成に失敗 segment=%s", seg_id, exc_info=True)
                reason = file_failure_reason(exc, video=video_path)
                if sess.origin == EXTERNAL_ORIGIN and isinstance(exc, FileExistsError):
                    reason = EXTERNAL_ASS_COLLISION
                # 非上書き公開と完全版の復帰が競合した場合も、所有を照合して一時ファイルを回収する。
                reconcile_subtitle_replacements(self.engine, seg.session_id)
                with self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        ass_state="failed", ass_attempt_kind="standard", ass_error=reason, ass_updated_at=now_iso, ass_needs_regen=True,
                    ))
                return {"segment_id": seg_id, "ass_state": "failed"}

            saved_at = datetime.now(UTC).isoformat()
            partial_reason = None
            if partial:
                missing = []
                if not (sp_ok or sp_normal_empty):
                    missing.append(f"音声({seg.speech_state or '未処理'})")
                if not (cmt_ok or cmt_normal_empty):
                    missing.append(f"コメント({sess.comment_state or '未処理'})")
                if missing:
                    partial_reason = "部分結果：" + "・".join(missing) + "なし"
            with self.engine.begin() as connection:
                connection.execute(segments.update().where(segments.c.id == seg_id).values(
                    ass_state="partial" if partial else "completed",
                    ass_kind="standard", ass_attempt_kind="standard",
                    ass_path=str(target), ass_volume_id=str(vol), ass_file_id=str(fid),
                    ass_partial=partial, ass_omitted_comments=omitted, ass_error=partial_reason,
                    ass_updated_at=saved_at, ass_last_good_path=str(target), ass_last_good_at=saved_at,
                    ass_needs_regen=False,
                ))
            reconcile_subtitle_replacements(self.engine, seg.session_id)
            return {"segment_id": seg_id, "ass_state": "partial" if partial else "completed", "omitted": omitted}

    # ------------------------------------------------------------ 操作・読取
    def _check_submission_open(self) -> None:
        if self._stop.is_set():
            raise SubtitleStopping("停止処理中のため操作を受け付けません")

    @contextmanager
    def _submission_transaction(self):
        # セッション排他・検証後に再確認し、書込待ちや複数区間の更新中の停止は全件戻す。
        # 最後の確認を通った書込は受付済み。以後の停止は通常の中断回収に委ねる。
        self._check_submission_open()
        with self.engine.begin() as connection:
            yield connection
            self._check_submission_open()

    def request_speech_regen(self, seg_id: str) -> dict:
        self._check_submission_open()
        with self.engine.connect() as connection:
            seg = connection.execute(
                sa.select(segments.c.id, segments.c.session_id, segments.c.state, segments.c.speech_state)
                .where(segments.c.id == seg_id)
            ).first()
            sess = (
                connection.execute(sa.select(sessions.c.ended_at).where(sessions.c.id == seg.session_id)).first()
                if seg is not None else None
            )
        if seg is None or seg.state != "valid":
            raise ValueError("保存済みの録画区間が見つかりません")
        if sess is None or sess.ended_at is None:
            raise RuntimeError("録画セッションの収束待ちのため開始できません")
        with self._session_lock(seg.session_id):
            if self._archive_deletion_recorded(seg.session_id):
                raise RuntimeError("アーカイブの削除処理が開始されているため字幕を更新できません")
            with self._submission_transaction() as connection:
                current = connection.execute(
                    sa.select(segments.c.speech_state, segments.c.ass_state, segments.c.ass_attempt_kind)
                    .where(segments.c.id == seg_id, segments.c.state == "valid")
                ).first()
                if current is None:
                    raise ValueError("保存済みの録画区間が見つかりません")
                if current.ass_attempt_kind == "extended" and current.ass_state in ("pending", "running"):
                    raise RuntimeError("この区間は拡張ASSを生成中のため文字起こしを再実行できません")
                if current.speech_state == "running":
                    raise RuntimeError("この区間はすでに処理中です")
                if current.speech_state == "pending":
                    with self._lock:
                        if ("speech", seg_id) in self._queued:
                            raise RuntimeError("この区間はすでに待機中です")
                else:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        speech_state="pending", speech_error=None,
                    ))
            self._enqueue("speech", seg_id)
        self.events.notify("speech", "dashboard")
        return {"segment_id": seg_id, "state": "accepted"}

    def _register_cancel(self, kind: str, seg_id: str) -> threading.Event:
        event = threading.Event()
        with self._lock:
            self._cancel[(kind, seg_id)] = event
        return event

    def _cancel_segment(self, kind: str, seg_id: str) -> bool:
        """待機中は failed へ確定し、処理中は中止要求を立てる。呼び出し側がセッションロックを保持する。"""
        state_key, error_key, updated_key = _CANCEL_COLUMNS[kind]
        state = segments.c[state_key]

        def fail(expected: str, reason: str) -> bool:
            with self.engine.begin() as connection:
                return bool(connection.execute(
                    segments.update().where(segments.c.id == seg_id, state == expected).values(**{
                        state_key: "failed", error_key: reason, updated_key: datetime.now(UTC).isoformat(),
                    })
                ).rowcount)

        if fail("pending", USER_CANCELLED_REASON):
            with self._lock:
                self._queued.discard((kind, seg_id))
                if kind == "extended_ass":
                    self._deferred_extended_ass.pop(seg_id, None)
            return True
        if kind == "speech":
            with self.engine.connect() as connection:
                if connection.scalar(sa.select(state).where(segments.c.id == seg_id)) != "running":
                    return False
        with self._lock:
            event = self._cancel.get((kind, seg_id))
        if event is None:
            # 実行中の試行が無い running は孤立しているため、ここで確定する
            return fail("running", USER_ABORTED_REASON)
        if kind == "extended_ass":
            # 停止期限や再起動でワーカーより先に中断回収しても、受理した中止理由を残す。
            with self.engine.begin() as connection:
                if not connection.execute(segments.update().where(
                    segments.c.id == seg_id, segments.c.ass_attempt_kind == "extended", state == "running",
                ).values(ass_error=_ASS_ABORT_REQUESTED)).rowcount:
                    return False
        event.set()
        return True

    def cancel_speech(self, seg_id: str) -> dict:
        """待機中の文字起こしを取り消し、処理中なら中止する。最後の正常版は変更しない。"""
        with self.engine.connect() as connection:
            seg = connection.execute(
                sa.select(segments.c.session_id, segments.c.state, sessions.c.ended_at)
                .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id))
                .where(segments.c.id == seg_id)
            ).first()
        if seg is None or seg.state != "valid":
            raise ValueError("保存済みの録画区間が見つかりません")
        if seg.ended_at is None:
            raise RuntimeError("録画セッションの収束待ちのため中止できません")
        with self._session_lock(seg.session_id):
            if self._archive_deletion_recorded(seg.session_id):
                raise RuntimeError("アーカイブの削除処理が開始されているため字幕を更新できません")
            cancelling = self._cancel_segment("speech", seg_id)
            with self.engine.connect() as connection:
                state = connection.scalar(sa.select(segments.c.speech_state).where(segments.c.id == seg_id))
        self.events.notify("speech", "history", "dashboard", "system")
        return {"segment_id": seg_id, "cancelling": cancelling, "state": state}

    def cancel_extended_ass(self, seg_id: str) -> dict:
        """同じ録画の待機中・生成中の拡張ASSをまとめて中止する。公開済み版は変更しない。"""
        with self.engine.connect() as connection:
            seg = connection.execute(
                sa.select(segments.c.session_id, segments.c.state).where(segments.c.id == seg_id)
            ).first()
        if seg is None or seg.state != "valid":
            raise LookupError("保存済みの録画区間が見つかりません")
        with self._session_lock(seg.session_id):
            if self._archive_deletion_recorded(seg.session_id):
                raise RuntimeError("アーカイブの削除処理が開始されているため拡張ASSを中止できません")
            with self.engine.connect() as connection:
                active = connection.scalars(sa.select(segments.c.id).where(
                    segments.c.session_id == seg.session_id,
                    segments.c.ass_attempt_kind == "extended",
                    segments.c.ass_state.in_(("pending", "running")),
                )).all()
            cancelled = [target for target in active if self._cancel_segment("extended_ass", target)]
            with self.engine.connect() as connection:
                state = connection.scalar(sa.select(segments.c.ass_state).where(segments.c.id == seg_id))
        self.events.notify("speech", "history", "dashboard", "system")
        return {"segment_id": seg_id, "cancelling": bool(cancelled), "state": state}

    def cancel_pending_extended_ass(self, seg_id: str) -> bool:
        """待機中（未開始）の拡張ASSだけを取り消す。生成中の区間・公開済み版には触れない（一括再生成の取消用）。"""
        with self.engine.connect() as connection:
            seg = connection.execute(
                sa.select(segments.c.session_id, segments.c.ass_state, segments.c.ass_attempt_kind)
                .where(segments.c.id == seg_id, segments.c.state == "valid")
            ).first()
        if seg is None or seg.ass_state != "pending" or seg.ass_attempt_kind != "extended":
            return False
        with self._session_lock(seg.session_id):
            with self.engine.connect() as connection:
                state = connection.execute(
                    sa.select(segments.c.ass_state, segments.c.ass_attempt_kind).where(segments.c.id == seg_id)
                ).first()
            if state is None or state.ass_state != "pending" or state.ass_attempt_kind != "extended":
                return False
            cancelled = self._cancel_segment("extended_ass", seg_id)
        if cancelled:
            self.events.notify("speech", "history", "dashboard", "system")
        return cancelled

    def retry_failed_speech(self) -> dict:
        self._check_submission_open()
        ended_sessions = sa.select(sessions.c.id).where(sessions.c.ended_at.is_not(None))
        failed = (segments.c.state == "valid", segments.c.speech_state == "failed")
        eligible = (*failed, segments.c.session_id.in_(ended_sessions), _no_active_extended_ass())
        with self.engine.connect() as connection:
            targets = connection.execute(
                sa.select(segments.c.id, segments.c.session_id).where(*failed)
            ).all()
        queued = 0
        reasons = set()
        try:
            for seg_id, session_id in targets:
                self._check_submission_open()
                with self._session_lock(session_id):
                    if self._archive_deletion_recorded(session_id):
                        reasons.add("アーカイブ削除中")
                        continue
                    with self._submission_transaction() as connection:
                        accepted = connection.execute(
                            segments.update().where(segments.c.id == seg_id, *eligible)
                            .values(speech_state="pending", speech_error=None)
                        ).rowcount
                        if not accepted:
                            reason = connection.scalar(sa.select(sa.case(
                                (~_no_active_extended_ass(), "拡張ASSの待機中・生成中"),
                                (segments.c.session_id.not_in(ended_sessions), "収集未収束"),
                            )).where(segments.c.id == seg_id))
                            reasons.add(reason or "対象の状態変更")
                    if accepted:
                        # 受付はDB確定で成立する。定期回収が先に投入しても1件と数える。
                        queued += 1
                        self._enqueue("speech", seg_id)
        except SubtitleStopping:
            # 確定済みの区間は次回起動でも回収できる。残りだけを skipped に含める。
            if not queued:
                raise
            reasons.add("停止処理中")
        self.events.notify("speech", "dashboard")
        result = {"queued": queued, "skipped": len(targets) - queued}
        if reasons:
            result["reason"] = "、".join(sorted(reasons))
        return result

    def _check_ass_migration(self) -> None:
        # 移行開始はセッション排他の外。受付時と書込待ち後の確定前に照合する。
        if self.migration_running and self.migration_running():
            raise RuntimeError("保存先の移行が進行中のためASSを生成できません")

    def request_ass_regen(self, seg_id: str) -> dict:
        self._check_submission_open()
        with self.engine.connect() as connection:
            seg = connection.execute(
                sa.select(segments.c.id, segments.c.session_id, segments.c.state, sessions.c.ended_at)
                .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id))
                .where(segments.c.id == seg_id)
            ).first()
        if seg is None or seg.state != "valid":
            raise ValueError("保存済みの録画区間が見つかりません")
        if seg.ended_at is None:
            raise RuntimeError("取得が収束していないため再生成できません")
        with self._session_lock(seg.session_id):
            if self._archive_deletion_recorded(seg.session_id):
                raise RuntimeError("アーカイブの削除処理が開始されているため字幕を更新できません")
            self._check_ass_migration()
            with self._submission_transaction() as connection:
                if self._session_has_active_extended_ass(connection, seg.session_id):
                    raise RuntimeError("同じセッションで拡張ASSを生成中または待機中です")
                current = connection.execute(
                    sa.select(segments.c.speech_state, segments.c.ass_state, segments.c.ass_kind, segments.c.ass_path)
                    .where(segments.c.id == seg_id)
                ).first()
                if current is None:
                    raise ValueError("保存済みの録画区間が見つかりません")
                if current.ass_state in ("pending", "running") or current.speech_state in ("pending", "running"):
                    raise RuntimeError("字幕処理の終了を待っています")
                if current.ass_kind == "extended" and current.ass_path:
                    raise RuntimeError("拡張ASSが公開されているため標準ASSで上書きできません。標準へ戻す場合はタイムラインから拡張ASSを削除してください")
                accepted = connection.execute(segments.update().where(segments.c.id == seg_id, _speech_inactive()).values(
                    ass_state="pending", ass_attempt_kind="standard",
                )).rowcount
                if not accepted:
                    raise RuntimeError("字幕処理の終了を待っています")
                self._check_ass_migration()
            self._enqueue("ass", seg_id)
        self.events.notify("speech")
        return {"segment_id": seg_id, "state": "accepted"}

    def request_extended_ass(
        self, seg_id: str, *, speech_generation_id: str, cue_ids: list[int] | None = None,
        samples: list[dict] | None = None, allow_partial_overwrite: bool = False, all_segments: bool = False,
        auto_select: dict | None = None,
    ) -> dict:
        """拡張ASS生成の受付検証・スナップショット固定・優先キュー投入（拡張ASS HTTP契約 MUST）。

        samples は録画全体で選んだサンプル（segment_id・cue_id・speech_generation）。cue_ids はこの区間だけの短縮形。
        生成する区間ごとに、自区間のサンプルと別区間のサンプル（元区間の録画から切り出す）へ振り分ける。
        all_segments=True は同じ録画の全有効区間を待機にし、順に生成する。生成できない区間は待機にせず理由を返す。
        auto_select は画面で示した登録先・登録版と上書き確認した拡張ASS世代（初回は None）を持つ。
        """
        self._check_submission_open()
        if auto_select is not None and (samples is not None or cue_ids is not None or all_segments or allow_partial_overwrite):
            raise ValueError("自動選択はこの区間だけに実行し、手動サンプルや部分版の上書きは指定できません")
        if samples is None:
            samples = [
                {"segment_id": seg_id, "cue_id": cue_id, "speech_generation": speech_generation_id}
                for cue_id in cue_ids or []
            ]
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            sess = (
                connection.execute(sa.select(sessions.c.ended_at).where(sessions.c.id == seg.session_id)).first()
                if seg is not None else None
            )
        if seg is None or seg.state != "valid" or not seg.path:
            raise LookupError("保存済みの録画区間が見つかりません")
        if sess is None or sess.ended_at is None:
            raise RuntimeError("録画セッションの収束待ちのため開始できません")
        with self._session_lock(seg.session_id):
            if self._archive_deletion_recorded(seg.session_id):
                raise RuntimeError("アーカイブの削除処理が開始されているため拡張ASSを生成できません")
            self._check_ass_migration()
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
                if seg is None or seg.state != "valid" or not seg.path:
                    raise LookupError("保存済みの録画区間が見つかりません")
                if seg.speech_state in ("pending", "running"):
                    raise RuntimeError("音声またはコメント字幕の処理が完了するまでお待ちください")
                if self._session_has_active_extended_ass(connection, seg.session_id):
                    raise RuntimeError("同じセッションで拡張ASSを生成中または待機中です")
            current_gen = speech_generation(seg)
            if not current_gen or speech_generation_id != current_gen:
                raise RuntimeError("音声字幕が更新されました。表示を更新してからサンプルを再選択してください")
            if auto_select is not None:
                if seg.ass_state in ("pending", "running"):
                    raise RuntimeError("ASSの処理が完了するまでお待ちください")
                if not _auto_ass_target_current(seg, auto_select):
                    raise RuntimeError("公開中の拡張ASSが変わりました。画面を更新して上書き対象を確認してください")
                if self.voices is None or not self.voices.auto_binding_current(seg_id, {
                    **{key: value for key, value in auto_select.items() if key != "batch_id"}, "speech_generation": current_gen,
                }):
                    raise RuntimeError("配信者の登録先・版と利用可能な音声を確認し、画面を更新してください")
                selected = []
            else:
                selected = self._extended_ass_samples(seg, samples)
            if not any(item["segment_id"] == seg.id for item in selected):
                # 自区間のサンプルが無くても、対象区間の確定発話と録画の所有は受付時に確かめる
                self._extended_ass_inputs(seg)
            targets: list[tuple] = [(seg, current_gen)]
            skipped: list[dict] = []
            if all_segments:
                with self.engine.connect() as connection:
                    peers = connection.execute(
                        sa.select(segments).where(
                            segments.c.session_id == seg.session_id, segments.c.state == "valid", segments.c.id != seg.id,
                        ).order_by(segments.c.segment_no.asc())
                    ).all()
                for peer in peers:
                    reason = self._extended_ass_peer_problem(peer)
                    if reason:
                        skipped.append({"segment_id": peer.id, "segment_no": int(peer.segment_no or 1), "reason": reason})
                        continue
                    targets.append((peer, speech_generation(peer)))
            attempt_id = ""
            requested_at = datetime.now(UTC).isoformat()
            accepted_targets = []
            # 保留解除はセッション排他の外でも起きる。先頭の更新でサンプル元も同時に照合し、
            # 同じ書込取引の中で全区間生成の各対象を判定する。
            source_ids = {item["segment_id"] for item in selected if item["segment_id"] != seg_id}
            with self._submission_transaction() as connection:
                for target, generation in targets:
                    attempt = uuid4().hex
                    if target.id == seg_id:
                        attempt_id = attempt
                    # 自区間のサンプルは自区間の発話として、別区間のサンプルは元区間の録画からの切り出しとして使う
                    own = _own_samples(selected, target.id)
                    external = [
                        {"key": EXTERNAL_SAMPLE_KEY_BASE + index, **item}
                        for index, item in enumerate(selected, start=1) if item["segment_id"] != target.id
                    ]
                    snapshot = self._extended_ass_snapshot(
                        target, generation, [item["cue_id"] for item in own], own + external,
                    )
                    snapshot["requested_at"] = requested_at
                    if auto_select is not None:
                        snapshot.update(
                            selection_mode="auto", profile_id=auto_select["profile_id"],
                            profile_version=auto_select["profile_version"],
                            overwrite_generation=auto_select["overwrite_generation"],
                        )
                        if auto_select.get("batch_id"):
                            snapshot["batch_id"] = auto_select["batch_id"]  # 一括再生成で起動した印（取消の対象を識別する）
                    if external:
                        snapshot["external_samples"] = external
                    update = segments.update().where(segments.c.id == target.id, _speech_inactive())
                    if target.id == seg_id and source_ids:
                        source = segments.alias()
                        update = update.where(~sa.exists().where(
                            source.c.id.in_(source_ids), source.c.speech_state.in_(("pending", "running")),
                        ))
                    accepted = connection.execute(update.values(
                        ass_state="pending",
                        ass_attempt_kind="extended",
                        ass_attempt_id=attempt,
                        ass_error=None,
                        ass_duration_ms=None,
                        ass_attempt_snapshot_json=json.dumps(snapshot, ensure_ascii=False),
                        ass_allow_partial_overwrite=target.id == seg_id and bool(allow_partial_overwrite),
                        ass_updated_at=datetime.now(UTC).isoformat(),
                    )).rowcount
                    if accepted:
                        accepted_targets.append(target)
                    elif target.id == seg_id:
                        raise RuntimeError("音声またはコメント字幕の処理が完了するまでお待ちください")
                    else:
                        skipped.append({"segment_id": target.id, "segment_no": int(target.segment_no or 1),
                                        "reason": "音声またはコメント字幕を処理中です"})
                self._check_ass_migration()
            for target in accepted_targets:
                self._enqueue("extended_ass", target.id)
        self.events.notify("speech", "history", "dashboard", "system")
        result = {"segment_id": seg_id, "attempt_id": attempt_id, "state": "pending"}
        if all_segments:
            result["queued"] = [{"segment_id": t.id, "segment_no": int(t.segment_no or 1)} for t in accepted_targets]
            result["skipped"] = skipped
        return result

    def _extended_ass_samples(self, seg, samples: list[dict]) -> list[dict]:
        """選んだサンプルを、所属区間の発話・世代・長さ・同じ録画であることに照らして確かめ、区間と発話の順に返す。"""
        wanted: dict[str, list[dict]] = {}
        for item in samples:
            wanted.setdefault(item["segment_id"], []).append(item)
        with self.engine.connect() as connection:
            sources = {
                row.id: row for row in connection.execute(sa.select(segments).where(
                    segments.c.id.in_(list(wanted)), segments.c.session_id == seg.session_id,
                    segments.c.state == "valid",
                )).all()
            }
        if any(segment_id not in sources or not sources[segment_id].path for segment_id in wanted):
            raise ValueError("指定したサンプルは、この録画の保存済み区間の発話ではありません")
        selected: list[dict] = []
        for source in sorted(sources.values(), key=lambda row: int(row.segment_no or 1)):
            number = int(source.segment_no or 1)
            where = "" if source.id == seg.id else f"区間{number} "
            if source.speech_state in ("pending", "running"):
                raise RuntimeError(f"区間{number}の音声またはコメント字幕の処理が完了するまでお待ちください")
            generation = speech_generation(source)
            if not generation or any(item["speech_generation"] != generation for item in wanted[source.id]):
                raise RuntimeError(f"{where}音声字幕が更新されました。表示を更新してからサンプルを再選択してください")
            try:
                cues = self._extended_ass_inputs(source)
            except RuntimeError as exc:
                raise RuntimeError(f"区間{number}：{exc}" if where else str(exc)) from None
            by_index = {int(item["index"]): item for item in cues}
            overlaps = _overlapping_cue_indices(cues)
            duration = int(source.duration_ms or 0)
            for cue_id in sorted(item["cue_id"] for item in wanted[source.id]):
                cue = by_index.get(cue_id)
                if cue is None:
                    raise ValueError(f"指定した発話 {where}cue#{cue_id} が見つかりません")
                start_ms, end_ms = int(cue["start_ms"]), int(cue["end_ms"])
                cue_dur = end_ms - start_ms
                if cue_dur <= 0 or start_ms < 0 or (duration and start_ms >= duration):
                    raise ValueError(f"発話 {where}cue#{cue_id} の時刻範囲が無効です")
                if cue_dur > EXTENDED_ASS_SAMPLE_MAX_MS:
                    raise ValueError(f"発話 {where}cue#{cue_id} は試聴上限（30秒）を超えるためサンプルに指定できません")
                selected.append({
                    "segment_id": source.id, "segment_no": number, "cue_id": cue_id,
                    "start_ms": start_ms, "end_ms": end_ms, "duration_ms": cue_dur,
                    "overlaps_other_cue": cue_id in overlaps, "speech_generation": generation,
                })
        return selected

    def _extended_ass_inputs(self, seg) -> list[dict]:
        """録画の所有を確認し、保存済みの発話を取得する。"""
        cues = read_transcript(seg)
        if not cues:
            raise RuntimeError("音声字幕に有効な発話がないため拡張ASSを生成できません")
        try:
            video = checked_local_path(Path(seg.path))
            if file_identity(video) != (int(seg.volume_id), int(seg.file_id)):
                raise RuntimeError("元の録画を利用できません")
        except (OSError, TypeError, ValueError):
            raise RuntimeError("元の録画を利用できません") from None
        return cues

    def _extended_ass_peer_problem(self, seg) -> str | None:
        """全区間生成で、ほかの区間を待機にできない理由（できるなら None）。"""
        if not seg.path:
            return "録画ファイルがありません"
        if seg.speech_state in ("pending", "running"):
            return "音声またはコメント字幕を処理中です"
        if not speech_generation(seg):
            return "音声字幕がありません"
        try:
            self._extended_ass_inputs(seg)
        except RuntimeError as exc:
            return str(exc)
        return None

    def _extended_ass_snapshot(self, seg, generation: str, cue_ids: list[int], samples: list[dict]) -> dict:
        speech_cfg = self.settings["subtitles"]["speech"]
        return {
            "selection_mode": "manual",
            "speech_generation": generation,
            "speech_from_last_good": seg.speech_state in ("failed", "blocked"),
            "cue_ids": cue_ids,
            "samples": samples,
            "sync_offset_ms": int(seg.sync_offset_ms or 0),
            "timeline_shift_enabled": True if seg.timeline_shift_enabled is None else bool(seg.timeline_shift_enabled),
            "srt_state": seg.srt_state,
            "speech_model": speech_cfg["speech_model"],
            "speech_language": speech_cfg["speech_language"],
            "speech_device": speech_cfg["speech_device"],
        }

    def delete_extended_ass(self, seg_id: str, generation: str) -> dict:
        """公開済み拡張ASSを削除し、標準ASS（フォールバック）を再生成して動画同名の `.ass` へ戻す。"""
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments.c.session_id, segments.c.state).where(segments.c.id == seg_id)).first()
        if seg is None or seg.state != "valid":
            raise LookupError("保存済みの録画区間が見つかりません")
        with self._session_lock(seg.session_id):
            if self._archive_deletion_recorded(seg.session_id):
                raise RuntimeError("アーカイブの削除処理が開始されているため拡張ASSを削除できません")
            if self.migration_running and self.migration_running():
                raise RuntimeError("保存先の移行が進行中のため拡張ASSを削除できません")
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
            if seg is None or seg.state != "valid":
                raise LookupError("保存済みの録画区間が見つかりません")
            if seg.ass_state in ("pending", "running"):
                if seg.ass_attempt_kind == "extended":
                    raise RuntimeError("拡張ASSを待機中または生成中のため削除できません")
                raise RuntimeError("ASSの処理が完了するまでお待ちください")
            if not reconcile_subtitle_replacements(self.engine, seg.session_id):
                raise RuntimeError(subtitle_hold_message(
                    self.engine, seg.session_id, "字幕の置換状態を照合できないため削除できません",
                ))
            with self.engine.connect() as connection:
                seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).one()
            if seg.ass_kind != "extended" or not seg.ass_path:
                raise RuntimeError("削除できる拡張ASSはありません")
            if not generation or generation != extended_ass_generation(seg):
                raise RuntimeError("公開中の拡張ASSが変わりました。画面を更新して削除対象を確認してください")
            target = Path(seg.ass_path)
            if not volume_mounted(target):
                raise RuntimeError("保存先ドライブが接続されていないため削除できません")
            now_iso = datetime.now(UTC).isoformat()
            try:
                with deleting_owned_ass(seg), self.engine.begin() as connection:
                    connection.execute(segments.update().where(segments.c.id == seg_id).values(
                        ass_kind=None,
                        ass_path=None,
                        ass_volume_id=None,
                        ass_file_id=None,
                        ass_partial=False,
                        ass_omitted_comments=0,
                        ass_last_good_path=None,
                        ass_last_good_at=None,
                        ass_published_snapshot_json=None,
                        ass_needs_regen=False,
                        ass_state="pending",
                        ass_attempt_kind="standard",
                        ass_attempt_id=None,
                        ass_error=None,
                        ass_duration_ms=None,
                        ass_attempt_snapshot_json=None,
                        ass_allow_partial_overwrite=False,
                        ass_updated_at=now_iso,
                    ))
            except (OSError, ValueError) as exc:
                logger.warning("拡張ASSの削除に失敗 segment=%s", seg_id, exc_info=True)
                raise RuntimeError(file_failure_reason(exc, action="削除でき")) from None
            regen_res = self.run_ass_for_segment(seg_id)
            with self.engine.connect() as connection:
                ass_path = connection.scalar(sa.select(segments.c.ass_path).where(segments.c.id == seg_id))
        _extended_view_cache.pop(str(target), None)
        logger.info("extended ASS deleted and standard ASS regenerated for segment %s", seg_id)
        self.events.notify("speech", "history", "dashboard", "system")
        main = ass_target(Path(seg.path))
        return {
            "segment_id": seg_id,
            "deleted": True,
            "standard_restored": bool(ass_path and Path(ass_path) == main),
            "standard_exists": bool(ass_path),
            "ass_state": regen_res.get("ass_state"),
        }

    def _mark_extended_ass(
        self, seg, *, expected_state: str, new_state: str, error: str | None = None,
        duration_ms: int | None = None,
    ) -> bool:
        # 開始前の検査中にも取消・再受付できる。旧試行の結果を同じ区間の新試行に書かない。
        values: dict[str, object] = {
            "ass_state": new_state,
            "ass_attempt_kind": "extended",
            "ass_error": stored_reason(error) if error else None,
            "ass_updated_at": datetime.now(UTC).isoformat(),
        }
        if duration_ms is not None:
            values["ass_duration_ms"] = int(duration_ms)
        with self.engine.begin() as connection:
            result = connection.execute(
                segments.update()
                .where(
                    segments.c.id == seg.id,
                    segments.c.ass_attempt_id == seg.ass_attempt_id,
                    segments.c.ass_attempt_kind == "extended",
                    segments.c.ass_state == expected_state,
                )
                .values(**values)
            )
            return bool(result.rowcount)

    def _run_extended_ass_subprocess(
        self, tools: MediaTools, video_path: Path, request_payload: dict, timeout: float,
        *, cancel: threading.Event | None = None, auto_segment=None,
    ) -> tuple[str, dict | None, str]:
        """全編16kHzモノラル中間WAVを1回抽出し、隔離子プロセスで案Aパイプラインを実行する。"""
        halt = _Halt(self._stop, cancel or threading.Event())
        with tempfile.TemporaryDirectory(dir=self.work_dir, prefix=".extended-ass-", ignore_cleanup_errors=True) as tmpdir:
            base = Path(tmpdir)
            wav = base / "intermediate_16k_mono.wav"
            req_file = base / "request.json"
            out_file = base / "result.json"
            err_file = base / "stderr.txt"
            try:
                with self._session_lock(auto_segment.session_id) if auto_segment is not None else nullcontext():
                    if auto_segment is not None and (
                        self._archive_deletion_recorded(auto_segment.session_id)
                        or file_identity(video_path) != (int(auto_segment.volume_id), int(auto_segment.file_id))
                    ):
                        return "blocked", None, "録画の削除または変更により自動生成を中止しました"
                    tools.extract_wav(
                        video_path, wav, min(timeout, 300.0), self.settings["recording"]["ffmpeg"]["log_level"],
                        stop=halt,
                    )
            except MediaInterrupted:
                return "interrupted", None, "停止要求により拡張ASS処理を中断しました"
            if halt.is_set():
                return "interrupted", None, "停止要求により拡張ASS処理を中断しました"
            external = request_payload.get("external_samples") or []
            if external:
                # 別区間のサンプル：サンプル範囲だけを直接16kHz WAVへ切り出し、元区間の全編デコードを避ける
                clips: list[dict] = []
                if hasattr(tools, "extract_wav_slice"):
                    for item in external:
                        clip = base / f"sample_{int(item['key'])}.wav"
                        try:
                            tools.extract_wav_slice(
                                Path(item["video"]), clip, int(item["start_ms"]), int(item["end_ms"]),
                                min(timeout, 60.0), self.settings["recording"]["ffmpeg"]["log_level"],
                                stop=halt,
                            )
                        except MediaInterrupted:
                            return "interrupted", None, "停止要求により拡張ASS処理を中断しました"
                        clips.append({"key": int(item["key"]), "wav": str(clip)})
                else:
                    for index, video in enumerate(dict.fromkeys(item["video"] for item in external)):
                        source_wav = base / f"source_{index}.wav"
                        try:
                            tools.extract_wav(
                                Path(video), source_wav, min(timeout, 300.0),
                                self.settings["recording"]["ffmpeg"]["log_level"], stop=halt,
                            )
                        except MediaInterrupted:
                            return "interrupted", None, "停止要求により拡張ASS処理を中断しました"
                        for item in external:
                            if item["video"] != video:
                                continue
                            clip = base / f"sample_{int(item['key'])}.wav"
                            _cut_wav(source_wav, clip, int(item["start_ms"]), int(item["end_ms"]))
                            clips.append({"key": int(item["key"]), "wav": str(clip)})
                        source_wav.unlink(missing_ok=True)
                request_payload = {**request_payload, "external_samples": clips}
            # 重心は固定長の標準入力だけで渡し、異常終了時にも一時JSONへ残さない。
            centroid = None
            if "auto_profile" in request_payload:
                profile = dict(request_payload["auto_profile"])
                centroid = profile.pop("centroid").encode("ascii")
                request_payload = {**request_payload, "auto_profile": profile}
            req_file.write_text(json.dumps(request_payload, ensure_ascii=False), encoding="utf-8")
            deadline = time.monotonic() + timeout
            if halt.is_set():
                return "interrupted", None, "停止要求により拡張ASS処理を中断しました"
            with err_file.open("wb") as stderr_fp, Job.worker(
                [sys.executable, "-I", "-X", "utf8", "-m", "live_recorder_windows.extended_ass_worker",
                 str(wav), str(req_file), str(out_file)],
                stdin=subprocess.PIPE if centroid is not None else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=stderr_fp, env=child_environment(),
                # 録画・コメント取得を優先させるため推論子は通常より低い優先度で動かす
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS,
            ) as proc:
                if centroid is not None:
                    with proc.stdin:
                        proc.stdin.write(centroid)
                while proc.poll() is None:
                    if halt.is_set():
                        return "interrupted", None, "停止要求により拡張ASS処理を中断しました"
                    if time.monotonic() >= deadline:
                        return "failed", None, f"拡張ASS生成が期限（{int(timeout)}秒）を超過しました"
                    halt.wait(0.1)
            err_text = err_file.read_text(encoding="utf-8", errors="replace").strip() if err_file.is_file() else ""
            if proc.returncode != 0:
                logger.warning(
                    "拡張ASSの子プロセスが失敗 code=%s stderr=%s", proc.returncode, stored_reason(err_text, 2000),
                )
                status = "blocked" if proc.returncode == 3 else "failed"
                return status, None, extended_ass_worker_reason(err_text, proc.returncode)
            if not out_file.is_file():
                return "failed", None, "拡張ASSワーカーの出力が見つかりません"
            payload = json.loads(out_file.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("standard_events"), list):
                return "failed", None, "拡張ASSワーカーの応答形式が不正です"
            return "ok", payload, ""

    def _run_extended_ass_for_segment(self, seg_id: str) -> dict:
        if self._stop.is_set():
            return {"segment_id": seg_id, "ass_state": "pending"}
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
        if seg is None or seg.state != "valid" or seg.ass_attempt_kind != "extended" or seg.ass_state != "pending":
            return {"segment_id": seg_id, "ass_state": seg.ass_state if seg else "missing"}
        try:
            return self._extended_ass_attempt(seg)
        except SubtitleStopping:
            return {"segment_id": seg_id, "ass_state": "pending"}
        except Exception as exc:
            # 事前検査の例外も、開始後の中止も、試行IDと中止要求を手放す前に確定する。
            logger.exception("拡張ASSの処理に失敗 segment=%s", seg_id)
            with self._session_lock(seg.session_id):
                with self._lock:
                    cancel = self._cancel.get(("extended_ass", seg_id))
                reason = USER_ABORTED_REASON if cancel is not None and cancel.is_set() else _processing_failure_reason(
                    exc, "拡張ASSの生成",
                )
                self._mark_extended_ass(
                    seg, expected_state="running" if cancel is not None else "pending", new_state="failed", error=reason,
                )
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
        finally:
            with self._lock:
                self._cancel.pop(("extended_ass", seg_id), None)

    def _start_extended_ass_attempt(self, seg) -> threading.Event | None:
        """読み取った試行がまだ待機なら running にして中止要求の受け口を返す（取消済みなら None）。"""
        with self._session_lock(seg.session_id):
            with self._submission_transaction() as connection:
                updated = connection.execute(
                    segments.update()
                    .where(
                        segments.c.id == seg.id,
                        segments.c.ass_attempt_kind == "extended",
                        segments.c.ass_state == "pending",
                        segments.c.ass_attempt_id == seg.ass_attempt_id,
                    )
                    .values(ass_state="running", ass_error=None, ass_updated_at=datetime.now(UTC).isoformat())
                ).rowcount
            if not updated:
                return None
            cancel = self._register_cancel("extended_ass", seg.id)
        self.events.notify("speech", "history", "dashboard", "system")
        return cancel

    def _abort_extended_ass(self, seg, duration_ms: int) -> dict:
        self._mark_extended_ass(
            seg, expected_state="running", new_state="failed", error=USER_ABORTED_REASON, duration_ms=duration_ms,
        )
        return {"segment_id": seg.id, "ass_state": "failed", "error": USER_ABORTED_REASON}

    def _apply_auto_selection(self, seg, snapshot, output, excluded):
        """子から戻った参照を確定字幕と突き合わせ、公開用には番号・時刻と一致度だけを残す。"""
        ids = output.get("auto_ids") or []
        scores = output.get("auto_selection")
        references = {event["cue_id"] for event in output.get("standard_events", []) if event.get("speaker_role") == "target_sample"}
        if (not scores or references != set(ids) or output.get("sample_quality_issues") or output.get("sample_excluded_ids")
                or output.get("target_suppressed") or not 3 <= len(ids) <= 5 or len(set(ids)) != len(ids)
                or set(ids).intersection(excluded)):
            return False
        if not all(isinstance(scores.get(k), (int, float)) and low <= scores[k] <= 100
                   for k, low in (("profile", 50), ("pair", 35))):
            return False
        samples = self._extended_ass_samples(seg, [
            {"segment_id": seg.id, "cue_id": i, "speech_generation": snapshot["speech_generation"]} for i in ids
        ])
        starts = sorted(s["start_ms"] for s in samples)
        if (any(s["overlaps_other_cue"] or not 1500 <= s["duration_ms"] <= 10000 for s in samples)
                or not 10000 <= sum(s["duration_ms"] for s in samples) <= 30000
                or any(b - a < 60000 for a, b in zip(starts, starts[1:]))):
            return False
        snapshot.update(cue_ids=ids, samples=_own_samples(samples, seg.id), auto_selection={
            "score": min(scores["profile"], scores["pair"]), "profile": scores["profile"], "pair": scores["pair"],
        })
        return True

    def _extended_ass_attempt(self, seg) -> dict:
        """拡張ASSの本実行（開始前検証・GPU空き待ち・隔離子プロセス・公開直前再検証・安全公開）。"""
        seg_id = seg.id

        # テスト注入フック（extended_ass_fn）はモデルチェック前に直接委譲
        if self.extended_ass_fn is not None:
            started_m = time.monotonic()
            cancel = self._start_extended_ass_attempt(seg)
            if cancel is None:
                return {"segment_id": seg_id, "ass_state": seg.ass_state}
            snapshot = _parse_json_dict(seg.ass_attempt_snapshot_json) or {}
            result = self.extended_ass_fn(
                seg_id, seg.ass_attempt_id, snapshot, bool(seg.ass_allow_partial_overwrite),
            )
            elapsed_ms = round((time.monotonic() - started_m) * 1000)
            with self._session_lock(seg.session_id):
                if cancel.is_set():
                    return self._abort_extended_ass(seg, elapsed_ms)
                final_state = (result or {}).get("state", "failed")
                self._mark_extended_ass(
                    seg, expected_state="running", new_state=final_state,
                    error=(result or {}).get("error"), duration_ms=elapsed_ms,
                )
                return {"segment_id": seg_id, "ass_state": final_state}

        snapshot = _parse_json_dict(seg.ass_attempt_snapshot_json) or {}
        automatic = snapshot.get("selection_mode") == "auto"
        if automatic and (self.voices is None or not _auto_ass_target_current(seg, snapshot)
                          or not self.voices.auto_binding_current(seg_id, snapshot)):
            reason = "配信者プロファイル、音声字幕または公開版が変更されたため自動生成を見送りました"
            self._mark_extended_ass(seg, expected_state="pending", new_state="blocked", error=reason)
            return {"segment_id": seg_id, "ass_state": "blocked", "error": reason}
        speech_cfg = self.settings["subtitles"]["speech"]
        model_name = str(snapshot.get("speech_model") or speech_cfg["speech_model"])
        language = str(snapshot.get("speech_language") or speech_cfg["speech_language"])
        device = str(snapshot.get("speech_device") or speech_cfg["speech_device"])
        adv = speech_cfg["advanced"]
        compute_type = adv["cuda_compute_type"] if device == "cuda" else adv["cpu_compute_type"]
        timeout = float(adv["worker_timeout_seconds"])

        # 1) 必須モデル3種（Whisper + pyannote-seg-3 + wespeaker-resnet34-lm）の準備検証
        required_models = (model_name, *EXTENDED_ASS_REQUIRED_MODELS)
        if self.models is not None:
            missing_models = [m for m in required_models if not self.models.is_ready(m)]
            if missing_models:
                auto_started = hasattr(self.models, "trigger_on_demand") and self.models.trigger_on_demand(missing_models)
                if auto_started:
                    reason = f"拡張ASS用モデルを準備中です（{', '.join(missing_models)}：完了後に再試行してください）"
                else:
                    reason = f"拡張ASS用モデルが未取得です（{', '.join(missing_models)}：設定＞モデルから取得してください）"
                self._mark_extended_ass(seg, expected_state="pending", new_state="blocked", error=reason)
                return {"segment_id": seg_id, "ass_state": "blocked", "error": reason}

        # 2) CUDA有無・GPU空き待ち（ビジー時は recover_pending に載せず有限間隔で遅延再確認）
        if device == "cuda" and self._cuda_block is not None and self._cuda_block() == "absent":
            reason = "CUDAデバイスまたはドライバが無いため拡張ASSを開始できません"
            self._mark_extended_ass(seg, expected_state="pending", new_state="blocked", error=reason)
            return {"segment_id": seg_id, "ass_state": "blocked", "error": reason}
        if device == "cuda":
            wait = self._cuda_wait_reason()
            if wait:
                with self._session_lock(seg.session_id):
                    if self._mark_extended_ass(seg, expected_state="pending", new_state="pending", error=wait):
                        with self._lock:
                            if not self._stop.is_set():
                                self._deferred_extended_ass[seg_id] = time.monotonic() + EXTENDED_ASS_GPU_RETRY_SECONDS
                return {"segment_id": seg_id, "ass_state": "pending", "error": wait}

        # 3) パス長・作業領域空き容量・録画／字幕の事前検証
        if (
            not seg.path
            or not seg.volume_id
            or not seg.file_id
            or not speech_generation(seg)
        ):
            reason = "対象録画または発話データの情報が不足しています"
            self._mark_extended_ass(seg, expected_state="pending", new_state="failed", error=reason)
            return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
        video_path = checked_local_path(Path(seg.path))
        if len(str(ass_target(video_path))) > EXTENDED_ASS_MAX_PATH_LEN:
            reason = "拡張ASSの保存先パスがWindowsの上限を超えるため生成を中止しました（既存ファイルは変更していません）"
            self._mark_extended_ass(seg, expected_state="pending", new_state="failed", error=reason)
            return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
        work_root = Path(self.work_dir) if self.work_dir else Path(tempfile.gettempdir())
        work_root.mkdir(parents=True, exist_ok=True)
        needed_bytes = int(max(1, seg.duration_ms or 0) / 1000 * 32_000 * 2) + 64 * 1024 * 1024
        try:
            free_bytes = shutil.disk_usage(work_root).free
        except OSError:
            free_bytes = needed_bytes
        if free_bytes < needed_bytes:
            reason = "一時作業領域の空き容量が不足しているため拡張ASSを開始できません"
            self._mark_extended_ass(seg, expected_state="pending", new_state="failed", error=reason)
            return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
        try:
            if file_identity(video_path) != (int(seg.volume_id), int(seg.file_id)):
                raise ValueError("録画ファイルの所有・世代が一致しません")
            tools = MediaTools.resolve(self.settings["paths"]["ffmpeg_bin"], stop=self._stop)
            standard_cues = read_transcript(seg)
            if not standard_cues:
                raise ValueError("音声字幕に有効な発話がありません")
        except MediaInterrupted:
            return {"segment_id": seg_id, "ass_state": "pending"}
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("拡張ASSの開始前確認に失敗 segment=%s", seg_id, exc_info=True)
            reason = _processing_failure_reason(exc, "拡張ASSの生成", video=video_path)
            self._mark_extended_ass(seg, expected_state="pending", new_state="failed", error=reason)
            return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
        # 3b) 別区間のサンプル：同じ録画の元区間の動画が今も所有確認できること
        external_request: list[dict] = []
        external_specs = list(snapshot.get("external_samples") or [])
        if external_specs:
            with self.engine.connect() as connection:
                sources = {
                    row.id: row for row in connection.execute(sa.select(segments).where(
                        segments.c.id.in_({str(item["segment_id"]) for item in external_specs}),
                        segments.c.session_id == seg.session_id,
                    )).all()
                }
            for item in external_specs:
                source = sources.get(str(item["segment_id"]))
                try:
                    if source is None or source.state != "valid" or not source.path:
                        raise ValueError
                    source_video = checked_local_path(Path(source.path))
                    if file_identity(source_video) != (int(source.volume_id), int(source.file_id)):
                        raise ValueError
                except (OSError, TypeError, ValueError):
                    reason = f"サンプル元の区間{item.get('segment_no')}の録画を利用できません"
                    self._mark_extended_ass(seg, expected_state="pending", new_state="failed", error=reason)
                    return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
                external_request.append({
                    "key": int(item["key"]), "video": str(source_video),
                    "start_ms": int(item["start_ms"]), "end_ms": int(item["end_ms"]),
                })
            # 別区間のサンプルは対象範囲だけを局所抽出するため、サンプル合計長分の空きを確かめる
            source_bytes = sum(
                int(max(1, int(item["end_ms"]) - int(item["start_ms"])) / 1000 * 32_000 * 2)
                for item in external_specs
            )
            if free_bytes < needed_bytes + source_bytes:
                reason = "一時作業領域の空き容量が不足しているため拡張ASSを開始できません"
                self._mark_extended_ass(seg, expected_state="pending", new_state="failed", error=reason)
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}

        # 4) running 遷移・隔離ワーカー実行
        started_m = time.monotonic()
        cancel = self._start_extended_ass_attempt(seg)
        if cancel is None:
            return {"segment_id": seg_id, "ass_state": seg.ass_state}

        py_meta = ALLOWED_MODELS["pyannote-seg-3"]
        ws_meta = ALLOWED_MODELS["wespeaker-resnet34-lm"]
        py_manifest = self.models.read_manifest("pyannote-seg-3") if self.models is not None else None
        ws_manifest = self.models.read_manifest("wespeaker-resnet34-lm") if self.models is not None else None
        asr_manifest = self.models.read_manifest(model_name) if self.models is not None else None
        worker_request = {
            "standard_cues": [_extended_cue(cue) for cue in standard_cues],
            "sample_ids": [int(cid) for cid in snapshot.get("cue_ids", [])],
            "duration_ms": int(seg.duration_ms or 0),
            "pyannote_model_file": str(self.models.model_file_path("pyannote-seg-3")) if self.models is not None else "",
            "pyannote_sha256": py_meta["sha256"]["onnx/model.onnx"],
            "wespeaker_model_file": str(self.models.model_file_path("wespeaker-resnet34-lm")) if self.models is not None else "",
            "wespeaker_sha256": ws_meta["sha256"]["voxceleb_resnet34_LM.onnx"],
            "whisper_model_dir": str(self.models.model_path(model_name)) if self.models is not None else "",
            "language": language,
            "device": device,
            "compute_type": compute_type,
        }
        if external_request:
            worker_request["external_samples"] = external_request
        try:
            scope = self.voices.automatic_reference(seg, snapshot, _Halt(self._stop, cancel)) if automatic else nullcontext()
            with scope as profile:
                if automatic:
                    worker_request["auto_profile"] = profile
                if self.extended_ass_worker_fn is not None:
                    status, worker_out, worker_reason = self.extended_ass_worker_fn(video_path, worker_request)
                else:
                    status, worker_out, worker_reason = self._run_extended_ass_subprocess(
                        tools, video_path, worker_request, timeout, cancel=cancel, auto_segment=seg if automatic else None,
                    )
                if automatic and status == "ok" and not self._apply_auto_selection(
                    seg, snapshot, worker_out, profile["excluded"],
                ):
                    status = "blocked"
                    worker_reason = "条件を満たす本人音声を選べませんでした。既存のASSは変更していません"
        except Exception as exc:
            logger.warning("拡張ASSの推論に失敗 segment=%s", seg_id, exc_info=True)
            status, worker_out = "failed", None
            worker_reason = _processing_failure_reason(exc, "拡張ASSの生成", video=video_path)

        elapsed_ms = round((time.monotonic() - started_m) * 1000)

        # 5) 公開直前の再検証・コメント正本構築・ASS生成・既存完全版保護・安全公開
        with self._session_lock(seg.session_id), ExitStack() as pins:
            # 公開しない結果も、中止の受付と同じ排他内で確定する。
            if cancel.is_set():
                return self._abort_extended_ass(seg, elapsed_ms)
            if status != "ok" or worker_out is None:
                final_state = "blocked" if status == "blocked" else "failed"
                self._mark_extended_ass(
                    seg, expected_state="running", new_state=final_state,
                    error=worker_reason or "拡張ASS生成に失敗しました", duration_ms=elapsed_ms,
                )
                return {"segment_id": seg_id, "ass_state": final_state, "error": worker_reason}
            if self._stop.is_set():
                reason = "停止要求により拡張ASSの公開を中止しました"
                self._mark_extended_ass(seg, expected_state="running", new_state="failed", error=reason, duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
            if self._archive_deletion_recorded(seg.session_id):
                reason = "アーカイブ削除が開始されたため拡張ASSの公開を中止しました"
                self._mark_extended_ass(seg, expected_state="running", new_state="failed", error=reason, duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
            with self.engine.connect() as connection:
                fresh = connection.execute(sa.select(segments).where(segments.c.id == seg_id)).first()
                sess = connection.execute(sa.select(sessions).where(sessions.c.id == seg.session_id)).first()
                comment_rows = connection.execute(
                    sa.select(comments).where(comments.c.session_id == seg.session_id).order_by(comments.c.id.asc())
                ).all()
                gap_rows = connection.execute(
                    sa.select(collection_gaps).where(collection_gaps.c.session_id == seg.session_id).order_by(collection_gaps.c.id.asc())
                ).mappings().all()
                clocks = self._clocks_for(connection, [seg.session_id]).get(seg.session_id, [])
            if fresh is None or fresh.state != "valid" or sess is None or sess.ended_at is None:
                reason = "公開前の再検証で対象区間を確認できませんでした"
                self._mark_extended_ass(seg, expected_state="running", new_state="failed", error=reason, duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
            if fresh.ass_attempt_kind != "extended" or fresh.ass_state != "running" or fresh.ass_attempt_id != seg.ass_attempt_id:
                return {"segment_id": seg_id, "ass_state": fresh.ass_state or "failed"}
            if (fresh.path, fresh.volume_id, fresh.file_id) != (seg.path, seg.volume_id, seg.file_id):
                reason = "生成中に録画ファイルの配置または所有が変更されたため公開を中止しました（前回正常版を保護）"
                self._mark_extended_ass(seg, expected_state="running", new_state="failed", error=reason, duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
            fresh_shift_enabled = True if fresh.timeline_shift_enabled is None else bool(fresh.timeline_shift_enabled)
            if (
                speech_generation(fresh) != snapshot.get("speech_generation")
                or int(fresh.sync_offset_ms or 0) != int(snapshot.get("sync_offset_ms", 0))
                or fresh_shift_enabled != bool(snapshot.get("timeline_shift_enabled", True))
            ):
                reason = "生成中に音声字幕またはコメント同期条件が変更されたため公開を中止しました（前回正常版を保護）"
                self._mark_extended_ass(seg, expected_state="running", new_state="failed", error=reason, duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}
            try:
                fresh_video = checked_local_path(Path(fresh.path))
                if file_identity(fresh_video) != (int(fresh.volume_id), int(fresh.file_id)):
                    raise ValueError("録画ファイルの所有・世代が一致しません")
                publish_target = ass_target(fresh_video)
                if len(str(publish_target)) > EXTENDED_ASS_MAX_PATH_LEN:
                    raise ValueError("拡張ASSの保存先パスがWindowsの上限を超えるため公開を中止しました")
                if not reconcile_subtitle_replacements(self.engine, fresh.session_id):
                    raise ValueError(subtitle_hold_message(
                        self.engine, fresh.session_id, "字幕の置換状態を照合できません",
                    ))
            except (OSError, TypeError, ValueError) as exc:
                logger.warning("拡張ASSの公開前確認に失敗 segment=%s", seg_id, exc_info=True)
                reason = _processing_failure_reason(exc, "拡張ASSの生成", video=Path(fresh.path))
                self._mark_extended_ass(seg, expected_state="running", new_state="failed", error=reason, duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}

            assignment = assign_comments(comment_rows, clocks)
            assigned = assignment.cues.get(seg_id, [])
            include_comments = any(clock.segment_id == seg_id for clock in clocks) and (
                bool(assigned) or sess.comment_state == "complete"
            )
            display_ms = round(self.settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
            comment_events: list[ExtendedCommentEvent] = []
            received_fallback_count = 0
            outside_comment_count = 0
            gap_excluded_comment_count = 0
            if include_comments:
                received_fallback_count = assignment.received_fallback.get(seg_id, 0)
                outside_comment_count = assignment.excluded
                gap_excluded_comment_count = assignment.gap_excluded.get(seg_id, 0)
                for idx_c, cue in enumerate(assignment.cues.get(seg_id, []), start=1):
                    comment_events.append(ExtendedCommentEvent(
                        event_id=f"C{idx_c:04d}",
                        comment_id=int(cue.comment_id),
                        start_ms=int(cue.start_ms),
                        end_ms=min(int(fresh.duration_ms or 0), int(cue.start_ms) + display_ms),
                        text=cue.text,
                        time_basis="received_fallback" if cue.used_received else "posted",
                    ))

            # 音声イベント構築（標準発話全件＋補完発話）
            logprob_by_cue = {int(cue["index"]): cue.get("avg_logprob") for cue in standard_cues}
            uncertain_cues = {int(cue["index"]) for cue in standard_cues if asr_uncertain(cue)}
            words_by_cue = {int(cue["index"]): cue.get("words") for cue in standard_cues}
            speech_events: list[ExtendedSpeechEvent] = []
            ev_seq = 1
            for item in worker_out.get("standard_events", []):
                cid = int(item["cue_id"])
                merge_op = item["merge_op"] if item.get("merge_op") in ("split", "partial_complement") else "standard"
                ev_start, ev_end = int(item["start_ms"]), int(item["end_ms"])
                ev_words = words_by_cue.get(cid)
                if merge_op == "split" and isinstance(ev_words, list):
                    # 分割後の片へは、その時間範囲に入る語だけを切り出して渡す。
                    sliced = [
                        [max(ev_start, int(w[0])), min(ev_end, int(w[1])), w[2]]
                        for w in ev_words
                        if isinstance(w, (list, tuple)) and len(w) >= 3
                        and ev_start <= (int(w[0]) + int(w[1])) / 2 <= ev_end
                        and min(ev_end, int(w[1])) > max(ev_start, int(w[0]))
                    ]
                    ev_words = sliced or None
                elif merge_op == "partial_complement":
                    # 本文が補完分だけ伸びているため、元の標準cueの語時刻は折返しに使わない。
                    ev_words = None
                speech_events.append(ExtendedSpeechEvent(
                    event_id=f"E{ev_seq:04d}",
                    start_ms=ev_start,
                    end_ms=ev_end,
                    text=str(item["text"]),
                    standard_cue_id=cid,
                    merge_op=merge_op,
                    speaker_role=str(item.get("speaker_role", "unknown")),
                    speaker_id=item.get("speaker_id"),
                    speaker_quality=str(item.get("speaker_quality", "normal")),
                    asr_quality=("uncertain" if cid in uncertain_cues or item.get("asr_quality") == "uncertain"
                                 else str(item.get("asr_quality", "normal"))),
                    overlap=bool(item.get("overlap", False)),
                    ambiguous_conflict=bool(item.get("ambiguous_conflict", False)),
                    sample_flagged=bool(item.get("sample_flagged", False)),
                    speaker_short=bool(item.get("speaker_short", False)),
                    sim_target=item.get("sim_target"),
                    sim_other=item.get("sim_other"),
                    asr_avg_logprob=logprob_by_cue.get(cid),
                    words=ev_words,
                ))
                ev_seq += 1
            for item in worker_out.get("recovered_events", []):
                speech_events.append(ExtendedSpeechEvent(
                    event_id=f"E{ev_seq:04d}",
                    start_ms=int(item["start_ms"]),
                    end_ms=int(item["end_ms"]),
                    text=str(item["text"]),
                    standard_cue_id=None,
                    merge_op="overlap" if item.get("merge_op") == "overlap" else "new",
                    speaker_role=str(item.get("speaker_role", "unknown")),
                    speaker_id=item.get("speaker_id"),
                    speaker_quality=str(item.get("speaker_quality", "normal")),
                    asr_quality=("uncertain" if low_confidence(item.get("avg_logprob"))
                                 else str(item.get("asr_quality", "normal"))),
                    overlap=bool(item.get("overlap", False)),
                    ambiguous_conflict=bool(item.get("ambiguous_conflict", False)),
                    speaker_short=bool(item.get("speaker_short", False)),
                    sim_target=item.get("sim_target"),
                    sim_other=item.get("sim_other"),
                    asr_avg_logprob=item.get("avg_logprob"),
                ))
                ev_seq += 1
            note_events = [
                ExtendedNoteEvent(
                    event_id=f"N{idx_n:04d}",
                    start_ms=int(item["start_ms"]),
                    end_ms=int(item["end_ms"]),
                    text=str(item["text"]),
                    note_kind="orig" if item.get("note_kind") == "orig" else "amb",
                    standard_cue_id=int(item["cue_id"]) if item.get("cue_id") is not None else None,
                )
                for idx_n, item in enumerate(worker_out.get("note_events") or [], start=1)
            ]

            # completed vs partial 判定
            # 別区間のサンプルはワーカー上のキーを、元区間の番号とcue番号へ戻す
            by_key = {int(item["key"]): item for item in external_specs}
            sample_issues = [
                {**issue, "cue_id": by_key[int(issue["cue_id"])]["cue_id"], "segment_no": by_key[int(issue["cue_id"])]["segment_no"]}
                if int(issue.get("cue_id") or 0) in by_key else issue
                for issue in (worker_out.get("sample_quality_issues") or [])
            ]
            # 異常サンプルを参照から外して判定できた場合は完全版とし、ヘッダーに除外を記録する
            target_suppressed = bool(worker_out.get("target_suppressed", bool(sample_issues)))
            partial_reasons: list[str] = []
            if sample_issues and target_suppressed:
                issue_str = "・".join(f"{sample_label(i)}({i.get('reason', '')})" for i in sample_issues)
                partial_reasons.append(f"参照サンプル品質異常により対象候補付与を抑制（{issue_str}）")
            if not include_comments:
                partial_reasons.append(f"コメント未収録（収集状態={sess.comment_state or '未処理'}）")
            if worker_out.get("reasr_error"):
                logger.warning("局所再ASR補完に失敗 segment=%s: %s", seg_id, stored_reason(worker_out["reasr_error"]))
                cause = _engine_cause(str(worker_out["reasr_error"])) or "詳しくはログを確認してください"
                partial_reasons.append(f"局所再ASR補完エラー（{cause}）")
            result_kind = "partial" if partial_reasons else "completed"

            # 既存完全版保護（allow_partial_overwrite=False なら劣化上書きしない）
            allow_partial = bool(fresh.ass_allow_partial_overwrite)
            existing_complete = bool(fresh.ass_path and fresh.ass_kind == "extended" and not fresh.ass_partial)
            if existing_complete and result_kind == "partial" and not allow_partial:
                reason = "既存の完全版を保護しているため部分結果は未公開：" + " / ".join(partial_reasons)
                self._mark_extended_ass(seg, expected_state="running", new_state="partial", error=reason, duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "partial", "preserved_complete": True}

            shifts = parse_timeline_shifts(fresh.timeline_shifts_json)
            models_used = {
                model_name: (asr_manifest or {}).get("revision") or "local",
                "pyannote-seg-3": (py_manifest or {}).get("revision") or py_meta["pinned_revision"],
                "wespeaker-resnet34-lm": (ws_manifest or {}).get("revision") or ws_meta["pinned_revision"],
            }
            header, media_zero = _ass_recording_info(self.engine, sess, fresh, ZoneInfo(self.settings["web"]["display_timezone"]))
            meta = ExtendedAssMeta(
                session_id=fresh.session_id,
                segment_id=fresh.id,
                segment_no=int(fresh.segment_no or 1),
                duration_ms=int(fresh.duration_ms or 0),
                started_at=media_zero,
                sync_method=fresh.sync_method,
                head_lead_ms=fresh.head_lead_ms,
                speech_generation=str(snapshot.get("speech_generation") or ""),
                speech_from_last_good=bool(snapshot.get("speech_from_last_good")),
                samples=list(snapshot.get("samples") or []),
                srt_state=fresh.srt_state,
                sync_offset_ms=int(fresh.sync_offset_ms or 0),
                timeline_shift_enabled=fresh_shift_enabled,
                timeline_shifts=[
                    {"media_ms": item.media_ms, "wall_gap_ms": item.wall_gap_ms, "kind": item.kind}
                    for item in shifts
                ],
                media_write_delta_ms=media_write_delta_ms(fresh.started_at, fresh.last_write_at, fresh.duration_ms),
                received_fallback_count=received_fallback_count,
                outside_comment_count=outside_comment_count,
                gap_excluded_comment_count=gap_excluded_comment_count,
                collection_gaps=[dict(g) for g in gap_rows],
                wall_started_at=fresh.wall_started_at,
                wall_ended_at=fresh.wall_ended_at,
                result_kind=result_kind,
                partial_reasons=partial_reasons,
                sample_quality_issues=sample_issues,
                sample_issues_excluded=bool(sample_issues) and not target_suppressed,
                models_used=models_used,
                speech_language=language,
                speech_device=device,
                pipeline_version=str(worker_out.get("pipeline_version") or "unknown"),
                auto_selection=snapshot.get("auto_selection"),
            )
            try:
                width, height, _ = tools.probe_geometry(fresh_video, 15.0)
            except MediaInterrupted as exc:
                self._mark_extended_ass(seg, expected_state="running", new_state="failed",
                                        error=str(exc), duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "failed", "error": str(exc)}
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                width, height = 1920, 1080
            ass_bytes = render_extended_ass(
                meta=meta,
                recording_header=header,
                speech_events=speech_events,
                note_events=note_events,
                comment_events=comment_events,
                width=width,
                height=height,
                ass_settings=self.settings["subtitles"]["ass"],
            )
            existing_id = (
                (int(fresh.ass_volume_id), int(fresh.ass_file_id))
                if fresh.ass_volume_id and fresh.ass_file_id else None
            )
            try:
                with self.voices._store_lock if automatic else nullcontext():
                    if automatic and (not _auto_ass_target_current(fresh, snapshot)
                                      or not self.voices.auto_binding_current(seg_id, snapshot)):
                        reason = "配信者プロファイルまたは公開版の変更により自動生成を見送りました。手動で選び直せます"
                        self._mark_extended_ass(seg, expected_state="running", new_state="blocked", error=reason, duration_ms=elapsed_ms)
                        return {"segment_id": seg_id, "ass_state": "blocked", "error": reason}
                    vol, fid = _publish_or_replace(
                        publish_target, ass_bytes, existing_path=fresh.ass_path, existing_id=existing_id,
                        operation=(self.engine, fresh, "ass", pins),
                    )
            except (OSError, ValueError) as exc:
                logger.warning("拡張ASSの公開に失敗 segment=%s", seg_id, exc_info=True)
                reason = file_failure_reason(exc)
                reconcile_subtitle_replacements(self.engine, fresh.session_id)
                self._mark_extended_ass(seg, expected_state="running", new_state="failed", error=reason, duration_ms=elapsed_ms)
                return {"segment_id": seg_id, "ass_state": "failed", "error": reason}

            # 新版の固定やDB確定に失敗しても、元動画と親を解放する前に旧版を復旧する。
            pins.callback(reconcile_subtitle_replacements, self.engine, fresh.session_id)
            done_iso = datetime.now(UTC).isoformat()
            pub_snapshot = {
                **snapshot,
                "format_version": EXTENDED_ASS_FORMAT_VERSION,
                "models_used": models_used,
                "result_kind": result_kind,
                "recovered_count": len(worker_out.get("recovered_events", [])),
            }
            partial_note = stored_reason(" / ".join(partial_reasons)) if partial_reasons else None
            # 停止回収が先なら未確定の新版を取り除けるよう、DB確定後、照合前に解放する。
            with (
                pin_media_input(publish_target, (vol, fid), expected_content=subtitle_content_id(ass_bytes)),
                self.engine.begin() as connection,
            ):
                published = connection.execute(
                    segments.update()
                    .where(
                        segments.c.id == seg_id,
                        segments.c.ass_attempt_kind == "extended",
                        segments.c.ass_state == "running",
                        segments.c.ass_attempt_id == seg.ass_attempt_id,
                    )
                    .values(
                        ass_kind="extended",
                        ass_path=str(publish_target),
                        ass_volume_id=str(vol),
                        ass_file_id=str(fid),
                        ass_partial=(result_kind == "partial"),
                        ass_omitted_comments=0,
                        ass_last_good_path=str(publish_target),
                        ass_last_good_at=done_iso,
                        ass_published_snapshot_json=json.dumps(pub_snapshot, ensure_ascii=False),
                        ass_attempt_snapshot_json=json.dumps(snapshot, ensure_ascii=False),
                        ass_needs_regen=False,
                        ass_state=result_kind,
                        ass_attempt_kind="extended",
                        ass_error=partial_note,
                        ass_duration_ms=elapsed_ms,
                        ass_updated_at=done_iso,
                    )
                ).rowcount
            if published != 1:
                # 停止時の中断回収が先に確定した。保存済みの理由は更新しない。
                return {"segment_id": seg_id, "ass_state": "failed"}
            return {
                "segment_id": seg_id,
                "ass_state": result_kind,
                "recovered": len(worker_out.get("recovered_events", [])),
            }

    def _clocks_for(
        self, connection, session_ids: list[str], overrides: dict[str, int] | None = None,
        shift_overrides: dict[str, bool] | None = None,
    ) -> dict[str, list[SegmentClock]]:
        if not session_ids:
            return {}
        rows = connection.execute(
            sa.select(segments).where(segments.c.session_id.in_(session_ids), segments.c.state == "valid")
            .order_by(segments.c.segment_no.asc(), segments.c.id.asc())
        ).all()
        grouped: dict[str, list[SegmentClock]] = {session_id: [] for session_id in session_ids}
        for row in rows:
            offset_override = (overrides or {}).get(row.id)
            shift_override = (shift_overrides or {}).get(row.id)
            clock = segment_clock_from_row(
                row,
                sync_offset_ms=offset_override,
                timeline_shift_enabled=shift_override,
            )
            if clock is not None:
                grouped.setdefault(row.session_id, []).append(clock)
        return grouped

    def comment_placements(self, rows) -> dict[int, CommentPlacement]:
        """横断検索の各コメントが、ビューワー上で属する区間。媒体が無ければ載らない。"""
        session_ids = list({row.session_id for row in rows})
        if not session_ids:
            return {}
        with self.engine.connect() as connection:
            clocks = self._clocks_for(connection, session_ids)
        grouped: dict[str, list] = {}
        for row in rows:
            grouped.setdefault(row.session_id, []).append(row)
        found: dict[int, CommentPlacement] = {}
        display_ms = round(self.settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
        for session_id, session_rows in grouped.items():
            for item in place_comments(session_rows, clocks.get(session_id, []), display_ms):
                found[item.comment_id] = item
        return found

    @staticmethod
    def _speech_rows(
        columns, *, author: str, platform: str, account: str, session_id: str, author_mode: str = "", scope=(),
    ):
        """発話の検索対象の区間。配信者の登録名とIDで絞る。"""
        def like(column, raw: str):
            escaped = raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            return column.like(f"%{escaped}%", escape="\\")

        stmt = (
            sa.select(
                segments.c.id, segments.c.session_id, segments.c.started_at, segments.c.duration_ms,
                segments.c.timeline_shifts_json, segments.c.timeline_shift_enabled,
                SESSION_PLATFORM, SESSION_ACCOUNT, streamers.c.display_name, *columns,
            )
            .select_from(
                segments.join(sessions, segments.c.session_id == sessions.c.id)
                .outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id)
                .outerjoin(streamers, broadcasts.c.streamer_id == streamers.c.id)
            )
            .where(segments.c.state == "valid", segments.c.transcript_json.is_not(None), *scope)
        )
        if platform:
            stmt = stmt.where(broadcasts.c.platform == platform)
        if account:
            stmt = stmt.where(broadcasts.c.account == account)
        if session_id:
            stmt = stmt.where(segments.c.session_id == session_id)
        if author:
            # 音声の「投稿者」は配信者で絞る。IDのモードは配信者ID、表示名のモードは登録の表示名だけを見る。
            handle = author.lstrip("@")
            if author_mode == "id_exact":
                stmt = stmt.where(sa.or_(
                    sa.func.lower(broadcasts.c.account) == handle.lower(),
                    sa.func.lower(streamers.c.normalized_id) == handle.lower(),
                ))
            elif author_mode == "id":
                stmt = stmt.where(sa.or_(like(broadcasts.c.account, handle), like(streamers.c.normalized_id, handle)))
            elif author_mode == "name":
                stmt = stmt.where(like(streamers.c.display_name, author))
            else:
                stmt = stmt.where(sa.or_(
                    like(broadcasts.c.account, author),
                    like(streamers.c.display_name, author),
                    like(streamers.c.normalized_id, author),
                ))
        return stmt

    def search_speech_page(self, *, limit: int, newest: bool, **filters) -> tuple[list[dict], int]:
        """検索語も日時の指定もないときの発話。時刻順（newest なら新しい順）の先頭 limit 件以上と、全件数を返す。

        全区間の本文を読まずに済むよう、件数は SQLite に数えさせて世代ごとに覚え、本文は必要な区間だけ読む。"""
        s = segments.c
        spans, total = [], 0
        with self.engine.connect() as connection:
            rows = connection.execute(self._speech_rows((s.transcript_generation,), **filters)).mappings().all()
            known = self._speech_extents
            missing = [row["id"] for row in rows if (known.get(row["id"]) or ("",))[0] != (row["transcript_generation"] or "?")]
            fresh = {}
            for start in range(0, len(missing), 500):
                for item in connection.execute(sa.select(
                    s.id, s.transcript_generation, sa.func.json_array_length(s.transcript_json).label("cues"),
                    sa.func.json_extract(s.transcript_json, "$[#-1].start_ms").label("last_ms"),
                ).where(s.id.in_(missing[start:start + 500]), s.transcript_json.is_not(None))):
                    fresh[item.id] = (item.transcript_generation or "", item.cues or 0, int(item.last_ms or 0))
            known.update(fresh)
            for row in rows:
                _, cues, last_ms = fresh.get(row["id"]) or known.get(row["id"]) or ("", 0, 0)
                timing = self._speech_timing(row)
                if not cues or timing is None:
                    continue
                total += cues
                started, shifts = timing
                # この区間の発話が取り得る端の時刻。発話は開始順に保存している。
                edge = started + timedelta(milliseconds=media_to_wall_offset(last_ms, shifts) if newest else 0)
                spans.append((edge.isoformat(), row))
            spans.sort(key=lambda item: item[0], reverse=newest)
            hits: list[dict] = []
            for edge, row in spans:
                if len(hits) >= limit:
                    last = hits[limit - 1]["sort_at"]
                    if last > edge if newest else last < edge:
                        break  # 残りの区間はすべてこのページより後ろ
                payload = connection.scalar(sa.select(s.transcript_json).where(s.id == row["id"]))
                hits.extend(self._speech_hits({**row, "transcript_json": payload}))
                hits.sort(key=lambda hit: (hit["sort_at"], hit["cue_index"], hit["segment_id"]), reverse=newest)
        return hits, total

    @staticmethod
    def _speech_timing(seg):
        """区間の開始時刻と適用中の区分補正。開始時刻が読めない区間は None。"""
        try:
            started = datetime.fromisoformat(seg["started_at"]) if seg["started_at"] else None
        except ValueError:
            return None
        if started is None:
            return None
        enabled = True if seg["timeline_shift_enabled"] is None else bool(seg["timeline_shift_enabled"])
        shifts = parse_timeline_shifts(seg["timeline_shifts_json"]) if enabled else ()
        return (started if started.tzinfo else started.replace(tzinfo=UTC)), shifts

    def search_speech_hits(self, *, query: str, from_utc: str | None, to_utc: str | None, **filters) -> list[dict]:
        """配信者の登録名とIDで区間を絞り、保存済みの発話本文を検索する。"""
        with self.engine.connect() as connection:
            rows = connection.execute(self._speech_rows((segments.c.transcript_json,), **filters)).mappings().all()
        needle = query.strip().casefold()
        prefilter_safe = bool(needle) and not any(ch in needle for ch in ('"', "\\", "\n", "\r", "\t"))
        window_start = _parse_utc(from_utc) if from_utc else None
        window_end = _parse_utc(to_utc) if to_utc else None
        hits = []
        for seg in rows:
            raw_json = seg["transcript_json"]
            if prefilter_safe and isinstance(raw_json, str) and needle not in raw_json.casefold():
                continue
            hits.extend(self._speech_hits(seg, needle, window_start, window_end))
        return hits

    def _speech_hits(self, seg, needle: str = "", window_start=None, window_end=None) -> list[dict]:
        """区間1つの発話から、検索語と日時の範囲に合うもの。"""
        timing = self._speech_timing(seg)
        if timing is None:
            return []
        started, active_shifts = timing
        wall_span_ms = (seg["duration_ms"] or 0) + sum(item.wall_gap_ms for item in active_shifts)
        if _segment_outside(seg["started_at"], wall_span_ms or seg["duration_ms"], window_start, window_end):
            return []
        hits = []
        name = (seg["display_name"] or "").strip() or seg["account"] or "外部動画"
        for cue in read_transcript(seg) or []:
            if needle and needle not in cue["text"].casefold():
                continue
            absolute = started + timedelta(milliseconds=media_to_wall_offset(int(cue["start_ms"]), active_shifts))
            if window_start and absolute < window_start:
                continue
            if window_end and absolute >= window_end:
                continue
            stamp = absolute.isoformat()
            hits.append({
                "kind": "speech",
                "segment_id": seg["id"],
                "session_id": seg["session_id"],
                "cue_index": int(cue["index"]),
                "start_ms": int(cue["start_ms"]),
                "end_ms": int(cue["end_ms"]),
                "sort_at": stamp,
                "posted_at": stamp,
                "received_at": stamp,
                "account": seg["account"],
                "platform": seg["platform"],
                "author": name,
                "author_id": seg["account"],
                "author_name": name,
                "is_anonymous": False,
                "anonymous_number": None,
                "body": cue["text"],
            })
        return hits

    def read_timeline(
        self, segment_id: str, *, query: str = "", kind: str = "all", tag: str = "all", page: int = 1, size: int = 50,
        preview_offset: int | None = None, preview_use_shifts: bool | None = None, at_ms: int | None = None,
        include_rows: bool = True, include_comment_count: bool = False,
        voice_marks: Callable[[str | None], tuple[dict[int, int], dict[int, int]]] | None = None,
    ) -> dict | None:
        """コメント原文と確定した文字起こしを、ファイルを書かずに1本の時刻順へ読む。

        at_ms を渡すと、その再生位置以降の最初の行を含むページを返し、その行に anchor を付ける。
        include_rows=False のときは状態バー・拡張ASS表示向けに行配列とタイムバーを省略する。
        include_comment_count=True のときは状態チップ用に区間内のコメント件数を時刻列から算出する。
        """
        need_placements = include_rows or include_comment_count
        with self.engine.connect() as connection:
            seg = connection.execute(
                sa.select(
                    segments, sessions.c.ended_at.label("session_ended_at"), sessions.c.comment_state,
                    SESSION_PLATFORM, SESSION_ACCOUNT, SESSION_TITLE,
                )
                .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id).outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
                .where(segments.c.id == segment_id)
            ).mappings().first()
            if seg is None or seg["state"] != "valid" or not seg["started_at"] or not seg["duration_ms"]:
                return None
            if include_rows:
                comment_rows = connection.execute(
                    sa.select(comments).where(comments.c.session_id == seg["session_id"]).order_by(comments.c.id.asc())
                ).all()
            elif include_comment_count:
                comment_rows = connection.execute(
                    sa.select(comments.c.id, comments.c.posted_at, comments.c.received_at)
                    .where(comments.c.session_id == seg["session_id"])
                    .order_by(comments.c.id.asc())
                ).all()
            else:
                comment_rows = []
            if need_placements:
                overrides = {segment_id: preview_offset} if preview_offset is not None else None
                shift_overrides = {segment_id: bool(preview_use_shifts)} if preview_use_shifts is not None else None
                clocks = self._clocks_for(connection, [seg["session_id"]], overrides, shift_overrides).get(seg["session_id"], [])
            else:
                clocks = []
            siblings, coverage = self._sibling_segments(connection, seg["session_id"])
            session_active = self._session_has_active_extended_ass(connection, seg["session_id"])
            published = _parse_json_dict(seg["ass_published_snapshot_json"]) or {}
            automatic = bool(seg["ass_path"] and seg["ass_kind"] == "extended" and published.get("selection_mode") == "auto")
            restore_samples = _restorable_samples(
                connection, seg["session_id"], published_auto=(segment_id, published) if automatic else None,
            )
            gap_rows = connection.execute(
                sa.select(collection_gaps).where(
                    collection_gaps.c.session_id == seg["session_id"], collection_gaps.c.gap_kind == "confirmed",
                ).order_by(collection_gaps.c.id.asc())
            ).mappings().all() if include_rows else []
        try:
            started = datetime.fromisoformat(seg["started_at"])
        except ValueError:
            return None
        saved_use_shifts = True if seg["timeline_shift_enabled"] is None else bool(seg["timeline_shift_enabled"])
        effective_use_shifts = saved_use_shifts if preview_use_shifts is None else bool(preview_use_shifts)
        shifts = parse_timeline_shifts(seg["timeline_shifts_json"])
        active_shifts = shifts if effective_use_shifts else ()
        display_ms = round(self.settings["subtitles"]["comments"]["comment_srt_duration_seconds"] * 1000)
        placements = [item for item in place_comments(comment_rows, clocks, display_ms) if item.segment_id == segment_id] if need_placements else []
        by_id = {row.id: row for row in comment_rows} if include_rows else {}
        saved_offset = int(seg["sync_offset_ms"] or 0)
        timeline = timeline_gaps(
            gap_rows, segment_no=seg["segment_no"], duration_ms=seg["duration_ms"], started_at=seg["started_at"],
            shifts=shifts, use_shifts=effective_use_shifts, sync_offset_ms=saved_offset if preview_offset is None else preview_offset,
            wall_started_at=seg["wall_started_at"], wall_ended_at=seg["wall_ended_at"],
        ) if include_rows else []
        media_gaps = [row for row in timeline if row["gap_type"] == "media"]
        received_fallback = 0
        outside = 0
        gap_excluded = 0
        for item in (placements if include_rows else ()):
            row = by_id.get(item.comment_id)
            if row is None:
                continue
            if item.in_file and item.used_received:
                received_fallback += 1
            if not item.in_file:
                outside += 1
            if item.in_gap:
                gap_excluded += 1
            if item.in_gap:
                absolute_iso = row.posted_at or row.received_at
            elif item.start_ms is None:
                absolute_iso = None
            else:
                absolute_iso = (started + timedelta(milliseconds=media_to_wall_offset(item.start_ms, active_shifts))).isoformat()
            timeline.append({
                "kind": "comment",
                "start_ms": item.start_ms,
                "end_ms": item.end_ms,
                "absolute_at": absolute_iso,
                "in_file": item.in_file,
                "in_gap": item.in_gap,
                "used_received": item.used_received,
                "posted_at": row.posted_at,
                "received_at": row.received_at,
                "author": row.author,
                "author_id": row.author_id,
                "author_name": row.author_name,
                "is_anonymous": row.is_anonymous,
                "anonymous_number": row.anonymous_number,
                "body": row.body,
                "comment_id": row.id,
                "cue_index": None,
            })
        transcript = read_transcript(seg)
        speech_cues = transcript or []
        if transcript is not None:
            speech_reason = "ok" if speech_cues else "empty"
        elif seg["speech_state"] == "needs_transcription":
            speech_reason = "needs_transcription"
        else:
            speech_reason = "unavailable" if seg["speech_state"] in ("completed", "blocked", "failed") else "not_generated"
        overlapping_cues = _overlapping_cue_indices(speech_cues)
        speech_gen = speech_generation(seg) if speech_cues else None
        other_speakers = _other_speaker_cues(seg, speech_gen)
        blocked_map, suspect_map = (
            voice_marks(speech_gen) if (include_rows and voice_marks and speech_gen) else ({}, {})
        )
        # 位置移動用のタイムバー。絞り込みとページに依らず区間全体を示す
        timebar = {
            "duration_ms": int(seg["duration_ms"]),
            "speech": [
                {"start_ms": int(cue["start_ms"]), "end_ms": int(cue["end_ms"]), "other": int(cue["index"]) in other_speakers}
                for cue in speech_cues
            ],
            "comment_starts": [
                item["start_ms"] for item in timeline
                if item["kind"] == "comment" and item["in_file"] and not item["in_gap"] and item["start_ms"] is not None
            ],
        } if include_rows else None
        for cue in (speech_cues if include_rows else ()):
            absolute = started + timedelta(milliseconds=media_to_wall_offset(int(cue["start_ms"]), active_shifts))
            cue_duration = int(cue["end_ms"]) - int(cue["start_ms"])
            cue_idx = int(cue["index"])
            overlaps = cue_idx in overlapping_cues
            other_speaker = other_speakers.get(cue_idx)
            blocked_pct = blocked_map.get(cue_idx)
            suspect_pct = suspect_map.get(cue_idx)
            # 登録時の実測があればそれを使う。なければ注意表示と同じ経路を参照する。
            measured_overlap = cue.get("register_overlap_ratio", _precheck_overlap(cue)[1])
            high_overlap = blocked_pct is not None or suspect_pct is not None or (
                isinstance(measured_overlap, (int, float)) and float(measured_overlap) >= SAMPLE_OVERLAP_LIMIT
            )
            sample_recommended = (
                other_speaker is None
                and not high_overlap
                and 3_000 <= cue_duration <= 10_000
                and not overlaps
                and not looks_repetitive(str(cue["text"]))
            )
            timeline.append({
                "kind": "speech",
                "start_ms": cue["start_ms"],
                "end_ms": cue["end_ms"],
                "duration_ms": cue_duration,
                "absolute_at": absolute.isoformat(),
                "in_file": True,
                "in_gap": False,
                "used_received": False,
                "posted_at": None,
                "received_at": None,
                "author": "",
                "author_id": None,
                "author_name": None,
                "is_anonymous": False,
                "anonymous_number": None,
                "body": cue["text"],
                "comment_id": None,
                "cue_index": cue["index"],
                "overlaps_other_cue": overlaps,
                "too_long_for_sample": cue_duration > EXTENDED_ASS_SAMPLE_MAX_MS,
                "short_for_sample": cue_duration < EXTENDED_ASS_SAMPLE_SHORT_MS,
                "sample_recommended": sample_recommended,
                "other_speaker": other_speaker,
                "auto_other": bool(other_speaker and automatic),
                "voice_blocked_pct": blocked_pct,
                "voice_suspect_pct": suspect_pct,
                "review": review_marks(cue),
                "avg_logprob": cue.get("avg_logprob"),
                "no_speech_prob": cue.get("no_speech_prob"),
                "timing_source": cue.get("timing_source"),
            })
        # ツールバーのよく使う条件の件数。絞り込み・検索の前の区間全体で数える。
        filter_counts = {
            "all": len(timeline),
            "comment": sum(1 for item in timeline if item["kind"] == "comment"),
            "speech": sum(1 for item in timeline if item["kind"] == "speech"),
            "gap": sum(1 for item in timeline if item["kind"] == "gap"),
            "review": sum(1 for item in timeline if _matches_timeline_tag(item, "review")),
            "sample_recommended": sum(1 for item in timeline if _matches_timeline_tag(item, "sample_recommended")),
        } if include_rows else None
        needle = query.strip().casefold()
        if needle or kind != "all" or tag != "all":
            filtered = []
            for item in timeline:
                if kind != "all" and item["kind"] != kind:
                    continue
                if tag != "all" and not _matches_timeline_tag(item, tag):
                    continue
                if needle and needle not in str(item["body"]).casefold():
                    continue
                filtered.append(item)
            timeline = filtered

        def sort_key(item: dict):
            if item["kind"] == "gap":
                return (False, item["start_ms"], -1, item["end_ms"])
            missing = item["start_ms"] is None
            ident = item["comment_id"] if item["kind"] == "comment" else item["cue_index"] or 0
            return (missing, item["start_ms"] or 0, 0 if item["kind"] == "comment" else 1, ident)

        timeline.sort(key=sort_key)
        total = len(timeline)
        if at_ms is not None:
            anchor = next((i for i, item in enumerate(timeline)
                           if item["start_ms"] is not None and item["start_ms"] >= at_ms and not item.get("in_gap")), None)
            if anchor is not None:
                timeline[anchor] = {**timeline[anchor], "anchor": True}
                page = anchor // size + 1
        start_idx = (page - 1) * size
        delta = media_write_delta_ms(seg["started_at"], seg["last_write_at"], seg["duration_ms"])
        in_file_comments = sum(1 for item in placements if item.in_file) if need_placements else None
        seg_dict = dict(seg)
        extended_ass = _extended_ass_summary(
            seg_dict, speech_cue_total=len(speech_cues), speech_gen=speech_gen, session_active=session_active,
        )
        if extended_ass["published"]["exists"]:
            # 作業パネルの生成結果は公開済みファイルのヘッダーが正本。所有を照合できなければ出さない
            parsed = _read_extended_ass(seg["ass_path"], seg["ass_volume_id"], seg["ass_file_id"])
            extended_ass["published"]["header"] = parsed["header"] if parsed else None
        extended_ass["sample_marks"] = _sample_issue_marks(
            extended_ass["published"].get("header"), extended_ass["published"]["snapshot"], segment_id, speech_gen, siblings,
        )
        return {
            "segment": seg_dict,
            "rows": timeline[start_idx:start_idx + size],
            "total": total,
            "filter_counts": filter_counts,
            "page": page,
            "speech_reason": speech_reason,
            "received_fallback": received_fallback,
            "outside": outside,
            "gap_excluded": gap_excluded,
            "media_gaps": media_gaps,
            "saved_offset": saved_offset,
            "preview_offset": saved_offset if preview_offset is None else preview_offset,
            "timeline_shifts": [
                {"media_ms": item.media_ms, "wall_gap_ms": item.wall_gap_ms, "kind": item.kind}
                for item in shifts
            ],
            "saved_use_shifts": saved_use_shifts,
            "preview_use_shifts": effective_use_shifts,
            "write_delta_label": format_write_delta(delta),
            "display_ms": display_ms,
            "in_file_comments": in_file_comments,
            "segment_comment_state": segment_comment_state(seg["comment_state"], in_file=bool(in_file_comments)) if need_placements else None,
            "speech_generation": speech_gen,
            "speech_cue_total": len(speech_cues),
            "other_speaker_cues": other_speakers,
            "timebar": timebar,
            "extended_ass": extended_ass,
            "restore_samples": restore_samples,
            "siblings": siblings,
            "ext_coverage": coverage,
        }

    @staticmethod
    def _sibling_segments(connection, session_id: str) -> tuple[list[dict], dict]:
        """同じセッションの有効区間（区間ビューワーの前後移動用）と、拡張ASSの有無。"""
        rows = connection.execute(
            sa.select(
                segments.c.id, segments.c.segment_no, segments.c.state, segments.c.ass_path, segments.c.ass_kind,
                segments.c.ass_state, segments.c.ass_attempt_kind, segments.c.speech_state,
                segments.c.transcript_generation, segments.c.ass_updated_at,
            )
            .where(segments.c.session_id == session_id)
            .order_by(segments.c.segment_no.asc())
        ).mappings().all()
        # extended は拡張ASSの試行の状態（作業パネルの下端の進み具合用）。拡張の試行でなければ None。
        siblings = [
            {
                "id": row["id"], "segment_no": row["segment_no"], "generation": row["transcript_generation"] or "",
                "extended": row["ass_state"] if row["ass_attempt_kind"] == "extended" else None,
                "extended_at": row["ass_updated_at"] if row["ass_attempt_kind"] == "extended" else None,
            }
            for row in rows if row["state"] == "valid"
        ]
        return siblings, extended_ass_coverage(rows)

    def read_extended_timeline(
        self, segment_id: str, *, query: str = "", kind: str = "all", speaker: str = "all", tag: str = "all",
        page: int = 1, size: int = 50,
    ) -> dict | None:
        """公開済み拡張ASSを所有確認のうえ読み取り専用で解析し、区間ビューワーの時系列にする。"""
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).mappings().first()
            if seg is None or seg["state"] != "valid" or not seg["started_at"]:
                return None
            parsed = None
            reason = "none"
            if seg["ass_kind"] == "extended" and seg["ass_path"]:
                parsed = _read_extended_ass(seg["ass_path"], seg["ass_volume_id"], seg["ass_file_id"])
                reason = "ok" if parsed is not None else "unavailable"
            events = parsed["events"] if parsed else []
            comment_ids = [e["comment_id"] for e in events if e["kind"] == "comment" and e["comment_id"] is not None]
            authors = {}
            for offset in range(0, len(comment_ids), 500):  # SQLite の変数上限を避けるため500件ずつ
                chunk = comment_ids[offset:offset + 500]
                for row in connection.execute(
                    sa.select(comments).where(comments.c.session_id == seg["session_id"], comments.c.id.in_(chunk))
                ).all():
                    authors[row.id] = row
        try:
            started = datetime.fromisoformat(seg["started_at"])
        except ValueError:
            return None
        header = parsed["header"] if parsed else {}
        shifts = parse_timeline_shifts(seg["timeline_shifts_json"])
        active_shifts = shifts if header.get("timeline_shift_enabled") == "true" else ()
        _mark_extended_events(events, header, seg)
        filtered = filter_events(events, kind=kind, speaker=speaker, tag=tag, query=query)
        start_idx = (page - 1) * size
        rows = []
        for event in filtered[start_idx:start_idx + size]:
            row = dict(event)
            row["absolute_at"] = (started + timedelta(milliseconds=media_to_wall_offset(int(event["start_ms"]), active_shifts))).isoformat()
            if event["kind"] == "comment":
                source = authors.get(event["comment_id"])
                row["author_row"] = source
                if source is not None and (source.body or source.author_id or source.is_anonymous):
                    row["body"] = source.body
            rows.append(row)
        return {
            "ext_reason": reason,
            "ext_generation": extended_ass_generation(seg) if parsed else None,
            "ext_header": header,
            "ext_attribution": parse_attribution(header.get("attribution_summary", "")),
            "ext_rows": rows,
            "ext_total": len(filtered),
            "ext_speech_total": sum(1 for e in events if e["kind"] == "speech"),
            "ext_comment_total": sum(1 for e in events if e["kind"] == "comment"),
            "ext_gap_total": sum(1 for e in events if e["kind"] == "gap"),
            # ツールバーのよく使う条件の件数（区間全体）と、公開版の要約に出す処理の件数。
            "ext_filter_counts": {
                "all": len(events),
                "comment": len(filter_events(events, kind="comment")),
                "speech": len(filter_events(events, kind="speech")),
                "target": len(filter_events(events, speaker="target")),
                "other": len(filter_events(events, speaker="other")),
                "unknown": len(filter_events(events, speaker="unknown")),
                "review": len(filter_events(events, tag="review")),
            },
            "ext_op_counts": {
                "split": sum(1 for e in events if e["kind"] == "speech" and e.get("op") == "split"),
                "complement": sum(1 for e in events if e["kind"] == "speech" and e.get("op") in ("partial_complement", "new")),
                "overlap": sum(1 for e in events if e["kind"] == "speech" and e.get("op") == "overlap"),
            },
            "ext_other_speakers": sorted({
                str(e["speaker_id"]) for e in events
                if e["kind"] == "speech" and e["role"] == "other" and e.get("speaker_id")
            }),
        }

    def speech_preview(self, segment_id: str, cue_index: int, generation: str, *, check_only: bool = False) -> bytes | None:
        """所有確認済みの音声SRTのcueを、確定録画から前後の余白付きで切り出したWAVを返す。

        check_only=True のときはFFmpeg切り出しを実行せず、所有・世代・cue・録画実体・
        FFmpeg解決の検証だけを行って None を返す。
        LookupError=区間なし、ValueError=cue・範囲の不正、RuntimeError=世代不一致・削除中・
        録画を利用できない・切り出し失敗。
        """
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
            sess = (
                connection.execute(sa.select(sessions.c.ended_at).where(sessions.c.id == seg.session_id)).first()
                if seg is not None else None
            )
        if seg is None or seg.state != "valid" or not seg.path or sess is None or sess.ended_at is None:
            raise LookupError("対象の録画区間が見つかりません")
        acquired = False
        if not check_only:
            if not self._preview_slot.acquire(timeout=PREVIEW_WAIT_SECONDS):
                raise RuntimeError("別の試聴を準備中です。少し待ってから再生してください")
            acquired = True
        try:
            with self._session_lock(seg.session_id):
                if self._archive_deletion_recorded(seg.session_id):
                    raise RuntimeError("アーカイブの削除処理が開始されているため試聴できません")
                with self.engine.connect() as connection:
                    seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
                if seg is None or seg.state != "valid" or not seg.path:
                    raise LookupError("対象の録画区間が見つかりません")
                if not speech_generation(seg) or generation != speech_generation(seg):
                    raise RuntimeError("音声字幕が更新されました。表示を更新してください")
                cues = read_transcript(seg) or []
                cue = next((item for item in cues if int(item["index"]) == cue_index), None)
                if cue is None:
                    raise ValueError("指定した発話が見つかりません")
                ranges = [(int(item["start_ms"]), int(item["end_ms"])) for item in cues if item is not cue]
                clip_start, clip_end = _preview_window(int(cue["start_ms"]), int(cue["end_ms"]), ranges, int(seg.duration_ms or 0))
                return self._cut_preview(seg, clip_start, clip_end, check_only=check_only, log_ref=f"cue={cue_index}")
        finally:
            if acquired:
                self._preview_slot.release()

    def extended_event_preview(
        self, segment_id: str, event_id: str, generation: str, *, check_only: bool = False,
    ) -> bytes | None:
        """公開済み拡張ASSに実在する発話イベントの媒体範囲を、確定録画から前後の余白付きで切り出す。

        所有・世代を照合できた管理済み拡張ASSの `Dialogue`（Style=Speech）だけを対象にし、任意の時刻は受け付けない。
        LookupError=区間なし、ValueError=イベント・範囲の不正、RuntimeError=世代不一致・削除中・録画を利用できない・切り出し失敗。
        """
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
            sess = (
                connection.execute(sa.select(sessions.c.ended_at).where(sessions.c.id == seg.session_id)).first()
                if seg is not None else None
            )
        if seg is None or seg.state != "valid" or not seg.path or sess is None or sess.ended_at is None:
            raise LookupError("対象の録画区間が見つかりません")
        acquired = False
        if not check_only:
            if not self._preview_slot.acquire(timeout=PREVIEW_WAIT_SECONDS):
                raise RuntimeError("別の試聴を準備中です。少し待ってから再生してください")
            acquired = True
        try:
            with self._session_lock(seg.session_id):
                if self._archive_deletion_recorded(seg.session_id):
                    raise RuntimeError("アーカイブの削除処理が開始されているため試聴できません")
                with self.engine.connect() as connection:
                    seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
                if seg is None or seg.state != "valid" or not seg.path:
                    raise LookupError("対象の録画区間が見つかりません")
                if seg.ass_kind != "extended" or not seg.ass_path or generation != extended_ass_generation(seg):
                    raise RuntimeError("拡張ASSが更新されました。表示を更新してください")
                parsed = _read_extended_ass(seg.ass_path, seg.ass_volume_id, seg.ass_file_id)
                if parsed is None:
                    raise RuntimeError("拡張ASSを読み取れません")
                speech = [item for item in parsed["events"] if item["kind"] == "speech"]
                event = next((item for item in speech if item["event_id"] == event_id), None)
                if event is None:
                    raise ValueError("指定した発話が見つかりません")
                ranges = [(int(item["start_ms"]), int(item["end_ms"])) for item in speech if item is not event]
                clip_start, clip_end = _preview_window(
                    int(event["start_ms"]), int(event["end_ms"]), ranges, int(seg.duration_ms or 0),
                )
                return self._cut_preview(seg, clip_start, clip_end, check_only=check_only, log_ref=f"event={event_id}")
        finally:
            if acquired:
                self._preview_slot.release()

    def range_preview(self, segment_id: str, start_ms: int, end_ms: int, *, check_only: bool = False) -> bytes | None:
        """配信者プロファイルのサンプル出典を試聴する。範囲は登録時に記録した時刻で、前後の余白を付ける。

        録画の所有確認・削除中の拒否は発話試聴と同じ。音声字幕の世代には依存しない。
        """
        with self.engine.connect() as connection:
            seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
        if seg is None or seg.state != "valid" or not seg.path:
            raise LookupError("出典の録画がありません")
        acquired = False
        if not check_only:
            if not self._preview_slot.acquire(timeout=PREVIEW_WAIT_SECONDS):
                raise RuntimeError("別の試聴を準備中です。少し待ってから再生してください")
            acquired = True
        try:
            with self._session_lock(seg.session_id):
                if self._archive_deletion_recorded(seg.session_id):
                    raise RuntimeError("アーカイブの削除処理が開始されているため試聴できません")
                with self.engine.connect() as connection:
                    seg = connection.execute(sa.select(segments).where(segments.c.id == segment_id)).first()
                if seg is None or seg.state != "valid" or not seg.path:
                    raise LookupError("出典の録画がありません")
                clip_start, clip_end = _preview_window(start_ms, end_ms, [], int(seg.duration_ms or 0))
                return self._cut_preview(seg, clip_start, clip_end, check_only=check_only, log_ref="voice-sample")
        finally:
            if acquired:
                self._preview_slot.release()

    def _cut_preview(self, seg, clip_start: int, clip_end: int, *, check_only: bool, log_ref: str) -> bytes | None:
        """所有確認済みの確定録画から試聴範囲をWAVで切り出す（呼び出し側が区間ロックと試聴枠を保持する）。"""
        video = Path(seg.path)
        try:
            if file_identity(video) != (int(seg.volume_id), int(seg.file_id)):
                raise RuntimeError("元の録画を利用できません")
        except (OSError, TypeError, ValueError):
            raise RuntimeError("元の録画を利用できません") from None
        try:
            tools = MediaTools.resolve(self.settings["paths"]["ffmpeg_bin"], stop=self._stop)
        except (OSError, ValueError) as exc:
            logger.warning("ffmpeg unavailable", exc_info=True)
            raise RuntimeError(f"FFmpegを利用できません: {media_tools_reason(exc)}") from None
        if check_only:
            return None
        with tempfile.TemporaryDirectory(dir=self.work_dir, prefix=".preview-", ignore_cleanup_errors=True) as tmpdir:
            clip = Path(tmpdir) / "preview.wav"
            try:
                tools.extract_clip(video, clip, clip_start, clip_end, PREVIEW_TIMEOUT_SECONDS)
                return clip.read_bytes()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                logger.warning("speech preview failed segment_id=%s %s reason=%s", seg.id, log_ref, exc)
                raise RuntimeError("試聴用の音声を切り出せませんでした") from None

    def list_bare_sessions(self, *, collecting: bool, page: int, size: int) -> tuple[list[dict], int]:
        """有効な録画区間が無いセッション。収集中と、確定後の動画なしを分ける。"""
        valid_ids = sa.select(segments.c.session_id).where(segments.c.state == "valid")
        comment_count = sa.select(sa.func.count()).select_from(comments).where(comments.c.session_id == sessions.c.id).scalar_subquery()
        base = (
            sa.select(
                sessions.c.id, sessions.c.started_at, sessions.c.ended_at, sessions.c.comment_state,
                SESSION_PLATFORM, SESSION_ACCOUNT, comment_count.label("comments"),
            )
            .select_from(sessions.outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
            .where(sessions.c.id.not_in(valid_ids))
        )
        if collecting:
            base = base.where(sa.or_(sessions.c.ended_at.is_(None), sessions.c.comment_state == "active"))
        else:
            base = base.where(sessions.c.ended_at.is_not(None), sessions.c.comment_state != "active")
        count_q = sa.select(sa.func.count()).select_from(base.subquery())
        with self.engine.connect() as connection:
            total = connection.scalar(count_q) or 0
            rows = connection.execute(
                base.order_by(sessions.c.started_at.desc(), sessions.c.id.desc()).limit(size).offset((page - 1) * size)
            ).all()
        return [dict(row._mapping) for row in rows], total

    def list_segments(
        self, *, page: int, size: int, platform: str | None = None, state: str | None = None,
        session_id: str | None = None, account: str | None = None,
        srt_state: str | None = None, ass_state: str | None = None,
        ass_kind: str | None = None, need: str | None = None,
    ) -> tuple[list[dict], int, dict]:
        base = (
            sa.select(
                *(col for col in segments.c if col.name != "transcript_json"),
                sessions.c.started_at.label("session_started_at"), sessions.c.ended_at.label("session_ended_at"), sessions.c.mode,
                SESSION_PLATFORM, SESSION_ACCOUNT, SESSION_TITLE,
            )
            .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id).outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
            .where(segments.c.state == "valid")
        )
        count_q = (
            sa.select(sa.func.count())
            .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id).outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
            .where(segments.c.state == "valid")
        )
        conds = []
        if platform:
            conds.append(source_platform() == platform)
        if state:
            conds.append(segments.c.speech_state == state)
        if srt_state:
            conds.append(segments.c.srt_state == srt_state)
        if ass_state:
            conds.append(segments.c.ass_state == ass_state)
        if ass_kind:
            conds.append(segments.c.ass_kind == ass_kind)
        if session_id:
            conds.append(segments.c.session_id == session_id)
        if account:
            conds.append(broadcasts.c.account == account)
        state_cols = (segments.c.srt_state, segments.c.speech_state, segments.c.ass_state)
        if need == "attention":
            conds.append(sa.or_(
                *(col.in_(("failed", "blocked", "held", "partial", "needs_transcription")) for col in state_cols),
                segments.c.speech_export_state == "failed",
                segments.c.ass_needs_regen.is_(True),
            ))
        elif need == "active":
            conds.append(sa.or_(*(col.in_(("pending", "running")) for col in state_cols)))
        for c in conds:
            base, count_q = base.where(c), count_q.where(c)
        with self.engine.connect() as connection:
            total = connection.scalar(count_q) or 0
            rows = [dict(r._mapping) for r in connection.execute(
                base.order_by(sessions.c.started_at.desc(), segments.c.segment_no.asc()).limit(size).offset((page - 1) * size)
            ).all()]
            raw_counts = dict(connection.execute(
                sa.select(segments.c.speech_state, sa.func.count()).where(segments.c.state == "valid").group_by(segments.c.speech_state)
            ).all())
        summary = {
            "pending": raw_counts.get("pending", 0),
            "running": raw_counts.get("running", 0),
            "blocked": raw_counts.get("blocked", 0),
            "failed": raw_counts.get("failed", 0),
            "completed": raw_counts.get("completed", 0),
            "empty": raw_counts.get("empty", 0),
        }
        return rows, total, summary

    def read_cues(
        self, *, segment_id: str | None = None, session_id: str | None = None,
        query: str = "", order: str = "asc", page: int = 1, size: int = 50,
    ) -> tuple[list[dict], int, list[dict], str]:
        """保存済みの発話を区間・本文で検索する（要求§7.9・§11.9）。"""
        stmt = (
            sa.select(
                segments.c.id, segments.c.session_id, segments.c.segment_no, segments.c.speech_state,
                segments.c.transcript_json,
                segments.c.started_at.label("segment_started_at"), segments.c.wall_started_at,
                segments.c.sync_offset_ms, SESSION_PLATFORM, SESSION_ACCOUNT,
                sessions.c.started_at.label("session_started_at"),
            )
            .select_from(segments.join(sessions, segments.c.session_id == sessions.c.id).outerjoin(broadcasts, sessions.c.broadcast_id == broadcasts.c.id))
            .where(segments.c.state == "valid")
            .order_by(sessions.c.started_at.desc(), segments.c.segment_no.asc(), segments.c.id.asc())
        )
        if session_id:
            stmt = stmt.where(segments.c.session_id == session_id)
        elif not segment_id:
            stmt = stmt.where(segments.c.transcript_json.is_not(None))
        with self.engine.connect() as connection:
            rows = connection.execute(stmt).mappings().all()
        selected = [row for row in rows if not segment_id or row["id"] == segment_id]
        reason = "target_missing" if segment_id and not selected else "unavailable"
        if selected and all(row["speech_state"] == "empty" for row in selected):
            reason = "empty"
        elif selected and not any(row["transcript_json"] is not None for row in selected):
            reason = "unavailable" if any(row["speech_state"] in ("completed", "blocked", "failed") for row in selected) else "not_generated"
        elif not selected and not segment_id:
            reason = "not_generated"

        needle = query.strip().casefold()
        available = []
        all_cues = []
        for seg in rows:
            cues = read_transcript(seg)
            if not cues:
                continue
            available.append(seg)
            if segment_id and seg["id"] != segment_id:
                continue
            reason = "no_match"
            for cue in cues:
                if needle and needle not in cue["text"].casefold():
                    continue
                all_cues.append({
                    **_plain_cue(cue),
                    "segment_id": seg["id"],
                    "session_id": seg["session_id"],
                    "segment_no": seg["segment_no"],
                    "account": seg["account"],
                    "platform": seg["platform"],
                    "session_started_at": seg["session_started_at"],
                    "segment_started_at": seg["segment_started_at"],
                    "wall_started_at": seg["wall_started_at"],
                    "sync_offset_ms": seg["sync_offset_ms"],
                })
        all_cues.sort(key=lambda c: (c["session_started_at"], c["segment_no"], c["start_ms"], c["segment_id"]), reverse=(order == "desc"))
        total = len(all_cues)
        start_idx = (page - 1) * size
        return all_cues[start_idx:start_idx + size], total, available, reason
