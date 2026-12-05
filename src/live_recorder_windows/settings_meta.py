"""主要12設定のGUI用メタデータ（薄い明示写像）。型・範囲の検証は configuration.validate が正本。"""

from .configuration import CHOICES, RANGES

CATEGORIES = ["録画・保存", "音声字幕", "モデル", "表示", "認証情報", "詳細設定"]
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
    ("recording.recording_quality", "録画品質", "Streamlinkへ渡す品質指定", 0, "select", "", "次の録画試行から", True),
    ("paths.recording_root", "保存先", "確定した録画・字幕を置くフォルダ。フォルダを選択して指定します。", 0, "path", "", "新規セッションから", True),
    ("storage.min_free_gib", "最低空き容量", "下回ると新規録画を抑止", 0, "number", "GiB", "次回の容量確認から", True),
    ("storage.archive_retention_days", "アーカイブ保存期限", "確定終了からの日数（0は無期限）", 0, "int", "日", "次回の保守から", True),
    ("storage.auto_delete_enabled", "自動削除", "保存期限を過ぎた、または最低空き容量を下回ったアーカイブの一括自動削除", 0, "bool", "", "次回の保守から", True),
    ("subtitles.speech.speech_model", "音声認識モデル", "文字起こしに使うモデル。取得状態は「モデル」で確認します", 1, "select", "", "次回の試行から", True),
    ("subtitles.speech.speech_language", "認識言語", "Whisperの言語コード", 1, "text", "", "次回の試行から", True),
    ("subtitles.speech.speech_device", "実行デバイス", "暗黙のフォールバックはありません", 1, "select", "", "次回の試行から", True),
    ("web.display_timezone", "表示タイムゾーン", "IANAタイムゾーン名", 3, "text", "", "保存後", True),
    ("web.display_font", "表示フォント", "Windows標準またはNoto Sans JP", 3, "select", "", "保存後", True),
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
