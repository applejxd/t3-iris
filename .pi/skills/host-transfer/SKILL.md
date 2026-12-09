---
name: host-transfer
description: 非 Git 管理のディレクトリや未公開プロジェクトをホスト間（Windows ⇄ WSL、または T3 Linked Environments の別マシン間）で安全にコピー・移行し、必要なら移行先の T3 プロジェクトとして登録する。「別ホストにコピーして」「プロジェクトを別 PC に移して」「非 Git フォルダを向こうに持っていって」で使う。Git リポジトリ上の通常スレッド移動（t3_thread_handoff の領分）には使わない。
---

# Host Transfer（非 Git ディレクトリ・プロジェクトのホスト間移行）

T3 Code 標準の `t3_thread_handoff` は Git バンドル専用であり、**非 Git フォルダは拒否される**。
非 Git 管理のプロジェクトや作業フォルダをホスト間で移行するときは、必ず本手順と `scripts/host_transfer.py` を使う。

## 0. 鉄則（外部パスと人間ゲート）

- **司令塔から自ツリー外のパスを直接叩かない**: コピー元パスへの `scan` / `pack` は、必ずコピー元環境・プロジェクト上の **`delegate_task`** で実行させる（`external_directory` 承認タイムアウトを防ぐ）。
- **転送前の人間ゲート必須**: 梱包・送信の前に必ず `scan` 結果（ファイル数・サイズ・自動除外されたディレクトリ・秘密候補一覧）を利用者に提示し、**特に拠点やネットワーク境界（会社 ⇄ 自宅、社内環境間など）を跨ぐ転送では利用者の明示承認を得てから**実行する。

## 1. 事前スキャン（秘密情報・不要キャッシュ・`.git` 除外の確認）

コピー元ホスト上で次を実行する（Windows は `python` または `py -3`、Linux/macOS は `python3`）：

```sh
python3 <orchestrator>/scripts/host_transfer.py scan <コピー元パス>
```

- **`.git` は既定で除外される**（`.git/config` 内の埋め込み資格情報や `.git/hooks/*` による任意コード実行を防ぐため）。どうしても `.git` ごと送る必要がある場合のみ `--include-git` を指定する（その場合も `.git/hooks` は強制除外され、`.git/config` は秘密候補として検査される。受信側では信頼できる送信元か必ず確認する）。
- `node_modules` / `.venv` / `venv` / `env` / `__pycache__` / `target` / `.next` 等は自動除外され、`skipped_dirs` に記録される。
- **`secret_candidates` が 1 件以上出た場合**:
  - 検出された相対パス一覧（ファイルの中身は読まない）を利用者に提示し、**除外して送る（`--exclude-secrets`）** か **明示承認のもと `0600` 権限で同梱する（`--allow-secrets`）** かを確認する。

## 2. アーカイブ＋SHA-256 マニフェスト作成

出力先は `workspace/staging/<slug>/`（またはコピー元ホストの一時 staging）にする（`out-dir` が `src` 配下でも自動で自己巻き込み除外される）：

```sh
python3 <orchestrator>/scripts/host_transfer.py pack <コピー元パス> \
  --out-dir workspace/staging/<slug> \
  --exclude-secrets
```

## 3. ホスト間の転送経路（環境に応じて 3 択）

### 経路 A: 同一 PC 内の Windows ⇄ WSL 移行
- WSL 側から `/mnt/c/...` を読んで `pack` し、WSL ネイティブ FS へ `unpack` する（またはその逆）。

### 経路 B: SSH / Tailscale 直通があるホスト間（大容量向け）
1. `scp` または `rsync` 1 コマンドにまとめて転送する。
2. 受け側ホストで `host_transfer.py unpack <slug>.tar.gz --dest <展開先> --manifest <slug>.manifest.json` を実行し、全ファイルの一時書き込み→SHA-256 一致検証→アトミック配置を確認する。

### 経路 C: SSH 直通が無い Linked Environments 間（T3 リンク越しのリレー転送・目安 25 MiB 以下）
1. 利用者の承認後、送り側で `t3_attachment_prepare_upload`（`type: "file"`, `mimeType: "application/gzip"`）を呼び、`uploadUrl` へ `<slug>.tar.gz` の生バイトを POST する（`<slug>.manifest.json` も併せて送る）。
2. 受け側環境のスレッドへ `t3_thread_send_attachments` で送信し、受け側エージェントに `unpack --dest <展開先> --manifest <slug>.manifest.json` を実行させる。

## 4. 移行後の仕上げと片付け

1. プロジェクト移行の場合は、移行先環境で `t3_project_create(environmentId=..., title=..., workspaceRoot=<展開先>)` を呼んで T3 に登録する。
2. 展開と SHA-256 照合の成功を確認したら、staging 上の一時アーカイブを削除する（コピー元フォルダは利用者の明示指示がない限り削除しない）。
