<p align="center">
  <img src="web/public/icon.svg" alt="Overtone" width="76" height="76" />
</p>

<h1 align="center">Overtone</h1>

<p align="center">
  <strong>プロのためのマルチモデル ADE（Agentic Development Environment）</strong><br />
  <b>Antigravity（Gemini）</b>・<b>Claude Code</b>・<b>Codex CLI</b> を複数リポジトリ横断で並列統括できる、セルフホスト型・SSH 不要の Web / PWA コックピット。
</p>

<p align="center">
  <a href="https://unmute.systems/overtone"><strong>Website</strong></a> · <a href="README.md">English</a> · <strong>日本語</strong>
</p>

<p align="center">
  <img src="docs/media/orchestration.gif" alt="複数プロジェクト横断のマルチモデル並列オーケストレーション" width="960" />
</p>

---

## Overtone とは？（なぜ作るのか）

Overtone は、複数のプロジェクトと複数の AI コーディングエージェントを日常的に回すエンジニアのための **超効率マルチモデル ADE（Agentic Development Environment）** です。

### 自分の Linux サーバー／WSL2 で動き、SSH が不要になる
手元に Linux 開発サーバーやホームサーバー、あるいは WSL2 環境があり、`localhost` や **Tailscale** 経由で HTTP(S) 接続できる人にとって、Overtone は最高のコックピットになります。
エージェント起動・ファイル閲覧・テスト実行・シェル操作まで **すべてブラウザ／PWA で完結するため、作業のたびに SSH 接続する必要がなくなります。**

### ベンダーロックインなし・クラウドサンドボックスの制約なし
Claude Projects のような単一ベンダー・クラウド完結型環境と比べ、Overtone には明確な優位性があります：

- **各社のモデルに一番得意な仕事を任せられる**: 高度設計・根本原因分析は **Claude Fable**、中核実装・レビューは **Claude Opus / Sonnet**、フロントエンド UI やセカンドオピニオンは **GPT-6.3 Astra** へ——**Antigravity（Gemini）** から軽量ハーネス経由でシームレスに使い分け、特定ベンダーにロックインされません。
- **自分の実マシン上で動く高い自由度**: クラウドサンドボックスの制約は一切ありません。実リポジトリ、ローカル DB、Docker、社内ツール、実ファイルシステムをそのまま扱え、並列変更は Git worktree で安全に隔離します。
- **複数プロジェクトの同時進行とクオータ効率の平準化**: 複数プロジェクトを並走させても、プロジェクト別同時実行制御・緑の応答待ちトースト・`Alt+]` キュー移動で迷子になりません。さらに 1 社へ依存せず **Antigravity + Claude + Codex** のサブスク枠へ仕事を分散できるため、**ウィークリーリミットや 5 時間枠の枯渇を大幅に緩和**できます。
- **Artifact からの動作確認＆エージェントへの直接書き戻し**: 動作確認チェックリストや UI 比較シートを **Artifacts** に吐き出させ、ブラウザ上でチェック・コメント送信するだけで **紐づくエージェントターミナルへ自動通知され、即座に次の作業へ進みます。**

---

## クイックスタート

### 前提環境
- **OS**: Linux / macOS / Windows の **WSL2**（※Linux PTY を使用するため Windows は WSL2 内で実行）
- **必須ツール**: `python3`（3.11+）、`git`（`node` / `npm` はローカルソースからビルド時のみ必要）
- **エージェント CLI**（使うものだけで OK）:
  - `agy` — Google Antigravity CLI
  - `claude` — Claude Code CLI（`claude.ai` サブスクリプションログイン）
  - `codex` — OpenAI Codex CLI（ChatGPT サブスクリプションログイン）

### 1. ワンライナーでインストール

```sh
curl -fsSL https://raw.githubusercontent.com/unmutesystems/overtone/main/install.sh | sh
```

<details>
<summary>Git clone からのインストール／アンインストール</summary>

```sh
# ローカル clone からのインストール
git clone https://github.com/unmutesystems/overtone.git
cd overtone
./install.sh

# マニフェストに基づく安全なアンインストール（設定・履歴は保持）
curl -fsSL https://raw.githubusercontent.com/unmutesystems/overtone/main/install.sh | sh -s -- uninstall
```

</details>

`~/.local/bin` が `PATH` に入っていない場合は `~/.bashrc` または `~/.zshrc` に `export PATH="$HOME/.local/bin:$PATH"` を追記してください。

