"""Selection Gate: Policy > Skill enforcement, deduplication, budget, and calibrated abstain."""

from __future__ import annotations

import fnmatch
import uuid
from dataclasses import dataclass, field
from typing import Any, Sequence

from .indexer import SearchCandidate, SearchResult
from .models import (
    AgentProfile,
    PolicyModality,
    PolicyRule,
    PolicySourceType,
    Scope,
    SelectionOutcome,
    SkillPackage,
    SkillState,
    TraceEvent,
    TraceStage,
)
from .registry import SkillNotFoundError, SkillsRegistry

_DEFAULT_ABSTAIN_THRESHOLD = 0.014
_DEFAULT_MIN_DENSE_SIMILARITY = 0.35
_MAX_SUPPORTING = 2


def _scope_value(scope: Scope | str) -> str:
    return scope.value if isinstance(scope, Scope) else str(scope).lower()


def _modality_value(modality: PolicyModality | str) -> str:
    return modality.value if isinstance(modality, PolicyModality) else str(modality).lower()


def _source_type_value(source_type: PolicySourceType | str) -> str:
    return source_type.value if isinstance(source_type, PolicySourceType) else str(source_type).lower()


def _rule_matches_candidate(rule: PolicyRule, candidate: SearchCandidate) -> bool:
    pat = rule.target_pattern.strip().lower()
    if not pat:
        return False
    return fnmatch.fnmatchcase(candidate.skill_id.lower(), pat) or fnmatch.fnmatchcase(
        candidate.name.lower(), pat
    )


def _rule_in_profile_scopes(rule: PolicyRule, profile: AgentProfile | None) -> bool:
    if profile is None:
        return True
    allowed = {_scope_value(s) for s in profile.allowed_scopes}
    return _scope_value(rule.scope) in allowed


@dataclass(frozen=True)
class SelectionDecision:
    """Complete, traceable decision produced by SelectionGate."""

    outcome: SelectionOutcome
    primary: SearchCandidate | None = None
    supporting: list[SearchCandidate] = field(default_factory=list)
    selected: list[SearchCandidate] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    suppressed_duplicates: list[dict[str, Any]] = field(default_factory=list)
    policy_blocks: list[dict[str, Any]] = field(default_factory=list)
    escalation_skill: str | None = None
    escalation_reason: str | None = None
    degraded_mode: bool = False
    trace_events: list[TraceEvent] = field(default_factory=list)


