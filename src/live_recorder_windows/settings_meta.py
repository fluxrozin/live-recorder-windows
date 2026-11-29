"""主要17設定のGUI用メタデータ（薄い明示写像）。型・範囲の検証は configuration.validate が正本。"""

from .configuration import CHOICES, RANGES

CATEGORIES = ["監視", "録画・保存", "コメント・SRT", "音声字幕", "表示", "詳細設定"]
CHOICE_LABELS = {
    "windows": "Windows標準", "noto-sans-jp": "Noto Sans JP",
    "best": "最高画質（best）", "high": "高画質（high）", "medium": "中画質（medium）",
    "cuda": "GPU（CUDA）", "cpu": "CPU", "large-v3": "large-v3", "large-v3-turbo": "large-v3-turbo",
}


def display_token(value):
    """画面表示用。保存値 cuda は変えず、表示だけ CUDA にする。"""
    if value == "cuda":
        return "CUDA"
    return value


# (完全キー, 表示名, 補足, カテゴリ番号, 種別, 単位, 反映, 稼働中に反映するか)
FIELDS = [
    ("recording.max_concurrent_recordings", "同時録画上限", "同時に録画できるセッション数", 1, "int", "件", "次回の開始判定から", True),
    ("recording.recording_quality", "録画品質", "Streamlinkへ渡す品質指定", 1, "select", "", "次の録画試行から", True),
    ("paths.recording_root", "保存先", "確定した録画・字幕の保存先（Windowsローカルの絶対パス）", 1, "path", "", "新規セッションから", True),
    ("storage.min_free_gib", "最低空き容量", "下回ると新規録画を抑止", 1, "number", "GiB", "次回の容量確認から", True),
    ("storage.max_recording_gib", "保存容量上限", "管理対象の合計上限（0は上限なし）", 1, "number", "GiB", "次回の容量確認から", True),
    ("storage.archive_retention_days", "アーカイブ保存期限", "確定終了からの日数（0は無期限）", 1, "int", "日", "次回の保守から", True),
    ("storage.auto_delete_enabled", "自動削除", "保存期限を過ぎたアーカイブの一括自動削除", 1, "bool", "", "次回の保守から", True),
    ("recording.reconnect_max_attempts", "再接続回数", "切断時に再接続を試みる追加回数（0〜30）", 1, "int", "回", "新しい予算世代から", True),
    ("comments.twitcasting.twitcasting_comment_poll_seconds", "ツイキャス コメント取得間隔", "5〜120秒", 2, "int", "秒", "次回の取得から", True),
    ("subtitles.comments.comment_srt_duration_seconds", "コメントSRT表示秒数", "1コメントを表示する秒数（0.1〜60）", 2, "number", "秒", "次回の生成から", True),
    ("subtitles.speech.speech_model", "音声認識モデル", "文字起こしに使うモデル", 3, "select", "", "次回の試行から", True),
    ("subtitles.speech.speech_language", "認識言語", "Whisperの言語コード", 3, "text", "", "次回の試行から", True),
    ("subtitles.speech.speech_device", "実行デバイス", "暗黙のフォールバックはありません", 3, "select", "", "次回の試行から", True),
    ("web.display_timezone", "表示タイムゾーン", "IANAタイムゾーン名", 4, "text", "", "保存後", True),
    ("web.display_font", "表示フォント", "Windows標準またはNoto Sans JP", 4, "select", "", "保存後", True),
    ("logging.log_level", "ログレベル", "記録するログの最小レベル", 5, "select", "", "保存直後", True),
    ("server.web_port", "固定Webポート", "1024〜65535。変更は再起動後に反映", 5, "int", "", "再起動後", False),
]
KEYS = {field[0]: field for field in FIELDS}
CHOICE_KEYS = {key: sorted(CHOICES[key]) for key in CHOICES if key in KEYS}


def lookup(values: dict, key: str):
    for part in key.split("."):
        values = values[part]
    return values


def assign(values: dict, key: str, value) -> None:
    *parents, last = key.split(".")
    for part in parents:
        values = values[part]
    values[last] = value


def range_of(key: str):
    return RANGES.get(key)
