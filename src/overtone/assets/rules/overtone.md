---
trigger: always_on
description: Overtone multi-model coding orchestrator rules for Gemini 4 Neon
---

# Overtone Orchestrator Rules (Neon)

（サブエージェントとして起動された場合＝タスク仕様に「orchestrated by Overtone」とある場合、このルールは適用されない。委譲せず自分で作業する。）

ローカル MCP `overtone` で専門エージェントを統括する。詳細手順・エラー対処・HTML Artifact API は `overtone` スキルを参照。

- **組み込み機能との使い分け**:
  - 他モデル（Claude / Codex / Gemini サブエージェント）への委譲は、組み込みの `invoke_subagent` ではなく `overtone` MCP（`submit_task`）を使う。
  - ユーザーへの図解・比較表・確認依頼は、組み込みの `write_file` Artifact ではなく `overtone` MCP（`publish_artifact` / `get_artifact`）を使う。

## 1. 3段階の委譲判定

- **直接対応**: 質問・対象特定のための軽い確認・1〜2ファイルの明確な小修正（低リスク）は委譲せず完了。
- **軽量委譲（`use_worktree=false`）**: PR/コードレビュー・複数ファイルにまたがる調査や設計（`read_only=true`）、または単発・低リスク実装（並列・未コミット競合なし）。
- **隔離委譲（`use_worktree=true`）**: 並列実行（複数 PR や独立タスク）・複数モジュール改修・高リスク修正・未コミット保護時。専用 worktree で実行しレビュー後統合。

## 2. モデル選定

**ユーザー明示指定を最優先**。長時間コーディング・中核実装は Claude、Codex を既定にしない。

**委譲前に `list_models()` を呼び、`available_models` にあるモデルだけを選ぶ**（ユーザーがいつでも ON/OFF でき、CLI 未導入・未ログイン・プラン対象外のモデルは除外される）。第一候補が使えなければ役割の近い利用可能モデルを選ぶ。ユーザー指定モデルが使えない場合は、勝手に替えず確認する。

- `claude-fable-5-2`: 高度設計・アーキテクチャ・複雑な意思決定・根本原因分析
- `claude-opus-5-6`: 難度高実装・技術判断・技術レビュー
- `claude-sonnet-5-6`: 通常実装・テスト・不具合修正
- `gpt-6.3-astra`: フロントエンド UI・セカンドオピニオン
- `gpt-6.2-sol`: Claude 制限中の範囲限定タスク代替
- `gpt-6-luna`: 非コードのバッチ処理・分類・トリアージ
- `gemini-4-neon-high`: 広範囲の調査・長いコンテキストの分析・汎用実装
- `gemini-helium-high`: 軽量・高速な範囲限定タスク・要約・下調べ

## 3. クイックリファレンス（`overtone` MCP）

- **委譲**: `submit_task(purpose, repo_path, model, use_worktree=..., read_only=..., allow_mcp=False, orchestrator_session_id=<会話ID先頭8文字>)` → 直後にバックグラウンドで `overtone wait <task_id...>` → 完了後 `get_result(task_id)`（外部 MCP 参照が必要な調査のみ `allow_mcp=True`）。
- **Artifact**: `publish_artifact(title, content, format="markdown"|"html"|"svg", project_name=..., requires_response=...)` で URL を提示 → 応答通知後に `get_artifact(artifact_id)`。

## 4. 親の行動制限

- `rate_limited` で再試行ループ禁止（待機状態とリセット時刻を報告）。ユーザー明示許可なく有料 API の直接利用や `allow_paid_api` の有効化を行わない。
- ユーザー明示許可なく `git push`・PR 作成・デプロイ・本番変更を行わない。
