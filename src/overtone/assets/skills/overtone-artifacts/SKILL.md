---
name: overtone
description: >-
  Publish Overtone Artifacts (Markdown, interactive HTML, or SVG pages shown in the
  Overtone GUI) and collect the user's feedback with publish_artifact, get_artifact,
  and list_artifacts. Use when the user should look at a diagram, design comparison,
  report, or verification checklist, or approve, choose, or send back screenshots
  and files, and when an "Artifact response received" message appears.
---

# Overtone Artifacts

The `overtone` MCP server publishes pages the user opens in the Overtone GUI and returns their answers. Use an Artifact when a page is clearly better than a chat reply: diagrams, comparisons, checklists, visual verification, or collecting screenshots.

## Tools

- `publish_artifact(title, content, format="markdown", project_name="", requires_response=False, interactive=False)`
  - `format`: `markdown`, `html`, or `svg`.
  - Set `project_name` to the project (usually the repository directory name).
  - Set `requires_response=True` when you need an answer (a built-in OK/NG/comment form is shown).
  - Set `interactive=True` when your HTML has its own form (the built-in form is collapsed).
  - Returns `artifact_id`, `url`, `local_url`, `status`. **Always give the user the `url`.**
- `get_artifact(artifact_id, include_content=True)`: the Artifact and all responses (`decision`, `comment`, custom-form `payload`, `attachments`, `files`). Open each `local_path` with your file-reading tool to see screenshots and files. Pass `include_content=False` when you only need the responses.
- `list_artifacts(project=None, pending_only=False, limit=50, terminal_id=None, include_archived=False)`: newest first; `pending_only=True` shows those still awaiting an answer.

## Content rules

- Everything must be self-contained: **no external resources or network access** (no CDN scripts, web fonts, or remote images). Use inline CSS/JS and `data:` / `blob:` images only.
- **Markdown**: the default for notes, checklists, and progress reports.
- **HTML**: sandboxed; scripts run. Use for forms, tabs, filtering, and side-by-side comparisons. Make it readable on a phone.
- **SVG**: for static diagrams; scripts do not run.
- Never include secrets or credentials.

## HTML bridge: `window.overtone`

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

## Feedback notifications

When the user responds to an Artifact linked to your Overtone terminal, a line like this is typed into the terminal automatically:

```
Artifact response received for <artifact_id> ("<title>") · decision=ok · ... Call get_artifact("<artifact_id>") to review and proceed.
```

So after publishing, **do not poll or sleep**: tell the user the URL and finish your turn (or continue unrelated work). When the message arrives, call `get_artifact` and act on the response. If you are not running inside an Overtone terminal, no notification arrives; check with `get_artifact` when the user says they have answered.
