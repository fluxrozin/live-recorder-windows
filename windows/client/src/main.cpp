// LiveRecorder — 独立 C++20 / Qt 6 Widgets トレイクライアント（要求§15.4・設計§15.11・UI§17）
// 所有・設定検証・DB・保守判断は Python 共通CLIへ一元化し、Qtは表示・操作・非同期CLI/health・HKCU Runを担当する。

#include <QAbstractNativeEventFilter>
#include <QAction>
#include <QApplication>
#include <QSessionManager>
#include <QCommandLineParser>
#include <QCryptographicHash>
#include <QDateTime>
#include <QUuid>
#include <QDesktopServices>
#include <QDialog>
#include <QDialogButtonBox>
#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QFormLayout>
#include <QIcon>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLineEdit>
#include <QMenu>
#include <QMessageBox>
#include <QPushButton>
#include <QNetworkAccessManager>
#include <QNetworkProxy>
#include <QNetworkReply>
#include <QNetworkRequest>
#include <QProcess>
#include <QProcessEnvironment>
#include <QSettings>
#include <QSystemTrayIcon>
#include <QTextStream>
#include <QTimer>
#include <QUrl>
#include <QWidget>

#include <functional>
#include <memory>
#include <optional>

#include "tray_logic.h"

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#endif

namespace {

class SessionEndFilter : public QAbstractNativeEventFilter {
public:
    explicit SessionEndFilter(std::function<void(bool)> onEnd) : onEnd_(std::move(onEnd)) {}

    bool nativeEventFilter(const QByteArray &eventType, void *message, qintptr *) override {
#ifdef _WIN32
        if (message && (eventType == "windows_generic_MSG" || eventType == "windows_dispatcher_MSG")) {
            const auto *msg = static_cast<MSG *>(message);
            if (msg->message == WM_ENDSESSION && onEnd_)
                onEnd_(msg->wParam != FALSE);
        }
#else
        Q_UNUSED(eventType);
        Q_UNUSED(message);
#endif
        return false;
    }

private:
    std::function<void(bool)> onEnd_;
};

constexpr const char *kRunRegPath = R"(HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Run)";
constexpr const char *kRunValueName = "LiveRecorderWindowsTray";
constexpr int kBootstrapTimeoutMs = 15000;
constexpr int kMaxRunCmdChars = 260;
QString controlDirFor(const QString &projectRoot) {
    if (QFileInfo::exists(QDir(projectRoot).filePath(".local-checks/dedicated.json")))
        return QDir(projectRoot).filePath(".local-checks");
    const QString local = qEnvironmentVariable("LOCALAPPDATA");
    if (local.isEmpty())
        return {};
    const QString control = QDir(QDir(local).filePath("live-recorder-windows")).filePath("control");
    const QString legacy = QDir(local).filePath("live-recorder-windows-shared");
    if (!QFileInfo::exists(QDir(control).filePath("owner.json")) && QFileInfo::exists(QDir(legacy).filePath("owner.json")))
        return legacy;
    return control;
}

void writeOwnedStopFiles(const QString &projectRoot, const QString &instanceId) {
    const QString control = controlDirFor(projectRoot);
    if (control.isEmpty() || instanceId.isEmpty())
        return;
    QFile owner(QDir(control).filePath("owner.json"));
    if (!owner.open(QIODevice::ReadOnly))
        return;
    const QJsonObject recorded = QJsonDocument::fromJson(owner.readAll()).object();
    const QString ownerRoot = QDir::cleanPath(QDir::fromNativeSeparators(recorded.value("project_root").toString()));
    const QString current = QDir::cleanPath(QDir::fromNativeSeparators(projectRoot));
    if (ownerRoot.isEmpty() || ownerRoot.compare(current, Qt::CaseInsensitive) != 0)
        return;
    // 同じフォルダの一時ファイルへ全量を書いてから、非上書きで目的名へ置く（空・書きかけを見せない）。
    const auto writeIfAbsent = [](const QString &path, const QJsonObject &body) {
        if (QFileInfo::exists(path))
            return;
        const QString temporary = path + QStringLiteral(".") + QUuid::createUuid().toString(QUuid::Id128).left(12)
                                  + QStringLiteral(".tmp");
        {
            QFile file(temporary);
            if (!file.open(QIODevice::WriteOnly | QIODevice::NewOnly))
                return;
            const QByteArray bytes = QJsonDocument(body).toJson(QJsonDocument::Compact);
            if (file.write(bytes) != bytes.size() || !file.flush()) {
                file.close();
                QFile::remove(temporary);
                return;
            }
        }
        // QFile::rename は既存の目的名があると失敗する（上書きしない）。
        if (!QFile::rename(temporary, path))
            QFile::remove(temporary);
    };
    writeIfAbsent(QDir(control).filePath("stop-intent.json"), {{"instance_id", instanceId}, {"intent", "session_stop"}});
    writeIfAbsent(QDir(control).filePath("stop.json"), {{"instance_id", instanceId}});
}

void hideCliWindow(QProcess &process) {
#ifdef _WIN32
    process.setCreateProcessArgumentsModifier([](QProcess::CreateProcessArguments *args) {
        args->flags |= CREATE_NO_WINDOW;
        args->startupInfo->dwFlags |= STARTF_USESHOWWINDOW;
        args->startupInfo->wShowWindow = SW_HIDE;
    });
#endif
}

QString resolveProjectRoot(const QString &explicitRoot) {
    if (!explicitRoot.isEmpty())
        return QDir::cleanPath(QDir::fromNativeSeparators(explicitRoot));
    // Default: windows/client/build/run/LiveRecorder.exe -> repo root (4 levels up)
    QDir dir(QCoreApplication::applicationDirPath());
    for (int i = 0; i < 4; ++i)
        dir.cdUp();
    return QDir::cleanPath(dir.absolutePath());
}

QString resolvePythonCli(const QString &projectRoot, const QString &explicitCli) {
    if (!explicitCli.isEmpty() && QFileInfo::exists(explicitCli))
        return QDir::toNativeSeparators(QDir::cleanPath(QDir::fromNativeSeparators(explicitCli)));
    const QString projectCli = QDir(projectRoot).filePath(".venv/Scripts/live-recorder.exe");
    if (QFileInfo::exists(projectCli))
        return QDir::toNativeSeparators(projectCli);
    // Fallback to the build-origin repository venv when targeting a dedicated project-root.
    QDir buildRepo(QCoreApplication::applicationDirPath());
    for (int i = 0; i < 4; ++i)
        buildRepo.cdUp();
    const QString buildCli = buildRepo.filePath(".venv/Scripts/live-recorder.exe");
    if (QFileInfo::exists(buildCli))
        return QDir::toNativeSeparators(buildCli);
    return {};
}

QString expandWindowsEnv(const QString &raw) {
    QString out = raw;
    const QString localAppData = qEnvironmentVariable("LOCALAPPDATA");
    if (!localAppData.isEmpty())
        out.replace("%LOCALAPPDATA%", localAppData, Qt::CaseInsensitive);
    const QString userProfile = qEnvironmentVariable("USERPROFILE");
    if (!userProfile.isEmpty())
        out.replace("%USERPROFILE%", userProfile, Qt::CaseInsensitive);
    return QDir::cleanPath(QDir::fromNativeSeparators(out));
}

QString defaultStateDirFor(const QString &projectRoot) {
    if (QFileInfo::exists(QDir(projectRoot).filePath(".local-checks/dedicated.json")))
        return QDir(projectRoot).filePath("state");
    const QString local = qEnvironmentVariable("LOCALAPPDATA");
    if (!local.isEmpty())
        return QDir(local).filePath("live-recorder-windows/state");
    return {};
}

#ifdef _WIN32
bool isProcessAlive(qint64 pid) {
    if (pid <= 0)
        return false;
    HANDLE handle = OpenProcess(SYNCHRONIZE, FALSE, static_cast<DWORD>(pid));
    if (!handle)
        return false;
    const DWORD waitResult = WaitForSingleObject(handle, 0);
    CloseHandle(handle);
    return waitResult == WAIT_TIMEOUT;
}

class SingleInstanceMutex {
public:
    explicit SingleInstanceMutex(const QString &projectRoot) {
        const auto hash = QCryptographicHash::hash(projectRoot.toLower().toUtf8(), QCryptographicHash::Sha256).toHex().left(16);
        const QString name = QStringLiteral("Local\\LiveRecorderWindows.Tray.%1").arg(QString::fromLatin1(hash));
        handle_ = CreateMutexW(nullptr, FALSE, reinterpret_cast<LPCWSTR>(name.utf16()));
        alreadyRunning_ = (handle_ != nullptr && GetLastError() == ERROR_ALREADY_EXISTS);
    }
    ~SingleInstanceMutex() {
        if (handle_)
            CloseHandle(handle_);
    }
    bool alreadyRunning() const { return alreadyRunning_; }
private:
    HANDLE handle_ = nullptr;
    bool alreadyRunning_ = false;
};
#endif

class TrayController : public QObject {
    Q_OBJECT
public:
    TrayController(const QString &projectRoot, const QString &cliPath, bool selfTest, QObject *parent = nullptr)
        : QObject(parent), projectRoot_(projectRoot), cliPath_(cliPath), selfTest_(selfTest) {
        network_.setProxy(QNetworkProxy::NoProxy);

        icons_["monitoring"] = QIcon(":/icons/monitoring.ico");
        icons_["recording"] = QIcon(":/icons/recording.ico");
        icons_["stopped"] = QIcon(":/icons/stopped.ico");
        icons_["transition"] = QIcon(":/icons/transition.ico");
        icons_["processing"] = QIcon(":/icons/processing.ico");
        icons_["error"] = QIcon(":/icons/error.ico");

        // UI§17.1: 日本語ネイティブメニュー6項目＋区切り線＋条件付き「復旧・保守」
        anchor_ = new QWidget;
        anchor_->setWindowFlag(Qt::Tool);
        anchor_->setWindowTitle(QStringLiteral("LiveRecorder"));
        (void)anchor_->winId();
        menu_ = new QMenu(anchor_);

        actStart_ = menu_->addAction(QStringLiteral("起動"));
        actStop_ = menu_->addAction(QStringLiteral("停止"));
        actRestart_ = menu_->addAction(QStringLiteral("再起動"));
        menu_->addSeparator();
        actOpenWeb_ = menu_->addAction(QStringLiteral("管理画面を開く"));
        menu_->addSeparator();
        actAutoStart_ = menu_->addAction(QStringLiteral("Windowsサインイン時に自動起動"));
        actAutoStart_->setCheckable(true);
        menu_->addSeparator();
        actRecovery_ = menu_->addAction(QStringLiteral("復旧・保守..."));
        actRecovery_->setVisible(false);
        actStopQuit_ = menu_->addAction(QStringLiteral("停止して終了"));
        actTrayQuit_ = menu_->addAction(QStringLiteral("トレイを終了"));
        actTrayQuit_->setVisible(false);

        connect(actStart_, &QAction::triggered, this, &TrayController::onStart);
        connect(actStop_, &QAction::triggered, this, [this] { onStop(false, false); });
        connect(actRestart_, &QAction::triggered, this, [this] { onStop(true, false); });
        connect(actOpenWeb_, &QAction::triggered, this, &TrayController::onOpenWeb);
        connect(actAutoStart_, &QAction::triggered, this, &TrayController::onToggleAutoStart);
        connect(actRecovery_, &QAction::triggered, this, &TrayController::onRecoveryDialog);
        connect(actStopQuit_, &QAction::triggered, this, [this] { onStop(false, true); });
        connect(actTrayQuit_, &QAction::triggered, this, [this] {
            if (configLoaded_ || operationInFlight_)
                return;
            if (!confirmDialog(QStringLiteral("トレイを終了"),
                    QStringLiteral("設定を確認できないため、録画の安全停止は行いません。トレイだけを終了しますか？")))
                return;
            logLine(QStringLiteral("tray exit without a loaded config"));
            QCoreApplication::quit();
        });
        connect(menu_, &QMenu::aboutToShow, this, &TrayController::refreshAutoStartCheck);

        tray_.setContextMenu(menu_);
        setVisualState("transition", QStringLiteral("LiveRecorder — 起動状態を確認中"));
        connect(&tray_, &QSystemTrayIcon::activated, this, [this](QSystemTrayIcon::ActivationReason reason) {
            if (reason == QSystemTrayIcon::DoubleClick)
                onOpenWeb();
        });
        // 通知（バルーン）を押したら管理画面を開く。
        connect(&tray_, &QSystemTrayIcon::messageClicked, this, [this]() { onOpenWeb(); });

        pollTimer_.setSingleShot(false);
        connect(&pollTimer_, &QTimer::timeout, this, &TrayController::pollHealth);
        statusSyncTimer_.setSingleShot(true);
        connect(&statusSyncTimer_, &QTimer::timeout, this, &TrayController::onStatusSyncTimer);
        retryTimer_.setSingleShot(true);
        connect(&retryTimer_, &QTimer::timeout, this, &TrayController::onRetryTimer);

        refreshAutoStartCheck();
        if (!selfTest_)
            tray_.show();

        logLine(QStringLiteral("tray initialized project_root=%1").arg(projectRoot_));
        connect(qApp, &QGuiApplication::commitDataRequest, this, [this](QSessionManager &) {
            requestSessionStop();
        });
        sessionEndFilter_ = std::make_unique<SessionEndFilter>([this](bool ending) { finishSessionEnd(ending); });
        qApp->installNativeEventFilter(sessionEndFilter_.get());
        bootstrapConfig();
    }

