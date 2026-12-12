"""Unit tests for Track D shared primitives/cache and Track E derived lineage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from air_runtime.relations import (
    ApplicationAuthority,
    AuthorityContract,
    AuthorityViolationError,
    DerivationMethod,
    DerivedArtifactRecord,
    DerivedLineageStore,
    RelationCandidate,
    RelationCacheStore,
    RelationKind,
    ResolutionDecision,
    SourceSpan,
    TransformationOp,
    VerificationStatus,
    compute_cache_key,
)


def _make_span(artifact_id: str, content_hash: str = "sha256:abc") -> SourceSpan:
    return SourceSpan(
        artifact_id=artifact_id,
        version="1.0.0",
        content_hash=content_hash,
        rel_path="SKILL.md",
        start_line=1,
        end_line=25,
    )


def _make_candidate(
    candidate_id: str = "cand-1",
    kind: RelationKind = RelationKind.CONFLICTS_WITH,
    derivation_method: DerivationMethod = DerivationMethod.INFERRED_LLM,
    verification_status: VerificationStatus = VerificationStatus.CANDIDATE,
    application_authority: ApplicationAuthority = ApplicationAuthority.ADVISORY,
) -> RelationCandidate:
    return RelationCandidate(
        candidate_id=candidate_id,
        kind=kind,
        source_span=_make_span("skill-a", "sha256:aaa"),
        target_span=_make_span("skill-b", "sha256:bbb"),
        condition_expr="host.os == 'windows'",
        derivation_method=derivation_method,
        verification_status=verification_status,
        application_authority=application_authority,
        rationale="test rationale",
        provenance={"trace_id": "tr-1"},
        created_at="2026-12-13T00:00:00Z",
    )


class TestSharedEnumsAndAuthorityContract(unittest.TestCase):
    def test_enums_have_expected_members(self) -> None:
        self.assertEqual(
            {k.value for k in RelationKind},
            {
                "REQUIRES",
                "CONFLICTS_WITH",
                "DUPLICATES",
                "SPECIALIZES",
                "EXTENDS",
                "ALTERNATIVE_TO",
                "SUPERSEDES",
                "VERIFIES",
                "IMPLEMENTS_CAPABILITY",
            },
        )
        self.assertEqual(
            {m.value for m in DerivationMethod},
            {"EXPLICIT", "DETERMINISTIC", "INFERRED_LLM", "HUMAN_VERIFIED"},
        )
        self.assertEqual(
            {s.value for s in VerificationStatus},
            {"CANDIDATE", "VERIFIED", "REJECTED", "STALE"},
        )
        self.assertEqual(
            {a.value for a in ApplicationAuthority},
            {"ADVISORY", "OPERATIONAL_DELEGATED", "HARD_NORMATIVE"},
        )
        self.assertEqual(
            {op.value for op in TransformationOp},
            {"ATOMIZE", "CONSOLIDATE", "MODULARIZE", "REPAIR", "COMPRESS", "EXTRACT"},
        )

    def test_authority_contract_defaults_and_blocks_inferred_llm_hard_normative(self) -> None:
        contract = AuthorityContract(
            actor_id="semantic_resolver",
            max_authority=ApplicationAuthority.HARD_NORMATIVE,
        )
        self.assertFalse(contract.can_expand_normative)

        inferred_candidate = _make_candidate(
            derivation_method=DerivationMethod.INFERRED_LLM,
            verification_status=VerificationStatus.CANDIDATE,
            application_authority=ApplicationAuthority.ADVISORY,
        )
        with self.assertRaises(AuthorityViolationError):
            contract.validate_candidate_application(
                inferred_candidate,
                target_authority=ApplicationAuthority.HARD_NORMATIVE,
            )

        # Even with can_expand_normative=True, unverified INFERRED_LLM CANDIDATE is NEVER HARD_NORMATIVE
        permissive_contract = AuthorityContract(
            actor_id="curator",
            max_authority=ApplicationAuthority.HARD_NORMATIVE,
            can_expand_normative=True,
            allowed_operations=("promote_rule",),
        )
        with self.assertRaises(AuthorityViolationError):
            permissive_contract.validate_candidate_application(
                inferred_candidate,
                target_authority=ApplicationAuthority.HARD_NORMATIVE,
            )

    def test_authority_contract_blocks_normative_expansion_without_flag(self) -> None:
        contract = AuthorityContract(
            actor_id="resolver",
            max_authority=ApplicationAuthority.HARD_NORMATIVE,
            can_expand_normative=False,
        )
        verified_advisory = _make_candidate(
            derivation_method=DerivationMethod.HUMAN_VERIFIED,
            verification_status=VerificationStatus.VERIFIED,
            application_authority=ApplicationAuthority.ADVISORY,
        )
        with self.assertRaises(AuthorityViolationError):
            contract.authorize_normative_expansion(verified_advisory)

        with self.assertRaises(AuthorityViolationError):
            contract.validate_candidate_application(
                verified_advisory,
                target_authority=ApplicationAuthority.HARD_NORMATIVE,
            )

    def test_authority_contract_permits_operational_delegated_within_scope(self) -> None:
        contract = AuthorityContract(
            actor_id="runtime_gate",
            max_authority=ApplicationAuthority.OPERATIONAL_DELEGATED,
            can_expand_normative=False,
            allowed_operations=("rank_preferences", "propose_candidate"),
        )
        candidate = _make_candidate(
            derivation_method=DerivationMethod.DETERMINISTIC,
            verification_status=VerificationStatus.VERIFIED,
            application_authority=ApplicationAuthority.OPERATIONAL_DELEGATED,
        )

        applied = contract.validate_candidate_application(
            candidate,
            target_authority=ApplicationAuthority.OPERATIONAL_DELEGATED,
            operation="rank_preferences",
        )
        self.assertEqual(applied, ApplicationAuthority.OPERATIONAL_DELEGATED)

        # Operation outside allowed_operations is blocked
        with self.assertRaises(AuthorityViolationError):
            contract.validate_candidate_application(
                candidate,
                target_authority=ApplicationAuthority.OPERATIONAL_DELEGATED,
                operation="block_delivery",
            )

        # Exceeding max_authority is blocked
        with self.assertRaises(AuthorityViolationError):
            contract.validate_candidate_application(
                candidate,
                target_authority=ApplicationAuthority.HARD_NORMATIVE,
            )


class TestRelationCacheStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "relations.sqlite"
        self.store = RelationCacheStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_candidate_round_trip(self) -> None:
        cand = _make_candidate("cand-rt")
        self.store.put_candidate(cand)
        loaded = self.store.get_candidate("cand-rt")
        self.assertEqual(loaded, cand)
        self.assertIsNone(self.store.get_candidate("missing"))

    def test_cache_key_nine_component_sensitivity(self) -> None:
        base_args = {
            "artifact_hashes": {"skill-a": "h1", "skill-b": "h2"},
            "overlay_order": ["global", "project:p1"],
            "scope_identity": {"scope": "project", "project_id": "p1", "profile_id": "def"},
            "vocab_version": "v2.0",
            "authority_id": "auth-1",
            "resolver_version": "res-1.0",
            "rule_set_hash": "rules-abc",
            "facts_hash": "facts-xyz",
            "session_generation": 1,
        }
        base_key = compute_cache_key(**base_args)
        self.assertEqual(base_key, self.store.compute_cache_key(**base_args))

        mutations = [
            {"artifact_hashes": {"skill-a": "h1-new", "skill-b": "h2"}},
            {"overlay_order": ["project:p1", "global"]},
            {"scope_identity": {"scope": "project", "project_id": "p2", "profile_id": "def"}},
            {"vocab_version": "v2.1"},
            {"authority_id": "auth-2"},
            {"resolver_version": "res-1.1"},
            {"rule_set_hash": "rules-def"},
            {"facts_hash": "facts-999"},
            {"session_generation": 2},
        ]
        seen_keys = {base_key}
        for patch in mutations:
            mutated = {**base_args, **patch}
            mutated_key = compute_cache_key(**mutated)
            self.assertNotIn(mutated_key, seen_keys, f"Collision for patch {patch}")
            seen_keys.add(mutated_key)

            # Fail-closed on cache miss for mutated key
            self.assertIsNone(self.store.get_decision(mutated_key))

    def test_put_get_and_reverse_dependency_invalidation(self) -> None:
        key_dep = compute_cache_key(
            {"skill-a": "h1", "skill-b": "h2"},
            ["global"],
            "project:p1",
            "v2",
            "auth-1",
            "res-1",
            "rs-1",
            "f-1",
            1,
        )
        key_unrelated = compute_cache_key(
            {"skill-c": "h3"},
            ["global"],
            "project:p1",
            "v2",
            "auth-1",
            "res-1",
            "rs-1",
            "f-1",
            1,
        )

        dec_dep = ResolutionDecision(
            decision_id="dec-1",
            cache_key=key_dep,
            outcome="ALLOW",
            selected_ids=["skill-a"],
            blocked_reasons=[],
            applied_candidates=["cand-1"],
            authority_used=ApplicationAuthority.OPERATIONAL_DELEGATED,
            resolved_at="2026-12-13T00:00:00Z",
        )
        dec_unrelated = ResolutionDecision(
            decision_id="dec-2",
            cache_key=key_unrelated,
            outcome="ALLOW",
            selected_ids=["skill-c"],
            blocked_reasons=[],
            applied_candidates=[],
            authority_used=ApplicationAuthority.ADVISORY,
            resolved_at="2026-12-13T00:00:00Z",
        )

        self.store.put_decision(dec_dep, dependency_keys=["skill-a", "skill-b"])
        self.store.put_decision(dec_unrelated, dependency_keys=["skill-c"])

        self.assertEqual(self.store.get_decision(key_dep), dec_dep)
        self.assertEqual(self.store.get_decision(key_unrelated), dec_unrelated)

        invalidated_count = self.store.invalidate_artifact("skill-a")
        self.assertEqual(invalidated_count, 1)

        # Fail-closed: invalidated decision returns None, never ALLOW
        self.assertIsNone(self.store.get_decision(key_dep))
        # Unrelated decision remains valid
        self.assertEqual(self.store.get_decision(key_unrelated), dec_unrelated)
        # Re-invalidating already stale artifact returns 0
        self.assertEqual(self.store.invalidate_artifact("skill-a"), 0)


class TestDerivedLineageStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lineage.sqlite"
        self.store = DerivedLineageStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_one_to_n_atomization_preserves_last_known_good(self) -> None:
        part_a = self.store.record_transformation(
            derived_id="part_a",
            version="1.0.0",
            op=TransformationOp.ATOMIZE,
            source_hashes={"monolith": "sha256:m1"},
            patch_intents=[{"op": "append_rule", "semantic_anchor": "## Safety"}],
            active_revision="rev-a-lkg",
        )
        part_b = self.store.record_transformation(
            derived_id="part_b",
            version="1.0.0",
            op=TransformationOp.ATOMIZE,
            source_hashes={"monolith": "sha256:m1"},
            patch_intents=[{"op": "localize_ru", "semantic_anchor": "## Intro"}],
            active_revision="rev-b-lkg",
        )
        unrelated = self.store.record_transformation(
            derived_id="other_derived",
            version="1.0.0",
            op=TransformationOp.REPAIR,
            source_hashes={"other_skill": "sha256:o1"},
            patch_intents=[],
            active_revision="rev-other-lkg",
        )
        self.assertIsInstance(part_a, DerivedArtifactRecord)
        self.assertEqual(part_b.status, "active")
        self.assertEqual(unrelated.status, "active")

        outcomes = self.store.reconcile_upstream_update(
            source_skill_id="monolith",
            old_hash="sha256:m1",
            new_hash="sha256:m2",
        )
        self.assertEqual([o.derived_id for o in outcomes], ["part_a", "part_b"])
        for outcome in outcomes:
            self.assertEqual(outcome.status, "staged_conflict")
            self.assertEqual(outcome.op, TransformationOp.ATOMIZE)

        loaded_a = self.store.get_derived_artifact("part_a")
        loaded_b = self.store.get_derived_artifact("part_b")
        loaded_other = self.store.get_derived_artifact("other_derived")
        assert loaded_a is not None and loaded_b is not None and loaded_other is not None

        self.assertEqual(loaded_a.status, "staged_conflict")
        self.assertEqual(loaded_a.active_revision, "rev-a-lkg")
        self.assertEqual(loaded_b.status, "staged_conflict")
        self.assertEqual(loaded_b.active_revision, "rev-b-lkg")
        self.assertEqual(loaded_other.status, "active")
        self.assertEqual(loaded_other.active_revision, "rev-other-lkg")

    def test_n_to_one_consolidation_stages_conflict_on_single_upstream_change(self) -> None:
        self.store.record_transformation(
            derived_id="merged",
            version="2.0.0",
            op=TransformationOp.CONSOLIDATE,
            source_hashes={"s1": "sha256:111", "s2": "sha256:222"},
            patch_intents=[{"op": "replace_span", "semantic_anchor": "## Rules"}],
            active_revision="rev-merged-lkg",
        )

        # Unchanged hash is a no-op
        self.assertEqual(
            self.store.reconcile_upstream_update("s1", "sha256:111", "sha256:111"),
            [],
        )

        outcomes = self.store.reconcile_upstream_update("s1", "sha256:111", "sha256:111-v2")
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].derived_id, "merged")
        self.assertEqual(outcomes[0].status, "staged_conflict")
        self.assertEqual(outcomes[0].active_revision, "rev-merged-lkg")
        self.assertEqual(outcomes[0].affected_sources, {"s1": "sha256:111", "s2": "sha256:222"})

        loaded = self.store.get_derived_artifact("merged")
        assert loaded is not None
        self.assertEqual(loaded.status, "staged_conflict")
        self.assertEqual(loaded.active_revision, "rev-merged-lkg")


if __name__ == "__main__":
    unittest.main()
