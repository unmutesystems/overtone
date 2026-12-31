"""Manifest-driven lifecycle management (install, enable, disable, status, uninstall) for Overtone."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from overtone import APP_NAME, __version__
from overtone.config import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_CONFIG_PATH,
    DEFAULT_INSTALL_DIR,
    PACKAGE_DIR,
    VALID_MCP_PROFILES,
    explicit_mcp_profiles,
)

ASSETS_DIR = PACKAGE_DIR / "assets"
RULE_TEMPLATE_PATH = ASSETS_DIR / "rules" / "overtone.md"
SKILL_TEMPLATE_DIR = ASSETS_DIR / "skills" / "overtone"
# Claude Code and Codex CLI get one of these (installed as skills/overtone), matching their MCP profile.
ARTIFACTS_SKILL_TEMPLATE_DIR = ASSETS_DIR / "skills" / "overtone-artifacts"
FULL_SKILL_TEMPLATE_DIR = ASSETS_DIR / "skills" / "overtone-full"
DEFAULT_MCP_PROFILE = "artifacts"
# Codex does not forward the parent environment to MCP servers; artifacts need OVERTONE_TERMINAL_ID
# to link to a terminal, and OVERTONE_SUBAGENT keeps the server-side recursion guard active.
CODEX_FORWARDED_ENV_VARS = ["OVERTONE_TERMINAL_ID", "OVERTONE_SUBAGENT"]
AGENT_LABELS = {"claude_code": "Claude Code", "codex_cli": "Codex CLI"}
MANIFEST_SCHEMA_VERSION = 1


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@dataclass(frozen=True)
class OvertonePaths:
    install_dir: Path = DEFAULT_INSTALL_DIR
    config_dir: Path = DEFAULT_CONFIG_DIR
    bin_dir: Path = Path.home() / ".local" / "bin"
    gemini_config_dir: Path = Path.home() / ".gemini" / "config"
    claude_config_file: Path = Path.home() / ".claude.json"
    claude_dir: Path = Path.home() / ".claude"
    codex_dir: Path = Path.home() / ".codex"

    @property
    def state_dir(self) -> Path:
        return self.install_dir / "state"

    @property
    def manifest_path(self) -> Path:
        return self.install_dir / "manifest.json"

    @property
    def backups_dir(self) -> Path:
        return self.install_dir / "backups"

    @property
    def disabled_dir(self) -> Path:
        return self.install_dir / "disabled"

    @property
    def app_dir(self) -> Path:
        return self.install_dir / "app"

    @property
    def venv_dir(self) -> Path:
        return self.install_dir / "venv"

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.yaml"

    @property
    def mcp_config_file(self) -> Path:
        return self.gemini_config_dir / "mcp_config.json"

    @property
    def rule_file(self) -> Path:
        return self.gemini_config_dir / "rules" / "overtone.md"

    @property
    def skill_dir(self) -> Path:
        return self.gemini_config_dir / "skills" / "overtone"

    @property
    def claude_skill_dir(self) -> Path:
        return self.claude_dir / "skills" / "overtone"

    @property
    def codex_config_file(self) -> Path:
        return self.codex_dir / "config.toml"

    @property
    def codex_skill_dir(self) -> Path:
        return self.codex_dir / "skills" / "overtone"

    @property
    def cli_link(self) -> Path:
        return self.bin_dir / "overtone"


def _backup_file(src: Path, backup_dir: Path) -> str | None:
    if not src.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / src.name
    shutil.copy2(src, dest)
    return str(dest)


def _read_mcp_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return parsed


def _write_mcp_config(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _resolve_mcp_command(paths: OvertonePaths, explicit: str | None = None) -> str:
    if explicit:
        return str(Path(explicit).expanduser().resolve())
    venv_bin = paths.venv_dir / "bin" / "overtone"
    if venv_bin.exists():
        return str(venv_bin.resolve())
    sibling = Path(sys.executable).resolve().parent / "overtone"
    if sibling.exists():
        return str(sibling)
    if paths.cli_link.exists():
        return str(paths.cli_link)
    return "overtone"


def _build_mcp_server_entry(paths: OvertonePaths, command: str, *, disabled: bool = False) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "command": command,
        "args": ["serve"],
        "env": {
            "OVERTONE_CONFIG": str(paths.config_file),
        },
    }
    if disabled:
        entry["disabled"] = True
    return entry


def load_manifest(paths: OvertonePaths) -> dict[str, Any] | None:
    if not paths.manifest_path.exists():
        return None
    return json.loads(paths.manifest_path.read_text(encoding="utf-8"))


def save_manifest(paths: OvertonePaths, manifest: dict[str, Any]) -> None:
    paths.install_dir.mkdir(parents=True, exist_ok=True)
    paths.manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _copy_skill_template(dest_dir: Path, template_dir: Path = SKILL_TEMPLATE_DIR) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for item in template_dir.rglob("*"):
        rel = item.relative_to(template_dir)
        target = dest_dir / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


def _install_cli_symlink(paths: OvertonePaths, target_bin: Path) -> bool:
    if not target_bin.exists():
        return False
    paths.bin_dir.mkdir(parents=True, exist_ok=True)
    link = paths.cli_link
    if link.exists() or link.is_symlink():
        if link.resolve() == target_bin.resolve():
            return True
        if link.is_symlink():
            link.unlink()
        else:
            return False
    link.symlink_to(target_bin)
    return True


def _atomic_write_text(path: Path, text: str) -> None:
    """Replace path atomically, keeping its permissions and writing through symlinks."""
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if target.exists():
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)


# --- Claude Code (~/.claude.json) ---


def _claude_servers(data: dict[str, Any], path: Path) -> dict[str, Any]:
    servers = data.get("mcpServers")
    if servers is None:
        return {}
    if not isinstance(servers, dict):
        raise ValueError(f"Expected 'mcpServers' object in {path}")
    return servers


def _write_claude_config(path: Path, data: dict[str, Any]) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:  # lone surrogates in stored history must stay escaped
        text = json.dumps(data, indent=2) + "\n"
    _atomic_write_text(path, text)


def _set_claude_entry(path: Path, entry: dict[str, Any] | None) -> bool:
    """Set (or with None, remove) mcpServers.overtone, leaving every other key as it was."""
    if entry is None and not path.exists():
        return False
    data = _read_mcp_config(path)
    servers = _claude_servers(data, path)
    if entry is None:
        if APP_NAME not in servers:
            return False
        del servers[APP_NAME]
    else:
        servers[APP_NAME] = entry
    data["mcpServers"] = servers
    _write_claude_config(path, data)
    return True


def _mcp_args(profile: str) -> list[str]:
    return ["serve", "--profile", profile]


def _skill_template_for(profile: str) -> Path:
    return FULL_SKILL_TEMPLATE_DIR if profile == "full" else ARTIFACTS_SKILL_TEMPLATE_DIR


def _profile_from_entry(entry: dict[str, Any] | None) -> str | None:
    """The profile a registered MCP entry actually runs with; `serve` without --profile means full."""
    args = entry.get("args") if entry else None
    if not isinstance(args, list) or "serve" not in args:
        return None
    profile: Any = "full"
    for index, arg in enumerate(args):
        if arg == "--profile":
            profile = args[index + 1] if index + 1 < len(args) else None
        elif isinstance(arg, str) and arg.startswith("--profile="):
            profile = arg.removeprefix("--profile=")
    return profile if profile in VALID_MCP_PROFILES else None


def _validate_profile_args(requested: dict[str, str | None]) -> None:
    for agent, profile in requested.items():
        if profile is not None and profile not in VALID_MCP_PROFILES:
            raise ValueError(f"MCP profile for {AGENT_LABELS[agent]} must be 'full' or 'artifacts', got {profile!r}")


def _resolve_profiles(
    paths: OvertonePaths, manifest: dict[str, Any], requested: dict[str, str | None]
) -> dict[str, str]:
    """Per agent: explicit argument, then config.yaml, then the profile last installed, then the default."""
    configured = explicit_mcp_profiles(paths.config_file)
    records = manifest.get("agents", {})
    profiles: dict[str, str] = {}
    for agent in AGENT_LABELS:
        recorded = records.get(agent, {}).get("mcp_profile")
        profiles[agent] = (
            requested.get(agent)
            or configured.get(agent)
            or (recorded if recorded in VALID_MCP_PROFILES else DEFAULT_MCP_PROFILE)
        )
    return profiles


def _ignored_profile_warnings(requested: dict[str, str | None], applied: list[str]) -> list[str]:
    return [
        f"{AGENT_LABELS[agent]} profile '{profile}' was not applied: {AGENT_LABELS[agent]} was not integrated."
        for agent, profile in requested.items()
        if profile is not None and agent not in applied
    ]


def _build_claude_entry(paths: OvertonePaths, command: str, profile: str) -> dict[str, Any]:
    return {
        "type": "stdio",
        "command": command,
        "args": _mcp_args(profile),
        "env": {"OVERTONE_CONFIG": str(paths.config_file)},
    }


# --- Codex CLI (~/.codex/config.toml) ---
# The stdlib cannot write TOML, so only the lines of the overtone tables are edited in place.

_CODEX_TABLE = ("mcp_servers", APP_NAME)
_TOML_TOKEN_RE = re.compile(
    r'"""(?:\\.|[^\\])*?"""(?!")'
    r"|\'\'\'.*?\'\'\'(?!\')"
    r'|"(?:\\.|[^"\\\n])*"'
    r"|'[^'\n]*'"
    r"|#[^\n]*"
    r"|[\[\]{}\n]",
    re.DOTALL,
)


def _toml_statement_starts(lines: list[str]) -> list[int]:
    """Indexes of lines that are not a continuation of a multi-line string, array, or inline table."""
    text = "".join(lines)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    top_level = {0}
    depth = 0
    for match in _TOML_TOKEN_RE.finditer(text):
        token = match.group()
        if token in ("[", "{"):
            depth += 1
        elif token in ("]", "}"):
            depth -= 1
        elif token == "\n" and depth == 0:
            top_level.add(match.end())
    return [i for i in range(len(lines)) if offsets[i] in top_level]


def _toml_header_path(line: str) -> tuple[str, ...]:
    node: Any = tomllib.loads(line)
    keys: list[str] = []
    while isinstance(node, dict) and node:
        key, node = next(iter(node.items()))
        keys.append(key)
        if isinstance(node, list):
            node = node[0]
    return tuple(keys)


def _toml_tables(lines: list[str]) -> list[tuple[tuple[str, ...], int, int]]:
    """(key path, header index, end index); trailing blanks/comments are left to the next table."""
    headers = [i for i in _toml_statement_starts(lines) if lines[i].lstrip().startswith("[")]
    tables = []
    for start, limit in zip(headers, [*headers[1:], len(lines)]):
        end = limit
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1
        tables.append((_toml_header_path(lines[start]), start, end))
    return tables


def _split_toml_lines(text: str) -> list[str]:
    return [line for line in re.split(r"(?<=\n)", text) if line]


def _toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        # A JSON string is a valid TOML basic string, except that TOML also forbids a raw DEL.
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, list):
        return "[" + ", ".join(_toml_literal(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_toml_literal(k)} = {_toml_literal(v)}" for k, v in value.items()) + " }"
    raise ValueError(f"Unsupported value in [mcp_servers.{APP_NAME}]: {value!r}")


def _toml_set_key(text: str, table: tuple[str, ...], key: str, value: Any) -> str:
    """Set `key` in an existing `[table]`, or remove it when value is None."""
    lines = _split_toml_lines(text)
    eol = "\r\n" if "\r\n" in text else "\n"
    found = next(((start, end) for path, start, end in _toml_tables(lines) if path == table), None)
    if found is None:
        raise ValueError(f"[{'.'.join(table)}] is not written as a table; edit it manually")
    start, end = found
    if not lines[end - 1].endswith("\n"):
        lines[end - 1] += eol
    starts = [i for i in _toml_statement_starts(lines) if start < i < end]
    key_re = re.compile(rf"""\s*(["']?){re.escape(key)}\1\s*=""")
    new_line = [] if value is None else [f"{key} = {_toml_literal(value)}{eol}"]
    for i, following in zip(starts, [*starts[1:], end]):
        if key_re.match(lines[i]):
            # Comments and blank lines after the value are not part of it.
            while following > i + 1 and (not lines[following - 1].strip() or lines[following - 1].lstrip().startswith("#")):
                following -= 1
            lines[i:following] = new_line
            break
    else:
        lines[start + 1 : start + 1] = new_line
    return "".join(lines)


def _toml_append_table(text: str, after: tuple[str, ...] | None, header: str, body: dict[str, Any]) -> str:
    lines = _split_toml_lines(text)
    eol = "\r\n" if "\r\n" in text else "\n"
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += eol
    block = [f"[{header}]{eol}", *(f"{k} = {_toml_literal(v)}{eol}" for k, v in body.items())]
    index = next((end for path, _, end in _toml_tables(lines) if path == after), len(lines))
    if index and lines[index - 1].strip():
        block.insert(0, eol)
    lines[index:index] = block
    return "".join(lines)


def _toml_remove_overtone(text: str) -> str:
    lines = _split_toml_lines(text)
    for path, start, end in reversed(_toml_tables(lines)):
        if path[:2] != _CODEX_TABLE:
            continue
        # Drop the separator blank line too, so install followed by uninstall restores the file.
        if start and not lines[start - 1].strip() and (end == len(lines) or not lines[end].strip()):
            start -= 1
        del lines[start:end]
    return "".join(lines)


def _read_codex_config(path: Path) -> tuple[str, dict[str, Any]]:
    text = path.read_bytes().decode("utf-8") if path.exists() else ""
    return text, tomllib.loads(text)


def _codex_entry(data: dict[str, Any]) -> dict[str, Any] | None:
    servers = data.get("mcp_servers")
    entry = servers.get(APP_NAME) if isinstance(servers, dict) else None
    return entry if isinstance(entry, dict) else None


def _without_overtone(data: dict[str, Any]) -> dict[str, Any]:
    rest = dict(data)
    servers = rest.pop("mcp_servers", {})
    if isinstance(servers, dict):
        servers = {k: v for k, v in servers.items() if k != APP_NAME}
    if servers:
        rest["mcp_servers"] = servers
    return rest


def _write_codex_config(path: Path, old: dict[str, Any], text: str) -> None:
    """Write only if the result is valid TOML and nothing outside the overtone entry changed."""
    new = tomllib.loads(text)
    # repr() so that NaN values compare equal to themselves.
    if repr(_without_overtone(new)) != repr(_without_overtone(old)):
        raise ValueError(f"Refusing to write {path}: the edit would change unrelated settings")
    _atomic_write_text(path, text)


def _codex_env_vars(entry: dict[str, Any]) -> list[Any]:
    forwarded = list(entry.get("env_vars", []))
    return forwarded + [name for name in CODEX_FORWARDED_ENV_VARS if name not in forwarded]


def _register_codex_entry(paths: OvertonePaths, path: Path, command: str, profile: str) -> None:
    """Add or refresh [mcp_servers.overtone] as enabled, keeping any other keys the user added to it."""
    text, data = _read_codex_config(path)
    entry = _codex_entry(data) or {}
    values = {"command": command, "args": _mcp_args(profile), "env_vars": _codex_env_vars(entry)}
    env = {"OVERTONE_CONFIG": str(paths.config_file)}
    env_table = (*_CODEX_TABLE, "env")
    table_paths = [p for p, _, _ in _toml_tables(_split_toml_lines(text))]

    new_text = text
    if _CODEX_TABLE not in table_paths:
        new_text = _toml_append_table(new_text, None, f"mcp_servers.{APP_NAME}", values)
    else:
        for key, value in reversed(values.items()):
            new_text = _toml_set_key(new_text, _CODEX_TABLE, key, value)
        new_text = _toml_set_key(new_text, _CODEX_TABLE, "enabled", None)

    if env_table in table_paths:
        new_text = _toml_set_key(new_text, env_table, "OVERTONE_CONFIG", env["OVERTONE_CONFIG"])
    elif "env" in entry:
        new_text = _toml_set_key(new_text, _CODEX_TABLE, "env", {**entry["env"], **env})
    else:
        new_text = _toml_append_table(new_text, _CODEX_TABLE, f"mcp_servers.{APP_NAME}.env", env)
    _write_codex_config(path, data, new_text)


def _set_codex_enabled(path: Path, enabled: bool, profile: str | None = None) -> bool:
    """Toggle an existing entry; with a profile, also bring its args and forwarded env_vars up to date."""
    text, data = _read_codex_config(path)
    entry = _codex_entry(data)
    if entry is None:
        return False
    new_text = _toml_set_key(text, _CODEX_TABLE, "enabled", None if enabled else False)
    if profile is not None:
        for key, value in (("args", _mcp_args(profile)), ("env_vars", _codex_env_vars(entry))):
            if entry.get(key) != value:
                new_text = _toml_set_key(new_text, _CODEX_TABLE, key, value)
    _write_codex_config(path, data, new_text)
    return True


def _remove_codex_entry(path: Path) -> bool:
    if not path.exists():
        return False
    text, data = _read_codex_config(path)
    if _codex_entry(data) is None:
        return False
    new_text = _toml_remove_overtone(text)
    if _codex_entry(tomllib.loads(new_text)) is not None:
        raise ValueError(f"[mcp_servers.{APP_NAME}] is not written as a table; remove it manually")
    _write_codex_config(path, data, new_text)
    return True


# --- Shared Claude Code / Codex CLI handling ---


def _detect_agents(paths: OvertonePaths) -> dict[str, bool]:
    return {
        "claude_code": paths.claude_config_file.exists() or paths.claude_dir.is_dir() or bool(shutil.which("claude")),
        "codex_cli": paths.codex_dir.is_dir() or bool(shutil.which("codex")),
    }


def _agent_targets(paths: OvertonePaths) -> dict[str, dict[str, str]]:
    return {
        "claude_code": {"config_file": str(paths.claude_config_file), "skill_dir": str(paths.claude_skill_dir)},
        "codex_cli": {"config_file": str(paths.codex_config_file), "skill_dir": str(paths.codex_skill_dir)},
    }


def _install_agent(
    paths: OvertonePaths, agent: str, command: str, profile: str, backup_dir: Path, backups: list[str]
) -> None:
    target = _agent_targets(paths)[agent]
    config_file, skill_dir = Path(target["config_file"]), Path(target["skill_dir"])
    for source, dest in ((config_file, backup_dir), (skill_dir / "SKILL.md", backup_dir / f"{agent}-skill")):
        b = _backup_file(source, dest)
        if b:
            backups.append(b)
    if agent == "claude_code":
        _set_claude_entry(config_file, _build_claude_entry(paths, command, profile))
    else:
        _register_codex_entry(paths, config_file, command, profile)
    _copy_skill_template(skill_dir, _skill_template_for(profile))


def _parked_skill_dir(paths: OvertonePaths, agent: str) -> Path:
    return paths.disabled_dir / f"skill-{agent}"


def _parked_claude_entry(paths: OvertonePaths) -> Path:
    return paths.disabled_dir / "claude-mcp.json"


def _disable_agent(paths: OvertonePaths, agent: str, target: dict[str, str], backup_dir: Path) -> None:
    config_file, skill_dir = Path(target["config_file"]), Path(target["skill_dir"])
    _backup_file(config_file, backup_dir)
    if agent == "claude_code":
        if config_file.exists():
            entry = _claude_servers(_read_mcp_config(config_file), config_file).get(APP_NAME)
            if entry is not None:
                # Park the entry so enable restores the user's own additions to it.
                _atomic_write_text(_parked_claude_entry(paths), json.dumps(entry, indent=2) + "\n")
                _set_claude_entry(config_file, None)
    elif config_file.exists():
        _set_codex_enabled(config_file, False)
    if skill_dir.exists():
        parked = _parked_skill_dir(paths, agent)
        if parked.exists():
            shutil.rmtree(parked)
        shutil.move(str(skill_dir), str(parked))


def _enable_agent(
    paths: OvertonePaths,
    agent: str,
    target: dict[str, str],
    command: str,
    explicit_command: str | None,
    profile: str,
    backup_dir: Path,
) -> None:
    config_file, skill_dir = Path(target["config_file"]), Path(target["skill_dir"])
    _backup_file(config_file, backup_dir)
    if agent == "claude_code":
        parked_entry = _parked_claude_entry(paths)
        entry = _claude_servers(_read_mcp_config(config_file), config_file).get(APP_NAME)
        if entry is None:
            if parked_entry.exists():
                entry = json.loads(parked_entry.read_text(encoding="utf-8"))
                if explicit_command:
                    entry["command"] = explicit_command
                entry["args"] = _mcp_args(profile)
            else:
                entry = _build_claude_entry(paths, command, profile)
            _set_claude_entry(config_file, entry)
        elif entry.get("args") != _mcp_args(profile):
            _set_claude_entry(config_file, {**entry, "args": _mcp_args(profile)})
        parked_entry.unlink(missing_ok=True)
    elif not _set_codex_enabled(config_file, True, profile):
        _register_codex_entry(paths, config_file, command, profile)

    parked = _parked_skill_dir(paths, agent)
    if parked.exists():
        if skill_dir.exists():
            shutil.rmtree(skill_dir)
        skill_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(parked), str(skill_dir))
    # Replace SKILL.md so that it matches the profile; an edited one is kept in the backups.
    _backup_file(skill_dir / "SKILL.md", backup_dir / f"{agent}-skill")
    _copy_skill_template(skill_dir, _skill_template_for(profile))