    ~TrayController() override {
        if (sessionEndFilter_ && qApp)
            qApp->removeNativeEventFilter(sessionEndFilter_.get());
        delete anchor_;
    }

private:
    bool isStateDirOwned(const QString &baseState) const {
        if (baseState.isEmpty())
            return false;
        const QString statePath = QDir::cleanPath(QDir::fromNativeSeparators(baseState));
        const auto samePath = [](const QString &actual, const QString &expected) {
            return !actual.isEmpty() && !expected.isEmpty()
                && QDir::cleanPath(QDir::fromNativeSeparators(actual)).compare(
                    QDir::cleanPath(QDir::fromNativeSeparators(expected)), Qt::CaseInsensitive) == 0;
        };
        const QString markerPath = QDir(statePath).filePath(".live-recorder-owner.json");
        if (!samePath(QFileInfo(statePath).canonicalFilePath(), statePath)
            || !samePath(QFileInfo(markerPath).canonicalFilePath(), markerPath))
            return false;
        QFile marker(markerPath);
        if (!marker.open(QIODevice::ReadOnly) || marker.size() > 8192)
            return false;
        const auto owner = QJsonDocument::fromJson(marker.readAll()).object();
        return owner.size() == 2
            && samePath(owner.value("project_root").toString(), projectRoot_)
            && samePath(owner.value("path").toString(), statePath);
    }

    void flushPendingLogs() {
        if (selfTest_ || pendingLogs_.isEmpty())
            return;
        const QString baseState = stateDir_.isEmpty() ? defaultStateDirFor(projectRoot_) : stateDir_;
        if (!isStateDirOwned(baseState))
            return;
        const QString logDir = QDir(baseState).filePath("logs");
        if (!QDir().mkpath(logDir))
            return;
        if (QFileInfo(logDir).canonicalFilePath().compare(
                QDir::cleanPath(QDir::fromNativeSeparators(logDir)), Qt::CaseInsensitive) != 0)
            return;
        const QString logPath = QDir(logDir).filePath("tray.log");
        QFileInfo info(logPath);
        if (info.isSymLink() || (info.exists() && info.canonicalFilePath().compare(
                QDir::cleanPath(QDir::fromNativeSeparators(logPath)), Qt::CaseInsensitive) != 0))
            return;
        if (info.exists() && info.size() >= 1024 * 1024) {
            const QString rotated = logPath + ".1";
            QFile::remove(rotated);
            QFile::rename(logPath, rotated);
        }
        QFile file(logPath);
        if (file.open(QIODevice::Append | QIODevice::Text)) {
            QTextStream out(&file);
            for (const QString &line : pendingLogs_)
                out << line << "\n";
            pendingLogs_.clear();
        }
    }

    void logLine(const QString &msg) {
        if (selfTest_)
            return;
        const QString line = QStringLiteral("%1 [tray] %2")
            .arg(QDateTime::currentDateTimeUtc().toString(Qt::ISODate), msg);
        pendingLogs_.append(line);
        while (pendingLogs_.size() > 200)
            pendingLogs_.removeFirst();
        flushPendingLogs();
    }

    QString expectedRunCommand() const {
        return tray::runCommandFor(QCoreApplication::applicationFilePath(), projectRoot_);
    }

    bool isPreviousRunCommand(const QString &command) const {
        return tray::classifyRunCommand(command, expectedRunCommand(), projectRoot_) == tray::RunRegistration::PreviousPath;
    }

