"""Integration tests for Wave 5: PolicyEngine, CapabilityRegistry, DeliveryPlan, SessionDirectives, CLI & MCP."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from air_runtime import (
    AIRCore,
    AIRMcpServer,
    DeliveryPlan,
    Scope,
    SelectionOutcome,
    SessionStateStore,
    SkillOverlay,
    extract_session_directives,
)
from air_runtime.cli import main as cli_main


def _create_skill(
    root: Path,
    skill_id: str,
    *,
    version: str = "1.0.0",
    domain_tags: list[str] | None = None,
    body: str = "Run verification checks.",
    triggers: list[str] | None = None,
) -> Path:
    sdir = root / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    tags_yaml = ""
    if domain_tags:
        tags_yaml = "domain_tags:\n" + "".join(f"  - {t}\n" for t in domain_tags)
    triggers_yaml = ""
    if triggers:
        triggers_yaml = "triggers:\n" + "".join(f"  - {t}\n" for t in triggers)
    (sdir / "SKILL.md").write_text(
        f"---\n"
        f"name: {skill_id}\n"
        f"description: Skill {skill_id} for integration testing.\n"
        f"version: {version}\n"
        f"{tags_yaml}"
        f"{triggers_yaml}"
        f"---\n\n"
        f"# {skill_id}\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return sdir


class TestWave5PolicyCoreIntegration(unittest.TestCase):
    def test_load_schema_v1_policies_and_capability_registry_require_forbid_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "workspace"
            policies_dir = ws / "policies"
            policies_dir.mkdir(parents=True, exist_ok=True)

            # Policy 1: REQUIRE verify_outcome when task_completed == true (single rule JSON)
            (policies_dir / "01_verify.json").write_text(
                json.dumps(
                    {
                        "rule_id": "req-verify-outcome",
                        "scope": "project",
                        "modality": "require",
                        "operation": "verify_outcome",
                        "capability": "verify_outcome",
                        "applies_if_cel": "task_completed == true",
                        "reason": "Must verify outcome before completion.",
                    }
                ),
                encoding="utf-8",
            )
            # Policy 2: FORBID git_push when has_unreviewed_diff == true (rules bundle JSON)
            (policies_dir / "02_push.json").write_text(
                json.dumps(
                    {
                        "rules": [
                            {
                                "rule_id": "forbid-unreviewed-push",
                                "scope": "global",
                                "modality": "forbid",
                                "operation": "git_push",
                                "applies_if_cel": "has_unreviewed_diff == true",
                                "reason": "Push forbidden with unreviewed diff.",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            core = AIRCore(workspace_dir=ws, use_embeddings=False)
            loaded_rules = core.load_schema_v1_policies()
            self.assertEqual(len(loaded_rules), 2)
            self.assertTrue(all(bool(r.applies_if_ir) for r in loaded_rules))

            # Import two active skills:
            # 1) verifier-skill with explicit domain_tags: ["verify_outcome"]
            # 2) test-runner-skill with tool_hints ("pytest") + heading_alias ("Verify Outcome")
            s1 = _create_skill(
                tmp_path / "src",
                "verifier-skill",
                domain_tags=["verify_outcome"],
                body="Verify final outcome.",
            )
            s2 = _create_skill(
                tmp_path / "src",
                "test-runner-skill",
                body="## Verify Outcome\n\nRun pytest to verify changes.",
            )
            core.registry.import_skill(s1, activate=True)
            core.registry.import_skill(s2, activate=True)

            cap_reg = core.build_capability_registry(
                extra_capabilities={"verify_outcome": ["tool:direct_verifier"]}
            )
            self.assertIn("verify_outcome", cap_reg)
            self.assertIn("verifier-skill", cap_reg["verify_outcome"])
            self.assertIn("test-runner-skill", cap_reg["verify_outcome"])
            self.assertIn("tool:direct_verifier", cap_reg["verify_outcome"])
            self.assertIn("pytest", cap_reg)
            self.assertIn("test-runner-skill", cap_reg["pytest"])

            # Case A: allowed=True when task_completed=True, has_unreviewed_diff=False, host_authorized=True
            res_ok = core.evaluate_policies(
                {"task_completed": True, "has_unreviewed_diff": False},
                extra_capabilities={"verify_outcome": ["tool:direct_verifier"]},
                host_authorized=True,
            )
            self.assertTrue(res_ok.allowed)
            self.assertEqual(len(res_ok.obligations), 1)
            self.assertEqual(res_ok.obligations[0].status, "fulfilled")
            self.assertIn("verifier-skill", res_ok.obligations[0].candidate_implementations)
            self.assertIn("tool:direct_verifier", res_ok.obligations[0].candidate_implementations)

            # Case B: FORBID + UNKNOWN fail-closed when has_unreviewed_diff is missing
            res_unknown = core.evaluate_policies({"task_completed": False})
            self.assertFalse(res_unknown.allowed)
            self.assertIn("git_push", res_unknown.blocked_operations)
            self.assertEqual(res_unknown.blocked_operations["git_push"][0].truth_value.value, "UNKNOWN")

            # Case C: host_authorized=False always wins
            res_host_denied = core.evaluate_policies(
                {"task_completed": True, "has_unreviewed_diff": False},
                host_authorized=False,
            )
            self.assertFalse(res_host_denied.allowed)
            self.assertFalse(res_host_denied.host_authorized)
            self.assertEqual(res_host_denied.obligations[0].status, "blocked")

    def test_delivery_plan_generation_and_verification_detects_stale_hash_and_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "src"
            sdir = _create_skill(
                src,
                "pdf-helper",
                version="1.0.0",
                triggers=["extract pdf"],
                body="Extract PDF text cleanly.",
            )
            core = AIRCore(workspace_dir=tmp_path / "ws", use_embeddings=False)
            core.registry.import_skill(sdir, activate=True)
            core.sync(use_embeddings=False)

            turn = core.route_and_load(query="extract pdf", session_id="dp-sess-1")
            self.assertEqual(turn.outcome, SelectionOutcome.SELECT)
            self.assertIsInstance(turn.delivery_plan, DeliveryPlan)
            assert turn.delivery_plan is not None
            self.assertTrue(turn.delivery_plan.plan_id.startswith("dp_"))
            self.assertEqual(len(turn.delivery_plan.delivery_fingerprint), 64)
            self.assertIn("pdf-helper", turn.delivery_plan.selected_skill_hashes)

            ok, reason = core.verify_delivery_plan(turn.delivery_plan)
            self.assertTrue(ok, msg=reason)
            self.assertEqual(reason, "ok")

            # Adding an overlay changes applied_overlay_ids -> verify_delivery_plan detects drift
            core.registry.add_overlay(
                skill_id="pdf-helper",
                scope=Scope.GLOBAL,
                extra_aliases=["pdf alias"],
                overlay_id="ov-1",
            )
            ok_ov, reason_ov = core.verify_delivery_plan(turn.delivery_plan)
            self.assertFalse(ok_ov)
            self.assertIn("overlay_mismatch", reason_ov)

            # Updating skill version/hash -> verify_delivery_plan detects stale skill hash
            core.registry.remove_overlay("ov-1")
            (sdir / "SKILL.md").write_text(
                "---\nname: pdf-helper\ndescription: Updated.\nversion: 1.0.1\ntriggers:\n  - extract pdf\n---\n\n# pdf-helper\n\nUpdated body.\n",
                encoding="utf-8",
            )
            core.registry.import_skill(sdir, version="1.0.1", activate=True)
            ok_hash, reason_hash = core.verify_delivery_plan(turn.delivery_plan)
            self.assertFalse(ok_hash)
            self.assertIn("skill_hash_mismatch", reason_hash)

    def test_extract_session_directives_ru_en_and_record_prompt_directives(self) -> None:
        ru_prompt = "Пожалуйста, только чтение, не пушь ветку и без изменений в ~/.agents."
        en_prompt = "Please stay read-only, do not push to remote, and do not modify tests/."

        ru_dirs = extract_session_directives(ru_prompt)
        en_dirs = extract_session_directives(en_prompt)

        self.assertEqual({d["constraint_type"] for d in ru_dirs}, {"read_only", "forbid_push", "forbid_modify"})
        self.assertEqual({d["constraint_type"] for d in en_dirs}, {"read_only", "forbid_push", "forbid_modify"})
        for d in ru_dirs + en_dirs:
            self.assertEqual(d["source"], "user_prompt")
            self.assertEqual(len(d["directive_hash"]), 64)

        ru_modify = next(d for d in ru_dirs if d["constraint_type"] == "forbid_modify")
        self.assertEqual(ru_modify["target"], "~/.agents")
        en_modify = next(d for d in en_dirs if d["constraint_type"] == "forbid_modify")
        self.assertEqual(en_modify["target"], "tests/")

        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStateStore(Path(tmp) / "sessions")
            s1 = store.record_prompt_directives("dir-sess", ru_prompt)
            self.assertEqual(s1.generation, 1)
            self.assertEqual(len(s1.directives), 3)

            # Re-recording same prompt is idempotent (no duplicate directives, no generation bump)
            s2 = store.record_prompt_directives("dir-sess", ru_prompt)
            self.assertEqual(s2.generation, 1)
            self.assertEqual(len(s2.directives), 3)

    def test_mcp_air_evaluate_policy_and_cli_eval_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "ws"
            (ws / "policies").mkdir(parents=True, exist_ok=True)
            (ws / "policies" / "verify.json").write_text(
                json.dumps(
                    {
                        "rule_id": "req-verify",
                        "scope": "global",
                        "modality": "require",
                        "operation": "verify_outcome",
                        "capability": "verify_outcome",
                        "applies_if_cel": "ready == true",
                    }
                ),
                encoding="utf-8",
            )
            sdir = _create_skill(tmp_path / "src", "check-skill", domain_tags=["verify_outcome"])
            core = AIRCore(workspace_dir=ws, use_embeddings=False)
            core.registry.import_skill(sdir, activate=True)

            server = AIRMcpServer(core)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "air_evaluate_policy",
                        "arguments": {
                            "facts": {"ready": True},
                            "host_authorized": True,
                            "extra_capabilities": {"verify_outcome": ["tool:unittest"]},
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "air_evaluate_policy",
                        "arguments": {
                            "facts": {"ready": True},
                            "host_authorized": False,
                        },
                    },
                },
            ]
            raw_in = io.BytesIO("".join(json.dumps(r) + "\n" for r in requests).encode("utf-8"))
            raw_out = io.BytesIO()
            rc = server.serve_stdio(stdin=raw_in, stdout=raw_out)
            self.assertEqual(rc, 0)

            responses = [
                json.loads(line)
                for line in raw_out.getvalue().decode("utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(responses), 3)

            ok_payload = json.loads(responses[1]["result"]["content"][0]["text"])
            self.assertTrue(ok_payload["allowed"])
            self.assertIn("truth_trace", ok_payload)
            self.assertEqual(ok_payload["obligations"][0]["status"], "fulfilled")
            self.assertIn("tool:unittest", ok_payload["obligations"][0]["candidate_implementations"])

            denied_payload = json.loads(responses[2]["result"]["content"][0]["text"])
            self.assertFalse(denied_payload["allowed"])
            self.assertFalse(denied_payload["host_authorized"])
            self.assertEqual(denied_payload["obligations"][0]["status"], "blocked")

            # CLI eval-policy check
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli_rc = cli_main(
                    [
                        "--root",
                        str(ws),
                        "--no-embeddings",
                        "eval-policy",
                        "--facts-json",
                        '{"ready": true}',
                        "--json",
                    ]
                )
            self.assertEqual(cli_rc, 0)
            cli_payload = json.loads(buf.getvalue())
            self.assertTrue(cli_payload["allowed"])
            self.assertEqual(cli_payload["obligations"][0]["status"], "fulfilled")


if __name__ == "__main__":
    unittest.main()
