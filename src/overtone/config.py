"""Configuration loading, paths, pricing reference, and validation for Overtone."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PACKAGE_DIR / "defaults" / "config.yaml"
DEFAULT_INSTALL_DIR = Path.home() / ".local" / "share" / "overtone"
DEFAULT_STATE_DIR = DEFAULT_INSTALL_DIR / "state"
DEFAULT_CONFIG_DIR = Path.home() / ".config" / "overtone"
USER_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.yaml"
# MCP server profiles a client integration can be registered with (`overtone serve --profile ...`).
VALID_MCP_PROFILES = ("full", "artifacts")


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8798
    public_url: str = "http://127.0.0.1:8798"

    @property
    def local_base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


@dataclass(frozen=True)
class TelemetryConfig:
    passive_only: bool = True
    ai_summary_enabled: bool = False
    collect_agy_usage: bool = True
    agy_usage_cache_seconds: int = 60
    # Background quota history sampling; 0 disables it.
    quota_sample_interval_seconds: int = 1800


@dataclass(frozen=True)
class BillingPolicy:
    prefer_subscription: bool = True
    allow_paid_api: bool = False
    allow_auto_fallback_to_paid: bool = False
    stop_on_usage_limit: bool = True
    wait_and_resume_on_rate_limit: bool = True
    extra_usage_check_url: str = "https://claude.ai/settings/usage"
    subscription_fixed_monthly_usd: dict[str, float | None] = field(
        default_factory=lambda: {"claude_code": None, "antigravity": None, "codex_cli": None}
    )


DEFAULT_UPDATE_MANIFEST_URL = "https://github.com/unmutesystems/overtone/releases/latest/download/latest.json"


@dataclass(frozen=True)
class UpdatesConfig:
    enabled: bool = True
    # A static file on the GitHub Releases CDN: unlike api.github.com it has no 60 requests/hour limit.
    manifest_url: str = DEFAULT_UPDATE_MANIFEST_URL
    check_interval_seconds: int = 21600


@dataclass(frozen=True)
class ModelPricing:
    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_creation: float = 0.0


@dataclass(frozen=True)
class ClaudeCodeConfig:
    binary: str = "claude"
    setting_sources: str = "project,local"
    strict_mcp_config: bool = True
    permission_mode_edit: str = "acceptEdits"
    permission_mode_readonly: str = "plan"
    permission_prompts: str = "none"
    allowed_tools_edit: tuple[str, ...] = ("Read", "Edit", "Write", "Glob", "Grep", "Bash")
    allowed_tools_readonly: tuple[str, ...] = ("Read", "Glob", "Grep")
    disallowed_tools: tuple[str, ...] = (
        "Bash(git push*)",
        "Bash(git remote set-url*)",
        "Bash(gh pr create*)",
        "Bash(gh release*)",
    )
    auth_check_timeout_seconds: int = 15
    graceful_shutdown_seconds: int = 10


@dataclass(frozen=True)
class CodexCliConfig:
    # Approval policy is intentionally not configurable, and read-only tasks always use the read-only sandbox.
    binary: str = "codex"
    auth_check_timeout_seconds: int = 15
    graceful_shutdown_seconds: int = 10
    sandbox: str = "danger-full-access"  # write tasks only: "danger-full-access" | "workspace-write"

    def __post_init__(self) -> None:
        if self.sandbox not in ("danger-full-access", "workspace-write"):
            raise ValueError(
                f"codex_cli.sandbox must be 'danger-full-access' or 'workspace-write', got {self.sandbox!r}"
            )


@dataclass(frozen=True)
class AgyCliConfig:
    # Tool approval and the deny rules are intentionally not configurable; see AgyCliAdapter.
    binary: str = "agy"
    auth_check_timeout_seconds: int = 15
    graceful_shutdown_seconds: int = 10
    sandbox: bool = False  # passes --sandbox (terminal restrictions)


@dataclass(frozen=True)
class ClientIntegrationConfig:
    mcp_profile: str = "artifacts"

    def __post_init__(self) -> None:
        if self.mcp_profile not in VALID_MCP_PROFILES:
            raise ValueError(f"mcp_profile must be 'full' or 'artifacts', got {self.mcp_profile!r}")


@dataclass(frozen=True)
class IntegrationsConfig:
    claude_code: ClientIntegrationConfig = field(default_factory=ClientIntegrationConfig)
    codex_cli: ClientIntegrationConfig = field(default_factory=ClientIntegrationConfig)


@dataclass(frozen=True)
class ModelConfig:
    name: str
    provider: str
    model_id: str
    canonical_model_id: str
    role: str
    enabled: bool = True
    billing_mode: str = "subscription"  # "subscription" | "api_payg" | "mock"
    effort: str | None = None
    requires_auth_method: str | None = None
    allowed_api_providers: tuple[str, ...] = ()
    api_key_env: str | None = None
    base_url: str | None = None


@dataclass
class DispatcherConfig:
    state_dir: Path = field(default_factory=lambda: DEFAULT_STATE_DIR)
    max_concurrency: int = 10
    max_concurrency_limit: int = 20
    max_concurrency_per_project: int = 4
    default_timeout_seconds: int = 1800
    default_max_retries: int = 1
    retry_backoff_seconds: float = 5.0
    poll_interval_seconds: float = 0.25
    server: ServerConfig = field(default_factory=ServerConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    billing: BillingPolicy = field(default_factory=BillingPolicy)
    updates: UpdatesConfig = field(default_factory=UpdatesConfig)
    pricing_reference: dict[str, ModelPricing] = field(default_factory=dict)
    claude_code: ClaudeCodeConfig = field(default_factory=ClaudeCodeConfig)
    codex_cli: CodexCliConfig = field(default_factory=CodexCliConfig)
    agy_cli: AgyCliConfig = field(default_factory=AgyCliConfig)
    integrations: IntegrationsConfig = field(default_factory=IntegrationsConfig)
    models: dict[str, ModelConfig] = field(default_factory=dict)
    config_source: str = ""

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir).expanduser().resolve()
        if self.max_concurrency_limit < 1 or self.max_concurrency_limit > 20:
            raise ValueError("max_concurrency_limit must be between 1 and 20")
        if self.max_concurrency < 1 or self.max_concurrency > self.max_concurrency_limit:
            raise ValueError(
                f"max_concurrency ({self.max_concurrency}) must be between 1 and {self.max_concurrency_limit}"
            )
        if self.max_concurrency_per_project < 1 or self.max_concurrency_per_project > self.max_concurrency_limit:
            raise ValueError("max_concurrency_per_project must be between 1 and max_concurrency_limit")
        if self.default_timeout_seconds < 1:
            raise ValueError("default_timeout_seconds must be >= 1")
        if self.default_max_retries < 0:
            raise ValueError("default_max_retries must be >= 0")

    @property
    def db_path(self) -> Path:
        return self.state_dir / "dispatcher.db"

    @property
    def tasks_dir(self) -> Path:
        return self.state_dir / "tasks"

    @property
    def worktrees_dir(self) -> Path:
        return self.state_dir / "worktrees"

    def resolve_model(self, model_id: str) -> ModelConfig | None:
        key = model_id.strip().lower()
        # An exact catalog key wins over an entry that merely shares the same model ID.
        for model_name, model in self.models.items():
            if model_name.lower() == key:
                return model
        for model in self.models.values():
            if key in (model.model_id.lower(), model.canonical_model_id.lower()):
                return model
        return None


# Catalog keys used before official model IDs became the only identifiers. They are
# recognised solely to upgrade data written by older versions (user config files and
# stored task specs); new requests using them are rejected.
LEGACY_MODEL_KEYS: dict[str, str] = {
    "claude-fable": "claude-fable-5-2",
    "claude-opus": "claude-opus-5-6",
    "claude-sonnet": "claude-sonnet-5-6",
    "codex-astra": "gpt-6.3-astra",
    "codex-sol": "gpt-6.2-sol",
    "codex-luna": "gpt-6-luna",
    "deepseek": "deepseek-reasoner",
}
# Paid Claude API entry: it shares its model ID with the subscription entry, so it is
# dropped rather than migrated (which could silently switch that model to API billing).
_DROPPED_LEGACY_MODEL_KEYS = frozenset({"claude-api-sonnet"})
_CLI_SHORTHAND_MODEL_IDS = frozenset({"fable", "opus", "sonnet"})


def upgrade_stored_model_name(name: str) -> str:
    """Map a model name persisted by an older version to its official model ID."""
    return LEGACY_MODEL_KEYS.get(name.strip().lower(), name)


def _migrate_legacy_models(models: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """Re-key legacy entries of a user config so they merge into the official entries."""
    migrated: dict[str, Any] = {}
    official: dict[str, Any] = {}
    for key, entry in models.items():
        if key in _DROPPED_LEGACY_MODEL_KEYS:
            continue
        if not isinstance(entry, dict):
            official[key] = entry
            continue
        entry = {k: v for k, v in entry.items() if k != "aliases"}
        default_key = LEGACY_MODEL_KEYS.get(key)
        if default_key is None:
            official[key] = entry
            continue
        # A versioned ID pinned in the legacy entry names the model it really meant.
        target = default_key
        for field_name in ("model_id", "canonical_model_id"):
            value = entry.get(field_name)
            if value and str(value) not in _CLI_SHORTHAND_MODEL_IDS:
                target = str(value)
                break
        entry.pop("model_id", None)
        entry.pop("canonical_model_id", None)
        if target != default_key and target not in defaults:
            entry = {**defaults.get(default_key, {}), **entry, "model_id": target, "canonical_model_id": target}
        migrated[target] = entry
    # Entries already keyed by official ID take precedence over migrated legacy ones.
    return _deep_merge(migrated, official)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a YAML mapping: {path}")
    return data


def _integration_entries(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The `integrations.<client>` mappings of a parsed config; missing or empty ones are {}."""
    section = raw.get("integrations")
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ValueError("integrations must be a mapping")
    entries: dict[str, dict[str, Any]] = {}
    for client in ("claude_code", "codex_cli"):
        entry = section.get(client)
        if entry is None:
            entry = {}
        if not isinstance(entry, dict):
            raise ValueError(f"integrations.{client} must be a mapping")
        entries[client] = entry
    return entries