    void refreshAutoStartCheck() {
        QSettings reg(QString::fromLatin1(kRunRegPath), QSettings::NativeFormat);
        const QString current = reg.value(QString::fromLatin1(kRunValueName)).toString();
        const bool matches = !current.isEmpty() && current == expectedRunCommand();
        QString text = QStringLiteral("Windowsサインイン時に自動起動");
        if (!matches && !current.isEmpty())
            text += isPreviousRunCommand(current) ? QStringLiteral("（旧パス・要再登録）") : QStringLiteral("（登録先不一致）");
        actAutoStart_->setText(text);
        actAutoStart_->setChecked(matches);
    }

    void onToggleAutoStart(bool checked) {
        QSettings reg(QString::fromLatin1(kRunRegPath), QSettings::NativeFormat);
        const QString current = reg.value(QString::fromLatin1(kRunValueName)).toString();
        const QString expected = expectedRunCommand();
        if (!current.isEmpty() && current != expected) {
            if (!checked || !isPreviousRunCommand(current)) {
                QMessageBox::warning(nullptr, QStringLiteral("自動起動の登録が一致しません"),
                    QStringLiteral("このプロジェクトの LiveRecorder の旧登録と確認できません。現在の登録先を確認してください。"));
                refreshAutoStartCheck();
                return;
            }
            if (!confirmDialog(QStringLiteral("自動起動を再登録"),
                    QStringLiteral("このプロジェクトの起動ファイルの場所が変わりました。現在の場所で再登録しますか？"))) {
                refreshAutoStartCheck();
                return;
            }
            reg.sync();
            if (reg.value(QString::fromLatin1(kRunValueName)).toString() != current) {
                QMessageBox::warning(nullptr, QStringLiteral("登録が変更されました"), QStringLiteral("現在の登録先を確認してから、もう一度操作してください。"));
                refreshAutoStartCheck();
                return;
            }
        }
        if (checked) {
            const QString cmd = expected;
            if (cmd.size() > kMaxRunCmdChars) {
                actAutoStart_->setChecked(false);
                QMessageBox::warning(nullptr, QStringLiteral("自動起動を登録できません"),
                    QStringLiteral("実行コマンドが %1 文字を超えるため登録できません。短いパスへ配置して再試行してください。").arg(kMaxRunCmdChars));
                return;
            }
            reg.setValue(QString::fromLatin1(kRunValueName), cmd);
            reg.sync();
            if (reg.status() == QSettings::NoError)
                logLine(QStringLiteral("HKCU Run registered"));
        } else {
            reg.remove(QString::fromLatin1(kRunValueName));
            reg.sync();
            if (reg.status() == QSettings::NoError)
                logLine(QStringLiteral("HKCU Run removed"));
        }
        if (reg.status() != QSettings::NoError)
            QMessageBox::warning(nullptr, QStringLiteral("自動起動設定を変更できません"), QStringLiteral("Windows の自動起動設定への書き込みに失敗しました。"));
        refreshAutoStartCheck();
    }

    enum class StatusRefreshReason {
        Normal,
        HealthFailure,
        BackgroundSync,
    };

    void scheduleStatusSync() {
        if (selfTest_ || !configLoaded_ || operationInFlight_ || retryTimer_.isActive())
            return;
        statusSyncTimer_.start(pollIntervalMs_);
    }

    void onStatusSyncTimer() {
        if (selfTest_ || !configLoaded_ || operationInFlight_ || retryTimer_.isActive())
            return;
        refreshStatus(StatusRefreshReason::BackgroundSync);
    }

    void setVisualState(const QString &stateKey, const QString &tooltip, bool showRecovery = false) {
        if (stateKey != currentVisualState_) {
            logLine(QStringLiteral("visual state %1 -> %2").arg(currentVisualState_, stateKey));
            currentVisualState_ = stateKey;
        }
        tray_.setIcon(icons_.value(stateKey, icons_["error"]));
        tray_.setToolTip(tooltip);
        actRecovery_->setVisible(showRecovery);
        const bool busy = operationInFlight_;
        actStart_->setEnabled(!busy && (stateKey == "stopped" || stateKey == "error") && (configLoaded_ || uninitializedTarget_));
        actStop_->setEnabled(!busy && configLoaded_ && (stateKey == "monitoring" || stateKey == "recording" || stateKey == "processing" || stateKey == "transition"));
        actRestart_->setEnabled(!busy && configLoaded_ && stateKey != "error");
        actOpenWeb_->setEnabled(!busy && webReady_ && !backendUrl_.isEmpty() && !openWebRequested_);
        actStopQuit_->setEnabled(!busy && configLoaded_);
        actTrayQuit_->setVisible(!configLoaded_);
        actTrayQuit_->setEnabled(!busy && !configLoaded_);
    }

    void runCli(const QStringList &args, std::optional<int> timeoutMs, std::function<void(int, const QByteArray &, const QByteArray &, bool)> callback) {
        if (cliPath_.isEmpty()) {
            callback(-1, {}, "Python CLI (.venv/Scripts/live-recorder.exe) not found", false);
            return;
        }
        struct ProcState {
            QByteArray out;
            QByteArray err;
            bool timedOut = false;
            bool settled = false;
            QProcess *proc = nullptr;
            QTimer *timer = nullptr;
        };
        auto *proc = new QProcess(this);
        auto *timer = new QTimer(proc);
        timer->setSingleShot(true);
        auto state = std::make_shared<ProcState>();
        state->proc = proc;
        state->timer = timer;

        auto settle = [state, callback = std::move(callback)](int code, const QByteArray &out, const QByteArray &err, bool timedOut) {
            if (state->settled)
                return;
            state->settled = true;
            state->timer->stop();
            state->proc->disconnect();
            state->proc->deleteLater();
            callback(code, out, err, timedOut);
        };

        connect(proc, &QProcess::readyReadStandardOutput, this, [state, proc] {
            state->out += proc->readAllStandardOutput();
        });
        connect(proc, &QProcess::readyReadStandardError, this, [state, proc] {
            state->err += proc->readAllStandardError();
        });
        connect(timer, &QTimer::timeout, proc, [state, proc] {
            if (state->settled)
                return;
            state->timedOut = true;
            if (proc->state() != QProcess::NotRunning)
                proc->kill();
        });
        connect(proc, &QProcess::finished, this, [state, proc, settle](int code, QProcess::ExitStatus) {
            state->out += proc->readAllStandardOutput();
            state->err += proc->readAllStandardError();
            settle(code, state->out, state->err, state->timedOut);
        });
        connect(proc, &QProcess::errorOccurred, this, [state, settle](QProcess::ProcessError error) {
            if (error == QProcess::FailedToStart && !state->settled)
                settle(-1, {}, "CLI start failed", false);
        });
        QStringList fullArgs = {"--project-root", projectRoot_};
        fullArgs.append(args);
        QProcessEnvironment env = QProcessEnvironment::systemEnvironment();
        env.insert(QStringLiteral("PYTHONUTF8"), QStringLiteral("1"));
        env.insert(QStringLiteral("PYTHONIOENCODING"), QStringLiteral("utf-8"));
        proc->setProcessEnvironment(env);
        proc->setWorkingDirectory(projectRoot_);
        proc->setStandardInputFile(QProcess::nullDevice());
        hideCliWindow(*proc);
        if (timeoutMs)
            timer->start(*timeoutMs);
        proc->start(cliPath_, fullArgs);
    }

    void bootstrapConfig() {
        // 死んだセッション終了・強制終了の実行情報があると、最初の設定読取が失敗する。一度だけ外してから読む。
        if (initialLaunch_ && !selfTest_ && !runtimeReleased_) {
            runtimeReleased_ = true;
            runCli({"recovery", "release-dead-runtime", "--confirm"}, kBootstrapTimeoutMs,
                [this](int, const QByteArray &, const QByteArray &, bool) {
                    loadEffectiveConfig();
                });
            return;
        }
        loadEffectiveConfig();
    }

