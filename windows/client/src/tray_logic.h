// トレイの判定ロジック（Qt Core だけに依存。Widgets・ネットワーク・レジストリに触れない）。
// main.cpp のイベント処理から切り出し、tests/tray_logic_test.cpp で単体試験する。
#pragma once

#include <QJsonObject>
#include <QJsonValue>
#include <QList>
#include <QString>
#include <QStringList>

#include <optional>

namespace tray {

// /api/v1/health の応答から決まる表示と次の動作。副作用（タイマー・通知・ログ）は呼び出し側が行う。
struct HealthView {
    enum class Kind {
        Mismatch,          // 所有者不一致または準備未完了：状態を取り直す
        Recording,
        Processing,
        Monitoring,
        Unknown,           // 録画三値が取れない
    };
    Kind kind = Kind::Unknown;
    QString stateKey;           // setVisualState のキー
    QString tooltip;
    bool showRecovery = false;  // 「復旧・保守...」を出すか
    int recordingActive = -1;   // 1=録画中 0=録画なし -1=不明
    bool webReady = false;
    bool ownerOk = false;
    bool ready = false;
    bool maintenancePending = false;
    bool restartRequested = false;  // 保守の再起動要求（実行中の操作が無いときだけ呼び出し側が安全再起動する）
    bool restoreRequested = false;  // 管理画面で選ばれたDB復元の要求（停止→復元→再起動を呼び出し側が行う）
    QStringList warnings;      // Streamlink 経路の連続失敗があるサービス（表示名）
    QStringList newlyDegraded;  // 前回から新たに加わったもの（通知対象）
};

HealthView interpretHealth(const QJsonObject &health, const QString &instanceId, const QString &projectRoot,
                           bool configLoaded, const QStringList &previousWarnings);

// "tiktok" / "twitcasting" を表示名へ。未知の値と重複は捨てる。
QStringList streamlinkWarningLabels(const QJsonValue &services);

// health の notices（直近の通知）をどこまで見たか。トレイのWindows通知（要求§18.3）。
struct NoticeCursor {
    QString instanceId;  // 空なら未接触（トレイ起動直後）
    qint64 seq = -1;
};

// 今回バルーンに出す内容。count==0 なら出さない。
struct NoticeBatch {
    int count = 0;
    QString title;
    QString body;
    bool warning = false;  // 失敗・容量不足を含む
};

// cursor を進め、新しい通知をまとめる。トレイ起動直後の初回はたまっていた分を出さない。
// バックエンドが入れ替わった（instance_id が変わった）ときは、新しいインスタンスの通知をすべて出す。
NoticeBatch takeNewNotices(const QJsonValue &notices, const QString &instanceId, NoticeCursor &cursor);

// HKCU Run に登録するコマンド。
QString runCommandFor(const QString &exePath, const QString &projectRoot);

enum class RunRegistration {
    Unregistered,  // 値が無い
    Current,       // この exe とこのプロジェクトで登録済み
    PreviousPath,  // 同じプロジェクトの旧い exe パス（要再登録）
    Foreign,       // 別の対象（登録先不一致）
};

// current：レジストリの現在値、expected：runCommandFor の結果。PreviousPath の判定はパスの実在を見る。
RunRegistration classifyRunCommand(const QString &current, const QString &expected, const QString &projectRoot);

// 有限の自動再起動。index 番目の待ち秒数。上限を超えたら空。
std::optional<int> restartDelayAt(const QList<int> &delaysSec, int index);

// 自動再起動の試行回数を戻してよいか。running を観測した最初の時刻 runningSinceMs から
// stableMs 以上続けて稼働した後だけ true（起動直後に落ちる再起動を無限に続けないため）。
// runningSinceMs が負（未観測）のときは false。
bool restartBudgetRecovered(qint64 runningSinceMs, qint64 nowMs, qint64 stableMs);

}  // namespace tray
