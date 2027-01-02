# Changelog

Release notes for Overtone. `scripts/release.sh` publishes the section of the released version and keeps
`src/overtone/assets/CHANGELOG.md` (bundled with the package, so that notes are readable offline) identical to this file.

## [1.4.1] - 2027-01-02

### Usage Quotas UI

- Unified quota bucket ordering across Antigravity, Claude, and Codex cards so standard weekly (`weekly` / `7d`) limits align across the top row, followed by `5h` limits, then scoped weekly buckets (such as `Fable (7d)`) and chartless buckets.

## [1.4.0] - 2027-01-02

### Terminals Sidebar, Status & Alt-Screen Replay

- Added priority sorting and project-level pinning to the Terminals sidebar: pinned projects stay at the top and support drag-and-drop reordering (restricted to pinned projects and their terminals), while unpinned projects and rows automatically bubble up by status (`error` > `ready` > recent activity).
- Cleared past subagent error dots (`failed`, `timeout`, `auth_rejected`, `billing_rejected`, `usage_limit_stopped`) once the terminal is viewed or newer working activity (blue) begins, while keeping active `rate_limited`, `stalled`, and non-zero terminal exit errors visible.
- Fixed full-screen alt-screen TUI (`agy`, `vim`, etc.) display corruption after truncated 128 KiB history replays and reconnects by tracking DEC private modes on the server and restoring alt-screen modes with a resize-bounce repaint on reconnect.

### Reader Sticky Prompts & Usage Quotas

- Added collapsible sticky user prompts to the Markdown **Reader** (`TranscriptPane`): short prompts stick at the top immediately, long prompts scroll normally until compact height remains and then collapse with fade + `Show more` / `Show less` and `You ↑` jump-to-original, pushed out smoothly by the next prompt.
- Updated `CodexQuotaCollector` to read live Codex rate limits via `codex app-server` (`account/rateLimits/read`, zero LLM calls) with local session JSONL fallback, fixing stale quota readings when running `--ephemeral` subagents.
- Rendered Usage **Quota Burndown** frames, grids, axes, `Now` line, ideal pace line, and current-value dots immediately from `overview` before `/api/analytics/quota-history` finishes loading to prevent layout shifts.

### Delegation Policy & Opt-In Remote Operations

- Added opt-in `allow_remote: bool = False` to `submit_task` (inherited by follow-ups, rejected with `read_only=True`) across Claude Code, Codex CLI, and Antigravity adapters so approved heavy remote operations (opening PRs, releases, deploys) can be delegated safely while preserving default blocks, force-push guards, and `git remote set-url` blocks.
- Tightened Overtone rules, skills, and MCP instructions to **delegate by default** and balance work across multiple subscription providers.

## [1.3.0] - 2026-12-31

### Claude Code & Codex CLI Full Orchestration Profile

- Added configurable per-client MCP profiles via `integrations.claude_code.mcp_profile` and `integrations.codex_cli.mcp_profile` (`artifacts` | `full`) in `config.yaml`, plus `--claude-profile` / `--codex-profile` options on `overtone install` and `overtone enable`.
- Persists `full` / `artifacts` across `install`, `enable`, `disable`, and `upgrade`, installs a self-contained full orchestration + Artifacts skill (`assets/skills/overtone-full/SKILL.md`) without touching `CLAUDE.md` or `AGENTS.md`, preserves all recursion guards (`OVERTONE_SUBAGENT=1`, Codex `env_vars`, Claude `mcp__overtone__*` block), and reports the active profile in `overtone status` and `overtone install`.

### Quota Burndown Charts & Aligned Provider Cards

- Added passive, low-load SQLite quota history recording (`provider_quota_history`, 30-minute default sampler `telemetry.quota_sample_interval_seconds`, one-time startup seeding from existing Claude/Codex logs) and `GET /api/analytics/quota-history`.
- Embedded compact inline-SVG **Quota Burndown** charts (ideal pace line, actual remaining curve, pace projection badge) directly beneath each active quota meter bar inside **Provider Quotas & Auth**.
- Aligned the 3 provider cards across columns on desktop using CSS `subgrid` with uniform quota block heights, and hid the redundant `OK` badge on healthy cards (showing badges only when uninstalled or auth fails).

### Topbar Concurrency Meter, Notifications & Terminals UX

- Added live-resizable, SQLite-persisted global concurrency (`PATCH /api/system/concurrency`) and replaced the topbar `0/6` counter with a borderless, variable-width **discrete slot meter** and popover adjuster; removed the redundant top-right refresh button.
- Wired real browser/OS notifications when the bell is enabled for terminal ready-for-input, terminal error/rate-limit, new response-required Artifacts, unfocused windows, plus an immediate confirmation notification when enabling.
- Removed the fixed `900px` cap on the Terminals right pane (Artifacts / Files / Reader / Shell), dynamically allowing it to expand up to the main terminal pane's minimum width.
- Fixed release notes caching in `updater.py` so newly installed releases immediately invalidate stale caches and surface bundled changelog notes.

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