    void loadEffectiveConfig() {
        runCli({"config", "show", "--effective", "--json"}, kBootstrapTimeoutMs,
            [this](int code, const QByteArray &out, const QByteArray &err, bool timedOut) {
                const auto doc = QJsonDocument::fromJson(out).object();
                const auto eff = doc.value("effective").toObject();
                if (code == 0 && !timedOut && initialLaunch_ && doc.value("state").toString() == "uninitialized") {
                    if (selfTest_) {
                        refreshStatus();
                    } else {
                        uninitializedTarget_ = true;
                        initialLaunch_ = false;
                        onStart(false);
                    }
                    return;
                }
                if (code == 0 && !timedOut && !eff.isEmpty()) {
                    const auto trayObj = eff.value("tray").toObject();
                    const auto adv = trayObj.value("advanced").toObject();
                    const auto rt = eff.value("runtime").toObject();
                    const auto pathsObj = eff.value("paths").toObject();
                    const QString rawStateDir = pathsObj.value("state_dir").toString();
                    if (!rawStateDir.isEmpty())
                        stateDir_ = expandWindowsEnv(rawStateDir);
                    pollIntervalMs_ = qMax(1000, adv.value("status_poll_interval_seconds").toInt(5) * 1000);
                    cliTimeoutMs_ = qMax(2000, adv.value("cli_timeout_seconds").toInt(10) * 1000);
                    healthTimeoutMs_ = qMax(1000, adv.value("health_timeout_seconds").toInt(3) * 1000);
                    shutdownTimeoutMs_ = qMax(5000, (rt.value("shutdown_timeout_seconds").toInt(30) + adv.value("shutdown_reply_grace_seconds").toInt(5)) * 1000);
                    restartDelaysSec_.clear();
                    for (const auto &v : trayObj.value("restart_delays_seconds").toArray())
                        restartDelaysSec_.append(v.toInt(5));
                    configLoaded_ = true;
                    logLine(QStringLiteral("effective config loaded poll=%1ms").arg(pollIntervalMs_));
                    if (pollTimer_.isActive())
                        pollTimer_.start(pollIntervalMs_);
                } else {
                    configLoaded_ = false;
                    webReady_ = false;
                    logLine(QStringLiteral("effective config unavailable code=%1 err=%2").arg(code).arg(QString::fromUtf8(err).left(160)));
                    if (initialLaunch_ && !selfTest_) {
                        runCli({"recovery", "inspect", "--json"}, kBootstrapTimeoutMs,
                            [this](int inspectCode, const QByteArray &inspectOut, const QByteArray &, bool inspectTimedOut) {
                                const auto inspected = QJsonDocument::fromJson(inspectOut).object();
                                if (inspectCode == 0 && !inspectTimedOut
                                    && inspected.value("reason").toString() == QLatin1String("uninitialized")) {
                                    uninitializedTarget_ = true;
                                    initialLaunch_ = false;
                                    onStart(false);
                                    return;
                                }
                                setVisualState("error", QStringLiteral("LiveRecorder — 設定または対象の読取に失敗（復旧・保守を確認）"), true);
                            });
                        return;
                    }
                    setVisualState("error", QStringLiteral("LiveRecorder — 設定または対象の読取に失敗（復旧・保守を確認）"), true);
                }
                if (configLoaded_)
                    refreshStatus();
            });
    }

    void refreshStatus(StatusRefreshReason reason = StatusRefreshReason::Normal) {
        if (operationInFlight_)
            return;
        statusSyncTimer_.stop();
        const quint64 gen = ++generation_;
        const QString prevInstanceId = instanceId_;
        const QString prevBackendUrl = backendUrl_;
        if (reason != StatusRefreshReason::BackgroundSync) {
            openWebRequested_ = false;
            webReady_ = false;
            actOpenWeb_->setEnabled(false);
        }
        runCli({"status", "--json"}, cliTimeoutMs_, [this, gen, reason, prevInstanceId, prevBackendUrl](int code, const QByteArray &out, const QByteArray &, bool timedOut) {
            if (gen != generation_ || operationInFlight_)
                return;
            const auto st = QJsonDocument::fromJson(out).object();
            const QString state = st.value("state").toString("unknown");
            const bool restartAllowed = st.value("restart_allowed").toBool(false);
            const bool maintPending = st.value("maintenance_pending").toBool(false);
            const QString maintKind = st.value("maintenance_kind").toString();
            if (selfTest_) {
                const bool iconsOk = !icons_["monitoring"].isNull() && !icons_["recording"].isNull()
                    && !icons_["stopped"].isNull() && !icons_["transition"].isNull()
                    && !icons_["processing"].isNull() && !icons_["error"].isNull();
                QTextStream(stdout) << QJsonDocument(QJsonObject{
                    {"self_test", true}, {"icons_loaded", iconsOk}, {"config_loaded", configLoaded_},
                    {"backend_state", state}, {"cli_code", code}, {"timed_out", timedOut}
                }).toJson(QJsonDocument::Compact) << "\n";
                QCoreApplication::exit(iconsOk && !timedOut ? 0 : 1);
                return;
            }
            maintenanceMode_ = maintPending;
            if (timedOut || state == "conflict" || state == "unknown") {
                initialLaunch_ = false;
                const bool wasRunning = !instanceId_.isEmpty();
                instanceId_.clear();
                backendUrl_.clear();
                recordingActive_ = -1;
                pollTimer_.stop();
                recoverRestartBudgetIfStable();
                const bool budgetExhausted = retryIndex_ >= restartDelaysSec_.size();
                if (currentVisualState_ != QLatin1String("error")) {
                    logLine(QStringLiteral("status error state=%1 code=%2 timed_out=%3 restart_allowed=%4")
                        .arg(state).arg(code).arg(timedOut).arg(restartAllowed));
                }
                if (!(reason == StatusRefreshReason::BackgroundSync && budgetExhausted && restartAllowed))
                    setVisualState("error", QStringLiteral("LiveRecorder — 状態不明または競合"), true);
                if ((wasRunning || restartAllowed) && restartAllowed && !manualStopExpected_ && !maintenanceMode_) {
                    if (reason == StatusRefreshReason::BackgroundSync && budgetExhausted) {
                        scheduleStatusSync();
                    } else {
                        scheduleFiniteRestart();
                    }
                } else {
                    scheduleStatusSync();
                }
                return;
            }
            if (state == "stopped" || state == "uninitialized") {
                const bool wasRunning = !instanceId_.isEmpty();
                const bool shouldAutoStart = initialLaunch_ && state == "stopped" && !maintPending && !manualStopExpected_;
                initialLaunch_ = false;
                instanceId_.clear();
                lastOwnedInstanceId_.clear();
                backendUrl_.clear();
                recordingActive_ = -1;
                pollTimer_.stop();
                if (!(reason == StatusRefreshReason::BackgroundSync && startFailed_)) {
                    startFailed_ = false;
                    setVisualState("stopped", QStringLiteral("LiveRecorder — 停止済み"), state == "uninitialized" || maintPending);
                }
                if (shouldAutoStart) {
                    logLine(QStringLiteral("initial launch on stopped backend; auto-starting"));
                    onStart(false);
                    return;
                }
                if (maintPending && maintKind == "restore") {
                    // 停止中に残った復元要求は、ここで実行する（起動はしない：止めたのは利用者のため）
                    executeStagedRestore(false);
                    if (operationInFlight_)
                        return;
                }
                if (wasRunning && restartAllowed && !manualStopExpected_ && !maintenanceMode_) {
                    scheduleFiniteRestart();
                    return;
                }
                scheduleStatusSync();
                return;
            }
            if (state == "starting" || state == "stopping") {
                initialLaunch_ = false;
                startFailed_ = false;
                pollTimer_.stop();
                setVisualState("transition",
                    state == "starting" ? QStringLiteral("LiveRecorder — 起動中") : QStringLiteral("LiveRecorder — 停止処理中"),
                    maintPending);
                QTimer::singleShot(1000, this, [this, gen] {
                    if (gen == generation_ && !operationInFlight_)
                        refreshStatus(StatusRefreshReason::Normal);
                });
                return;
            }
            if (state == "running") {
                initialLaunch_ = false;
                startFailed_ = false;
                const QString newInstanceId = st.value("instance_id").toString();
                const QString newUrl = st.value("url").toString();
                const bool instanceChanged = newInstanceId != prevInstanceId || newUrl != prevBackendUrl;
                instanceId_ = newInstanceId;
                lastOwnedInstanceId_ = instanceId_;
                backendUrl_ = newUrl;
                // 起動直後に落ちる再起動を無限に続けないよう、一定時間続けて稼働した後だけ回数を戻す。
                if (runningSinceMs_ < 0 || instanceChanged)
                    runningSinceMs_ = QDateTime::currentMSecsSinceEpoch();
                if (tray::restartBudgetRecovered(runningSinceMs_, QDateTime::currentMSecsSinceEpoch(), kStableRunMs))
                    retryIndex_ = 0;
                manualStopExpected_ = false;
                flushPendingLogs();
                if (!configLoaded_) {
                    bootstrapConfig();
                    return;
                }
                if (maintPending && maintKind == "restart" && !operationInFlight_) {
                    logLine(QStringLiteral("staged restart request detected; executing safe restart"));
                    onStop(true, false);
                    return;
                }
                if (maintPending && maintKind == "restore" && !operationInFlight_) {
                    executeStagedRestore(true);
                    if (operationInFlight_)
                        return;
                }
                if (instanceChanged && !prevInstanceId.isEmpty()) {
                    network_.clearConnectionCache();
                    logLine(QStringLiteral("adopted restarted backend instance_id=%1").arg(instanceId_));
                }
                if (reason == StatusRefreshReason::HealthFailure && !instanceChanged) {
                    pollTimer_.start(pollIntervalMs_);
                    return;
                }
                pollHealth();
                pollTimer_.start(pollIntervalMs_);
            }
        });
    }