インストール内容（既存 `AGENTS.md` は変更しません）：
- 実行環境・マニフェスト: `~/.local/share/overtone/`
- ユーザー設定: `~/.config/overtone/config.yaml`
- CLI コマンド: `~/.local/bin/overtone`
- Antigravity 統合: MCP サーバー `overtone`、極小常時ルール（`~/.gemini/config/rules/overtone.md`）、オンデマンド手順スキル（`~/.gemini/config/skills/overtone/SKILL.md`）
- Claude Code 統合（検出時）: `~/.claude.json` に Artifacts 専用 MCP サーバー `overtone`（`serve --profile artifacts`）、スキル `~/.claude/skills/overtone/SKILL.md`（`CLAUDE.md` は変更しません）
- Codex CLI 統合（検出時）: `~/.codex/config.toml` に同じ MCP サーバー、スキル `~/.codex/skills/overtone/SKILL.md`

### 2. 起動とブラウザ／PWA 利用

```sh
overtone status   # Antigravity / Claude Code / Codex CLI 統合とサブスク認証を確認
overtone start    # ローカル Dispatcher ＆ Web/PWA サーバーを起動 (http://127.0.0.1:8798)
```

Chrome / Edge で **`http://127.0.0.1:8798`** を開くだけで利用できます。`127.0.0.1` / `localhost` はブラウザでセキュアコンテキスト扱いされるため、**Caddy 等の HTTPS プロキシなしでも PWA インストール・Web 通知・クリップボード貼り付けがそのまま動作します**。

- **WSL2 でのポイント**: WSL2 内で `overtone start` を実行すれば Windows 側の Chrome / Edge からそのまま `http://127.0.0.1:8798` を開けます（worktree の高速動作のためリポジトリは `/mnt/c/` ではなく WSL2 内の `~/` 配下へ置いてください）。

### 3. Tailscale Serve で別 PC・スマホからアクセス（Caddy 不要）

リバースプロキシを立てなくても、Tailscale 標準コマンド 1 行で自動 HTTPS 証明書付き公開ができます：

```sh
# Linux / macOS（または WSL2 内で Tailscale を動かしている場合）
tailscale serve --bg 8798

# WSL2 の Overtone を Windows 側 Tailscale から公開する場合（PowerShell）
tailscale serve --bg http://127.0.0.1:8798
```

表示された `https://<マシン名>.<tailnet名>.ts.net` を `~/.config/overtone/config.yaml` に追記して再起動します：

```yaml
server:
  host: "127.0.0.1"
  port: 8798
  public_url: "https://<マシン名>.<tailnet名>.ts.net"
```

```sh
overtone stop && overtone start
```

---

## 主要機能

### 自動オーケストレーション＆軽量ハーネス
任意の Git リポジトリで `agy` を開いて指示するだけで、常時ロード約 1.8 KB の軽量ルールとオンデマンド `SKILL.md` に従い、**直接対応／軽量委譲（`use_worktree=false`）／Git worktree 隔離並列（`use_worktree=true`）** を自動選択。最大 20 並列、SSE 完了待機（`overtone wait`）、マルチセレクトプロジェクトフィルター、詳細ドロワーでのライブ監視まで一貫対応します。

<p align="center">
  <img src="docs/media/orchestration.png" alt="複数プロジェクト横断のオーケストレーショングラフ" width="960" />
</p>

---

### 1. Reader（リーダー）
`agy`・`claude`・`codex` の対話ログをリアルタイムで読みやすい Markdown→HTML として右ペインに表示。コードスニペットのワンクリック **Copy ボタン** や、本文中のファイルパス・Artifact リンクをクリックして右ペインで即開ける連携にも対応しています。

<p align="center">
  <img src="docs/media/reader.png" alt="3ペイン Terminals とリアルタイム Markdown Reader" width="960" />
</p>

---

### 2. Artifacts（インタラクティブ動作確認＆書き戻し）
エージェントが **サンドボックス HTML / Markdown の動作確認シート**（UI テーマ比較、チェックリスト、意思決定フォーム等）を `publish_artifact` で発行。ブラウザ上でチェック・コメントを送信すると、**紐づくエージェントターミナルへ結果が自動通知され、そのまま追従実装へ進みます。**

<p align="center">
  <img src="docs/media/artifact-review.gif" alt="インタラクティブ HTML Artifact での動作確認チェックリストとエージェントへの自動書き戻し" width="960" />
</p>

---

### 3. Attachments（ファイル添付・容量上限なし）
スクリーンショット、画面録画動画、PDF、アーカイブをドラッグ＆ドロップまたは `Ctrl+V` で即添付。生バイナリストリーミングでディスクへ直接保存するため **容量上限がなく**、保存パスを自動でターミナルへ入力し、右ペインの **Attachments** から一覧管理できます。

---

### 4. Files（フォルダ／ディレクトリビュー＆ファイルプレビュー）
プロジェクトのディレクトリ階層をブラウザ右ペインでそのまま閲覧。クリック可能なパンくず移動、遅延ロードのシンタックスハイライト、Markdown・PDF・画像・動画のインラインプレビューに対応しています。

<p align="center">
  <img src="docs/media/files-viewer.png" alt="シンタックスハイライト対応のプロジェクト Files ビューア" width="960" />
