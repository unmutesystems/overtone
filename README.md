# Overtone

**Overtone** は、Google Antigravity CLI（`agy`）や Claude Code（`claude`）・Codex CLI（`codex`）を横断的に管理・並列実行・操作できるローカルマルチエージェント基盤＆Web / PWA コックピットです。

任意の Git リポジトリで通常どおり `agy` を起動して指示するだけで、タスク分解・モデル選定・Git worktree 隔離実行・成果物検証・トークン/コスト監視まで一貫して行えます。Web UI（PWA）からは永続 PTY ターミナル・Markdown Reader・ファイルプレビュー・インタラクティブ Artifact までまとめて操作できます。

---

## 主な機能

- **Terminals（永続 PTY ＆ 3 ペイン）**
  - `pty_daemon` サイドカーにより HTTP サーバー再起動後もセッションを維持
  - プロジェクト別グルーピング＋会話タイトル自動表示・ドラッグ並び替え
  - 応答待ち（緑）のクリック可能トースト通知＆FIFO 待ち行列ジャンプ（`Next (N)` / `Alt+]`）
  - 右ペイン切替：**Reader**（`agy` / `claude` / `codex` のリアルタイム Markdown→HTML 表示＆ファイル Peek）・**Files**（プロジェクトファイル閲覧・シンタックスハイライト・PDF/画像/動画/HTML プレビュー・パンくず移動）・**Attachments**・**Artifact**・**Shell**（ドック＋スピンアウト）
- **Artifacts（確認資料・意思決定フォーム）**
  - Markdown / サンドボックス HTML のインタラクティブフォーム・ファイル添付・アーカイブ
  - 回答送信時に紐づくエージェントターミナルへ自動通知
- **Orchestration & Usage**
  - 最大 20 並列（プロジェクト別同時実行数制御）、3 段階委譲（直接／軽量直編集 `use_worktree=false`／Git worktree 隔離 `use_worktree=true`）
  - パッシブ Telemetry（LLM 呼び出しゼロ）、利用制限時の安全な待機・自動再開（有料 API 無断切替禁止）
- **PWA ＆ テーマ対応**
  - OS 連動ダーク／ライトモード（`System` / `Light` / `Dark` 切替）＆新ビルド検知の `Reload` トースト

---

## クイックスタート（Linux / macOS / WSL2）

### 前提環境
- **OS**: Linux / macOS / Windows の **WSL2（Ubuntu 等）**（※Linux PTY を使用するため、Windows は WSL2 内で実行してください）
- **必須ツール**: Python 3.11+、Git、Node.js（`npm` — Web UI ビルド用）
- **エージェント CLI**（使うものだけで OK）:
  - `agy`（Google Antigravity CLI）
  - `claude`（Claude Code CLI — `claude.ai` サブスクリプションログイン）
  - `codex`（OpenAI Codex CLI — ChatGPT サブスクリプションログイン）

### 1. インストール

```sh
git clone https://github.com/unmutesystems/overtone.git
cd overtone
./install.sh
```

`~/.local/bin` が `PATH` に入っていない場合は `~/.bashrc` または `~/.zshrc` に追記してください：

```sh
export PATH="$HOME/.local/bin:$PATH"
```

インストール先と管理ファイル：
- 実行環境・状態・マニフェスト: `~/.local/share/overtone/`
- ユーザー設定: `~/.config/overtone/config.yaml`
- CLI コマンド: `~/.local/bin/overtone`
- Antigravity 統合（既存 `AGENTS.md` は変更しません）:
  - MCP Server: `overtone`（`~/.gemini/config/mcp_config.json` に安全マージ）
  - Always-on Rule: `~/.gemini/config/rules/overtone.md`
  - Skill: `~/.gemini/config/skills/overtone/SKILL.md`

### 2. 起動とブラウザ／PWA での利用

```sh
overtone status   # インストール・認証状態の確認
overtone start    # デーモン＆Web UI 起動 (http://127.0.0.1:8798)
```

ブラウザ（Chrome / Edge）で **`http://127.0.0.1:8798`** を開くだけで利用できます。
- Chrome / Edge は `127.0.0.1` / `localhost` をセキュアコンテキスト扱いするため、**HTTPS プロキシ（Caddy 等）なしでも PWA インストール・Web 通知・クリップボード貼り付けがそのまま動作します**。

### 3. WSL2 で使う場合のポイント
- WSL2 内で `overtone start` を実行すると、自動ポートフォワーディングにより **Windows 側の Chrome / Edge からそのまま `http://127.0.0.1:8798` で開いて PWA インストールできます**。
- Git worktree の性能確保のため、作業リポジトリは `/mnt/c/...` ではなく **WSL2 内のホーム配下（`~/...`）** に置いてください。

