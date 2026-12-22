# LiveRecorder — 安定ID詳細索引（検索専用）

通常の開始入口は [仕様索引](spec-index.md)。必要なIDを検索して担当正本に直接移動する。通読・進捗管理・独立試験化は不要。旧索引の詳細表を保持する。

<a id="requirements-ids"></a>

## 要求ID（R）

| ID             | 節                                                                      | 参照先                                                    |
| -------------- | ----------------------------------------------------------------------- | --------------------------------------------------------- |
| 1              | 1. プロジェクト概要                                                     | [product-spec.md](product-spec.md#r-1)                    |
| 1.1            | 1.1 開発目的                                                            | [product-spec.md](product-spec.md#r-1-1)                  |
| 1.2            | 1.2 最重要要件                                                          | [product-spec.md](product-spec.md#r-1-2)                  |
| 1.3            | 1.3 仕様の読み方                                                        | [product-spec.md](product-spec.md#r-1-3)                  |
| 1.3 完成       | 完成三軸・5状態                                                         | [verification.md](verification.md#r-1-3-completion)       |
| 1.3 最初の録画 | 最初の実録画への十分条件                                                | [capture-spec.md](capture-spec.md#r-1-3-first-capture)    |
| 2              | 2. ホスト環境・実行環境                                                 | [product-spec.md](product-spec.md#r-2)                    |
| 2.1            | 2.1 ハードウェア・ホストOS                                              | [product-spec.md](product-spec.md#r-2-1)                  |
| 2.2            | 2.2 ネットワーク環境                                                    | [product-spec.md](product-spec.md#r-2-2)                  |
| 2.3            | 2.3 技術スタック                                                        | [product-spec.md](product-spec.md#r-2-3)                  |
| 2.4            | 2.4 アプリケーションの実行構成                                          | [product-spec.md](product-spec.md#r-2-4)                  |
| 3              | 3. システムアーキテクチャ                                               | [product-spec.md](product-spec.md#r-3)                    |
| 4              | 4. 対応プラットフォーム                                                 | [capture-spec.md](capture-spec.md#r-4)                    |
| 4.1            | 4.1 TikTok LIVE                                                         | [capture-spec.md](capture-spec.md#r-4-1)                  |
| 4.1.1          | 4.1.1 配信者の登録                                                      | [capture-spec.md](capture-spec.md#r-4-1-1)                |
| 4.1.2          | 4.1.2 配信状態確認                                                      | [capture-spec.md](capture-spec.md#r-4-1-2)                |
| 4.1.2.1        | 4.1.2.1 標準監視方式と実環境確認                                        | [capture-spec.md](capture-spec.md#r-4-1-2-1)              |
| 4.1.3          | 4.1.3 コメントイベント                                                  | [capture-spec.md](capture-spec.md#r-4-1-3)                |
| 4.1.4          | 4.1.4 TikTok録画                                                        | [capture-spec.md](capture-spec.md#r-4-1-4)                |
| 4.1.4.1        | 4.1.4.1 Streamlink録画入力の信頼境界（両サービス共通）                  | [capture-spec.md](capture-spec.md#r-4-1-4-1)              |
| 4.1.5          | 4.1.5 TikTokの仕様変更への対応                                          | [capture-spec.md](capture-spec.md#r-4-1-5)                |
| 4.2            | 4.2 ツイキャス（TwitCasting）                                           | [capture-spec.md](capture-spec.md#r-4-2)                  |
| 4.2.1          | 4.2.1 配信状態確認                                                      | [capture-spec.md](capture-spec.md#r-4-2-1)                |
| 4.2.2          | 4.2.2 コメント取得                                                      | [capture-spec.md](capture-spec.md#r-4-2-2)                |
| 4.2.3          | 4.2.3 録画                                                              | [capture-spec.md](capture-spec.md#r-4-2-3)                |
| 4.2.4          | 4.2.4 ツイキャスの録画入力の健全性                                      | [capture-spec.md](capture-spec.md#r-4-2-4)                |
| 4.2.5          | 4.2.5 共通のアクセス制限判定（両サービス）                              | [capture-spec.md](capture-spec.md#r-4-2-5)                |
| 4.3            | 4.3 将来の対応プラットフォーム                                          | [product-spec.md](product-spec.md#r-4-3)                  |
| 4.4            | 4.4 Instagram Live（追加開発の確定要件）                        | [capture-spec.md](capture-spec.md#r-4-4)                  |
| 5              | 5. 配信監視システム                                                     | [capture-spec.md](capture-spec.md#r-5)                    |
| 5.1            | 5.1 配信者管理                                                          | [capture-spec.md](capture-spec.md#r-5-1)                  |
| 5.1.1          | 5.1.1 登録・編集の入力契約                                              | [capture-spec.md](capture-spec.md#r-5-1-1)                |
| 5.2            | 5.2 監視間隔とサービス別の監視枠（TikTok 10回／分・ツイキャス60回／分） | [capture-spec.md](capture-spec.md#r-5-2)                  |
| 5.3            | 5.3 状態管理                                                            | [capture-spec.md](capture-spec.md#r-5-3)                  |
| 5.4            | 5.4 配信開始時の動作                                                    | [capture-spec.md](capture-spec.md#r-5-4)                  |
| 6              | 6. 録画システム（自動録画・インスタント録画）                           | [capture-spec.md](capture-spec.md#r-6)                    |
| 6.1            | 6.1 基本動作                                                            | [capture-spec.md](capture-spec.md#r-6-1)                  |
| 6.1.1          | 6.1.1 インスタント録画                                                  | [capture-spec.md](capture-spec.md#r-6-1-1)                |
| 6.2            | 6.2 録画品質                                                            | [capture-spec.md](capture-spec.md#r-6-2)                  |
| 6.3            | 6.3 録画形式                                                            | [capture-spec.md](capture-spec.md#r-6-3)                  |
| 6.4            | 6.4 録画ジョブ状態                                                      | [capture-spec.md](capture-spec.md#r-6-4)                  |
| 6.5            | 6.5 再接続                                                              | [capture-spec.md](capture-spec.md#r-6-5)                  |
| 6.5.1          | 6.5.1 録画の進捗監視と再試行判断                                        | [capture-spec.md](capture-spec.md#r-6-5-1)                |
| 6.5.2          | 6.5.2 再試行予算の永続化                                                | [capture-spec.md](capture-spec.md#r-6-5-2)                |
| 6.5.3          | 6.5.3 抑止理由と解除条件                                                | [capture-spec.md](capture-spec.md#r-6-5-3)                |
| 6.6            | 6.6 録画プロセス管理                                                    | [capture-spec.md](capture-spec.md#r-6-6)                  |
| 7              | 7. 視聴者コメント収集システム                                           | [capture-spec.md](capture-spec.md#r-7)                    |
| 7.1            | 7.1 基本要件                                                            | [capture-spec.md](capture-spec.md#r-7-1)                  |
| 7.2            | 7.2 保存するコメント情報                                                | [capture-spec.md](capture-spec.md#r-7-2)                  |
| 7.3            | 7.3 コメント時刻                                                        | [capture-spec.md](capture-spec.md#r-7-3)                  |
| 7.4            | 7.4 コメント受信の信頼性                                                | [capture-spec.md](capture-spec.md#r-7-4)                  |
| 7.5            | 7.5 コメント収集状況                                                    | [capture-spec.md](capture-spec.md#r-7-5)                  |
| 7.5.1          | 7.5.1 収集統計の集計契約                                                | [capture-spec.md](capture-spec.md#r-7-5-1)                |
| 7.6            | 7.6 コメント検索                                                        | [capture-spec.md](capture-spec.md#r-7-6)                  |
| 7.7            | 7.7 コメント字幕（SRT）                                                 | [subtitle-spec.md](subtitle-spec.md#r-7-7)                |
| 7.8            | 7.8 字幕の生成・保存                                                    | [subtitle-spec.md](subtitle-spec.md#r-7-8)                |
| 7.9            | 7.9 音声文字起こし（音声SRT）                                           | [subtitle-spec.md](subtitle-spec.md#r-7-9)                |
| 7.10           | 7.10 音声発話・コメント統合ASS字幕                                      | [subtitle-spec.md](subtitle-spec.md#r-7-10)               |
| 8              | 8. 録画ファイルとコメントの関連付け                                     | [capture-spec.md](capture-spec.md#r-8)                    |
| 8.1            | 8.1 セッション単位の管理                                                | [capture-spec.md](capture-spec.md#r-8-1)                  |
| 8.2            | 8.2 時刻管理                                                            | [capture-spec.md](capture-spec.md#r-8-2)                  |
| 8.3            | 8.3 欠損管理                                                            | [capture-spec.md](capture-spec.md#r-8-3)                  |
| 9              | 9. データベース設計                                                     | [storage-spec.md](storage-spec.md#r-9)                    |
| 10             | 10. Windowsの保存構成                                                   | [storage-spec.md](storage-spec.md#r-10)                   |
| 10.1           | 10.1 アプリケーション保存先                                             | [storage-spec.md](storage-spec.md#r-10-1)                 |
| 10.1.1         | 10.1.1 リポジトリの標準フォルダ・ファイル構成                           | [storage-spec.md](storage-spec.md#r-10-1-1)               |
| 10.2           | 10.2 録画保存先                                                         | [storage-spec.md](storage-spec.md#r-10-2)                 |
| 10.3           | 10.3 ファイル名                                                         | [storage-spec.md](storage-spec.md#r-10-3)                 |
| 10.3（ASS同名） | 動画同名の単一ASS（標準／拡張の一本化・旧名移行）                       | [storage-spec.md](storage-spec.md#r-10-3-ass-same-name)   |
| 10.4           | 10.4 保存容量管理・アーカイブ削除                                       | [storage-spec.md](storage-spec.md#r-10-4)                 |
| 10.4.1         | 10.4.1 削除対象の同一性と競合防止                                       | [storage-spec.md](storage-spec.md#r-10-4-1)               |
| 10.5           | 10.5 データ整合性                                                       | [storage-spec.md](storage-spec.md#r-10-5)                 |
| 10.5.1         | 10.5.1 手動ストレージ照合                                               | [storage-spec.md](storage-spec.md#r-10-5-1)               |
| 10.5.2         | 10.5.2 保存先の移行                                                     | [storage-spec.md](storage-spec.md#r-10-5-2)               |
| 10.6           | 10.6 外部動画の保存                                                     | [storage-spec.md](storage-spec.md#r-10-6)                 |
| 11             | 11. Web管理画面                                                         | [ui-spec.md](ui-spec.md#r-11)                             |
| 11.1           | 11.1 基本方針・主要6画面                                                | [ui-spec.md](ui-spec.md#r-11-1)                           |
| 11.1.1         | 11.1.1 自動更新の競合と操作状態の保全                                   | [web-spec.md](web-spec.md#r-11-1-1)                       |
| 11.1.2         | 11.1.2 SSEによるリアルタイム更新                                        | [web-spec.md](web-spec.md#r-11-1-2)                       |
| 11.2           | 11.2 ホーム（`/`）                                                      | [ui-spec.md](ui-spec.md#r-11-2)                           |
| 11.2.1         | 11.2.1 補足診断情報                                                     | [ui-spec.md](ui-spec.md#r-11-2-1)                         |
| 11.3           | 11.3 配信者一覧（`/streamers`）                                         | [ui-spec.md](ui-spec.md#r-11-3)                           |
| 11.4           | 11.4 録画履歴（`/recordings`）・配信セッション詳細                      | [ui-spec.md](ui-spec.md#r-11-4)                           |
| 11.5           | 11.5 録画詳細：タイムライン（`/recordings/{session_id}/timeline`）      | [ui-spec.md](ui-spec.md#r-11-5)                           |
| 11.6           | 11.6 システム状態（`/system`）                                          | [ui-spec.md](ui-spec.md#r-11-6)                           |
| 11.6.1         | 11.6.1 照合と診断操作                                                   | [ui-spec.md](ui-spec.md#r-11-6-1)                         |
| 11.7           | 11.7 ログ（`/system/logs`）                                                    | [ui-spec.md](ui-spec.md#r-11-7)                           |
| 11.8           | 11.8 設定（`/settings`）                                                | [settings-spec.md](settings-spec.md#r-11-8)               |
| 11.8.1         | 11.8.1 統合設定リファレンス（設定値の正本）                             | [settings-spec.md](settings-spec.md#r-11-8-1)             |
| 11.8.2         | 11.8.2 配信者・表示状態・高度な設定                                     | [settings-spec.md](settings-spec.md#r-11-8-2)             |
| 11.8.3         | 11.8.3 起動環境・秘密情報（Web設定・固定項目）                          | [settings-spec.md](settings-spec.md#r-11-8-3)             |
| 11.9           | 11.9 字幕（録画一覧・録画詳細のタイムライン）                           | [subtitle-spec.md](subtitle-spec.md#r-11-9)               |
| 12             | 12. 明示的に実装しない機能                                              | [product-spec.md](product-spec.md#r-12)                   |
| 13             | 13. セキュリティ                                                        | [product-spec.md](product-spec.md#r-13)                   |
| 13.1           | 13.1 Webログインを設けない場合の運用境界                                | [product-spec.md](product-spec.md#r-13-1)                 |
| 13.2           | 13.2 API・入力値の検証                                                  | [product-spec.md](product-spec.md#r-13-2)                 |
| 13.2.1         | 13.2.1 HTTP応答と外部入力の防御                                         | [product-spec.md](product-spec.md#r-13-2-1)               |
| 13.2.2         | 13.2.2 HTTP共通入力・操作契約                                           | [product-spec.md](product-spec.md#r-13-2-2)               |
| 13.3           | 13.3 秘密情報                                                           | [product-spec.md](product-spec.md#r-13-3)                 |
| 13.3.1         | 13.3.1 外部署名通信の最小化                                             | [product-spec.md](product-spec.md#r-13-3-1)               |
| 13.4           | 13.4 ネットワーク                                                       | [product-spec.md](product-spec.md#r-13-4)                 |
| 13.5           | 13.5 Windowsプロセス・ファイル権限                                      | [product-spec.md](product-spec.md#r-13-5)                 |
| 13.6           | 13.6 アーカイブと個人情報の保護                                         | [product-spec.md](product-spec.md#r-13-6)                 |
| 13.7           | 13.7 可観測性・AIエージェントによる開発支援                             | [product-spec.md](product-spec.md#r-13-7)                 |
| 14             | 14. 障害耐性・24時間運用                                                | [windows-spec.md](windows-spec.md#r-14)                   |
| 14.1           | 14.1 対応すべき障害                                                     | [windows-spec.md](windows-spec.md#r-14-1)                 |
| 14.2           | 14.2 自動復旧                                                           | [windows-spec.md](windows-spec.md#r-14-2)                 |
| 14.2.1         | 14.2.1 中断区間と起動時の復旧判定                                       | [windows-spec.md](windows-spec.md#r-14-2-1)               |
| 14.3           | 14.3 ログ                                                               | [windows-spec.md](windows-spec.md#r-14-3)                 |
| 14.4           | 14.4 安全な停止                                                         | [windows-spec.md](windows-spec.md#r-14-4)                 |
| 14.5           | 14.5 機能別ヘルスチェックとエンジン診断                                 | [windows-spec.md](windows-spec.md#r-14-5)                 |
| 14.5.1         | 14.5.1 診断更新契機・鮮度・負荷                                         | [windows-spec.md](windows-spec.md#r-14-5-1)               |
| 14.6           | 14.6 共通診断と開発支援                                                 | [windows-spec.md](windows-spec.md#r-14-6)                 |
| 15             | 15. Windowsへの導入・起動・運用                                         | [windows-spec.md](windows-spec.md#r-15)                   |
| 15.1           | 15.1 必須構成                                                           | [windows-spec.md](windows-spec.md#r-15-1)                 |
| 15.2           | 15.2 Windowsネイティブ実行                                              | [windows-spec.md](windows-spec.md#r-15-2)                 |
| 15.2.1         | 15.2.1 単一実行方式とデータ保護                                         | [windows-spec.md](windows-spec.md#r-15-2-1)               |
| 15.2.1 CLI     | CLIとstatus JSON                                                        | [windows-spec.md](windows-spec.md#r-15-2-1-cli)           |
| 15.2.1 外部枠  | 外部通信排他と永続予算                                                  | [capture-spec.md](capture-spec.md#r-15-2-1-budget)        |
| 15.2.1 復元    | DBの自動バックアップと停止中復元                                        | [storage-spec.md](storage-spec.md#r-15-2-1-restore)       |
| 15.3           | 15.3 Windows固有の運用・プロセス管理                                    | [windows-spec.md](windows-spec.md#r-15-3)                 |
| 15.4           | 15.4 Windowsネイティブクライアント（初期必須）                          | [tray-spec.md](tray-spec.md#r-15-4)                       |
| 15.4.1         | 15.4.1 トレイ操作と状態                                                 | [tray-spec.md](tray-spec.md#r-15-4-1)                     |
| 15.4.2         | 15.4.2 自動起動と有限復旧                                               | [tray-spec.md](tray-spec.md#r-15-4-2)                     |
| 15.4.3         | 15.4.3 実装成果と診断                                                   | [tray-spec.md](tray-spec.md#r-15-4-3)                     |
| 16             | 16. パフォーマンス要件                                                  | [product-spec.md](product-spec.md#r-16)                   |
| 16.1           | 16.1 基本方針                                                           | [product-spec.md](product-spec.md#r-16-1)                 |
| 16.2           | 16.2 並列録画                                                           | [product-spec.md](product-spec.md#r-16-2)                 |
| 16.3           | 16.3 データベース                                                       | [product-spec.md](product-spec.md#r-16-3)                 |
| 17             | 17. テスト要件・受け入れ基準                                            | [verification.md](verification.md#r-17)                   |
| 17（4.4）      | Instagram Liveの準備状況・許可範囲                                      | [準備状況](verification.md#instagram-preparation)         |
| 17.1           | 17.1 単体テスト                                                         | [verification-catalog.md](verification-catalog.md#r-17-1) |
| 17.2           | 17.2 統合テスト                                                         | [verification-catalog.md](verification-catalog.md#r-17-2) |
| 17.3           | 17.3 障害テスト                                                         | [verification-catalog.md](verification-catalog.md#r-17-3) |
| 17.4           | 17.4 テストデータ                                                       | [verification.md](verification.md#r-17-4)                 |
| 18             | 18. 将来的な拡張                                                        | [product-spec.md](product-spec.md#r-18)                   |
| 18.1           | 18.1 音声／映像処理の高度化（将来機能）                                 | [product-spec.md](product-spec.md#r-18-1)                 |
| 18.2           | 18.2 字幕処理の拡張                                                     | [product-spec.md](product-spec.md#r-18-2)                 |
| 18.3           | 18.3 通知                                                               | [product-spec.md](product-spec.md#r-18-3)                 |
| 18.4           | 18.4 その他                                                             | [product-spec.md](product-spec.md#r-18-4)                 |
| 19             | 19. 開発手順                                                            | [product-spec.md](product-spec.md#r-19)                   |
| 20             | 20. コーディング品質要件                                                | [product-spec.md](product-spec.md#r-20)                   |
| 21             | 21. 成果物                                                              | [verification.md](verification.md#r-21)                   |
| 21.1           | 21.1 ソースコード                                                       | [verification.md](verification.md#r-21-1)                 |
| 21.2           | 21.2 Windows実行関連                                                    | [verification.md](verification.md#r-21-2)                 |
| 21.3           | 21.3 データベース関連                                                   | [verification.md](verification.md#r-21-3)                 |
| 21.4           | 21.4 テスト                                                             | [verification.md](verification.md#r-21-4)                 |
| 21.5           | 21.5 ドキュメント                                                       | [verification.md](verification.md#r-21-5)                 |
| 22             | 22. 実装作業に関する指示                                                | [product-spec.md](product-spec.md#r-22)                   |
| 23             | 23. 最終受け入れ基準                                                    | [verification-catalog.md](verification-catalog.md#r-23)   |
| 23（4.4）      | Instagram Liveの追加受入条件                                            | [受入条件](verification-catalog.md#instagram-acceptance)  |
| 24             | 24. 利用シナリオ・成功基準・前提                                        | [verification-catalog.md](verification-catalog.md#r-24)   |
| 24.1           | 24.1 利用シナリオと独立検証                                             | [verification-catalog.md](verification-catalog.md#r-24-1) |
| 24.2           | 24.2 機能別要求索引                                                     | [verification-catalog.md](verification-catalog.md#r-24-2) |
| 24.3           | 24.3 主要エンティティ                                                   | [product-spec.md](product-spec.md#r-24-3)                 |
| 24.4           | 24.4 成功基準                                                           | [verification.md](verification.md#r-24-4)                 |
| 24.5           | 24.5 前提                                                               | [product-spec.md](product-spec.md#r-24-5)                 |

<a id="design-ids"></a>

## 設計ID（D）

設計§11のコンポーネント別本文： [01 基本設計](product-spec.md#d-block-640)、[02・03 連携／録画／コメント](capture-spec.md#d-block-746)、[04 永続化](storage-spec.md#d-block-918)、[05 Web](web-spec.md#d-block-1031)、[06 運用](windows-spec.md#d-block-1121)。設計§17.1のHTTP読取と操作状態は [HTTP読取の続き](web-spec.md#d-17-http)。

| ID       | 節                                                                      | 参照先                                                    |
| -------- | ----------------------------------------------------------------------- | --------------------------------------------------------- |
| 3        | 3. システムアーキテクチャ                                               | [product-spec.md](product-spec.md#d-3)                    |
| 9        | 9. データベース設計                                                     | [storage-spec.md](storage-spec.md#d-9)                    |
| 9.1      | 9.1 streamers                                                           | [storage-spec.md](storage-spec.md#d-9-1)                  |
| 9.1.1    | 9.1.1 外部配信（broadcasts）                                            | [storage-spec.md](storage-spec.md#d-9-1-1)                |
| 9.2      | 9.2 stream_sessions                                                     | [storage-spec.md](storage-spec.md#d-9-2)                  |
| 9.3      | 9.3 recording_jobs                                                      | [storage-spec.md](storage-spec.md#d-9-3)                  |
| 9.4      | 9.4 recording_segments                                                  | [storage-spec.md](storage-spec.md#d-9-4)                  |
| 9.5      | 9.5 comment_collection_jobs                                             | [storage-spec.md](storage-spec.md#d-9-5)                  |
| 9.6      | 9.6 comments                                                            | [storage-spec.md](storage-spec.md#d-9-6)                  |
| 9.7      | 9.7 collection_gaps                                                     | [storage-spec.md](storage-spec.md#d-9-7)                  |
| 9.8      | 9.8 設定の永続化（DBテーブルなし）                                      | [settings-spec.md](settings-spec.md#d-9-8)                |
| 9.9      | 9.9 runtime_instances                                                   | [storage-spec.md](storage-spec.md#d-9-9)                  |
| 9.10     | 9.10 障害・事象の記録（専用テーブルなし）                               | [storage-spec.md](storage-spec.md#d-9-10)                 |
| 9.11     | 9.11 deletion_operations                                                | [storage-spec.md](storage-spec.md#d-9-11)                 |
| 10.1.1   | 10.1.1 リポジトリ・配置設計                                             | [product-spec.md](product-spec.md#d-10-1-1)               |
| 10.1.1.1 | 10.1.1.1 フォルダ・ファイル構成                                         | [product-spec.md](product-spec.md#d-10-1-1-1)             |
| 10.1.1.2 | 10.1.1.2 Web UI の実装・URL体系                                         | [web-spec.md](web-spec.md#d-10-1-1-2)                     |
| 10.1.1.3 | 10.1.1.3 依存方向と責務の原則                                           | [product-spec.md](product-spec.md#d-10-1-1-3)             |
| 10.1.1.4 | 10.1.1.4 Windowsへの録画保存規則（既存確定仕様を維持）                  | [storage-spec.md](storage-spec.md#d-10-1-1-4)             |
| 10.1.1.5 | 10.1.1.5 将来拡張の配置先と着手条件                                     | [product-spec.md](product-spec.md#d-10-1-1-5)             |
| 10.1.1.6 | 10.1.1.6 実装・拡張の順序                                               | [product-spec.md](product-spec.md#d-10-1-1-6)             |
| 10.1.1.7 | 10.1.1.7 ファイル作成・変更の運用ルール                                 | [product-spec.md](product-spec.md#d-10-1-1-7)             |
| 11       | 11. コンポーネント別横断設計                                            | [product-spec.md](product-spec.md#d-11)                   |
| 12       | 12. 設計判断・未決定事項・リスク台帳                                    | [verification-catalog.md](verification-catalog.md#d-12)   |
| 12.1     | 12.1 機能実装・採用時の検証事項                                         | [verification-catalog.md](verification-catalog.md#d-12-1) |
| 12.2     | 12.2 担当機能の実装時に具体化する事項（横断方針は確定・詳細値は未確定） | [product-spec.md](product-spec.md#d-12-2)                 |
| 12.3     | 12.3 追加検証課題                                                       | [verification-catalog.md](verification-catalog.md#d-12-3) |
| 13       | 13. 実装時の技術上の注意事項と検証条件                                  | [capture-spec.md](capture-spec.md#d-13)                   |
| 13.1     | 13.1 配信監視・コメント受信                                             | [capture-spec.md](capture-spec.md#d-13-1)                 |
| 13.2     | 13.2 メディアツールと録画確定                                           | [capture-spec.md](capture-spec.md#d-13-2)                 |
| 13.3     | 13.3 ツイキャスのHLS・プリロール・再接続                                | [capture-spec.md](capture-spec.md#d-13-3)                 |
| 13.4     | 13.4 横断検証と状態表現                                                 | [verification-catalog.md](verification-catalog.md#d-13-4) |
| 14       | 14. 音声文字起こし・統合ASSの初期実装設計                               | [subtitle-spec.md](subtitle-spec.md#d-14)                 |
| 14.1     | 14.1 処理境界と依存関係                                                 | [subtitle-spec.md](subtitle-spec.md#d-14-1)               |
| 14.2     | 14.2 ジョブと公開プロトコル                                             | [subtitle-spec.md](subtitle-spec.md#d-14-2)               |
| 14.3     | 14.3 永続化と保全                                                       | [subtitle-spec.md](subtitle-spec.md#d-14-3)               |
| 14.4     | 14.4 検証・リスク                                                       | [subtitle-spec.md](subtitle-spec.md#d-14-4)               |
| 15       | 15. 設定・操作・診断の横断設計                                          | [settings-spec.md](settings-spec.md#d-15)                 |
| 15.1     | 15.1 設定の型と版                                                       | [settings-spec.md](settings-spec.md#d-15-1)               |
| 15.2     | 15.2 配信者の表示順                                                     | [web-spec.md](web-spec.md#d-15-2)                         |
| 15.2.1   | 15.2.1 配信者入力アダプター                                             | [capture-spec.md](capture-spec.md#d-15-2-1)               |
| 15.3     | 15.3 コメントの閲覧・集計・字幕表記                                     | [web-spec.md](web-spec.md#d-15-3)                         |
| 15.4     | 15.4 外部連携とセキュリティ                                             | [capture-spec.md](capture-spec.md#d-15-4)                 |
| 15.4.1   | 15.4.1 媒体URL検証・実接続                                              | [capture-spec.md](capture-spec.md#d-15-4-1)               |
| 15.4.2   | 15.4.2 外部経路の採用記録                                               | [capture-spec.md](capture-spec.md#d-15-4-2)               |
| 15.5     | 15.5 診断・停止・集計                                                   | [windows-spec.md](windows-spec.md#d-15-5)                 |
| 15.5.1   | 15.5.1 診断スケジュール                                                 | [windows-spec.md](windows-spec.md#d-15-5-1)               |
| 15.6     | 15.6 非同期ストレージ照合                                               | [storage-spec.md](storage-spec.md#d-15-6)                 |
| 15.7     | 15.7 試行予約と予算の復旧                                               | [capture-spec.md](capture-spec.md#d-15-7)                 |
| 15.8     | 15.8 HTTP共通処理と非同期操作                                           | [web-spec.md](web-spec.md#d-15-8)                         |
| 15.9     | 15.9 UIインタラクション・検証基盤の設計境界                             | [web-spec.md](web-spec.md#d-15-9)                         |
| 15.10    | 15.10 可観測性・診断・テスト支援                                        | [windows-spec.md](windows-spec.md#d-15-10)                |
| 15.11    | 15.11 Windowsクライアント・トレイの実装設計                             | [tray-spec.md](tray-spec.md#d-15-11)                      |
| 16       | 16. 永続データモデル制約                                                | [storage-spec.md](storage-spec.md#d-16)                   |
| 16.1     | 16.1 設定・表示順・診断の追加制約                                       | [storage-spec.md](storage-spec.md#d-16-1)                 |
| 16.2     | 16.2 外部境界・診断・操作の制約                                         | [storage-spec.md](storage-spec.md#d-16-2)                 |
| 17       | 17. HTTP・CLI契約                                                       | [web-spec.md](web-spec.md#d-17)                           |
| 17 CLI   | CLI固定契約                                                             | [windows-spec.md](windows-spec.md#d-17-cli)               |
| 17 HTTP  | HTTP詳細契約                                                            | [web-spec.md](web-spec.md#d-17-http)                      |
| 17.1     | 17.1 読取と操作状態の契約                                               | [windows-spec.md](windows-spec.md#d-17-1)                 |
| 17.2     | 17.2 共通詳細契約（全管理API）                                          | [web-spec.md](web-spec.md#d-17-2)                         |
| 17.3     | 17.3 診断JSON                                                           | [windows-spec.md](windows-spec.md#d-17-3)                 |
| 18       | 18. 業務操作・状態遷移契約                                              | [capture-spec.md](capture-spec.md#d-18)                   |
| 18.1     | 18.1 削除・SRT・保存の契約                                              | [storage-spec.md](storage-spec.md#d-18-1)                 |
| 18.2     | 18.2 障害・競合時の追加契約                                             | [capture-spec.md](capture-spec.md#d-18-2)                 |
| 18.3     | 18.3 音声・ASS業務契約                                                  | [subtitle-spec.md](subtitle-spec.md#d-18-3)               |
| 18.4     | 18.4 設定・監視・表示・停止の詳細契約                                   | [settings-spec.md](settings-spec.md#d-18-4)               |
| 18.5     | 18.5 外部境界・照合・復旧の業務契約                                     | [capture-spec.md](capture-spec.md#d-18-5)                 |
| 19       | 19. 外部連携・実環境の実現性調査と採用条件                              | [capture-spec.md](capture-spec.md#d-19)                   |
| 19.1     | 19.1 実証計画                                                           | [capture-spec.md](capture-spec.md#d-19-1)                 |
| 19.2     | 19.2 監視・品質・診断の実証計画                                         | [capture-spec.md](capture-spec.md#d-19-2)                 |
| 19.3     | 19.3 外部契約と現環境の確認項目                                         | [capture-spec.md](capture-spec.md#d-19-3)                 |
| 19.4     | 19.4 事前調査と採用実証の分離                                           | [capture-spec.md](capture-spec.md#d-19-4)                 |
| 20       | 20. 再試行・削除・操作受付・署名枠の境界設計                            | [capture-spec.md](capture-spec.md#d-20)                   |
| 22       | 22. 導入・運用手順の設計と実装後の確認                                  | [windows-spec.md](windows-spec.md#d-22)                   |

<a id="ui-ids"></a>

## UIID（U）

| ID     | 節                                                   | 参照先                                                    |
| ------ | ---------------------------------------------------- | --------------------------------------------------------- |
| 1      | 1. 適用範囲と確定前提                                | [ui-spec.md](ui-spec.md#u-1)                              |
| 2      | 2. 優先リファレンスに基づくデザイン課題              | [design-system.md](design-system.md#u-2)                  |
| 2.1    | 2.1 デザイン課題の検討手順                           | [design-system.md](design-system.md#u-2-1)                |
| 2.2    | 2.2 ビジュアルの裁量と確定制約                       | [design-system.md](design-system.md#u-2-2)                |
| 2.3    | 2.3 新デザインの品質基準                             | [design-system.md](design-system.md#u-2-3)                |
| 2.3.1  | 2.3.1 品質評価の観点                                 | [design-system.md](design-system.md#u-2-3-1)              |
| 2.4    | 2.4 設計自由度の扱い                                 | [design-system.md](design-system.md#u-2-4)                |
| 2.5    | 2.5 説明文に依存しないUI（構造的自己説明性）         | [design-system.md](design-system.md#u-2-5)                |
| 2.6    | 2.6 AI生成UIの定型化・過剰装飾を防ぐ                 | [design-system.md](design-system.md#u-2-6)                |
| 2.7    | 2.7 UI文言：必要なラベルは残し、冗長な説明だけを削る | [design-system.md](design-system.md#u-2-7)                |
| 2.8    | 2.8 情報デザインの共通契約                           | [design-system.md](design-system.md#u-2-8)                |
| 2.9    | 2.9 UI参照候補と適用境界（REFERENCE）                | [design-system.md](design-system.md#u-2-9)                |
| 2.10   | 2.10 デザイントークンの標準基準（重点）              | [design-system.md](design-system.md#u-2-10)               |
| 2.10.1 | 2.10.1 タイポグラフィ                                | [design-system.md](design-system.md#u-2-10-1)             |
| 2.10.2 | 2.10.2 余白・角丸・寸法                              | [design-system.md](design-system.md#u-2-10-2)             |
| 2.10.3 | 2.10.3 単一ライトテーマの色                          | [design-system.md](design-system.md#u-2-10-3)             |
| 2.11   | 2.11 恒久的なUI設計原則（DESIGN）                    | [design-system.md](design-system.md#u-2-11)               |
| 3      | 3. 情報アーキテクチャ：6つの主要ナビ＋下位ビュー     | [ui-spec.md](ui-spec.md#u-3)                              |
| 3.1    | 3.1 「主要ナビゲーション数」と「画面数」を分ける     | [ui-spec.md](ui-spec.md#u-3-1)                            |
| 3.2    | 3.2 主要ナビと下位ビューの階層                       | [ui-spec.md](ui-spec.md#u-3-2)                            |
| 3.3    | 3.3 画面を分ける判断基準                             | [ui-spec.md](ui-spec.md#u-3-3)                            |
| 3.4    | 3.4 共通アプリケーションシェル（重点）               | [design-system.md](design-system.md#u-3-4)                |
| 3.5    | 3.5 共通シェルの情報配置契約                         | [design-system.md](design-system.md#u-3-5)                |
| 4      | 4. 情報の階層と画面間の動線                          | [ui-spec.md](ui-spec.md#u-4)                              |
| 4.1    | 4.1 共通のデータ粒度                                 | [ui-spec.md](ui-spec.md#u-4-1)                            |
| 4.2    | 4.2 代表的なタスクフロー                             | [ui-spec.md](ui-spec.md#u-4-2)                            |
| 4.3    | 4.3 配信セッションの扱い                             | [ui-spec.md](ui-spec.md#u-4-3)                            |
| 5      | 5. 共通の状態表現・情報鮮度                          | [design-system.md](design-system.md#u-5)                  |
| 5.1    | 5.1 状態の原則                                       | [design-system.md](design-system.md#u-5-1)                |
| 5.2    | 5.2 典型的な表示パターン                             | [design-system.md](design-system.md#u-5-2)                |
| 5.3    | 5.3 状態の強調と文言                                 | [design-system.md](design-system.md#u-5-3)                |
| 5.4    | 5.4 自動更新と表示の鮮度                             | [web-spec.md](web-spec.md#u-5-4)                          |
| 5.4.1  | 5.4.1 安定した識別子による表示状態の復元             | [web-spec.md](web-spec.md#u-5-4-1)                        |
| 5.4.2  | 5.4.2 利用者操作と自動更新のフォーカス契約           | [design-system.md](design-system.md#u-5-4-2)              |
| 5.5    | 5.5 状態インジケーターと時間表示の文法               | [design-system.md](design-system.md#u-5-5)                |
| 5.6    | 5.6 共通状態表示変換器                               | [web-spec.md](web-spec.md#u-5-6)                          |
| 6      | 6. 共通コンポーネントとインタラクション              | [design-system.md](design-system.md#u-6)                  |
| 6.1    | 6.1 共通コンポーネント                               | [design-system.md](design-system.md#u-6-1)                |
| 6.1.1  | 6.1.1 共通部品の視覚文法（重点）                     | [design-system.md](design-system.md#u-6-1-1)              |
| 6.2    | 6.2 操作結果と二重送信の防止                         | [design-system.md](design-system.md#u-6-2)                |
| 6.2.1  | 6.2.1 操作結果の確定と受付照合                       | [web-spec.md](web-spec.md#u-6-2-1)                        |
| 6.3    | 6.3 通知と障害                                       | [design-system.md](design-system.md#u-6-3)                |
| 6.3.1  | 6.3.1 通知のライフサイクル                           | [design-system.md](design-system.md#u-6-3-1)              |
| 6.4    | 6.4 危険な操作と未保存変更                           | [design-system.md](design-system.md#u-6-4)                |
| 6.4.1  | 6.4.1 共通操作部品のキーボード文法                   | [design-system.md](design-system.md#u-6-4-1)              |
| 6.5    | 6.5 数値・日時・単位                                 | [design-system.md](design-system.md#u-6-5)                |
| 6.5.1  | 6.5.1 日時・経過時間の表示契約                       | [design-system.md](design-system.md#u-6-5-1)              |
| 6.6    | 6.6 複合セル・検索・共通デザインシステム             | [design-system.md](design-system.md#u-6-6)                |
| 6.7    | 6.7 URL・ブラウザ履歴の状態契約                      | [web-spec.md](web-spec.md#u-6-7)                          |
| 7      | 7. ホーム（`/`）                                     | [ui-spec.md](ui-spec.md#u-7)                              |
| 7.1    | 7.1 主な役割                                         | [ui-spec.md](ui-spec.md#u-7-1)                            |
| 7.2    | 7.2 情報の優先順位                                   | [ui-spec.md](ui-spec.md#u-7-2)                            |
| 7.2.1  | 7.2.1 URL録画と取得操作                              | [ui-spec.md](ui-spec.md#u-7-2-1)                          |
| 7.3    | 7.3 補足診断の配置                                   | [ui-spec.md](ui-spec.md#u-7-3)                            |
| 7.4    | 7.4 録画中・容量の表示契約                           | [ui-spec.md](ui-spec.md#u-7-4)                            |
| 8      | 8. 配信者一覧（`/streamers`）                        | [ui-spec.md](ui-spec.md#u-8)                              |
| 8.1    | 8.1 一覧の構造                                       | [ui-spec.md](ui-spec.md#u-8-1)                            |
| 8.1.1  | 8.1.1 一覧の列グループと行操作                       | [ui-spec.md](ui-spec.md#u-8-1-1)                          |
| 8.1.2  | 8.1.2 カスタム順の操作品質                           | [ui-spec.md](ui-spec.md#u-8-1-2)                          |
| 8.1.3  | 8.1.3 統合詳細パネル                                | [ui-spec.md](ui-spec.md#u-8-1-3)                          |
| 8.1.4  | 8.1.4 統合詳細パネルの時間帯・声の節                | [ui-spec.md](ui-spec.md#u-8-1-4)                          |
| 8.2    | 8.2 追加・編集                                       | [ui-spec.md](ui-spec.md#u-8-2)                            |
| 9      | 9. 録画履歴（`/recordings`）・セッション詳細         | [ui-spec.md](ui-spec.md#u-9)                              |
| 9.1    | 9.1 一覧は録画セッション単位                         | [ui-spec.md](ui-spec.md#u-9-1)                            |
| 9.1.1  | 9.1.1 セッション一覧の比較軸                         | [ui-spec.md](ui-spec.md#u-9-1-1)                          |
| 9.1.2  | 9.1.2 複数選択と一括処理                             | [ui-spec.md](ui-spec.md#u-9-1-2)                          |
| 9.2    | 9.2 配信セッション詳細の情報順                       | [ui-spec.md](ui-spec.md#u-9-2)                            |
| 9.2.1  | 9.2.1 概要の並列比較と次の操作                       | [ui-spec.md](ui-spec.md#u-9-2-1)                          |
| 9.3    | 9.3 セグメント・SRT・欠損の見せ方                    | [ui-spec.md](ui-spec.md#u-9-3)                            |
| 9.3.1  | 9.3.1 セグメントを親とする成果物のまとまり           | [ui-spec.md](ui-spec.md#u-9-3-1)                          |
| 9.4    | 9.4 外部動画の取り込みと表示                         | [ui-spec.md](ui-spec.md#u-9-4)                            |
| 10     | 10. コメント原文と横断検索（タイムライン・`/search`） | [ui-spec.md](ui-spec.md#u-10)                             |
| 10.1   | 10.1 画面の役割                                      | [ui-spec.md](ui-spec.md#u-10-1)                           |
| 10.2   | 10.2 検索・結果                                      | [ui-spec.md](ui-spec.md#u-10-2)                           |
| 10.2.1 | 10.2.1 本文を中心とする閲覧構造                      | [ui-spec.md](ui-spec.md#u-10-2-1)                         |
| 10.3   | 10.3 SRTへの導線                                     | [ui-spec.md](ui-spec.md#u-10-3)                           |
| 10A    | 10A. 字幕の状態と区間のタイムライン（要求§11.9）     | [ui-spec.md](ui-spec.md#u-10a)                            |
| 11     | 11. システム状態（`/system`）                        | [ui-spec.md](ui-spec.md#u-11)                             |
| 11.1   | 11.1 ホーム・ログとの責務分離                      | [ui-spec.md](ui-spec.md#u-11-1)                           |
| 11.2   | 11.2 異常の要約と診断情報                            | [ui-spec.md](ui-spec.md#u-11-2)                           |
| 11.3   | 11.3 機能別ヘルスと収集統計                          | [ui-spec.md](ui-spec.md#u-11-3)                           |
| 11.4   | 11.4 ストレージ照合の操作                            | [ui-spec.md](ui-spec.md#u-11-4)                           |
| 11.5   | 11.5 診断の比較軸と照合分類                          | [ui-spec.md](ui-spec.md#u-11-5)                           |
| 12     | 12. ログ（`/system/logs`）                                  | [ui-spec.md](ui-spec.md#u-12)                             |
| 12.1   | 12.1 画面の役割と表示範囲                            | [ui-spec.md](ui-spec.md#u-12-1)                           |
| 12.2   | 12.2 検索・絞り込み・閲覧                            | [ui-spec.md](ui-spec.md#u-12-2)                           |
| 12.3   | 12.3 システム状態・録画履歴との双方向導線            | [ui-spec.md](ui-spec.md#u-12-3)                           |
| 12.4   | 12.4 情報鮮度・安全性と機能範囲                      | [ui-spec.md](ui-spec.md#u-12-4)                           |
| 12.5   | 12.5 ログの情報階層                                  | [ui-spec.md](ui-spec.md#u-12-5)                           |
| 13     | 13. 設定（`/settings`）                              | [ui-spec.md](ui-spec.md#u-13)                             |
| 13.1   | 13.1 セクション構成                                  | [ui-spec.md](ui-spec.md#u-13-1)                           |
| 13.2   | 13.2 サービス別監視設定の案内                        | [ui-spec.md](ui-spec.md#u-13-2)                           |
| 13.3   | 13.3 フォント選択とプレビュー                        | [ui-spec.md](ui-spec.md#u-13-3)                           |
| 13.4   | 13.4 保存と反映                                      | [ui-spec.md](ui-spec.md#u-13-4)                           |
| 13.5   | 13.5 音声字幕の設定                                  | [ui-spec.md](ui-spec.md#u-13-5)                           |
| 13.6   | 13.6 設定行・カテゴリ内ナビと保存状態                | [ui-spec.md](ui-spec.md#u-13-6)                           |
| 13.6.1 | 13.6.1 設定画面の標準レイアウト（重点）              | [ui-spec.md](ui-spec.md#u-13-6-1)                         |
| 13.7   | 13.7 フォーム変更・検証・離脱の契約                  | [ui-spec.md](ui-spec.md#u-13-7)                           |
| 14     | 14. PC対応・アクセシビリティ                         | [design-system.md](design-system.md#u-14)                 |
| 14.1   | 14.1 対応幅                                          | [design-system.md](design-system.md#u-14-1)               |
| 14.2   | 14.2 WCAG 2.2を参考にしたUI                         | [design-system.md](design-system.md#u-14-2)               |
| 14.3   | 14.3 情報デザインのストレス検証                      | [verification-catalog.md](verification-catalog.md#u-14-3) |
| 14.4   | 14.4 テスト基盤による独立UIプレビュー                | [verification-catalog.md](verification-catalog.md#u-14-4) |
| 14.5   | 14.5 UI自動品質検査と証跡                            | [verification-catalog.md](verification-catalog.md#u-14-5) |
| 15     | 15. デザイン探索・承認・実装手順                     | [ui-spec.md](ui-spec.md#u-15)                             |
| 15.1   | 15.1 採用後のUI実装と反復改善                        | [ui-spec.md](ui-spec.md#u-15-1)                           |
| 16     | 16. UI受け入れ基準                                   | [verification-catalog.md](verification-catalog.md#u-16)   |
| 16.1   | 16.1 情報構造と導線                                  | [verification-catalog.md](verification-catalog.md#u-16-1) |
| 16.2   | 16.2 状態・操作・データの正確さ                      | [verification-catalog.md](verification-catalog.md#u-16-2) |
| 16.3   | 16.3 ビジュアル・表示環境・品質                      | [verification-catalog.md](verification-catalog.md#u-16-3) |
| 16.4   | 16.4 音声字幕・統合ASSの受け入れ                     | [verification-catalog.md](verification-catalog.md#u-16-4) |
| 16.5   | 16.5 設定・検索・診断の受け入れ                      | [verification-catalog.md](verification-catalog.md#u-16-5) |
| 16.6   | 16.6 入力・照合・操作契約の受け入れ                  | [verification-catalog.md](verification-catalog.md#u-16-6) |
| 16.7   | 16.7 終了未確認・結果未確認・抑止の表示補足          | [verification-catalog.md](verification-catalog.md#u-16-7) |
| 16.8   | 16.8 情報デザインの表示契約とストレス検証            | [verification-catalog.md](verification-catalog.md#u-16-8) |
| 16.9   | 16.9 インタラクションとUI品質エンジニアリング        | [verification-catalog.md](verification-catalog.md#u-16-9) |
| 17     | 17. WindowsトレイUI（初期必須）                      | [tray-spec.md](tray-spec.md#u-17)                         |
| 17.1   | 17.1 メニューと操作                                  | [tray-spec.md](tray-spec.md#u-17-1)                       |
| 17.2   | 17.2 状態アイコンと視認性（Web共通資産を含む）       | [tray-spec.md](tray-spec.md#u-17-2)                       |
| 17.2.1 | 17.2.1 共通意匠と表示場所                            | [tray-spec.md](tray-spec.md#u-17-2-1)                     |
| 17.2.2 | 17.2.2 円形6状態・優先順位                           | [tray-spec.md](tray-spec.md#u-17-2-2)                     |
| 17.2.3 | 17.2.3 高DPI・生成資産と配布                         | [tray-spec.md](tray-spec.md#u-17-2-3)                     |
| 17.3   | 17.3 代表受け入れ                                    | [tray-spec.md](tray-spec.md#u-17-3)                       |

<a id="implementation-ids"></a>

## 実装手順ID（I）

| ID         | 節               | 参照先                                                           |
| ---------- | ---------------- | ---------------------------------------------------------------- |
| 1          | 1. 仕様と裁量    | [../prompts/implement.md](../prompts/implement.md#i-1)           |
| 2          | 2. 開発手順      | [../prompts/implement.md](../prompts/implement.md#i-2)           |
| 2 作業群P1 | 最小起動         | [windows-spec.md](windows-spec.md#i-phase-1)                     |
| 2 作業群P2 | 比較選択         | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#i-phase-2) |
| 2 作業群P3 | 早期録画・TikTok | [capture-spec.md](capture-spec.md#i-phase-3)                     |
| 2 作業群P4 | ツイキャス       | [capture-spec.md](capture-spec.md#i-phase-4)                     |
| 2 作業群P5 | Web              | [web-spec.md](web-spec.md#i-phase-5)                             |
| 2 作業群P6 | 字幕             | [subtitle-spec.md](subtitle-spec.md#i-phase-6)                   |
| 2 作業群P7 | Windows・保全    | [windows-spec.md](windows-spec.md#i-phase-7)                     |
| 2 作業群P8 | 統合             | [verification.md](verification.md#i-phase-8)                     |
| 3          | 3. 検証と安全    | [verification.md](verification.md#i-3)                           |
| 4          | 4. 完了条件      | [verification.md](verification.md#i-4)                           |

<a id="agent-ids"></a>

## 共通規則ID（A）

| ID  | 節                                           | 参照先                                 |
| --- | -------------------------------------------- | -------------------------------------- |
| 1   | 1. 目的・基本方針                            | [../AGENTS.md](../AGENTS.md#a-1)       |
| 2   | 2. 共通言語・開発規則                        | [../AGENTS.md](../AGENTS.md#a-2)       |
| 3   | 3. 正本文書と参照方法                        | [../AGENTS.md](../AGENTS.md#a-3)       |
| 3.1 | 3.1 仕様を変える実装時の正本同期             | [../AGENTS.md](../AGENTS.md#a-3-1)     |
| 4   | 4. 実装・完成原則                            | [../AGENTS.md](../AGENTS.md#a-4)       |
| 5   | 5. 安全性・許可・証跡境界                    | [../AGENTS.md](../AGENTS.md#a-5)       |
| 6   | 6. 担当機能別の参照先                        | [../AGENTS.md](../AGENTS.md#a-6)       |
| 7   | 7. コミットメッセージ                        | [../AGENTS.md](../AGENTS.md#a-7)       |
| 8   | 8. 参照実装の積極的・選択的利用（REFERENCE） | [product-spec.md](product-spec.md#a-8) |

<a id="tool-ids"></a>

## ツール操作ID（G）

| ID  | 節                                                               | 参照先                                                         |
| --- | ---------------------------------------------------------------- | -------------------------------------------------------------- |
| 1   | 1. 実行環境・使い方                                              | [../prompts/README.md](../prompts/README.md#g-1)               |
| 1.1 | 1.1 使用モデルと共通ルール                                       | [../prompts/README.md](../prompts/README.md#g-1-1)             |
| 1.2 | 1.2 GoalとPlanの使い分け                                         | [../prompts/README.md](../prompts/README.md#g-1-2)             |
| 1.3 | 1.3 任意：初期実装前の短いPlan                                   | [../prompts/README.md](../prompts/README.md#g-1-3)             |
| 2   | 2. 初期一気通貫実装（4ツール共通・標準）                         | [../prompts/README.md](../prompts/README.md#g-2)               |
| 2.1 | 2.1 試験許可（必要に応じて通常メッセージで追加）                 | [../prompts/README.md](../prompts/README.md#g-2-1)             |
| 3   | 3. UIの比較・選択後の継続                                        | [../prompts/README.md](../prompts/README.md#g-3)               |
| 3.0 | 3.0 タイプを選択した場合（採用ではない・通常メッセージ）         | [../prompts/README.md](../prompts/README.md#g-3-0)             |
| 3.1 | 3.1 採用案を決定した場合（通常メッセージ）                       | [../prompts/README.md](../prompts/README.md#g-3-1)             |
| 3.2 | 3.2 第1段階を不採用とする場合（通常メッセージ）                  | [../prompts/README.md](../prompts/README.md#g-3-2)             |
| 3.3 | 3.3 第2段階を不採用とする場合（通常メッセージ）                  | [../prompts/README.md](../prompts/README.md#g-3-3)             |
| 4   | 4. 中断・再開                                                    | [../prompts/README.md](../prompts/README.md#g-4)               |
| 4.1 | 4.1 ツール別のGoal操作                                           | [../prompts/README.md](../prompts/README.md#g-4-1)             |
| 4.2 | 4.2 使用量制限・強制中断・コンテキスト圧縮後                     | [../prompts/README.md](../prompts/README.md#g-4-2)             |
| 4.3 | 4.3 難解な問題・進捗が停滞した場合（通常メッセージ）             | [../prompts/README.md](../prompts/README.md#g-4-3)             |
| 4.4 | 4.4 チェックポイント保存（任意）と計画的な担当交代（交代時必須） | [../prompts/README.md](../prompts/README.md#g-4-4)             |
| 5   | 5. 初期完成後のUI単独変更（任意）                                | [../prompts/README.md](../prompts/README.md#g-5)               |
| 5.1 | 5.1 全面再設計（REDESIGN）                                       | [../prompts/README.md](../prompts/README.md#g-5-1)             |
| 5.2 | 5.2 採用デザイン内の局所改善（REFINE）                           | [../prompts/README.md](../prompts/README.md#g-5-2)             |
| 6   | 6. 終了時の確認                                                  | [../prompts/README.md](../prompts/README.md#g-6)               |
| 7   | 7. 参考（公式資料）                                              | [../prompts/README.md](../prompts/README.md#g-7)               |
| 9   | 9. 4ツール・ハイブリッド実装                                     | [../prompts/README.md](../prompts/README.md#hybrid-four-tools) |
| 10  | 10. 独立横断レビュー・修正・再レビュー                           | [../prompts/README.md](../prompts/README.md#review-workflow)   |

<a id="redesign-ids"></a>

## UI実装手順ID（X）

| ID  | 節                                            | 参照先                                                       |
| --- | --------------------------------------------- | ------------------------------------------------------------ |
| 1   | 対象とモード                                  | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-1)   |
| 2   | 2. デザイン課題                               | [design-system.md](design-system.md#x-2)                     |
| 3   | 3. 探索・選択・実装                           | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-3)   |
| 3.1 | 3.1 現状把握                                  | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-3-1) |
| 3.2 | 3.2 参照実装の積極的・選択的利用（REFERENCE） | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-3-2) |
| 3.3 | 3.3 2段階デザイン比較仕様                     | [design-system.md](design-system.md#x-3-3)                   |
| 3.4 | 3.4 採用案の決定                              | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-3-4) |
| 3.5 | 3.5 デザインシステム                          | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-3-5) |
| 3.6 | 3.6 実装・確認                                | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-3-6) |
| 3.7 | 3.7 独立レビュー                              | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-3-7) |
| 3.8 | 3.8 完了・再開                                | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-3-8) |
| 4   | 4. 最終指示                                   | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#x-4)   |

<a id="b-block-51"></a>

## 文書・機能の参照表（必要時検索）

詳細索引は[仕様索引](spec-index.md) の「機能着手時の参照導線」を使用する。特に次を確認する。

| 担当                       | 参照節                                                    |
| -------------------------- | --------------------------------------------------------- |
| 監視・録画・コメント・字幕 | 要求§4〜10、設計§9・13〜14・15.7・16・18                  |
| 設定・Web・SSE             | 要求§11・13、設計§15.1・17、UI§5・8・13〜16               |
| 保全・隔離・復元・Qt       | 要求§14〜15・17、設計§9・15.10〜11・16・20、UI§17         |
| 完成・再開                 | 要求§1.3・17・21・23、実装プロンプト§2・4と中断・再開規定 |

### 文書と機能着手時の参照導線

| 文書                                      | 役割                                                                                           |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------- |
| `AGENTS.md`                               | 全エージェントの共通行動規範・正本参照・安全／Git規則                                          |
| `docs/product-spec.md`                    | 製品の確定機能と安全性                                                                         |
| `docs/ui-spec.md`                         | 画面・情報設計と比較採用の固定条件                                                             |
| `docs/design-system.md`                   | 共通デザイン・表示操作文法・WCAG適合設計                                                       |
| `docs/web-spec.md`                        | Web実装・HTTP・SSE・操作照合                                                                   |
| `docs/spec-index.md` と各機能別正本       | 基本設計・公開API・CLI・診断契約・導入条件                                                     |
| `prompts/implement.md`                    | 一気通貫の開発指示                                                                             |
| `prompts/redesign-ui.md`                  | 独立したUI探索・再設計                                                                         |
| `prompts/review.md`                       | 独立横断レビュー・指摘修正・独立再レビューの実行契約                                           |
| `prompts/README.md`                       | Goal・Plan・試験許可・中断再開の運用                                                           |
| `config.toml`                             | 唯一の配布初期値正本（コメントは単位・範囲・反映時期）。初回生成・限定復旧用。製品から書込不可 |
| `pyproject.toml` / 実装時生成の `uv.lock` | 標準依存定義・解決済みバージョンの正本（スターターにはロックなし）                             |

AGENTS.mdは共通行動規範を一元管理し、製品仕様や作業群の詳細を再掲しない。仕様を変える実装の正本同期はAGENTS.md §3.1に従う。製品要件・技術方式・安全契約は担当機能別正本、画面はui-spec、共通表示・操作文法はdesign-system、Web技術・通信・照合はweb-spec、検証はverification、実装指示はpromptsに置く。製品初期値の変更はルートの配布初期値config.toml／依存ファイルと関連する明示値を同期し、実運用値は保護し、プロンプトでは実装順・確認点と参照先を示す。新しい履歴専用文書や重複チェック表を作らない。

機能着手時の参照導線（全節の再読込・全観点の試験化は不要）：

| 作業                         | 要求                    | 設計・UI                                                                                                        | 実装順                                                                    |
| ---------------------------- | ----------------------- | --------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| 最小起動・隔離・依存         | §2、§11.8、§15.2.1、§17 | 設計§10.1.1、§15.10、§17                                                                                        | 作業群P1、3/4早期実証                                                     |
| TikTok・ツイキャス監視／取得 | §4〜8                   | 設計§9、§13、§15.7、§16、§18                                                                                    | 作業群P3/P4                                                               |
| 命名・媒体保全               | §10、§15.2.1            | 設計§9.2、§10.1.1.4、§16、§18.1                                                                                 | 作業群P3/P4、7                                                            |
| Web・SSE・設定               | §11、§13                | [画面](ui-spec.md#u-13)、[共通デザイン](design-system.md)、[HTTP/SSE](web-spec.md#d-17)、UI§3〜16、設計§15、§17 | 作業群P2、5（配信者登録・認証設定はM2で選択前・実通信前に先行しM3へ継承） |
| 字幕・音声・ASS              | §7.7〜7.10              | 設計§14、§18.3、UI§10A                                                                                          | 作業群P3/P4、6                                                            |
| Qt・運用・復元・診断         | §14〜15                 | 設計§15.5〜15.11、§22、UI§17                                                                                    | CLI成立後に最小疎通、作業群P7で完成                                       |
| 完成・成果物                 | §1.3、§17、§21、§23     | UI§16〜17、設計§22                                                                                              | 作業群P8                                                                  |

共通の読み方は要求§1.3。固定機能・安全条件・公開契約は維持し、内部構造・検証方法は等価な簡易方式を採用する。再掲を別タスクにせず、最初の実録画までの距離を短くする。

## UI・Webの横断節（論理IDの補助導線）

- [d-15-3-collection](capture-spec.md#d-15-3-collection)
- [d-15-3-subtitle](subtitle-spec.md#d-15-3-subtitle)
- [speech-cancel](subtitle-spec.md#speech-cancel)
- [d-15-9-verification](verification-catalog.md#d-15-9-verification)
- [d-web-acceptance](verification-catalog.md#d-web-acceptance)
- [d-web-safe-operations](web-spec.md#d-web-safe-operations)
- [d-web-state-freshness](web-spec.md#d-web-state-freshness)
- [d-web-state-visual](design-system.md#d-web-state-visual)
- [d-web-ui-implementation](ui-spec.md#d-web-ui-implementation)
- [u-15-comparison-verification](verification-catalog.md#u-15-comparison-verification)
- [u-5-4-display](design-system.md#u-5-4-display)
- [u-5-4-screen](ui-spec.md#u-5-4-screen)
- [extended-ass-status](extended-ass-spec.md#extended-ass-status)
- [extended-ass-flow](extended-ass-spec.md#extended-ass-flow)
- [extended-ass-artifacts](extended-ass-spec.md#extended-ass-artifacts)
- [extended-ass-states](extended-ass-spec.md#extended-ass-states)
- [extended-ass-cancel](extended-ass-spec.md#extended-ass-cancel)
- [speaker-profile-candidates](extended-ass-spec.md#speaker-profile-candidates)
- [extended-ass-acceptance](extended-ass-spec.md#extended-ass-acceptance)
- [extended-ass-preview](extended-ass-design.md#extended-ass-preview)
- [extended-ass-http](extended-ass-design.md#extended-ass-http)
- [extended-ass-pipeline](extended-ass-design.md#extended-ass-pipeline)
- [extended-ass-format](extended-ass-design.md#extended-ass-format)
- [extended-ass-runtime](extended-ass-design.md#extended-ass-runtime)
- [extended-ass-eval](extended-ass-design.md#extended-ass-eval)
- [speech-sample-eval](extended-ass-design.md#speech-sample-eval)
- [speech-next-eval-plan](extended-ass-design.md#speech-next-eval-plan)
- [speech-next-eval-de](extended-ass-design.md#speech-next-eval-de)
- [speech-next-eval-de-result](extended-ass-design.md#speech-next-eval-de-result)
- [speech-e1-onnx-probe](extended-ass-design.md#speech-e1-onnx-probe)
- [subtitle-alignment](subtitle-spec.md#subtitle-alignment)
- [extended-ass-poc-decisions](extended-ass-design.md#extended-ass-poc-decisions)
- [speaker-profile-direction](extended-ass-design.md#speaker-profile-direction)
- [speaker-profile-stage0](extended-ass-design.md#speaker-profile-stage0)
- [speaker-profile-stage2-eval](extended-ass-design.md#speaker-profile-stage2-eval)
- [speaker-profile-stage1-eval](extended-ass-design.md#speaker-profile-stage1-eval)
- [speaker-profile-stage1-field](extended-ass-design.md#speaker-profile-stage1-field)
- [speaker-profile-stage1-mixed](extended-ass-design.md#speaker-profile-stage1-mixed)
- [speaker-profile-stage1-order](extended-ass-design.md#speaker-profile-stage1-order)
- [speaker-profile-auto](extended-ass-design.md#speaker-profile-auto)
- [speaker-profile-auto-audit](extended-ass-design.md#speaker-profile-auto-audit)
- [speaker-profile-map](extended-ass-design.md#speaker-profile-map)
- [r-7-9-auto-overlap](subtitle-spec.md#r-7-9-auto-overlap)
- [d-speaker-profiles](storage-spec.md#d-speaker-profiles)
- [d-web-speaker-profile](web-spec.md#d-web-speaker-profile)
- [d-web-external-video](web-spec.md#d-web-external-video)
- [r-external-video](product-spec.md#r-external-video)
- [external-video-verification](verification.md#external-video-verification)
- [external-video-acceptance](verification-catalog.md#external-video-acceptance)

## 担当正本

| 正本                        | 責務                                            |
| --------------------------- | ----------------------------------------------- |
| `product-spec.md`           | 製品範囲・標準技術・安全不変条件                |
| `capture-spec.md`           | 監視・録画・コメント・外部通信                  |
| `subtitle-spec.md`          | 3種字幕（SRT・ASS）・後処理                     |
| `extended-ass-spec.md`      | 拡張ASSの機能・操作・受入条件                    |
| `extended-ass-design.md`    | 拡張ASSの処理・HTTP・成果物・比較検証            |
| `storage-spec.md`           | DB・媒体・容量・保全・復元                      |
| `settings-spec.md`          | 設定・秘密・型・反映                            |
| `ui-spec.md`                | 主要6画面・情報設計・画面固有操作・比較採用条件 |
| `design-system.md`          | 共通デザイン・状態・操作文法・WCAG適合設計      |
| `web-spec.md`               | Web実装・HTTP・SSE・操作照合・ブラウザ状態      |
| `windows-spec.md`           | Windows起動・診断・運用・Python保守             |
| `tray-spec.md`              | Qtトレイ・登録・共通アイコン                    |
| `verification.md`           | 完成契約・許可・成果物                          |
| `verification-catalog.md`   | 詳細検証・障害・利用シナリオ                    |
| `../prompts/README.md`      | 利用者向けエージェント操作・全プロンプト        |
| `../prompts/implement.md`   | 初期実装の実行指示                              |
| `../prompts/redesign-ui.md` | UI探索・選択・採用後の実行指示                  |
| `../prompts/review.md`           | 独立レビュー・指摘対応の実行契約                |
| `../prompts/practical-review.md` | 個人利用の実用観点レビュー用プロンプト          |
| `spec-index.md`                  | 参照ID・正本の索引                              |

## 横断契約の担当

| 契約                                     | 正本                                                                                                   |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| 製品採否・共通安全・技術構成             | [product-spec.md](product-spec.md)                                                                     |
| 外部配信・録画・コメント・外部枠         | [capture-spec.md](capture-spec.md)                                                                     |
| 字幕自動処理・再生成                     | [subtitle-spec.md](subtitle-spec.md)                                                                   |
| 媒体保全・DB・削除・復元                 | [storage-spec.md](storage-spec.md)                                                                     |
| 108キー・主要19キー・秘密                 | [settings-spec.md](settings-spec.md)                                                                   |
| 画面・情報設計・比較採用の固定結果       | [ui-spec.md](ui-spec.md)                                                                               |
| 共通デザイン・状態・アクセシビリティ設計 | [design-system.md](design-system.md)                                                                   |
| Web技術・HTTP・SSE・操作照合             | [web-spec.md](web-spec.md)                                                                             |
| UI比較と採用後の検証                     | [verification-catalog.md](verification-catalog.md#u-14-5)                                              |
| UI比較・採用後の実装指示                 | [../prompts/redesign-ui.md](../prompts/redesign-ui.md#i-phase-2)、[web-spec.md](web-spec.md#i-phase-5) |
| Windows・CLI・診断・Python保守           | [windows-spec.md](windows-spec.md)                                                                     |
| Qt・登録・共通アイコン                   | [tray-spec.md](tray-spec.md)                                                                           |
| 三軸・5状態・検証・成果物                | [verification.md](verification.md)                                                                     |
| Goal・Plan・再開                         | [プロンプトガイド](../prompts/README.md)                                                               |
| 初期実装・作業群                         | [実装指示](../prompts/implement.md)                                                                    |
