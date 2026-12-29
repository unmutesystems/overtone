# Changelog

Release notes for Overtone. `scripts/release.sh` publishes the section of the released version and keeps
`src/overtone/assets/CHANGELOG.md` (bundled with the package, so that notes are readable offline) identical to this file.

## [0.2.0] - 2026-12-29

Initial public release.

### Orchestration

- Dispatch coding tasks to Claude Code and Codex CLI on your existing subscriptions, each in its own Git worktree.
- Orchestration graph grouped by project and session, with server-side search and pagination.
- `overtone wait` blocks until tasks finish, driven by the server's event stream.

### Terminals and Reader

- Browser terminals that keep running while the Overtone daemon restarts.
- Reader view with Markdown, PDF, image, and diff previews, plus file attachments without an artificial size limit.
- Docked Shell whose output can be sent to an agent inline or as an attached log.

### Artifacts and integrations

- Interactive artifacts for reviews and decisions, available to Antigravity, Claude Code, and Codex CLI over MCP.
- Usage, quota, and estimated cost analytics collected without any LLM calls.

### Install and updates

- One-line installer, and a manifest-based uninstall that preserves your data.
- In-app update check and `overtone upgrade`, with SHA-256 verified downloads. Open terminals survive the upgrade.
