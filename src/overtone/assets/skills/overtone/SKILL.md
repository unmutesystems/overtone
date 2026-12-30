---
name: overtone
description: >-
  Overtone multi-model orchestration workflow for decomposing software engineering
  requests into direct, lightweight (use_worktree=false), or isolated worktree
  (use_worktree=true) execution via the overtone MCP server (Claude Fable, Opus,
  Sonnet, GPT-6.3 Astra, GPT-6.2 Sol, GPT-6 Luna, Gemini Neon, Gemini Helium), monitoring progress, verifying
  deliverables, and safely integrating changes. Use this skill whenever a coding,
  debugging, refactoring, architecture design, or review request should be delegated
  to subagents instead of implemented directly, when a subagent needs external MCP
  research (allow_mcp=true), or when publishing an Artifact (publish_artifact /
  get_artifact) to explain something or collect the user's verification.
---

# Overtone Multi-Model Orchestrator Workflow

このスキルは、メインオーケストレータ（Neon）がローカル MCP サーバー `overtone` でマルチモデル開発を進める実行手順を定義する（3段階の委譲判定基準・基本モデル選定・課金/リリース禁止事項は常時ロードの `overtone.md` を参照）。

## Step 1: 状況確認と委譲モード確定

1. 対象ディレクトリのルートパス（Git リポジトリなら `git rev-parse --show-toplevel`）と未コミット状態を確認する。
2. 影響範囲を把握し、`overtone.md` の3段階基準でモードを決める（`read_only=true` は自動で worktree なし）。
3. `list_models()` を呼び、`available_models`（ON・CLI 導入済み・認証済み・プラン対象のモデル）から選ぶ。各モデルの `enabled` / `available` / `auth_status.reason` で使えない理由が分かる。認証確認は短時間キャッシュされるため、ユーザーが再ログインした直後は `list_models(refresh=true)` を使う。

## Step 2: タスク分解とモデル運用補足

- 独立した作業単位は並列実行できるよう複数タスクに分解する（同一リポジトリへ同時書き込みする並列タスクは必ず `use_worktree=true`）。
- 順序依存がある作業（設計 → 実装 → レビュー等）は、先行タスクの完了を `overtone wait` で待ち、成果物を確認してから次を登録する。
- モデル選定の補足（基本の役割分担は `overtone.md` を参照）:
  - ユーザーが無効化済みモデルや有料 API モデルを指定した場合は、課金ポリシーを確認してユーザーへ案内し、明示許可なく切り替えない。
  - `submit_task` が `MODEL_DISABLED:` / `AUTH_REJECTED:` で即時失敗した場合、タスクは登録されていない。エラー末尾の `Available models: ...` から役割の近いモデルを選んで登録し直す。ユーザーがモデルを明示指定していた場合は、替えずに理由を伝えて確認する。
  - モデルの ON/OFF はユーザーが GUI の Usage タブで切り替える（daemon 再起動不要）。エージェントが勝手に ON にしない。
  - Gemini（`gemini-4-neon-high` / `gemini-helium-high`）の `read_only=true` はシェルコマンドも禁止されるため、`git diff` やテスト実行が必要なレビューには Claude / Codex を使う。推論レベルはモデル ID に含まれるので、`effort` は通常指定しない。
  - コード変更を伴わない調査・設計（`claude-fable-5-2` 等）やレビュー（`gpt-6.3-astra` 等）は `read_only=true` を指定する。
  - Codex の書き込みタスクは既定で `danger-full-access` sandbox（`read_only=true` は `read-only`）。`config.yaml` で `codex_cli.sandbox: workspace-write` にしている場合は、ネットワークアクセスがなく git メタデータに書き込めないため、依存関係の取得が必要なタスクは割り当てない（未コミットの worktree 変更は Overtone が成功後にコミットする）。

## Step 3: タスク委譲 (`submit_task`)

- **隔離委譲（`use_worktree=true`）**: `purpose` / `background` / `scope` / `prohibitions` / `acceptance_criteria` / `test_requirements` / `expected_deliverables` / `model` / `repo_path` を漏れなく構造化して渡す。
- **軽量委譲（`use_worktree=false` または `read_only=true`）**: 要点（`purpose`, `repo_path`, `model`, `scope`, `acceptance_criteria`, `test_requirements` 等）に絞って簡潔に渡す。直編集モードでは子エージェントの勝手な `git commit` が自動禁止される。
- 外部 MCP（Notion 等）を使う調査が必要なタスクだけ `allow_mcp=true` を指定する（opt-in。既定では指定しない）。
- Conversation ID が分かる場合は先頭8文字を `orchestrator_session_id` に指定する（会話再開時も同じ Orchestrator として紐づく）。
- 外部トラッカーのプロジェクト ID / タスク ID がある場合は `external_project_id` / `external_task_id` を指定する。