def _agent_status(paths: OvertonePaths, agent: str, record: dict[str, str] | None, detected: bool) -> dict[str, Any]:
    target = record or _agent_targets(paths)[agent]
    config_file, skill_file = Path(target["config_file"]), Path(target["skill_dir"]) / "SKILL.md"
    entry: dict[str, Any] | None = None
    error: str | None = None
    try:
        if config_file.exists():
            if agent == "claude_code":
                entry = _claude_servers(_read_mcp_config(config_file), config_file).get(APP_NAME)
            else:
                entry = _codex_entry(_read_codex_config(config_file)[1])
    except (OSError, ValueError) as exc:
        error = str(exc)
    if not isinstance(entry, dict):
        entry = None
    if agent == "claude_code":
        disabled = entry is None and record is not None and _parked_claude_entry(paths).exists()
    else:
        disabled = entry is not None and entry.get("enabled") is False
    return {
        "detected": detected,
        "managed": record is not None,
        "mcp_config": str(config_file),
        "mcp_registered": entry is not None,
        "mcp_disabled": disabled,
        "mcp_command": entry.get("command") if entry else None,
        "mcp_profile": _profile_from_entry(entry),
        "skill_path": str(skill_file),
        "skill_active": skill_file.exists(),
        "error": error,
    }


