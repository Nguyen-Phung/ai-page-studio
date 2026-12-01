# テストと品質管理

## 実行方法

Windows x64、Python 3.13で、プロジェクトルートから実行します。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements-test.txt -c constraints-windows-py313.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q -ra
```

## 確認する内容

| 項目 | テスト内容 |
| --- | --- |
| 投稿の状態 | リビジョンの承認、重複の防止、失敗時の保留と照合、手動確定、バックアップ復元。 |
| Drive取り込み | 架空のXLSXで画像と行を照合。重複、画像保存失敗、再試行、同時実行を確認。 |
| メディア | Pillowによる画像と字幕レイアウト、FFmpegによる実際のMP4生成を確認。TTSの外部応答には代替データを使用。 |
| UI | Streamlit AppTestで日本語・英語・ベトナム語の画面遷移を確認。 |
| 外部連携 | 模擬応答でGemini、Meta、Driveなどの成功・失敗時の処理を確認。 |

## 確認結果

2026年12月2日、Windows x64・Python 3.13.5・pytest 9.2.0で配布候補の全301件を実行し、300件成功、0件失敗、1件スキップでした。スキップは実行アカウントにシンボリックリンクを作成する権限がなかったためです。Pillowの非推奨警告がReelテストで2件出ています。`pip check` は問題を報告しませんでした。
