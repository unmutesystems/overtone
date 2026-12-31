"""Overtone management CLI:
install, enable, disable, start, stop, status, gui, agents, tasks, wait, usage, logs, models, resume, cleanup, upgrade, serve, uninstall.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import webbrowser
from dataclasses import replace
from pathlib import Path
from typing import Any

from overtone import __version__
from overtone.cleanup import CLEANUP_TARGETS, get_storage_summary, run_storage_cleanup
from overtone.config import DEFAULT_CONFIG_DIR, DEFAULT_INSTALL_DIR, VALID_MCP_PROFILES, load_config
from overtone.daemon import probe_daemon_health, read_daemon_pid, start_daemon, stop_daemon
from overtone.dispatcher import AgentDispatcher
from overtone.lifecycle import (
    OvertonePaths,
    disable_overtone,
    enable_overtone,
    get_status,
    inspect_user_data,
    install_overtone,
    uninstall_overtone,
)
from overtone.storage import DispatcherStore
from overtone.updater import UpdateChecker, UpdateError, perform_upgrade, resolve_install_paths
from overtone.waiter import format_outcome, wait_for_tasks


def _paths_from_args(args: argparse.Namespace) -> OvertonePaths:
    return OvertonePaths(
        install_dir=Path(args.install_dir).expanduser().resolve(),
        config_dir=Path(args.config_dir).expanduser().resolve(),
        bin_dir=Path(args.bin_dir).expanduser().resolve(),
        gemini_config_dir=Path(args.gemini_config_dir).expanduser().resolve(),
        claude_config_file=Path(args.claude_config_file).expanduser().resolve(),
        claude_dir=Path(args.claude_dir).expanduser().resolve(),
        codex_dir=Path(args.codex_dir).expanduser().resolve(),
    )


def _prompt_yes_no(question: str, default: bool = False) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    while True:
        try:
            answer = input(f"{question} {hint}: ").strip().lower()
        except EOFError:
            return default
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("y または n で入力してください。")


def _print_status_human(
    status_data: dict[str, Any],
    daemon_info: dict[str, Any],
    auth_info: dict[str, Any] | None,
    codex_auth_info: dict[str, Any] | None,
    agy_auth_info: dict[str, Any] | None = None,
) -> None:
    ag = status_data["antigravity"]
    data = status_data["data"]
    state_label = (
        "enabled"
        if (status_data["installed"] and status_data["enabled"])
        else ("disabled" if status_data["installed"] else "not installed")
    )
    print(f"Overtone v{status_data['version']} — {state_label}")
    print(f"  Install dir : {status_data['paths']['install_dir']}")
    print(f"  Config file : {status_data['paths']['config_file']}")
    print(f"  State dir   : {status_data['paths']['state_dir']}")
    print(f"  CLI symlink : {status_data['paths']['cli_link']} ({'ok' if status_data['paths']['cli_link_exists'] else 'missing'})")
    d_state = f"running (pid={daemon_info['pid']}, {daemon_info['url']})" if daemon_info["running"] else "stopped"
    print(f"  GUI Daemon  : {d_state}")
    print(f"  Public URL  : {daemon_info['public_url']}")
    print("Antigravity integration:")
    mcp_state = "disabled" if ag["mcp_disabled"] else ("enabled" if ag["mcp_registered"] else "missing")
    print(f"  MCP server  : overtone ({mcp_state}) -> {ag['mcp_config']}")
    print(f"  Global Rule : {'active' if ag['rule_active'] else 'inactive'} -> {ag['rule_path']}")
    print(f"  Global Skill: {'active' if ag['skill_active'] else 'inactive'} -> {ag['skill_path']}")
    for key, label in (("claude_code", "Claude Code"), ("codex_cli", "Codex CLI")):
        agent = status_data[key]
        if not agent["managed"]:
            hint = "run 'overtone install'" if agent["detected"] else "not detected"
            print(f"{label} integration: not installed ({hint})")
            continue
        print(f"{label} integration:")
        state = "disabled" if agent["mcp_disabled"] else ("enabled" if agent["mcp_registered"] else "missing")
        profile = f", profile: {agent['mcp_profile']}" if agent.get("mcp_profile") else ""
        print(f"  MCP server  : overtone ({state}{profile}) -> {agent['mcp_config']}")
        print(f"  Skill       : {'active' if agent['skill_active'] else 'inactive'} -> {agent['skill_path']}")
        if agent["error"]:
            print(f"  ! {agent['error']}")
    print("Data & Worktrees:")
    print(
        f"  Tasks: {data['task_count']} (active: {data['active_task_count']}), "
        f"Worktrees: {len(data['existing_worktrees'])}, "
        f"Branches: {len(data['existing_branches'])}"
    )
    if auth_info is not None:
        print(f"Claude Auth : {'OK' if auth_info.get('ok') else 'NG'} — {auth_info.get('reason')}")
    if codex_auth_info is not None:
        print(f"Codex Auth  : {'OK' if codex_auth_info.get('ok') else 'NG'} — {codex_auth_info.get('reason')}")
    if agy_auth_info is not None:
        print(f"Gemini Auth : {'OK' if agy_auth_info.get('ok') else 'NG'} — {agy_auth_info.get('reason')}")


async def _check_provider_auth(config_path: str | None, provider: str) -> dict[str, Any] | None:
    try:
        cfg = load_config(config_path)
        dispatcher = AgentDispatcher(cfg)
        try:
            adapter = dispatcher.registry.get(provider)
            # Includes the ON/OFF choices made in the GUI.
            sample = next((m for m in dispatcher.effective_models() if m.provider == provider and m.enabled), None)
            if adapter is None or sample is None:
                return None
            res = await adapter.verify_auth(sample)
            return {
                "ok": res.ok,
                "auth_method": res.auth_method,
                "billing_mode": res.billing_mode,
                "reason": res.reason,
                "details": res.details,
            }
        finally:
            dispatcher.store.close()
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


def _cmd_install(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    res = install_overtone(
        paths,
        mcp_command=args.mcp_command,
        reset_config=args.reset_config,
        link_cli=not args.no_cli_link,
        claude_profile=args.claude_profile,
        codex_profile=args.codex_profile,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"Overtone v{res['version']} installed and enabled.")
        print(f"  MCP config  : {res['mcp_config']} (server: overtone)")
        print(f"  Global Rule : {res['rule']} (always_on)")
        print(f"  Global Skill: {res['skill']}")
        for key, label in (("claude_code", "Claude Code"), ("codex_cli", "Codex CLI")):
            if res[key]:
                print(f"  {label:<12}: {res[key]['mcp_config']} (server: overtone, profile: {res[key]['mcp_profile']}), skill {res[key]['skill']}")
            else:
                print(f"  {label:<12}: not integrated")
        print(f"  User config : {res['config_file']}")
        print(f"  Manifest    : {res['manifest']}")
        for warning in res["warnings"]:
            print(f"  ! {warning}")
    return 0


def _cmd_enable(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    res = enable_overtone(
        paths,
        mcp_command=args.mcp_command,
        claude_profile=args.claude_profile,
        codex_profile=args.codex_profile,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print("Overtone enabled (MCP server, Always-on Rule, and Skill are active).")
        for warning in res["warnings"]:
            print(f"  ! {warning}")
    return 0


def _cmd_disable(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    res = disable_overtone(paths)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print("Overtone disabled (MCP server, Always-on Rule, and Skill parked; config & history preserved).")
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    install_dir = Path(args.install_dir).expanduser().resolve()
    res = start_daemon(
        config_path=args.config,
        install_dir=install_dir,
        host=args.host,
        port=args.port,
        foreground=args.foreground,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif not args.foreground:
        if res.get("already_running"):
            print(f"Overtone daemon already running (pid={res['pid']}) at {res['url']}")
        elif res.get("started"):
            print(f"Overtone daemon started (pid={res['pid']}) at {res['url']} ({res['public_url']})")
        else:
            print(f"Overtone daemon failed to start; check log: {res.get('log_file')}", file=sys.stderr)
            return 1
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    install_dir = Path(args.install_dir).expanduser().resolve()
    res = stop_daemon(install_dir=install_dir)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res.get("stopped"):
            print(f"Overtone daemon stopped (pid={res.get('pid')}).")
        else:
            print(res.get("reason", "Overtone daemon is not running."))
    return 0


def _cmd_gui(args: argparse.Namespace) -> int:
    install_dir = Path(args.install_dir).expanduser().resolve()
    cfg = load_config(args.config)
    res = start_daemon(
        config_path=args.config,
        install_dir=install_dir,
        host=args.host,
        port=args.port,
        foreground=False,
    )
    url = res.get("url") or cfg.server.local_base_url
    if not res.get("started") and not res.get("already_running"):
        print(f"Failed to start Overtone GUI daemon. Log: {res.get('log_file')}", file=sys.stderr)
        return 1
    print(f"Overtone GUI running at: {url}")
    print(f"Public LAN URL         : {cfg.server.public_url}")
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    st = get_status(paths)
    cfg_file = args.config or (str(paths.config_file) if paths.config_file.exists() else None)
    cfg = load_config(cfg_file)
    pid = read_daemon_pid(paths.install_dir)
    health = probe_daemon_health(cfg)
    daemon_info = {
        "running": health is not None,
        "pid": pid,
        "url": cfg.server.local_base_url,
        "public_url": cfg.server.public_url,
        "health": health,
    }
    st["daemon"] = daemon_info

    auth_info = None
    codex_auth_info = None
    agy_auth_info = None
    if not args.no_auth_check:
        auth_info = asyncio.run(_check_provider_auth(cfg_file, "claude_code"))
        st["claude_auth"] = auth_info
        codex_auth_info = asyncio.run(_check_provider_auth(cfg_file, "codex_cli"))
        st["codex_auth"] = codex_auth_info
        agy_auth_info = asyncio.run(_check_provider_auth(cfg_file, "agy_cli"))
        st["agy_auth"] = agy_auth_info

    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
    else:
        _print_status_human(st, daemon_info, auth_info, codex_auth_info, agy_auth_info)
    return 0


def _cmd_agents_or_tasks(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    disp = AgentDispatcher(cfg)
    try:
        items = disp.list_tasks(
            status=args.status,
            model=args.model,
            project=args.project,
            limit=args.limit,
        )
        if args.json:
            print(json.dumps({"count": len(items), "items": items}, ensure_ascii=False, indent=2))
            return 0
        if not items:
            print("No tasks/agents recorded.")
            return 0
        print(f"{'TASK_ID':<28} {'STATUS':<14} {'MODEL':<15} {'PROJECT':<18} {'TOKENS':>10}  TITLE")
        for it in items:
            tok = it.get("tokens", {}).get("total_tokens", 0)
            print(
                f"{it['task_id']:<28} {it['status']:<14} {(it['model_used'] or it['model_requested']):<15} "
                f"{(it['project_name'] or '-'):<18} {tok:>10,}  {it['title'][:48]}"
            )
        return 0
    finally:
        disp.store.close()


def _cmd_logs(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    disp = AgentDispatcher(cfg)
    try:
        if args.task_id:
            if args.raw:
                data = disp.get_agent_log(args.task_id)
                print(data["log"] if data["available"] else "(no execution log)")
                return 0
            detail = disp.get_task_status(args.task_id)
            for ev in detail["events"][-args.tail :]:
                print(f"[{ev['created_at']}] ({ev['event_type']}) {ev['message']}")
            return 0
        # Daemon log fallback when no task_id specified
        log_path = Path(args.install_dir).expanduser().resolve() / "daemon.log"
        if not log_path.exists():
            print("(no daemon.log yet)")
            return 0
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-args.tail :]:
            print(line)
        return 0
    finally:
        disp.store.close()


def _cmd_uninstall(args: argparse.Namespace) -> int:
    paths = _paths_from_args(args)
    inventory = inspect_user_data(paths)

    purge_data = bool(args.purge_data)
    purge_config = bool(args.purge_config)
    delete_branches = bool(args.delete_branches)

    interactive = sys.stdin.isatty() and not args.non_interactive and not args.keep_data
    if interactive:
        has_any_data = (
            inventory["task_count"] > 0
            or inventory["artifact_dir_count"] > 0
            or len(inventory["existing_worktrees"]) > 0
            or inventory["has_state_dir"]
        )
        if has_any_data and not purge_data:
            print(
                f"\n[確認] Overtone の実行履歴・成果物・worktree が存在します:\n"
                f"  - State dir : {inventory['state_dir']}\n"
                f"  - Tasks     : {inventory['task_count']}\n"
                f"  - Worktrees : {len(inventory['existing_worktrees'])}"
            )
            purge_data = _prompt_yes_no("実行履歴・成果物・worktree を削除しますか？", default=False)

        if inventory["existing_branches"] and not delete_branches:
            print("\n[確認] Overtone が記録した Git ブランチが存在します:")
            for br in inventory["existing_branches"]:
                print(f"  - {br['branch_name']} ({br['repo_path']})")
            delete_branches = _prompt_yes_no(
                "マージ済みの Git ブランチを削除しますか？（未マージブランチは安全のため保持されます）",
                default=False,
            )

        if inventory["has_user_config"] and not purge_config:
            print(f"\n[確認] ユーザー設定ディレクトリが存在します: {inventory['config_dir']}")
            purge_config = _prompt_yes_no("設定ファイル (~/.config/overtone) も削除しますか？", default=False)

    res = uninstall_overtone(
        paths,
        purge_data=purge_data,
        purge_config=purge_config,
        delete_branches=delete_branches,
        remove_runtime=not args.keep_runtime,
    )

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print("Overtone uninstalled (managed MCP entry, Always-on Rule, Skill, and CLI removed).")
        if res["removed"]:
            print("Removed:")
            for item in res["removed"]:
                print(f"  - {item}")
        if res["preserved"]:
            print("Preserved (ユーザー確認なしでは削除されません):")
            for item in res["preserved"]:
                print(f"  - {item}")
        if res["warnings"]:
            print("Warnings:")
            for w in res["warnings"]:
                print(f"  ! {w}")
    return 0


async def _cmd_models(config_path: str | None) -> int:
    cfg = load_config(config_path)
    dispatcher = AgentDispatcher(cfg)
    try:
        data = await dispatcher.list_models(check_auth=True)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    finally:
        dispatcher.store.close()


async def _cmd_usage(config_path: str | None, group_by: str | None, export_fmt: str | None) -> int:
    cfg = load_config(config_path)
    dispatcher = AgentDispatcher(cfg)
    try:
        if export_fmt == "csv":
            print(dispatcher.export_usage_csv(), end="")
            return 0
        if group_by:
            rows = dispatcher.store.query_usage_analytics(group_by=group_by)
            print(json.dumps({"group_by": group_by, "rows": rows}, ensure_ascii=False, indent=2))
            return 0
        data = await dispatcher.get_usage(include_live_auth=True)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    finally:
        dispatcher.store.close()


async def _cmd_resume(config_path: str | None, task_id: str) -> int:
    cfg = load_config(config_path)
    dispatcher = AgentDispatcher(cfg)
    try:
        res = await dispatcher.resume_task(task_id)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    finally:
        dispatcher.store.close()


def _cmd_wait(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    outcome = asyncio.run(
        wait_for_tasks(cfg.server.local_base_url, args.task_ids, mode=args.mode, timeout=args.timeout)
    )
    if args.json:
        payload = {"mode": args.mode, "timed_out": outcome.timed_out, "tasks": outcome.tasks}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if outcome.timed_out:
            print(f"Timed out after {args.timeout:g}s; current statuses:")
        print(format_outcome(outcome))
    return 124 if outcome.timed_out else 0


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def _cmd_cleanup(args: argparse.Namespace) -> int:
    targets = [name for name in CLEANUP_TARGETS if args.all or getattr(args, name)]
    cfg = load_config(args.config)
    store = DispatcherStore(cfg.db_path)
    try:
        if not targets:
            summary = get_storage_summary(cfg, store)
            if args.json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                return 0
            print(f"Storage used: {_format_bytes(summary['total_bytes'])}")
            for name, item in summary["items"].items():
                counts = ", ".join(f"{k}={v}" for k, v in item.items() if k != "bytes")
                print(f"  {name:<11} {_format_bytes(item['bytes']):>11}  {counts}".rstrip())
            print("Nothing deleted. Choose --uploads, --artifacts, --worktrees, or --all (add --dry-run to preview).")
            return 0
        result = run_storage_cleanup(
            cfg,
            store,
            targets=targets,
            older_than_days=args.days,
            responded_only=not args.include_pending_artifacts,
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        for line in result["details"]:
            print(f"  - {line}")
        counts = ", ".join(f"{k}={v}" for k, v in result["removed"].items())
        heading = "Dry run (nothing deleted); would free" if args.dry_run else "Cleanup done; freed"
        print(f"{heading} {_format_bytes(result['freed_bytes'])} ({counts})")
        return 0
    finally:
        store.close()


def _cmd_upgrade(args: argparse.Namespace) -> int:
    def path_arg(name: str) -> Path | None:
        value = getattr(args, name)
        return Path(value).expanduser().resolve() if value else None

    # Unlike for 'install', a path that is not given is the one recorded at install time.
    names = ("config_dir", "bin_dir", "gemini_config_dir", "claude_config_file", "claude_dir", "codex_dir")
    paths = resolve_install_paths(path_arg("install_dir"), **{name: path_arg(name) for name in names})
    config_path = args.config
    if not config_path and not os.environ.get("OVERTONE_CONFIG") and paths.config_file.exists():
        config_path = str(paths.config_file)
    cfg = load_config(config_path)
    # 'updates.enabled' only controls automatic checks and the GUI; this is an explicit request.
    updates = replace(cfg.updates, enabled=True, manifest_url=args.manifest_url or cfg.updates.manifest_url)
    cfg = replace(cfg, updates=updates)

    if args.check:
        checker = UpdateChecker(cfg)
        checker.refresh(force=True)
        details = checker.details()
        if args.json:
            print(json.dumps(details, ensure_ascii=False, indent=2))
        elif details["error"]:
            print(f"overtone: {details['error']}", file=sys.stderr)
        elif details["update_available"]:
            print(f"Overtone v{details['latest_version']} is available (current: v{details['current_version']}).")
            if details["release_url"]:
                print(f"  {details['release_url']}")
            if details["latest"]["notes"]:
                print(f"\n{details['latest']['notes']}\n")
            print("Run 'overtone upgrade' to install it.")
        else:
            print(f"Overtone v{details['current_version']} is up to date.")
        return 1 if details["error"] else 0

    try:
        result = perform_upgrade(
            cfg,
            paths,
            force=args.force,
            restart=not args.no_restart,
            from_daemon=args.from_daemon,
            config_path=args.config,
            log=lambda message: print(message, file=sys.stderr if args.json else sys.stdout, flush=True),
        )
    except UpdateError as exc:
        if not args.json:
            raise
        print(json.dumps({"upgraded": False, "error": str(exc), "error_code": exc.code}, ensure_ascii=False, indent=2))
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif not result["upgraded"]:
        print(result["message"])
    return 0


def _positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return seconds


def _add_path_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR), help="Overtone install directory")
    p.add_argument("--config-dir", default=str(DEFAULT_CONFIG_DIR), help="Overtone config directory")
    p.add_argument("--bin-dir", default=str(Path.home() / ".local" / "bin"), help="CLI symlink directory")
    p.add_argument(
        "--gemini-config-dir",
        default=str(Path.home() / ".gemini" / "config"),
        help="Antigravity global config directory",
    )
    p.add_argument("--claude-config-file", default=str(Path.home() / ".claude.json"), help="Claude Code config file")
    p.add_argument("--claude-dir", default=str(Path.home() / ".claude"), help="Claude Code directory (skills)")
    p.add_argument("--codex-dir", default=str(Path.home() / ".codex"), help="Codex CLI directory (config.toml, skills)")
    p.add_argument("--json", action="store_true", help="Output JSON")


def _add_profile_args(p: argparse.ArgumentParser) -> None:
    for flag, label in (("--claude-profile", "Claude Code"), ("--codex-profile", "Codex CLI")):
        p.add_argument(
            flag,
            choices=VALID_MCP_PROFILES,
            help=f"MCP profile for {label} (default: config.yaml integrations, else the current one, else artifacts)",
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="overtone", description="Overtone multi-model coding agent orchestration CLI")
    parser.add_argument("--version", action="version", version=f"overtone {__version__}")
    parser.add_argument("--config", help="Optional path to YAML config override")
    sub = parser.add_subparsers(dest="command", required=True)

    p_install = sub.add_parser("install", help="Install Overtone into Antigravity global config and record manifest")
    _add_path_args(p_install)
    p_install.add_argument("--mcp-command", help="Explicit command path for MCP server registration")
    p_install.add_argument("--reset-config", action="store_true", help="Overwrite ~/.config/overtone/config.yaml with defaults")
    p_install.add_argument("--no-cli-link", action="store_true", help="Skip creating ~/.local/bin/overtone symlink")
    _add_profile_args(p_install)

    p_enable = sub.add_parser("enable", help="Enable Overtone MCP server, Always-on Rule, and Skill")
    _add_path_args(p_enable)
    p_enable.add_argument("--mcp-command", help="Optional explicit command path if re-creating MCP entry")
    _add_profile_args(p_enable)

    p_disable = sub.add_parser("disable", help="Temporarily disable Overtone without removing data or config")
    _add_path_args(p_disable)

    p_start = sub.add_parser("start", help="Start the Overtone Dispatcher & GUI HTTP server")
    p_start.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))
    p_start.add_argument("--host", help="Bind host (default from config: 127.0.0.1)")
    p_start.add_argument("--port", type=int, help="Bind port (default from config: 8798)")
    p_start.add_argument("--foreground", action="store_true", help="Run in foreground")
    p_start.add_argument("--json", action="store_true")

    p_stop = sub.add_parser("stop", help="Stop the Overtone background daemon")
    p_stop.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))
    p_stop.add_argument("--json", action="store_true")

    p_gui = sub.add_parser("gui", help="Start the Overtone GUI dashboard and open it in the browser")
    p_gui.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))
    p_gui.add_argument("--host", help="Bind host")
    p_gui.add_argument("--port", type=int, help="Bind port")
    p_gui.add_argument("--no-open", action="store_true", help="Do not launch browser")

    p_status = sub.add_parser("status", help="Show installation, daemon, Antigravity integration, and auth status")
    _add_path_args(p_status)
    p_status.add_argument("--no-auth-check", action="store_true", help="Skip live 'claude auth status' / 'codex login status' / 'agy login --status' checks")

    for name in ("agents", "tasks"):
        p_list = sub.add_parser(name, help=f"List {name} and their statuses / token consumption")
        p_list.add_argument("--status", help="Filter by status")
        p_list.add_argument("--model", help="Filter by model")
        p_list.add_argument("--project", help="Filter by project")
        p_list.add_argument("--limit", type=int, default=50)
        p_list.add_argument("--json", action="store_true")

    p_wait = sub.add_parser("wait", help="Block until tasks finish (event-driven via the daemon's SSE stream)")
    p_wait.add_argument("task_ids", nargs="+", metavar="task_id", help="Task IDs to wait for")
    p_wait.add_argument("--mode", choices=["all", "any"], default="all", help="Exit when all (default) or any finish")
    p_wait.add_argument("--timeout", type=_positive_seconds, help="Give up after SECONDS (exit code 124)")
    p_wait.add_argument("--json", action="store_true", help="Output JSON")

    p_usage = sub.add_parser("usage", help="Show token usage, analytics breakdown, or CSV export")
    p_usage.add_argument("--group-by", choices=["model", "provider", "project", "task", "agent", "auth_method", "day", "week", "month"])
    p_usage.add_argument("--export", choices=["csv"])

    p_logs = sub.add_parser("logs", help="View telemetry events or raw execution log for a task (or daemon log)")
    p_logs.add_argument("task_id", nargs="?", help="Task/Agent ID (omit to show daemon log)")
    p_logs.add_argument("--raw", action="store_true", help="Print raw redacted execution.log")
    p_logs.add_argument("--tail", type=int, default=50)
    p_logs.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))

    p_resume = sub.add_parser("resume", help="Resume a rate-limited task back into the queue")
    p_resume.add_argument("task_id", help="Task ID to resume")

    p_cleanup = sub.add_parser("cleanup", help="Show storage usage, or delete uploads, artifacts, and leftover worktrees")
    p_cleanup.add_argument("--uploads", action="store_true", help="Delete uploaded terminal files")
    p_cleanup.add_argument("--artifacts", action="store_true", help="Delete responded artifacts")
    p_cleanup.add_argument("--worktrees", action="store_true", help="Delete leftover task worktrees and their branches")
    p_cleanup.add_argument("--all", action="store_true", help="All of the above")
    p_cleanup.add_argument("--days", type=int, metavar="N", help="Only items older than N days")
    p_cleanup.add_argument(
        "--include-pending-artifacts",
        action="store_true",
        help="Also delete artifacts without a response (pending and informational)",
    )
    p_cleanup.add_argument("--dry-run", action="store_true", help="Preview without deleting")
    p_cleanup.add_argument("--json", action="store_true", help="Output JSON")

    p_upgrade = sub.add_parser("upgrade", help="Install the latest release (open terminals keep running)")
    _add_path_args(p_upgrade)
    p_upgrade.set_defaults(
        install_dir=None,
        config_dir=None,
        bin_dir=None,
        gemini_config_dir=None,
        claude_config_file=None,
        claude_dir=None,
        codex_dir=None,
    )
    p_upgrade.add_argument("--check", action="store_true", help="Only show whether an update is available")
    p_upgrade.add_argument(
        "--force",
        action="store_true",
        help="Reinstall even if up to date, and restart even if that interrupts active tasks",
    )
    p_upgrade.add_argument("--manifest-url", metavar="URL", help="Release manifest to use instead of the configured one")
    p_upgrade.add_argument("--no-restart", action="store_true", help="Do not restart a running daemon")
    p_upgrade.add_argument("--from-daemon", action="store_true", help="Used by the GUI: report progress to the daemon")

    p_uninstall = sub.add_parser("uninstall", help="Safely remove ONLY Overtone-managed items using manifest")
    _add_path_args(p_uninstall)
    p_uninstall.add_argument("--keep-data", action="store_true")
    p_uninstall.add_argument("--purge-data", action="store_true")
    p_uninstall.add_argument("--purge-config", action="store_true")
    p_uninstall.add_argument("--delete-branches", action="store_true")
    p_uninstall.add_argument("--keep-runtime", action="store_true")
    p_uninstall.add_argument("--non-interactive", action="store_true")

    p_serve = sub.add_parser("serve", help="Run the Overtone MCP stdio server")
    p_serve.add_argument(
        "--profile",
        choices=["full", "artifacts"],
        default="full",
        help="Tools to expose: every tool, or only the Artifact tools (default: full)",
    )
    sub.add_parser("models", help="List configured models and verify subscription auth")

    args = parser.parse_args(argv)
    try:
        if args.command == "install":
            return _cmd_install(args)
        if args.command == "enable":
            return _cmd_enable(args)
        if args.command == "disable":
            return _cmd_disable(args)
        if args.command == "start":
            return _cmd_start(args)
        if args.command == "stop":
            return _cmd_stop(args)
        if args.command == "gui":
            return _cmd_gui(args)
        if args.command == "status":
            return _cmd_status(args)
        if args.command in ("agents", "tasks"):
            return _cmd_agents_or_tasks(args)
        if args.command == "wait":
            return _cmd_wait(args)
        if args.command == "usage":
            return asyncio.run(_cmd_usage(args.config, args.group_by, args.export))
        if args.command == "logs":
            return _cmd_logs(args)
        if args.command == "resume":
            return asyncio.run(_cmd_resume(args.config, args.task_id))
        if args.command == "cleanup":
            return _cmd_cleanup(args)
        if args.command == "upgrade":
            return _cmd_upgrade(args)
        if args.command == "uninstall":
            return _cmd_uninstall(args)
        if args.command == "serve":
            from overtone.mcp_server import main as serve_main

            serve_main(["--profile", args.profile])
            return 0
        if args.command == "models":
            return asyncio.run(_cmd_models(args.config))
    except KeyboardInterrupt:
        return 130
    except (RuntimeError, ValueError) as exc:
        print(f"overtone: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
