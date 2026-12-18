"""主要19設定のGUI用メタデータ（薄い明示写像）。型・範囲の検証は configuration.validate が正本。"""

from .configuration import CHOICES, RANGES

# 2026-12-05 再設計B：モデルの取得は「音声字幕」の中に置く（独立したタブにしない）。
# 2026-12-07：トレイのWindows通知の種類ごとのON/OFFを「通知」に置く。
CATEGORIES = ["録画・保存", "音声字幕", "表示", "通知", "認証情報", "詳細設定"]
# 数値入力でも量ではなく識別子として読む項目（左揃えにする）。
IDENTIFIER_KEYS = {"server.web_port"}
# モデルの2段目。リポジトリ名ではなく、何に使うかを一般の言葉で示す。
MODEL_NOTES = {
    "large-v3": "精度を優先します。GPUでの処理に向いています",
    "pyannote-seg-3": "話している区間と、話す人の切り替わりを見つけます",
    "wespeaker-resnet34-lm": "声の特徴から、同じ人の発話をまとめます",
    "cohere-transcribe-2": "音声字幕の開始・終了の時刻を音声に合わせて付け直します（GPU専用）",
}
CHOICE_LABELS = {
    "windows": "Windows標準",
    "noto-sans-jp": "Noto Sans JP",
    "best": "最高画質（best）",
    "high": "高画質（high）",
    "medium": "中画質（medium）",
    "cuda": "GPU（CUDA）",
    "cpu": "CPU",
    "on_demand": "必要時に自動",
    "eager": "起動・更新時に自動",
    "manual": "手動のみ",
}


def display_token(value):
    """画面表示用。保存値 cuda は変えず、表示だけ CUDA にする。"""
    if value == "cuda":
        return "CUDA"
    return value


# (完全キー, 表示名, 補足, カテゴリ番号, 種別, 単位, 反映, 稼働中に反映するか)
FIELDS = [
    ("recording.recording_quality", "録画品質", "", 0, "select", "", "次の録画試行から", True),
    ("paths.recording_root", "保存先", "確定した録画と字幕を置くフォルダ", 0, "path", "", "新規セッションから", True),
    (
        "storage.min_free_gib",
        "最低空き容量",
        "下回ると新しい録画を始めません",
        0,
        "number",
        "GiB",
        "次回の容量確認から",
        True,
    ),
    (
        "storage.archive_retention_days",
        "アーカイブ保存期限",
        "録画の終了からの日数。0は無期限",
        0,
        "int",
        "日",
        "次回の保守から",
        True,
    ),
    (
        "storage.auto_delete_enabled",
        "自動削除",
        "保存期限を過ぎた録画、または空き容量が最低を下回ったときの古い録画を、動画・全字幕・コメント・履歴ごと一括で削除します",
        0,
        "bool",
        "",
        "次回の保守から",
        True,
    ),
    (
        "paths.backup_dir",
        "DBのバックアップ先",
        "1日1回自動で取り、7世代を残します",
        0,
        "path",
        "",
        "次回のバックアップから",
        True,
    ),
    ("subtitles.speech.speech_language", "認識言語", "言語コード（例：ja）", 1, "text", "", "次回の試行から", True),
    (
        "subtitles.speech.speech_device",
        "実行デバイス",
        "使えないときは別のデバイスに切り替えず、失敗として示します",
        1,
        "select",
        "",
        "次回の試行から",
        True,
    ),
    (
        "subtitles.speech.auto_overlap_check",
        "文字起こし後に重なりを自動検査",
        "文字起こし直後に発話の重なり率を自動で計測します",
        1,
        "bool",
        "",
        "次回の試行から",
        True,
    ),
    (
        "setup.auto_prepare_policy",
        "自動準備の方針",
        "同意済みの機能パックを自動で取得・構築するタイミング",
        1,
        "select",
        "",
        "保存直後",
        True,
    ),
    (
        "setup.pause_during_recording",
        "録画中は自動準備を待機",
        "録画や文字起こしの実行中は、バックグラウンドの取得と環境構築を待機させます",
        1,
        "bool",
        "",
        "保存直後",
        True,
    ),
    (
        "web.display_timezone",
        "表示タイムゾーン",
        "IANAのタイムゾーン名（例：Asia/Tokyo）",
        2,
        "text",
        "",
        "保存後",
        True,
    ),
    (
        "web.display_font",
        "表示フォント",
        "選ぶとこの画面ですぐ試せます。保存するとすべての画面に反映されます",
        2,
        "select",
        "",
        "保存後",
        True,
    ),
    ("notifications.recording_started", "録画開始", "映像の書込が始まったとき", 3, "bool", "", "保存直後", True),
    (
        "notifications.recording_failed",
        "録画失敗",
        "映像を取得できずに終わったとき（手動停止などは除く）",
        3,
        "bool",
        "",
        "保存直後",
        True,
    ),
    (
        "notifications.comment_failed",
        "コメント収集失敗",
        "コメントを取得できずに終わったとき",
        3,
        "bool",
        "",
        "保存直後",
        True,
    ),
    (
        "notifications.low_disk_space",
        "容量不足",
        "録画先の空きが最低空き容量を下回ったとき。回復するまで再通知しません",
        3,
        "bool",
        "",
        "保存直後",
        True,
    ),
    ("logging.log_level", "ログレベル", "これより低いレベルのログは記録しません", 5, "select", "", "保存直後", True),
    ("server.web_port", "固定Webポート", "1024〜65535", 5, "int", "", "再起動後", False),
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
