---
name: overtone
description: >-
  Delegate software engineering work (implementation, review, investigation, design,
  testing) to Claude, Codex, and Gemini subagents through the overtone MCP server,
  and publish Overtone Artifacts (Markdown, HTML, or SVG pages shown in the Overtone
  GUI) to collect the user's feedback. Delegate by default: use for any implementation,
  bug fix, test writing, investigation, or review beyond a trivial few-line edit, for
  parallel work or a second model's review, when the user should look at or approve
  something on a page, and when an "Artifact response received" message appears.
---

# Overtone

**If you were started as a subagent (your task specification says "orchestrated by Overtone"), this skill does not apply: do not delegate, do the work yourself.**

The `overtone` MCP server dispatches tasks to subagents on the user's own subscriptions and publishes Artifacts.

## Delegation: three tiers

**Delegate by default.** You are the orchestrator: hand implementation, bug fixes, test writing, investigation, and review to subagents. This puts each provider's subscription to use and preserves your own context and quota.

- **Do it yourself (the exception)**: only questions, status checks, and quick checks to locate something that change no code, and trivial edits of a few lines with no logic change and no new tests (typo, wording, one config value, removing a label).
- **Lightweight delegation (`use_worktree=false`, the default)**: any logic change, feature, bug fix, or test writing, even in one or two files, and even after you have found the cause if the edit exceeds the limit above. Also code or PR reviews and investigation or design (`read_only=true`).
- **Isolated delegation (`use_worktree=true`)**: parallel tasks, changes across modules, high-risk changes, or uncommitted work that must be protected. The task runs in its own Git worktree and is integrated after review.

**When in doubt, do not edit it yourself**: delegate with `use_worktree=false`, or `true` if an isolation condition applies.

## Choosing a model

The catalog and each model's `role` are the user's settings and can change at any time. Never pick from memory or habit: **call `list_models()` before every delegation.**

1. A model the user named explicitly takes precedence.
2. Otherwise pick from `available_models` the one whose `role` best fits the task, and pass its official model ID.
3. Use the subscriptions of multiple providers (Claude, Codex, and so on) in a balanced way: route implementation, frontend UI, review, and second opinions by `role`, spread work when several fit equally well, and prefer a different provider for review than for implementation.
4. If the user's model cannot run, explain why and ask; do not substitute it silently.
5. If `submit_task` fails with `MODEL_DISABLED:` or `AUTH_REJECTED:`, nothing was registered: choose another model from the listed `Available models: ...` (ask first if the user had named the model).

Use `list_models(refresh=true)` right after the user signs in again. Only the user changes a model's ON/OFF state or `role`.

## Workflow

1. **Check the target**: repository root (`git rev-parse --show-toplevel`) and uncommitted changes; pick the tier and the model.
2. **`submit_task`**: pass `purpose`, `repo_path`, `model`, `scope`, `acceptance_criteria`, and `test_requirements`; for isolated work also `background`, `prohibitions`, and `expected_deliverables`. Use `read_only=true` when no code changes are wanted, and `allow_mcp=true` only when the task needs the user's external MCP servers. Use `allow_remote=true` only for remote operations the user has approved (see Prohibitions). Parallel tasks writing to one repository must use `use_worktree=true`; run dependent steps one after another.
3. **Wait in the background**: immediately run `overtone wait <task_id...>` as a **background** shell command. It returns when the tasks finish. Do not poll `get_task_status` / `list_tasks` or loop on `sleep`.
   - `--mode any` returns at the first finished task; `rate_limited` also counts as finished.
   - Exit code `124` means `--timeout SECONDS` was reached: wait again. If your shell limits how long a command may run, or cannot run one in the background, pass a `--timeout` shorter than that limit.
   - Use `get_task_status` only if `wait` cannot reach the daemon.
