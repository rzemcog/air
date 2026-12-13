"""Core dataclasses and enums for AIR Runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from .trust import TrustAssessment, TrustProfileKind


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


class SkillState(str, Enum):
    """Lifecycle state of a skill in the registry."""

    STAGED = "staged"
    ACTIVE = "active"
    STALE = "stale"
    ARCHIVED = "archived"


class TraceStage(str, Enum):
    """Pipeline stages for skill routing and execution tracing."""

    RETRIEVED = "retrieved"
    SELECTED = "selected"
    EXPOSED = "exposed"
    LOADED = "loaded"
    APPLIED = "applied"


class Scope(str, Enum):
    """Overlay and policy scoping levels."""

    GLOBAL = "global"
    PROJECT = "project"
    AGENT = "agent"


class PolicyModality(str, Enum):
    """Modality of a policy rule."""

    REQUIRE = "require"
    FORBID = "forbid"
    PREFER = "prefer"


class PolicySourceType(str, Enum):
    """Origin of a policy rule."""

    NATIVE = "native"
    MANAGED = "managed"


class SelectionOutcome(str, Enum):
    """Outcome codes for skill selection."""

    SELECT = "SELECT"
    NO_SKILL_NEEDED = "NO_SKILL_NEEDED"
    SEARCH_AGAIN = "SEARCH_AGAIN"
    SEARCH_ERROR = "SEARCH_ERROR"
    BLOCKED_RESOLUTION = "BLOCKED_RESOLUTION"
    BLOCKED_NATIVE_CONFLICT = "BLOCKED_NATIVE_CONFLICT"


@dataclass(frozen=True)
class LifecycleEvent:
    """Recorded lifecycle transition for a skill."""

    event_id: str
    skill_id: str
    version: str
    from_state: SkillState | None
    to_state: SkillState
    action: str
    reason: str = ""
    actor: str = "system"
    created_at: str = field(default_factory=utc_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TraceEvent:
    """Recorded trace event across AIR routing/loading stages."""

    trace_id: str
    stage: TraceStage
    skill_id: str
    version: str = ""
    outcome: SelectionOutcome | None = None
    detail: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SkillModule:
    """Parsed markdown section or reference module belonging to a skill."""

    relative_path: str
    heading: str
    byte_size: int
    content_hash: str
    text: str


@dataclass
class SkillPackage:
    """In-memory representation of a parsed and/or registered Agent Skill."""

    skill_id: str
    version: str
    content_hash: str
    source_uri: str
    license_id: str
    name: str
    description: str
    body: str
    triggers: list[str] = field(default_factory=list)
    exclusions: list[str] = field(default_factory=list)
    aliases_ru_en: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    conflicts_with: list[str] = field(default_factory=list)
    modules: list[SkillModule] = field(default_factory=list)
    body_sections: list[SkillModule] = field(default_factory=list)
    scripts: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)
    state: SkillState = SkillState.STAGED
    pinned: bool = False
    provenance: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SkillOverlay:
    """Non-destructive overlay applied on top of an immutable skill snapshot."""

    overlay_id: str
    skill_id: str
    scope: Scope | str
    scope_target: str | None = None
    extra_aliases: list[str] = field(default_factory=list)
    extra_exclusions: list[str] = field(default_factory=list)
    extra_instructions: str = ""
    disabled: bool = False
    created_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class PolicyRule:
    """Governance rule constraining skill selection or execution."""

    rule_id: str
    scope: Scope | str
    modality: PolicyModality | str
    target_pattern: str
    reason: str
    source_type: PolicySourceType | str = PolicySourceType.MANAGED


@dataclass(frozen=True)
class AgentProfile:
    """Agent capability and scope profile."""

    profile_id: str
    name: str
    domain_tags: list[str] = field(default_factory=list)
    allowed_scopes: list[Scope | str] = field(default_factory=lambda: [Scope.GLOBAL, Scope.PROJECT])
    allow_out_of_profile: bool = False
    strict_profile: bool = False
    forbidden_tags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SecurityScanResult:
    """Stored security scan verdict for a skill version."""

    scan_id: str
    skill_id: str
    version: str
    content_hash: str
    scanner: str
    verdict: str
    max_severity: str
    findings_count: int
    raw_report: dict[str, Any] = field(default_factory=dict)
    reviewed: bool = False
    created_at: str = field(default_factory=utc_now_iso)
