"""AIRCore orchestrator: unified entrypoint for sync, routing, loading, session recovery, and tracing."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from .adapters.base import NativeAuthorityConflictError, NativeAuthorityGuard, NativeGuardResult
from .embeddings import OllamaEmbedClient
from .enrichment import enrich_skill_deterministic
from .indexer import SearchCandidate, SearchResult, SkillIndex, SyncReport, _extract_domain_tags
from .loader import LoadedSkill, LoadResult, SelectiveLoader
from .models import (
    AgentProfile,
    PolicyModality,
    PolicyRule,
    PolicySourceType,
    Scope,
    SelectionOutcome,
    SkillPackage,
    SkillState,
    TraceStage,
    utc_now_iso,
)
from .parser import compute_dir_hash, extract_markdown_sections, parse_yaml_frontmatter
from .policy_engine import (
    PolicyEngine,
    PolicyEvaluationResult,
    SchemaV1PolicyRule,
    Vocabulary,
)
from .registry import SecurityGateError, SkillNotFoundError, SkillsRegistry
from .selection_gate import SelectionDecision, SelectionGate
from .session import (
    RecoveryPlan,
    SessionIdentityError,
    SessionState,
    SessionStateStore,
    TraceLogger,
    validate_session_id,
)
from .trust import TrustAssessment, TrustPolicyEngine, TrustProfileKind


_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class StaleResolutionError(ValueError):
    """Raised when a skill's effective version or content_hash changed between search and load."""


class BlockedResolutionError(PermissionError):
    """Raised when direct load_skill() is blocked by policy, dependency, or conflict invariants."""

    def __init__(
        self,
        message: str,
        *,
        escalation_skill: str = "instruction-conflict-resolution",
        policy_blocks: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.escalation_skill = escalation_skill
        self.policy_blocks = list(policy_blocks or [])


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _bump_patch_version(version: str) -> str:
    """Increment the patch component of a semver string, or append '.1'."""
    cleaned = version.strip()
    if not cleaned:
        return "0.1.1"
    match = _SEMVER_RE.fullmatch(cleaned)
    if match:
        major, minor, patch = match.groups()
        return f"{major}.{minor}.{int(patch) + 1}"
    return f"{cleaned}.1"


@dataclass(frozen=True)
class DirSyncSummary:
    """Summary of a lazy mtime/hash source-directory synchronization."""

    checked_dirs: int = 0
    unchanged: int = 0
    updated_active: list[str] = field(default_factory=list)
    new_staged: list[str] = field(default_factory=list)
    new_activated: list[str] = field(default_factory=list)
    missing_sources: list[str] = field(default_factory=list)
    staled_missing: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    skipped_by_throttle: bool = False
    index_sync: SyncReport | None = None
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_dirs": self.checked_dirs,
            "unchanged": self.unchanged,
            "updated_active": list(self.updated_active),
            "new_staged": list(self.new_staged),
            "new_activated": list(self.new_activated),
            "missing_sources": list(self.missing_sources),
            "staled_missing": list(self.staled_missing),
            "errors": list(self.errors),
            "skipped_by_throttle": self.skipped_by_throttle,
            "index_sync": (
                {
                    "indexed": self.index_sync.indexed,
                    "updated": self.index_sync.updated,
                    "removed": self.index_sync.removed,
                    "reembedded": self.index_sync.reembedded,
                    "embedding_status": self.index_sync.embedding_status,
                    "embedding_model": self.index_sync.embedding_model,
                    "index_revision": self.index_sync.index_revision,
                    "error_detail": self.index_sync.error_detail,
                }
                if self.index_sync is not None
                else None
            ),
            "elapsed_ms": round(self.elapsed_ms, 2),
        }


