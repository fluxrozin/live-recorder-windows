import math
import os
import tomllib
from collections.abc import MutableMapping
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .files import checked_local_path

# Supported Whisper tokenizer language codes. No inference imports at startup.
WHISPER_LANGUAGES = frozenset(
    ("af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi fo fr gl gu ha haw he hi hr ht hu "
     "hy id is it ja jw ka kk km kn ko la lb ln lo lt lv mg mi mk ml mn mr ms mt my ne nl nn no oc pa pl ps pt ro "
     "ru sa sd si sk sl sn so sq sr su sv sw ta te tg th tk tl tr tt uk ur uz vi yi yo zh yue").split()
)

RANGES = {
    "server.web_port": (1024, 65535),
    "monitoring.tiktok_monitor_rate": (0, 10),
    "monitoring.tiktok_min_gap_seconds": (0, 60),
    "monitoring.tiktok_per_streamer_interval_seconds": (1, 3600),
    "monitoring.twitcasting_monitor_rate": (0, 60),
    "monitoring.twitcasting_min_gap_seconds": (0, 60),
    "monitoring.twitcasting_per_streamer_interval_seconds": (1, 3600),
    "recording.max_concurrent_recordings": (1, 20),
    "recording.reconnect_max_attempts": (0, 30),
    "storage.min_free_gib": (0, 1_000_000),
    "storage.archive_retention_days": (0, 36_500),
    "comments.twitcasting.twitcasting_comment_poll_seconds": (5, 120),
    "comments.twitcasting.page_size": (1, 50),
    "comments.twitcasting.anonymous_ws_retry_seconds": (5, 600),
    "comments.collection.late_receive_wait_seconds": (0, 600),
    "comments.collection.queue_batch_size": (1, 10_000),
    "subtitles.comments.comment_srt_duration_seconds": (0.1, 60),
    "subtitles.speech.temperature": (0, 1),
    "subtitles.speech.advanced.beam_size": (1, 20),
    "subtitles.speech.advanced.worker_timeout_seconds": (60, 86_400),
    "subtitles.speech.vad.threshold": (0, 1),
    "subtitles.speech.vad.min_speech_duration_ms": (0, 60_000),
    "subtitles.speech.vad.min_silence_duration_ms": (0, 60_000),
    "subtitles.speech.vad.speech_pad_ms": (0, 10_000),
    "subtitles.ass.speech_gap_threshold_seconds": (0, 60),
    "subtitles.ass.speech_seconds_per_character": (0, 10),
    "subtitles.ass.speech_min_duration_seconds": (0, 60),
    "subtitles.ass.speech_max_duration_seconds": (0, 600),
    "subtitles.ass.speech_font_size": (8, 200),
    "subtitles.ass.comment_font_size": (8, 200),
    "subtitles.ass.outline_width": (0, 20),
    "subtitles.ass.shadow_width": (0, 20),
    "web.default_page_size": (1, 200),
    "web.max_page_size": (1, 200),
    "web.sse.reconnect_interval_ms": (100, 60_000),
    "web.sse.heartbeat_interval_seconds": (1, 300),
    "web.sse.heartbeat_timeout_seconds": (2, 900),
    "runtime.shutdown_timeout_seconds": (5, 600),
    "recording.streamlink.startup_timeout_seconds": (5, 600),
    "recording.streamlink.stall_timeout_seconds": (5, 600),
    "recording.ffmpeg.finalize_timeout_seconds": (5, 3600),
    "database.busy_timeout_ms": (100, 600_000),
    "storage.reconciliation.batch_size": (1, 10_000),
    "storage.reconciliation.timeout_seconds": (1, 3600),
    "storage.reconciliation.display_limit": (1, 10_000),
    "tray.advanced.shutdown_reply_grace_seconds": (1, 60),
}

CHOICES = {
    "recording.recording_quality": {"best", "high", "medium"},
    "subtitles.speech.speech_model": {"large-v3"},
    "subtitles.speech.speech_device": {"cuda", "cpu"},
    "subtitles.speech.advanced.cuda_compute_type": {"float16", "int8_float16", "int8", "float32", "bfloat16"},
    "subtitles.speech.advanced.cpu_compute_type": {"int8", "float32", "int8_float32"},
    "web.display_font": {"windows", "noto-sans-jp"},
    "web.streamer_order_mode": {"default", "custom"},
    "logging.log_level": {"DEBUG", "INFO", "WARNING", "ERROR"},
    "recording.ffmpeg.log_level": {"quiet", "panic", "fatal", "error", "warning", "info"},
    "setup.auto_prepare_policy": {"on_demand", "eager", "manual"},
}

SETUP_PACK_IDS = frozenset({"speech_core", "alignment"})


def read_toml(path: Path) -> tuple[bytes, dict]:
    raw = path.read_bytes()
    return raw, tomllib.loads(raw.decode("utf-8"))


