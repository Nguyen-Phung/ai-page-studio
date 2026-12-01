# システム構成

Windows上でStreamlitと日次実行スクリプトが同じ `Store` を利用します。投稿、出典、操作履歴はSQLiteに、生成ファイルはデータフォルダー配下に保存します。

## 1. システム全体構成図

```mermaid
flowchart LR
    User["運用者"] --> UI["Streamlit · app.py"]
    Task["Windows Task Scheduler"] --> Batch["run_weekly.py"]
    UI --> App["aic_page · 投稿管理"]
    Batch --> App
    App --> DB[("SQLite")]
    App --> Files["画像・動画・音声ファイル"]
    App --> Docs["許可された外部資料"]
    App --> Drive["Google Drive · XLSX"]
    App --> Gemini["Gemini API / TTS"]
    App --> Edge["Edge TTS"]
    App --> Meta["Meta Graph API"]
    App --> Telegram["Telegram · 任意通知"]
    Vault["Windows Credential Manager"] --> App
```

## 2. コンテンツ生成フロー

```mermaid
flowchart TD
    Source["出典を取得・保存"] --> Request{"作成経路"}
    Request -->|"週単位"| API["Gemini APIで下書き生成"]
    Request -->|"単発"| Manual["プロンプトを作成して応答JSONを取り込む"]
    API --> Validate["引用・鮮度・文字量・スライドを検査"]
    Manual --> Validate
    Validate -->|"合格"| Draft["下書きとして保存"]
    Validate -->|"不合格"| Feedback["理由を返す"]
    Draft --> Media{"メディア形式"}
    Media --> Image["Pillowで投稿画像を描画"]
    Media --> Reel["TTS・字幕・フレームをFFmpegで合成"]
    Image --> Review["画面で確認・承認"]
    Reel --> Review
```

`sources.py` が保存した出典を `generation.py` と `manual.py` が利用します。週単位の作成は既存の日付・時刻と類似トピックを確認します。メディア処理は `media.py` が形式を振り分けます。動画では音声をフレーム単位に整え、字幕と合わせます。

## 3. 投稿ステータス遷移図

```mermaid
stateDiagram-v2
    state "下書き (pending)" as Pending
    state "承認済み (approved)" as Approved
    state "却下 (rejected)" as Rejected
    state "送信中 (sending)" as Sending
    state "照合待ち (uncertain)" as Uncertain
    state "予約済み (scheduled)" as Scheduled
    state "公開済み (published)" as Published
    [*] --> Pending : 下書きを保存
    [*] --> Approved : 承認済みXLSXの行を取り込む
    Pending --> Approved : 出典と現リビジョンの素材を確認
    Pending --> Rejected : 却下
    Approved --> Rejected : 却下
    Approved --> Pending : 内容または素材を変更
    Rejected --> Pending : 修正・再生成
    Approved --> Sending : API予約の処理権を取得
    Approved --> Scheduled : 手動予約の確認
    Approved --> Published : 手動公開の確認
    Sending --> Scheduled : リモートで予約を確認
    Sending --> Published : リモートで公開を確認
    Sending --> Uncertain : 結果不明または処理失敗
    Scheduled --> Uncertain : 動画処理中・失敗を検知
    Uncertain --> Scheduled : API照合または手動確認
    Uncertain --> Published : API照合または手動確認
    Uncertain --> Pending : 未投稿を確認して保留解除
    Scheduled --> Published : 公開を照合
```

承認は `approved_revision`、メディアは `asset_revision` を持ちます。API予約とZIP出力の前に、現在の `revision` と合うかを確認します。結果不明の投稿は自動送信の対象から外れます。

## 4. 外部API連携フロー

```mermaid
sequenceDiagram
    participant U as 運用者
    participant A as ローカルアプリ
    participant D as SQLite
    participant M as Meta Graph API
    U->>A: 承認済み投稿の予約を要求
    A->>M: Page認証を確認
    A->>D: 予約条件を満たす行をsendingへ更新
    A->>M: メディアをアップロードし予約を要求
    alt リモートIDを取得
        A->>D: リモートIDを記録
        A->>M: 予約・公開状態を照合
        A->>D: 確認結果を保存
    else タイムアウトなどで結果不明
        A->>D: uncertainに更新
        A-->>U: 手動確認または運用者の照合を待つ
    end
```

Reelは開始時に得た動画IDを保存してからファイル送信と完了処理に進みます。画像と通常の動画は別の送信経路です。`insights.py` は公開済み投稿から指標を取得し、利用できる指標を投稿形式ごとに記録します。

## 5. Google Drive取り込みフロー

```mermaid
flowchart TD
    Drive["共有フォルダーから対象日のXLSXを選択"] --> Preflight["ZIP・XML・画像の制限を確認"]
    Preflight --> Rows["行の参照コード・本文・画像を照合"]
    Rows --> Valid{"行の内容は有効か"}
    Valid -->|"無効"| Report["理由を記録して次の行へ"]
    Valid -->|"有効"| Tx["BEGIN IMMEDIATEで重複と予約枠を確認"]
    Tx --> Write["画像を保存してassetとイベントを記録"]
    Write -->|"成功"| Commit["承認済みとしてコミット"]
    Write -->|"失敗"| Rollback["行をロールバックして再試行可能にする"]
```

事前に承認されたファイルを前提とし、本文を組み直さず保存します。ポートフォリオ版のファイル名は `StudioDemo_AI_YYYY-MM-DD.xlsx` です。旧バージョンで画像が残らなかった行は、本文、状態、予約条件が一致した場合に同じ投稿IDへ補完できます。

[設計上の判断](design-decisions.md) · [セキュリティ](security.md)
