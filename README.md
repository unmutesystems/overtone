<p align="center">
  <img src="web/public/icon.svg" alt="Overtone" width="76" height="76" />
</p>

<h1 align="center">Overtone</h1>

<p align="center">
  <strong>A Self-Hosted, Multi-Model Agentic Development Environment (ADE)</strong><br />
  Orchestrate <b>Antigravity (Gemini)</b>, <b>Claude Code</b>, and <b>Codex CLI</b> across multiple repositories from one zero-SSH Web / PWA cockpit.
</p>

<p align="center">
  <a href="https://unmute.systems/overtone"><strong>Website</strong></a> · <strong>English</strong> · <a href="README.ja.md">日本語</a>
</p>

<p align="center">
  <img src="docs/media/orchestration.gif" alt="Overtone multi-model parallel orchestration across repositories" width="960" />
</p>

---

## Why Overtone?

Overtone is a **pro-grade Agentic Development Environment (ADE)** built for engineers who run multiple coding agents across real projects on their own machine.

### Built for Self-Hosted Dev Machines — Zero SSH Needed
If you have a **Linux workstation / home server / WSL2 box** reachable over `localhost` or **Tailscale**, Overtone gives you a full browser & PWA cockpit over HTTP(S). Launch persistent agent terminals, inspect files, run shells, and review deliverables directly from your laptop or phone — **without opening SSH**.

### No Vendor Lock-In. No Cloud Sandbox Walls.
Compared to single-vendor cloud workspaces (such as Claude Projects or cloud sandboxes):

- **Let every model do what it does best**: Route architecture and root-cause analysis to **Claude Fable**, heavy implementation and code review to **Claude Opus / Sonnet**, and frontend UI craft or second opinions to **GPT-6.3 Astra** — coordinated seamlessly from **Antigravity (Gemini)** via a lean MCP harness.
- **Runs directly on your real host**: No artificial cloud sandbox restrictions. Your agents work directly with your real Git repositories, local databases, Docker containers, private CLIs, and full local toolchain — isolated safely per task using Git worktrees.
- **Multi-project throughput & balanced quota efficiency**: Managing multiple repositories in parallel becomes effortless (per-project concurrency limits, green ready-toasts, and `Alt+]` FIFO queue jumping). Spreading work across **Antigravity + Claude + Codex** subscriptions keeps weekly and 5-hour quotas balanced instead of burning through a single vendor's limit.
- **Interactive verification with direct agent write-back**: Have agents publish interactive HTML/Markdown verification sheets and checklists in **Artifacts**. When you check items off and submit your decision, Overtone **writes your response straight back into the linked agent terminal** so the agent immediately resumes with zero copy-paste.

---

## Quick Start

### Prerequisites
- **OS**: Linux, macOS, or **WSL2** on Windows (uses native Linux PTYs)
- **Tools**: `python3` (3.11+), `git` (`node` / `npm` only needed when building from source)
- **Agent CLIs** (install whichever ones you use):
  - `agy` — Google Antigravity CLI
  - `claude` — Claude Code CLI (`claude.ai` subscription login)
  - `codex` — OpenAI Codex CLI (ChatGPT subscription login)

### 1. One-Line Install

```sh
curl -fsSL https://raw.githubusercontent.com/unmutesystems/overtone/main/install.sh | sh
```

<details>
<summary>Or install from a local Git clone / uninstall</summary>

```sh
# Local checkout install
git clone https://github.com/unmutesystems/overtone.git
cd overtone
./install.sh

# Safe manifest-based uninstall (preserves your config & history)
curl -fsSL https://raw.githubusercontent.com/unmutesystems/overtone/main/install.sh | sh -s -- uninstall
```

</details>

If `~/.local/bin` is not on your `PATH`, add `export PATH="$HOME/.local/bin:$PATH"` to `~/.bashrc` or `~/.zshrc`.

