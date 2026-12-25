---
name: dispatch
description: 案件メインと実装ワーカーへの作業分担、Discovery（設計前の観測）、fixture とテストを使った発注、判断・結果の返信先の固定に使う。他プロジェクト・別ホストへの委譲、スレッド切り出し、実装・リリース指揮も対象。定時点検や台帳の棚卸しだけなら heartbeat / fleet-sync を使う。
---

# Dispatch（タスク委譲・割り込み防止・台帳記録）

設計から検収までを引き渡す案件は、まず [三層の役割・Discovery・隔離発注の判定](references/project-delivery.md) と [返信先契約](references/reply-contract.md) を読む。判断を HTML で提示する場合は [現行フォームと将来の切替・切り戻し](references/decision-transport.md) を確認する。Stage 1C では隔離強制・フォーム経路とも有効化しない。

## 1. 手段の選択・直列ブロック（Head-of-Line Blocking）防止・`steer` 割り込み防止

Iris のメインスレッド自身で個別プロジェクトの長尺対話・実装・`ask` 承認待ち操作を抱え込むと、別スレッドからの連絡や利用者の並行相談が直列ブロックされる。以下の基準で手段を使い分ける。

| ケース | 使うツール | 必須ルール・完了待ちの方法 |
|---|---|---|
| 単発の調査・新機能実装・バグ修正・独立監査（`delegate_task` で対象を指定できる場合） | `delegate_task` (`mode: "async"`, 編集ありなら `isolation: "worktree"`) | **そのままターン終了**（完了・質問発生時に親スレッドが自動起床する。ポーリング禁止） |
| 常駐運用スレッド（設定管理スレッド、リリース管理スレッド等）への依頼 | `t3_thread_send` | **送信前に `t3_thread_read(limit=2)` で相手の状態を確認必須**。相手が `running` なら実行中ターンへの `steer` 割り込みを防ぐため **必ず `mode: "queue"`** を使う（`idle` / `completed` なら `mode: "auto"` 可、`steer` は利用者明示時のみ） |
| 同一スレッド内で複数の相談テーマが混線し、会話履歴ごと別レーンへ分岐したい場合 | `t3_thread_transfer` (`action: "fork"`, `title` 明示) | 分岐スレッドの `link` を `workspace/ops/active-missions.md` に記録し、利用者にそのまま提示 |
| ① 同一環境内の別プロジェクトで稼働・待機スレッドが無く `delegate_task` で対象を指定できない場合<br>② 複数ターンの対話・実装・実機検証を伴う中長期案件が並行進行している場合<br>③ 同一プロジェクトで独立した重い作業が並行し `queue` では直列待ちになる場合<br>④ 利用者から新規スレッド作成を明示依頼された場合 | `t3_thread_launch` (`workspaceStrategy` 明示: 単一書き手なら `root`、並行書き手なら `worktree`) | 確定済みの前提・制約・禁止事項を初期プロンプトで引き継ぎ、`workspace/ops/active-missions.md` に記録して利用者に `link` をそのまま提示 |

### 親側 PR 監視ゲート

Iris が直接発注した子から PR 報告を受ける場合に適用する。案件メインが自ら管理する PR の節目報告は対象外とし、監視・承認依頼を重複させない。

1. **受領時に監視を引き取る**: 子は監視しない。CI 実行中や Approve 待ちなど、未マージのオープン PR の報告を受けた Iris は、§3 の台帳に PR URL と担当スレッドの `link` を記録し、その場で `watch_pull_request` を `until: "checks"` で登録してターンを閉じる。
2. **全 CI 通過後だけ Approve を依頼する**: CI 通過の起床通知を受け、現行の head SHA ですべてのチェックが通過済みと確認できた場合に限り、必要な承認を利用者へ依頼する。実行中・失敗・未確認なら依頼せず、監視は再登録しない。
3. **CI 失敗は担当へ差し戻す**: 失敗通知で起床したら `ci_logs` で原因を特定し、承認依頼は出さず、[返信先契約](references/reply-contract.md)に従って担当スレッドへ `mode: "queue"` で修正を差し戻す。修正後も同じ監視で現行 head の結果を待つ。

まず `t3-iris` 内で運用し、Iris 以外の親スレッドでも同じ見落としが確認されたら、`chezmoi` 側（グローバル指示または `ai-pr-pipeline`）への昇格を検討する。

## 2. 委譲ブリーフの必須 5 項目

1. **目的・背景**: 何を解決するか（1〜3 行）
2. **対象範囲と禁止事項**: 触ってよいパス、`git push` / `chezmoi apply` / 秘密参照などの禁止境界
   - **非対話委譲での外部パス引数回避**: `bash` のコマンド引数に作業ツリー外の絶対パス（リモート側パス表記を含む）を直接渡すと `external_directory` 承認待ちで 300 秒タイムアウトしやすいため、対象リポジトリの設定（`mise.local.toml` や環境設定等）経由に寄せ、外部パスの存在確認も `bash` ではなく `ls` / `read` を使う。
3. **検証コマンド**: 完了前に必ず通すべきテスト・lint・ビルド
4. **独立監査の要否**: 挙動・設計・互換性変更がある場合の読み取り専用 `reviewer` 要件
5. **返信契約（`t3_thread_send` 利用時・無限ループ防止）**: 案件の発注では上記の返信先契約に従い、以下の報告にも `taskId` / `parentTaskId` / `decisionId` / `designRevision` を添える。
   > 完了・承認待ち停止・失敗時は、親スレッド `<自分の threadId>`（別環境なら `environmentId: "<自分の environmentId>"`、`mode: "queue"`）へ `t3_thread_send` で【結論 / 変更ファイル・SHA / 検証結果 / 残課題】を 1 回だけ返信して終了せよ。親側はこの完了報告に対して自動返信しない（往復ループ禁止）。

## 3. コンテキスト圧縮対策

- 委譲を実行したターン内に、`workspace/ops/active-missions.md` へ対象スレッドの `link`（`[Title](t3-thread://...)` 形式そのまま）と次のゲートを 1 行記録する。
