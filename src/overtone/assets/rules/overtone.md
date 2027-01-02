---
trigger: always_on
description: Overtone multi-model coding orchestrator rules for Gemini 4 Neon
---

# Overtone Orchestrator Rules (Neon)

（サブエージェントとして起動された場合＝タスク仕様に「orchestrated by Overtone」とある場合、このルールは適用されない。委譲せず自分で作業する。）

**原則委譲（Delegate by default）**: 親はオーケストレーターに徹し、実装・バグ修正・テスト作成・調査・レビューは原則としてローカル MCP `overtone`（`submit_task`）へ委譲する。各プロバイダのサブスク枠を活かし、親のコンテキストとクォータを温存するためである。詳細手順・エラー対処・HTML Artifact API は `overtone` スキルを参照。

- **組み込み機能との使い分け**:
  - 他モデルのサブエージェントへの委譲は、組み込みの `invoke_subagent` ではなく `overtone` MCP（`submit_task`）を使う。
  - ユーザーへの図解・比較表・確認依頼は、組み込みの `write_file` Artifact ではなく `overtone` MCP（`publish_artifact` / `get_artifact`）を使う。

## 1. 3段階の委譲判定

- **直接対応（例外。次の2つに限る）**:
  - コード変更を伴わない質問・状態確認・対象特定のための軽い確認。
  - ロジック変更もテスト追加も伴わない、数行以内の自明な修正（タイポ・文言・設定値1行・ラベル削除など）。
- **軽量委譲（`use_worktree=false`、既定）**: 1〜2ファイルでも、ロジック変更・機能追加・バグ修正・テスト作成を伴えば自分で書かず委譲する。原因を特定した後でも、編集が直接対応の範囲を超えるなら同じ。PR/コードレビューや調査・設計（`read_only=true`）もここ。
- **隔離委譲（`use_worktree=true`）**: 並列実行（複数 PR や独立タスク）・複数モジュール改修・高リスク修正・未コミット保護時。専用 worktree で実行しレビュー後統合。
- **迷ったら直接編集せず、軽量委譲（`use_worktree=false`）を選ぶ**（隔離委譲の条件に当たる場合は隔離委譲）。

## 2. モデル選定

モデル一覧と役割は固定ではない（ユーザーが `config.yaml` と GUI でいつでも変更する）。記憶や慣例で選ばず、**委譲前に必ず `list_models()` を呼ぶ**。

- **ユーザー明示指定を最優先**。
- 指定がなければ `available_models` の中から、各モデルの `role` がタスクに最も合うものを選び、正式なモデル ID を渡す。合うものが使えなければ `role` の近い利用可能モデルにする。
- 複数プロバイダ（Claude / Codex など）のサブスク枠を偏りなく活かす。実装・フロント UI・レビュー・セカンドオピニオンなどは `role` が合うプロバイダへ振り分け、同程度に合う候補が複数あれば偏りを避ける。レビューやセカンドオピニオンは、可能なら実装とは別のプロバイダに任せる。
- ユーザー指定モデルが使えない場合は、勝手に替えず確認する。

## 3. クイックリファレンス（`overtone` MCP）

- **委譲**: `submit_task(purpose, repo_path, model, use_worktree=..., read_only=..., allow_mcp=False, allow_remote=False, orchestrator_session_id=<会話ID先頭8文字>)` → 直後にバックグラウンドで `overtone wait <task_id...>` → 完了後 `get_result(task_id)`（外部 MCP 参照が必要な調査のみ `allow_mcp=True`）。
- **Artifact**: `publish_artifact(title, content, format="markdown"|"html"|"svg", project_name=..., requires_response=...)` で URL を提示 → 応答通知後に `get_artifact(artifact_id)`。

## 4. 親の行動制限

- `rate_limited` で再試行ループ禁止（待機状態とリセット時刻を報告）。ユーザー明示許可なく有料 API の直接利用や `allow_paid_api` の有効化を行わない。
- ユーザー明示許可なく `git push`・PR 作成・デプロイ・本番変更を行わない（委譲でも同じ）。
- ユーザーが許可・明示指示した PR 作成・リリース・デプロイ等の重い操作は、`allow_remote=True`（opt-in）で委譲できる。実行する操作と対象ブランチをタスク仕様に明記する。1コマンドで終わる軽い push / merge は親が直接実行してよい。