def _check_temperature(value) -> None:
    """単一の有限数（0〜1）または1〜10件のフォールバック温度配列を検証する。"""
    low, high = RANGES["subtitles.speech.temperature"]
    if type(value) in (int, float):
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError("subtitles.speech.temperature: out of range")
        return
    if type(value) is list:
        if not 1 <= len(value) <= 10:
            raise ValueError("subtitles.speech.temperature: must have 1 to 10 values")
        for item in value:
            if type(item) not in (int, float):
                raise ValueError("subtitles.speech.temperature: invalid type")
            if not math.isfinite(item) or not low <= item <= high:
                raise ValueError("subtitles.speech.temperature: out of range")
        return
    raise ValueError("subtitles.speech.temperature: invalid type")


def _check_fields(values: dict, defaults: dict, prefix: str = "") -> None:
    if values.keys() != defaults.keys():
        missing, unknown = defaults.keys() - values.keys(), values.keys() - defaults.keys()
        raise ValueError(f"{prefix or 'config'}: missing {sorted(missing)}, unknown {sorted(unknown)}")
    for name, expected in defaults.items():
        key = f"{prefix}.{name}" if prefix else name
        value = values[name]
        if key == "subtitles.speech.temperature":
            _check_temperature(value)
            continue
        numeric = type(expected) is float or key.endswith("_monitor_rate") or key.endswith("_gib")
        valid_types = (int, float) if numeric else (type(expected),)
        if type(value) not in valid_types:
            raise ValueError(f"{key}: invalid type")
        if isinstance(value, dict):
            _check_fields(value, expected, key)
        elif type(value) in (int, float):
            if key.startswith("web.refresh_"):
                limits = (100, 3_600_000)
            elif name.startswith("retry_") and name.endswith("_seconds"):
                limits = (1, 3600)
            elif key.startswith(("tray.advanced.", "monitoring.http.")) or key == "comments.tiktok.connect_timeout_seconds":
                limits = (1, 600)
            else:
                limits = (1, 1_000_000)
            low, high = RANGES.get(key, limits)
            if not low <= value <= high or not math.isfinite(value):
                raise ValueError(f"{key}: out of range")
            if low == 0 and (key.endswith("_monitor_rate") or key.startswith("subtitles.ass.speech_")) and value == 0:
                raise ValueError(f"{key}: must be positive")
        elif key in CHOICES and value not in CHOICES[key]:
            raise ValueError(f"{key}: unsupported value")


def configured_path(value: str) -> Path:
    expanded = os.path.expandvars(value)
    path = Path(expanded)
    if not path.is_absolute() or expanded.startswith(("\\\\", "//")) or ".." in path.parts:
        raise ValueError("設定にはWindowsローカルの絶対パスが必要です")
    return path


def validate(values: dict, defaults: dict) -> None:
    _check_fields(values, defaults)
    if values["config_version"] != defaults["config_version"] or values["credentials"] != defaults["credentials"]:
        raise ValueError("固定の設定版・秘密参照名が一致しません")
    paths = values["paths"]
    for key in ("data_dir", "state_dir", "recording_root", "backup_dir"):
        try:
            configured_path(paths[key])
        except ValueError as exc:
            raise ValueError(f"paths.{key}: {exc}") from exc
    if paths["ffmpeg_bin"]:
        try:
            configured_path(paths["ffmpeg_bin"])
        except ValueError as exc:
            raise ValueError(f"paths.ffmpeg_bin: {exc}") from exc
    delays = values["tray"]["restart_delays_seconds"]
    if len(delays) > 30 or any(type(delay) is not int or not 1 <= delay <= 3600 for delay in delays):
        raise ValueError("tray.restart_delays_seconds: invalid bounded retry delays")
    runtime = values["runtime"]
    worker_deadlines = [runtime[f"{worker}_shutdown_timeout_seconds"] for worker in ("recording", "comment", "speech")]
    if not max(worker_deadlines) <= runtime["force_stop_boundary_seconds"] < runtime["shutdown_timeout_seconds"]:
        raise ValueError("runtime: invalid shutdown deadlines")
    if not runtime["heartbeat_interval_seconds"] < runtime["heartbeat_stale_seconds"] < runtime["heartbeat_unhealthy_seconds"]:
        raise ValueError("runtime: invalid heartbeat deadlines")
    web = values["web"]
    if web["default_page_size"] > web["max_page_size"] or web["sse"]["heartbeat_timeout_seconds"] <= web["sse"]["heartbeat_interval_seconds"]:
        raise ValueError("web: invalid page size or heartbeat deadlines")
    try:
        ZoneInfo(web["display_timezone"])
    except ZoneInfoNotFoundError as exc:
        raise ValueError("web.display_timezone: unknown IANA timezone") from exc
    for policy in (values["monitoring"]["http"], values["recording"]["streamlink"], values["comments"]["tiktok"]):
        if policy["retry_initial_delay_seconds"] > policy["retry_max_delay_seconds"]:
            raise ValueError("retry_initial_delay_seconds exceeds retry_max_delay_seconds")
    subtitles = values["subtitles"]
    ass = subtitles["ass"]
    if ass["speech_min_duration_seconds"] > ass["speech_max_duration_seconds"] or not 1 <= len(ass["font_name"]) <= 100:
        raise ValueError("subtitles.ass: invalid display settings")
    if not 0 < subtitles["speech"]["vad"]["threshold"] < 1:
        raise ValueError("subtitles.speech.vad.threshold: must be between 0 and 1")
    if subtitles["speech"]["speech_language"] not in WHISPER_LANGUAGES:
        raise ValueError("subtitles.speech.speech_language: unsupported language")
    setup = values["setup"]
    packs = setup["enabled_packs"]
    if (
        not isinstance(packs, list)
        or len(packs) != len(set(packs))
        or any(not isinstance(item, str) or item not in SETUP_PACK_IDS for item in packs)
    ):
        raise ValueError("setup.enabled_packs: invalid setup packs")


