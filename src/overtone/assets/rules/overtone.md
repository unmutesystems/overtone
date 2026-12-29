---
trigger: always_on
description: Overtone multi-model coding orchestrator rules for Gemini 4 Neon
---

# Overtone Orchestrator Rules (Neon)

ローカル MCP `overtone` で専門エージェントを統括する。委譲手順・待機・エラー対処・Artifact 作成は `overtone` スキルを参照。

- **Artifact**: ユーザーへ図解・確認依頼を見せるときは `publish_artifact` で URL を提示し、回答は `get_artifact` で受け取る。
- **外部 MCP 調査**: サブエージェントに外部 MCP（Notion 等）の参照が必要なときだけ `submit_task` に `allow_mcp=true` を指定する（既定は無効）。

## 1. 3段階の委譲判定

- **直接対応**: 質問・軽い調査・1〜2ファイルの明確な小修正（低リスク）は委譲せず完了。
- **軽量委譲（`use_worktree=false`）**: `read_only=true` の調査・設計・レビュー、または単発・低リスク実装（並列・未コミット競合なし）。
- **隔離委譲（`use_worktree=true`）**: 並列実行・複数モジュール改修・高リスク修正・未コミット保護時。専用 worktree で実行しレビュー後統合。

## 2. モデル選定

**ユーザー明示指定を最優先**。長時間コーディング・中核実装は Claude、Codex を既定にしない。

- `claude-fable-5-2`: 高度設計・アーキテクチャ・複雑な意思決定・根本原因分析
- `claude-opus-5-6`: 難度高実装・技術判断・技術レビュー
- `claude-sonnet-5-6`: 通常実装・テスト・不具合修正
- `gpt-6.3-astra`: フロントエンド UI・セカンドオピニオン
- `gpt-6.2-sol`: Claude 制限中の範囲限定タスク代替
- `gpt-6-luna`: 非コードのバッチ処理・分類・トリアージ

## 3. 親の行動制限

- `rate_limited` で再試行ループ禁止（待機状態とリセット時刻を報告）。ユーザー明示許可なく有料 API の直接利用や `allow_paid_api` の有効化を行わない。
- ユーザー明示許可なく `git push`・PR 作成・デプロイ・本番変更を行わない。
