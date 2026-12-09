---
name: dispatch
description: 他プロジェクト・別ホストへタスクを委譲（delegate_task または常駐親スレッドへの t3_thread_send）するときの標準ブリーフ作成・割り込み防止・ops/active-missions.md 記録手順。複数リポジトリに跨る実装・調査・リリース指揮で使う。
---

# Dispatch（タスク委譲・割り込み防止・台帳記録）

## 1. 手段の選択と `steer` 割り込み防止

| ケース | 使うツール | 必須ルール・完了待ちの方法 |
|---|---|---|
| 単発の調査・新機能実装・バグ修正・独立監査 | `delegate_task` (`mode: "async"`, 編集ありなら `isolation: "worktree"`) | **そのままターン終了**（完了・質問発生時に親スレッドが自動起床する。ポーリング禁止） |
| 常駐運用スレッド（`chezmoi` 親スレッド、リリース管理スレッド等）への依頼 | `t3_thread_send` | **送信前に `t3_thread_read(limit=2)` で相手の状態を確認必須**。相手が `running` なら実行中ターンへの `steer` 割り込みを防ぐため **必ず `mode: "queue"`** を使う（`idle` / `completed` なら `mode: "auto"` 可、`steer` は利用者明示時のみ） |
| 新規トップレベルスレッドを利用者から明示依頼された場合のみ | `t3_thread_launch` (`workspaceStrategy` 明示) | 利用者に `link` をそのまま提示 |

## 2. 委譲ブリーフの必須 5 項目

1. **目的・背景**: 何を解決するか（1〜3 行）
2. **対象範囲と禁止事項**: 触ってよいパス、`git push` / `chezmoi apply` / 秘密参照などの禁止境界
3. **検証コマンド**: 完了前に必ず通すべきテスト・lint・ビルド
4. **独立監査の要否**: 挙動・設計・互換性変更がある場合の読み取り専用 `reviewer` 要件
5. **返信契約（`t3_thread_send` 利用時・無限ループ防止）**:
   > 完了・承認待ち停止・失敗時は、親スレッド `<自分の threadId>`（別環境なら `environmentId: "<自分の environmentId>"`、`mode: "queue"`）へ `t3_thread_send` で【結論 / 変更ファイル・SHA / 検証結果 / 残課題】を 1 回だけ返信して終了せよ。親側はこの完了報告に対して自動返信しない（往復ループ禁止）。

## 3. コンテキスト圧縮対策

- 委譲を実行したターン内に、`workspace/ops/active-missions.md` へ対象スレッドの `link`（`[Title](t3-thread://...)` 形式そのまま）と次のゲートを 1 行記録する。
