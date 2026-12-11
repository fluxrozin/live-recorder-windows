"""設定検証の境界値と拒否経路。不正な運用設定は起動前に必ず拒否されること。"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from live_recorder_windows import configuration
from live_recorder_windows.configuration import (
    configured_path,
    load_configuration,
    normalize_operating_config,
    read_toml,
    validate,
)


@pytest.fixture(scope="module")
def defaults() -> dict:
    return read_toml(Path("config.toml"))[1]


def _mutated(defaults: dict, dotted: str, value) -> dict:
    values = copy.deepcopy(defaults)
    node = values
    *parents, leaf = dotted.split(".")
    for part in parents:
        node = node[part]
    node[leaf] = value
    return values


def test_shipped_defaults_are_valid(defaults):
    validate(copy.deepcopy(defaults), defaults)


@pytest.mark.parametrize(
    ("dotted", "value", "message"),
    [
        ("server.web_port", 80, "out of range"),
        ("server.web_port", 70000, "out of range"),
        ("server.web_port", "8080", "invalid type"),
        ("server.web_port", True, "invalid type"),
        ("server.web_port", float("nan"), "invalid type"),
        ("subtitles.ass.speech_seconds_per_character", float("nan"), "out of range"),
        ("recording.recording_quality", "ultra", "unsupported value"),
        ("logging.log_level", "TRACE", "unsupported value"),
        ("subtitles.speech.speech_device", "tpu", "unsupported value"),
        ("subtitles.speech.vad.threshold", 1, "out of range|must be between"),
        ("subtitles.speech.vad.threshold", 0, "must be between|out of range"),
        ("subtitles.speech.speech_language", "xx", "unsupported language"),
        ("subtitles.ass.font_name", "", "invalid display settings"),
        ("subtitles.ass.font_name", "x" * 101, "invalid display settings"),
        ("monitoring.tiktok_monitor_rate", 0, "must be positive"),
        ("web.display_timezone", "Mars/Olympus", "unknown IANA timezone"),
        ("web.max_page_size", 1, "invalid page size"),
        ("web.sse.heartbeat_timeout_seconds", 5, "invalid page size or heartbeat"),
        ("tray.restart_delays_seconds", [0], "invalid bounded retry delays"),
        ("tray.restart_delays_seconds", [1.5], "invalid bounded retry delays"),
        ("tray.restart_delays_seconds", [1] * 31, "invalid bounded retry delays"),
        ("runtime.force_stop_boundary_seconds", 600, "invalid shutdown deadlines"),
        ("runtime.heartbeat_stale_seconds", 1, "invalid heartbeat deadlines"),
        ("config_version", 999, "固定の設定版"),
        ("recording.streamlink.retry_initial_delay_seconds", 600, "exceeds retry_max_delay_seconds"),
        ("subtitles.ass.speech_min_duration_seconds", 60, "invalid display settings"),
        ("subtitles.ass.speech_min_duration_seconds", 600, "out of range"),
        ("paths.recording_root", "relative\\dir", "paths.recording_root"),
        ("paths.data_dir", "\\\\server\\share", "paths.data_dir"),
        ("paths.state_dir", "C:\\a\\..\\b", "paths.state_dir"),
        ("paths.ffmpeg_bin", "ffmpeg.exe", "paths.ffmpeg_bin"),
    ],
)
def test_invalid_values_are_rejected_with_the_offending_key(defaults, dotted, value, message):
    with pytest.raises(ValueError, match=message):
        validate(_mutated(defaults, dotted, value), defaults)


def test_missing_and_unknown_keys_are_both_reported(defaults):
    values = copy.deepcopy(defaults)
    values["server"].pop("web_port")
    values["server"]["surprise"] = 1
    with pytest.raises(ValueError, match=r"missing \['web_port'\], unknown \['surprise'\]"):
        validate(values, defaults)


def test_credential_reference_names_are_pinned(defaults):
    values = copy.deepcopy(defaults)
    key = next(iter(values["credentials"]))
    values["credentials"][key] = values["credentials"][key] + "_OTHER"
    with pytest.raises(ValueError, match="秘密参照名"):
        validate(values, defaults)


@pytest.mark.parametrize("value", [0, 0.5, 1, [0.0, 0.2, 0.4], [0.5] * 10])
def test_temperature_accepts_scalar_or_bounded_fallback_list(defaults, value):
    validate(_mutated(defaults, "subtitles.speech.temperature", value), defaults)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (-0.1, "out of range"),
        (1.1, "out of range"),
        (float("inf"), "out of range"),
        ([], "1 to 10"),
        ([0.1] * 11, "1 to 10"),
        (["0.1"], "invalid type"),
        ([float("nan")], "out of range"),
        ([2], "out of range"),
        ("0.5", "invalid type"),
        (True, "invalid type"),
    ],
)
def test_temperature_rejects_malformed_values(defaults, value, message):
    with pytest.raises(ValueError, match=message):
        validate(_mutated(defaults, "subtitles.speech.temperature", value), defaults)


def test_configured_path_expands_environment_and_requires_local_absolute(monkeypatch):
    monkeypatch.setenv("LRW_TEST_ROOT", "C:\\Recordings")
    assert configured_path("%LRW_TEST_ROOT%\\live") == Path("C:\\Recordings\\live")
    for bad in ("", "relative", "//host/share/x", "C:\\x\\..\\y"):
        with pytest.raises(ValueError, match="絶対パス"):
            configured_path(bad)


def test_normalize_adds_optional_advanced_keys_and_drops_retired_ones(defaults):
    operating = copy.deepcopy(defaults)
    operating["monitoring"].pop("tiktok_min_gap_seconds")
    operating["web"]["refresh_fast_ms"] = 500
    operating["paths"]["existing_recording_roots"] = ["C:\\old"]
    operating["paths"]["existing_roots_confirmed"] = True
    operating["storage"]["max_recording_gib"] = 5
    shipped = copy.deepcopy(defaults)
    for section, leaf in (("web", "refresh_fast_ms"),):
        shipped[section].pop(leaf, None)
    shipped["paths"].pop("existing_recording_roots", None)
    shipped["paths"].pop("existing_roots_confirmed", None)
    shipped["storage"].pop("max_recording_gib", None)
    normalize_operating_config(operating, shipped)
    assert operating["monitoring"]["tiktok_min_gap_seconds"] == defaults["monitoring"]["tiktok_min_gap_seconds"]
    assert "refresh_fast_ms" not in operating["web"]
    assert "existing_recording_roots" not in operating["paths"]
    assert "existing_roots_confirmed" not in operating["paths"]
    assert "max_recording_gib" not in operating["storage"]


def test_normalize_ignores_non_mapping_sections_and_never_touches_unknown_keys(defaults):
    values = {"monitoring": "text", "web": None, "paths": [], "storage": 1, "mystery": {"a": 1}}
    normalize_operating_config(values, defaults)
    # 2026-12-07 追加の通知設定と 2026-12-11 追加の自動準備設定は、欠けた節を配布初期値で補う（他は触らない）。
    assert values.pop("notifications") == defaults["notifications"]
    assert values.pop("setup") == defaults["setup"]
    assert values == {"monitoring": "text", "web": None, "paths": [], "storage": 1, "mystery": {"a": 1}}


def test_load_configuration_rejects_an_operating_file_with_an_unknown_key(tmp_path, defaults):
    text = Path("config.toml").read_text(encoding="utf-8")
    broken = tmp_path / "config.toml"
    broken.write_text(text.replace("[server]", "[server]\nbogus = 1", 1), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown"):
        load_configuration(Path("config.toml").resolve(), broken.resolve())


def test_load_configuration_returns_raw_bytes_for_hash_comparison(tmp_path):
    source = Path("config.toml")
    copy_path = tmp_path / "config.toml"
    copy_path.write_bytes(source.read_bytes())
    raw, values = load_configuration(source.resolve(), copy_path.resolve())
    assert raw == source.read_bytes()
    assert values["config_version"] == read_toml(source)[1]["config_version"]


def test_whisper_language_table_contains_defaults(defaults):
    assert defaults["subtitles"]["speech"]["speech_language"] in configuration.WHISPER_LANGUAGES