What `install.sh` sets up (without modifying your existing `AGENTS.md`):
- Isolated runtime & manifest: `~/.local/share/overtone/`
- User config: `~/.config/overtone/config.yaml`
- CLI entrypoint: `~/.local/bin/overtone`
- Antigravity integration: MCP server `overtone`, lean always-on rule (`~/.gemini/config/rules/overtone.md`), and on-demand workflow skill (`~/.gemini/config/skills/overtone/SKILL.md`)
- Claude Code integration (when detected): artifacts-only MCP server `overtone` (`serve --profile artifacts`) in `~/.claude.json` and skill `~/.claude/skills/overtone/SKILL.md` (`CLAUDE.md` is not modified)
- Codex CLI integration (when detected): the same MCP server in `~/.codex/config.toml` and skill `~/.codex/skills/overtone/SKILL.md`

### 2. Start the Cockpit

```sh
overtone status   # verify Antigravity / Claude Code / Codex CLI integration & subscription auth
overtone start    # start local Dispatcher & Web/PWA server at http://127.0.0.1:8798
```

Open **`http://127.0.0.1:8798`** in Chrome or Edge. Because browsers treat `127.0.0.1` / `localhost` as a secure context, **PWA installation, Web Notifications, and clipboard paste work out of the box with no HTTPS proxy required**.