### 4. スマホ・別 PC から Tailscale 経由でアクセスする（Caddy 不要）

リバースプロキシ（Caddy 等）を立てなくても、Tailscale 標準の **`tailscale serve`** 1 コマンドで自動 HTTPS 証明書付き公開ができます：

```sh
# Linux / macOS（または WSL2 内で Tailscale を動かしている場合）
tailscale serve --bg 8798

# WSL2 の Overtone を Windows 側 Tailscale から公開する場合（PowerShell）
tailscale serve --bg http://127.0.0.1:8798
```

表示された URL（例: `https://<マシン名>.<tailnet名>.ts.net`）を `~/.config/overtone/config.yaml` に設定して再起動します：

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

## モデル構成と課金・認証安全設計

`model` には正式モデル ID をそのまま指定します（エイリアスなし）。

| モデル ID | 主な役割 | 初期状態 | 課金方式 |
|---|---|---|---|
| `claude-fable-5-2` | 高度な設計・アーキテクチャ・複雑な意思決定・根本原因分析 | 有効 | `claude.ai` サブスク |
| `claude-opus-5-6` | 難易度の高い実装・技術判断・技術レビュー | 有効 | `claude.ai` サブスク |
| `claude-sonnet-5-6` | 通常実装・テスト・不具合修正 | 有効 | `claude.ai` サブスク |
| `gpt-6.3-astra` | フロントエンド UI・セカンドオピニオン | 有効 | ChatGPT サブスク |
| `gpt-6.2-sol` | Claude 利用制限中の範囲限定タスク代替 | 有効 | ChatGPT サブスク |
| `gpt-6-luna` | 非コードのバッチ処理・分類・トリアージ | 有効 | ChatGPT サブスク |
| `deepseek-reasoner` | 将来的な低コスト実行基盤 | **無効** | API 従量課金 |
| `claude-api-sonnet` | Claude API 従量課金枠 | **無効** | API 従量課金 |

- 子プロセス環境から `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` 等の従量課金環境変数を除去し、実行前に `claude auth status`（`authMethod == "claude.ai"`）および `codex login status`（`Logged in using ChatGPT`）を検証します。
- 利用制限到達時は `rate_limited` として待機し、リセット時刻到達後に自動再開します。有料 API への自動フォールバックは一切行いません。
- Codex の書き込みタスクは既定で `danger-full-access` sandbox、`read_only=true` は常に `read-only` sandbox で実行します（`config.yaml` の `codex_cli.sandbox` で変更可）。

---

## 管理 CLI コマンド

| コマンド | 機能 |
|---|---|
| `overtone install` | 設定・MCP・Always-on Rule・Skill・CLI リンクをインストール |
| `overtone enable` / `disable` | 設定・履歴を保持したまま Antigravity 統合を有効化／無効化 |
| `overtone start` / `stop` | Overtone Dispatcher & GUI HTTP サーバーの起動／停止（`pty_daemon` は維持） |
| `overtone status` | インストール・デーモン・Antigravity 統合・Claude / Codex 認証・タスク件数を表示 |
| `overtone gui` | GUI サーバーを起動してブラウザを開く |
| `overtone agents` / `tasks` | エージェント／タスク一覧とトークン消費を表示 |
| `overtone usage` | 使用量サマリー・軸別集計（`--group-by`）・CSV 出力（`--export csv`） |
| `overtone logs [task_id]` | タスクの Telemetry イベント・生ログ（`--raw`）、またはデーモンログを表示 |
| `overtone resume <task_id>` | `rate_limited` で待機中のタスクを手動再開 |
| `overtone models` | モデル一覧とライブ認証検証結果を表示 |
| `overtone uninstall` | マニフェストに基づき Overtone 管理項目のみを安全に除去 |

---

## セキュリティ上の注意

Overtone は **ローカル専用（`127.0.0.1`）または信頼済みプライベートネットワーク（Tailscale Serve 等）** での利用を前提としており、Web UI・API 自体にユーザー認証機構を持ちません。

- Web PTY ターミナルおよびプロジェクト／`$HOME` 配下のファイル閲覧機能を提供するため、**`0.0.0.0` バインドや Tailscale Funnel などで不特定多数のインターネットへ直接公開しないでください**。
- Codex 書き込みタスクのサンドボックスは既定で `danger-full-access` です。より厳格な隔離が必要な場合は `~/.config/overtone/config.yaml` の `codex_cli.sandbox` を `workspace-write` に変更してください。

---

## テスト

```sh
~/.local/share/overtone/venv/bin/pytest -v
```

---

## ライセンス

[MIT License](LICENSE) © 2026 Unmute Systems