def install_overtone(
    paths: OvertonePaths,
    *,
    mcp_command: str | None = None,
    reset_config: bool = False,
    link_cli: bool = True,
    include_claude: bool | None = None,
    include_codex: bool | None = None,
    claude_profile: str | None = None,
    codex_profile: str | None = None,
) -> dict[str, Any]:
    """Install Overtone config, Always-on Rule, Skill, MCP entry, and record manifest.

    Claude Code and Codex CLI are integrated when detected (include_* = None), forced on
    off otherwise. Their global instruction files (CLAUDE.md / AGENTS.md) are never touched.
    *_profile picks their MCP profile ('full' or 'artifacts'); see _resolve_profiles for the default.
    """
    requested_profiles = {"claude_code": claude_profile, "codex_cli": codex_profile}
    _validate_profile_args(requested_profiles)
    existing_manifest = load_manifest(paths) or {}
    now = _utc_now_iso()
    backup_dir = paths.backups_dir / f"install-{_utc_stamp()}"
    backups: list[str] = list(existing_manifest.get("backups", []))

    paths.install_dir.mkdir(parents=True, exist_ok=True)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    paths.config_dir.mkdir(parents=True, exist_ok=True)

    config_created = False
    if not paths.config_file.exists() or reset_config:
        if paths.config_file.exists():
            b = _backup_file(paths.config_file, backup_dir)
            if b:
                backups.append(b)
        default_text = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
        default_text = default_text.replace(
            "state_dir: ~/.local/share/overtone/state",
            f"state_dir: {paths.state_dir}",
        )
        # Left commented out: a value in the user's file would override --claude-profile / --codex-profile.
        default_text = re.sub(r"(?m)^( +)(mcp_profile: artifacts)$", r"\1# \2", default_text)
        paths.config_file.write_text(default_text, encoding="utf-8")
        config_created = True

    profiles = _resolve_profiles(paths, existing_manifest, requested_profiles)  # fails before anything is registered
    resolved_cmd = _resolve_mcp_command(paths, explicit=mcp_command)
    cli_linked = False
    if link_cli and os.path.isabs(resolved_cmd):
        cli_linked = _install_cli_symlink(paths, Path(resolved_cmd))

    b = _backup_file(paths.mcp_config_file, backup_dir)
    if b:
        backups.append(b)
    mcp_data = _read_mcp_config(paths.mcp_config_file)
    servers = mcp_data.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise ValueError(f"Expected 'mcpServers' object in {paths.mcp_config_file}")
    servers[APP_NAME] = _build_mcp_server_entry(paths, resolved_cmd, disabled=False)
    mcp_data["mcpServers"] = servers
    _write_mcp_config(paths.mcp_config_file, mcp_data)

    # Standalone Always-on Rule (~/.gemini/config/rules/overtone.md) — never touches AGENTS.md
    paths.rule_file.parent.mkdir(parents=True, exist_ok=True)
    if paths.rule_file.exists():
        b = _backup_file(paths.rule_file, backup_dir)
        if b:
            backups.append(b)
    shutil.copy2(RULE_TEMPLATE_PATH, paths.rule_file)

    _copy_skill_template(paths.skill_dir)

    if paths.disabled_dir.exists():
        shutil.rmtree(paths.disabled_dir, ignore_errors=True)

    detected = _detect_agents(paths)
    requested = {"claude_code": include_claude, "codex_cli": include_codex}
    agents: dict[str, dict[str, str]] = dict(existing_manifest.get("agents", {}))
    integrated: list[str] = []
    warnings: list[str] = []
    for agent, include in requested.items():
        if not (detected[agent] if include is None else include):
            continue
        try:
            _install_agent(paths, agent, resolved_cmd, profiles[agent], backup_dir, backups)
        except (OSError, ValueError) as exc:
            warnings.append(f"{AGENT_LABELS[agent]} integration skipped: {exc}")
            continue
        agents[agent] = {**_agent_targets(paths)[agent], "mcp_profile": profiles[agent]}
        integrated.append(agent)
    warnings.extend(_ignored_profile_warnings(requested_profiles, integrated))

    managed_files = [str(paths.rule_file)]
    if cli_linked:
        managed_files.append(str(paths.cli_link))

    manifest: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "name": APP_NAME,
        "version": __version__,
        "installed_at": existing_manifest.get("installed_at", now),
        "updated_at": now,
        "enabled": True,
        "install_dir": str(paths.install_dir),
        "config_dir": str(paths.config_dir),
        "state_dir": str(paths.state_dir),
        "gemini_config_dir": str(paths.gemini_config_dir),
        "mcp_command": resolved_cmd,
        "cli_link": str(paths.cli_link) if cli_linked else None,
        "managed_files": managed_files,
        "managed_dirs": [str(paths.skill_dir)],
        "managed_mcp_entries": [
            {
                "file": str(paths.mcp_config_file),
                "server_name": APP_NAME,
            }
        ],
        "agents": agents,
        "user_config_files": [str(paths.config_file)],
        "disabled_dir": str(paths.disabled_dir),
        "backups": backups[-20:],
    }
    save_manifest(paths, manifest)

    return {
        "status": "installed",
        "enabled": True,
        "version": __version__,
        "config_created": config_created,
        "cli_linked": cli_linked,
        "manifest": str(paths.manifest_path),
        "mcp_config": str(paths.mcp_config_file),
        "rule": str(paths.rule_file),
        "skill": str(paths.skill_dir / "SKILL.md"),
        "config_file": str(paths.config_file),
        **{
            agent: (
                {
                    "mcp_config": agents[agent]["config_file"],
                    "skill": str(Path(agents[agent]["skill_dir"]) / "SKILL.md"),
                    "mcp_profile": profiles[agent],
                }
                if agent in integrated
                else None
            )
            for agent in AGENT_LABELS
        },
        "warnings": warnings,
    }