- **WSL2 tip**: Run `overtone start` inside WSL2 and open `http://127.0.0.1:8798` directly from Windows Chrome/Edge (keep Git repos under WSL2's `~/` rather than `/mnt/c/` for fast worktrees).

### 3. Remote Access via Tailscale Serve (No Caddy / Reverse Proxy Required)

Access your dev server from another PC or phone with automatic HTTPS in one command:

```sh
# Linux / macOS (or Tailscale inside WSL2)
tailscale serve --bg 8798

# Exposing WSL2 Overtone via Windows Tailscale (PowerShell)
tailscale serve --bg http://127.0.0.1:8798
```

Set the resulting `https://<machine>.<tailnet>.ts.net` URL in `~/.config/overtone/config.yaml` and restart:

```yaml
server:
  host: "127.0.0.1"
  port: 8798
  public_url: "https://<machine>.<tailnet>.ts.net"
```

```sh
overtone stop && overtone start
```

---

## Core Capabilities

### Auto-Orchestration & Lightweight Harness
Just open `agy` in any Git repository and describe your goal. Overtone's lean always-on rule (~1.8 KB) and on-demand `SKILL.md` guide the orchestrator to choose between **direct edits**, **lightweight delegation (`use_worktree=false`)**, and **isolated Git worktree parallelism (`use_worktree=true`)** — up to 20 concurrent agents with SSE completion waiting (`overtone wait`), multi-project tag filtering, and live telemetry drawers.

<p align="center">
  <img src="docs/media/orchestration.png" alt="Orchestration graph showing parallel Claude and Codex agents across multiple projects" width="960" />
</p>

---

### 1. Reader — Live Markdown Transcript Viewer
Follow `agy`, `claude`, and `codex` conversations in clean rendered Markdown→HTML alongside the raw PTY terminal. Includes one-click **Copy** buttons on code snippets and clickable file/artifact links that peek directly in the right pane.

<p align="center">
  <img src="docs/media/reader.png" alt="3-pane Terminals view with live Markdown Reader right pane" width="960" />
</p>

---

### 2. Interactive Artifacts — Verification Sheets & Agent Write-Back
Agents can publish **sandboxed interactive HTML or Markdown Artifacts** — such as live UI comparisons, architecture decision matrices, or QA verification checklists — using the built-in `window.overtone` bridge. When you check off items and click **Submit**, Overtone records your decision and **automatically notifies the linked agent terminal** to keep going.

<p align="center">
  <img src="docs/media/artifact-review.gif" alt="Interactive HTML Artifact theme preview, verification checklist, and automatic agent terminal notification" width="960" />
</p>

---

### 3. Unlimited Local Attachments
Drag and drop or `Ctrl+V` screenshots, screen recordings, PDFs, or archives directly into any terminal. Files stream straight to disk as raw binary with **no artificial file size cap**, automatically insert their local path into your prompt, and stay browsable in the **Attachments** right pane.

---

### 4. Project Files Browser & File Peek
Inspect your repository without leaving the browser. The **Files** right pane provides a full directory tree, clickable parent-directory breadcrumbs, lazy-loaded syntax highlighting, and inline previews for Markdown, PDF, images, and video.

<p align="center">
  <img src="docs/media/files-viewer.png" alt="Project Files right pane with syntax-highlighted Python code alongside an active agent terminal" width="960" />
</p>

---

### 5. Docked Shell & Instant Spin-Out
Need to run tests, inspect `git log`, or boot a local dev server? Click the **Shell** button in any terminal header to open a shell right beside your agent in the exact same project directory. Click **Maximize** to spin it out into its own persistent terminal session — surviving HTTP restarts via the `pty_daemon` sidecar.

<p align="center">
  <img src="docs/media/shell-and-spinout.gif" alt="Opening a docked project Shell beside the agent, starting a local server, and spinning it out" width="960" />
</p>

---

### 6. Multi-Provider Quotas & Subscription Safety
Monitor **Antigravity (Gemini)**, **Claude (`claude.ai`)**, and **Codex (ChatGPT)** subscription quotas side by side. Overtone strips pay-as-you-go API key environment variables from subagent processes, verifies subscription login before execution, **never silently falls back to paid APIs**, and cleanly waits and auto-resumes when a rate limit is hit.

<p align="center">
  <img src="docs/media/usage-quotas.png" alt="3-provider quota gauges and strict subscription-only billing policy" width="960" />
</p>

---

## Default Model Routing

Models use official versioned IDs directly (customizable in `~/.config/overtone/config.yaml`):

| Model ID | Role | Default | Billing Mode |
|---|---|---|---|
| `claude-fable-5-2` | Architecture, complex design decisions, root-cause analysis | Enabled | `claude.ai` subscription |
| `claude-opus-5-6` | High-difficulty implementation, technical review | Enabled | `claude.ai` subscription |
| `claude-sonnet-5-6` | Standard implementation, tests, bug fixes | Enabled | `claude.ai` subscription |
| `gpt-6.3-astra` | Frontend UI, interactive HTML Artifacts, second opinions | Enabled | ChatGPT subscription |
| `gpt-6.2-sol` | Scoped fallback tasks when Claude is rate-limited | Enabled | ChatGPT subscription |
| `gpt-6-luna` | Non-code batching, classification, triage | Enabled | ChatGPT subscription |
| `deepseek-reasoner` | Optional low-cost API execution | **Disabled** | Pay-as-you-go API |

---

## CLI Reference

| Command | Description |
|---|---|
| `overtone install` | Install config, MCP servers, Always-on Rule, Skills, and CLI links |
| `overtone enable` / `disable` | Toggle Antigravity, Claude Code, and Codex CLI integrations while preserving config & history |
| `overtone start` / `stop` | Start or stop the Dispatcher & Web UI server (`pty_daemon` sessions stay alive) |
| `overtone status` | Show installation, daemon, agent integrations, auth, and task counts |
| `overtone gui` | Start the server if needed and open Overtone in your browser |
| `overtone agents` / `tasks` | List recent agents / tasks and token usage |
| `overtone usage` | Usage summary, grouped breakdowns (`--group-by`), and CSV export (`--export csv`) |
| `overtone logs [task_id]` | Inspect task telemetry events, raw logs (`--raw`), or daemon logs |
| `overtone wait <task_id...>` | Block via SSE until delegated tasks reach a terminal state |
| `overtone resume <task_id>` | Manually resume a `rate_limited` task |
| `overtone models` | Show model catalog and live subscription auth checks |
| `overtone upgrade` | Check for and install the latest GitHub Release (SHA-256 verified, terminals stay alive) |
| `overtone uninstall` | Safely remove Overtone-managed items using the install manifest |

---

## Security Notice

Overtone is designed for **localhost (`127.0.0.1`) or trusted private networks (e.g., Tailscale Serve)** and does not include built-in multi-user authentication.

- Because it exposes interactive Web PTY terminals and local file browsing (`cwd` / `$HOME`), **do not expose Overtone directly to the public internet** (e.g., `0.0.0.0` binding or Tailscale Funnel).
- Codex write tasks default to `codex_cli.sandbox: danger-full-access` (while `read_only=true` always runs in `read-only`). Change `codex_cli.sandbox` to `workspace-write` in `~/.config/overtone/config.yaml` if you prefer stricter sandboxing.

---

## Development & Tests

```sh
~/.local/share/overtone/venv/bin/pytest -v
```

---

## License

[MIT License](LICENSE) © 2026 Unmute Systems
