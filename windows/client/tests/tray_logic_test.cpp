// トレイ判定ロジックの単体試験（Qt6::Test。Widgets・ネットワーク・レジストリを使わない）。
#include <QDir>
#include <QFile>
#include <QJsonArray>
#include <QJsonObject>
#include <QTemporaryDir>
#include <QtTest/QtTest>

#include "tray_logic.h"

using tray::HealthView;
using tray::RunRegistration;

class TrayLogicTest : public QObject {
    Q_OBJECT

    static QJsonObject healthy(const QString &root) {
        return QJsonObject{
            {"instance_id", "inst-1"}, {"project_root", root}, {"ready", true},
            {"recording_active", false}, {"recording_count", 0}, {"processing_active", false},
            {"stopping", false}, {"maintenance_pending", false},
        };
    }

private slots:
    void mismatchWhenOwnerDiffersOrNotReady() {
        const QString root = QStringLiteral("C:/Repo");
        auto other = healthy(root);
        other["instance_id"] = "someone-else";
        auto view = tray::interpretHealth(other, "inst-1", root, true, {});
        QCOMPARE(view.kind, HealthView::Kind::Mismatch);
        QCOMPARE(view.stateKey, QStringLiteral("error"));
        QVERIFY(view.showRecovery);
        QVERIFY(!view.ownerOk);

        auto notReady = healthy(root);
        notReady["ready"] = false;
        QCOMPARE(tray::interpretHealth(notReady, "inst-1", root, true, {}).kind, HealthView::Kind::Mismatch);
        // インスタンスIDが空（未確認）なら所有を認めない
        QCOMPARE(tray::interpretHealth(healthy(root), "", root, true, {}).kind, HealthView::Kind::Mismatch);
    }

    void projectRootComparisonIgnoresCaseAndSeparators() {
        auto body = healthy(QStringLiteral("C:\\Repo\\Sub"));
        const auto view = tray::interpretHealth(body, "inst-1", QStringLiteral("c:/repo/sub"), true, {});
        QCOMPARE(view.kind, HealthView::Kind::Monitoring);
        QVERIFY(view.ownerOk);
    }

    void recordingProcessingAndMonitoringStates() {
        const QString root = QStringLiteral("C:/Repo");
        auto rec = healthy(root);
        rec["recording_active"] = true;
        rec["recording_count"] = 2;
        auto view = tray::interpretHealth(rec, "inst-1", root, true, {});
        QCOMPARE(view.kind, HealthView::Kind::Recording);
        QCOMPARE(view.recordingActive, 1);
        QCOMPARE(view.tooltip, QStringLiteral("LiveRecorder — 録画中（2件）"));
        QVERIFY(view.webReady);

        auto proc = healthy(root);
        proc["processing_active"] = true;
        view = tray::interpretHealth(proc, "inst-1", root, true, {});
        QCOMPARE(view.kind, HealthView::Kind::Processing);
        QCOMPARE(view.recordingActive, 0);

        view = tray::interpretHealth(healthy(root), "inst-1", root, false, {});
        QCOMPARE(view.kind, HealthView::Kind::Monitoring);
        QVERIFY(!view.webReady);  // 設定を読めていない間は管理画面を開かない
    }

    void stoppingOrMissingFlagKeepsWebClosed() {
        const QString root = QStringLiteral("C:/Repo");
        auto stopping = healthy(root);
        stopping["stopping"] = true;
        QVERIFY(!tray::interpretHealth(stopping, "inst-1", root, true, {}).webReady);
        auto missing = healthy(root);
        missing.remove("stopping");  // 不明は停止中とみなす
        QVERIFY(!tray::interpretHealth(missing, "inst-1", root, true, {}).webReady);
    }

    void unknownWhenRecordingFlagIsNotBoolean() {
        const QString root = QStringLiteral("C:/Repo");
        auto body = healthy(root);
        body["recording_active"] = "yes";
        const auto view = tray::interpretHealth(body, "inst-1", root, true, {});
        QCOMPARE(view.kind, HealthView::Kind::Unknown);
        QCOMPARE(view.recordingActive, -1);
        QCOMPARE(view.tooltip, QStringLiteral("LiveRecorder — 録画状態不明"));
    }

    void restartRequestIsAFlagAndDisplayIsStillComputed() {
        const QString root = QStringLiteral("C:/Repo");
        auto body = healthy(root);
        body["maintenance_pending"] = true;
        body["maintenance_kind"] = "restart";
        const auto view = tray::interpretHealth(body, "inst-1", root, true, {});
        QVERIFY(view.restartRequested);
        QCOMPARE(view.kind, HealthView::Kind::Monitoring);  // 操作中で再起動を見送るときも表示は出す
        QVERIFY(view.showRecovery);
        body["maintenance_kind"] = "restore";
        QVERIFY(!tray::interpretHealth(body, "inst-1", root, true, {}).restartRequested);
    }

