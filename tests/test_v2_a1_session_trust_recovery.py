"""Track A1 tests: strict session identity, subagent forking, validated recovery, and 4-axis trust profiles."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from air_runtime import (
    AIRCore,
    AIRMcpServer,
    PolicyModality,
    PolicyRule,
    Scope,
    SessionIdentityError,
    SkillState,
    TrustAssessment,
    TrustPolicyEngine,
    TrustProfileKind,
)


def _write_skill(
    root: Path,
    skill_id: str,
    *,
    version: str = "1.0.0",
    body: str = "## Steps\nDo the work.",
    description: str = "Test skill for Track A1 verification.",
) -> Path:
    sdir = root / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f"---\nname: {skill_id}\ndescription: {description}\nversion: {version}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return sdir


class TestSessionIdentityAndSubagentFork(unittest.TestCase):
    def test_strict_session_id_enforcement_and_dry_run_exemption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "skills"
            _write_skill(src, "alpha-skill", description="Alpha unique capability for routing.")
            core = AIRCore(
                tmp_path / "ws",
                use_embeddings=False,
                source_skills_dir=src,
                auto_sync_interval_sec=0.0,
            )
            core.sync_from_source_dir(trust_new=True, force=True)

            for bad_sid in (None, "", "   ", "default"):
                with self.assertRaises(SessionIdentityError):
                    core.load_skill("alpha-skill", session_id=bad_sid)  # type: ignore[arg-type]
                with self.assertRaises(SessionIdentityError):
                    core.route_and_load("Alpha unique capability", session_id=bad_sid, dry_run=False)  # type: ignore[arg-type]
                with self.assertRaises(SessionIdentityError):
                    core.mark_applied(bad_sid, "alpha-skill", True)  # type: ignore[arg-type]
                with self.assertRaises(SessionIdentityError):
                    core.recover_session(bad_sid)  # type: ignore[arg-type]

            # Dry-run route and dry-run load_skill remain allowed without session_id
            dry_turn = core.route_and_load("Alpha unique capability", dry_run=True)
            self.assertTrue(dry_turn.dry_run)
            dry_load, _, _ = core.load_skill(
                "alpha-skill",
                dry_run=True,
                project_id=None,
                profile_id=None,
            )
            self.assertEqual(dry_load.skills[0].skill_id, "alpha-skill")

            # Read-only status remains allowed without session_id
            status_payload = core.status()
            self.assertEqual(status_payload["registry"]["active"], 1)

            # MCP air_load_skill schema requires session_id and rejects missing/"default"
            mcp = AIRMcpServer(core)
            tools_resp = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            assert tools_resp is not None
            load_schema = next(
                t for t in tools_resp["result"]["tools"] if t["name"] == "air_load_skill"
            )
            self.assertIn("session_id", load_schema["inputSchema"]["required"])

            for bad_args in (
                {"skill_id": "alpha-skill"},
                {"skill_id": "alpha-skill", "session_id": ""},
                {"skill_id": "alpha-skill", "session_id": "default"},
            ):
                err_resp = mcp.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "air_load_skill", "arguments": bad_args},
                    }
                )
                assert err_resp is not None
                self.assertTrue(err_resp["result"]["isError"])
                err_body = json.loads(err_resp["result"]["content"][0]["text"])
                self.assertEqual(err_body["error_type"], "SessionIdentityError")

    def test_fork_subagent_session_directive_inheritance_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "skills"
            _write_skill(src, "skill-one", description="Skill one.")
            _write_skill(src, "skill-two", description="Skill two.")
            core = AIRCore(
                tmp_path / "ws",
                use_embeddings=False,
                source_skills_dir=src,
                auto_sync_interval_sec=0.0,
            )
            core.sync_from_source_dir(trust_new=True, force=True)

            core.session_store.set_directives(
                "parent-s1",
                [
                    {"id": "d-global", "scope": "global", "rule": "always verify"},
                    {"id": "d-proj", "scope": "project", "rule": "use python 3.11"},
                    {"id": "d-secret", "scope": "agent", "inheritable": False, "rule": "parent-only"},
                ],
            )
            core.load_skill("skill-one", session_id="parent-s1", project_id=None, profile_id=None)

            # Fork with allowed_scopes=["global", "project"] and inherit_loaded_skills=False
            child = core.fork_subagent_session(
                "parent-s1",
                "child-s1",
                inherit_directives=True,
                inherit_loaded_skills=False,
                allowed_scopes=["global", "project"],
                project_id=None,
                profile_id=None,
            )
            self.assertEqual(child.parent_session_id, "parent-s1")
            self.assertIsNone(child.project_id)
            self.assertIsNone(child.profile_id)
            self.assertEqual(
                [d["id"] for d in child.directives],
                ["d-global", "d-proj"],
            )
            self.assertEqual(child.loaded_skills, [])

            # Mutating child session does not affect parent session
            core.load_skill("skill-two", session_id="child-s1")
            core.session_store.set_directives("child-s1", [{"id": "d-child-only"}])

            parent_after = core.session_store.load("parent-s1")
            child_after = core.session_store.load("child-s1")
            self.assertEqual([s["skill_id"] for s in parent_after.loaded_skills], ["skill-one"])
            self.assertEqual([s["skill_id"] for s in child_after.loaded_skills], ["skill-two"])
            self.assertEqual(len(parent_after.directives), 3)
            self.assertEqual(child_after.directives, [{"id": "d-child-only"}])


class TestValidatedRecoveryPlan(unittest.TestCase):
    def test_recover_session_blocks_staged_archived_overlay_disabled_and_forbid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "skills"
            _write_skill(src, "ok-skill", description="Remains valid.")
            _write_skill(src, "staged-later", description="Becomes staged.")
            _write_skill(src, "archived-later", description="Becomes archived.")
            _write_skill(src, "overlay-later", description="Becomes overlay disabled.")
            _write_skill(src, "forbid-later", description="Becomes forbidden.")

            core = AIRCore(
                tmp_path / "ws",
                use_embeddings=False,
                source_skills_dir=src,
                auto_sync_interval_sec=0.0,
            )
            core.sync_from_source_dir(trust_new=True, force=True)

            for sid in ("ok-skill", "staged-later", "archived-later", "overlay-later", "forbid-later"):
                core.load_skill(sid, session_id="rec-sess", project_id="proj-1")

            # Mutate registry/overlay/policy state after compaction
            core.registry.set_lifecycle_state("staged-later", SkillState.STAGED, reason="demoted")
            core.registry.set_lifecycle_state("archived-later", SkillState.ARCHIVED, reason="retired")
            core.registry.add_overlay(
                skill_id="overlay-later",
                scope=Scope.PROJECT,
                scope_target="proj-1",
                disabled=True,
                overlay_id="ov-disable",
            )
            forbid_rule = PolicyRule(
                rule_id="forbid-after-compaction",
                scope=Scope.PROJECT,
                modality=PolicyModality.FORBID,
                target_pattern="forbid-later",
                reason="Policy revoked",
            )

            plan = core.recover_session(
                "rec-sess",
                policies=[forbid_rule],
                project_id="proj-1",
                profile_id=None,
            )
            self.assertEqual([s["skill_id"] for s in plan.skills_to_reexpose], ["ok-skill"])
            self.assertEqual([s["skill_id"] for s in plan.verified_skills], ["ok-skill"])

            blocked_by_id = {b["skill_id"]: b["reason"] for b in plan.blocked_or_stale_skills}
            self.assertEqual(set(blocked_by_id.keys()), {"staged-later", "archived-later", "overlay-later", "forbid-later"})
            self.assertEqual(blocked_by_id["staged-later"], "staged")
            self.assertEqual(blocked_by_id["archived-later"], "archived")
            self.assertEqual(blocked_by_id["overlay-later"], "overlay_disabled")
            self.assertTrue(blocked_by_id["forbid-later"].startswith("policy_forbid:forbid-after-compaction:"))


class TestFourAxisTrustProfiles(unittest.TestCase):
    def test_trust_policy_engine_four_axes_across_profiles(self) -> None:
        owner_passed = TrustAssessment(
            provenance_verified=True,
            mutation_authority="owner_local",
            security_status="passed",
            functional_validity="verified",
        )
        owner_failed_sec = TrustAssessment(
            provenance_verified=True,
            mutation_authority="owner_local",
            security_status="failed",
            functional_validity="verified",
        )
        proposal_passed = TrustAssessment(
            provenance_verified=True,
            mutation_authority="proposal_only",
            security_status="passed",
            functional_validity="verified",
        )
        read_only_passed = TrustAssessment(
            provenance_verified=True,
            mutation_authority="read_only",
            security_status="passed",
            functional_validity="verified",
        )

        # trusted_local: existing + owner_local + security != failed -> allowed
        allowed, _ = TrustPolicyEngine.can_auto_activate(
            TrustProfileKind.TRUSTED_LOCAL, owner_passed, is_new_skill=False
        )
        self.assertTrue(allowed)

        # trusted_local: new skill -> staged
        allowed_new, reason_new = TrustPolicyEngine.can_auto_activate(
            TrustProfileKind.TRUSTED_LOCAL, owner_passed, is_new_skill=True
        )
        self.assertFalse(allowed_new)
        self.assertIn("new_skill", reason_new)

        # trusted_local: security failed -> blocked
        allowed_sec, reason_sec = TrustPolicyEngine.can_auto_activate(
            TrustProfileKind.TRUSTED_LOCAL, owner_failed_sec, is_new_skill=False
        )
        self.assertFalse(allowed_sec)
        self.assertIn("security_status_failed", reason_sec)

        # trusted_local: path alone never grants auto-activation when mutation_authority != owner_local
        for non_owner in (proposal_passed, read_only_passed):
            ok, reason = TrustPolicyEngine.can_auto_activate(
                TrustProfileKind.TRUSTED_LOCAL, non_owner, is_new_skill=False
            )
            self.assertFalse(ok)
            self.assertIn("not_owner_local", reason)

        # staging_external & hermes_proposals: NEVER auto-activate even with owner_passed
        for ext_profile in (TrustProfileKind.STAGING_EXTERNAL, TrustProfileKind.HERMES_PROPOSALS):
            for is_new in (False, True):
                ok, reason = TrustPolicyEngine.can_auto_activate(
                    ext_profile, owner_passed, is_new_skill=is_new
                )
                self.assertFalse(ok)
                self.assertIn("auto_activation_forbidden_always_staged", reason)

        # Invalid axis value rejected
        with self.assertRaises(ValueError):
            TrustAssessment(
                provenance_verified=True,
                mutation_authority="invalid_auth",
                security_status="passed",
                functional_validity="verified",
            )


if __name__ == "__main__":
    unittest.main()