def disable_overtone(paths: OvertonePaths) -> dict[str, Any]:
    manifest = load_manifest(paths)
    if manifest is None:
        raise RuntimeError(f"Overtone is not installed (manifest not found at {paths.manifest_path}).")

    backup_dir = paths.backups_dir / f"disable-{_utc_stamp()}"
    paths.disabled_dir.mkdir(parents=True, exist_ok=True)

    mcp_disabled = False
    if paths.mcp_config_file.exists():
        _backup_file(paths.mcp_config_file, backup_dir)
        mcp_data = _read_mcp_config(paths.mcp_config_file)
        servers = mcp_data.get("mcpServers")
        if isinstance(servers, dict) and APP_NAME in servers and isinstance(servers[APP_NAME], dict):
            servers[APP_NAME]["disabled"] = True
            _write_mcp_config(paths.mcp_config_file, mcp_data)
            mcp_disabled = True

    rule_parked = False
    if paths.rule_file.exists():
        shutil.move(str(paths.rule_file), str(paths.disabled_dir / "overtone.md"))
        rule_parked = True

    skill_parked = False
    if paths.skill_dir.exists():
        dest_skill = paths.disabled_dir / "skill-overtone"
        if dest_skill.exists():
            shutil.rmtree(dest_skill)
        shutil.move(str(paths.skill_dir), str(dest_skill))
        skill_parked = True

    disabled_agents: list[str] = []
    warnings: list[str] = []
    for agent, target in manifest.get("agents", {}).items():
        try:
            _disable_agent(paths, agent, target, backup_dir)
            disabled_agents.append(agent)
        except (OSError, ValueError) as exc:
            warnings.append(f"Failed disabling {AGENT_LABELS[agent]}: {exc}")

    manifest["enabled"] = False
    manifest["updated_at"] = _utc_now_iso()
    save_manifest(paths, manifest)

    return {
        "status": "disabled",
        "enabled": False,
        "mcp_disabled": mcp_disabled,
        "rule_parked": rule_parked,
        "skill_parked": skill_parked,
        "agents": disabled_agents,
        "warnings": warnings,
    }