    void pollHealth() {
        if (backendUrl_.isEmpty() || operationInFlight_ || healthInFlight_)
            return;
        QUrl url(backendUrl_);
        if (url.scheme() != "http" || url.host() != "127.0.0.1" || url.port() < 1024) {
            openWebRequested_ = false;
            webReady_ = false;
            pollTimer_.stop();
            setVisualState("error", QStringLiteral("LiveRecorder — 管理画面のURLを確認できません"), true);
            scheduleStatusSync();
            return;
        }
        const QString checkedUrl = backendUrl_;
        const bool openAfterCheck = openWebRequested_;
        url.setPath("/api/v1/health");
        QNetworkRequest req(url);
        req.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::ManualRedirectPolicy);
        req.setRawHeader("Connection", "close");
        req.setTransferTimeout(healthTimeoutMs_);
        const quint64 gen = generation_;
        healthInFlight_ = true;
        auto *reply = network_.get(req);
        connect(reply, &QNetworkReply::finished, this, [this, reply, gen, checkedUrl, openAfterCheck] {
            healthInFlight_ = false;
            reply->deleteLater();
            if (gen != generation_ || checkedUrl != backendUrl_)
                return;
            if (openAfterCheck)
                openWebRequested_ = false;
            webReady_ = false;
            if (reply->error() != QNetworkReply::NoError) {
                openWebRequested_ = false;
                recordingActive_ = -1;
                pollTimer_.stop();
                network_.clearConnectionCache();
                if (currentVisualState_ != QLatin1String("error")) {
                    logLine(QStringLiteral("health request failed error=%1 http=%2 detail=%3")
                        .arg(static_cast<int>(reply->error()))
                        .arg(reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt())
                        .arg(reply->errorString().left(160)));
                }
                setVisualState("error", QStringLiteral("LiveRecorder — バックエンド応答なし"), true);
                notifyFailureOnce(QStringLiteral("バックエンド応答なし"), QStringLiteral("状態を再確認しています。復旧しない場合は右クリックの「復旧・保守...」をご確認ください。"));
                refreshStatus(StatusRefreshReason::HealthFailure);
                return;
            }
            const auto obj = QJsonDocument::fromJson(reply->readAll()).object();
            const tray::HealthView view = tray::interpretHealth(obj, instanceId_, projectRoot_, configLoaded_, streamlinkWarnings_);
            if (view.kind == tray::HealthView::Kind::Mismatch) {
                openWebRequested_ = false;
                recordingActive_ = -1;
                pollTimer_.stop();
                network_.clearConnectionCache();
                logLine(QStringLiteral("health mismatch or not ready; refreshing status owner_ok=%1 ready=%2")
                    .arg(view.ownerOk).arg(view.ready));
                setVisualState(view.stateKey, view.tooltip, view.showRecovery);
                refreshStatus(StatusRefreshReason::HealthFailure);
                return;
            }
            failureNotified_ = false;
            maintenanceMode_ = view.maintenancePending;
            if (view.restartRequested && !operationInFlight_) {
                openWebRequested_ = false;
                logLine(QStringLiteral("staged restart detected via health; executing safe restart"));
                onStop(true, false);
                return;
            }
            if (view.restoreRequested && !operationInFlight_) {
                executeStagedRestore(true);
                if (operationInFlight_) {
                    openWebRequested_ = false;
                    return;
                }
            }
            if (view.kind == tray::HealthView::Kind::Unknown) {
                openWebRequested_ = false;
                recordingActive_ = -1;
                setVisualState(view.stateKey, view.tooltip, view.showRecovery);
                return;
            }
            webReady_ = view.webReady;
            streamlinkWarnings_ = view.warnings;
            // 録画開始・録画失敗・コメント収集失敗・容量不足（要求§18.3）。種類のON/OFFはバックエンドが反映済み。
            const tray::NoticeBatch notices = tray::takeNewNotices(obj.value(QStringLiteral("notices")), instanceId_, noticeCursor_);
            if (!selfTest_ && notices.count > 0)
                tray_.showMessage(notices.title, notices.body,
                    notices.warning ? QSystemTrayIcon::Warning : QSystemTrayIcon::Information, 6000);
            if (!selfTest_ && !view.newlyDegraded.isEmpty())
                tray_.showMessage(QStringLiteral("録画の連続失敗"),
                    QStringLiteral("%1：Streamlink経路の状態をシステム画面で確認してください。")
                        .arg(view.newlyDegraded.join(QStringLiteral("、"))),
                    QSystemTrayIcon::Warning, 4000);
            recordingActive_ = view.recordingActive;
            setVisualState(view.stateKey, view.tooltip, view.showRecovery);
            if (openAfterCheck && webReady_ && !QDesktopServices::openUrl(QUrl(checkedUrl)))
                tray_.showMessage(QStringLiteral("管理画面を開けません"), checkedUrl, QSystemTrayIcon::Warning, 4000);
            if (!openAfterCheck && openWebRequested_)
                pollHealth();
        });
    }

    void onStart(bool autoRestart = false) {
        if (operationInFlight_ || cliPath_.isEmpty())
            return;
        retryTimer_.stop();
        statusSyncTimer_.stop();
        startFailed_ = false;
        if (!autoRestart)
            manualStopExpected_ = false;
        operationInFlight_ = true;
        openWebRequested_ = false;
        webReady_ = false;
        const quint64 gen = ++generation_;
        setVisualState("transition", QStringLiteral("LiveRecorder — 起動中"));
        QStringList args = {"--project-root", projectRoot_, "start"};
        if (autoRestart)
            args.append("--auto-restart");
        QProcess proc;
        hideCliWindow(proc);
        QProcessEnvironment env = QProcessEnvironment::systemEnvironment();
        env.insert(QStringLiteral("PYTHONUTF8"), QStringLiteral("1"));
        env.insert(QStringLiteral("PYTHONIOENCODING"), QStringLiteral("utf-8"));
        proc.setProcessEnvironment(env);
        proc.setWorkingDirectory(projectRoot_);
        proc.setProgram(cliPath_);
        proc.setArguments(args);
        qint64 pid = 0;
        const bool ok = proc.startDetached(&pid);
        logLine(QStringLiteral("startDetached auto=%1 ok=%2 pid=%3").arg(autoRestart).arg(ok).arg(pid));
        if (!ok) {
            operationInFlight_ = false;
            startFailed_ = true;
            setVisualState("error", QStringLiteral("LiveRecorder — バックエンドの起動に失敗しました（復旧・保守を確認）"), true);
            scheduleStatusSync();
            return;
        }
        const qint64 nowMs = QDateTime::currentMSecsSinceEpoch();
        const qint64 deadlineMs = nowMs + qMax(kBootstrapTimeoutMs, shutdownTimeoutMs_);
        QTimer::singleShot(500, this, [this, gen, pid, deadlineMs] {
            pollStartProgress(gen, pid, deadlineMs);
        });
    }

    void pollStartProgress(quint64 gen, qint64 pid, qint64 deadlineMs) {
        if (gen != generation_)
            return;
        runCli({"status", "--json"}, cliTimeoutMs_, [this, gen, pid, deadlineMs](int, const QByteArray &out, const QByteArray &, bool timedOut) {
            if (gen != generation_)
                return;
            const auto st = QJsonDocument::fromJson(out).object();
            const QString state = st.value("state").toString("unknown");
            if (!timedOut && state == "running") {
                operationInFlight_ = false;
                refreshStatus();
                return;
            }
            const qint64 nowMs = QDateTime::currentMSecsSinceEpoch();
            bool childAlive = false;
#ifdef _WIN32
            childAlive = isProcessAlive(pid);
#endif
            const bool stillStarting = (childAlive && state != QStringLiteral("conflict"))
                || (!timedOut && state == QStringLiteral("starting"));
            if (stillStarting && nowMs < deadlineMs) {
                QTimer::singleShot(500, this, [this, gen, pid, deadlineMs] {
                    pollStartProgress(gen, pid, deadlineMs);
                });
                return;
            }
            operationInFlight_ = false;
            logLine(QStringLiteral("start did not reach running state=%1 child_alive=%2 timed_out=%3")
                .arg(state).arg(childAlive).arg(timedOut));
            if (!timedOut && (state == "conflict" || state == "unknown")) {
                refreshStatus();
                return;
            }
            startFailed_ = true;
            setVisualState("error", QStringLiteral("LiveRecorder — バックエンドの起動に失敗しました（復旧・保守を確認）"), true);
            scheduleStatusSync();
        });
    }

