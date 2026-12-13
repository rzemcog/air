from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from air_runtime.core import AIRCore
from air_runtime.enrichment import TrustTier, enrich_skill_deterministic
from air_runtime.mcp_server import AIRMcpServer
from air_runtime.models import AgentProfile, SelectionOutcome, SkillPackage, SkillState


def _write_skill(root: Path, skill_id: str, description: str, body: str, domain_tags: list[str] | None = None) -> Path:
    sdir = root / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    tags_yaml = ""
    if domain_tags:
        tags_yaml = "domain_tags:\n" + "".join(f"  - {t}\n" for t in domain_tags)
    (sdir / "SKILL.md").write_text(
        f"---\nname: {skill_id}\ndescription: {description}\n{tags_yaml}---\n{body}\n",
        encoding="utf-8",
    )
    return sdir


class TestWave9StrictProfile(unittest.TestCase):
    def test_deterministic_domain_tags_extraction_design_ux_vs_backend_python(self) -> None:
        ux_pkg = SkillPackage(
            skill_id="ux-layout-inspector",
            version="1.0.0",
            content_hash="abc123",
            source_uri="file:///ux-layout-inspector",
            license_id="MIT",
            name="ux-layout-inspector",
            description="Audit UI components, CSS grid layout, WCAG accessibility, and UX heuristics.",
            body="# Visual & Accessibility Checks\nInspect button contrast and ARIA roles.\n",
            state=SkillState.ACTIVE,
        )
        ux_enriched = enrich_skill_deterministic(ux_pkg)
        self.assertIn("ui", ux_enriched.domain_tags)
        self.assertIn("ux", ux_enriched.domain_tags)
        self.assertIn("css", ux_enriched.domain_tags)
        self.assertIn("accessibility", ux_enriched.domain_tags)
        self.assertIn("design", ux_enriched.domain_tags)
        self.assertNotIn("python", ux_enriched.domain_tags)
        self.assertNotIn("sql", ux_enriched.domain_tags)

        ux_dict = ux_enriched.to_dict()
        self.assertEqual(ux_dict["domain_tags"], ux_enriched.domain_tags)
        tag_recs = [r for r in ux_enriched.records if r.field_name == "domain_tags"]
        self.assertEqual(len(tag_recs), 1)
        self.assertEqual(tag_recs[0].trust_tier, TrustTier.DETERMINISTIC)

        py_pkg = SkillPackage(
            skill_id="fastapi-postgres-worker",
            version="1.0.0",
            content_hash="def456",
            source_uri="file:///fastapi-postgres-worker",
            license_id="MIT",
            name="fastapi-postgres-worker",
            description="Build Python FastAPI backend endpoints and PostgreSQL database migrations.",
            body="# Setup\nRun pytest and alembic upgrade head.\n",
            state=SkillState.ACTIVE,
        )
        py_enriched = enrich_skill_deterministic(py_pkg)
        self.assertIn("python", py_enriched.domain_tags)
        self.assertIn("backend", py_enriched.domain_tags)
        self.assertIn("sql", py_enriched.domain_tags)
        self.assertIn("database", py_enriched.domain_tags)
        self.assertIn("pytest", py_enriched.tool_hints)
        self.assertNotIn("testing", py_enriched.domain_tags)
        self.assertNotIn("ui", py_enriched.domain_tags)
        self.assertNotIn("css", py_enriched.domain_tags)

    def test_default_strict_profile_false_preserves_cross_domain_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_dir = tmp_path / "skills"
            _write_skill(
                src_dir,
                "icon-design-helper",
                "Create a custom SVG icon family with optical alignment for toolbar UI.",
                "# Icon Guidelines\nMatch Lucide stroke weight and optical grid.\n",
            )
            core = AIRCore(tmp_path / "ws", source_skills_dirs=[src_dir], use_embeddings=False)
            core.sync_from_source_dir(trust_new=True, force=True)

            profile = AgentProfile(
                profile_id="backend-default",
                name="Backend Default",
                domain_tags=["backend", "python"],
                allow_out_of_profile=True,
                strict_profile=False,
            )
            _, decision = core.search("Lucide stroke weight optical alignment toolbar icon", profile=profile)
            self.assertEqual(decision.outcome, SelectionOutcome.SELECT)
            self.assertIsNotNone(decision.primary)
            assert decision.primary is not None
            self.assertEqual(decision.primary.skill_id, "icon-design-helper")

    def test_strict_profile_true_rejects_out_of_profile_and_accepts_in_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_dir = tmp_path / "skills"
            _write_skill(
                src_dir,
                "icon-design-helper",
                "Create a custom SVG icon family with optical alignment for toolbar UI.",
                "# Icon Guidelines\nMatch Lucide stroke weight and optical grid.\n",
            )
            _write_skill(
                src_dir,
                "postgres-migration-guard",
                "Safe PostgreSQL schema migrations and lock_timeout practices for backend services.",
                "# Migration Rules\nUse expand-contract for database schema changes.\n",
            )
            core = AIRCore(tmp_path / "ws", source_skills_dirs=[src_dir], use_embeddings=False)
            core.sync_from_source_dir(trust_new=True, force=True)

            strict_backend = AgentProfile(
                profile_id="strict-backend",
                name="Strict Backend",
                domain_tags=["backend", "database", "sql"],
                allow_out_of_profile=True,
                strict_profile=True,
            )

            # Out-of-profile query -> rejected with out_of_profile
            _, oop_decision = core.search(
                "Lucide stroke weight optical alignment toolbar icon",
                profile=strict_backend,
            )
            self.assertEqual(oop_decision.outcome, SelectionOutcome.NO_SKILL_NEEDED)
            self.assertTrue(
                any(
                    r["skill_id"] == "icon-design-helper" and r["reason"] == "out_of_profile"
                    for r in oop_decision.rejected
                )
            )

            # In-profile query -> accepted
            _, in_decision = core.search(
                "PostgreSQL schema migrations lock_timeout expand-contract",
                profile=strict_backend,
            )
            self.assertEqual(in_decision.outcome, SelectionOutcome.SELECT)
            self.assertIsNotNone(in_decision.primary)
            assert in_decision.primary is not None
            self.assertEqual(in_decision.primary.skill_id, "postgres-migration-guard")

            # Explicit $skill_id mention bypasses strict_profile rejection
            _, explicit_decision = core.search(
                "Run $icon-design-helper for toolbar icon",
                profile=strict_backend,
            )
            self.assertEqual(explicit_decision.outcome, SelectionOutcome.SELECT)
            self.assertIsNotNone(explicit_decision.primary)
            assert explicit_decision.primary is not None
            self.assertEqual(explicit_decision.primary.skill_id, "icon-design-helper")

    def test_forbidden_tags_rejects_even_when_strict_profile_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_dir = tmp_path / "skills"
            _write_skill(
                src_dir,
                "css-grid-system",
                "Responsive CSS grid and flexbox layout patterns for web UI.",
                "# CSS Grid\nDefine responsive grid-template-columns.\n",
            )
            core = AIRCore(tmp_path / "ws", source_skills_dirs=[src_dir], use_embeddings=False)
            core.sync_from_source_dir(trust_new=True, force=True)

            profile = AgentProfile(
                profile_id="no-css-agent",
                name="No CSS Agent",
                domain_tags=["python"],
                allow_out_of_profile=True,
                strict_profile=False,
                forbidden_tags=["CSS"],
            )
            _, decision = core.search("responsive CSS grid flexbox layout", profile=profile)
            self.assertEqual(decision.outcome, SelectionOutcome.NO_SKILL_NEEDED)
            self.assertTrue(
                any(
                    r["skill_id"] == "css-grid-system" and r["reason"] == "forbidden_profile_tag"
                    for r in decision.rejected
                )
            )

    def test_mcp_air_search_skills_accepts_strict_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_dir = tmp_path / "skills"
            _write_skill(
                src_dir,
                "icon-design-helper",
                "Create a custom SVG icon family with optical alignment for toolbar UI.",
                "# Icon Guidelines\nMatch Lucide stroke weight and optical grid.\n",
            )
            core = AIRCore(tmp_path / "ws", source_skills_dirs=[src_dir], use_embeddings=False)
            core.sync_from_source_dir(trust_new=True, force=True)
            server = AIRMcpServer(core)

            tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert tools_resp is not None
            search_tool = next(
                t for t in tools_resp["result"]["tools"] if t["name"] == "air_search_skills"
            )
            self.assertIn("strict_profile", search_tool["inputSchema"]["properties"])

            # strict_profile=False (default) allows cross-domain selection
            open_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "air_search_skills",
                        "arguments": {
                            "query": "Lucide stroke weight optical alignment toolbar icon",
                            "profile_tags": ["backend", "sql"],
                        },
                    },
                }
            )
            assert open_resp is not None
            open_payload = json.loads(open_resp["result"]["content"][0]["text"])
            self.assertEqual(open_payload["verdict"], "SELECT")

            # strict_profile=True rejects out-of-profile candidate
            strict_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "air_search_skills",
                        "arguments": {
                            "query": "Lucide stroke weight optical alignment toolbar icon",
                            "profile_tags": ["backend", "sql"],
                            "strict_profile": True,
                        },
                    },
                }
            )
            assert strict_resp is not None
            strict_payload = json.loads(strict_resp["result"]["content"][0]["text"])
            self.assertEqual(strict_payload["verdict"], "NO_SKILL_NEEDED")
            self.assertIsNone(strict_payload["primary"])
            self.assertEqual(strict_payload["supporting"], [])
            self.assertTrue(
                any(
                    r["skill_id"] == "icon-design-helper" and r["reason"] == "out_of_profile"
                    for r in strict_payload["rejection_reasons"]
                )
            )


if __name__ == "__main__":
    unittest.main()
