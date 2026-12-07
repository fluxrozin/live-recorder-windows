#include "tray_logic.h"

#include <QDir>
#include <QFileInfo>
#include <QJsonArray>
#include <QProcess>

namespace tray {

NoticeBatch takeNewNotices(const QJsonValue &notices, const QString &instanceId, NoticeCursor &cursor) {
    NoticeBatch batch;
    if (!notices.isObject() || instanceId.isEmpty())
        return batch;
    const QJsonObject obj = notices.toObject();
    const qint64 seq = obj.value(QStringLiteral("seq")).toInteger(-1);
    if (seq < 0)
        return batch;
    qint64 after = cursor.seq;
    if (cursor.instanceId.isEmpty()) {
        after = seq;  // トレイ起動直後：たまっていた分は出さない
    } else if (cursor.instanceId != instanceId) {
        after = 0;  // 新しいバックエンド：最初からすべて出す
    } else if (seq < cursor.seq) {
        after = seq;  // 同じインスタンスで巻き戻った（想定外）：現在位置から
    }
    cursor.instanceId = instanceId;
    cursor.seq = seq;
    QStringList titles;
    QString lastBody;
    for (const auto &entry : obj.value(QStringLiteral("items")).toArray()) {
        const QJsonObject item = entry.toObject();
        const qint64 itemSeq = item.value(QStringLiteral("seq")).toInteger(-1);
        if (itemSeq <= after || itemSeq > seq)
            continue;
        const QString title = item.value(QStringLiteral("title")).toString().left(60);
        if (title.isEmpty())
            continue;
        titles.append(title);
        lastBody = item.value(QStringLiteral("body")).toString().left(200);
        if (item.value(QStringLiteral("kind")).toString() != QLatin1String("recording_started"))
            batch.warning = true;
    }
    batch.count = static_cast<int>(titles.size());
    if (batch.count == 1) {
        batch.title = titles.first();
        batch.body = lastBody;
    } else if (batch.count > 1) {
        batch.title = QStringLiteral("LiveRecorder の通知（%1件）").arg(batch.count);
        batch.body = titles.join(QLatin1Char('\n')).left(200);
    }
    return batch;
}

QStringList streamlinkWarningLabels(const QJsonValue &services) {
    QStringList labels;
    if (!services.isArray())
        return labels;
    for (const auto &entry : services.toArray()) {
        const QString service = entry.toString();
        const QString label = service == QLatin1String("tiktok") ? QStringLiteral("TikTok")
            : service == QLatin1String("twitcasting") ? QStringLiteral("ツイキャス") : QString{};
        if (!label.isEmpty() && !labels.contains(label))
            labels.append(label);
    }
    return labels;
}

HealthView interpretHealth(const QJsonObject &health, const QString &instanceId, const QString &projectRoot,
                           bool configLoaded, const QStringList &previousWarnings) {
    HealthView view;
    const QString reportedRoot = QDir::cleanPath(QDir::fromNativeSeparators(health.value("project_root").toString()));
    view.ownerOk = !instanceId.isEmpty() && health.value("instance_id").toString() == instanceId
        && reportedRoot.compare(QDir::cleanPath(projectRoot), Qt::CaseInsensitive) == 0;
    view.ready = health.value("ready").toBool();
    if (!view.ownerOk || !view.ready) {
        view.kind = HealthView::Kind::Mismatch;
        view.stateKey = QStringLiteral("error");
        view.tooltip = QStringLiteral("LiveRecorder — 対象不一致または準備未完了");
        view.showRecovery = true;
        return view;
    }
    view.maintenancePending = health.value("maintenance_pending").toBool(false);
    view.restartRequested = view.maintenancePending
        && health.value("maintenance_kind").toString() == QLatin1String("restart");
    view.restoreRequested = view.maintenancePending
        && health.value("maintenance_kind").toString() == QLatin1String("restore");
    if (!health.value("recording_active").isBool()) {
        view.kind = HealthView::Kind::Unknown;
        view.stateKey = QStringLiteral("error");
        view.tooltip = QStringLiteral("LiveRecorder — 録画状態不明");
        view.showRecovery = true;
        return view;
    }
    view.webReady = configLoaded && !health.value("stopping").toBool(true);
    const QJsonValue warnings = health.value("streamlink_warning_services");
    // 配列が無い旧い応答では、前回の警告を保持する（消えたと誤認しない）。
    view.warnings = warnings.isArray() ? streamlinkWarningLabels(warnings) : previousWarnings;
    if (warnings.isArray()) {
        for (const auto &label : view.warnings) {
            if (!previousWarnings.contains(label))
                view.newlyDegraded.append(label);
        }
    }
    const QString warningTip = view.warnings.isEmpty() ? QString{}
        : QStringLiteral("\n録画の連続失敗：%1").arg(view.warnings.join(QStringLiteral("、")));
    view.showRecovery = view.maintenancePending;
    if (health.value("recording_active").toBool()) {
        view.kind = HealthView::Kind::Recording;
        view.recordingActive = 1;
        view.stateKey = QStringLiteral("recording");
        view.tooltip = QStringLiteral("LiveRecorder — 録画中（%1件）").arg(health.value("recording_count").toInt(0)) + warningTip;
    } else if (health.value("processing_active").toBool()) {
        view.kind = HealthView::Kind::Processing;
        view.recordingActive = 0;
        view.stateKey = QStringLiteral("processing");
        view.tooltip = QStringLiteral("LiveRecorder — 字幕後処理中") + warningTip;
    } else {
        view.kind = HealthView::Kind::Monitoring;
        view.recordingActive = 0;
        view.stateKey = QStringLiteral("monitoring");
        view.tooltip = QStringLiteral("LiveRecorder — 待機中／監視中") + warningTip;
    }
    return view;
}

QString runCommandFor(const QString &exePath, const QString &projectRoot) {
    return QStringLiteral("\"%1\" --project-root \"%2\"")
        .arg(QDir::toNativeSeparators(exePath), QDir::toNativeSeparators(projectRoot));
}

RunRegistration classifyRunCommand(const QString &current, const QString &expected, const QString &projectRoot) {
    if (current.isEmpty())
        return RunRegistration::Unregistered;
    if (current == expected)
        return RunRegistration::Current;
    const auto parts = QProcess::splitCommand(current);
    if (parts.size() != 3 || parts[1] != QLatin1String("--project-root"))
        return RunRegistration::Foreign;
    const QFileInfo exe(QDir::fromNativeSeparators(parts[0]));
    const QFileInfo root(QDir::fromNativeSeparators(parts[2]));
    const QString registeredRoot = root.canonicalFilePath();
    const bool previous = exe.isAbsolute() && root.isAbsolute()
        && exe.fileName().compare(QStringLiteral("LiveRecorder.exe"), Qt::CaseInsensitive) == 0
        && !registeredRoot.isEmpty()
        && registeredRoot.compare(QFileInfo(projectRoot).canonicalFilePath(), Qt::CaseInsensitive) == 0;
    return previous ? RunRegistration::PreviousPath : RunRegistration::Foreign;
}

std::optional<int> restartDelayAt(const QList<int> &delaysSec, int index) {
    if (index < 0 || index >= delaysSec.size())
        return std::nullopt;
    return delaysSec[index];
}

bool restartBudgetRecovered(qint64 runningSinceMs, qint64 nowMs, qint64 stableMs) {
    return runningSinceMs >= 0 && nowMs - runningSinceMs >= stableMs;
}

}  // namespace tray