    void streamlinkWarningsDedupeAndReportOnlyNewOnes() {
        const QString root = QStringLiteral("C:/Repo");
        auto body = healthy(root);
        body["streamlink_warning_services"] = QJsonArray{"tiktok", "tiktok", "unknown", "twitcasting"};
        auto view = tray::interpretHealth(body, "inst-1", root, true, {QStringLiteral("TikTok")});
        QCOMPARE(view.warnings, (QStringList{QStringLiteral("TikTok"), QStringLiteral("ツイキャス")}));
        QCOMPARE(view.newlyDegraded, QStringList{QStringLiteral("ツイキャス")});
        QVERIFY(view.tooltip.endsWith(QStringLiteral("\n録画の連続失敗：TikTok、ツイキャス")));

        // 旧い応答（配列なし）では前回の警告を保ち、新規通知はしない
        view = tray::interpretHealth(healthy(root), "inst-1", root, true, {QStringLiteral("TikTok")});
        QCOMPARE(view.warnings, QStringList{QStringLiteral("TikTok")});
        QVERIFY(view.newlyDegraded.isEmpty());

        // 空配列で解消を反映する
        body["streamlink_warning_services"] = QJsonArray{};
        view = tray::interpretHealth(body, "inst-1", root, true, {QStringLiteral("TikTok")});
        QVERIFY(view.warnings.isEmpty());
        QVERIFY(!view.tooltip.contains(QStringLiteral("連続失敗")));
    }

    void runCommandQuotesPathsWithSpaces() {
        QCOMPARE(tray::runCommandFor(QStringLiteral("C:/Program Files/LR/LiveRecorder.exe"), QStringLiteral("C:/My Repo")),
                 QStringLiteral("\"C:\\Program Files\\LR\\LiveRecorder.exe\" --project-root \"C:\\My Repo\""));
    }

    void classifyRunRegistrations() {
        QTemporaryDir project;
        QTemporaryDir otherProject;
        QVERIFY(project.isValid() && otherProject.isValid());
        const QString expected = tray::runCommandFor(QStringLiteral("C:/New/LiveRecorder.exe"), project.path());
        QCOMPARE(tray::classifyRunCommand(QString{}, expected, project.path()), RunRegistration::Unregistered);
        QCOMPARE(tray::classifyRunCommand(expected, expected, project.path()), RunRegistration::Current);

        const QString moved = tray::runCommandFor(QStringLiteral("C:/Old/LiveRecorder.exe"), project.path());
        QCOMPARE(tray::classifyRunCommand(moved, expected, project.path()), RunRegistration::PreviousPath);

        const QString elsewhere = tray::runCommandFor(QStringLiteral("C:/Old/LiveRecorder.exe"), otherProject.path());
        QCOMPARE(tray::classifyRunCommand(elsewhere, expected, project.path()), RunRegistration::Foreign);

        const QString wrongExe = tray::runCommandFor(QStringLiteral("C:/Old/Other.exe"), project.path());
        QCOMPARE(tray::classifyRunCommand(wrongExe, expected, project.path()), RunRegistration::Foreign);

        QCOMPARE(tray::classifyRunCommand(QStringLiteral("\"C:/Old/LiveRecorder.exe\""), expected, project.path()),
                 RunRegistration::Foreign);
        // 登録先のプロジェクトが無くなっている場合は旧パスと断定しない
        const QString gone = tray::runCommandFor(QStringLiteral("C:/Old/LiveRecorder.exe"),
                                                 QDir(project.path()).filePath(QStringLiteral("missing")));
        QCOMPARE(tray::classifyRunCommand(gone, expected, project.path()), RunRegistration::Foreign);
    }

    void restartDelaysAreFinite() {
        const QList<int> delays{5, 15, 30};
        QCOMPARE(tray::restartDelayAt(delays, 0).value(), 5);
        QCOMPARE(tray::restartDelayAt(delays, 2).value(), 30);
        QVERIFY(!tray::restartDelayAt(delays, 3).has_value());
        QVERIFY(!tray::restartDelayAt(delays, -1).has_value());
    }

    void restartBudgetRecoversOnlyAfterStableRun() {
        const qint64 stable = 60000;
        QVERIFY(!tray::restartBudgetRecovered(-1, 100000, stable));      // 未観測
        QVERIFY(!tray::restartBudgetRecovered(1000, 1000, stable));      // 観測直後
        QVERIFY(!tray::restartBudgetRecovered(1000, 60999, stable));     // 安定時間の手前
        QVERIFY(tray::restartBudgetRecovered(1000, 61000, stable));      // ちょうど安定時間
        QVERIFY(tray::restartBudgetRecovered(0, 120000, stable));
    }

    // main.cpp の recoverRestartBudgetIfStable と同じ手順：障害を見つけた時点で、最後の running 観測からの稼働時間で判定する。
    void failureAfterLongRunRestartsFromIndexZeroButQuickFailuresAdvance() {
        const qint64 stable = 60000;
        int retryIndex = 2;
        qint64 runningSince = -1;
        const auto onFailure = [&](qint64 now) {
            if (tray::restartBudgetRecovered(runningSince, now, stable))
                retryIndex = 0;
            runningSince = -1;
            ++retryIndex;
        };
        runningSince = 1000;       // 再起動後に running を観測
        onFailure(1000 + 3600000); // 1時間稼働してから落ちた
        QCOMPARE(retryIndex, 1);   // 0から数え直す
        runningSince = 5000;
        onFailure(5000 + 20000);   // 20秒で落ちた
        QCOMPARE(retryIndex, 2);   // 数が進む
        runningSince = 90000;
        onFailure(90000 + 59000);  // 59秒で落ちた
        QCOMPARE(retryIndex, 3);
    }
};

QTEST_GUILESS_MAIN(TrayLogicTest)
#include "tray_logic_test.moc"