class SelectionGate:
    """Enforces Policy > Skill, deduplication, 1+0..2 budget, and calibrated abstention."""

    def __init__(
        self,
        abstain_threshold: float = _DEFAULT_ABSTAIN_THRESHOLD,
        min_dense_similarity: float = _DEFAULT_MIN_DENSE_SIMILARITY,
        max_supporting: int = _MAX_SUPPORTING,
    ) -> None:
        self.abstain_threshold = float(abstain_threshold)
        self.min_dense_similarity = float(min_dense_similarity)
        self.max_supporting = int(max_supporting)

    def _fetch_pkg(
        self, registry: SkillsRegistry | None, skill_id: str, version: str | None = None
    ) -> SkillPackage | None:
        if registry is None:
            return None
        try:
            return registry.get_skill(skill_id, version=version)
        except SkillNotFoundError:
            return None

    def _duplicate_key(self, cand: SearchCandidate, pkg: SkillPackage | None) -> str | None:
        if pkg is not None and isinstance(pkg.provenance, dict):
            fm = pkg.provenance.get("frontmatter", {})
            if isinstance(fm, dict):
                dup_of = str(fm.get("duplicate_of") or fm.get("replaces") or "").strip().lower()
                if dup_of:
                    return f"dup:{dup_of}"
        return None

    def select(
        self,
        search_result: SearchResult,
        policies: Sequence[PolicyRule] = (),
        profile: AgentProfile | None = None,
        registry: SkillsRegistry | None = None,
        abstain_threshold: float | None = None,
    ) -> SelectionDecision:
        """Evaluate SearchResult candidates under Policy > Skill and selection budget."""
        degraded_mode = search_result.status == "degraded_fts_only"
        threshold = self.abstain_threshold if abstain_threshold is None else float(abstain_threshold)

        # Fail-visible: NEVER turn a search error into NO_SKILL_NEEDED
        if search_result.status == "error":
            err_trace = TraceEvent(
                trace_id=uuid.uuid4().hex,
                stage=TraceStage.RETRIEVED,
                skill_id="*",
                outcome=SelectionOutcome.SEARCH_ERROR,
                detail=search_result.error_detail or "Search failed",
                metadata={"index_revision": search_result.index_revision},
            )
            return SelectionDecision(
                outcome=SelectionOutcome.SEARCH_ERROR,
                degraded_mode=False,
                trace_events=[err_trace],
            )

        trace_events: list[TraceEvent] = []
        for cand in search_result.candidates:
            trace_events.append(
                TraceEvent(
                    trace_id=uuid.uuid4().hex,
                    stage=TraceStage.RETRIEVED,
                    skill_id=cand.skill_id,
                    version=cand.version,
                    detail=f"score={cand.score:.5f} via={','.join(cand.matched_via)}",
                    metadata={
                        "score": round(cand.score, 6),
                        "exact_match": cand.exact_match,
                        "matched_via": list(cand.matched_via),
                    },
                )
            )

        active_policies = [r for r in policies if _rule_in_profile_scopes(r, profile)]
        policy_blocks: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        suppressed_duplicates: list[dict[str, Any]] = []

        # 1. Policy > Skill check on all candidates
        surviving: list[tuple[SearchCandidate, SkillPackage | None, bool]] = []
        for cand in search_result.candidates:
            pkg = self._fetch_pkg(registry, cand.skill_id, cand.version)
            forbid_rules: list[PolicyRule] = []
            require_rules: list[PolicyRule] = []
            prefer_rules: list[PolicyRule] = []

            for rule in active_policies:
                if not _rule_matches_candidate(rule, cand):
                    continue
                mod = _modality_value(rule.modality)
                if mod == PolicyModality.FORBID.value:
                    forbid_rules.append(rule)
                elif mod == PolicyModality.REQUIRE.value:
                    require_rules.append(rule)
                elif mod == PolicyModality.PREFER.value:
                    prefer_rules.append(rule)

            # Conflict between REQUIRE and FORBID on the same skill
            if forbid_rules and require_rules:
                is_native = any(
                    _source_type_value(r.source_type) == PolicySourceType.NATIVE.value
                    for r in (forbid_rules + require_rules)
                )
                reason = (
                    f"Conflicting policy rules for {cand.skill_id}: "
                    f"require({require_rules[0].rule_id}) vs forbid({forbid_rules[0].rule_id})"
                )
                policy_blocks.append(
                    {
                        "skill_id": cand.skill_id,
                        "rule_id": forbid_rules[0].rule_id,
                        "modality": "conflict",
                        "reason": reason,
                    }
                )
                if is_native:
                    return SelectionDecision(
                        outcome=SelectionOutcome.BLOCKED_NATIVE_CONFLICT,
                        rejected=rejected,
                        policy_blocks=policy_blocks,
                        escalation_reason=reason,
                        degraded_mode=degraded_mode,
                        trace_events=trace_events,
                    )
                return SelectionDecision(
                    outcome=SelectionOutcome.BLOCKED_RESOLUTION,
                    rejected=rejected,
                    policy_blocks=policy_blocks,
                    escalation_skill="instruction-conflict-resolution",
                    escalation_reason=reason,
                    degraded_mode=degraded_mode,
                    trace_events=trace_events,
                )

            if forbid_rules:
                rule = forbid_rules[0]
                policy_blocks.append(
                    {
                        "skill_id": cand.skill_id,
                        "rule_id": rule.rule_id,
                        "modality": PolicyModality.FORBID.value,
                        "source_type": _source_type_value(rule.source_type),
                        "reason": rule.reason,
                    }
                )
                rejected.append(
                    {
                        "skill_id": cand.skill_id,
                        "reason": f"policy_forbid:{rule.rule_id}:{rule.reason}",
                    }
                )
                continue

            # Profile out-of-profile check when allow_out_of_profile=False
            if (
                profile is not None
                and not profile.allow_out_of_profile
                and profile.domain_tags
                and cand.domain_tags
                and not ({t.lower() for t in profile.domain_tags} & {t.lower() for t in cand.domain_tags})
                and not cand.exact_match
                and not require_rules
            ):
                rejected.append(
                    {
                        "skill_id": cand.skill_id,
                        "reason": "out_of_profile_disallowed",
                    }
                )
                continue

            is_preferred = bool(prefer_rules) or bool(require_rules)
            surviving.append((cand, pkg, is_preferred))

        if not surviving:
            trace_events.append(
                TraceEvent(
                    trace_id=uuid.uuid4().hex,
                    stage=TraceStage.SELECTED,
                    skill_id="*",
                    outcome=SelectionOutcome.NO_SKILL_NEEDED,
                    detail="No candidates survived policy/profile filtering",
                )
            )
            return SelectionDecision(
                outcome=SelectionOutcome.NO_SKILL_NEEDED,
                rejected=rejected,
                policy_blocks=policy_blocks,
                degraded_mode=degraded_mode,
                trace_events=trace_events,
            )

        # 2. Sort by (policy_preferred/required, score, pinned) so pinned breaks ties without overriding relevance
        def _rank_key(item: tuple[SearchCandidate, SkillPackage | None, bool]) -> tuple[int, float, int]:
            cand, pkg, is_pref = item
            pinned = 1 if (pkg is not None and pkg.pinned) else 0
            return (1 if is_pref else 0, cand.score, pinned)

        surviving.sort(key=_rank_key, reverse=True)

        # 3. Deduplicate overlapping/duplicate skills (preferring policy-preferred, pinned, or higher-ranked)
        deduped: list[tuple[SearchCandidate, SkillPackage | None, bool]] = []
        seen_names: dict[str, int] = {}
        seen_hashes: dict[str, int] = {}
        seen_ids: dict[str, int] = {}
        seen_dup_keys: dict[str, int] = {}

        for cand, pkg, is_pref in surviving:
            norm_name = cand.name.strip().lower()
            dup_key = self._duplicate_key(cand, pkg)
            dup_idx: int | None = None

            if cand.skill_id in seen_ids:
                dup_idx = seen_ids[cand.skill_id]
            elif norm_name in seen_names:
                dup_idx = seen_names[norm_name]
            elif cand.content_hash and cand.content_hash in seen_hashes:
                dup_idx = seen_hashes[cand.content_hash]
            elif dup_key and dup_key in seen_dup_keys:
                dup_idx = seen_dup_keys[dup_key]
            elif dup_key and dup_key.startswith("dup:") and dup_key[4:] in seen_ids:
                dup_idx = seen_ids[dup_key[4:]]

            if dup_idx is not None:
                kept_cand, kept_pkg, kept_pref = deduped[dup_idx]
                cand_pinned = bool(pkg is not None and pkg.pinned)
                kept_pinned = bool(kept_pkg is not None and kept_pkg.pinned)
                if cand_pinned and not kept_pinned and not kept_pref:
                    deduped[dup_idx] = (cand, pkg, is_pref)
                    suppressed_duplicates.append(
                        {
                            "skill_id": kept_cand.skill_id,
                            "kept_skill_id": cand.skill_id,
                            "reason": "duplicate_skill_pinned_preferred",
                        }
                    )
                else:
                    suppressed_duplicates.append(
                        {
                            "skill_id": cand.skill_id,
                            "kept_skill_id": kept_cand.skill_id,
                            "reason": "duplicate_skill",
                        }
                    )
                continue

            new_idx = len(deduped)
            seen_ids[cand.skill_id] = new_idx
            seen_names[norm_name] = new_idx
            if cand.content_hash:
                seen_hashes[cand.content_hash] = new_idx
            if dup_key:
                seen_dup_keys[dup_key] = new_idx
            deduped.append((cand, pkg, is_pref))

        # 4. Calibrated abstain threshold
        top_cand, top_pkg, top_pref = deduped[0]
        if not top_cand.exact_match and not top_pref:
            below_rrf = top_cand.score < threshold
            weak_dense_only = (
                top_cand.lexical_rank is None
                and top_cand.dense_score is not None
                and top_cand.dense_score < self.min_dense_similarity
            )
            if below_rrf or weak_dense_only:
                trace_events.append(
                    TraceEvent(
                        trace_id=uuid.uuid4().hex,
                        stage=TraceStage.SELECTED,
                        skill_id="*",
                        outcome=SelectionOutcome.NO_SKILL_NEEDED,
                        detail=(
                            f"Abstained: top={top_cand.skill_id} score={top_cand.score:.5f} "
                            f"dense={top_cand.dense_score}"
                        ),
                    )
                )
                return SelectionDecision(
                    outcome=SelectionOutcome.NO_SKILL_NEEDED,
                    rejected=rejected,
                    suppressed_duplicates=suppressed_duplicates,
                    policy_blocks=policy_blocks,
                    degraded_mode=degraded_mode,
                    trace_events=trace_events,
                )

        # 5. Budget: 1 primary + 0..2 supporting (respecting dependencies & conflicts)
        primary = top_cand
        selected_pkgs: list[tuple[SearchCandidate, SkillPackage | None]] = [(primary, top_pkg)]
        supporting: list[SearchCandidate] = []
        selected_ids = {primary.skill_id}

        def _conflicts_with_selected(cand_id: str, cand_pkg: SkillPackage | None) -> bool:
            cand_conflicts = set(cand_pkg.conflicts_with) if cand_pkg else set()
            for sel_cand, sel_pkg in selected_pkgs:
                if sel_cand.skill_id in cand_conflicts:
                    return True
                if sel_pkg is not None and cand_id in sel_pkg.conflicts_with:
                    return True
            return False

        # Pull in required dependencies of primary first
        if top_pkg is not None and top_pkg.dependencies:
            cand_by_id = {c.skill_id: (c, p) for c, p, _ in deduped[1:]}
            for dep_id in top_pkg.dependencies:
                if len(supporting) >= self.max_supporting:
                    break
                if dep_id in selected_ids:
                    continue
                # Check if forbidden by policy
                dummy_cand = SearchCandidate(
                    skill_id=dep_id,
                    version="",
                    name=dep_id,
                    description="",
                    state=SkillState.ACTIVE,
                    score=0.0,
                )
                if any(
                    _modality_value(r.modality) == PolicyModality.FORBID.value
                    and _rule_matches_candidate(r, dummy_cand)
                    for r in active_policies
                ):
                    continue
                if dep_id in cand_by_id:
                    dc, dp = cand_by_id[dep_id]
                else:
                    dp = self._fetch_pkg(registry, dep_id)
                    if dp is None or dp.state == SkillState.ARCHIVED:
                        continue
                    dc = SearchCandidate(
                        skill_id=dp.skill_id,
                        version=dp.version,
                        name=dp.name,
                        description=dp.description,
                        state=dp.state,
                        score=0.0,
                        matched_via=["dependency"],
                        content_hash=dp.content_hash,
                    )
                if _conflicts_with_selected(dc.skill_id, dp):
                    rejected.append({"skill_id": dc.skill_id, "reason": "conflict_with_selected"})
                    continue
                supporting.append(dc)
                selected_pkgs.append((dc, dp))
                selected_ids.add(dc.skill_id)

        # Fill remaining supporting slots (up to max_supporting) from surviving candidates
        for cand, pkg, is_pref in deduped[1:]:
            if cand.skill_id in selected_ids:
                continue
            if len(supporting) >= self.max_supporting:
                rejected.append({"skill_id": cand.skill_id, "reason": "budget_exceeded"})
                continue
            if _conflicts_with_selected(cand.skill_id, pkg):
                rejected.append({"skill_id": cand.skill_id, "reason": "conflict_with_selected"})
                continue
            # Only include supporting if it actually passes relevance or is policy-preferred
            if not is_pref and not cand.exact_match:
                if cand.score < threshold or (
                    cand.lexical_rank is None
                    and cand.dense_score is not None
                    and cand.dense_score < self.min_dense_similarity
                ):
                    rejected.append({"skill_id": cand.skill_id, "reason": "below_supporting_threshold"})
                    continue
            supporting.append(cand)
            selected_pkgs.append((cand, pkg))
            selected_ids.add(cand.skill_id)

        selected = [primary] + supporting
        for idx, sc in enumerate(selected):
            role = "primary" if idx == 0 else f"supporting_{idx}"
            trace_events.append(
                TraceEvent(
                    trace_id=uuid.uuid4().hex,
                    stage=TraceStage.SELECTED,
                    skill_id=sc.skill_id,
                    version=sc.version,
                    outcome=SelectionOutcome.SELECT,
                    detail=f"role={role} score={sc.score:.5f}",
                    metadata={"role": role},
                )
            )

        return SelectionDecision(
            outcome=SelectionOutcome.SELECT,
            primary=primary,
            supporting=supporting,
            selected=selected,
            rejected=rejected,
            suppressed_duplicates=suppressed_duplicates,
            policy_blocks=policy_blocks,
            degraded_mode=degraded_mode,
            trace_events=trace_events,
        )
