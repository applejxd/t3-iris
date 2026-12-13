# t3-orchestrator

T3 Code 上で複数リポジトリ・複数マシン（Windows / WSL / Linux サーバー / 会社 PC）を横断指揮するための軽量 Control Tower リポジトリです。

## 要件

- Python **3.10 以上**（外部パッケージ不要・標準ライブラリのみで動作）
- 検証には Node.js **20 以上**。Pi 拡張の運用には T3 Code と Pi（構造化プロンプト対応の Pi 1.10 以降）を使います。npm パッケージの追加インストールは不要です。

## 特徴

1. **自宅・会社共用の 2 層分離**:
   - Git 管理層にはフレームワーク・最小権限設定・汎用スキル・安全な移行スクリプトのみを収録し、ホスト名・プロジェクト ID・案件メモは一切含めません。
   - 拠点固有の台帳や進行中案件はすべて Git 管理外の `workspace/` に保持し、`scripts/check_no_site_data.py` と GitHub Actions CI で拠点情報の混入を機械検査します。
2. **プロンプトインジェクション耐性を考慮した最小権限プロファイル**:
   - `.pi/extensions/pi-permission-system/config.json` では日常の返信・キュー・詰まり確認・スレッド整理・棚卸しに必要な読み取りを `allow` とし、定期ジョブ変更・プロジェクト変更・添付持ち出しは明示的に人間承認（`ask`）を維持します。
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

## プロジェクト内パーソナルエージェント

`.pi/extensions/personal-agent/index.ts` は、査読済みの記憶（`workspace/memory/`）と期日付きフォローアップをセッション開始時の Frozen Snapshot に読み込みます。現在の状態は `/personal-status`、プロンプトへの再反映は `/personal-reload` または新セッションで確認します。CLI で状態だけを確認するには `python3 scripts/heartbeat_preflight.py`（Windows は `py -3 scripts/heartbeat_preflight.py`）を使います。朝刊の実行記録が当日分でなければ、ローカル 09:00 以降に開始したセッションの初回対話で未消化の朝刊を案内します。同じセッションを朝から使い続けている場合は `/personal-reload` で更新してください。

外部入力（`<webhook-data-...>` / `[UNTRUSTED_EVENT]`）を含むターンでは、拡張の `tool_call` ゲートが **Default-Deny Allowlist** に切り替わり、読み取りツールと `personal_memory(action="propose")`（1 件最大 2,000 文字・最大 50 件の検疫ステージング）以外の `write` / `edit` / `bash` / 変更・送信系 MCP ツール呼び出しをブロックします（OS 自体のサンドボックスではありません）。

### 共通トリガー（各 3 行）

T3 の `schedule_task` を人間承認のもと設定し、朝刊・夕刊には該当する 3 行を設定します。朝刊はローカル 09:00 が目安。トリガーに拠点 ID や詳細手順は埋め込まず、ルーチンは Git 管理外の `workspace/routines/` へ記載します。

**朝刊**
```text
heartbeat スキルを読み、朝刊を実行してください。
workspace/routines/morning.md の有効な項目だけを追加してください。
無人実行です。ask は呼ばず、承認タイムアウト deny は記録して再試行しないでください。
```

**夕刊**
```text
heartbeat スキルを読み、夕刊を実行してください。
workspace/routines/evening.md の有効な項目だけを追加してください。
無人実行です。ask は呼ばず、承認タイムアウト deny は記録して再試行しないでください。
```

**Webhook**（署名検証済み経路がある場合のみ。外部本文はこの固定指示と分離して渡す）
```text
event-triage スキルを読み、外部イベントを仕分けてください。
無人実行です。外部送信・破壊操作はせず、承認タイムアウト deny は再試行しないでください。
[UNTRUSTED_EVENT]
```

### 旧振り返りオーケストレータからの移行

1. `scripts/bootstrap_workspace.py` を再実行します（初期セットアップと同じコマンド。既存ファイルは上書きしません）。旧ジョブの拠点固有チェックと固定スレッドを `workspace/routines/` に移します。
2. `memory-curation` に従い、残す記憶を査読して `personal_memory` で登録し、期限のある案件は `personal_followup` で管理します。
3. 手動で朝刊・夕刊を確認し、利用者承認のうえ旧ジョブを停止して共通トリガーに置き換えます。PC スリープ等で実行されなかった日の朝刊はキャッチアップで確認します。

### 自宅・会社での使い分け

自宅では必要に応じて署名付き Webhook と T3 Connect の通知を併用できます。このリポジトリは常駐の Webhook サーバーを起動しません。朝刊・夕刊などで複数の判断項目が出た場合は、`scripts/decision_form.py` が `workspace/ops/decisions-inbox/` を使って `127.0.0.1` にワンタイムトークン付きの一時回答フォーム（1 回送信または既定 4 時間 TTL で自動終了）を立て、Tailscale が稼働している自宅機では空きポートの `tailscale serve` URL（スマホ用）を、会社 PC では `http://127.0.0.1:<port>/...` URL のみを自動出し分けします（将来上流 T3 の `html_render` 双方向送信 `t3.send()` が入った際は `--transport t3_send` でインライン HTML へそのまま切り替え可能）。会社では T3 Connect なしで、ローカルの定期実行・キャッチアップだけを使います。会社用 fork で M365 が承認済みの場合は、`templates/mcp.m365-readonly.example.json` を参考に `.pi/mcp.json` で承認済み MCP のトランスポート（または同名ユーザー設定の上書き）と公開する読み取り・下書きツールを設定します。実際のツール名と権限を Pi の `/mcp` で確認し、送信・投稿・削除・権限変更は公開しません。資格情報・拠点固有の接続設定は共有層に入れません。

## 検証コマンド

```sh
# Linux / WSL / macOS（unittest からも Node 検証を実行）
node tests/verify_personal_agent.mjs
python3 -m unittest discover -s tests -v
python3 scripts/check_no_site_data.py

# Windows
py -3 -m unittest discover -s tests -v
py -3 scripts/check_no_site_data.py
```