def _parse_integrations(raw: dict[str, Any]) -> IntegrationsConfig:
    clients: dict[str, ClientIntegrationConfig] = {}
    for client, entry in _integration_entries(raw).items():
        profile = entry.get("mcp_profile")
        if profile is None:
            profile = "artifacts"
        if profile not in VALID_MCP_PROFILES:
            raise ValueError(f"integrations.{client}.mcp_profile must be 'full' or 'artifacts', got {profile!r}")
        clients[client] = ClientIntegrationConfig(mcp_profile=profile)
    return IntegrationsConfig(**clients)


def explicit_mcp_profiles(config_path: str | Path) -> dict[str, str]:
    """MCP profiles written in this config file itself (not inherited from the defaults), after validating it."""
    path = Path(config_path).expanduser()
    if not path.exists():
        return {}
    try:
        load_config(path)
        entries = _integration_entries(_load_yaml(path))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}: {exc}") from exc
    return {client: entry["mcp_profile"] for client, entry in entries.items() if entry.get("mcp_profile") is not None}


def load_config(config_path: str | Path | None = None) -> DispatcherConfig:
    raw: dict[str, Any] = _load_yaml(DEFAULT_CONFIG_PATH) if DEFAULT_CONFIG_PATH.exists() else {}
    sources: list[str] = [str(DEFAULT_CONFIG_PATH)] if DEFAULT_CONFIG_PATH.exists() else []

    env_path = os.environ.get("OVERTONE_CONFIG")
    override_path: Path | None = None
    if config_path is not None:
        override_path = Path(config_path).expanduser()
    elif env_path:
        override_path = Path(env_path).expanduser()
    elif USER_CONFIG_PATH.exists():
        override_path = USER_CONFIG_PATH

    if override_path is not None and override_path.exists():
        override = _load_yaml(override_path)
        if isinstance(override.get("models"), dict):
            override["models"] = _migrate_legacy_models(override["models"], raw.get("models") or {})
        raw = _deep_merge(raw, override)
        sources.append(str(override_path))

    if os.environ.get("OVERTONE_STATE_DIR"):
        raw["state_dir"] = os.environ["OVERTONE_STATE_DIR"]
    if os.environ.get("OVERTONE_MAX_CONCURRENCY"):
        raw["max_concurrency"] = int(os.environ["OVERTONE_MAX_CONCURRENCY"])
    if os.environ.get("OVERTONE_MAX_CONCURRENCY_PER_PROJECT"):
        raw["max_concurrency_per_project"] = int(os.environ["OVERTONE_MAX_CONCURRENCY_PER_PROJECT"])
    if os.environ.get("OVERTONE_PORT"):
        raw.setdefault("server", {})["port"] = int(os.environ["OVERTONE_PORT"])
    if os.environ.get("OVERTONE_HOST"):
        raw.setdefault("server", {})["host"] = os.environ["OVERTONE_HOST"]

    srv_raw = raw.get("server", {}) or {}
    server = ServerConfig(
        host=str(srv_raw.get("host", "127.0.0.1")),
        port=int(srv_raw.get("port", 8798)),
        public_url=str(srv_raw.get("public_url", "http://127.0.0.1:8798")),
    )

    tel_raw = raw.get("telemetry", {}) or {}
    telemetry = TelemetryConfig(
        passive_only=bool(tel_raw.get("passive_only", True)),
        ai_summary_enabled=bool(tel_raw.get("ai_summary_enabled", False)),
        collect_agy_usage=bool(tel_raw.get("collect_agy_usage", True)),
        agy_usage_cache_seconds=int(tel_raw.get("agy_usage_cache_seconds", 60)),
        quota_sample_interval_seconds=int(tel_raw.get("quota_sample_interval_seconds", 1800)),
    )

    billing_raw = raw.get("billing", {}) or {}
    sub_fixed_raw = billing_raw.get("subscription_fixed_monthly_usd") or {}
    sub_fixed = {
        str(k): (None if v is None else float(v))
        for k, v in sub_fixed_raw.items()
    }
    billing = BillingPolicy(
        prefer_subscription=bool(billing_raw.get("prefer_subscription", True)),
        allow_paid_api=bool(billing_raw.get("allow_paid_api", False)),
        allow_auto_fallback_to_paid=bool(billing_raw.get("allow_auto_fallback_to_paid", False)),
        stop_on_usage_limit=bool(billing_raw.get("stop_on_usage_limit", True)),
        wait_and_resume_on_rate_limit=bool(billing_raw.get("wait_and_resume_on_rate_limit", True)),
        extra_usage_check_url=str(billing_raw.get("extra_usage_check_url", "https://claude.ai/settings/usage")),
        subscription_fixed_monthly_usd=sub_fixed,
    )

    upd_raw = raw.get("updates", {}) or {}
    updates = UpdatesConfig(
        enabled=bool(upd_raw.get("enabled", True)),
        manifest_url=str(upd_raw.get("manifest_url") or DEFAULT_UPDATE_MANIFEST_URL),
        check_interval_seconds=int(upd_raw.get("check_interval_seconds", 21600)),
    )

    pricing_reference: dict[str, ModelPricing] = {}
    for mid, p_raw in (raw.get("pricing_reference_usd_per_mtok", {}) or {}).items():
        if isinstance(p_raw, dict):
            pricing_reference[str(mid)] = ModelPricing(
                input=float(p_raw.get("input", 0.0)),
                output=float(p_raw.get("output", 0.0)),
                cache_read=float(p_raw.get("cache_read", 0.0)),
                cache_creation=float(p_raw.get("cache_creation", 0.0)),
            )

    cc_raw = raw.get("claude_code", {}) or {}
    claude_code = ClaudeCodeConfig(
        binary=str(cc_raw.get("binary", "claude")),
        setting_sources=str(cc_raw.get("setting_sources", "project,local")),
        strict_mcp_config=bool(cc_raw.get("strict_mcp_config", True)),
        permission_mode_edit=str(cc_raw.get("permission_mode_edit", "acceptEdits")),
        permission_mode_readonly=str(cc_raw.get("permission_mode_readonly", "plan")),
        permission_prompts=str(cc_raw.get("permission_prompts", "none")),
        allowed_tools_edit=tuple(cc_raw.get("allowed_tools_edit", ("Read", "Edit", "Write", "Glob", "Grep", "Bash"))),
        allowed_tools_readonly=tuple(cc_raw.get("allowed_tools_readonly", ("Read", "Glob", "Grep"))),
        disallowed_tools=tuple(
            cc_raw.get(
                "disallowed_tools",
                (
                    "Bash(git push*)",
                    "Bash(git remote set-url*)",
                    "Bash(gh pr create*)",
                    "Bash(gh release*)",
                ),
            )
        ),
        auth_check_timeout_seconds=int(cc_raw.get("auth_check_timeout_seconds", 15)),
        graceful_shutdown_seconds=int(cc_raw.get("graceful_shutdown_seconds", 10)),
    )

    cx_raw = raw.get("codex_cli", {}) or {}
    codex_cli = CodexCliConfig(
        binary=str(cx_raw.get("binary", "codex")),
        auth_check_timeout_seconds=int(cx_raw.get("auth_check_timeout_seconds", 15)),
        graceful_shutdown_seconds=int(cx_raw.get("graceful_shutdown_seconds", 10)),
        sandbox=str(cx_raw.get("sandbox", "danger-full-access")),
    )

    agy_raw = raw.get("agy_cli", {}) or {}
    agy_cli = AgyCliConfig(
        binary=str(agy_raw.get("binary", "agy")),
        auth_check_timeout_seconds=int(agy_raw.get("auth_check_timeout_seconds", 15)),
        graceful_shutdown_seconds=int(agy_raw.get("graceful_shutdown_seconds", 10)),
        sandbox=bool(agy_raw.get("sandbox", False)),
    )

    models: dict[str, ModelConfig] = {}
    for model_name, m_raw in (raw.get("models", {}) or {}).items():
        if not isinstance(m_raw, dict):
            continue
        models[model_name] = ModelConfig(
            name=model_name,
            provider=str(m_raw["provider"]),
            model_id=str(m_raw["model_id"]),
            canonical_model_id=str(m_raw.get("canonical_model_id", m_raw["model_id"])),
            role=str(m_raw.get("role", "")),
            enabled=bool(m_raw.get("enabled", True)),
            billing_mode=str(m_raw.get("billing_mode", "subscription")),
            effort=m_raw.get("effort"),
            requires_auth_method=m_raw.get("requires_auth_method"),
            allowed_api_providers=tuple(m_raw.get("allowed_api_providers", ()) or ()),
            api_key_env=m_raw.get("api_key_env"),
            base_url=m_raw.get("base_url"),
        )

    return DispatcherConfig(
        state_dir=Path(str(raw.get("state_dir", str(DEFAULT_STATE_DIR)))),
        max_concurrency=int(raw.get("max_concurrency", 10)),
        max_concurrency_limit=int(raw.get("max_concurrency_limit", 20)),
        max_concurrency_per_project=int(raw.get("max_concurrency_per_project", 4)),
        default_timeout_seconds=int(raw.get("default_timeout_seconds", 1800)),
        default_max_retries=int(raw.get("default_max_retries", 1)),
        retry_backoff_seconds=float(raw.get("retry_backoff_seconds", 5.0)),
        poll_interval_seconds=float(raw.get("poll_interval_seconds", 0.25)),
        server=server,
        telemetry=telemetry,
        billing=billing,
        updates=updates,
        pricing_reference=pricing_reference,
        claude_code=claude_code,
        codex_cli=codex_cli,
        agy_cli=agy_cli,
        integrations=_parse_integrations(raw),
        models=models,
        config_source=" + ".join(sources),
    )