def _compute_delivery_fingerprint(
    *,
    session_id: str,
    generation: int,
    selected_skill_hashes: Mapping[str, str],
    applied_overlay_ids: Sequence[str],
    policy_evaluation_summary: Mapping[str, Any],
) -> str:
    """Compute a deterministic SHA-256 fingerprint for a DeliveryPlan."""
    payload = {
        "session_id": str(session_id),
        "generation": int(generation),
        "selected_skill_hashes": {
            str(k): str(selected_skill_hashes[k]) for k in sorted(selected_skill_hashes)
        },
        "applied_overlay_ids": sorted({str(oid) for oid in applied_overlay_ids if str(oid)}),
        "policy_evaluation_summary": dict(policy_evaluation_summary),
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DeliveryPlan:
    """Verifiable, deterministic delivery manifest for a runtime turn."""

    plan_id: str
    delivery_fingerprint: str
    session_id: str
    generation: int
    selected_skill_hashes: dict[str, str] = field(default_factory=dict)
    applied_overlay_ids: list[str] = field(default_factory=list)
    policy_evaluation_summary: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)

    @classmethod
    def build(
        cls,
        *,
        session_id: str,
        generation: int,
        selected_skill_hashes: Mapping[str, str],
        applied_overlay_ids: Sequence[str],
        policy_evaluation_summary: Mapping[str, Any],
        created_at: str | None = None,
    ) -> DeliveryPlan:
        """Construct a DeliveryPlan with deterministic plan_id and SHA-256 fingerprint."""
        norm_hashes = {
            str(k): str(selected_skill_hashes[k]) for k in sorted(selected_skill_hashes)
        }
        norm_overlays = sorted({str(oid) for oid in applied_overlay_ids if str(oid)})
        norm_summary = dict(policy_evaluation_summary)
        fp = _compute_delivery_fingerprint(
            session_id=session_id,
            generation=generation,
            selected_skill_hashes=norm_hashes,
            applied_overlay_ids=norm_overlays,
            policy_evaluation_summary=norm_summary,
        )
        return cls(
            plan_id=f"dp_{fp[:16]}",
            delivery_fingerprint=fp,
            session_id=str(session_id),
            generation=int(generation),
            selected_skill_hashes=norm_hashes,
            applied_overlay_ids=norm_overlays,
            policy_evaluation_summary=norm_summary,
            created_at=created_at or utc_now_iso(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "delivery_fingerprint": self.delivery_fingerprint,
            "session_id": self.session_id,
            "generation": self.generation,
            "selected_skill_hashes": dict(self.selected_skill_hashes),
            "applied_overlay_ids": list(self.applied_overlay_ids),
            "policy_evaluation_summary": dict(self.policy_evaluation_summary),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RuntimeTurnResult:
    """Complete result of an AIRCore.route_and_load() turn."""

    session_id: str
    generation: int
    query: str
    outcome: SelectionOutcome
    decision: SelectionDecision
    load_result: LoadResult | None
    loaded_skills: list[LoadedSkill] = field(default_factory=list)
    char_savings: dict[str, Any] = field(default_factory=dict)
    trace_ids: list[str] = field(default_factory=list)
    degraded_mode: bool = False
    search_status: str = "ok"
    index_revision: int = 0
    dry_run: bool = False
    delivery_plan: DeliveryPlan | None = None

    def to_dict(self, include_bodies: bool = True) -> dict[str, Any]:
        skills_payload: list[dict[str, Any]] = []
        for sk in self.loaded_skills:
            item: dict[str, Any] = {
                "skill_id": sk.skill_id,
                "version": sk.version,
                "content_hash": sk.content_hash,
                "name": sk.name,
                "description": sk.description,
                "loaded_modules": [
                    {
                        "relative_path": m.relative_path,
                        "heading": m.heading,
                        "byte_size": m.byte_size,
                        "content_hash": m.content_hash,
                        **({"text": m.text} if include_bodies else {}),
                    }
                    for m in sk.loaded_modules
                ],
                "skipped_modules_count": sk.skipped_modules_count,
                "loaded_chars": sk.loaded_chars,
                "full_skill_chars": sk.full_skill_chars,
                "saved_chars": sk.saved_chars,
                "reduction_pct": round(sk.reduction_pct, 2),
                "loaded_sha256": sk.loaded_sha256,
            }
            if include_bodies:
                item["body"] = sk.body
            skills_payload.append(item)

        return {
            "session_id": self.session_id,
            "generation": self.generation,
            "outcome": self.outcome.value,
            "primary": (
                {
                    "skill_id": self.decision.primary.skill_id,
                    "version": self.decision.primary.version,
                    "score": round(self.decision.primary.score, 6),
                    "dense_score": (
                        round(self.decision.primary.dense_score, 6)
                        if self.decision.primary.dense_score is not None
                        else None
                    ),
                    "lexical_rank": self.decision.primary.lexical_rank,
                    "dense_rank": self.decision.primary.dense_rank,
                }
                if self.decision.primary is not None
                else None
            ),
            "supporting": [
                {
                    "skill_id": s.skill_id,
                    "version": s.version,
                    "score": round(s.score, 6),
                    "dense_score": (
                        round(s.dense_score, 6) if s.dense_score is not None else None
                    ),
                    "lexical_rank": s.lexical_rank,
                    "dense_rank": s.dense_rank,
                }
                for s in self.decision.supporting
            ],
            "loaded_skills": skills_payload,
            "char_savings": dict(self.char_savings),
            "trace_ids": list(self.trace_ids),
            "degraded_mode": self.degraded_mode,
            "search_status": self.search_status,
            "index_revision": self.index_revision,
            "dry_run": self.dry_run,
            "policy_blocks": list(self.decision.policy_blocks),
            "rejection_reasons": list(self.decision.rejection_reasons),
            "suppressed_duplicates": list(self.decision.suppressed_duplicates),
            "escalation_skill": self.decision.escalation_skill,
            "escalation_reason": self.decision.escalation_reason,
            "delivery_plan": (
                self.delivery_plan.to_dict() if self.delivery_plan is not None else None
            ),
        }


class AIRCore:
    """Cohesive AIR Runtime orchestrator owning registry, index, gate, loader, session, and trace."""

    def __init__(
        self,
        workspace_dir: Path | str,
        ollama_url: str = "http://127.0.0.1:11434",
        ollama_model: str = "bge-m3:latest",
        use_embeddings: bool = True,
        policies: Sequence[PolicyRule] = (),
        abstain_threshold: float | None = None,
        source_skills_dir: Path | str | None = None,
        source_skills_dirs: Sequence[Path | str] | None = None,
        auto_sync_interval_sec: float = 5.0,
        run_security_scan: bool = False,
        require_security_scan: bool = False,
        native_sources: Mapping[str, str] | Sequence[str] = (),
        trust_profile: TrustProfileKind | str = TrustProfileKind.TRUSTED_LOCAL,
        embed_modules: bool | None = None,
        vocabulary: Vocabulary | None = None,
        policy_engine: PolicyEngine | None = None,
        shared_policies_dir: Path | str | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.ollama_url = ollama_url
        self.ollama_model = ollama_model
        self.use_embeddings = bool(use_embeddings)

        resolved_dirs: list[Path] = []
        seen_dirs: set[Path] = set()
        raw_dirs: list[Path | str] = []
        if source_skills_dirs:
            raw_dirs.extend(source_skills_dirs)
        if source_skills_dir is not None:
            raw_dirs.append(source_skills_dir)
        cfg_embed_modules = False
        roots_cfg_path = self.workspace_dir / "source_roots.json"
        if roots_cfg_path.is_file():
            try:
                cfg_data = json.loads(roots_cfg_path.read_text(encoding="utf-8"))
                cfg_dirs = cfg_data.get("source_dirs", []) if isinstance(cfg_data, dict) else []
                if isinstance(cfg_dirs, list):
                    for cfg_item in cfg_dirs:
                        if isinstance(cfg_item, str) and cfg_item.strip():
                            raw_dirs.append(cfg_item.strip())
                if isinstance(cfg_data, dict) and "embed_modules" in cfg_data:
                    cfg_embed_modules = bool(cfg_data.get("embed_modules"))
            except (OSError, ValueError):
                pass
        for item in raw_dirs:
            p = Path(item).resolve()
            if p not in seen_dirs:
                seen_dirs.add(p)
                resolved_dirs.append(p)

        self.source_skills_dirs: list[Path] = resolved_dirs
        self.source_skills_dir: Path | None = resolved_dirs[0] if resolved_dirs else None
        self.embed_modules: bool = (
            cfg_embed_modules if embed_modules is None else bool(embed_modules)
        )
        self.auto_sync_interval_sec = float(auto_sync_interval_sec)
        self.run_security_scan = bool(run_security_scan)
        self.require_security_scan = bool(require_security_scan)
        self.native_sources = native_sources
        self.trust_profile = (
            trust_profile
            if isinstance(trust_profile, TrustProfileKind)
            else TrustProfileKind(str(trust_profile))
        )
        self.trust_engine = TrustPolicyEngine()
        self._last_source_scan_ts: float | None = None
        self._dir_stat_cache: dict[str, tuple[tuple[str, int, int], ...]] = {}
        self._known_source_skills: set[str] = set()

        self.embed_client = OllamaEmbedClient(base_url=ollama_url, model=ollama_model)
        self.registry = SkillsRegistry(
            self.workspace_dir,
            require_security_scan=self.require_security_scan,
        )
        self.index = SkillIndex(self.workspace_dir / "index.sqlite", embed_client=self.embed_client)
        self.gate = (
            SelectionGate(abstain_threshold=abstain_threshold)
            if abstain_threshold is not None
            else SelectionGate()
        )
        self.loader = SelectiveLoader(
            self.registry,
            embed_client=self.embed_client if self.use_embeddings else None,
            index=self.index,
        )
        self.authority_guard = NativeAuthorityGuard()
        self.session_store = SessionStateStore(self.workspace_dir / "sessions")
        self.trace_logger = TraceLogger(self.workspace_dir / "trace.jsonl")
        self.policies: list[PolicyRule] = list(policies)
        self.policy_engine: PolicyEngine = policy_engine or PolicyEngine(vocabulary=vocabulary)
        if shared_policies_dir is not None:
            self.shared_policies_dir: Path | None = Path(shared_policies_dir).resolve()
        else:
            default_shared = self.workspace_dir.parent / "shared"
            self.shared_policies_dir = default_shared.resolve() if default_shared.is_dir() else None

    def load_schema_v1_policies(
        self,
        policies_dir: Path | str | None = None,
    ) -> list[SchemaV1PolicyRule]:
        """Load and compile Schema v1 JSON policy rules from `<workspace_dir>/policies/*.json`."""
        target_dir = (
            Path(policies_dir).resolve()
            if policies_dir is not None
            else (self.workspace_dir / "policies")
        )
        if not target_dir.exists() or not target_dir.is_dir():
            return []

        rules: list[SchemaV1PolicyRule] = []
        for path in sorted(target_dir.glob("*.json"), key=lambda p: p.name):
            raw_data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw_data, list):
                raw_items = raw_data
            elif isinstance(raw_data, dict) and isinstance(raw_data.get("rules"), list):
                raw_items = raw_data["rules"]
            elif isinstance(raw_data, dict):
                raw_items = [raw_data]
            else:
                raise ValueError(f"Invalid policy JSON structure in {path}")

            for item in raw_items:
                if not isinstance(item, dict):
                    raise ValueError(f"Policy rule entry in {path} must be a JSON object")
                rule = SchemaV1PolicyRule(
                    rule_id=str(item["rule_id"]),
                    scope=item["scope"],
                    scope_target=item.get("scope_target"),
                    modality=item["modality"],
                    operation=str(item["operation"]),
                    capability=item.get("capability"),
                    applies_if_ir=dict(item.get("applies_if_ir") or {}),
                    applies_if_cel=item.get("applies_if_cel"),
                    source_revision=str(item.get("source_revision") or "rev-1"),
                    reason=str(item.get("reason") or ""),
                    host_authority_required=bool(item.get("host_authority_required", False)),
                    target_candidate=item.get("target_candidate"),
                )
                rules.append(self.policy_engine.compile_rule(rule))
        return rules

    def build_capability_registry(
        self,
        extra_capabilities: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, list[str]]:
        """Build capability -> [impl_id, ...] from active skills and optional direct tools."""
        registry_map: dict[str, list[str]] = {}

        def _add_cap(cap_key: str, impl_id: str) -> None:
            cleaned = cap_key.strip()
            if not cleaned or not impl_id:
                return
            variants = [cleaned]
            low = cleaned.lower()
            if low not in variants:
                variants.append(low)
            snake = re.sub(r"[\s-]+", "_", low)
            if snake not in variants:
                variants.append(snake)
            for key in variants:
                bucket = registry_map.setdefault(key, [])
                if impl_id not in bucket:
                    bucket.append(impl_id)

        active_skills = sorted(
            (
                sk
                for sk in self.registry.list_skills(include_archived=False)
                if sk.state == SkillState.ACTIVE
            ),
            key=lambda s: s.skill_id,
        )
        for pkg in active_skills:
            if bool(pkg.provenance.get("overlay_disabled", False)):
                continue
            for tag in _extract_domain_tags(pkg):
                _add_cap(tag, pkg.skill_id)
            enriched = enrich_skill_deterministic(pkg)
            for hint in enriched.tool_hints:
                _add_cap(hint, pkg.skill_id)
            for alias in enriched.heading_aliases:
                _add_cap(alias, pkg.skill_id)

        if extra_capabilities:
            for cap, impls in extra_capabilities.items():
                cap_str = str(cap).strip()
                if not cap_str:
                    continue
                bucket = registry_map.setdefault(cap_str, [])
                for impl_id in impls:
                    impl_str = str(impl_id).strip()
                    if impl_str and impl_str not in bucket:
                        bucket.append(impl_str)

        return registry_map

    def evaluate_policies(
        self,
        facts: Mapping[str, Any],
        *,
        rules: Sequence[SchemaV1PolicyRule] | None = None,
        extra_capabilities: Mapping[str, Sequence[str]] | None = None,
        host_authorized: bool = True,
        evidence_ids: Mapping[str, str] | None = None,
    ) -> PolicyEvaluationResult:
        """Evaluate Schema v1 policies against typed facts and active capability registry."""
        active_rules = list(rules) if rules is not None else self.load_schema_v1_policies()
        cap_registry = self.build_capability_registry(extra_capabilities=extra_capabilities)
        return self.policy_engine.evaluate(
            active_rules,
            facts,
            capability_registry=cap_registry,
            host_authorized=host_authorized,
            evidence_ids=evidence_ids,
        )

    def verify_delivery_plan(
        self,
        plan: DeliveryPlan,
        *,
        project_id: str | None = None,
        profile_id: str | None = None,
        scope_chain: Sequence[Scope | str] = (Scope.GLOBAL, Scope.PROJECT, Scope.AGENT),
    ) -> tuple[bool, str]:
        """Verify a DeliveryPlan's SHA-256 fingerprint and active registry hashes + overlays."""
        expected_fp = _compute_delivery_fingerprint(
            session_id=plan.session_id,
            generation=plan.generation,
            selected_skill_hashes=plan.selected_skill_hashes,
            applied_overlay_ids=plan.applied_overlay_ids,
            policy_evaluation_summary=plan.policy_evaluation_summary,
        )
        if plan.delivery_fingerprint != expected_fp:
            return False, "delivery_fingerprint_mismatch"

        current_overlays: list[str] = []
        for skill_id, expected_hash in plan.selected_skill_hashes.items():
            try:
                pkg = self.registry.get_effective_skill(
                    skill_id,
                    scope_chain=scope_chain,
                    active_only=True,
                    project_id=project_id,
                    profile_id=profile_id,
                )
            except SkillNotFoundError:
                return False, f"skill_not_active_or_missing:{skill_id}"

            if bool(pkg.provenance.get("overlay_disabled", False)):
                return False, f"skill_disabled_by_overlay:{skill_id}"
            if pkg.content_hash != expected_hash:
                return (
                    False,
                    f"skill_hash_mismatch:{skill_id}:expected={expected_hash}:actual={pkg.content_hash}",
                )
            for oid in pkg.provenance.get("applied_overlays", []):
                if oid not in current_overlays:
                    current_overlays.append(str(oid))

        if sorted(set(current_overlays)) != sorted(set(plan.applied_overlay_ids)):
            return (
                False,
                f"overlay_mismatch:expected={sorted(set(plan.applied_overlay_ids))}:actual={sorted(set(current_overlays))}",
            )
        return True, "ok"

    def sync(
        self,
        use_embeddings: bool | None = None,
        embed_modules: bool | None = None,
    ) -> SyncReport:
        """Incrementally synchronize the search index from SkillsRegistry."""
        embed_flag = self.use_embeddings if use_embeddings is None else bool(use_embeddings)
        mod_embed_flag = self.embed_modules if embed_modules is None else bool(embed_modules)
        return self.index.sync_from_registry(
            self.registry,
            use_embeddings=embed_flag,
            embed_modules=mod_embed_flag,
        )

    @staticmethod
    def _stat_skill_dir(skill_dir: Path) -> tuple[tuple[str, int, int], ...]:
        """Compute deterministic sorted per-file manifest (rel_path, st_size, st_mtime_ns)."""
        entries: list[tuple[str, int, int]] = []

        skill_md = skill_dir / "SKILL.md"
        if skill_md.is_file():
            st = skill_md.stat()
            entries.append(("SKILL.md", st.st_size, st.st_mtime_ns))

        for sub_name in ("references", "scripts", "assets"):
            sub_dir = skill_dir / sub_name
            if sub_dir.is_dir():
                for item in sub_dir.rglob("*"):
                    if item.is_file():
                        st = item.stat()
                        entries.append(
                            (item.relative_to(skill_dir).as_posix(), st.st_size, st.st_mtime_ns)
                        )

        return tuple(sorted(entries))

    def _next_available_patch_version(self, skill_id: str, base_version: str) -> str:
        candidate = _bump_patch_version(base_version)
        while True:
            try:
                self.registry.get_skill(skill_id, version=candidate, active_only=False)
                candidate = _bump_patch_version(candidate)
            except SkillNotFoundError:
                return candidate

    def sync_from_source_dir(
        self,
        source_dir: Path | str | None = None,
        *,
        skill_id: str | None = None,
        trust_new: bool = False,
        force: bool = False,
        dry_run: bool = False,
        use_embeddings: bool | None = None,
        embed_modules: bool | None = None,
        run_security_scan: bool | None = None,
    ) -> DirSyncSummary:
        """Lazily scan configured source skills directories and sync changed/new skills."""
        t0 = time.perf_counter()
        if source_dir is not None:
            target_roots = [Path(source_dir).resolve()]
        else:
            target_roots = list(self.source_skills_dirs)

        if not target_roots:
            return DirSyncSummary(elapsed_ms=(time.perf_counter() - t0) * 1000.0)

        now_mono = time.monotonic()
        if (
            not force
            and not skill_id
            and self._last_source_scan_ts is not None
            and (now_mono - self._last_source_scan_ts) < self.auto_sync_interval_sec
        ):
            return DirSyncSummary(
                skipped_by_throttle=True,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        valid_roots: list[Path] = []
        missing_roots: list[Path] = []
        errors: list[dict[str, str]] = []
        for r in target_roots:
            if r.exists() and r.is_dir():
                valid_roots.append(r)
            else:
                missing_roots.append(r)
                errors.append({"root": str(r), "error": f"missing_root:{r}"})

        effective_scan = (
            (self.run_security_scan or self.require_security_scan)
            if run_security_scan is None
            else (bool(run_security_scan) or self.require_security_scan)
        )

        # Scan all configured roots first to collect skill_id -> list[Path]
        by_skill_id: dict[str, list[Path]] = {}
        for target_root in valid_roots:
            for entry in sorted(target_root.iterdir(), key=lambda p: p.name):
                if entry.is_dir() and not entry.name.startswith(".") and (entry / "SKILL.md").is_file():
                    try:
                        fm, _ = parse_yaml_frontmatter((entry / "SKILL.md").read_text(encoding="utf-8"))
                        sid = str(fm.get("skill_id") or fm.get("name") or entry.name).strip() or entry.name
                    except Exception as exc:
                        errors.append({"skill_dir": str(entry), "error": str(exc)})
                        continue
                    by_skill_id.setdefault(sid, []).append(entry)

        checked_dirs = 0
        unchanged = 0
        updated_active: list[str] = []
        new_staged: list[str] = []
        new_activated: list[str] = []
        missing_sources: list[str] = []
        staled_missing: list[str] = []

        def _import_with_fail_closed_stage(
            skill_dir: Path,
            sid: str,
            version: str | None = None,
            activate: bool = True,
        ) -> bool:
            """Import and optionally activate; on security scan failure stage without activating."""
            try:
                self.registry.import_skill(
                    skill_dir,
                    skill_id=sid,
                    version=version,
                    run_security_scan=effective_scan,
                    require_security_scan=effective_scan,
                    activate=activate,
                    dry_run=dry_run,
                )
                return True
            except SecurityGateError as exc:
                if activate and not dry_run:
                    self.registry.import_skill(
                        skill_dir,
                        skill_id=sid,
                        version=version,
                        run_security_scan=False,
                        require_security_scan=False,
                        activate=False,
                        dry_run=False,
                    )
                    new_staged.append(sid)
                errors.append(
                    {
                        "skill_dir": str(skill_dir),
                        "skill_id": sid,
                        "error": f"security_scan_failed:{exc}",
                    }
                )
                return False

        for sid, paths in by_skill_id.items():
            if skill_id and sid != skill_id and not any(p.name == skill_id for p in paths):
                continue

            if len(paths) > 1:
                try:
                    hashes = {compute_dir_hash(p)[0] for p in paths}
                except Exception as exc:
                    checked_dirs += len(paths)
                    errors.append({"skill_id": sid, "skill_dir": ", ".join(str(p) for p in paths), "error": str(exc)})
                    continue
                if len(hashes) > 1:
                    checked_dirs += len(paths)
                    paths_str = ", ".join(str(p) for p in paths)
                    errors.append(
                        {
                            "skill_id": sid,
                            "skill_dir": paths_str,
                            "error": f"duplicate_root_conflict:{sid}:{paths_str}",
                        }
                    )
                    continue

            skill_dir = paths[0]
            cache_key = str(skill_dir.resolve())
            try:
                stat_fp = self._stat_skill_dir(skill_dir)
                if not force and self._dir_stat_cache.get(cache_key) == stat_fp:
                    checked_dirs += 1
                    unchanged += 1
                    continue

                checked_dirs += 1
                content_hash, _ = compute_dir_hash(skill_dir)

                try:
                    existing_pkg = self.registry.get_skill(sid, active_only=False)
                except SkillNotFoundError:
                    existing_pkg = None

                if existing_pkg is not None:
                    if existing_pkg.content_hash == content_hash:
                        if existing_pkg.source_uri != str(skill_dir) and not dry_run:
                            self.registry.update_source_uri(
                                sid,
                                existing_pkg.version,
                                str(skill_dir),
                            )
                        unchanged += 1
                    elif existing_pkg.state == SkillState.ACTIVE:
                        if self.registry.is_rolled_back_hash(sid, content_hash):
                            # Protect explicit rollback: do not overwrite with rolled-back disk hash
                            unchanged += 1
                        else:
                            next_ver = self._next_available_patch_version(sid, existing_pkg.version)
                            assessment = TrustAssessment(
                                provenance_verified=bool(existing_pkg.provenance),
                                mutation_authority=(
                                    "owner_local"
                                    if self.trust_profile == TrustProfileKind.TRUSTED_LOCAL
                                    else "proposal_only"
                                ),
                                security_status="unscanned",
                                functional_validity="unverified",
                            )
                            can_auto, _ = self.trust_engine.can_auto_activate(
                                self.trust_profile,
                                assessment,
                                is_new_skill=False,
                            )
                            if can_auto:
                                if _import_with_fail_closed_stage(skill_dir, sid, version=next_ver, activate=True):
                                    updated_active.append(sid)
                            else:
                                self.registry.import_skill(
                                    skill_dir,
                                    skill_id=sid,
                                    version=next_ver,
                                    run_security_scan=effective_scan,
                                    require_security_scan=False,
                                    activate=False,
                                    dry_run=dry_run,
                                )
                                new_staged.append(sid)
                    else:
                        # Respect non-active lifecycle states (staged/stale/archived)
                        unchanged += 1
                else:
                    if trust_new and self.trust_profile == TrustProfileKind.TRUSTED_LOCAL:
                        if _import_with_fail_closed_stage(skill_dir, sid, activate=True):
                            new_activated.append(sid)
                    else:
                        self.registry.import_skill(
                            skill_dir,
                            skill_id=sid,
                            run_security_scan=effective_scan,
                            require_security_scan=False,
                            activate=False,
                            dry_run=dry_run,
                        )
                        new_staged.append(sid)

                if not dry_run:
                    self._dir_stat_cache[cache_key] = stat_fp
            except Exception as exc:
                checked_dirs += 1
                errors.append({"skill_dir": str(skill_dir), "error": str(exc)})

        if not skill_id and not missing_roots:
            for active_pkg in self.registry.list_skills(include_archived=False):
                if active_pkg.state != SkillState.ACTIVE:
                    continue
                if active_pkg.skill_id in by_skill_id:
                    continue
                in_scanned_root = False
                if active_pkg.source_uri:
                    try:
                        src_resolved = Path(active_pkg.source_uri).resolve()
                        in_scanned_root = any(
                            src_resolved == root or root in src_resolved.parents
                            for root in target_roots
                        )
                    except OSError:
                        in_scanned_root = False
                if in_scanned_root or (
                    source_dir is None and active_pkg.skill_id in self._known_source_skills
                ):
                    missing_sources.append(active_pkg.skill_id)
                    if active_pkg.pinned:
                        errors.append(
                            {
                                "skill_id": active_pkg.skill_id,
                                "error": f"pinned_missing:{active_pkg.skill_id}",
                            }
                        )
                    else:
                        if not dry_run:
                            self.registry.set_lifecycle_state(
                                active_pkg.skill_id,
                                SkillState.STALE,
                                reason="source_dir_missing",
                                actor="auto_sync",
                            )
                        staled_missing.append(active_pkg.skill_id)

        if not dry_run and not skill_id:
            self._known_source_skills.update(by_skill_id.keys())
            self._last_source_scan_ts = time.monotonic()

        index_sync: SyncReport | None = None
        if (updated_active or new_activated or staled_missing) and not dry_run:
            index_sync = self.sync(
                use_embeddings=use_embeddings,
                embed_modules=embed_modules,
            )

        return DirSyncSummary(
            checked_dirs=checked_dirs,
            unchanged=unchanged,
            updated_active=updated_active,
            new_staged=new_staged,
            new_activated=new_activated,
            missing_sources=sorted(missing_sources),
            staled_missing=sorted(staled_missing),
            errors=errors,
            skipped_by_throttle=False,
            index_sync=index_sync,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def search(
        self,
        query: str,
        top_k: int = 10,
        profile: AgentProfile | None = None,
        policies: Sequence[PolicyRule] | None = None,
        allow_fts_fallback: bool = True,
        use_embeddings: bool | None = None,
        sync_if_needed: bool = True,
        enable_module_retrieval: bool | None = None,
    ) -> tuple[SearchResult, SelectionDecision]:
        """Sync index if needed, search full-body index, and evaluate SelectionGate."""
        embed_flag = self.use_embeddings if use_embeddings is None else bool(use_embeddings)
        if sync_if_needed:
            self.index.sync_from_registry(
                self.registry,
                use_embeddings=embed_flag,
                embed_modules=self.embed_modules,
            )
        mod_retrieval_flag = (
            self.index.has_any_module_vectors()
            if enable_module_retrieval is None
            else bool(enable_module_retrieval)
        )
        search_result = self.index.search(
            query=query,
            top_k=top_k,
            profile=profile,
            use_embeddings=embed_flag,
            allow_fts_fallback=allow_fts_fallback,
            enable_module_retrieval=mod_retrieval_flag,
        )
        enriched_candidates: list[SearchCandidate] = []
        for cand in search_result.candidates:
            pkg: SkillPackage | None = None
            try:
                pkg = self.registry.get_effective_skill(
                    cand.skill_id, version=cand.version, active_only=False
                )
            except SkillNotFoundError:
                pkg = None
            explicit_tags = _extract_domain_tags(pkg) if pkg is not None else []
            det_tags: list[str] = []
            enriched_dict = self.registry.get_enriched_metadata(cand.skill_id, cand.version)
            if isinstance(enriched_dict, dict) and isinstance(enriched_dict.get("domain_tags"), list):
                det_tags = [str(t) for t in enriched_dict["domain_tags"]]
            elif pkg is not None:
                det_tags = enrich_skill_deterministic(pkg).domain_tags
            merged_tags: list[str] = []
            seen_tags: set[str] = set()
            for tag in (*cand.domain_tags, *explicit_tags, *det_tags):
                cleaned = str(tag).strip()
                if cleaned and cleaned.lower() not in seen_tags:
                    seen_tags.add(cleaned.lower())
                    merged_tags.append(cleaned)
            enriched_candidates.append(replace(cand, domain_tags=merged_tags))
        search_result = replace(search_result, candidates=enriched_candidates)
        active_policies = self.policies if policies is None else list(policies)
        decision = self.gate.select(
            search_result=search_result,
            policies=active_policies,
            profile=profile,
            registry=self.registry,
        )
        return search_result, decision

    def fork_subagent_session(
        self,
        parent_session_id: str,
        child_session_id: str,
        *,
        inherit_directives: bool = True,
        inherit_loaded_skills: bool = False,
        allowed_scopes: Sequence[Scope | str] | None = None,
        project_id: str | None = None,
        profile_id: str | None = None,
    ) -> SessionState:
        """Fork an isolated child session from a parent session with explicit inheritance rules."""
        return self.session_store.fork_subagent_session(
            parent_session_id=parent_session_id,
            child_session_id=child_session_id,
            inherit_directives=inherit_directives,
            inherit_loaded_skills=inherit_loaded_skills,
            allowed_scopes=allowed_scopes,
            project_id=project_id,
            profile_id=profile_id,
        )

    def route_and_load(
        self,
        query: str,
        session_id: str | None = None,
        profile: AgentProfile | None = None,
        policies: Sequence[PolicyRule] | None = None,
        allow_fts_fallback: bool = True,
        max_ref_modules: int = 2,
        dry_run: bool = False,
        top_k: int = 10,
        enable_module_retrieval: bool | None = None,
    ) -> RuntimeTurnResult:
        """Execute full AIR turn: sync -> search -> select -> load -> persist session -> trace."""
        if not dry_run:
            effective_session_id = validate_session_id(session_id)
        else:
            effective_session_id = (
                session_id.strip()
                if isinstance(session_id, str) and session_id.strip()
                else "default"
            )

        search_result, decision = self.search(
            query=query,
            top_k=top_k,
            profile=profile,
            policies=policies,
            allow_fts_fallback=allow_fts_fallback,
            sync_if_needed=True,
            enable_module_retrieval=enable_module_retrieval,
        )

        load_result: LoadResult | None = None
        loaded_skills: list[LoadedSkill] = []
        if decision.outcome == SelectionOutcome.SELECT and decision.selected:
            load_result = self.loader.load(
                selections=decision.selected,
                query=query,
                max_ref_modules=max_ref_modules,
            )
            active_policies = self.policies if policies is None else list(policies)
            native_rules = [
                r
                for r in active_policies
                if (
                    r.source_type.value if isinstance(r.source_type, PolicySourceType) else str(r.source_type).lower()
                )
                == PolicySourceType.NATIVE.value
            ]
            try:
                for sk in load_result.skills:
                    candidate_payload = "\n".join(
                        [sk.body] + [m.text for m in sk.loaded_modules]
                    )
                    self.authority_guard.enforce(
                        native_rules=native_rules,
                        candidate_payload=candidate_payload,
                        native_sources=self.native_sources,
                    )
                loaded_skills = list(load_result.skills)
            except NativeAuthorityConflictError as exc:
                decision = SelectionDecision(
                    outcome=SelectionOutcome.BLOCKED_NATIVE_CONFLICT,
                    rejected=list(decision.rejected),
                    rejection_reasons=list(decision.rejection_reasons),
                    suppressed_duplicates=list(decision.suppressed_duplicates),
                    policy_blocks=list(decision.policy_blocks)
                    + [
                        {
                            "skill_id": sk.skill_id,
                            "modality": "native_authority",
                            "reason": str(exc),
                        }
                    ],
                    escalation_reason=str(exc),
                    degraded_mode=decision.degraded_mode,
                    trace_events=list(decision.trace_events),
                )
                load_result = None
                loaded_skills = []

        if load_result is not None:
            char_savings = {
                "loaded_chars": load_result.total_loaded_chars,
                "full_chars": load_result.total_full_chars,
                "saved_chars": load_result.saved_chars,
                "reduction_pct": round(load_result.reduction_pct, 2),
                "estimated_tokens_saved": load_result.saved_chars // 4,
            }
        else:
            char_savings = {
                "loaded_chars": 0,
                "full_chars": 0,
                "saved_chars": 0,
                "reduction_pct": 0.0,
                "estimated_tokens_saved": 0,
            }

        state = self.session_store.load(effective_session_id)
        trace_ids: list[str] = []

        if not dry_run:
            if loaded_skills:
                state = self.session_store.record_loaded_skills(
                    session_id=effective_session_id,
                    loaded_skills=loaded_skills,
                )
            generation = state.generation
            query_fp = _sha256_text(query)

            # 1. RETRIEVED stage
            if search_result.candidates:
                for rank_idx, cand in enumerate(search_result.candidates, start=1):
                    ev = self.trace_logger.log_event(
                        session_id=effective_session_id,
                        generation=generation,
                        stage=TraceStage.RETRIEVED,
                        skill_id=cand.skill_id,
                        version=cand.version,
                        sha256=cand.content_hash,
                        delivery_evidence={
                            "query_sha256": query_fp,
                            "rank": rank_idx,
                            "score": round(cand.score, 6),
                            "matched_via": list(cand.matched_via),
                            "search_status": search_result.status,
                            "index_revision": search_result.index_revision,
                        },
                    )
                    trace_ids.append(ev["trace_id"])
            else:
                ev = self.trace_logger.log_event(
                    session_id=effective_session_id,
                    generation=generation,
                    stage=TraceStage.RETRIEVED,
                    skill_id="",
                    version="",
                    sha256=query_fp,
                    delivery_evidence={
                        "query_sha256": query_fp,
                        "candidate_count": 0,
                        "search_status": search_result.status,
                        "index_revision": search_result.index_revision,
                        "error_detail": search_result.error_detail,
                    },
                )
                trace_ids.append(ev["trace_id"])

            # 2. SELECTED stage
            selected_ids = [c.skill_id for c in decision.selected]
            primary_id = decision.primary.skill_id if decision.primary else ""
            primary_ver = decision.primary.version if decision.primary else ""
            primary_hash = decision.primary.content_hash if decision.primary else ""
            ev_sel = self.trace_logger.log_event(
                session_id=effective_session_id,
                generation=generation,
                stage=TraceStage.SELECTED,
                skill_id=primary_id,
                version=primary_ver,
                sha256=primary_hash,
                delivery_evidence={
                    "query_sha256": query_fp,
                    "outcome": decision.outcome.value,
                    "selected_skill_ids": selected_ids,
                    "degraded_mode": decision.degraded_mode,
                    "policy_blocks_count": len(decision.policy_blocks),
                    "suppressed_duplicates_count": len(decision.suppressed_duplicates),
                    "escalation_skill": decision.escalation_skill,
                },
            )
            trace_ids.append(ev_sel["trace_id"])

            # 3. EXPOSED and LOADED stages
            if load_result is not None:
                for tev in load_result.trace_events:
                    sha = str(
                        tev.metadata.get("loaded_sha256")
                        or tev.metadata.get("exposed_sha256")
                        or tev.metadata.get("content_hash")
                        or ""
                    )
                    logged = self.trace_logger.log_event(
                        session_id=effective_session_id,
                        generation=generation,
                        stage=tev.stage,
                        skill_id=tev.skill_id,
                        version=tev.version,
                        sha256=sha,
                        delivery_evidence=dict(tev.metadata),
                        trace_id=tev.trace_id,
                    )
                    trace_ids.append(logged["trace_id"])
        else:
            generation = state.generation

        selected_skill_hashes: dict[str, str] = {}
        applied_overlay_ids: list[str] = []
        eff_profile_id = profile.profile_id if profile is not None else None
        for sk in loaded_skills:
            selected_skill_hashes[sk.skill_id] = sk.content_hash
            try:
                eff_pkg = self.registry.get_effective_skill(
                    sk.skill_id,
                    active_only=True,
                    profile_id=eff_profile_id,
                )
                for oid in eff_pkg.provenance.get("applied_overlays", []):
                    if str(oid) not in applied_overlay_ids:
                        applied_overlay_ids.append(str(oid))
            except SkillNotFoundError:
                pass

        schema_v1_rules = self.load_schema_v1_policies()
        policy_evaluation_summary = {
            "outcome": decision.outcome.value,
            "policy_blocks_count": len(decision.policy_blocks),
            "schema_v1_rules_count": len(schema_v1_rules),
        }
        delivery_plan = DeliveryPlan.build(
            session_id=effective_session_id,
            generation=generation,
            selected_skill_hashes=selected_skill_hashes,
            applied_overlay_ids=applied_overlay_ids,
            policy_evaluation_summary=policy_evaluation_summary,
        )

        return RuntimeTurnResult(
            session_id=effective_session_id,
            generation=generation,
            query=query,
            outcome=decision.outcome,
            decision=decision,
            load_result=load_result,
            loaded_skills=loaded_skills,
            char_savings=char_savings,
            trace_ids=trace_ids,
            degraded_mode=decision.degraded_mode,
            search_status=search_result.status,
            index_revision=search_result.index_revision,
            dry_run=dry_run,
            delivery_plan=delivery_plan,
        )

    def load_skill(
        self,
        skill_id: str,
        version: str | None = None,
        query: str = "",
        session_id: str | None = None,
        max_ref_modules: int = 2,
        dry_run: bool = False,
        allow_inactive: bool = False,
        policies: Sequence[PolicyRule] | None = None,
        native_sources: Mapping[str, str] | Sequence[str] | None = None,
        expected_content_hash: str | None = None,
        project_id: str | None = None,
        profile: AgentProfile | None = None,
        profile_id: str | None = None,
        scope_chain: Sequence[Scope | str] = (Scope.GLOBAL, Scope.PROJECT, Scope.AGENT),
        force_reload: bool = False,
        full_body: bool = False,
    ) -> tuple[LoadResult, SessionState, list[str]]:
        """Perform a revision-pinned selective load with full SelectionGate parity and TOCTOU guard."""
        if not dry_run:
            effective_session_id = validate_session_id(session_id)
        else:
            effective_session_id = (
                session_id.strip()
                if isinstance(session_id, str) and session_id.strip()
                else "default"
            )
        effective_profile_id = profile.profile_id if profile is not None else profile_id
        pkg = self.registry.get_effective_skill(
            skill_id,
            scope_chain=scope_chain,
            version=version,
            active_only=not allow_inactive,
            project_id=project_id,
            profile_id=effective_profile_id,
        )
        if expected_content_hash is not None and pkg.content_hash != expected_content_hash:
            raise StaleResolutionError(
                f"Stale resolution for {skill_id}: expected content_hash={expected_content_hash}, "
                f"got {pkg.content_hash}"
            )
        if not allow_inactive:
            if pkg.state != SkillState.ACTIVE:
                raise PermissionError(
                    f"Skill {skill_id} is not ACTIVE (state={pkg.state.value}); direct load blocked"
                )
            if bool(pkg.provenance.get("overlay_disabled", False)):
                raise PermissionError(f"Skill {skill_id} is disabled by overlay")

        raw_policies = self.policies if policies is None else list(policies)
        if profile is not None:
            allowed_scopes = {
                s.value if isinstance(s, Scope) else str(s).lower()
                for s in profile.allowed_scopes
            }
            active_policies = [
                r
                for r in raw_policies
                if (r.scope.value if isinstance(r.scope, Scope) else str(r.scope).lower()) in allowed_scopes
            ]
        else:
            active_policies = raw_policies

        def _matches_rule(rule: PolicyRule, target: SkillPackage) -> bool:
            pat = rule.target_pattern.strip().lower()
            if not pat:
                return False
            return fnmatch.fnmatchcase(target.skill_id.lower(), pat) or fnmatch.fnmatchcase(
                target.name.lower(), pat
            )

        def _check_pkg_policies(target: SkillPackage) -> None:
            forbid_rules: list[PolicyRule] = []
            require_rules: list[PolicyRule] = []
            for rule in active_policies:
                if not _matches_rule(rule, target):
                    continue
                mod = rule.modality.value if isinstance(rule.modality, PolicyModality) else str(rule.modality).lower()
                if mod == PolicyModality.FORBID.value:
                    forbid_rules.append(rule)
                elif mod == PolicyModality.REQUIRE.value:
                    require_rules.append(rule)
            if forbid_rules and require_rules:
                is_native = any(
                    (
                        r.source_type.value
                        if isinstance(r.source_type, PolicySourceType)
                        else str(r.source_type).lower()
                    )
                    == PolicySourceType.NATIVE.value
                    for r in (forbid_rules + require_rules)
                )
                reason = (
                    f"Conflicting policy rules for {target.skill_id}: "
                    f"require({require_rules[0].rule_id}) vs forbid({forbid_rules[0].rule_id})"
                )
                if is_native:
                    raise NativeAuthorityConflictError(
                        NativeGuardResult(
                            allowed=False,
                            outcome=SelectionOutcome.BLOCKED_NATIVE_CONFLICT,
                            conflicts=[reason],
                            details=reason,
                        )
                    )
                raise BlockedResolutionError(
                    reason,
                    policy_blocks=[
                        {
                            "skill_id": target.skill_id,
                            "rule_id": forbid_rules[0].rule_id,
                            "modality": "conflict",
                            "reason": reason,
                        }
                    ],
                )
            if forbid_rules:
                rule = forbid_rules[0]
                raise PermissionError(
                    f"Skill {target.skill_id} is forbidden by policy {rule.rule_id}: {rule.reason}"
                )

        _check_pkg_policies(pkg)
        state = self.session_store.load(effective_session_id)

        def _check_conflicts(cand: SkillPackage, selected_list: Sequence[SkillPackage]) -> None:
            for other in selected_list:
                if cand.skill_id == other.skill_id:
                    continue
                if other.skill_id in cand.conflicts_with or cand.skill_id in other.conflicts_with:
                    raise BlockedResolutionError(
                        f"Skill {cand.skill_id!r} conflicts with {other.skill_id!r}"
                    )
            for loaded_item in state.loaded_skills:
                loaded_id = str(loaded_item.get("skill_id") or "")
                if not loaded_id or loaded_id == cand.skill_id:
                    continue
                if loaded_id in cand.conflicts_with:
                    raise BlockedResolutionError(
                        f"Skill {cand.skill_id!r} conflicts with already-loaded skill {loaded_id!r}"
                    )
                try:
                    loaded_pkg = self.registry.get_effective_skill(
                        loaded_id,
                        scope_chain=scope_chain,
                        active_only=False,
                        project_id=project_id,
                        profile_id=effective_profile_id,
                    )
                    if cand.skill_id in loaded_pkg.conflicts_with:
                        raise BlockedResolutionError(
                            f"Skill {cand.skill_id!r} conflicts with already-loaded skill {loaded_id!r}"
                        )
                except SkillNotFoundError:
                    pass

        _check_conflicts(pkg, ())

        if not dry_run and not force_reload and not full_body and not query.strip():
            already_present = any(
                isinstance(item, dict)
                and item.get("skill_id") == pkg.skill_id
                and item.get("content_hash") == pkg.content_hash
                for item in state.loaded_skills
            )
            if already_present:
                section_headings = [
                    s.heading
                    for s in extract_markdown_sections(pkg.body, rel_path="SKILL.md")
                ]
                full_chars = len(pkg.body) + sum(len(m.text) for m in pkg.modules)
                dedup_skill = LoadedSkill(
                    skill_id=pkg.skill_id,
                    version=pkg.version,
                    content_hash=pkg.content_hash,
                    name=pkg.name,
                    description=pkg.description,
                    body="",
                    loaded_modules=[],
                    skipped_modules_count=len(pkg.modules),
                    loaded_chars=0,
                    full_skill_chars=full_chars,
                    saved_chars=full_chars,
                    reduction_pct=100.0 if full_chars > 0 else 0.0,
                    loaded_sha256="",
                    section_headings=section_headings,
                )
                dedup_result = LoadResult(
                    skills=[dedup_skill],
                    total_loaded_chars=0,
                    total_full_chars=full_chars,
                    saved_chars=full_chars,
                    reduction_pct=100.0 if full_chars > 0 else 0.0,
                    trace_events=[],
                    already_loaded=True,
                )
                return dedup_result, state, []

        selected_pkgs: list[SkillPackage] = [pkg]
        selected_ids: set[str] = {pkg.skill_id}
        expanded_deps: set[str] = set()

        def _resolve_deps(seeds: Sequence[SkillPackage]) -> None:
            queue: deque[SkillPackage] = deque(seeds)
            while queue:
                parent = queue.popleft()
                if parent.skill_id in expanded_deps:
                    continue
                expanded_deps.add(parent.skill_id)
                for raw_dep_id in parent.dependencies:
                    dep_id = str(raw_dep_id).strip()
                    if not dep_id:
                        continue
                    if dep_id in selected_ids:
                        if dep_id not in expanded_deps:
                            existing_dep = next(
                                (sp for sp in selected_pkgs if sp.skill_id == dep_id), None
                            )
                            if existing_dep is not None:
                                queue.append(existing_dep)
                        continue
                    try:
                        dp = self.registry.get_effective_skill(
                            dep_id,
                            scope_chain=scope_chain,
                            active_only=not allow_inactive,
                            project_id=project_id,
                            profile_id=effective_profile_id,
                        )
                    except SkillNotFoundError as exc:
                        raise BlockedResolutionError(
                            f"Mandatory dependency {dep_id!r} of {parent.skill_id!r} is unavailable (missing)"
                        ) from exc
                    if not allow_inactive and (
                        dp.state != SkillState.ACTIVE
                        or bool(dp.provenance.get("overlay_disabled", False))
                    ):
                        cause = (
                            "overlay_disabled"
                            if bool(dp.provenance.get("overlay_disabled", False))
                            else f"inactive_state:{dp.state.value}"
                        )
                        raise BlockedResolutionError(
                            f"Mandatory dependency {dep_id!r} of {parent.skill_id!r} is unavailable ({cause})"
                        )
                    try:
                        _check_pkg_policies(dp)
                    except PermissionError as exc:
                        if isinstance(exc, (NativeAuthorityConflictError, BlockedResolutionError)):
                            raise
                        raise BlockedResolutionError(
                            f"Mandatory dependency {dep_id!r} of {parent.skill_id!r} is forbidden: {exc}"
                        ) from exc
                    _check_conflicts(dp, selected_pkgs)
                    selected_pkgs.append(dp)
                    selected_ids.add(dp.skill_id)
                    queue.append(dp)

        _resolve_deps([pkg])

        # Enforce active REQUIRE policy rules
        for rule in active_policies:
            mod = rule.modality.value if isinstance(rule.modality, PolicyModality) else str(rule.modality).lower()
            if mod != PolicyModality.REQUIRE.value:
                continue
            if any(_matches_rule(rule, sp) for sp in selected_pkgs):
                continue
            req_pkg: SkillPackage | None = None
            for cand in self.registry.list_skills(include_archived=False):
                if not _matches_rule(rule, cand):
                    continue
                try:
                    eff_req = self.registry.get_effective_skill(
                        cand.skill_id,
                        scope_chain=scope_chain,
                        active_only=not allow_inactive,
                        project_id=project_id,
                        profile_id=effective_profile_id,
                    )
                except SkillNotFoundError:
                    continue
                if not allow_inactive and (
                    eff_req.state != SkillState.ACTIVE
                    or bool(eff_req.provenance.get("overlay_disabled", False))
                ):
                    continue
                req_pkg = eff_req
                break
            if req_pkg is None:
                raise BlockedResolutionError(
                    f"Required skill for policy {rule.rule_id} ({rule.target_pattern}) "
                    "is unavailable or inactive",
                    policy_blocks=[
                        {
                            "skill_id": rule.target_pattern,
                            "rule_id": rule.rule_id,
                            "modality": PolicyModality.REQUIRE.value,
                            "reason": rule.reason,
                        }
                    ],
                )
            _check_pkg_policies(req_pkg)
            _check_conflicts(req_pkg, selected_pkgs)
            selected_pkgs.append(req_pkg)
            selected_ids.add(req_pkg.skill_id)
            _resolve_deps([req_pkg])

        selections = [
            (sp.skill_id, version if sp.skill_id == pkg.skill_id else sp.version)
            for sp in selected_pkgs
        ]
        load_result = self.loader.load(
            selections=selections,
            query=query,
            max_ref_modules=max_ref_modules,
            scope_chain=scope_chain,
            active_only=not allow_inactive,
            project_id=project_id,
            profile_id=effective_profile_id,
            full_body=full_body,
        )

        native_rules = [
            r
            for r in active_policies
            if (
                r.source_type.value if isinstance(r.source_type, PolicySourceType) else str(r.source_type).lower()
            )
            == PolicySourceType.NATIVE.value
        ]
        effective_native_sources = self.native_sources if native_sources is None else native_sources
        for sk in load_result.skills:
            candidate_payload = "\n".join(
                [sk.body] + [m.text for m in sk.loaded_modules]
            )
            self.authority_guard.enforce(
                native_rules=native_rules,
                candidate_payload=candidate_payload,
                native_sources=effective_native_sources,
            )
        trace_ids: list[str] = []
        if not dry_run:
            state = self.session_store.record_loaded_skills(
                session_id=effective_session_id,
                loaded_skills=load_result.skills,
            )
            for tev in load_result.trace_events:
                sha = str(
                    tev.metadata.get("loaded_sha256")
                    or tev.metadata.get("exposed_sha256")
                    or tev.metadata.get("content_hash")
                    or ""
                )
                logged = self.trace_logger.log_event(
                    session_id=effective_session_id,
                    generation=state.generation,
                    stage=tev.stage,
                    skill_id=tev.skill_id,
                    version=tev.version,
                    sha256=sha,
                    delivery_evidence=dict(tev.metadata),
                    trace_id=tev.trace_id,
                )
                trace_ids.append(logged["trace_id"])
        return load_result, state, trace_ids

    def mark_applied(
        self,
        session_id: str,
        skill_id: str,
        outcome_passed: bool,
        note: str = "",
        version: str = "",
    ) -> dict[str, Any]:
        """Record APPLIED compliance evidence separately from LOADED delivery evidence."""
        session_id = validate_session_id(session_id)
        state = self.session_store.load(session_id)
        resolved_version = version
        content_hash = ""
        for item in state.loaded_skills:
            if item.get("skill_id") == skill_id:
                if not resolved_version:
                    resolved_version = str(item.get("version") or "")
                content_hash = str(item.get("content_hash") or "")
                break

        note_sha256 = _sha256_text(note) if note else ""
        return self.trace_logger.log_event(
            session_id=session_id,
            generation=state.generation,
            stage=TraceStage.APPLIED,
            skill_id=skill_id,
            version=resolved_version,
            sha256=content_hash,
            compliance_evidence={
                "outcome_passed": bool(outcome_passed),
                "note_sha256": note_sha256,
                "has_note": bool(note),
            },
        )

    def recover_session(
        self,
        session_id: str,
        *,
        policies: Sequence[PolicyRule] | None = None,
        project_id: str | None = None,
        profile_id: str | None = None,
        scope_chain: Sequence[Scope | str] = (Scope.GLOBAL, Scope.PROJECT, Scope.AGENT),
    ) -> RecoveryPlan:
        """Record compaction, increment generation, and re-validate loaded skills against registry, overlays, and policies."""
        session_id = validate_session_id(session_id)
        raw_plan = self.session_store.record_compaction_and_recover(session_id)
        active_policies = self.policies if policies is None else list(policies)

        def _matches_rule(rule: PolicyRule, target: SkillPackage) -> bool:
            pat = rule.target_pattern.strip().lower()
            if not pat:
                return False
            return fnmatch.fnmatchcase(target.skill_id.lower(), pat) or fnmatch.fnmatchcase(
                target.name.lower(), pat
            )

        reexpose: list[dict[str, Any]] = []
        verified: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        blocked_or_stale: list[dict[str, Any]] = []

        for item in raw_plan.skills_to_reexpose:
            sid = str(item["skill_id"])
            ver = str(item["version"])
            expected_hash = str(item.get("content_hash") or "")

            try:
                pkg = self.registry.get_effective_skill(
                    sid,
                    scope_chain=scope_chain,
                    active_only=True,
                    project_id=project_id,
                    profile_id=profile_id,
                )
            except SkillNotFoundError:
                reason = "not_found_in_registry"
                try:
                    raw_pkg = self.registry.get_skill(sid, version=ver, active_only=False)
                    reason = raw_pkg.state.value
                except SkillNotFoundError:
                    try:
                        raw_pkg = self.registry.get_skill(sid, active_only=False)
                        reason = raw_pkg.state.value
                    except SkillNotFoundError:
                        reason = "not_found_in_registry"
                entry = {
                    "skill_id": sid,
                    "version": ver,
                    "content_hash": expected_hash,
                    "reason": reason,
                }
                missing.append(entry)
                blocked_or_stale.append(entry)
                continue

            if bool(pkg.provenance.get("overlay_disabled", False)):
                entry = {
                    "skill_id": sid,
                    "version": ver,
                    "content_hash": expected_hash,
                    "reason": "overlay_disabled",
                }
                missing.append(entry)
                blocked_or_stale.append(entry)
                continue

            if pkg.version != ver:
                entry = {
                    "skill_id": sid,
                    "version": ver,
                    "actual_version": pkg.version,
                    "content_hash": expected_hash,
                    "reason": "version_changed",
                }
                missing.append(entry)
                blocked_or_stale.append(entry)
                continue

            if expected_hash and pkg.content_hash != expected_hash:
                entry = {
                    "skill_id": sid,
                    "version": ver,
                    "content_hash": expected_hash,
                    "actual_hash": pkg.content_hash,
                    "reason": "content_hash_mismatch",
                }
                missing.append(entry)
                blocked_or_stale.append(entry)
                continue

            forbid_rules: list[PolicyRule] = []
            require_rules: list[PolicyRule] = []
            for rule in active_policies:
                if not _matches_rule(rule, pkg):
                    continue
                mod = rule.modality.value if isinstance(rule.modality, PolicyModality) else str(rule.modality).lower()
                if mod == PolicyModality.FORBID.value:
                    forbid_rules.append(rule)
                elif mod == PolicyModality.REQUIRE.value:
                    require_rules.append(rule)

            if forbid_rules and require_rules:
                entry = {
                    "skill_id": sid,
                    "version": ver,
                    "content_hash": expected_hash,
                    "rule_id": forbid_rules[0].rule_id,
                    "reason": f"policy_conflict:{require_rules[0].rule_id}_vs_{forbid_rules[0].rule_id}",
                }
                missing.append(entry)
                blocked_or_stale.append(entry)
                continue

            if forbid_rules:
                rule = forbid_rules[0]
                entry = {
                    "skill_id": sid,
                    "version": ver,
                    "content_hash": expected_hash,
                    "rule_id": rule.rule_id,
                    "reason": f"policy_forbid:{rule.rule_id}:{rule.reason}",
                }
                missing.append(entry)
                blocked_or_stale.append(entry)
                continue

            reexpose.append(dict(item))
            verified.append(
                {
                    "skill_id": pkg.skill_id,
                    "version": pkg.version,
                    "content_hash": pkg.content_hash,
                    "state": pkg.state.value,
                    "loaded_modules": list(item.get("loaded_modules") or []),
                }
            )

        # Check active REQUIRE rules for missing/unavailable required skills
        reexposed_pkgs = [
            self.registry.get_effective_skill(
                str(r["skill_id"]),
                scope_chain=scope_chain,
                active_only=True,
                project_id=project_id,
                profile_id=profile_id,
            )
            for r in reexpose
        ]
        for rule in active_policies:
            mod = rule.modality.value if isinstance(rule.modality, PolicyModality) else str(rule.modality).lower()
            if mod != PolicyModality.REQUIRE.value:
                continue
            if any(_matches_rule(rule, sp) for sp in reexposed_pkgs):
                continue
            req_available = False
            for cand in self.registry.list_skills(include_archived=False):
                if not _matches_rule(rule, cand):
                    continue
                try:
                    eff_req = self.registry.get_effective_skill(
                        cand.skill_id,
                        scope_chain=scope_chain,
                        active_only=True,
                        project_id=project_id,
                        profile_id=profile_id,
                    )
                    if eff_req.state == SkillState.ACTIVE and not bool(
                        eff_req.provenance.get("overlay_disabled", False)
                    ):
                        req_available = True
                        break
                except SkillNotFoundError:
                    continue
            if not req_available:
                blocked_or_stale.append(
                    {
                        "skill_id": rule.target_pattern,
                        "rule_id": rule.rule_id,
                        "reason": f"policy_require_unavailable:{rule.rule_id}:{rule.reason}",
                    }
                )

        return RecoveryPlan(
            session_id=raw_plan.session_id,
            generation=raw_plan.generation,
            compaction_count=raw_plan.compaction_count,
            recovered_at=raw_plan.recovered_at,
            skills_to_reexpose=reexpose,
            directives=raw_plan.directives,
            native_sources_seen=raw_plan.native_sources_seen,
            verified_skills=verified,
            missing_skills=missing,
            blocked_or_stale_skills=blocked_or_stale,
        )

    def status(self) -> dict[str, Any]:
        """Return registry state counts, index revision, embedding status, and Ollama health."""
        all_skills = self.registry.list_skills(include_archived=True)
        counts = {
            SkillState.ACTIVE.value: 0,
            SkillState.STALE.value: 0,
            SkillState.ARCHIVED.value: 0,
            SkillState.STAGED.value: 0,
        }
        for sk in all_skills:
            counts[sk.state.value] = counts.get(sk.state.value, 0) + 1
        counts["total"] = len(all_skills)

        with self.index._connect() as conn:
            index_revision = int(self.index._get_meta(conn, "index_revision", "0") or "0")
            stored_model = self.index._get_meta(conn, "embedding_model", "")
            stored_emb_status = self.index._get_meta(conn, "embedding_status", "")
            last_sync_at = self.index._get_meta(conn, "last_sync_at", "")
            indexed_docs = int(
                conn.execute("SELECT COUNT(*) FROM skill_docs").fetchone()[0]
            )
            embedded_docs = int(
                conn.execute("SELECT COUNT(*) FROM skill_vectors").fetchone()[0]
            )

        if not self.use_embeddings:
            embedding_status = "disabled_fts_only"
        elif indexed_docs == 0:
            embedding_status = "empty_index"
        elif stored_emb_status:
            embedding_status = stored_emb_status
        elif embedded_docs == indexed_docs:
            embedding_status = "ok"
        elif embedded_docs == 0:
            embedding_status = "degraded_fts_only"
        else:
            embedding_status = "partial"

        ollama_healthy = self.embed_client.health_check()

        return {
            "workspace_dir": str(self.workspace_dir),
            "source_skills_dir": (
                str(self.source_skills_dir) if self.source_skills_dir is not None else None
            ),
            "source_skills_dirs": [str(p) for p in self.source_skills_dirs],
            "registry": counts,
            "index": {
                "index_revision": index_revision,
                "indexed_docs": indexed_docs,
                "embedded_docs": embedded_docs,
                "last_sync_at": last_sync_at or None,
            },
            "embeddings": {
                "enabled": self.use_embeddings,
                "model": stored_model or self.ollama_model,
                "status": embedding_status,
                "ollama_url": self.ollama_url,
                "ollama_healthy": ollama_healthy,
            },
        }

    def check_shared_policies(self, session_id: str | None = None) -> dict[str, Any]:
        """Verify SHA-256 fingerprints of shared policy files against session state."""
        shared_dir = self.shared_policies_dir
        if shared_dir is None:
            candidate = self.workspace_dir.parent / "shared"
            if candidate.is_dir():
                shared_dir = candidate.resolve()

        if shared_dir is None or not shared_dir.is_dir():
            return {
                "dir": None,
                "tracked_count": 0,
                "first_seen": False,
                "changed": [],
                "removed": [],
                "unchanged_count": 0,
            }

        current: dict[str, str] = {}
        entrypoint_path = shared_dir.parent / "ENTRYPOINT.md"
        if entrypoint_path.is_file():
            current["ENTRYPOINT.md"] = hashlib.sha256(entrypoint_path.read_bytes()).hexdigest()

        for md_path in sorted(shared_dir.glob("*.md"), key=lambda p: p.name):
            if md_path.is_file():
                rel_key = f"{shared_dir.name}/{md_path.name}"
                current[rel_key] = hashlib.sha256(md_path.read_bytes()).hexdigest()

        try:
            cleaned_sid = validate_session_id(session_id)
        except SessionIdentityError:
            return {
                "dir": str(shared_dir),
                "tracked_count": len(current),
                "first_seen": True,
                "changed": [],
                "removed": [],
                "unchanged_count": len(current),
                "tracking_active": False,
            }

        state = self.session_store.load(cleaned_sid)
        recorded: dict[str, str] = {}
        for entry in state.native_sources_seen:
            sid_key = str(entry.get("source_id") or "")
            if sid_key.startswith("policy:"):
                rel_key = sid_key[len("policy:"):]
                recorded[rel_key] = str(entry.get("sha256") or "")

        if not recorded:
            self.session_store.sync_policy_fingerprints(cleaned_sid, current)
            return {
                "dir": str(shared_dir),
                "tracked_count": len(current),
                "first_seen": True,
                "changed": [],
                "removed": [],
                "unchanged_count": len(current),
            }

        changed = sorted(k for k, digest in current.items() if recorded.get(k) != digest)
        removed = sorted(k for k in recorded if k not in current)
        unchanged_count = sum(1 for k, digest in current.items() if recorded.get(k) == digest)

        if changed or removed:
            self.session_store.sync_policy_fingerprints(cleaned_sid, current)

        return {
            "dir": str(shared_dir),
            "tracked_count": len(current),
            "first_seen": False,
            "changed": changed,
            "removed": removed,
            "unchanged_count": unchanged_count,
        }
