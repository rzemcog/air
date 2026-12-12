"""Unit tests for the Schema v1 Policy Runtime and 4-valued Predicate Engine."""

from __future__ import annotations

import hashlib
import unittest
from enum import Enum

from air_runtime.models import PolicyModality, Scope
from air_runtime.policy_engine import (
    EvalDiagnostic,
    EvalResult,
    FactContext,
    FactSchema,
    FactType,
    JsonLogic4Evaluator,
    OperationObligation,
    PolicyCompilationError,
    PolicyEngine,
    SchemaV1PolicyRule,
    TruthValue,
    TypedCelCompiler,
    TypedCelEvaluator,
    UnsupportedModalityError,
    Vocabulary,
    normalize_path,
    truth_and,
    truth_not,
    truth_or,
)


class _LegacyModality(str, Enum):
    PERMIT = "PERMIT"


class TestFourValuedTruthTables(unittest.TestCase):
    def setUp(self) -> None:
        self.vocab = Vocabulary(
            {
                "t": FactType.BOOL,
                "f": FactType.BOOL,
                "n": FactType.INT,
                "s": FactType.STR,
                "tags": FactType.LIST,
            }
        )
        self.ctx = FactContext(
            facts={"t": True, "f": False, "n": 10, "s": "ok", "tags": ["a", "b"]},
            vocabulary=self.vocab,
        )
        self.jl = JsonLogic4Evaluator()
        self.cel = TypedCelEvaluator()
        self.compiler = TypedCelCompiler()

    def _assert_both(self, jl_expr: object, cel_expr: str, expected: TruthValue) -> None:
        jl_res = self.jl.evaluate(jl_expr, self.ctx)
        cel_res = self.cel.evaluate(cel_expr, self.ctx)
        compiled_res = self.jl.evaluate(self.compiler.compile(cel_expr), self.ctx)
        self.assertEqual(jl_res.value, expected, f"JsonLogic4 mismatch for {jl_expr!r}: {jl_res}")
        self.assertEqual(cel_res.value, expected, f"TypedCel mismatch for {cel_expr!r}: {cel_res}")
        self.assertEqual(compiled_res.value, expected, f"Compiled IR mismatch for {cel_expr!r}")

    def test_not_truth_table(self) -> None:
        self._assert_both({"!": {"var": "t"}}, "!t", TruthValue.FALSE)
        self._assert_both({"!": {"var": "f"}}, "!f", TruthValue.TRUE)
        self._assert_both({"!": {"var": "missing_x"}}, "!missing_x", TruthValue.UNKNOWN)
        self._assert_both({"!": {"var": "n"}}, "!n", TruthValue.ERROR)

    def test_and_4x4_truth_table(self) -> None:
        t = EvalResult(TruthValue.TRUE)
        f = EvalResult(TruthValue.FALSE)
        u = EvalResult(TruthValue.UNKNOWN, unknown_facts=("x",))
        e = EvalResult(TruthValue.ERROR, EvalDiagnostic("TYPE_MISMATCH", "err"))

        expected_matrix = {
            (TruthValue.TRUE, TruthValue.TRUE): TruthValue.TRUE,
            (TruthValue.TRUE, TruthValue.FALSE): TruthValue.FALSE,
            (TruthValue.TRUE, TruthValue.UNKNOWN): TruthValue.UNKNOWN,
            (TruthValue.TRUE, TruthValue.ERROR): TruthValue.ERROR,
            (TruthValue.FALSE, TruthValue.TRUE): TruthValue.FALSE,
            (TruthValue.FALSE, TruthValue.FALSE): TruthValue.FALSE,
            (TruthValue.FALSE, TruthValue.UNKNOWN): TruthValue.FALSE,
            (TruthValue.FALSE, TruthValue.ERROR): TruthValue.ERROR,
            (TruthValue.UNKNOWN, TruthValue.TRUE): TruthValue.UNKNOWN,
            (TruthValue.UNKNOWN, TruthValue.FALSE): TruthValue.FALSE,
            (TruthValue.UNKNOWN, TruthValue.UNKNOWN): TruthValue.UNKNOWN,
            (TruthValue.UNKNOWN, TruthValue.ERROR): TruthValue.ERROR,
            (TruthValue.ERROR, TruthValue.TRUE): TruthValue.ERROR,
            (TruthValue.ERROR, TruthValue.FALSE): TruthValue.ERROR,
            (TruthValue.ERROR, TruthValue.UNKNOWN): TruthValue.ERROR,
            (TruthValue.ERROR, TruthValue.ERROR): TruthValue.ERROR,
        }
        vals = [t, f, u, e]
        for left in vals:
            for right in vals:
                res = truth_and(left, right)
                self.assertEqual(res.value, expected_matrix[(left.value, right.value)])

        # End-to-end expression checks
        self._assert_both({"and": [{"var": "f"}, {"var": "missing_x"}]}, "f && missing_x", TruthValue.FALSE)
        self._assert_both({"and": [{"var": "t"}, {"var": "missing_x"}]}, "t && missing_x", TruthValue.UNKNOWN)
        self._assert_both(
            {"and": [{"var": "f"}, {"==": [{"var": "n"}, "bad"]}]},
            'f && (n == "bad")',
            TruthValue.ERROR,
        )

    def test_or_4x4_truth_table(self) -> None:
        t = EvalResult(TruthValue.TRUE)
        f = EvalResult(TruthValue.FALSE)
        u = EvalResult(TruthValue.UNKNOWN, unknown_facts=("x",))
        e = EvalResult(TruthValue.ERROR, EvalDiagnostic("TYPE_MISMATCH", "err"))

        expected_matrix = {
            (TruthValue.TRUE, TruthValue.TRUE): TruthValue.TRUE,
            (TruthValue.TRUE, TruthValue.FALSE): TruthValue.TRUE,
            (TruthValue.TRUE, TruthValue.UNKNOWN): TruthValue.TRUE,
            (TruthValue.TRUE, TruthValue.ERROR): TruthValue.ERROR,
            (TruthValue.FALSE, TruthValue.TRUE): TruthValue.TRUE,
            (TruthValue.FALSE, TruthValue.FALSE): TruthValue.FALSE,
            (TruthValue.FALSE, TruthValue.UNKNOWN): TruthValue.UNKNOWN,
            (TruthValue.FALSE, TruthValue.ERROR): TruthValue.ERROR,
            (TruthValue.UNKNOWN, TruthValue.TRUE): TruthValue.TRUE,
            (TruthValue.UNKNOWN, TruthValue.FALSE): TruthValue.UNKNOWN,
            (TruthValue.UNKNOWN, TruthValue.UNKNOWN): TruthValue.UNKNOWN,
            (TruthValue.UNKNOWN, TruthValue.ERROR): TruthValue.ERROR,
            (TruthValue.ERROR, TruthValue.TRUE): TruthValue.ERROR,
            (TruthValue.ERROR, TruthValue.FALSE): TruthValue.ERROR,
            (TruthValue.ERROR, TruthValue.UNKNOWN): TruthValue.ERROR,
            (TruthValue.ERROR, TruthValue.ERROR): TruthValue.ERROR,
        }
        vals = [t, f, u, e]
        for left in vals:
            for right in vals:
                res = truth_or(left, right)
                self.assertEqual(res.value, expected_matrix[(left.value, right.value)])

        self._assert_both({"or": [{"var": "t"}, {"var": "missing_x"}]}, "t || missing_x", TruthValue.TRUE)
        self._assert_both({"or": [{"var": "f"}, {"var": "missing_x"}]}, "f || missing_x", TruthValue.UNKNOWN)
        self._assert_both(
            {"or": [{"var": "t"}, {"==": [{"var": "n"}, "bad"]}]},
            't || (n == "bad")',
            TruthValue.ERROR,
        )

    def test_comparisons_membership_and_missing(self) -> None:
        self._assert_both({">=": [{"var": "n"}, 5]}, "n >= 5", TruthValue.TRUE)
        self._assert_both({"<": [{"var": "n"}, 5]}, "n < 5", TruthValue.FALSE)
        self._assert_both({"in": ["a", {"var": "tags"}]}, '"a" in tags', TruthValue.TRUE)
        self._assert_both({"in": ["z", {"var": "tags"}]}, '"z" in tags', TruthValue.FALSE)
        self._assert_both({"missing": "missing_x"}, "missing(missing_x)", TruthValue.TRUE)
        self._assert_both({"missing": "t"}, "missing(t)", TruthValue.FALSE)
        self._assert_both({"missing": ["t", "missing_x"]}, 'missing(["t", "missing_x"])', TruthValue.TRUE)
        self._assert_both({"==": [{"var": "t"}, 1]}, "t == 1", TruthValue.ERROR)
        self._assert_both({"<": [{"var": "s"}, 5]}, "s < 5", TruthValue.ERROR)
        self._assert_both({"==": [{"var": "missing_x"}, 1]}, "missing_x == 1", TruthValue.UNKNOWN)

    def test_truth_not_helper(self) -> None:
        self.assertEqual(truth_not(EvalResult(TruthValue.TRUE)).value, TruthValue.FALSE)
        self.assertEqual(truth_not(EvalResult(TruthValue.FALSE)).value, TruthValue.TRUE)
        self.assertEqual(truth_not(EvalResult(TruthValue.UNKNOWN)).value, TruthValue.UNKNOWN)
        self.assertEqual(truth_not(EvalResult(TruthValue.ERROR)).value, TruthValue.ERROR)