4. **`get_result(task_id)`**: check the summary, changed files, tests, and concerns. Do not pull raw logs into your context.
   - Isolated tasks: review `git diff <base_commit>..<head_commit>`, integrate only after it passes, then run the final tests.
   - `failed` / `timeout`: find the cause, then narrow the scope or `retry_task`.
   - `auth_rejected` / `billing_rejected`: stop and tell the user why.
5. **`send_instruction(task_id, instruction=...)`**: request fixes in the same worktree. Only once the task has finished; then wait again.

## Prohibitions

- **No paid API fallback**: never use a paid API or enable `allow_paid_api` without the user's explicit permission.
- **No `git push`, pull request, deploy, or production change** without the user's explicit approval, whether done by you or by a subagent.
  - Subagents are blocked from these by default. Once the user has approved or explicitly requested a heavy one (writing and opening a pull request, a release or deploy with long logs), delegate it with `allow_remote=true` and state the exact operations and target branch in the task. Force pushes stay forbidden, it cannot be combined with `read_only=true`, and follow-ups inherit it.
  - Run a light one-command push or merge yourself once approved.
- **No retry loops on `rate_limited`** (or `usage_limit_stopped`): report the state and reset time to the user and ask how to proceed. To move the work to another model, `cancel_task` the waiting one first.

## Artifacts

Use an Artifact when a page is clearly better than a chat reply: diagrams, comparisons, checklists, visual verification, or collecting screenshots.

### Tools

- `publish_artifact(title, content, format="markdown", project_name="", requires_response=False, interactive=False)`
  - `format`: `markdown`, `html`, or `svg`.
  - Set `project_name` to the project (usually the repository directory name).
  - Set `requires_response=True` when you need an answer (a built-in OK/NG/comment form is shown).
  - Set `interactive=True` when your HTML has its own form (the built-in form is collapsed).
  - Returns `artifact_id`, `url`, `local_url`, `status`. **Always give the user the `url`.**
- `get_artifact(artifact_id, include_content=True)`: the Artifact and all responses (`decision`, `comment`, custom-form `payload`, `attachments`, `files`). Open each `local_path` with your file-reading tool to see screenshots and files. Pass `include_content=False` when you only need the responses.
- `list_artifacts(project=None, pending_only=False, limit=50, terminal_id=None, include_archived=False)`: newest first; `pending_only=True` shows those still awaiting an answer.

### Content rules

- Everything must be self-contained: **no external resources or network access** (no CDN scripts, web fonts, or remote images). Use inline CSS/JS and `data:` / `blob:` images only.
- **Markdown**: the default for notes, checklists, and progress reports.
- **HTML**: sandboxed; scripts run. Use for forms, tabs, filtering, and side-by-side comparisons. Make it readable on a phone.
- **SVG**: for static diagrams; scripts do not run.
- Never include secrets or credentials.

### HTML bridge: `window.overtone`

All calls are async.

```html
<input type="file" id="shot">
<textarea id="note"></textarea>
<button id="send">Submit</button>
<script>
  document.getElementById("send").onclick = async () => {
    const files = [...document.getElementById("shot").files];
    await window.overtone.submit(
      { note: document.getElementById("note").value },
      { decision: "comment", comment: "see payload", files }
    );
  };
</script>
```

- `window.overtone.submit(anyJson, {decision?: 'ok'|'ng'|'comment', comment?, files?: File[]})`: records a response. Without `decision` it is `submitted`.
- `window.overtone.uploadFile(file)`: uploads one file (10MB max) and returns `{file_id, filename, local_path, ...}`.
- `window.overtone.getResponses()`: earlier responses, e.g. to restore the form state.

### Feedback notifications

When the user responds to an Artifact linked to your Overtone terminal, a line like this is typed into the terminal automatically:

```
Artifact response received for <artifact_id> ("<title>") · decision=ok · ... Call get_artifact("<artifact_id>") to review and proceed.
```

So after publishing, **do not poll or sleep**: tell the user the URL and finish your turn (or continue unrelated work). When the message arrives, call `get_artifact` and act on the response. If you are not running inside an Overtone terminal, no notification arrives; check with `get_artifact` when the user says they have answered.