</p>

---

### 5. Shell（ドックシェル＆スピンアウト）
テスト実行やローカルサーバー起動のために別ターミナルを開く必要はありません。ヘッダーの **Shell** ボタンで現在のプロジェクトディレクトリに右ペインの即席シェルを起動し、**最大化ボタン**で独立した永続ターミナルへスピンアウトできます（`pty_daemon` により HTTP 再起動後も維持）。

<p align="center">
  <img src="docs/media/shell-and-spinout.gif" alt="右ペイン Shell 起動からサーバー実行・独立ターミナルへのスピンアウト" width="960" />
</p>

---

### 6. Usage & Quotas（3 プロバイダ・クオータ監視＆課金安全設計）
**Antigravity（Gemini）**・**Claude（`claude.ai`）**・**Codex（ChatGPT）** のクオータ残量を 1 画面で可視化。従量課金 API キー環境変数の除去、サブスク認証の事前検証、**有料 API への無断フォールバック完全禁止**、利用制限時の安全な待機＆自動再開により、複数サブスクを安心して使い切れます。

<p align="center">
  <img src="docs/media/usage-quotas.png" alt="3プロバイダのクオータメトリックとサブスクリプション専用課金ポリシー" width="960" />
</p>

---

## モデル構成（既定）

`model` には正式モデル ID をそのまま指定します（`~/.config/overtone/config.yaml` で変更可能）：

| モデル ID | 主な役割 | 初期状態 | 課金方式 |
|---|---|---|---|
| `claude-fable-5-2` | 高度な設計・アーキテクチャ・複雑な意思決定・根本原因分析 | 有効 | `claude.ai` サブスク |
| `claude-opus-5-6` | 難易度の高い実装・技術判断・技術レビュー | 有効 | `claude.ai` サブスク |
| `claude-sonnet-5-6` | 通常実装・テスト・不具合修正 | 有効 | `claude.ai` サブスク |
| `gpt-6.3-astra` | フロントエンド UI・インタラクティブ HTML Artifact・セカンドオピニオン | 有効 | ChatGPT サブスク |
| `gpt-6.2-sol` | Claude 利用制限中の範囲限定タスク代替 | 有効 | ChatGPT サブスク |
| `gpt-6-luna` | 非コードのバッチ処理・分類・トリアージ | 有効 | ChatGPT サブスク |
| `deepseek-reasoner` | 将来的な低コスト API 実行基盤 | **無効** | API 従量課金 |

---

## 管理 CLI コマンド

| コマンド | 機能 |
|---|---|
| `overtone install` | 設定・MCP・Always-on Rule・Skill・CLI リンクをインストール |
| `overtone enable` / `disable` | 設定・履歴を保持したまま Antigravity / Claude Code / Codex CLI 統合を有効化／無効化 |
| `overtone start` / `stop` | Dispatcher ＆ Web UI サーバーの起動／停止（`pty_daemon` は維持） |
| `overtone status` | インストール・デーモン・各エージェント統合・認証・タスク件数を表示 |
| `overtone gui` | サーバーを起動してブラウザを開く |
| `overtone agents` / `tasks` | エージェント／タスク一覧とトークン消費を表示 |
| `overtone usage` | 使用量サマリー・軸別集計（`--group-by`）・CSV 出力（`--export csv`） |
| `overtone logs [task_id]` | タスクの Telemetry イベント・生ログ（`--raw`）、またはデーモンログを表示 |
| `overtone wait <task_id...>` | SSE 経由で委譲タスクの完了を待機 |
| `overtone resume <task_id>` | `rate_limited` 待機中のタスクを手動再開 |
| `overtone models` | モデル一覧とライブ認証検証結果を表示 |
| `overtone upgrade` | 最新リリースを確認・SHA-256 検証付きで更新（稼働中ターミナルは維持） |
| `overtone uninstall` | マニフェストに基づき Overtone 管理項目のみを安全に除去 |

---

## セキュリティ上の注意

Overtone は **ローカル専用（`127.0.0.1`）または信頼済みプライベートネットワーク（Tailscale Serve 等）** での利用を前提としており、Web UI・API 自体にユーザー認証機構を持ちません。

- Web PTY ターミナルおよびプロジェクト／`$HOME` 配下のファイル閲覧機能を提供するため、**`0.0.0.0` バインドや Tailscale Funnel などで不特定多数のインターネットへ直接公開しないでください**。
- Codex 書き込みタスクのサンドボックスは既定で `danger-full-access` です（`read_only=true` は常に `read-only`）。より厳格な隔離が必要な場合は `~/.config/overtone/config.yaml` の `codex_cli.sandbox` を `workspace-write` に変更してください。

---

## テスト

```sh
~/.local/share/overtone/venv/bin/pytest -v
```

---

## ライセンス

[MIT License](LICENSE) © 2026 Unmute Systems
