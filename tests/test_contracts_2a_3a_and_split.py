"""Tests for Contract 2A (auto-STALE on missing skill dir), Contract 3A (strict transitive deps), and split-root migration."""

from __future__ import annotations

import json
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

from air_runtime.adapters.antigravity import AntigravityAdapter
from air_runtime.adapters.codex_desktop import CodexDesktopAdapter
from air_runtime.core import AIRCore
from air_runtime.indexer import SearchCandidate, SearchResult
from air_runtime.models import (
    PolicyModality,
    PolicyRule,
    PolicySourceType,
    Scope,
    SelectionOutcome,
    SkillState,
)
from air_runtime.registry import SkillsRegistry
from air_runtime.selection_gate import SelectionGate


def _write_skill(
    root: Path,
    dir_name: str,
    *,
    skill_id: str | None = None,
    name: str | None = None,
    description: str = "Test skill description",
    body: str = "# Skill\n\nFollow instructions.\n",
    dependencies: list[str] | None = None,
    conflicts_with: list[str] | None = None,
) -> Path:
    sdir = root / dir_name
    sdir.mkdir(parents=True, exist_ok=True)
    sid = skill_id or dir_name
    sname = name or sid
    lines = [
        "---",
        f"name: {sname}",
        f"skill_id: {sid}",
        f"description: {description}",
    ]
    if dependencies:
        lines.append(f"dependencies: [{', '.join(dependencies)}]")
    if conflicts_with:
        lines.append(f"conflicts_with: [{', '.join(conflicts_with)}]")
    lines.extend(["---", "", body])
    (sdir / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")
    return sdir


class TestContracts2A3AAndSplitRoot(unittest.TestCase):
    # --- Contract 2A: Auto-STALE on missing/deleted skill directory when root is alive ---
    def test_contract_2a_deleted_skill_auto_stale_and_index_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "skills"
            _write_skill(
                src,
                "ephemeral-widget",
                description="Ephemeral widget builder for dashboards",
                body="# Ephemeral Widget\n\nBuild ephemeral widgets.\n",
            )
            core = AIRCore(
                root / "ws",
                use_embeddings=False,
                source_skills_dirs=[src],
                auto_sync_interval_sec=0.0,
            )
            sum1 = core.sync_from_source_dir(trust_new=True, force=True)
            self.assertIn("ephemeral-widget", sum1.new_activated)

            # Confirm active discovery finds it
            sr_before, dec_before = core.search("ephemeral widget builder", use_embeddings=False)
            self.assertEqual(dec_before.outcome, SelectionOutcome.SELECT)
            self.assertEqual(dec_before.primary.skill_id, "ephemeral-widget")

            # Delete skill directory while root is alive
            shutil.rmtree(src / "ephemeral-widget")
            sum2 = core.sync_from_source_dir(force=True)
            self.assertIn("ephemeral-widget", sum2.missing_sources)
            self.assertIn("ephemeral-widget", sum2.staled_missing)
            self.assertEqual(sum2.errors, [])

            # Immutable snapshot preserved in STALE state
            snap = core.registry.get_skill("ephemeral-widget", active_only=False)
            self.assertEqual(snap.state, SkillState.STALE)

            # Removed from normal active search
            sr_normal, _ = core.search(
                "ephemeral widget builder",
                use_embeddings=False,
                sync_if_needed=False,
            )
            self.assertNotIn("ephemeral-widget", [c.skill_id for c in sr_normal.candidates])

            # Still findable by explicit $skill lookup in index
            sr_explicit = core.index.search("$ephemeral-widget", top_k=5, use_embeddings=False)
            self.assertIn("ephemeral-widget", [c.skill_id for c in sr_explicit.candidates])

    def test_contract_2a_missing_root_and_pinned_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root1 = root / "root1"
            root2 = root / "root2"
            root1.mkdir(parents=True)
            root2.mkdir(parents=True)

            _write_skill(root1, "pinned-skill", description="Pinned skill")
            _write_skill(root2, "normal-skill", description="Normal skill")

            core = AIRCore(
                root / "ws",
                use_embeddings=False,
                source_skills_dirs=[root1, root2],
                auto_sync_interval_sec=0.0,
            )
            core.sync_from_source_dir(trust_new=True, force=True)
            core.registry.set_pin("pinned-skill", True, reason="keep")

            # 1. Delete entire root2 -> missing_root error, NO lifecycle state touched
            shutil.rmtree(root2)
            sum_missing_root = core.sync_from_source_dir(force=True)
            self.assertTrue(
                any(e["error"] == f"missing_root:{root2.resolve()}" for e in sum_missing_root.errors)
            )
            self.assertEqual(sum_missing_root.staled_missing, [])
            self.assertEqual(
                core.registry.get_skill("normal-skill", active_only=True).state,
                SkillState.ACTIVE,
            )

            # 2. Restore root2 (empty), delete pinned-skill from root1 -> pinned_missing error, state intact
            root2.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(root1 / "pinned-skill")
            sum_pinned = core.sync_from_source_dir(force=True)
            self.assertIn("pinned-skill", sum_pinned.missing_sources)
            self.assertNotIn("pinned-skill", sum_pinned.staled_missing)
            self.assertTrue(
                any(e["error"] == "pinned_missing:pinned-skill" for e in sum_pinned.errors)
            )
            self.assertEqual(
                core.registry.get_skill("pinned-skill", active_only=True).state,
                SkillState.ACTIVE,
            )
            # normal-skill (unpinned, missing from restored empty root2) WAS staled
            self.assertIn("normal-skill", sum_pinned.staled_missing)
            self.assertEqual(
                core.registry.get_skill("normal-skill", active_only=False).state,
                SkillState.STALE,
            )

            # 3. Reappearing STALE or ARCHIVED skill is not silently reactivated
            _write_skill(root2, "normal-skill", description="Normal skill", body="# Reappeared\n")
            core.registry.set_lifecycle_state("normal-skill", SkillState.ARCHIVED, reason="retired")
            core.sync_from_source_dir(force=True)
            self.assertEqual(
                core.registry.get_skill("normal-skill", active_only=False).state,
                SkillState.ARCHIVED,
            )

    # --- Contract 3A: Strict Transitive Dependency Closure ---
    def test_contract_3a_transitive_closure_and_cycle_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg = SkillsRegistry(root / "reg")

            # Chain: A -> B -> C (with max_supporting=1, all 3 must still be selected!)
            _write_skill(root / "src", "skill-c", name="Skill C")
            _write_skill(root / "src", "skill-b", name="Skill B", dependencies=["skill-c"])
            _write_skill(root / "src", "skill-a", name="Skill A", dependencies=["skill-b"])

            # Cycle: cyc-a -> cyc-b -> cyc-a
            _write_skill(root / "src", "cyc-a", name="Cycle A", dependencies=["cyc-b"])
            _write_skill(root / "src", "cyc-b", name="Cycle B", dependencies=["cyc-a"])

            for sid in ("skill-c", "skill-b", "skill-a", "cyc-a", "cyc-b"):
                reg.import_skill(root / "src" / sid, version="1.0.0", activate=True)

            gate = SelectionGate(max_supporting=1)

            # 1. Transitive A -> B -> C all selected without truncation by max_supporting=1
            sr_chain = SearchResult(
                status="ok",
                candidates=[SearchCandidate("skill-a", "1.0.0", "Skill A", "d", SkillState.ACTIVE, 0.9)],
                error_detail=None,
                index_revision=1,
                embedding_model=None,
                latency_ms=1.0,
            )
            dec_chain = gate.select(sr_chain, registry=reg)
            self.assertEqual(dec_chain.outcome, SelectionOutcome.SELECT)
            self.assertEqual(
                [c.skill_id for c in dec_chain.selected],
                ["skill-a", "skill-b", "skill-c"],
            )

            # 2. Cycle cyc-a -> cyc-b -> cyc-a terminates cleanly
            sr_cyc = SearchResult(
                status="ok",
                candidates=[SearchCandidate("cyc-a", "1.0.0", "Cycle A", "d", SkillState.ACTIVE, 0.9)],
                error_detail=None,
                index_revision=1,
                embedding_model=None,
                latency_ms=1.0,
            )
            dec_cyc = gate.select(sr_cyc, registry=reg)
            self.assertEqual(dec_cyc.outcome, SelectionOutcome.SELECT)
            self.assertEqual([c.skill_id for c in dec_cyc.selected], ["cyc-a", "cyc-b"])

    def test_contract_3a_blocks_on_missing_or_forbidden_transitive_dep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg = SkillsRegistry(root / "reg")

            _write_skill(root / "src", "leaf-c", name="Forbidden Leaf Name")
            _write_skill(root / "src", "mid-b", name="Mid B", dependencies=["leaf-c"])
            _write_skill(root / "src", "top-a", name="Top A", dependencies=["mid-b"])
            _write_skill(root / "src", "broken-p", name="Broken Parent", dependencies=["does-not-exist"])

            for sid in ("leaf-c", "mid-b", "top-a", "broken-p"):
                reg.import_skill(root / "src" / sid, version="1.0.0", activate=True)

            gate = SelectionGate()

            # 1. Missing dependency -> BLOCKED_RESOLUTION
            sr_missing = SearchResult(
                status="ok",
                candidates=[SearchCandidate("broken-p", "1.0.0", "Broken Parent", "d", SkillState.ACTIVE, 0.9)],
                error_detail=None,
                index_revision=1,
                embedding_model=None,
                latency_ms=1.0,
            )
            dec_missing = gate.select(sr_missing, registry=reg)
            self.assertEqual(dec_missing.outcome, SelectionOutcome.BLOCKED_RESOLUTION)
            self.assertEqual(dec_missing.escalation_skill, "instruction-conflict-resolution")
            self.assertIn("does-not-exist", dec_missing.escalation_reason or "")

            # 2. Forbidden transitive dependency (matched by real effective name) -> BLOCKED_RESOLUTION
            sr_chain = SearchResult(
                status="ok",
                candidates=[SearchCandidate("top-a", "1.0.0", "Top A", "d", SkillState.ACTIVE, 0.9)],
                error_detail=None,
                index_revision=1,
                embedding_model=None,
                latency_ms=1.0,
            )
            forbid_leaf = [
                PolicyRule(
                    "f-leaf",
                    Scope.PROJECT,
                    PolicyModality.FORBID,
                    "Forbidden Leaf Name",
                    "leaf forbidden",
                    PolicySourceType.MANAGED,
                )
            ]
            dec_forbid = gate.select(sr_chain, policies=forbid_leaf, registry=reg)
            self.assertEqual(dec_forbid.outcome, SelectionOutcome.BLOCKED_RESOLUTION)
            self.assertEqual(dec_forbid.escalation_skill, "instruction-conflict-resolution")
            self.assertIn("leaf-c", dec_forbid.escalation_reason or "")

    # --- Isolated Split-Root Migration Simulation ---
    def test_isolated_split_root_migration_and_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core_dir = root / "skills"
            lib_dir = root / "skills-library"
            core_dir.mkdir(parents=True)
            lib_dir.mkdir(parents=True)

            _write_skill(core_dir, "core-router", description="Core routing skill")
            _write_skill(
                core_dir,
                "movable-skill",
                description="Movable analytics skill",
                body="# Movable\nInitial v1 body.\n",
            )
            _write_skill(
                lib_dir,
                "lib-helper",
                description="Library helper skill",
                body="# Lib Helper\nInitial library body.\n",
            )

            air = AIRCore(
                root / "ws",
                use_embeddings=False,
                source_skills_dirs=[core_dir, lib_dir],
                auto_sync_interval_sec=0.0,
            )

            # 1. Both roots sync cleanly
            sum1 = air.sync_from_source_dir(trust_new=True, force=True)
            self.assertCountEqual(sum1.new_activated, ["core-router", "movable-skill", "lib-helper"])
            self.assertEqual(sum1.errors, [])

            # 2. Move movable-skill from skills/ to skills-library/ -> stays active, zero duplicate conflict
            shutil.move(str(core_dir / "movable-skill"), str(lib_dir / "movable-skill"))
            sum2 = air.sync_from_source_dir(force=True)
            self.assertEqual(sum2.errors, [])
            self.assertEqual(sum2.staled_missing, [])
            self.assertEqual(
                air.registry.get_skill("movable-skill", active_only=True).state,
                SkillState.ACTIVE,
            )

            # 3. Edit movable-skill in skills-library/ -> auto-bumps & re-indexes
            _write_skill(
                lib_dir,
                "movable-skill",
                description="Movable analytics skill",
                body="# Movable\nUpdated v2 quantum telemetry body.\n",
            )
            sum3 = air.sync_from_source_dir(force=True)
            self.assertIn("movable-skill", sum3.updated_active)
            self.assertIsNotNone(sum3.index_sync)
            self.assertEqual(
                air.registry.get_skill("movable-skill", active_only=True).version,
                "0.1.1",
            )
            sr_edited, dec_edited = air.search("quantum telemetry", use_embeddings=False, sync_if_needed=False)
            self.assertEqual(dec_edited.outcome, SelectionOutcome.SELECT)
            self.assertEqual(dec_edited.primary.skill_id, "movable-skill")

            # 4. Both CodexDesktopAdapter and AntigravityAdapter generate valid multi-root MCP configs
            codex_toml = CodexDesktopAdapter().generate_mcp_config(
                python_exe="python",
                workspace_dir=str(root / "ws"),
                source_dirs=[core_dir, lib_dir],
                pythonpath="G:/projects/air/src",
            )
            parsed_toml = tomllib.loads(codex_toml)
            toml_args = parsed_toml["mcp_servers"]["air_skills"]["args"]
            self.assertEqual(toml_args.count("--source-dir"), 2)
            self.assertIn(str(core_dir), toml_args)
            self.assertIn(str(lib_dir), toml_args)

            ag_json = json.loads(
                AntigravityAdapter().generate_mcp_config(
                    python_exe="python",
                    workspace_dir=str(root / "ws"),
                    source_dirs=[core_dir, lib_dir],
                    pythonpath="G:/projects/air/src",
                )
            )
            ag_args = ag_json["mcpServers"]["air_skills"]["args"]
            self.assertEqual(ag_args.count("--source-dir"), 2)
            self.assertIn(str(core_dir), ag_args)
            self.assertIn(str(lib_dir), ag_args)


if __name__ == "__main__":
    unittest.main()