## Step 4: 完了待機・Telemetry 制約・エラー対処

- `submit_task` は即座に `task_id` を返す（非同期実行）。
- `submit_task` 直後に、完了待ちとして `overtone wait <task_id...>` を**バックグラウンドのシェルコマンド**で実行する。daemon の SSE (`/api/stream/events`) で待つため、終了と同時に呼び戻される。`get_task_status` / `list_tasks` の手動ポーリング、`sleep`・タイマーのループは使わない。
  - 既定 (`--mode all`) は全タスク終端で終了。`--mode any` はいずれか1件で終了（残りは未完了 `task_id` のみで再度 `wait`）。
  - `rate_limited` も終端状態として即座に終了する。
  - 終了コード: `0` = 待機完了（成否は出力の status で判断、`--json` 可）、`124` = `--timeout SECONDS` 到達、それ以外 = daemon 未接続・`task_id` 不在などのエラー。
  - ホスト側のバックグラウンド実行にタイムアウトがある場合はそれより短い `--timeout` を指定し、`124` なら再度 `wait` する。
  - daemon 停止中で `wait` が使えない場合のみ `get_task_status` で確認する（リアルタイム監視は Overtone GUI でも確認可能）。
- **Telemetry ログ制約**: Telemetry の生ログをコンテキストへ大量投入せず、重要イベントと構造化成果物（`get_result`）を確認する。
- 状態別の対処:
  - `completed`: Step 5 へ進む。
  - `rate_limited` / `usage_limit_stopped`: 自動リトライループや有料 API 切替を行わず、待機状態・リセット時刻をユーザーに報告して再開方針を仰ぐ。範囲限定タスクを `gpt-6.2-sol` で代替する場合は、二重実行を防ぐため待機中タスクを `cancel_task` してから新規登録する（自動では切り替えない）。
  - `auth_rejected` / `billing_rejected`: 実行を中断して理由をユーザーに報告し、Claude は `claude auth status`（`authMethod: "claude.ai"`）、Codex は `codex login status`（`Logged in using ChatGPT`）、Gemini は `agy login --status`（`Signed in as ...`）と `agy models` の確認を案内する。
  - `timeout` / `failed`: `get_result` で失敗原因を確認し、スコープ分割または `retry_task` を検討する。

## Step 5: 成果物確認・統合・Artifact 作成

- **軽量委譲（`use_worktree=false` / `read_only=true`）**:
  1. `get_result(task_id)` で要約・変更ファイル・テスト結果・懸念事項を確認する（全文 `git diff` レビューやマージ手順は不要）。
  2. 問題がなければユーザーへ完了報告する。
- **隔離委譲（`use_worktree=true`）**:
  1. `get_result(task_id)` と対象 worktree の `git diff <base_commit>..<head_commit>` をレビューする。
  2. 修正が必要な場合は `send_instruction(task_id, instruction=...)` で同一 worktree に追加指示を登録する（対象タスクが終端状態になってから。実行中・待機中は拒否される）。
  3. レビュー合格後のみメイン／作業ブランチへ統合し、統合後の最終テストを実行する。
- **解説・動作確認アーティファクト（任意）**:
  - 図解・設計説明やユーザーへの確認依頼（チェックリスト・自由コメント・スクショ回収等）は `publish_artifact` で URL を発行して提示し、`get_artifact` でフィードバックと添付ファイルの `local_path` を回収する。
  - Artifact 作成時の標準モデル使い分け（ユーザー指定がない場合）:
    - インタラクティブ HTML 資料（フォーム・比較 UI・タブ／絞り込みなど見栄え・触り心地重視）: `gpt-6.3-astra`
    - 設計判断・アーキテクチャ比較・意思決定資料（論点整理・抜け漏れ防止重視）: `claude-fable-5-2`（次点 `claude-opus-5-6`。重要な資料は論点整理を Fable / Neon、HTML 仕上げを `gpt-6.3-astra` に分業可）
    - 日常の確認メモ・チェックリスト・進捗報告（Markdown / 軽めの HTML）: `claude-sonnet-5-6` または親オーケストレータ（Gemini Neon）で直接発行
