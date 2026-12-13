"""Selection Gate: Policy > Skill enforcement, deduplication, budget, and calibrated abstain."""

from __future__ import annotations

import fnmatch
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Sequence

from .enrichment import enrich_skill_deterministic
from .indexer import SearchCandidate, SearchResult, _extract_domain_tags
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
_DEFAULT_MIN_DENSE_SIMILARITY = 0.50
_DEFAULT_MIN_MODULE_DENSE_SCORE = 0.55
_MAX_SUPPORTING = 2


def _scope_value(scope: Scope | str) -> str:
    return scope.value if isinstance(scope, Scope) else str(scope).lower()


def _modality_value(modality: PolicyModality | str) -> str:
    return modality.value if isinstance(modality, PolicyModality) else str(modality).lower()


def _source_type_value(source_type: PolicySourceType | str) -> str:
    return source_type.value if isinstance(source_type, PolicySourceType) else str(source_type).lower()


def _effective_dense_score(cand: SearchCandidate) -> float | None:
    scores = [c for c in (cand.dense_score, cand.best_module_dense_score) if c is not None]
    return max(scores) if scores else None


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


def _merge_domain_tags(*tag_lists: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tags in tag_lists:
        for tag in tags:
            cleaned = str(tag).strip()
            if not cleaned:
                continue
            low = cleaned.lower()
            if low not in seen:
                seen.add(low)
                out.append(cleaned)
    return out


@dataclass(frozen=True)
class SelectionDecision:
    """Complete, traceable decision produced by SelectionGate."""

    outcome: SelectionOutcome
    primary: SearchCandidate | None = None
    supporting: list[SearchCandidate] = field(default_factory=list)
    selected: list[SearchCandidate] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    rejection_reasons: list[dict[str, Any]] = field(default_factory=list)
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
        min_module_dense_score: float = _DEFAULT_MIN_MODULE_DENSE_SCORE,
    ) -> None:
        self.abstain_threshold = float(abstain_threshold)
        self.min_dense_similarity = float(min_dense_similarity)
        self.max_supporting = int(max_supporting)
        self.min_module_dense_score = float(min_module_dense_score)

    def _fetch_pkg(
        self,
        registry: SkillsRegistry | None,
        skill_id: str,
        version: str | None = None,
        active_only: bool = True,
    ) -> SkillPackage | None:
        if registry is None:
            return None
        try:
            return registry.get_skill(skill_id, version=version, active_only=active_only)
        except SkillNotFoundError:
            return None

    def _fetch_effective_pkg(
        self,
        registry: SkillsRegistry | None,
        skill_id: str,
        version: str | None = None,
        active_only: bool = True,
    ) -> SkillPackage | None:
        if registry is None:
            return None
        try:
            return registry.get_effective_skill(
                skill_id, version=version, active_only=active_only
            )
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

    def _effective_domain_tags(
        self,
        cand: SearchCandidate,
        pkg: SkillPackage | None,
        registry: SkillsRegistry | None,
    ) -> list[str]:
        explicit_pkg_tags = _extract_domain_tags(pkg) if pkg is not None else []
        det_tags: list[str] = []
        if registry is not None:
            enriched_dict = registry.get_enriched_metadata(cand.skill_id, cand.version)
            if isinstance(enriched_dict, dict) and isinstance(enriched_dict.get("domain_tags"), list):
                det_tags = [str(t) for t in enriched_dict["domain_tags"]]
        if not det_tags and pkg is not None:
            det_tags = enrich_skill_deterministic(pkg).domain_tags
        return _merge_domain_tags(cand.domain_tags, explicit_pkg_tags, det_tags)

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
            eff_dense = _effective_dense_score(cand)
            trace_events.append(
                TraceEvent(
                    trace_id=uuid.uuid4().hex,
                    stage=TraceStage.RETRIEVED,
                    skill_id=cand.skill_id,
                    version=cand.version,
                    detail=f"score={cand.score:.5f} via={','.join(cand.matched_via)}",
                    metadata={
                        "score": round(cand.score, 6),
                        "dense_score": round(cand.dense_score, 6) if cand.dense_score is not None else None,
                        "best_module_dense_score": (
                            round(cand.best_module_dense_score, 6)
                            if cand.best_module_dense_score is not None
                            else None
                        ),
                        "effective_dense_score": (
                            round(eff_dense, 6) if eff_dense is not None else None
                        ),
                        "min_dense_similarity": round(self.min_dense_similarity, 6),
                        "min_module_dense_score": round(self.min_module_dense_score, 6),
                        "lexical_rank": cand.lexical_rank,
                        "dense_rank": cand.dense_rank,
                        "exact_match": cand.exact_match,
                        "matched_via": list(cand.matched_via),
                    },
                )
            )

        active_policies = [r for r in policies if _rule_in_profile_scopes(r, profile)]
        policy_blocks: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        suppressed_duplicates: list[dict[str, Any]] = []

        def _reject_entry(cand: SearchCandidate, reason: str) -> dict[str, Any]:
            eff_dense = _effective_dense_score(cand)
            return {
                "skill_id": cand.skill_id,
                "reason": reason,
                "score": round(cand.score, 6),
                "dense_score": round(cand.dense_score, 6) if cand.dense_score is not None else None,
                "best_module_dense_score": (
                    round(cand.best_module_dense_score, 6)
                    if cand.best_module_dense_score is not None
                    else None
                ),
                "effective_dense_score": (
                    round(eff_dense, 6) if eff_dense is not None else None
                ),
                "min_dense_similarity": round(self.min_dense_similarity, 6),
                "min_module_dense_score": round(self.min_module_dense_score, 6),
                "lexical_rank": cand.lexical_rank,
                "dense_rank": cand.dense_rank,
            }

        # 1. Policy > Skill and lifecycle eligibility check on all candidates
        surviving: list[tuple[SearchCandidate, SkillPackage | None, bool, bool]] = []
        matched_require_rule_ids: set[str] = set()
        for cand in search_result.candidates:
            pkg = self._fetch_effective_pkg(registry, cand.skill_id, cand.version, active_only=False)
            if pkg is None:
                pkg = self._fetch_pkg(registry, cand.skill_id, cand.version, active_only=False)
            effective_state = pkg.state if pkg is not None else cand.state
            if cand.state != SkillState.ACTIVE or effective_state != SkillState.ACTIVE:
                rejected.append(_reject_entry(cand, f"ineligible_state:{effective_state.value}"))
                continue
            if pkg is not None and bool(pkg.provenance.get("overlay_disabled", False)):
                rejected.append(_reject_entry(cand, "overlay_disabled"))
                continue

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
                    matched_require_rule_ids.add(rule.rule_id)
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
                        rejection_reasons=list(rejected),
                        policy_blocks=policy_blocks,
                        escalation_reason=reason,
                        degraded_mode=degraded_mode,
                        trace_events=trace_events,
                    )
                return SelectionDecision(
                    outcome=SelectionOutcome.BLOCKED_RESOLUTION,
                    rejected=rejected,
                    rejection_reasons=list(rejected),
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
                rejected.append(_reject_entry(cand, f"policy_forbid:{rule.rule_id}:{rule.reason}"))
                continue

            effective_tags = self._effective_domain_tags(cand, pkg, registry)
            effective_tags_lower = {t.lower() for t in effective_tags}

            if (
                profile is not None
                and profile.forbidden_tags
                and effective_tags_lower
                and not require_rules
            ):
                forbidden_lower = {t.strip().lower() for t in profile.forbidden_tags if str(t).strip()}
                if effective_tags_lower & forbidden_lower:
                    rejected.append(_reject_entry(cand, "forbidden_profile_tag"))
                    continue

            # Profile out-of-profile check: opt-in strict_profile=True or legacy allow_out_of_profile=False
            if (
                profile is not None
                and profile.domain_tags
                and not ({t.lower() for t in profile.domain_tags} & effective_tags_lower)
                and not cand.exact_match
                and not require_rules
            ):
                if profile.strict_profile:
                    rejected.append(_reject_entry(cand, "out_of_profile"))
                    continue
                if effective_tags_lower and not profile.allow_out_of_profile:
                    rejected.append(_reject_entry(cand, "out_of_profile_disallowed"))
                    continue

            is_required = bool(require_rules)
            is_preferred = bool(prefer_rules)
            surviving.append((cand, pkg, is_required, is_preferred))

        # 1b. Enforce REQUIRE policy rules even if the required skill was NOT in top-K results
        for rule in active_policies:
            if _modality_value(rule.modality) != PolicyModality.REQUIRE.value:
                continue
            if rule.rule_id in matched_require_rule_ids:
                continue

            pat = rule.target_pattern.strip().lower()
            req_pkg: SkillPackage | None = None
            if registry is not None and pat:
                direct = self._fetch_effective_pkg(registry, rule.target_pattern.strip(), active_only=True)
                if (
                    direct is not None
                    and direct.state == SkillState.ACTIVE
                    and not bool(direct.provenance.get("overlay_disabled", False))
                ):
                    req_pkg = direct
                else:
                    for p in registry.list_skills(include_archived=False):
                        if p.state != SkillState.ACTIVE:
                            continue
                        eff_p = self._fetch_effective_pkg(registry, p.skill_id, active_only=True)
                        if (
                            eff_p is None
                            or eff_p.state != SkillState.ACTIVE
                            or bool(eff_p.provenance.get("overlay_disabled", False))
                        ):
                            continue
                        if fnmatch.fnmatchcase(eff_p.skill_id.lower(), pat) or fnmatch.fnmatchcase(
                            eff_p.name.lower(), pat
                        ):
                            req_pkg = eff_p
                            break

            if req_pkg is None:
                reason = f"Required skill missing or inactive for policy {rule.rule_id}: {rule.target_pattern}"
                policy_blocks.append(
                    {
                        "skill_id": rule.target_pattern,
                        "rule_id": rule.rule_id,
                        "modality": PolicyModality.REQUIRE.value,
                        "reason": reason,
                    }
                )
                return SelectionDecision(
                    outcome=SelectionOutcome.BLOCKED_RESOLUTION,
                    rejected=rejected,
                    rejection_reasons=list(rejected),
                    policy_blocks=policy_blocks,
                    escalation_skill="instruction-conflict-resolution",
                    escalation_reason=reason,
                    degraded_mode=degraded_mode,
                    trace_events=trace_events,
                )

            synth_cand = SearchCandidate(
                skill_id=req_pkg.skill_id,
                version=req_pkg.version,
                name=req_pkg.name,
                description=req_pkg.description,
                state=req_pkg.state,
                score=1.0,
                matched_via=["policy_require"],
                content_hash=req_pkg.content_hash,
            )
            forbid_hit = [
                r
                for r in active_policies
                if _modality_value(r.modality) == PolicyModality.FORBID.value
                and _rule_matches_candidate(r, synth_cand)
            ]
            if forbid_hit:
                reason = (
                    f"Conflicting policy rules for {req_pkg.skill_id}: "
                    f"require({rule.rule_id}) vs forbid({forbid_hit[0].rule_id})"
                )
                policy_blocks.append(
                    {
                        "skill_id": req_pkg.skill_id,
                        "rule_id": forbid_hit[0].rule_id,
                        "modality": "conflict",
                        "reason": reason,
                    }
                )
                return SelectionDecision(
                    outcome=SelectionOutcome.BLOCKED_RESOLUTION,
                    rejected=rejected,
                    rejection_reasons=list(rejected),
                    policy_blocks=policy_blocks,
                    escalation_skill="instruction-conflict-resolution",
                    escalation_reason=reason,
                    degraded_mode=degraded_mode,
                    trace_events=trace_events,
                )

            surviving.append((synth_cand, req_pkg, True, False))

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
                rejection_reasons=list(rejected),
                policy_blocks=policy_blocks,
                degraded_mode=degraded_mode,
                trace_events=trace_events,
            )

        # 2. Sort by (policy_required, policy_preferred, score, pinned) so REQUIRE never loses to PREFER
        def _rank_key(item: tuple[SearchCandidate, SkillPackage | None, bool, bool]) -> tuple[int, int, float, int]:
            cand, pkg, is_req, is_pref = item
            pinned = 1 if (pkg is not None and pkg.pinned) else 0
            return (1 if is_req else 0, 1 if is_pref else 0, cand.score, pinned)

        surviving.sort(key=_rank_key, reverse=True)

        # 3. Deduplicate overlapping/duplicate skills (never let non-REQUIRE suppress REQUIRE)
        deduped: list[tuple[SearchCandidate, SkillPackage | None, bool, bool]] = []
        seen_names: dict[str, int] = {}
        seen_hashes: dict[str, int] = {}
        seen_ids: dict[str, int] = {}
        seen_dup_keys: dict[str, int] = {}

        for cand, pkg, is_req, is_pref in surviving:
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
                kept_cand, kept_pkg, kept_req, kept_pref = deduped[dup_idx]
                cand_pinned = bool(pkg is not None and pkg.pinned)
                kept_pinned = bool(kept_pkg is not None and kept_pkg.pinned)
                if (is_req and not kept_req) or (
                    cand_pinned and not kept_pinned and not kept_pref and not kept_req
                ):
                    deduped[dup_idx] = (cand, pkg, is_req, is_pref)
                    seen_ids[cand.skill_id] = dup_idx
                    seen_names[norm_name] = dup_idx
                    if cand.content_hash:
                        seen_hashes[cand.content_hash] = dup_idx
                    if dup_key:
                        seen_dup_keys[dup_key] = dup_idx
                    suppressed_duplicates.append(
                        {
                            "skill_id": kept_cand.skill_id,
                            "kept_skill_id": cand.skill_id,
                            "reason": (
                                "duplicate_skill_require_preferred"
                                if is_req and not kept_req
                                else "duplicate_skill_pinned_preferred"
                            ),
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
            deduped.append((cand, pkg, is_req, is_pref))

        # 4. Calibrated per-candidate confidence filtering (never abort list on weak rank #1)
        eligible: list[tuple[SearchCandidate, SkillPackage | None, bool, bool]] = []
        for cand, pkg, is_req, is_pref in deduped:
            if not cand.exact_match and not is_req and not is_pref:
                below_rrf = cand.score < threshold
                has_dense = (
                    cand.dense_score is not None
                    or cand.best_module_dense_score is not None
                )
                passes_dense = (
                    (
                        cand.dense_score is not None
                        and cand.dense_score >= self.min_dense_similarity
                    )
                    or (
                        cand.best_module_dense_score is not None
                        and cand.best_module_dense_score >= self.min_module_dense_score
                    )
                )
                weak_dense = has_dense and not passes_dense
                if below_rrf or weak_dense:
                    reason = "below_dense_threshold" if weak_dense else "below_rrf_threshold"
                    rejected.append(_reject_entry(cand, reason))
                    continue
            eligible.append((cand, pkg, is_req, is_pref))

        if not eligible:
            top_cand = deduped[0][0]
            trace_events.append(
                TraceEvent(
                    trace_id=uuid.uuid4().hex,
                    stage=TraceStage.SELECTED,
                    skill_id="*",
                    outcome=SelectionOutcome.NO_SKILL_NEEDED,
                    detail=(
                        f"Abstained: top={top_cand.skill_id} score={top_cand.score:.5f} "
                        f"dense={top_cand.dense_score} "
                        f"best_mod_dense={top_cand.best_module_dense_score}"
                    ),
                )
            )
            return SelectionDecision(
                outcome=SelectionOutcome.NO_SKILL_NEEDED,
                rejected=rejected,
                rejection_reasons=list(rejected),
                suppressed_duplicates=suppressed_duplicates,
                policy_blocks=policy_blocks,
                degraded_mode=degraded_mode,
                trace_events=trace_events,
            )

        # 5. Budget: REQUIRE skills placed first (never evicted by PREFER/budget), then 1 primary + 0..2 supporting
        required_items = [(c, p) for c, p, is_req, _ in eligible if is_req]
        other_items = [(c, p) for c, p, is_req, _ in eligible if not is_req]

        selected_pkgs: list[tuple[SearchCandidate, SkillPackage | None]] = []
        supporting: list[SearchCandidate] = []
        selected_ids: set[str] = set()

        def _conflicts_with_selected(cand_id: str, cand_pkg: SkillPackage | None) -> bool:
            cand_conflicts = set(cand_pkg.conflicts_with) if cand_pkg else set()
            for sel_cand, sel_pkg in selected_pkgs:
                if sel_cand.skill_id in cand_conflicts:
                    return True
                if sel_pkg is not None and cand_id in sel_pkg.conflicts_with:
                    return True
            return False

        if required_items:
            primary, top_pkg = required_items[0]
            selected_pkgs.append((primary, top_pkg))
            selected_ids.add(primary.skill_id)
            for req_cand, req_pkg in required_items[1:]:
                if req_cand.skill_id in selected_ids:
                    continue
                if _conflicts_with_selected(req_cand.skill_id, req_pkg):
                    rejected.append(_reject_entry(req_cand, "conflict_with_selected"))
                    continue
                supporting.append(req_cand)
                selected_pkgs.append((req_cand, req_pkg))
                selected_ids.add(req_cand.skill_id)
        else:
            primary, top_pkg = other_items[0]
            selected_pkgs.append((primary, top_pkg))
            selected_ids.add(primary.skill_id)
            other_items = other_items[1:]

        # Resolve mandatory transitive dependencies across all selected skills (BFS with cycle detection)
        cand_by_id = {c.skill_id: (c, p) for c, p in other_items}
        expanded_deps: set[str] = set()

        def _blocked_resolution(reason: str) -> SelectionDecision:
            return SelectionDecision(
                outcome=SelectionOutcome.BLOCKED_RESOLUTION,
                rejected=rejected,
                rejection_reasons=list(rejected),
                suppressed_duplicates=suppressed_duplicates,
                policy_blocks=policy_blocks,
                escalation_skill="instruction-conflict-resolution",
                escalation_reason=reason,
                degraded_mode=degraded_mode,
                trace_events=trace_events,
            )

        def _resolve_transitive_deps(
            seeds: Sequence[tuple[str, SkillPackage | None]],
        ) -> SelectionDecision | None:
            queue: deque[tuple[str, SkillPackage | None]] = deque(seeds)
            while queue:
                parent_id, parent_pkg = queue.popleft()
                if parent_id in expanded_deps:
                    continue
                expanded_deps.add(parent_id)
                if parent_pkg is None or not parent_pkg.dependencies:
                    continue
                for raw_dep_id in parent_pkg.dependencies:
                    dep_id = str(raw_dep_id).strip()
                    if not dep_id:
                        continue
                    if dep_id in selected_ids:
                        if dep_id not in expanded_deps:
                            existing_pkg = next(
                                (sp for sc, sp in selected_pkgs if sc.skill_id == dep_id),
                                None,
                            )
                            queue.append((dep_id, existing_pkg))
                        continue

                    dp: SkillPackage | None = None
                    dc: SearchCandidate | None = None
                    if registry is not None:
                        dp = self._fetch_effective_pkg(registry, dep_id, active_only=True)
                        if dp is None:
                            inactive_pkg = self._fetch_effective_pkg(registry, dep_id, active_only=False)
                            cause = (
                                f"inactive_state:{inactive_pkg.state.value}"
                                if inactive_pkg is not None
                                else "missing"
                            )
                            reason = (
                                f"Mandatory dependency {dep_id!r} of {parent_id!r} is unavailable ({cause})"
                            )
                            rejected.append({"skill_id": dep_id, "reason": f"missing_dependency:{cause}"})
                            return _blocked_resolution(reason)
                        if dp.state != SkillState.ACTIVE or bool(dp.provenance.get("overlay_disabled", False)):
                            cause = (
                                "overlay_disabled"
                                if bool(dp.provenance.get("overlay_disabled", False))
                                else f"inactive_state:{dp.state.value}"
                            )
                            reason = (
                                f"Mandatory dependency {dep_id!r} of {parent_id!r} is unavailable ({cause})"
                            )
                            rejected.append({"skill_id": dep_id, "reason": f"blocked_dependency:{cause}"})
                            return _blocked_resolution(reason)
                        if dep_id in cand_by_id:
                            dc = cand_by_id[dep_id][0]
                        else:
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
                    elif dep_id in cand_by_id:
                        dc, dp = cand_by_id[dep_id]
                    else:
                        reason = f"Mandatory dependency {dep_id!r} of {parent_id!r} is unavailable (missing)"
                        rejected.append({"skill_id": dep_id, "reason": "missing_dependency:missing"})
                        return _blocked_resolution(reason)

                    forbid_dep = [
                        r
                        for r in active_policies
                        if _modality_value(r.modality) == PolicyModality.FORBID.value
                        and _rule_matches_candidate(r, dc)
                    ]
                    if forbid_dep:
                        rule = forbid_dep[0]
                        reason = (
                            f"Mandatory dependency {dc.skill_id!r} of {parent_id!r} "
                            f"is forbidden by policy {rule.rule_id}: {rule.reason}"
                        )
                        policy_blocks.append(
                            {
                                "skill_id": dc.skill_id,
                                "rule_id": rule.rule_id,
                                "modality": PolicyModality.FORBID.value,
                                "source_type": _source_type_value(rule.source_type),
                                "reason": rule.reason,
                            }
                        )
                        rejected.append(_reject_entry(dc, f"policy_forbid:{rule.rule_id}:{rule.reason}"))
                        return _blocked_resolution(reason)

                    if _conflicts_with_selected(dc.skill_id, dp):
                        reason = (
                            f"Mandatory dependency {dc.skill_id!r} of {parent_id!r} "
                            "conflicts with an already-selected skill"
                        )
                        rejected.append(_reject_entry(dc, "conflict_with_selected"))
                        return _blocked_resolution(reason)

                    supporting.append(dc)
                    selected_pkgs.append((dc, dp))
                    selected_ids.add(dc.skill_id)
                    queue.append((dc.skill_id, dp))
            return None

        blocked_dep = _resolve_transitive_deps([(sc.skill_id, sp) for sc, sp in selected_pkgs])
        if blocked_dep is not None:
            return blocked_dep

        # Fill remaining supporting slots (up to max_supporting) from non-required surviving candidates
        for cand, pkg in other_items:
            if cand.skill_id in selected_ids:
                continue
            if len(supporting) >= self.max_supporting:
                rejected.append(_reject_entry(cand, "budget_exceeded"))
                continue
            if _conflicts_with_selected(cand.skill_id, pkg):
                rejected.append(_reject_entry(cand, "conflict_with_selected"))
                continue
            supporting.append(cand)
            selected_pkgs.append((cand, pkg))
            selected_ids.add(cand.skill_id)
            blocked_dep = _resolve_transitive_deps([(cand.skill_id, pkg)])
            if blocked_dep is not None:
                return blocked_dep

        selected = [primary] + supporting

        # 6. Strict REQUIRE postcondition: every active REQUIRE rule must be satisfied in final selected set
        for rule in active_policies:
            if _modality_value(rule.modality) != PolicyModality.REQUIRE.value:
                continue
            if not any(_rule_matches_candidate(rule, sc) for sc in selected):
                reason = (
                    f"Required skill for policy {rule.rule_id} ({rule.target_pattern}) "
                    "not satisfied in final selected set"
                )
                policy_blocks.append(
                    {
                        "skill_id": rule.target_pattern,
                        "rule_id": rule.rule_id,
                        "modality": PolicyModality.REQUIRE.value,
                        "reason": reason,
                    }
                )
                return SelectionDecision(
                    outcome=SelectionOutcome.BLOCKED_RESOLUTION,
                    rejected=rejected,
                    rejection_reasons=list(rejected),
                    suppressed_duplicates=suppressed_duplicates,
                    policy_blocks=policy_blocks,
                    escalation_skill="instruction-conflict-resolution",
                    escalation_reason=reason,
                    degraded_mode=degraded_mode,
                    trace_events=trace_events,
                )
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
            rejection_reasons=list(rejected),
            suppressed_duplicates=suppressed_duplicates,
            policy_blocks=policy_blocks,
            degraded_mode=degraded_mode,
            trace_events=trace_events,
        )
