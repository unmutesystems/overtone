# Changelog

Release notes for Overtone. `scripts/release.sh` publishes the section of the released version and keeps
`src/overtone/assets/CHANGELOG.md` (bundled with the package, so that notes are readable offline) identical to this file.

## [1.2.1] - 2026-12-30

### Usage & Models UI

- Streamlined the **Usage** view into **Quotas & Models** and **Storage**, removing the unused Cost Overview panel and duplicate read-only models table.
- Merged provider authentication and subscription metadata (`Method`, `Billing mode`, `Subscription`, `Plan tier`, `Login expires`) directly into the **Provider Quotas & Auth** cards.
- Replaced the per-provider model cards with a full-width editable **Models** table featuring ON/OFF toggles, inline routing `role` editing, per-model reset, and **Reset to defaults** / **Refresh auth** controls.

## [1.2.0] - 2026-12-30

### Antigravity (Gemini) Subagent Adapter

- Added the `agy_cli` subagent adapter with **Gemini Neon** (`gemini-4-neon-high`) and **Gemini Helium** (`gemini-helium-high`) using Antigravity CLI headless `stream-json` mode with Google OAuth sign-in verification, per-model plan availability checks via `agy models`, strict paid-API env stripping, `useG1Credits: false`, and session `permissions.deny` guards.

### Dynamic Model Routing & Usage Tab Controls

- Added per-model **ON/OFF checkboxes**, **inline routing `role` editing**, individual **Reset**, header **Reset to defaults** (`POST /api/models/reset`), and **Refresh auth** inside the Usage tab's Subscription Auth cards — applied immediately without restarting the daemon and persisted in SQLite.
- Unified model routing around `config.yaml` + GUI overrides (Single Source of Truth): removed hardcoded model lists from rules, skills, and MCP instructions so orchestrators always route from `list_models()` `available_models` and their live `role` descriptions.
- Added fail-fast auth/availability validation on `submit_task` that immediately reports currently available models when a requested model is disabled, uninstalled, unauthenticated, or outside the active plan.

### Terminals Launcher & In-App Update UX

- `+ Add new` now detects installed CLIs via `available_presets` in `GET /api/terminals`, visually disables uninstalled CLIs as `Not installed`, auto-selects an installed preset, and formats launcher errors (such as missing commands) into user-friendly messages.
- Improved the update notification flow: the pre-update toast now offers direct **Install & restart**, a one-time **Updated to vX.Y.Z.** toast with **View release notes** appears after restarting onto a new version, and the topbar version display has been refined into a clean typographic lockup.

## [1.1.0] - 2026-12-30

### Terminals & Directory Picker

- Added a permission-aware **Browse** directory picker modal to `+ Add new` with breadcrumb navigation, folder filtering, hidden-folder toggle, Git repository badges, lock indicators for unreadable folders, and inline `+ New folder` creation.
- `+ Add new` now defaults its Directory field to the currently active terminal's working directory.
- Streamlined docked Shell **Send to agent** into one-click instant send for selections or single-screen output, with clear **Visible screen** and **Full scrollback** buttons when scrollback exists.
- Removed the duplicate `Spin out to full terminal` entry from the Shell actions menu and fixed the full-width bottom divider below collapsible project groups in the Terminals sidebar.

### Documentation

- Clarified in `README.md` / `README.ja.md` that `node` / `npm` is only required when building from source.

## [1.0.0] - 2026-12-29

First major release of Overtone — the self-hosted multi-model Agentic Development Environment (ADE) cockpit for **Antigravity (Gemini)**, **Claude Code**, and **Codex CLI**.

### Multi-Model Orchestration

- Parallel task dispatch (up to 20 concurrent agents) across Claude (`claude-fable-5-2`, `claude-opus-5-6`, `claude-sonnet-5-6`) and Codex (`gpt-6.3-astra`, `gpt-6.2-sol`, `gpt-6-luna`) on your existing subscriptions, with strict paid-API guards and rate-limit wait/resume.
- Opt-in external MCP access (`allow_mcp=true`) for research subagents while structurally preventing recursive delegation via CLI filters and `OVERTONE_SUBAGENT=1`.
- Project × session orchestrator grouping (`{project}#{session}`), server-side search, project/scope filtering, and incremental pagination (`Load more`).
- Event-driven `overtone wait` over SSE.

### Terminals, Reader, Files & Docked Shell

- Persistent Linux PTY terminals (`pty_daemon`) that survive HTTP daemon restarts and upgrades, with a prompt to create missing directories on `+ Add new`.
- Real-time Markdown **Reader** with inline local image rendering (clickable for full preview), **Files** viewer (code highlight, Markdown, PDF, media), and streaming **Attachments** with no file-size cap.
- Docked right-pane **Shell** with spin-out to a full terminal and hybrid **Send to agent** writeback (short selections/outputs sent inline; long outputs saved as `.log` attachments and auto-submitted).

### Artifacts & Multi-Agent Integrations

- Interactive HTML / Markdown / SVG **Artifacts** (`publish_artifact` / `get_artifact`) with automatic writeback notifications to linked terminals.
- `overtone install` / `enable` / `disable` / `uninstall` automatically integrates **Antigravity**, **Claude Code** (`~/.claude.json` + skill), and **Codex CLI** (`~/.codex/config.toml` + skill) without modifying `CLAUDE.md` or `AGENTS.md`.
- Passive 3-provider usage, quota, and storage analytics with zero LLM calls.

### Release Distribution & In-App Self-Update

- Rate-limit-free update checks via GitHub Releases CDN (`latest.json` with ETag & caching), in-app **Release Notes** modal from the topbar version badge, and SHA-256 verified one-click upgrades (`overtone upgrade` / GUI **Update**) with automatic rollback and browser reload.

## [0.2.0] - 2026-12-29

Initial public preview.

- Multi-model orchestration dispatcher, Git worktree isolation, 3-pane Terminals/Reader/Files/Attachments/Shell, interactive Artifacts, and 3-provider Usage & Quotas.
