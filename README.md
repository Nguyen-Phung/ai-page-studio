# AI Page Studio — 生成AIを活用したSNS投稿自動化システム
[![Windows CI](https://github.com/Nguyen-Phung/ai-page-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/Nguyen-Phung/ai-page-studio/actions/workflows/ci.yml)

## 1. プロジェクト概要

Facebookページ1件を対象に、下書き、画像・縦型動画の作成、承認、投稿予約、公開後の振り返りを支援するWindows向けのローカルアプリです。画面は日本語・英語・ベトナム語に対応しています。生成する投稿本文と読み上げは、主にベトナム語を想定しています。

設計の中心は、承認済みの版と送信する版の一致、送信結果が不明な場合の照合、Drive取り込みに失敗した行の再試行です。

## 2. 開発背景・目的

下書き、素材、予約時刻を別々に管理すると、承認した内容と送信する内容がずれることがあります。作成から予約までを一つの画面で追えるようにし、修正後の再確認や送信結果が不明なときの判断を支援します。

## 3. 主な機能

| 機能 | 実装内容 |
| --- | --- |
| コンテンツ作成 | Gemini APIで週単位の下書きを作成。プロンプトとJSONを手動で受け渡す単発作成にも対応。 |
| 画像・動画 | Pillowで画像とフレームを描画し、TTSの読み上げ、字幕、効果音をFFmpegで縦型動画に合成。 |
| Drive取り込み | Google Driveから日別のXLSXを読み取り、事前に承認された本文と行に対応する画像を保存。 |
| 承認・投稿管理 | リビジョン単位で承認。Meta Graph APIの予約・照合と、Meta Business Suite用ZIPの出力に対応。 |
| 振り返り | 公開済み投稿の指標を保存し、形式・時間帯などで集計。生成APIのトークンや設定単価による概算料金も確認可能。 |

## 4. デモ・動作画面

デモでは架空の記事、投稿ステータス、集計値を使い、JSONの取り込みから承認、カレンダー、レポートまでを確認できます。認証情報は不要です。外部APIへの送信を遮断し、通常終了時に一時データを片付けます。

![AI Page Studioの週間概要。架空の投稿が承認状態別に表示されている](docs/demo-images/overview.png)

[投稿作成](docs/demo-images/create.png) · [承認](docs/demo-images/review.png) · [投稿カレンダー](docs/demo-images/calendar.png) · [レポート](docs/demo-images/reports.png) · [デモ手順](docs/demo.md)

## 5. 使用技術

Python 3.13、Streamlit、SQLite、Pillow、FFmpeg、openpyxl、pytest。認証情報はWindows Credential Managerで管理します。

## 6. システム構成

`app.py` が画面、`aic_page/` が生成・メディア・予約・取り込み、SQLiteが投稿とその変更履歴を担当します。`run_weekly.py` からバックグラウンド処理を実行できます。[システム構成と状態遷移](docs/architecture.md)

## 7. 処理フロー

出典取得 → 下書き生成／JSON取り込み → 引用照合 → メディア生成 → 承認 → 予約またはZIP出力 → 照合・指標取得。Drive経由では確認済みの本文と画像を取り込みます。

## 8. 技術的な工夫

- **承認と送信の整合性。** 本文またはメディアを変更すると再承認が必要です。同じ投稿の同時送信をSQLiteの状態更新で防ぎます。
- **再送の制御。** タイムアウトなどで送信結果が不明な投稿は保留します。リモートIDがある場合は状態を照合し、IDが不明な場合は運用者の確認を経て再送できる状態に戻します。
- **取り込みとコスト管理。** Driveの行ごとにDBを確定し、画像保存に失敗した行を再試行できます。生成では使用トークンを記録し、設定に基づいて予算・トークン上限を確認します。

[設計上の判断](docs/design-decisions.md)

## 9. セキュリティ対策

Streamlitは `127.0.0.1` で待ち受けます。認証情報はCredential Managerに保存します。XLSX、画像、復元用ZIPのサイズや構造を確認し、復元時は予約送信を無効にします。[セキュリティと運用上の注意](docs/security.md)

## 10. テスト・品質管理

外部サービスをモック化し、下書きから予約照合までを検証しています。画像・MP4生成テストではPillowとFFmpegを実行します。[テスト](docs/testing.md) にローカルWindowsでの結果とスキップ理由を記載しています。自動検証の設定は [Windows CI](.github/workflows/ci.yml) で確認できます。

コード、テスト、技術文書の作成とレビューの一部にAIコーディングエージェントを活用しました。

## 11. セットアップ・実行方法

Windows x64、Python 3.13を使い、プロジェクトのルートで実行します。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt -c constraints-windows-py313.txt
.\.venv\Scripts\python.exe portfolio_demo.py
```

ブラウザーで `http://127.0.0.1:8501` を開き、サイドバーの `VI / EN / JA` で `ja` を選択します。[通常起動とテスト環境](docs/setup.md)

## 12. 制約事項・今後の改善点

Windowsのローカル環境とFacebookページ1件が対象です。ポートフォリオで確認した外部APIの予約・取得はモックによる検証です。運用する場合は、対象ページの権限とAPIの応答を利用環境で確認してください。