def enable_overtone(
    paths: OvertonePaths,
    *,
    mcp_command: str | None = None,
    claude_profile: str | None = None,
    codex_profile: str | None = None,
) -> dict[str, Any]:
    """Re-activate a disabled installation, and bring Claude Code / Codex CLI to their configured MCP profile."""
    requested_profiles = {"claude_code": claude_profile, "codex_cli": codex_profile}
    _validate_profile_args(requested_profiles)
    manifest = load_manifest(paths)
    if manifest is None:
        raise RuntimeError(f"Overtone is not installed (manifest not found at {paths.manifest_path}). Run 'overtone install' first.")

    profiles = _resolve_profiles(paths, manifest, requested_profiles)  # fails before anything is changed
    backup_dir = paths.backups_dir / f"enable-{_utc_stamp()}"
    resolved_cmd = mcp_command or manifest.get("mcp_command") or _resolve_mcp_command(paths)

    if paths.mcp_config_file.exists():
        _backup_file(paths.mcp_config_file, backup_dir)
    mcp_data = _read_mcp_config(paths.mcp_config_file)
    servers = mcp_data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    if APP_NAME in servers and isinstance(servers[APP_NAME], dict):
        servers[APP_NAME].pop("disabled", None)
    else:
        servers[APP_NAME] = _build_mcp_server_entry(paths, resolved_cmd, disabled=False)
    mcp_data["mcpServers"] = servers
    _write_mcp_config(paths.mcp_config_file, mcp_data)

    paths.rule_file.parent.mkdir(parents=True, exist_ok=True)
    parked_rule = paths.disabled_dir / "overtone.md"
    if parked_rule.exists():
        shutil.move(str(parked_rule), str(paths.rule_file))
    elif not paths.rule_file.exists():
        shutil.copy2(RULE_TEMPLATE_PATH, paths.rule_file)

    parked_skill = paths.disabled_dir / "skill-overtone"
    if parked_skill.exists():
        if paths.skill_dir.exists():
            shutil.rmtree(paths.skill_dir)
        paths.skill_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(parked_skill), str(paths.skill_dir))
    elif not paths.skill_dir.exists():
        _copy_skill_template(paths.skill_dir)

    enabled_agents: list[str] = []
    warnings: list[str] = []
    for agent, target in manifest.get("agents", {}).items():
        try:
            _enable_agent(paths, agent, target, resolved_cmd, mcp_command, profiles[agent], backup_dir)
            target["mcp_profile"] = profiles[agent]
            enabled_agents.append(agent)
        except (OSError, ValueError) as exc:
            warnings.append(f"Failed enabling {AGENT_LABELS[agent]}: {exc}")
    warnings.extend(_ignored_profile_warnings(requested_profiles, enabled_agents))

    manifest["enabled"] = True
    manifest["updated_at"] = _utc_now_iso()
    save_manifest(paths, manifest)

    return {
        "status": "enabled",
        "enabled": True,
        "mcp_config": str(paths.mcp_config_file),
        "rule": str(paths.rule_file),
        "skill": str(paths.skill_dir / "SKILL.md"),
        "agents": enabled_agents,
        "warnings": warnings,
    }