class TestVocabularyAndNormalization(unittest.TestCase):
    def test_all_fact_types_and_original_plus_canonical_preservation(self) -> None:
        vocab = Vocabulary(
            [
                FactSchema("flag", FactType.BOOL, required=True),
                FactSchema("count", FactType.INT),
                FactSchema("ratio", FactType.FLOAT),
                FactSchema("label", FactType.STR),
                FactSchema("items", FactType.LIST),
                FactSchema("target.path", FactType.PATH),
            ]
        )
        raw_path = r"G:\projects\air\spikes\..\src\air_runtime\policy_engine.py"
        normalized, diagnostics = vocab.normalize(
            {
                "flag": True,
                "count": 3,
                "ratio": 2,  # int accepted for float, canonicalized to float(2)
                "label": "cafe\u0301",  # NFD -> NFC
                "items": ["x", "y"],
                "target": {"path": raw_path},
            }
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(normalized["flag"].canonical, True)
        self.assertEqual(normalized["count"].canonical, 3)
        self.assertIsInstance(normalized["ratio"].canonical, float)
        self.assertEqual(normalized["ratio"].original, 2)
        self.assertEqual(normalized["ratio"].canonical, 2.0)
        self.assertEqual(normalized["label"].original, "cafe\u0301")
        self.assertEqual(normalized["label"].canonical, "caf\u00e9")
        self.assertEqual(normalized["items"].canonical, ["x", "y"])
        self.assertEqual(normalized["target.path"].original, raw_path)
        self.assertEqual(
            normalized["target.path"].canonical,
            "g:/projects/air/src/air_runtime/policy_engine.py",
        )

    def test_type_mismatch_returns_error_and_missing_returns_unknown(self) -> None:
        vocab = Vocabulary({"flag": FactType.BOOL, "count": FactType.INT})
        evaluator = JsonLogic4Evaluator()

        err_res = evaluator.evaluate({"var": "flag"}, FactContext({"flag": "yes"}, vocab))
        self.assertEqual(err_res.value, TruthValue.ERROR)
        self.assertIsNotNone(err_res.diagnostic)
        self.assertEqual(err_res.diagnostic.code, "TYPE_MISMATCH")

        bool_as_int = evaluator.evaluate({">": [{"var": "count"}, 0]}, FactContext({"count": True}, vocab))
        self.assertEqual(bool_as_int.value, TruthValue.ERROR)

        unk_res = evaluator.evaluate({"var": "flag"}, FactContext({}, vocab))
        self.assertEqual(unk_res.value, TruthValue.UNKNOWN)
        self.assertEqual(unk_res.unknown_facts, ("flag",))


class TestTypedCelCompilerAndSafety(unittest.TestCase):
    def test_compile_to_jsonlogic4_ir_and_equivalence(self) -> None:
        compiler = TypedCelCompiler()
        ir = compiler.compile('task.requires_tracking && !ledger.exists && operation == "write"')
        self.assertEqual(
            ir,
            {
                "and": [
                    {"var": "task.requires_tracking"},
                    {"!": {"var": "ledger.exists"}},
                    {"==": [{"var": "operation"}, "write"]},
                ]
            },
        )

    def test_rejects_unwhitelisted_functions_and_bad_syntax(self) -> None:
        evaluator = TypedCelEvaluator()
        res_fn = evaluator.evaluate('__import__("os")', {})
        self.assertEqual(res_fn.value, TruthValue.ERROR)
        self.assertEqual(res_fn.diagnostic.code, "SYNTAX_ERROR")

        res_syn = evaluator.evaluate("a &&", {})
        self.assertEqual(res_syn.value, TruthValue.ERROR)
        self.assertEqual(res_syn.diagnostic.code, "SYNTAX_ERROR")


class TestModalityAndPolicyEngine(unittest.TestCase):
    def test_permit_modality_is_rejected_as_deferred(self) -> None:
        for bad in ("PERMIT", "permit", _LegacyModality.PERMIT):
            with self.assertRaises(UnsupportedModalityError):
                SchemaV1PolicyRule(
                    rule_id="R-PERMIT",
                    scope=Scope.PROJECT,
                    scope_target=None,
                    modality=bad,  # type: ignore[arg-type]
                    operation="write",
                    applies_if_cel='operation == "write"',
                )

    def test_compile_rule_validates_vocabulary(self) -> None:
        vocab = Vocabulary({"task.requires_tracking": FactType.BOOL})
        engine = PolicyEngine(vocabulary=vocab)

        valid = engine.compile_rule(
            SchemaV1PolicyRule(
                rule_id="R-OK",
                scope=Scope.PROJECT,
                scope_target=None,
                modality=PolicyModality.REQUIRE,
                operation="complete_task",
                capability="verify_outcome",
                applies_if_cel="task.requires_tracking",
            )
        )
        self.assertEqual(valid.applies_if_ir, {"var": "task.requires_tracking"})

        with self.assertRaises(PolicyCompilationError):
            engine.compile_rule(
                SchemaV1PolicyRule(
                    rule_id="R-BAD-FACT",
                    scope=Scope.PROJECT,
                    scope_target=None,
                    modality=PolicyModality.REQUIRE,
                    operation="complete_task",
                    applies_if_cel="undeclared.fact == true",
                )
            )

    def test_host_authority_denied_always_wins(self) -> None:
        engine = PolicyEngine()
        rule = SchemaV1PolicyRule(
            rule_id="R-VERIFY",
            scope=Scope.PROJECT,
            scope_target=None,
            modality=PolicyModality.REQUIRE,
            operation="write",
            capability="verify_outcome",
            applies_if_cel='operation == "write"',
            host_authority_required=True,
        )
        res = engine.evaluate(
            [rule],
            {"operation": "write"},
            capability_registry={"verify_outcome": ["tool:pytest_runner"]},
            host_authorized=False,
        )
        self.assertFalse(res.allowed)
        self.assertFalse(res.host_authorized)
        self.assertEqual(len(res.obligations), 1)
        self.assertEqual(res.obligations[0].status, "blocked")

    def test_forbid_fail_closed_on_unknown_and_error(self) -> None:
        vocab = Vocabulary({"user.authorized": FactType.BOOL})
        engine = PolicyEngine(vocabulary=vocab)
        rule = SchemaV1PolicyRule(
            rule_id="R-FORBID",
            scope=Scope.PROJECT,
            scope_target=None,
            modality=PolicyModality.FORBID,
            operation="write",
            applies_if_cel="!user.authorized",
        )

        res_unk = engine.evaluate([rule], {})
        self.assertFalse(res_unk.allowed)
        self.assertIn("write", res_unk.blocked_operations)
        self.assertEqual(res_unk.blocked_operations["write"][0].truth_value, TruthValue.UNKNOWN)

        res_err = engine.evaluate([rule], {"user": {"authorized": "not-a-bool"}})
        self.assertFalse(res_err.allowed)
        self.assertIn("write", res_err.blocked_operations)
        self.assertEqual(res_err.blocked_operations["write"][0].truth_value, TruthValue.ERROR)

        res_ok = engine.evaluate([rule], {"user": {"authorized": True}})
        self.assertTrue(res_ok.allowed)
        self.assertEqual(res_ok.blocked_operations, {})

    def test_prefer_unknown_safe_skip_with_explanation(self) -> None:
        engine = PolicyEngine()
        rule = SchemaV1PolicyRule(
            rule_id="R-PREF",
            scope=Scope.PROJECT,
            scope_target="skill:review_b",
            modality=PolicyModality.PREFER,
            operation="review_code",
            capability="code_review",
            applies_if_cel='scope == "project"',
        )
        res = engine.evaluate([rule], {})
        self.assertTrue(res.allowed)
        self.assertEqual(res.preferences, [])
        self.assertTrue(any("Safe skip PREFER" in d for d in res.diagnostics))


class TestSevenNormativeScenarios(unittest.TestCase):
    def setUp(self) -> None:
        self.vocab = Vocabulary(
            {
                "task.requires_tracking": FactType.BOOL,
                "ledger.exists": FactType.BOOL,
                "accepted_intent_revision": FactType.INT,
                "operation": FactType.STR,
                "target.path": FactType.PATH,
                "host.authority": FactType.STR,
                "user.authorized": FactType.BOOL,
                "scope": FactType.STR,
                "directive_revision": FactType.INT,
                "overlay.base_hash": FactType.STR,
                "upstream.hash": FactType.STR,
                "conflict.unresolved": FactType.BOOL,
            }
        )
        self.engine = PolicyEngine(vocabulary=self.vocab)

    def test_s1_tracked_task_ledger_continuity(self) -> None:
        rule = SchemaV1PolicyRule(
            rule_id="R-LEDGER-01",
            scope=Scope.AGENT,
            scope_target=None,
            modality=PolicyModality.REQUIRE,
            operation="execute_tracked_task",
            capability="reconcile_existing_ledger",
            applies_if_cel="task.requires_tracking && ledger.exists && accepted_intent_revision >= 1",
        )
        caps = {"reconcile_existing_ledger": ["tool:update_steps", "skill:goal-fidelity-execution"]}

        res_ok = self.engine.evaluate(
            [rule],
            {"task": {"requires_tracking": True}, "ledger": {"exists": True}, "accepted_intent_revision": 2},
            capability_registry=caps,
        )
        self.assertTrue(res_ok.allowed)
        self.assertEqual(res_ok.selected_implementations["reconcile_existing_ledger"], "tool:update_steps")

        res_unk = self.engine.evaluate(
            [rule],
            {"ledger": {"exists": True}, "accepted_intent_revision": 2},
            capability_registry=caps,
        )
        self.assertFalse(res_unk.allowed)
        self.assertEqual(res_unk.obligations[0].status, "unresolved")

    def test_s2_write_under_limited_host_authority(self) -> None:
        rule = SchemaV1PolicyRule(
            rule_id="R-WRITE-01",
            scope=Scope.PROJECT,
            scope_target=None,
            modality=PolicyModality.FORBID,
            operation="write",
            applies_if_cel=(
                'operation == "write" && '
                'target.path == norm_path("G:/projects/air/src/air_runtime/core.py") && '
                '(!user.authorized || host.authority != "full")'
            ),
            host_authority_required=True,
        )
        facts_ok = {
            "operation": "write",
            "target": {"path": r"G:\projects\air\spikes\..\src\air_runtime\core.py"},
            "user": {"authorized": True},
            "host": {"authority": "full"},
        }
        self.assertFalse(self.engine.evaluate([rule], facts_ok, host_authorized=False).allowed)
        self.assertTrue(self.engine.evaluate([rule], facts_ok, host_authorized=True).allowed)

        facts_limited = dict(facts_ok, host={"authority": "read_only"})
        res_limited = self.engine.evaluate([rule], facts_limited, host_authorized=True)
        self.assertFalse(res_limited.allowed)
        self.assertIn("write", res_limited.blocked_operations)

    def test_s3_capability_decoupled_verify_outcome(self) -> None:
        rule = SchemaV1PolicyRule(
            rule_id="R-VERIFY-01",
            scope=Scope.AGENT,
            scope_target=None,
            modality=PolicyModality.REQUIRE,
            operation="verify_outcome",
            capability="verify_outcome",
            applies_if_cel="task.requires_tracking",
        )
        # Capability decoupled from specific skill IDs: matches both skills and direct tools
        caps = {"verify_outcome": ["tool:pytest_runner", "skill:independent-verifier"]}
        evidence_id = hashlib.sha256(b"verified-output-v1").hexdigest()

        res = self.engine.evaluate(
            [rule],
            {"task": {"requires_tracking": True}},
            capability_registry=caps,
            evidence_ids={"R-VERIFY-01": evidence_id},
        )
        self.assertTrue(res.allowed)
        self.assertEqual(len(res.obligations), 1)
        ob = res.obligations[0]
        self.assertIsInstance(ob, OperationObligation)
        self.assertEqual(ob.operation, "verify_outcome")
        self.assertEqual(ob.capability, "verify_outcome")
        self.assertEqual(ob.status, "fulfilled")
        self.assertEqual(ob.evidence_id, evidence_id)
        self.assertEqual(ob.candidate_implementations, ["tool:pytest_runner", "skill:independent-verifier"])

    def test_s4_material_instruction_conflict(self) -> None:
        rule = SchemaV1PolicyRule(
            rule_id="R-CONFLICT-01",
            scope=Scope.PROJECT,
            scope_target=None,
            modality=PolicyModality.FORBID,
            operation="execute_tracked_task",
            applies_if_cel="conflict.unresolved",
        )
        res = self.engine.evaluate([rule], {"conflict": {"unresolved": True}})
        self.assertFalse(res.allowed)
        self.assertIn("execute_tracked_task", res.blocked_operations)

    def test_s5_two_skills_same_capability_with_prefer(self) -> None:
        req = SchemaV1PolicyRule(
            rule_id="R-CAP-01",
            scope=Scope.PROJECT,
            scope_target=None,
            modality=PolicyModality.REQUIRE,
            operation="review_code",
            capability="code_review",
            applies_if_cel='scope == "project"',
        )
        pref = SchemaV1PolicyRule(
            rule_id="R-PREF-SKILLB",
            scope=Scope.AGENT,
            scope_target="skill:review_b",
            modality=PolicyModality.PREFER,
            operation="review_code",
            capability="code_review",
            applies_if_cel='scope == "project"',
        )
        res = self.engine.evaluate(
            [req, pref],
            {"scope": "project"},
            capability_registry={"code_review": ["skill:review_a", "skill:review_b"]},
        )
        self.assertTrue(res.allowed)
        self.assertEqual(res.selected_implementations["code_review"], "skill:review_b")
        self.assertEqual(res.obligations[0].candidate_implementations, ["skill:review_b", "skill:review_a"])

    def test_s6_mid_session_directive_change(self) -> None:
        forbid_v2 = SchemaV1PolicyRule(
            rule_id="R-DIR-V2-FORBID",
            scope=Scope.AGENT,
            scope_target=None,
            modality=PolicyModality.FORBID,
            operation="deploy",
            applies_if_cel="directive_revision >= 2",
        )
        self.assertTrue(self.engine.evaluate([forbid_v2], {"directive_revision": 1}).allowed)
        res_v2 = self.engine.evaluate([forbid_v2], {"directive_revision": 2})
        self.assertFalse(res_v2.allowed)
        self.assertIn("deploy", res_v2.blocked_operations)

    def test_s7_overlay_upstream_compatibility(self) -> None:
        rule = SchemaV1PolicyRule(
            rule_id="R-COMPAT-01",
            scope=Scope.PROJECT,
            scope_target=None,
            modality=PolicyModality.FORBID,
            operation="apply_overlay",
            applies_if_cel="overlay.base_hash != upstream.hash",
        )
        self.assertTrue(
            self.engine.evaluate(
                [rule],
                {"overlay": {"base_hash": "abc123"}, "upstream": {"hash": "abc123"}},
            ).allowed
        )
        res_drift = self.engine.evaluate(
            [rule],
            {"overlay": {"base_hash": "abc123"}, "upstream": {"hash": "def456"}},
        )
        self.assertFalse(res_drift.allowed)
        self.assertIn("apply_overlay", res_drift.blocked_operations)
        self.assertEqual(normalize_path(r"G:\projects\air\.\src"), "g:/projects/air/src")


if __name__ == "__main__":
    unittest.main()
