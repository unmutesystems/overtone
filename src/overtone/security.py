"""Secret redaction and isolated subprocess environment utilities."""

from __future__ import annotations

import os
import re
from typing import Iterable, Mapping

CLAUDE_PAYG_BLOCKED_ENV_VARS: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_API_KEY_HELPER_TTL_MS",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
)

CODEX_PAYG_BLOCKED_ENV_VARS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "OPENAI_ORGANIZATION",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
    "AZURE_OPENAI_API_KEY",
)

AGY_PAYG_BLOCKED_ENV_VARS: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "GEMINI_BASE_URL",
    "GOOGLE_API_KEY",
    "GOOGLE_GENAI_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_VERTEX_BASE_URL",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_PROJECT_ID",
    "GOOGLE_CLOUD_LOCATION",
    "VERTEX_API_KEY",
    "VERTEX_PROJECT",
    "VERTEX_LOCATION",
    "VERTEXAI_PROJECT",
    "VERTEXAI_LOCATION",
    "ANTIGRAVITY_API_KEY",
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{12,}\b"), "[REDACTED_ANTHROPIC_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}(?![0-9A-Za-z_\-])"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bya29\.[0-9A-Za-z_\-]{20,}"), "[REDACTED_GOOGLE_TOKEN]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{16,}"), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)\b((?:ANTHROPIC|DEEPSEEK|OPENAI|CODEX|GEMINI|GOOGLE|VERTEX|ANTIGRAVITY|AWS|GITHUB|API|AUTH|CF|CLOUDFLARE)_[A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)\s*[=:]\s*)([^\s\"',;]+)"
        ),
        r"\1[REDACTED]",
    ),
)


def redact_secrets(text: str | None) -> str:
    """Mask API keys, bearer tokens, and secret assignments in logs, diffs, and telemetry."""
    if not text:
        return ""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def detect_blocked_payg_env(
    env: Mapping[str, str] | None = None,
    *,
    blocked_vars: Iterable[str] = CLAUDE_PAYG_BLOCKED_ENV_VARS,
) -> list[str]:
    source = os.environ if env is None else env
    return sorted(var for var in blocked_vars if source.get(var))


def build_isolated_env(
    *,
    base_env: Mapping[str, str] | None = None,
    strip_vars: Iterable[str] = CLAUDE_PAYG_BLOCKED_ENV_VARS,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env = dict(source)
    for var in strip_vars:
        env.pop(var, None)
    if extra_env:
        for key, value in extra_env.items():
            env[key] = value
    return env
