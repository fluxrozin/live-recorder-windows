"""録画試行ごとの画質選択。URLやStreamlinkのストリーム実体は引き継がない。"""

import re
from dataclasses import dataclass, field

# Streamlink 8.6.3 の TikTok.QUALITY_WEIGHTS 順。音声専用と自動選択は切替候補に含めない。
_LEVELS = ("origin", "uhd_60", "uhd", "hd_60", "hd", "sd", "ld")
_TIKTOK = tuple(f"{codec}_{level}" for level in _LEVELS for codec in ("h264", "h265"))
_HLS = ("hls_high", "hls_medium", "hls_low")
QUALITY_NAMES = frozenset((*_TIKTOK, *_HLS))
QUALITY_MARKER = "LR_SELECTED_QUALITY="
STALL_TRACK = {"video_stall_timeout": "video", "audio_stall_timeout": "audio"}


def select_stream(available: dict, quality: str):
    """毎回新しい候補から選ぶ。best の別名は実体の一致で解決する。"""
    for candidate in quality.split(","):
        stream = available.get(candidate)
        if stream is None or "ao" in candidate.split("_") or candidate == "worst":
            continue
        name = candidate
        if candidate == "best":
            aliases = [key for key, value in available.items() if value is stream]
            if any("ao" in key.split("_") for key in aliases):
                continue
            name = next((key for key in aliases if key in QUALITY_NAMES), "best")
        return stream, name if name in QUALITY_NAMES else None
    return None, None


@dataclass
class StreamRecovery:
    """同じ試行予算内で直前の実画質を優先し、同じ片側停滞の反復時だけ候補順を変える。"""

    configured: str
    previous: str | None = None
    stalled: str | None = None
    failed: set[str] = field(default_factory=set)

    def candidates(self) -> str:
        if not self.stalled or not self.previous:
            return self.configured
        original = self.configured.split(",")
        if self.configured != "best" and self.previous not in original:
            return self.configured
        alternatives = []
        if self.previous in self.failed:
            if self.previous in _TIKTOK:
                # 同じ階級の別コーデック → 下位。high/medium は設定の明示候補内に限定。
                rank = _TIKTOK.index(self.previous) // 2
                choices = _TIKTOK[rank * 2:]
            else:
                choices = _HLS[_HLS.index(self.previous):]
            alternatives = [
                name for name in choices if name not in self.failed
                and (self.configured == "best" or name in original)
            ]
        return ",".join(dict.fromkeys([*alternatives, self.previous, *original]))

    def observe(self, selected: str | None, track: str | None) -> None:
        if not track or track != self.stalled:
            self.failed.clear()
        elif selected and selected == self.previous:
            self.failed.add(selected)
        self.stalled = track
        self.previous = selected if selected in QUALITY_NAMES else None

    def reconnect_reason(self, selected: str | None, track: str | None, av_progress: bool) -> str:
        if not self.stalled:
            return "recording_reconnect"
        result = track or ("resumed" if av_progress else "unconfirmed")
        return f"recording_reconnect:{self.stalled}:{self.previous or '-'}:{selected or '-'}:{result}"


def reconnect_label(reason: str) -> str:
    """旧記録と、片側停滞後の再接続を区別する。未知の値は表示しない。"""
    parts = reason.split(":")
    if len(parts) != 5:
        return "録画の再接続"
    # 保存済みMP4で確認した結果から、当時の再接続理由や選択画質を推定しない。
    if parts[:3] == ["recording_reconnect", "mp4", "av"] and all(
        re.fullmatch(r"[1-9][0-9]{0,4}x[1-9][0-9]{0,4}", value) for value in parts[3:]
    ):
        before, after = (value.replace("x", "×") for value in parts[3:])
        return f"再接続後のMP4で映像・音声を確認（解像度 {before} → {after}）"
    _, track, previous, selected, result = parts
    cause = {"video": "映像停止", "audio": "音声停止"}.get(track)
    outcome = {
        "resumed": "映像・音声の受信再開を確認", "unconfirmed": "両方の受信再開は未確認",
        "video": "映像が再び停止" if track == "video" else "音声に続いて映像が停止",
        "audio": "音声が再び停止" if track == "audio" else "映像に続いて音声が停止",
    }.get(result)
    if not cause or not outcome:
        return "録画の再接続"
    label = f"{cause}後の再接続（{outcome}）"
    if previous in QUALITY_NAMES and selected in QUALITY_NAMES:
        label += f" {previous} → {selected}" if previous != selected else f" {selected} を継続"
    return label
