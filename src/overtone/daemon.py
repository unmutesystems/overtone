"""Local background daemon management (start, stop, status) for Overtone HTTP + Dispatcher server."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from overtone.config import DEFAULT_INSTALL_DIR, DispatcherConfig, load_config


def _pid_file(install_dir: Path) -> Path:
    return install_dir / "overtone.pid"


def _log_file(install_dir: Path) -> Path:
    return install_dir / "daemon.log"


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_daemon_pid(install_dir: Path = DEFAULT_INSTALL_DIR) -> int | None:
    pf = _pid_file(install_dir)
    if not pf.exists():
        return None
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
    except ValueError:
        return None
    if _is_pid_alive(pid):
        return pid
    pf.unlink(missing_ok=True)
    return None


def probe_daemon_health(config: DispatcherConfig, *, timeout: float = 1.5) -> dict[str, Any] | None:
    try:
        resp = httpx.get(f"{config.server.local_base_url}/api/health", timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None


def start_daemon(
    *,
    config_path: str | None = None,
    install_dir: Path = DEFAULT_INSTALL_DIR,
    host: str | None = None,
    port: int | None = None,
    foreground: bool = False,
) -> dict[str, Any]:
    cfg = load_config(config_path)
    bind_host = host or cfg.server.host
    bind_port = port or cfg.server.port

    if foreground:
        from overtone.server import run_http_server

        run_http_server(cfg, host=bind_host, port=bind_port)
        return {"started": True, "foreground": True, "url": f"http://{bind_host}:{bind_port}"}

    install_dir.mkdir(parents=True, exist_ok=True)
    existing_pid = read_daemon_pid(install_dir)
    health = probe_daemon_health(cfg)
    if existing_pid is not None and health is not None:
        return {
            "started": False,
            "already_running": True,
            "pid": existing_pid,
            "url": f"http://{bind_host}:{bind_port}",
            "public_url": cfg.server.public_url,
            "log_file": str(_log_file(install_dir)),
        }

    env = dict(os.environ)
    if config_path:
        env["OVERTONE_CONFIG"] = str(Path(config_path).expanduser().resolve())
    env["OVERTONE_HOST"] = bind_host
    env["OVERTONE_PORT"] = str(bind_port)

    cmd = [
        sys.executable,
        "-m",
        "overtone.cli",
        "start",
        "--foreground",
        "--host",
        bind_host,
        "--port",
        str(bind_port),
    ]
    if config_path:
        cmd.extend(["--config", str(Path(config_path).expanduser().resolve())])

    log_path = _log_file(install_dir)
    with log_path.open("a", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fh,
            stderr=log_fh,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )

    _pid_file(install_dir).write_text(f"{proc.pid}\n", encoding="utf-8")

    # Wait briefly for HTTP health endpoint to come up
    target_cfg = DispatcherConfig(
        state_dir=cfg.state_dir,
        max_concurrency=cfg.max_concurrency,
        max_concurrency_limit=cfg.max_concurrency_limit,
        max_concurrency_per_project=cfg.max_concurrency_per_project,
        server=cfg.server.__class__(host=bind_host, port=bind_port, public_url=cfg.server.public_url),
    )
    deadline = time.monotonic() + 8.0
    healthy = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        if probe_daemon_health(target_cfg, timeout=0.5) is not None:
            healthy = True
            break
        time.sleep(0.2)

    return {
        "started": healthy,
        "pid": proc.pid,
        "url": f"http://{bind_host}:{bind_port}",
        "public_url": cfg.server.public_url,
        "log_file": str(log_path),
    }


def stop_daemon(*, install_dir: Path = DEFAULT_INSTALL_DIR, timeout: float = 10.0) -> dict[str, Any]:
    pid = read_daemon_pid(install_dir)
    if pid is None:
        return {"stopped": False, "reason": "Overtone daemon is not running."}

    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        _pid_file(install_dir).unlink(missing_ok=True)
        return {"stopped": True, "pid": pid}
    except PermissionError:
        os.kill(pid, signal.SIGTERM)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            _pid_file(install_dir).unlink(missing_ok=True)
            return {"stopped": True, "pid": pid}
        time.sleep(0.15)

    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    _pid_file(install_dir).unlink(missing_ok=True)
    return {"stopped": True, "pid": pid, "forced": True}