    void onStop(bool restartAfter, bool quitAfter, bool confirmed = false) {
        if (operationInFlight_)
            return;
        ++generation_;
        // 確認ダイアログ表示中に自動再起動タイマーや重複操作が割り込まないよう先に抑止する。
        operationInFlight_ = true;
        retryTimer_.stop();
        statusSyncTimer_.stop();
        pollTimer_.stop();
        startFailed_ = false;
        // 停止表示以外で録画中または録画状態不明なら確認必須（既定キャンセル）。管理画面で確認済みの操作は除く。
        if (!confirmed && currentVisualState_ != QLatin1String("stopped") && recordingActive_ != 0) {
            if (!confirmDialog(QStringLiteral("停止の確認"),
                    QStringLiteral("録画中または録画状態が不明です。バックエンドを安全停止しますか？"))) {
                afterStop_ = nullptr;
                operationInFlight_ = false;
                refreshStatus();
                return;
            }
        }
        manualStopExpected_ = true;
        openWebRequested_ = false;
        webReady_ = false;
        setVisualState("transition", restartAfter ? QStringLiteral("LiveRecorder — 再起動中") : QStringLiteral("LiveRecorder — 停止処理中"));
        runCli({"stop"}, shutdownTimeoutMs_, [this, restartAfter, quitAfter](int code, const QByteArray &, const QByteArray &err, bool timedOut) {
            operationInFlight_ = false;
            auto continuation = std::move(afterStop_);
            afterStop_ = nullptr;
            if (code != 0 || timedOut) {
                logLine(QStringLiteral("stop failed code=%1 timeout=%2").arg(code).arg(timedOut));
                setVisualState("error", QStringLiteral("LiveRecorder — 停止を確認できませんでした"), true);
                QMessageBox::warning(nullptr, QStringLiteral("停止に失敗しました"),
                    QStringLiteral("安全停止を確認できなかったためトレイを維持します。\n%1").arg(QString::fromUtf8(err).left(200)));
                scheduleStatusSync();
                return;
            }
            instanceId_.clear();
            lastOwnedInstanceId_.clear();
            backendUrl_.clear();
            recordingActive_ = 0;
            if (quitAfter) {
                logLine(QStringLiteral("stopped cleanly; exiting tray"));
                QCoreApplication::quit();
                return;
            }
            if (continuation) {
                continuation();
                return;
            }
            if (restartAfter) {
                onStart(false);
            } else {
                refreshStatus();
            }
        });
    }

    // 管理画面で選ばれたDB復元：稼働中なら安全停止してから、停止中の保守入口（CLI）で復元し、結果を知らせて再起動する。
    void executeStagedRestore(bool backendRunning) {
        if (operationInFlight_)
            return;
        const qint64 nowMs = QDateTime::currentMSecsSinceEpoch();
        if (lastRestoreAttemptMs_ >= 0 && nowMs - lastRestoreAttemptMs_ < kRestoreRetryGapMs)
            return;  // 前回の試行で要求が残った場合に、停止と起動を繰り返さない
        lastRestoreAttemptMs_ = nowMs;
        logLine(QStringLiteral("staged restore detected running=%1").arg(backendRunning));
        if (backendRunning) {
            afterStop_ = [this] { runStagedRestore(true); };
            onStop(false, false, true);
            return;
        }
        runStagedRestore(false);
    }

    void runStagedRestore(bool startAfter) {
        operationInFlight_ = true;
        ++generation_;
        setVisualState("transition", QStringLiteral("LiveRecorder — DBを復元中"));
        // DBの交換と差戻しはCLI応答期限で中断せず、完了まで他の操作を抑止する。
        runCli({"recovery", "restore", "--confirm"}, std::nullopt,
            [this, startAfter](int rc, const QByteArray &out, const QByteArray &err, bool) {
                operationInFlight_ = false;
                const auto res = QJsonDocument::fromJson(out).object();
                const QString state = res.value("state").toString();
                logLine(QStringLiteral("staged restore finished state=%1 code=%2").arg(state).arg(rc));
                if (state == QLatin1String("restored")) {
                    tray_.showMessage(QStringLiteral("DBを復元しました"),
                        QStringLiteral("選んだバックアップの状態に戻しました。バックエンドを再起動します。"),
                        QSystemTrayIcon::Information, 6000);
                } else if (state == QLatin1String("rolled_back")) {
                    tray_.showMessage(QStringLiteral("DBを復元できませんでした"),
                        QStringLiteral("復元前の状態に戻しました。%1").arg(res.value("reason").toString().left(120)),
                        QSystemTrayIcon::Warning, 8000);
                } else if (state == QLatin1String("held_stopped")) {
                    // 差し戻せなかった・結果不明：起動せず、復旧・保守での確認へ案内する
                    showActionResult(QStringLiteral("DBの復元"), QString(), QString(),
                        QStringLiteral("DBの復元を完了できませんでした。右クリックの「復旧・保守...」で「未完了復元を差戻し」を行ってください。"),
                        1, out, err);
                    refreshStatus();
                    return;
                } else {
                    // 復元を始める前に止まった（DBは変わっていない）。理由を知らせて元どおり起動する
                    tray_.showMessage(QStringLiteral("DBを復元できませんでした"),
                        QString::fromUtf8(err).trimmed().left(160), QSystemTrayIcon::Warning, 8000);
                }
                if (startAfter)
                    onStart(false);
                else
                    refreshStatus();
            });
    }

    void requestSessionStop() {
        // 問い合わせの段階では書かない。確定した終了通知まで待つ。停止CLIを待つと再起動が止まる。
        logLine(QStringLiteral("session end query; stop files wait until the end is confirmed"));
    }

    void finishSessionEnd(bool ending) {
        if (!ending) {
            logLine(QStringLiteral("session end cancelled; stop files were not written"));
            return;
        }
        retryTimer_.stop();
        statusSyncTimer_.stop();
        manualStopExpected_ = true;
        if (lastOwnedInstanceId_.isEmpty()) {
            logLine(QStringLiteral("session end confirmed; owned instance unknown"));
            return;
        }
        writeOwnedStopFiles(projectRoot_, lastOwnedInstanceId_);
        logLine(QStringLiteral("session stop files written; completion left to backend"));
    }

    // 最後に running を観測した時刻から十分長く稼働していたなら、今回の停止は新しい障害として数え直す。
    // 稼働中は refreshStatus が呼ばれないため、回復の判定は障害を見つけた時点（再起動を予約する直前）で行う。
    void recoverRestartBudgetIfStable() {
        if (tray::restartBudgetRecovered(runningSinceMs_, QDateTime::currentMSecsSinceEpoch(), kStableRunMs))
            retryIndex_ = 0;
        runningSinceMs_ = -1;
    }

    void scheduleFiniteRestart() {
        recoverRestartBudgetIfStable();
        statusSyncTimer_.stop();
        const auto delay = tray::restartDelayAt(restartDelaysSec_, retryIndex_);
        if (!delay) {
            logLine(QStringLiteral("finite restart budget exhausted"));
            setVisualState("error", QStringLiteral("LiveRecorder — 自動再起動の上限に達しました"), true);
            scheduleStatusSync();
            return;
        }
        ++retryIndex_;
        runningSinceMs_ = -1;
        const int sec = *delay;
        logLine(QStringLiteral("scheduling restart attempt=%1 delay=%2s").arg(retryIndex_).arg(sec));
        setVisualState("transition", QStringLiteral("LiveRecorder — %1秒後に再起動を再試行").arg(sec));
        retryTimer_.start(sec * 1000);
    }

    void onRetryTimer() {
        if (!manualStopExpected_ && !maintenanceMode_)
            onStart(true);
    }

    void onOpenWeb() {
        if (!actOpenWeb_->isEnabled())
            return;
        openWebRequested_ = true;
        actOpenWeb_->setEnabled(false);
        pollHealth();
    }

    void notifyFailureOnce(const QString &title, const QString &body) {
        if (selfTest_ || failureNotified_)
            return;
        failureNotified_ = true;
        tray_.showMessage(title, body.left(200), QSystemTrayIcon::Warning, 4000);
    }