def _git_branch_exists(repo_path: str, branch_name: str) -> bool:
    if not repo_path or not branch_name or not Path(repo_path).exists():
        return False
    res = subprocess.run(
        ["git", "-C", repo_path, "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
        capture_output=True,
    )
    return res.returncode == 0


def inspect_user_data(paths: OvertonePaths) -> dict[str, Any]:
    db_path = paths.state_dir / "dispatcher.db"
    task_count = 0
    active_task_count = 0
    recorded_entries: list[dict[str, str]] = []

    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            task_count = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
            active_task_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE status IN ('queued','preparing','running','rate_limited')"
                ).fetchone()[0]
            )
            rows = conn.execute(
                """
                SELECT DISTINCT repo_path, worktree_path, branch_name
                FROM tasks
                WHERE worktree_path IS NOT NULL OR branch_name IS NOT NULL
                """
            ).fetchall()
            for r in rows:
                recorded_entries.append(
                    {
                        "repo_path": str(r["repo_path"] or ""),
                        "worktree_path": str(r["worktree_path"] or ""),
                        "branch_name": str(r["branch_name"] or ""),
                    }
                )
            conn.close()
        except sqlite3.Error:
            pass

    tasks_dir = paths.state_dir / "tasks"
    artifact_dirs = sorted(str(p) for p in tasks_dir.iterdir() if p.is_dir()) if tasks_dir.exists() else []

    existing_worktrees: list[dict[str, str]] = []
    existing_branches: list[dict[str, str]] = []
    seen_wt: set[str] = set()
    seen_br: set[tuple[str, str]] = set()

    for entry in recorded_entries:
        wt = entry["worktree_path"]
        br = entry["branch_name"]
        rp = entry["repo_path"]
        if wt and Path(wt).exists() and wt not in seen_wt:
            seen_wt.add(wt)
            existing_worktrees.append({"repo_path": rp, "worktree_path": wt, "branch_name": br})
        if br and rp and (rp, br) not in seen_br and _git_branch_exists(rp, br):
            seen_br.add((rp, br))
            existing_branches.append({"repo_path": rp, "branch_name": br})

    wt_root = paths.state_dir / "worktrees"
    if wt_root.exists():
        for repo_slug in wt_root.iterdir():
            if not repo_slug.is_dir():
                continue
            for wt_dir in repo_slug.iterdir():
                if wt_dir.is_dir() and str(wt_dir) not in seen_wt:
                    seen_wt.add(str(wt_dir))
                    existing_worktrees.append({"repo_path": "", "worktree_path": str(wt_dir), "branch_name": ""})

    return {
        "has_state_dir": paths.state_dir.exists(),
        "state_dir": str(paths.state_dir),
        "db_exists": db_path.exists(),
        "task_count": task_count,
        "active_task_count": active_task_count,
        "artifact_dir_count": len(artifact_dirs),
        "existing_worktrees": existing_worktrees,
        "existing_branches": existing_branches,
        "has_user_config": paths.config_dir.exists(),
        "config_dir": str(paths.config_dir),
    }


