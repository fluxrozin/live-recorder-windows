#include <QCommandLineParser>
#include <QCoreApplication>
#include <QDir>
#include <QJsonDocument>
#include <QJsonObject>
#include <QNetworkAccessManager>
#include <QNetworkReply>
#include <QProcess>
#include <QTimer>

int main(int argc, char *argv[])
{
    QCoreApplication app(argc, argv);
    QCommandLineParser parser;
    parser.addHelpOption();
    parser.addOption({"project-root", "Prepared dedicated project root.", "path"});
    parser.addOption({"cli", "Absolute path of the prepared Python CLI.", "path"});
    parser.process(app);
    const auto root = parser.value("project-root");
    const auto cli = parser.value("cli");
    if (!QDir::isAbsolutePath(root) || !QDir::isAbsolutePath(cli))
        return 2;

    QProcess process;
    QNetworkAccessManager network;
    QTimer deadline;
    deadline.setSingleShot(true);
    QObject::connect(&deadline, &QTimer::timeout, &app, [&] {
        if (process.state() != QProcess::NotRunning)
            process.kill();
        app.exit(1);
    });
    QObject::connect(&process, &QProcess::errorOccurred, &app, [&] { app.exit(1); });
    QObject::connect(&process, &QProcess::finished, &app, [&](int code, QProcess::ExitStatus exitStatus) {
        const auto status = QJsonDocument::fromJson(process.readAllStandardOutput()).object();
        const QUrl url(status.value("url").toString());
        const auto instance = status.value("instance_id").toString();
        if (code != 0 || exitStatus != QProcess::NormalExit || status.value("state") != "running"
            || url.scheme() != "http" || url.host() != "127.0.0.1" || url.port() < 1024
            || !url.userInfo().isEmpty() || instance.isEmpty()) {
            app.exit(1);
            return;
        }
        auto health = url;
        health.setPath("/api/v1/health");
        QNetworkRequest request(health);
        request.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::ManualRedirectPolicy);
        auto *reply = network.get(request);
        QObject::connect(reply, &QNetworkReply::finished, &app, [&, reply, instance] {
            const auto value = QJsonDocument::fromJson(reply->readAll()).object();
            const bool ok = reply->error() == QNetworkReply::NoError && value.value("ready").toBool()
                && value.value("instance_id").toString() == instance
                && QDir::cleanPath(value.value("project_root").toString()) == QDir::cleanPath(root);
            app.exit(ok ? 0 : 1);
        });
    });
    deadline.start(15000);
    process.setWorkingDirectory(root);
    process.start(cli, {"--project-root", root, "status", "--json"});
    return app.exec();
}
