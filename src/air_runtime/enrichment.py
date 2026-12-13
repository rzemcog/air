"""Deterministic Metadata Enricher implementing the 4-tier trust & provenance contract.

Extracts non-destructive sidecar metadata from immutable SkillPackage snapshots:
- heading_aliases (deterministic)
- reference_links (deterministic)
- tool_hints (deterministic)
- negative_cues (inferred exclusions candidate, never a hard gate)
- section_count (deterministic)
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .models import SkillPackage, utc_now_iso
from .parser import extract_markdown_sections

EXTRACTOR_VERSION = "det-v1.0.0"

_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s#]+)(?:#[^)]*)?\)")
_REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:references|scripts|assets)/[A-Za-z0-9_./-]+)"
)

_KNOWN_CLI_TOOLS: tuple[str, ...] = (
    "playwright",
    "ffmpeg",
    "docker",
    "sqlite3",
    "git",
    "skillspector",
    "python",
    "python3",
    "pytest",
    "node",
    "npm",
    "npx",
    "uv",
    "pip",
    "ollama",
    "curl",
    "jq",
    "ripgrep",
    "gh",
    "kubectl",
    "terraform",
    "air_search_skills",
    "air_load_skill",
    "air_sync_skills",
)
_TOOL_HINT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(" + "|".join(re.escape(t) for t in _KNOWN_CLI_TOOLS) + r")(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

_NEGATIVE_CUE_RE = re.compile(
    r"^\s*(?:[-*+]\s*)?("
    r"(?:do\s+not|don't)\s+use\s+(?:when|for|if)\b.*"
    r"|when\s+not\s+to\s+use\b.*"
    r"|not\s+(?:intended\s+)?for\s+.*"
    r"|use\s+\S+(?:\s+\S+){0,4}\s+instead\b.*"
    r"|не\s+использовать\s+(?:для|при|когда)\b.*"
    r"|не\s+применять\s+(?:для|при|когда)\b.*"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

_DOMAIN_TAG_RULES: tuple[tuple[tuple[str, ...], re.Pattern[str]], ...] = (
    (
        ("design",),
        re.compile(
            r"\b(?:design|designer|typography|icon|icons|palette|color|colors|layout|"
            r"figma|brand|visual|motion|animation|token|tokens|aesthetic|editorial|illustration)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("ui",),
        re.compile(
            r"\b(?:ui|user\s+interface|component|components|button|buttons|form|forms|"
            r"modal|dialog|toolbar|navbar|sidebar|interface)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("ux",),
        re.compile(
            r"\b(?:ux|user\s+experience|usability|heuristic|heuristics|gestalt|"
            r"fitts|hick|wireframe|prototype|user\s+research|diary\s+study)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("frontend",),
        re.compile(
            r"\b(?:frontend|front-end|react|vue|svelte|nextjs|next\.js|html|dom|"
            r"browser|web\s+app|web\s+ui|tailwind|viewport|pointer-events)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("css",),
        re.compile(
            r"\b(?:css|tailwind|scss|sass|stylesheet|flexbox|css\s+grid)\b|@theme\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("accessibility", "a11y"),
        re.compile(
            r"\b(?:accessibility|a11y|wcag|aria|screen\s+reader|keyboard\s+nav|contrast)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("slides", "presentations"),
        re.compile(
            r"\b(?:slides?|deck|presentation|presentations|reveal\.?js|powerpoint|pptx|keynote|storytelling)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("diagram", "diagrams"),
        re.compile(
            r"\b(?:diagram|diagrams|mermaid|excalidraw|flowchart|sequence\s+diagram|er\s+diagram|svg)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("docs", "writing"),
        re.compile(
            r"\b(?:docs|documentation|readme|markdown|changelog|explanatory|technical\s+writing|copywriting|prose|humanizer)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("backend",),
        re.compile(
            r"\b(?:backend|back-end|api|fastapi|django|flask|express|rest|graphql|grpc|microservice|microservices|server)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("python",),
        re.compile(
            r"\b(?:python|python3|pytest|pydantic|asyncio|pip|uv|ruff|mypy|stdlib)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("sql", "database"),
        re.compile(
            r"\b(?:sql|sqlite|sqlite3|postgres|postgresql|mysql|database|migrations?|alembic|prisma|etl|warehouse)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("security",),
        re.compile(
            r"\b(?:security|auth|oauth|jwt|rbac|xss|csrf|ssrf|injection|vulnerability|cve|secret|secrets|skillspector|sandbox|permission)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("architecture",),
        re.compile(
            r"\b(?:architecture|architect|system\s+design|boundary|boundaries|adr|monolith|modular)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("testing", "qa"),
        re.compile(
            r"\b(?:test|tests|testing|unittest|pytest|playwright|e2e|qa|quality\s+assurance|assertion|coverage|regression|lineage)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("devops", "infra"),
        re.compile(
            r"\b(?:devops|docker|kubernetes|k8s|kubectl|terraform|ci/cd|github\s+actions|gitlab\s+ci|helm|nginx|proxy|container|containers|networking)\b",
            re.IGNORECASE,
        ),
    ),
    (
        ("meta",),
        re.compile(
            r"\b(?:skill\s+creator|skill\s+editing|agent\s+skill|air\s+skills|mcp\s+server|subagent|workflow|orchestrat\w*|prompt\s+engineering|eval|benchmark)\b",
            re.IGNORECASE,
        ),
    ),
)


class TrustTier(str, Enum):
    """4-tier trust classification for enriched metadata."""

    EXPLICIT = "explicit"
    DETERMINISTIC = "deterministic"
    INFERRED = "inferred"
    VERIFIED = "verified"


class VerificationStatus(str, Enum):
    """Verification lifecycle status of an enrichment record."""

    UNVERIFIED = "unverified"
    CANDIDATE = "candidate"
    VERIFIED = "verified"
    REJECTED = "rejected"
    STALE = "stale"


class ApplicationAuthority(str, Enum):
    """Maximum runtime authority permitted for an enrichment record."""

    RETRIEVAL_ONLY = "retrieval_only"
    RANKING_HINT = "ranking_hint"
    GATE_ENFORCED = "gate_enforced"
    POLICY_BINDING = "policy_binding"


@dataclass(frozen=True)
class SourceSpan:
    """Exact character span within a skill file."""

    file: str
    char_start: int
    char_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "char_start": self.char_start,
            "char_end": self.char_end,
        }


@dataclass(frozen=True)
class EnrichmentRecord:
    """Provenance-tracked metadata enrichment record."""

    enrichment_id: str
    skill_id: str
    source_skill_hash: str
    trust_tier: TrustTier
    extractor_version: str
    derivation_method: str
    verification_status: VerificationStatus
    application_authority: ApplicationAuthority
    field_name: str
    value: Any
    source_spans: list[SourceSpan] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)
    can_block_delivery: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "enrichment_id": self.enrichment_id,
            "skill_id": self.skill_id,
            "source_skill_hash": self.source_skill_hash,
            "trust_tier": self.trust_tier.value,
            "extractor_version": self.extractor_version,
            "derivation_method": self.derivation_method,
            "verification_status": self.verification_status.value,
            "application_authority": self.application_authority.value,
            "field_name": self.field_name,
            "value": self.value,
            "source_spans": [sp.to_dict() for sp in self.source_spans],
            "created_at": self.created_at,
            "can_block_delivery": self.can_block_delivery,
        }


@dataclass(frozen=True)
class EnrichedMetadata:
    """Aggregated non-destructive metadata enrichment result for a SkillPackage."""

    skill_id: str
    source_skill_hash: str
    extractor_version: str
    heading_aliases: list[str] = field(default_factory=list)
    reference_links: list[str] = field(default_factory=list)
    tool_hints: list[str] = field(default_factory=list)
    negative_cues: list[str] = field(default_factory=list)
    domain_tags: list[str] = field(default_factory=list)
    section_count: int = 0
    records: list[EnrichmentRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "source_skill_hash": self.source_skill_hash,
            "extractor_version": self.extractor_version,
            "heading_aliases": list(self.heading_aliases),
            "reference_links": list(self.reference_links),
            "tool_hints": list(self.tool_hints),
            "negative_cues": list(self.negative_cues),
            "domain_tags": list(self.domain_tags),
            "section_count": self.section_count,
            "records": [rec.to_dict() for rec in self.records],
        }


def _make_enrichment_id(skill_id: str, source_hash: str, field_name: str, method: str) -> str:
    raw = f"{skill_id}\x00{source_hash}\x00{field_name}\x00{method}\x00{EXTRACTOR_VERSION}"
    return "enr_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _dedup_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = item.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _iter_skill_texts(pkg: SkillPackage) -> list[tuple[str, str]]:
    """Return (relative_file, text) pairs for SKILL.md body and reference modules."""
    texts: list[tuple[str, str]] = [("SKILL.md", pkg.body)]
    by_rel: dict[str, list[str]] = {}
    for mod in pkg.modules:
        by_rel.setdefault(mod.relative_path, []).append(mod.text)
    for rel_path, chunks in by_rel.items():
        texts.append((rel_path, "\n".join(chunks)))
    return texts


def enrich_skill_deterministic(pkg: SkillPackage) -> EnrichedMetadata:
    """Deterministically extract sidecar metadata from an immutable SkillPackage.

    Never mutates the SkillPackage or upstream files on disk.
    Negative cues are emitted strictly as ``TrustTier.INFERRED`` candidates with
    ``can_block_delivery=False``.
    """
    source_hash = (
        pkg.content_hash
        if pkg.content_hash.startswith("sha256:")
        else f"sha256:{pkg.content_hash}"
    )
    body_sections = (
        list(pkg.body_sections)
        if pkg.body_sections
        else (extract_markdown_sections(pkg.body, "SKILL.md") if pkg.body.strip() else [])
    )
    section_count = len(body_sections) + len(pkg.modules)

    raw_headings: list[str] = []
    for sec in body_sections:
        if sec.heading and sec.heading != "Preamble":
            raw_headings.append(sec.heading)
    for mod in pkg.modules:
        if mod.heading:
            raw_headings.append(mod.heading)
    heading_aliases = _dedup_preserve(raw_headings)

    raw_links: list[str] = []
    link_spans: list[SourceSpan] = []
    raw_tools: list[str] = []
    tool_spans: list[SourceSpan] = []
    raw_cues: list[str] = []
    cue_spans: list[SourceSpan] = []

    for rel_file, text in _iter_skill_texts(pkg):
        if not text:
            continue

        for match in _MD_LINK_RE.finditer(text):
            target = match.group(1).strip().lstrip("./")
            if target.startswith(("references/", "scripts/", "assets/")):
                raw_links.append(target)
                link_spans.append(SourceSpan(rel_file, match.start(), match.end()))

        for match in _REL_PATH_RE.finditer(text):
            target = match.group(1).strip().rstrip(".,:;\"'`")
            raw_links.append(target)
            link_spans.append(SourceSpan(rel_file, match.start(1), match.end(1)))

        for match in _TOOL_HINT_RE.finditer(text):
            raw_tools.append(match.group(1).lower())
            tool_spans.append(SourceSpan(rel_file, match.start(1), match.end(1)))

        for match in _NEGATIVE_CUE_RE.finditer(text):
            cue = match.group(1).strip()
            if cue:
                raw_cues.append(cue)
                cue_spans.append(SourceSpan(rel_file, match.start(1), match.end(1)))

    reference_links = _dedup_preserve(raw_links)
    tool_hints = _dedup_preserve(raw_tools)
    negative_cues = _dedup_preserve(raw_cues)

    primary_signal_text = "\n".join(
        [
            pkg.skill_id,
            pkg.skill_id.replace("-", " ").replace("_", " "),
            pkg.name,
            pkg.description,
        ]
    )
    raw_domain_tags: list[str] = []
    for tags, pattern in _DOMAIN_TAG_RULES:
        if pattern.search(primary_signal_text):
            raw_domain_tags.extend(tags)
    if not raw_domain_tags:
        fallback_signal_text = "\n".join([" ".join(tool_hints), " ".join(heading_aliases)])
        for tags, pattern in _DOMAIN_TAG_RULES:
            if pattern.search(fallback_signal_text):
                raw_domain_tags.extend(tags)
    domain_tags = _dedup_preserve(raw_domain_tags)

    records: list[EnrichmentRecord] = [
        EnrichmentRecord(
            enrichment_id=_make_enrichment_id(pkg.skill_id, source_hash, "heading_aliases", "h1_h3_headings"),
            skill_id=pkg.skill_id,
            source_skill_hash=source_hash,
            trust_tier=TrustTier.DETERMINISTIC,
            extractor_version=EXTRACTOR_VERSION,
            derivation_method="h1_h3_headings",
            verification_status=VerificationStatus.UNVERIFIED,
            application_authority=ApplicationAuthority.RETRIEVAL_ONLY,
            field_name="heading_aliases",
            value=heading_aliases,
            source_spans=[],
            can_block_delivery=False,
        ),
        EnrichmentRecord(
            enrichment_id=_make_enrichment_id(pkg.skill_id, source_hash, "reference_links", "markdown_ast_links"),
            skill_id=pkg.skill_id,
            source_skill_hash=source_hash,
            trust_tier=TrustTier.DETERMINISTIC,
            extractor_version=EXTRACTOR_VERSION,
            derivation_method="markdown_ast_links",
            verification_status=VerificationStatus.UNVERIFIED,
            application_authority=ApplicationAuthority.RETRIEVAL_ONLY,
            field_name="reference_links",
            value=reference_links,
            source_spans=link_spans,
            can_block_delivery=False,
        ),
        EnrichmentRecord(
            enrichment_id=_make_enrichment_id(pkg.skill_id, source_hash, "tool_hints", "cli_token_scan"),
            skill_id=pkg.skill_id,
            source_skill_hash=source_hash,
            trust_tier=TrustTier.DETERMINISTIC,
            extractor_version=EXTRACTOR_VERSION,
            derivation_method="cli_token_scan",
            verification_status=VerificationStatus.UNVERIFIED,
            application_authority=ApplicationAuthority.RANKING_HINT,
            field_name="tool_hints",
            value=tool_hints,
            source_spans=tool_spans,
            can_block_delivery=False,
        ),
        EnrichmentRecord(
            enrichment_id=_make_enrichment_id(pkg.skill_id, source_hash, "section_count", "h1_h3_chunker"),
            skill_id=pkg.skill_id,
            source_skill_hash=source_hash,
            trust_tier=TrustTier.DETERMINISTIC,
            extractor_version=EXTRACTOR_VERSION,
            derivation_method="h1_h3_chunker",
            verification_status=VerificationStatus.UNVERIFIED,
            application_authority=ApplicationAuthority.RETRIEVAL_ONLY,
            field_name="section_count",
            value=section_count,
            source_spans=[],
            can_block_delivery=False,
        ),
        EnrichmentRecord(
            enrichment_id=_make_enrichment_id(pkg.skill_id, source_hash, "domain_tags", "lexical_domain_rules"),
            skill_id=pkg.skill_id,
            source_skill_hash=source_hash,
            trust_tier=TrustTier.DETERMINISTIC,
            extractor_version=EXTRACTOR_VERSION,
            derivation_method="lexical_domain_rules",
            verification_status=VerificationStatus.UNVERIFIED,
            application_authority=ApplicationAuthority.RANKING_HINT,
            field_name="domain_tags",
            value=domain_tags,
            source_spans=[],
            can_block_delivery=False,
        ),
    ]

    if negative_cues:
        records.append(
            EnrichmentRecord(
                enrichment_id=_make_enrichment_id(pkg.skill_id, source_hash, "exclusions", "negative_cue_regex"),
                skill_id=pkg.skill_id,
                source_skill_hash=source_hash,
                trust_tier=TrustTier.INFERRED,
                extractor_version=EXTRACTOR_VERSION,
                derivation_method="negative_cue_regex",
                verification_status=VerificationStatus.CANDIDATE,
                application_authority=ApplicationAuthority.RANKING_HINT,
                field_name="exclusions",
                value=negative_cues,
                source_spans=cue_spans,
                can_block_delivery=False,
            )
        )

    return EnrichedMetadata(
        skill_id=pkg.skill_id,
        source_skill_hash=source_hash,
        extractor_version=EXTRACTOR_VERSION,
        heading_aliases=heading_aliases,
        reference_links=reference_links,
        tool_hints=tool_hints,
        negative_cues=negative_cues,
        domain_tags=domain_tags,
        section_count=section_count,
        records=records,
    )