def get_status(paths: OvertonePaths) -> dict[str, Any]:
    manifest = load_manifest(paths)
    mcp_registered = False
    mcp_disabled = False
    mcp_command: str | None = None
    mcp_profile: str | None = None

    if paths.mcp_config_file.exists():
        try:
            mcp_data = _read_mcp_config(paths.mcp_config_file)
            servers = mcp_data.get("mcpServers")
            if isinstance(servers, dict) and isinstance(servers.get(APP_NAME), dict):
                entry = servers[APP_NAME]
                mcp_registered = True
                mcp_disabled = bool(entry.get("disabled", False))
                mcp_command = entry.get("command")
                mcp_profile = _profile_from_entry(entry)
        except Exception:
            pass

    rule_active = paths.rule_file.exists()
    skill_active = (paths.skill_dir / "SKILL.md").exists()
    installed = manifest is not None
    enabled = bool(manifest.get("enabled", False)) if manifest else (mcp_registered and not mcp_disabled and rule_active)

    records = manifest.get("agents", {}) if manifest else {}
    detected = _detect_agents(paths)

    return {
        "name": APP_NAME,
        "version": manifest.get("version", __version__) if manifest else __version__,
        "installed": installed,
        "enabled": enabled,
        "manifest_path": str(paths.manifest_path),
        "paths": {
            "install_dir": str(paths.install_dir),
            "config_file": str(paths.config_file),
            "state_dir": str(paths.state_dir),
            "cli_link": str(paths.cli_link),
            "cli_link_exists": paths.cli_link.exists() or paths.cli_link.is_symlink(),
        },
        "antigravity": {
            "mcp_config": str(paths.mcp_config_file),
            "mcp_registered": mcp_registered,
            "mcp_disabled": mcp_disabled,
            "mcp_command": mcp_command,
            "mcp_profile": mcp_profile,
            "rule_path": str(paths.rule_file),
            "rule_active": rule_active,
            "skill_path": str(paths.skill_dir / "SKILL.md"),
            "skill_active": skill_active,
        },
        **{agent: _agent_status(paths, agent, records.get(agent), detected[agent]) for agent in AGENT_LABELS},
        "data": inspect_user_data(paths),
    }


