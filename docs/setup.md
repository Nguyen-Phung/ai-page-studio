# セットアップ

## 動作確認環境

Windows x64とPython 3.13.5で確認しました。`constraints-windows-py313.txt` はこの環境で使用したバージョン一覧です。FFmpegは `imageio-ffmpeg` のWindows wheelに同梱されています。画像内の文字にはWindowsのArialなど、実行環境にあるフォントを使用します。

```powershell
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt -c constraints-windows-py313.txt
.\.venv\Scripts\python.exe -m pip check
```

## デモ起動

```powershell
.\.venv\Scripts\python.exe portfolio_demo.py
```

`http://127.0.0.1:8501` を開きます。ポートが使用中の場合は `--port 8502` を指定できます。次の操作は [デモ手順](demo.md) を参照してください。

## 通常起動

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```

通常起動では既定の `data/` を使用し、環境変数 `AUTOMATIONFACE_DATA_DIR` でデータの場所を変更できます。保存済みの出典を使った手動JSON取り込みはGeminiキーを必要としません。通常起動時の出典取得を止める場合は `AUTOMATIONFACE_NO_AUTO_COLLECT=1` を設定します。

`start.ps1` はプロジェクトルートへ移動して、`PATH` 上の `python` で起動します。再現性を重視する場合は上記の明示的な `venv` 内の実行ファイルを使用します。`install_task.ps1` は現在選択されているPythonでWindowsのタスクを登録します。デモにタスク登録は不要です。通常運用では起動前に対象ページ、権限と予約設定を確認します。

[テスト環境](testing.md) · [データと認証情報](security.md)
