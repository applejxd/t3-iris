# t3-iris

T3 Code ＋ Pi 上で動く、**ローカル主権・高 EQ の自律型汎用パーソナルエージェント**（兼マルチホスト横断オーケストレータ）リポジトリです。  
GitHub Public で共有できるクリーンな実行器（`t3-iris` 本体）と、自宅・会社それぞれの独立した拠点空間（`workspace/`・Git 管理外）を分離し、**「会社の記憶は会社 PC から出ない、自宅の記憶は自宅の中だけにある」** 物理隔離を実現します。

## 要件

- Python **3.10 以上**（外部パッケージ不要・標準ライブラリのみで動作）
- 検証には Node.js **20 以上**。Pi 拡張の運用には T3 Code と Pi（構造化プロンプト対応の Pi 1.10 以降）を使います。npm パッケージの追加インストールは不要です。

## アーキテクチャ（1 拠点＝1 独立 `workspace/`）

| 層 | 置き場所 | 役割 |
|---|---|---|
| **共有器（Public）** | リポジトリ本体（Git 管理） | スリムな `AGENTS.md`・Pi 拡張・汎用スキル（`.agents/skills/`。Pi と他ハーネスで共用）・`templates/`・安全な補助スクリプト。拠点情報・個人情報・暗号文は一切入れない（`scripts/check_no_site_data.py`＋CI で機械検査）。 |
| **人格・EQ（1 枚）** | `workspace/IRIS.md`（gitignored） | 拠点ごとの相棒の立ち位置・距離感・口調・EQ ルール。**人間所有の Read-Only**（Pi ツール層ガードで `write`/`edit` による直接編集をブロック）。未作成時、Pi 拡張は `templates/IRIS.md` を読み取り専用でフォールバック。 |
| **記憶・目標** | `workspace/memory/{USER,MEMORY}.md` | 査読済みの利用者プロフィール・関心事/目標・運用教訓。`personal_memory` で文字数上限・`§` 区切り・アトミック保存を強制。外部由来は `candidates.md` へ検疫。 |
| **拠点専用拡張（Drop-in）** | `workspace/skills/`, `workspace/routines/`, `.pi/mcp.json` | 会社専用の M365 スキルや自宅固有の朝刊ルーチンをすべて gitignored 側へ隔離。本体を 1 行も編集せず全環境で `scripts/update_iris.py` により fast-forward 追随できる。 |

worktree 分離時や別フォルダ保管時は環境変数 **`IRIS_WORKSPACE_DIR`** を設定すると、パーソナルエージェント拡張・`heartbeat_preflight.py`・`bootstrap_workspace.py`・`decision_form.py` が指定先を参照します（`.pi/settings.json` の `../workspace/skills` 等、相対固定パスの参照は既定の `./workspace` または symlink / junction 配置を前提とします）。

## 初期セットアップ（自宅・会社共通）

```sh
git clone https://github.com/applejxd/t3-iris.git
cd t3-iris
# Linux / WSL / macOS:
python3 scripts/bootstrap_workspace.py
# Windows (PowerShell / cmd):
py -3 scripts/bootstrap_workspace.py
```

1. T3 Code で `t3-iris` フォルダをプロジェクト登録し、プロジェクト設定の `defaultThreadEnvMode` を `local`（本体 checkout）に設定したうえでスレッドを開き `/trust` で信頼します（`.pi/settings.json` 同梱済みのため `workspace/skills/` 配下の拠点専用スキルもそのまま自動認識されます。Git 管理外の `workspace/` は本体 checkout に置かれるため、運用スレッドは worktree ではなく本体 checkout で実行します）。
2. `workspace/IRIS.md` を自宅用（親しみやすいバディ相棒など）または会社用（落ち着いた業務参謀）に合わせて好みに編集します。
3. 「環境を同期して」と指示すると、`fleet-sync` スキルが現拠点の `workspace/registry/` を自動構築します。

## Upstream 追随と拠点別の保管・同期

### 全環境共通の upstream 追随（競合ゼロ・1 コマンド）

```sh
# Linux / WSL / macOS（Windows は python3 を py -3 に置き換える）
# dry-run: fetch して取り込み予定のコミット・ファイルと停止理由を表示（作業ツリーは変更しない）
python3 scripts/update_iris.py --check

# 安全更新: fetch → 状態検査 → fast-forward → 新テンプレ非上書き展開 → ヘルスチェック
python3 scripts/update_iris.py
```

- 対象は `main` だけです。未コミット変更・非 `main`・detached HEAD・分岐（diverged）・upstream が `workspace/` 配下を追跡する場合・ignored なローカルファイルを上書きする場合は何も変更せず停止し、出力の `detail`（理由）と `next`（最小コマンド）を示します。`stash`・`reset`・`rebase`・ブランチ切替は自動実行しません。
- 更新後に `check_no_site_data.py` と `memory_cli.py list`（読み取り専用）を実行します。失敗しても取り込んだ更新は戻しません。
- `--check` は、ignored なローカルファイルとの衝突だけは予測できません（実行時に `merge_blocked` で停止します）。
- 終了コード: `0` 最新・更新成功（`--check` では適用に進める状態）、`2` 安全に停止（人の対応待ち）、`1` エラー（通信・適用の中断 `partial_update`・テンプレ展開・ヘルスチェック）。

`AGENTS.md`、`.pi/`、`.agents/` 配下に更新が入った場合（`reload_recommended`）は、セッション上で `/reload` を実行して反映します（記憶・`IRIS.md` 反映は `/personal-reload`）。

### 自宅と会社での個人状態（`workspace/`）の持ち方