def uninstall_overtone(
    paths: OvertonePaths,
    *,
    purge_data: bool = False,
    purge_config: bool = False,
    delete_branches: bool = False,
    remove_runtime: bool = True,
) -> dict[str, Any]:
    """Safely remove ONLY Overtone-managed items using manifest; data/branches require explicit opt-in."""
    from overtone.daemon import stop_daemon

    stop_daemon(install_dir=paths.install_dir)

    manifest = load_manifest(paths)
    inventory = inspect_user_data(paths)

    removed: list[str] = []
    preserved: list[str] = []
    warnings: list[str] = []
    branch_results: list[dict[str, str]] = []

    mcp_entries = (
        manifest.get("managed_mcp_entries", [])
        if manifest
        else [{"file": str(paths.mcp_config_file), "server_name": APP_NAME}]
    )
    for item in mcp_entries:
        mcp_file = Path(item["file"])
        server_name = str(item["server_name"])
        if not mcp_file.exists():
            continue
        try:
            data = _read_mcp_config(mcp_file)
            servers = data.get("mcpServers")
            if isinstance(servers, dict) and server_name in servers:
                del servers[server_name]
                data["mcpServers"] = servers
                _write_mcp_config(mcp_file, data)
                removed.append(f"mcp:{server_name} in {mcp_file}")
        except Exception as exc:
            warnings.append(f"Failed updating {mcp_file}: {exc}")

    rule_targets = {paths.rule_file}
    if manifest:
        for f in manifest.get("managed_files", []):
            p = Path(f)
            if p.name == "overtone.md":
                rule_targets.add(p)
    for rp in rule_targets:
        if rp.exists() or rp.is_symlink():
            rp.unlink()
            removed.append(str(rp))

    skill_targets = {paths.skill_dir}
    if manifest:
        for d in manifest.get("managed_dirs", []):
            p = Path(d)
            if p.name == APP_NAME:
                skill_targets.add(p)
    for sd in skill_targets:
        if sd.exists():
            shutil.rmtree(sd)
            removed.append(str(sd))

    # With a manifest, only agents it recorded are touched.
    agent_records = manifest.get("agents", {}) if manifest else _agent_targets(paths)
    for agent, target in agent_records.items():
        config_file, skill_dir = Path(target["config_file"]), Path(target["skill_dir"])
        try:
            if agent == "claude_code":
                entry_removed = _set_claude_entry(config_file, None)
            else:
                entry_removed = _remove_codex_entry(config_file)
            if entry_removed:
                removed.append(f"mcp:{APP_NAME} in {config_file}")
        except (OSError, ValueError) as exc:
            warnings.append(f"Failed updating {config_file}: {exc}")
        if skill_dir.name == APP_NAME and skill_dir.exists():
            shutil.rmtree(skill_dir)
            removed.append(str(skill_dir))

    cli_link_str = manifest.get("cli_link") if manifest else str(paths.cli_link)
    if cli_link_str:
        cli_link = Path(cli_link_str)
        if cli_link.is_symlink():
            try:
                target = cli_link.resolve()
                if str(paths.install_dir.resolve()) in str(target) or target.name == APP_NAME:
                    cli_link.unlink()
                    removed.append(str(cli_link))
            except OSError:
                cli_link.unlink()
                removed.append(str(cli_link))

    if paths.disabled_dir.exists():
        shutil.rmtree(paths.disabled_dir)
        removed.append(str(paths.disabled_dir))

    for extra_file in (paths.install_dir / "overtone.pid", paths.install_dir / "daemon.log"):
        if extra_file.exists():
            extra_file.unlink()
            removed.append(str(extra_file))

    if remove_runtime:
        for rt_dir in (paths.app_dir, paths.venv_dir, paths.backups_dir):
            if rt_dir.exists():
                shutil.rmtree(rt_dir)
                removed.append(str(rt_dir))

    if paths.manifest_path.exists():
        paths.manifest_path.unlink()
        removed.append(str(paths.manifest_path))

    if purge_data:
        for wt in inventory["existing_worktrees"]:
            wt_path = wt["worktree_path"]
            repo_path = wt["repo_path"]
            if repo_path and Path(repo_path).exists():
                subprocess.run(
                    ["git", "-C", repo_path, "worktree", "remove", "--force", wt_path],
                    capture_output=True,
                )
            if Path(wt_path).exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            removed.append(f"worktree:{wt_path}")

        if paths.state_dir.exists():
            shutil.rmtree(paths.state_dir)
            removed.append(str(paths.state_dir))
    else:
        if inventory["has_state_dir"]:
            preserved.append(f"state/history/deliverables/worktrees: {paths.state_dir}")

    if delete_branches:
        for br in inventory["existing_branches"]:
            repo_path = br["repo_path"]
            branch_name = br["branch_name"]
            res = subprocess.run(
                ["git", "-C", repo_path, "branch", "-d", branch_name],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0:
                branch_results.append({"repo_path": repo_path, "branch": branch_name, "status": "deleted"})
                removed.append(f"branch:{branch_name} ({repo_path})")
            else:
                branch_results.append(
                    {
                        "repo_path": repo_path,
                        "branch": branch_name,
                        "status": "kept_unmerged",
                        "detail": (res.stderr or res.stdout).strip(),
                    }
                )
                preserved.append(f"unmerged branch:{branch_name} in {repo_path}")
    else:
        for br in inventory["existing_branches"]:
            preserved.append(f"branch:{br['branch_name']} in {br['repo_path']}")

    if purge_config:
        if paths.config_dir.exists():
            shutil.rmtree(paths.config_dir)
            removed.append(str(paths.config_dir))
    else:
        if inventory["has_user_config"]:
            preserved.append(f"config: {paths.config_dir}")

    if paths.install_dir.exists():
        try:
            next(paths.install_dir.iterdir())
        except StopIteration:
            paths.install_dir.rmdir()
            removed.append(str(paths.install_dir))

    return {
        "status": "uninstalled",
        "removed": removed,
        "preserved": preserved,
        "branch_results": branch_results,
        "warnings": warnings,
    }
