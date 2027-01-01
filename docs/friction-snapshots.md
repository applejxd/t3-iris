# 朝刊の摩擦集計（Windows + WSL）

Windows タスク スケジューラが毎日 08:30（Windows ローカル時刻）に Windows と WSL の集計を起動する。タスクは現在の Windows ユーザーでログオン中に実行し、既定の管理者権限昇格・パスワード登録は不要。WSL は指定ディストリビューションの既定ユーザーが担当する。両環境に Python 3.10 以上と `session-ops` の `friction_scan.py`、Pi のセッション・審査ログが必要。WSL のタイマーや T3 の集計用スレッドは不要。

## 配置と確認

Windows 本体の checkout から PowerShell で実行する。`Ubuntu` は WSL のディストリビューション名に合わせる。`IRIS_WORKSPACE_DIR` を使う場合は、登録・有効化・朝刊で同じ実効パスになるようにする。

**既に集計ジョブがある機と、隔離した PR・CI の確認では、読み取りだけを行う。** 新しい登録（`Install` / `Start`）、朝刊の読取の有効化（`enable`）、必要な切り戻しは、それぞれ人間の承認を得てから行う。

```powershell
powershell.exe -NoProfile -NonInteractive -File scripts/register_friction_task.ps1 -Mode Status
```

`Install` は新設専用。`Iris-Friction-Collect` が既にあれば失敗し、置き換えない。置き換えるモードは無い。移設や設定変更で置き換えるかは、人間が別に判断する。未登録で新設の承認がある場合だけ、登録して初回を起動する。

```powershell
powershell.exe -NoProfile -NonInteractive -File scripts/register_friction_task.ps1 -Mode Install -Distro Ubuntu
powershell.exe -NoProfile -NonInteractive -File scripts/register_friction_task.ps1 -Mode Start
```

タスクの終了後、`-Mode Status` の `LastTaskResult` が 0 と確認できたら、承認を得て朝刊の読取を有効にする。

```powershell
$workspace = if ($env:IRIS_WORKSPACE_DIR) { $env:IRIS_WORKSPACE_DIR } else { 'workspace' }
py -3 scripts/friction_snapshot.py enable --workspace $workspace
py -3 scripts/heartbeat_preflight.py --require-workspace
```

`friction.windows` と `friction.wsl` がともに `ok` で、新しい集計時刻が記録されていることを確認する。`friction` がある間、朝刊は旧集計のルーチンや別スレッドを起動しない。

朝刊の読取を従来の手順へ戻す場合は、承認を得て、実効 workspace の `ops/friction-snapshots/enabled` を取り除く。この切り戻しでは集計ジョブを変更しない。

`bootstrap_workspace.py` と `update_iris.py` は既存の `workspace/.gitignore` を上書きしない。`workspace/` を Git で版管理・同期している場合は、`ops/friction-snapshots/` の行を手動で追加する（集計結果と有効化の印を他の機へ送らないため）。

## 受け渡しの契約

- 両環境で同じ Windows ローカル日付の前日を `--since` とする。日付フィルターはスキャナーの定義に従い、前日以降から実行時点までを含む（厳密な 48 時間窓ではない）。ツールの呼出しとエラー結果はそれぞれの時刻で数えるため、日付をまたいだ呼出しでは、同じ期間内の結果が呼出し件数より多い場合がある。
- スキャナーのレポートと標準出力は各環境の一時領域・プロセスに閉じる。WSL からは固定形式の数値 JSON のみを返し、Windows の Git 管理外 `workspace/ops/friction-snapshots/` で環境ごとに置き換える。生ログ、抜粋、規則名、モデル名、コマンドは結果へ含めない。
- 朝刊は `heartbeat_preflight.py` の `friction` を読むだけ。`ok` の 0 件と `missing`・`stale`・`invalid`・集計失敗を区別し、片方が読めなくても継続する。審査件数はスキャナーが分類したイベント総数で、全件を対話的な承認要求とみなさない。親・子セッション数はモデル集計側の期間内カウントを使用する。
- 集計元は件数 0 のキーを省く。`metrics` か `errors_by_tool` が無い、`assistant_turns` が正なのに `tool_calls` が無い、`errors_by_tool` の合計と `tool_errors` が合わない場合は `invalid_output` とし、それ以外の省略は 0 と読む。この形は Windows にインストール済みの `friction_scan.py` を静的に確かめた前提で、WSL 側の版と実ログでの出力は未確認。
- 結果を保存できなかった環境は `run-windows` の出力が `publish_failed`、終了コードが 1 になり、もう片方は続ける。作業フォルダーを使えない場合は `workspace_unavailable`。保存済みの以前の結果は変えないため、同じ日に一度成功していると、朝刊はその古い `ok` を表示し続ける。失敗は `LastTaskResult` で確認する。
- 有効化の印が無ければ従来の手順を使う。印を確認できない（権限エラー、通常ファイルでない）場合は両環境を `invalid` とし、従来の集計には戻さない。
- 通常、タスクには管理者権限やネットワーク共有が要らない。WSL が起動できない場合は `wsl_unavailable`。Windows がログオフ・停止中なら朝刊時点の鮮度は保証せず、古い結果は欠測扱いとする。

参照（2026-12-31 確認）：[WSL 基本コマンド](https://learn.microsoft.com/en-us/windows/wsl/basic-commands)、[Windows タスクの実行アカウント](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtaskprincipal?view=windowsserver2025-ps)。