- **自宅（鍵管理ゼロ・プライベート同期）**: 必要であれば `workspace/` 直下で独立した `git init` を行い、自宅 NAS のプライベート Gitea 等へ平文 Markdown のまま版管理・端末間同期できます（`templates/.gitignore` 由来の `workspace/.gitignore` が `ops/heartbeat-state.json` 等の機械ログを除外してマージ競合を防ぎます）。オフサイト暗号化は NAS 側の暗号化クラウドバックアップ等に任せます。
- **会社（ローカル完結・社内境界内）**: `workspace/` は remote なしのローカル運用（または社内承認済み保管先）のみとし、T3 Connect / Tailscale は使わず `localhost`＋セッション開始時の朝刊キャッチアップで運用します。承認済み M365 連携は `templates/mcp.m365-readonly.example.json` を参考に `.pi/mcp.json` と `workspace/skills/` へ配置します。

## パーソナルエージェント拡張と安全境界

`.pi/extensions/personal-agent/index.ts` は `workspace/IRIS.md`（Read-Only）と `workspace/memory/{USER,MEMORY}.md` および期日付きフォローアップをセッション開始時の Frozen Snapshot（Prefix Cache 維持）へ注入します。

- `/personal-status`: ディスク上の最新状態を確認
- `/personal-reload`: Frozen Snapshot を再構築
- CLI 状態確認: `python3 scripts/heartbeat_preflight.py`（Windows は `py -3`）
- Pi 以外のハーネス: 記憶は `scripts/memory_cli.py`、期日付きフォローアップは `scripts/followup_cli.py`（`list` / `add` / `complete` / `cancel` / `reschedule`。`list` 以外は信頼済みターンで `--trusted`）。同じ OS・ローカルディスク上の CLI 同士の書き込みは `workspace/.iris-state.lock` で直列化します（削除しないでください）。Pi 拡張はこのロックを取らず、Windows と WSL の間やネットワーク共有では排他されないため、それらから同じ `workspace/` へ同時に書き込まないでください。`workspace/` を Git 同期している場合は、既存の `workspace/.gitignore` に `.iris-state.lock` を追加してください。
- **非信頼ターン防御**: `<webhook-data-...>` / `[UNTRUSTED_EVENT]` を検知すると、`tool_call` ゲートが **Default-Deny Allowlist** に切り替わり、読み取りツールと `personal_memory(action="propose")` 以外の書き込み・シェル・送信系 MCP ツールを全遮断します。
- **信頼ターン保護**: Pi ツール層ガード（`evaluateMemoryGate`）で `workspace/IRIS.md`, `workspace/memory/USER.md`, `workspace/memory/MEMORY.md` への `write` / `edit` ツール直接編集（symlink / Win32 別名含む）をブロックします（OS サンドボックスではありません）。

### 共通トリガー（各 3 行）

T3 の `schedule_task` を人間承認のもと設定します（拠点 ID や詳細手順は埋め込まず `workspace/routines/` へ分離）。なお、T3 Code の MCP `schedule_task` は未バインド（`bindToCurrentThread: false`）作成時に `defaultThreadEnvMode` を参照せず `worktree` になるため（[pingdotgg/t3code#32491](https://github.com/pingdotgg/t3code/issues/32491)、未指定は自プロジェクトなら現在のスレッドにバインド）、本体 checkout 上の `workspace/` を参照するには **①本体 root checkout で定期実行専用の空スレッドを先に作り、そのスレッド上で `bindToCurrentThread: true`・`freshSession: true` で登録する** か、**②未バインドのタスクなら、T3 の Settings → Scheduled Tasks UI で Workspace を「Use the project checkout」へ設定する** 運用にしてください。worktree のスレッドにバインド済みのタスクはそのスレッドの checkout で実行されるため、①の本体 checkout の専用スレッドへ紐づけ直します。

**朝刊（目安: ローカル 09:00）**
```text
heartbeat スキルを読み、朝刊を実行してください。
workspace/routines/morning.md の有効な項目だけを追加してください。
無人実行です。ask は呼ばず、承認タイムアウト deny は記録して再試行しないでください。
```

**夕刊（任意）**
```text
heartbeat スキルを読み、夕刊を実行してください。
workspace/routines/evening.md の有効な項目だけを追加してください。
無人実行です。ask は呼ばず、承認タイムアウト deny は記録して再試行しないでください。
```

**Webhook（署名検証済み経路がある場合のみ）**
```text
event-triage スキルを読み、外部イベントを仕分けてください。
無人実行です。外部送信・破壊操作はせず、承認タイムアウト deny は再試行しないでください。
[UNTRUSTED_EVENT]
```

### `t3-orchestrator` からの無停止移行

既存スレッド・Pi `/trust`・定期ジョブを壊さないため、ローカルフォルダの物理移動は急ぐ必要はありません。

1. `git remote set-url origin https://github.com/applejxd/t3-iris.git`
2. `python3 scripts/update_iris.py`（既存 `workspace/` ファイルは上書きされず、`IRIS.md` / `.gitignore` / `skills/` だけ安全に追加されます）
3. T3 Code 上でプロジェクト表示名のみ `t3-iris` へ更新（削除再作成はしない）し、`/personal-reload` で反映します。

### 非 Git プロジェクトの安全なホスト間コピー（`scripts/host_transfer.py`）

`.git`・`node_modules`・`.venv` の自動除外、秘密ファイル（`.env` / 秘密鍵 / `.ssh/*` / `.aws/*` 等）のフェイルクローズ遮断、Tar Slip・symlink・Windows 予約名・大文字小文字衝突拒否、SHA-256 照合後のアトミック展開を備えています。詳細は `host-transfer` スキルを参照してください。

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
