# t3-orchestrator

T3 Code 上で複数リポジトリ・複数マシン（Windows / WSL / Linux サーバー / 会社 PC）を横断指揮するための軽量 Control Tower リポジトリです。

## 要件

- Python **3.10 以上**（外部パッケージ不要・標準ライブラリのみで動作）

## 特徴

1. **自宅・会社共用の 2 層分離**:
   - Git 管理層にはフレームワーク・最小権限設定・汎用スキル・安全な移行スクリプトのみを収録し、ホスト名・プロジェクト ID・案件メモは一切含めません。
   - 拠点固有の台帳や進行中案件はすべて Git 管理外の `workspace/` に保持し、`scripts/check_no_site_data.py` と GitHub Actions CI で拠点情報の混入を機械検査します。
2. **プロンプトインジェクション耐性を考慮した最小権限プロファイル**:
   - `.pi/extensions/pi-permission-system/config.json` では日常の返信・キュー・詰まり確認（`t3_thread_send` / `t3_queue` / `t3_pending_request`）のみを `allow` とし、定期ジョブ作成（`schedule_task`）・新規 clone / プロジェクト変更（`t3_project_*`）・添付持ち出し（`t3_attachment_*`）は人間承認（`ask`）を維持します。
3. **非 Git プロジェクトの安全なホスト間コピー（`scripts/host_transfer.py`）**:
   - `.git` および `node_modules` / `.venv` 等の自動除外（`--include-git` 指定時も `.git/hooks` は強制除外・`.git/config` は秘密検査対象）。
   - `.env` / `*.env` / 秘密鍵 / `.ssh/*` / `.aws/*` 等の誤送信ブロック（フェイルクローズ、明示許可時は `0600` 展開）。
   - Windows 予約名・NTFS 代替データストリーム（`:`）・Reparse Point（junction）・大文字小文字衝突・Tar Slip・既存 symlink 脱出の事前拒否と、一時ファイル上での SHA-256 検証後アトミック置換。

## 初期セットアップ（自宅・会社共通）

```sh
git clone https://github.com/applejxd/t3-orchestrator.git
cd t3-orchestrator
# Linux / WSL / macOS:
python3 scripts/bootstrap_workspace.py
# Windows (PowerShell / cmd):
py -3 scripts/bootstrap_workspace.py
```

1. T3 Code で `t3-orchestrator` フォルダをプロジェクト登録します。
2. スレッドを 1 本開いて `/trust` でこのフォルダを信頼します。
3. 「環境を同期して」と指示すると、`fleet-sync` スキルが現拠点の `workspace/registry/` を自動構築します。

## 検証コマンド

```sh
# Linux / WSL / macOS
python3 -m unittest discover -s tests -v
python3 scripts/check_no_site_data.py

# Windows
py -3 -m unittest discover -s tests -v
py -3 scripts/check_no_site_data.py
```