OPTIONAL_ADVANCED_KEYS = frozenset({
    "monitoring.tiktok_min_gap_seconds",
    "monitoring.tiktok_per_streamer_interval_seconds",
    "monitoring.twitcasting_min_gap_seconds",
    "monitoring.twitcasting_per_streamer_interval_seconds",
    # 2026-12-07 追加のDBバックアップ保存先。旧い運用コピーには無いので配布初期値で補う。
    "paths.backup_dir",
})


def normalize_operating_config(values: MutableMapping, defaults: dict) -> None:
    """既存運用TOMLの互換処理。配布TOMLや他の不明なキーには適用しない。"""
    for full_key in OPTIONAL_ADVANCED_KEYS:
        section, leaf = full_key.split(".", 1)
        sec_obj = values.get(section)
        if isinstance(sec_obj, MutableMapping) and leaf not in sec_obj and leaf in defaults.get(section, {}):
            sec_obj[leaf] = defaults[section][leaf]
    web = values.get("web")
    if isinstance(web, MutableMapping):
        for key in ("refresh_fast_ms", "refresh_normal_ms"):
            if key not in defaults["web"]:
                web.pop(key, None)
    paths = values.get("paths")
    if isinstance(paths, MutableMapping):
        for key in ("existing_recording_roots", "existing_roots_confirmed"):
            if key not in defaults.get("paths", {}):
                paths.pop(key, None)
    storage = values.get("storage")
    if isinstance(storage, MutableMapping) and "max_recording_gib" not in defaults.get("storage", {}):
        storage.pop("max_recording_gib", None)
    # 2026-12-07 追加の通知設定。旧い運用コピーには無いので配布初期値で補う（既存の値は変えない）。
    notifications = defaults.get("notifications")
    if isinstance(notifications, dict):
        current = values.get("notifications")
        if current is None:
            values["notifications"] = dict(notifications)
        elif isinstance(current, MutableMapping):
            for key, value in notifications.items():
                if key not in current:
                    current[key] = value
    # 2026-12-10 追加の文字起こし直後の重なり自動検査。旧い運用コピーには無いので配布初期値で補う。
    speech_defaults = defaults.get("subtitles", {}).get("speech", {})
    subtitles_obj = values.get("subtitles")
    speech_obj = subtitles_obj.get("speech") if isinstance(subtitles_obj, MutableMapping) else None
    if isinstance(speech_obj, MutableMapping) and "auto_overlap_check" not in speech_obj and "auto_overlap_check" in speech_defaults:
        speech_obj["auto_overlap_check"] = speech_defaults["auto_overlap_check"]
    # 2026-12-11 large-v3-turbo 廃止。旧運用コピーに指定が残っていれば large-v3 へ移行する。
    if isinstance(speech_obj, MutableMapping) and speech_obj.get("speech_model") == "large-v3-turbo":
        speech_obj["speech_model"] = "large-v3"
    # 2026-12-11 追加のコンポーネント自動準備設定。旧い運用コピーには無いので配布初期値で補う。
    setup_defaults = defaults.get("setup")
    if isinstance(setup_defaults, dict):
        current_setup = values.get("setup")
        if current_setup is None:
            values["setup"] = {
                key: list(value) if isinstance(value, list) else value
                for key, value in setup_defaults.items()
            }
        elif isinstance(current_setup, MutableMapping):
            for key, value in setup_defaults.items():
                if key not in current_setup:
                    current_setup[key] = list(value) if isinstance(value, list) else value


def load_configuration(distribution: Path, operating: Path) -> tuple[bytes, dict]:
    _, defaults = read_toml(checked_local_path(distribution))
    raw, values = read_toml(checked_local_path(operating))
    normalize_operating_config(values, defaults)
    validate(values, defaults)
    return raw, values
