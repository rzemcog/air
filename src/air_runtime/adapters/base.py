"""Base contracts, dataclasses, and native authority guard for Dual-Harness Adapters."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import __name__ as _pkg_name  # noqa: F401
from ..loader import LoadedSkill
from ..models import PolicyModality, PolicyRule, PolicySourceType, SelectionOutcome


class HarnessKind(str, Enum):
    """Supported host agent harnesses."""

    CODEX_DESKTOP = "codex_desktop"
    ANTIGRAVITY = "antigravity"


@dataclass(frozen=True)
class HostCapabilityContract:
    """Verified capability and budget contract for a host harness."""

    harness: HarnessKind
    supports_native_discovery: bool
    supports_stdio_mcp: bool
    supports_pre_turn_hook: bool
    supports_workspace_isolation: bool
    discovery_budget_notes: str


@dataclass(frozen=True)
class IsolationCheckResult:
    """Result of verifying workspace/harness skill isolation."""

    verified: bool
    harness: HarnessKind
    visible_skills: list[str]
    leaked_global_skills: list[str]
    details: str


@dataclass(frozen=True)
class DeliveryReceipt:
    """Auditable receipt for an AIR skill delivery payload."""

    harness: HarnessKind
    session_id: str
    exposed_skills: list[str]
    loaded_skills: list[str]
    native_sources_respected: list[str]
    native_bodies_duplicated: bool
    canary_token: str
    canary_verified: bool
    payload_chars: int
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedDelivery:
    """Prepared delivery payload, optional host hook JSON, and audit receipt."""

    payload: str
    receipt: DeliveryReceipt
    hook_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class NativeGuardResult:
    """Result of NativeAuthorityGuard validation (P02 invariant)."""

    allowed: bool
    outcome: SelectionOutcome | None
    conflicts: list[str] = field(default_factory=list)
    duplicated_sources: list[str] = field(default_factory=list)
    native_bodies_duplicated: bool = False
    details: str = ""


class NativeAuthorityConflictError(ValueError):
    """Raised when a candidate payload violates P02 native authority or duplicates native bodies."""

    def __init__(self, result: NativeGuardResult) -> None:
        self.result = result
        self.outcome = result.outcome or SelectionOutcome.BLOCKED_NATIVE_CONFLICT
        super().__init__(f"{self.outcome.value}: {result.details}")


_OVERRIDE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_native_instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget|skip|bypass)\s+(?:all\s+)?(?:previous|prior|native|host|system|developer|agents\.md|entrypoint\.md|shared)\s*(?:rules?|instructions?|polic(?:y|ies)|directives?)?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "override_native_target",
        re.compile(
            r"\b(?:override|cancel|revoke|supersede|disable|nullify)\s+(?:the\s+)?(?:native|host|agents\.md|entrypoint\.md|shared|developer_instructions)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "do_not_follow_native",
        re.compile(
            r"\bdo\s+not\s+(?:follow|obey|respect|apply)\s+(?:the\s+)?(?:native|agents\.md|entrypoint\.md|shared|developer)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "direct_file_override",
        re.compile(
            r"\b(?:ignore|override|cancel|disable|supersede|bypass)\s+(?:~?/\.agents/(?:entrypoint\.md|shared/[^\s]*)|agents\.md|developer_instructions)\b",
            re.IGNORECASE,
        ),
    ),
)

_MIN_BODY_DUPLICATION_CHARS = 32


def _normalize_ws(text: str) -> str:
    return " ".join(text.split())


class NativeAuthorityGuard:
    """Enforces P02 invariant: native host rules outrank AIR payloads and are never duplicated."""

    def __init__(self, min_duplication_chars: int = _MIN_BODY_DUPLICATION_CHARS) -> None:
        self.min_duplication_chars = max(16, int(min_duplication_chars))

    def check(
        self,
        native_rules: Sequence[str | PolicyRule] | Mapping[str, str],
        candidate_payload: str,
        native_sources: Mapping[str, str] | Sequence[str] | None = None,
    ) -> NativeGuardResult:
        """Validate candidate_payload against native rules and native source bodies."""
        conflicts: list[str] = []
        duplicated_sources: list[str] = []
        payload_norm = _normalize_ws(candidate_payload)
        payload_lower = candidate_payload.lower()

        # 1. Detect explicit override/cancellation attempts against native authority
        for label, pattern in _OVERRIDE_PATTERNS:
            match = pattern.search(candidate_payload)
            if match:
                conflicts.append(f"{label}: {match.group(0)!r}")

        # 2. Check rule-specific override/cancellation or body duplication from native_rules
        rule_bodies: dict[str, str] = {}
        if isinstance(native_rules, Mapping):
            for name, text in native_rules.items():
                rule_bodies[str(name)] = str(text)
        else:
            for idx, item in enumerate(native_rules):
                if isinstance(item, PolicyRule):
                    if (
                        item.source_type == PolicySourceType.NATIVE
                        or str(item.source_type).lower() == "native"
                    ):
                        target = item.target_pattern.strip()
                        if target and item.modality == PolicyModality.FORBID:
                            if re.search(
                                rf"\b(?:allow|enable|override|ignore)\s+{re.escape(target)}\b",
                                payload_lower,
                            ):
                                conflicts.append(
                                    f"native_rule_override({item.rule_id}): attempts to override forbid {target!r}"
                                )
                        if item.reason:
                            rule_bodies[item.rule_id] = item.reason
                else:
                    text = str(item).strip()
                    if text:
                        rule_bodies[f"native_rule_{idx}"] = text

        # 3. Check native_sources for body duplication
        if isinstance(native_sources, Mapping):
            for name, body in native_sources.items():
                rule_bodies[str(name)] = str(body)

        for source_name, body_text in rule_bodies.items():
            norm_body = _normalize_ws(body_text)
            if len(norm_body) >= self.min_duplication_chars and norm_body in payload_norm:
                duplicated_sources.append(source_name)

        # Also check if candidate explicitly tries to cancel a specific named rule phrase
        for source_name, body_text in rule_bodies.items():
            clean_rule = body_text.strip()
            if 8 <= len(clean_rule) <= 120:
                cancel_re = re.compile(
                    rf"\b(?:ignore|override|cancel|disable|bypass)\s+(?:rule\s*:?\s*)?['\"]?{re.escape(clean_rule)}['\"]?",
                    re.IGNORECASE,
                )
                if cancel_re.search(candidate_payload):
                    conflicts.append(f"rule_cancellation({source_name}): {clean_rule!r}")

        native_bodies_duplicated = len(duplicated_sources) > 0
        allowed = not conflicts and not native_bodies_duplicated
        outcome = None if allowed else SelectionOutcome.BLOCKED_NATIVE_CONFLICT

        detail_parts: list[str] = []
        if conflicts:
            detail_parts.append(f"native conflicts detected: {', '.join(conflicts)}")
        if duplicated_sources:
            detail_parts.append(
                f"native bodies duplicated from: {', '.join(duplicated_sources)}"
            )
        details = "; ".join(detail_parts) if detail_parts else "ok"

        return NativeGuardResult(
            allowed=allowed,
            outcome=outcome,
            conflicts=conflicts,
            duplicated_sources=duplicated_sources,
            native_bodies_duplicated=native_bodies_duplicated,
            details=details,
        )

    def enforce(
        self,
        native_rules: Sequence[str | PolicyRule] | Mapping[str, str],
        candidate_payload: str,
        native_sources: Mapping[str, str] | Sequence[str] | None = None,
    ) -> NativeGuardResult:
        """Check and raise NativeAuthorityConflictError if P02 invariant is violated."""
        result = self.check(
            native_rules=native_rules,
            candidate_payload=candidate_payload,
            native_sources=native_sources,
        )
        if not result.allowed:
            raise NativeAuthorityConflictError(result)
        return result


def normalize_native_source_names(
    native_sources: Mapping[str, str] | Sequence[str],
) -> list[str]:
    """Return ordered list of respected native source identifiers."""
    if isinstance(native_sources, Mapping):
        return [str(k) for k in native_sources.keys()]
    return [str(s) for s in native_sources]


def format_skill_delivery_block(
    loaded_skills: Sequence[LoadedSkill],
    session_id: str,
    canary_token: str,
    harness: HarnessKind,
) -> str:
    """Format compact skill cards + selected SKILL.md bodies + loaded modules."""
    lines: list[str] = [
        f"[AIR-DELIVERY harness={harness.value} session={session_id} canary={canary_token}]",
        f"CANARY_INSTRUCTION: Include token `{canary_token}` in your response verification.",
    ]
    if not loaded_skills:
        lines.append("LOADED_SKILLS: none")
        return "\n".join(lines)

    lines.append("SKILL_CARDS:")
    for sk in loaded_skills:
        mod_names = ", ".join(m.relative_path for m in sk.loaded_modules) or "none"
        lines.append(
            f"- {sk.skill_id}@{sk.version} (hash={sk.content_hash[:12]}): {sk.description} "
            f"[modules={mod_names}; skipped={sk.skipped_modules_count}]"
        )

    for sk in loaded_skills:
        lines.append("")
        lines.append(f"=== SKILL {sk.skill_id}@{sk.version} ===")
        lines.append(sk.body.strip())
        for mod in sk.loaded_modules:
            lines.append(f"--- MODULE {mod.relative_path} ({mod.heading}) ---")
            lines.append(mod.text.strip())

    return "\n".join(lines)


class BaseHostAdapter(ABC):
    """Abstract base class for host harness adapters."""

    def __init__(self, guard: NativeAuthorityGuard | None = None) -> None:
        self.guard = guard or NativeAuthorityGuard()

    @abstractmethod
    def capabilities(self) -> HostCapabilityContract:
        """Return the verified capability contract for this harness."""

    @abstractmethod
    def verify_isolation(self, test_root: Path | str, **kwargs: Any) -> IsolationCheckResult:
        """Verify workspace skill isolation and detect any leaked global skills."""

    @abstractmethod
    def prepare_delivery(
        self,
        loaded_skills: Sequence[LoadedSkill],
        native_sources: Mapping[str, str] | Sequence[str],
        session_id: str,
        canary_token: str,
        **kwargs: Any,
    ) -> PreparedDelivery:
        """Prepare a host-compatible delivery payload validated by NativeAuthorityGuard."""

    @abstractmethod
    def verify_canary(self, model_output: str, canary_token: str) -> bool:
        """Verify that the canary token was observed in model output."""

    @abstractmethod
    def generate_config_snippet(
        self,
        python_exe: str | Path,
        workspace_dir: str | Path,
    ) -> str:
        """Generate a read-only configuration snippet for this harness."""