    bool confirmDialog(const QString &title, const QString &text) const {
        QMessageBox box(QMessageBox::Warning, title, text, QMessageBox::Yes | QMessageBox::Cancel);
        box.setDefaultButton(QMessageBox::Cancel);
        box.setWindowFlag(Qt::WindowStaysOnTopHint, true);
        return box.exec() == QMessageBox::Yes;
    }

    void showActionResult(
        const QString &title,
        const QString &successHeadline,
        const QString &successBody,
        const QString &failHeadline,
        int rc,
        const QByteArray &out,
        const QByteArray &err) {
        QMessageBox msg;
        msg.setWindowTitle(title);
        msg.setWindowFlag(Qt::WindowStaysOnTopHint, true);
        if (rc == 0) {
            msg.setIcon(QMessageBox::Information);
            msg.setText(successHeadline);
            if (!successBody.isEmpty())
                msg.setInformativeText(successBody);
            const QString rawOut = QString::fromUtf8(out).trimmed();
            if (!rawOut.isEmpty())
                msg.setDetailedText(rawOut);
        } else {
            msg.setIcon(QMessageBox::Warning);
            msg.setText(failHeadline);
            const QString rawErr = QString::fromUtf8(err).trimmed();
            if (!rawErr.isEmpty())
                msg.setInformativeText(rawErr.left(300));
            const QString rawOut = QString::fromUtf8(out).trimmed();
            if (!rawErr.isEmpty() || !rawOut.isEmpty())
                msg.setDetailedText(rawErr.isEmpty() ? rawOut : rawErr);
        }
        msg.addButton(QMessageBox::Ok);
        msg.exec();
    }

    void onRecoveryDialog() {
        if (operationInFlight_)
            return;
        runCli({"recovery", "inspect", "--json"}, kBootstrapTimeoutMs,
            [this](int code, const QByteArray &out, const QByteArray &err, bool) {
                if (operationInFlight_)
                    return;
                const QString summary = code == 0 ? QString::fromUtf8(out) : QString::fromUtf8(err);
                const auto obj = QJsonDocument::fromJson(out).object();
                const auto sources = obj.value("sources").toArray();
                const bool restorePending = obj.value("restore_pending").toBool(false);
                const bool safelyStopped = obj.value("safely_stopped").toBool(false);
                const bool freshTarget = obj.value("reason").toString() == QLatin1String("uninitialized");
                const QString runtimeInstance = obj.value("runtime_instance_id").toString();
                const bool staleRuntime = !runtimeInstance.isEmpty() && obj.value("stale_runtime_state").toBool(false);
                const bool unresponsiveOwned = !runtimeInstance.isEmpty() && obj.value("unresponsive_owned_process").toBool(false);
                const QString detail = obj.value("detail").toString();
                bool hasLastGood = false;
                bool hasDefaults = false;
                for (const auto &v : sources) {
                    if (v.toString() == "last-good") hasLastGood = true;
                    if (v.toString() == "defaults") hasDefaults = true;
                }

                QMessageBox box;
                box.setWindowTitle(QStringLiteral("復旧・保守（読取検査）"));
                box.setWindowFlag(Qt::WindowStaysOnTopHint, true);
                box.setText(QStringLiteral("対象リポジトリ：%1").arg(projectRoot_));
                box.setDetailedText(summary);
                box.setInformativeText(!detail.isEmpty()
                    ? detail
                    : QStringLiteral("安全停止確認済みの対象に対して、設定修復とポート／パス設定の変更を実行できます。"));
                QPushButton *btnInit = freshTarget ? box.addButton(QStringLiteral("初期化して起動"), QMessageBox::AcceptRole) : nullptr;
                QPushButton *btnStopUnresp = unresponsiveOwned ? box.addButton(QStringLiteral("応答しないバックエンドを停止"), QMessageBox::ActionRole) : nullptr;
                QPushButton *btnClearStale = staleRuntime ? box.addButton(QStringLiteral("残骸実行情報を整理"), QMessageBox::ActionRole) : nullptr;
                QPushButton *btnConfig = safelyStopped ? box.addButton(QStringLiteral("ポート・パス設定を変更..."), QMessageBox::ActionRole) : nullptr;
                QPushButton *btnLastGood = hasLastGood ? box.addButton(QStringLiteral("最後の正常版へ修復"), QMessageBox::ActionRole) : nullptr;
                QPushButton *btnDefaults = hasDefaults ? box.addButton(QStringLiteral("配布初期値へ修復"), QMessageBox::ActionRole) : nullptr;
                QPushButton *btnRollback = restorePending ? box.addButton(QStringLiteral("未完了復元を差戻し"), QMessageBox::ActionRole) : nullptr;
                box.addButton(QMessageBox::Close);
                box.exec();

                if (operationInFlight_)
                    return;
                auto *clicked = box.clickedButton();
                if (btnInit && clicked == btnInit) {
                    uninitializedTarget_ = true;
                    onStart(false);
                } else if (btnStopUnresp && clicked == btnStopUnresp) {
                    if (confirmDialog(QStringLiteral("応答しないバックエンドの停止確認"),
                            QStringLiteral("HTTP応答がない所有バックエンドを停止し、残骸実行情報を整理します。進行中の録画がある場合は中断される可能性があります。続行しますか？"))) {
                        retryTimer_.stop();
                        manualStopExpected_ = true;
                        operationInFlight_ = true;
                        runCli({"recovery", "stop-unresponsive","--confirm", "--expect-instance", runtimeInstance}, shutdownTimeoutMs_ + 10000,
                            [this](int rc, const QByteArray &o, const QByteArray &e, bool) {
                                const auto res = QJsonDocument::fromJson(o).object();
                                const QString method = res.value("method").toString();
                                QString body = QStringLiteral("バックエンドを停止し、残存していた実行情報を整理しました。トレイメニューの「起動」から再開できます。");
                                if (method == "graceful_stop") {
                                    body = QStringLiteral("バックエンドを安全に停止し、残存していた実行情報を整理しました。トレイメニューの「起動」から再開できます。");
                                } else if (method == "terminated_owned_process") {
                                    body = QStringLiteral("応答しないバックエンドを終了し、残存していた実行情報を整理しました。トレイメニューの「起動」から再開できます。");
                                } else if (method == "already_stopped_cleared" || method == "cleared") {
                                    body = QStringLiteral("バックエンドはすでに停止していたため、残存していた実行情報を整理しました。トレイメニューの「起動」から再開できます。");
                                }
                                showActionResult(
                                    QStringLiteral("バックエンドの停止と整理"),
                                    QStringLiteral("バックエンドの停止と整理が完了しました。"),
                                    body,
                                    QStringLiteral("バックエンドの停止または整理に失敗しました。"),
                                    rc, o, e);
                                operationInFlight_ = false;
                                bootstrapConfig();
                            });
                    }
                } else if (btnClearStale && clicked == btnClearStale) {
                    if (confirmDialog(QStringLiteral("残骸実行情報の整理確認"),
                            QStringLiteral("前回の実行情報を整理し、同じ起動の未実行のDB復元要求が残っていれば取り消します。続行しますか？"))) {
                        initialLaunch_ = false;
                        operationInFlight_ = true;
                        runCli({"recovery", "clear-stale", "--confirm", "--expect-instance", runtimeInstance}, cliTimeoutMs_,
                            [this](int rc, const QByteArray &o, const QByteArray &e, bool) {
                                showActionResult(
                                    QStringLiteral("残骸実行情報の整理"),
                                    QStringLiteral("残骸実行情報の整理が完了しました。"),
                                    QStringLiteral("トレイメニューの「起動」からバックエンドを再開できます。"),
                                    QStringLiteral("残骸実行情報の整理に失敗しました。"),
                                    rc, o, e);
                                operationInFlight_ = false;
                                bootstrapConfig();
                            });
                    }
                } else if (btnConfig && clicked == btnConfig) {
                    openStoppedConfigDialog();
                } else if (btnLastGood && clicked == btnLastGood) {
                    if (!confirmDialog(QStringLiteral("設定の修復"),
                            QStringLiteral("最後の正常版の設定へ戻します。現在の運用設定は置き換わります。続行しますか？")))
                        return;
                    operationInFlight_ = true;
                    runCli({"recovery", "repair", "--source", "last-good", "--confirm"}, cliTimeoutMs_,
                        [this](int rc, const QByteArray &o, const QByteArray &e, bool) {
                            showActionResult(
                                QStringLiteral("設定の修復"),
                                QStringLiteral("最後の正常版の設定へ修復しました。"),
                                QStringLiteral("トレイメニューの「起動」からバックエンドを再開できます。"),
                                QStringLiteral("設定の修復に失敗しました。"),
                                rc, o, e);
                            operationInFlight_ = false;
                            bootstrapConfig();
                        });
                } else if (btnDefaults && clicked == btnDefaults) {
                    if (!confirmDialog(QStringLiteral("設定の修復"),
                            QStringLiteral("配布初期値へ設定を戻します。現在の運用設定は置き換わります。続行しますか？")))
                        return;
                    operationInFlight_ = true;
                    runCli({"recovery", "repair", "--source", "defaults", "--confirm"}, cliTimeoutMs_,
                        [this](int rc, const QByteArray &o, const QByteArray &e, bool) {
                            showActionResult(
                                QStringLiteral("設定の修復"),
                                QStringLiteral("配布初期値の設定へ修復しました。"),
                                QStringLiteral("トレイメニューの「起動」からバックエンドを再開できます。"),
                                QStringLiteral("設定の修復に失敗しました。"),
                                rc, o, e);
                            operationInFlight_ = false;
                            bootstrapConfig();
                        });
                } else if (btnRollback && clicked == btnRollback) {
                    initialLaunch_ = false;
                    operationInFlight_ = true;
                    ++generation_;
                    setVisualState("transition", QStringLiteral("LiveRecorder — DBを差戻し中"));
                    runCli({"recovery", "rollback", "--confirm"}, std::nullopt,
                        [this](int rc, const QByteArray &o, const QByteArray &e, bool) {
                            const bool clearedLegacy = QJsonDocument::fromJson(o).object().value("state").toString()
                                == QLatin1String("cleared_legacy_marker");
                            showActionResult(
                                QStringLiteral("未完了復元の差戻し"),
                                clearedLegacy
                                    ? QStringLiteral("現行DBの整合性を確認し、旧版の未完了復元記録を解除しました。")
                                    : QStringLiteral("未完了の復元を差し戻しました。"),
                                QStringLiteral("状態を確認のうえ、トレイメニューの「起動」から再開してください。"),
                                QStringLiteral("未完了復元の差戻しに失敗しました。"),
                                rc, o, e);
                            operationInFlight_ = false;
                            bootstrapConfig();
                        });
                }
            });
    }

    void openStoppedConfigDialog() {
        QDialog dlg;
        dlg.setWindowTitle(QStringLiteral("停止中のポート・パス設定変更"));
        auto *layout = new QFormLayout(&dlg);
        auto *portEdit = new QLineEdit(&dlg);
        portEdit->setPlaceholderText(QStringLiteral("空欄は変更しない（例: 8082）"));
        auto *dataEdit = new QLineEdit(&dlg);
        dataEdit->setPlaceholderText(QStringLiteral("空欄は変更しない"));
        auto *stateEdit = new QLineEdit(&dlg);
        stateEdit->setPlaceholderText(QStringLiteral("空欄は変更しない"));
        layout->addRow(QStringLiteral("Webポート (server.web_port)"), portEdit);
        layout->addRow(QStringLiteral("データ先 (paths.data_dir)"), dataEdit);
        layout->addRow(QStringLiteral("状態・ログ先 (paths.state_dir)"), stateEdit);
        auto *buttons = new QDialogButtonBox(QDialogButtonBox::Ok | QDialogButtonBox::Cancel, &dlg);
        layout->addRow(buttons);
        connect(buttons, &QDialogButtonBox::accepted, &dlg, &QDialog::accept);
        connect(buttons, &QDialogButtonBox::rejected, &dlg, &QDialog::reject);
        if (dlg.exec() != QDialog::Accepted)
            return;

        QList<QPair<QString, QString>> updates;
        if (!portEdit->text().trimmed().isEmpty())
            updates.append({QStringLiteral("server.web_port"), portEdit->text().trimmed()});
        if (!dataEdit->text().trimmed().isEmpty())
            updates.append({QStringLiteral("paths.data_dir"), dataEdit->text().trimmed()});
        if (!stateEdit->text().trimmed().isEmpty())
            updates.append({QStringLiteral("paths.state_dir"), stateEdit->text().trimmed()});
        if (updates.isEmpty())
            return;
        operationInFlight_ = true;
        applyConfigUpdates(updates, 0, QStringList());
    }

    void applyConfigUpdates(const QList<QPair<QString, QString>> &updates, int idx, QStringList results) {
        if (idx >= updates.size()) {
            QMessageBox::information(nullptr, QStringLiteral("設定変更結果"), results.join("\n"));
            operationInFlight_ = false;
            bootstrapConfig();
            return;
        }
        const auto &pair = updates[idx];
        runCli({"config", "set", pair.first, pair.second}, cliTimeoutMs_,
            [this, updates, idx, results, pair](int rc, const QByteArray &o, const QByteArray &e, bool) mutable {
                results.append(rc == 0
                    ? QStringLiteral("%1: %2").arg(pair.first, QString::fromUtf8(o).trimmed())
                    : QStringLiteral("%1 失敗: %2").arg(pair.first, QString::fromUtf8(e).trimmed()));
                applyConfigUpdates(updates, idx + 1, results);
            });
    }

    QString projectRoot_;
    QString cliPath_;
    QString stateDir_;
    QStringList pendingLogs_;
    bool selfTest_ = false;
    bool initialLaunch_ = true;
    bool runtimeReleased_ = false;
    bool uninitializedTarget_ = false;
    bool configLoaded_ = false;
    QString currentVisualState_ = QStringLiteral("transition");
    bool operationInFlight_ = false;
    bool healthInFlight_ = false;
    bool webReady_ = false;
    bool openWebRequested_ = false;
    bool failureNotified_ = false;
    bool manualStopExpected_ = false;
    bool maintenanceMode_ = false;
    bool startFailed_ = false;
    int recordingActive_ = -1; // -1 unknown, 0 idle, 1 recording
    QStringList streamlinkWarnings_;
    quint64 generation_ = 0;
    QString instanceId_;
    QString lastOwnedInstanceId_;
    std::unique_ptr<SessionEndFilter> sessionEndFilter_;
    QString backendUrl_;
    int pollIntervalMs_ = 5000;
    int cliTimeoutMs_ = 10000;
    int healthTimeoutMs_ = 3000;
    int shutdownTimeoutMs_ = 35000;
    QList<int> restartDelaysSec_ = {5, 15, 30};
    int retryIndex_ = 0;
    qint64 runningSinceMs_ = -1;
    static constexpr qint64 kStableRunMs = 60000;
    // DB復元：停止が終わったら続けて行う処理と、同じ要求で失敗を繰り返さないための最終試行時刻。
    std::function<void()> afterStop_;
    qint64 lastRestoreAttemptMs_ = -1;
    static constexpr qint64 kRestoreRetryGapMs = 300000;

    QHash<QString, QIcon> icons_;
    QWidget *anchor_ = nullptr;
    QMenu *menu_ = nullptr;
    QAction *actStart_ = nullptr;
    QAction *actStop_ = nullptr;
    QAction *actRestart_ = nullptr;
    QAction *actOpenWeb_ = nullptr;
    QAction *actAutoStart_ = nullptr;
    QAction *actRecovery_ = nullptr;
    QAction *actStopQuit_ = nullptr;
    QAction *actTrayQuit_ = nullptr;
    QSystemTrayIcon tray_;
    tray::NoticeCursor noticeCursor_;  // health の notices をどこまで通知したか
    QNetworkAccessManager network_;
    QTimer pollTimer_;
    QTimer statusSyncTimer_;
    QTimer retryTimer_;
};

} // namespace

int main(int argc, char *argv[]) {
    QApplication app(argc, argv);
    app.setApplicationName(QStringLiteral("LiveRecorder"));
    app.setQuitOnLastWindowClosed(false);
    app.setWindowIcon(QIcon(":/icons/brand.ico"));

    QCommandLineParser parser;
    parser.addHelpOption();
    parser.addOption({"project-root", "Target project root directory.", "path"});
    parser.addOption({"cli", "Explicit path to live-recorder.exe.", "path"});
    parser.addOption({"self-test", "Verify icons and CLI status roundtrip, then exit."});
    parser.process(app);

    const QString root = resolveProjectRoot(parser.value("project-root"));
    const QString cli = resolvePythonCli(root, parser.value("cli"));
    const bool selfTest = parser.isSet("self-test");

#ifdef _WIN32
    SingleInstanceMutex single(root);
    if (!selfTest && single.alreadyRunning()) {
        QMessageBox::information(nullptr, QStringLiteral("LiveRecorder"),
            QStringLiteral("LiveRecorder はすでに起動しています。通知領域のアイコンを使ってください。"));
        return 0;
    }
#endif

    TrayController controller(root, cli, selfTest);
    return app.exec();
}

#include "main.moc"
