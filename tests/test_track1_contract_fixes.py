"""Targeted regression tests for Track 1 confirmed runtime & metadata contract fixes."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from air_runtime import (
    AIRCore,
    AIRMcpServer,
    BlockedResolutionError,
    PolicyModality,
    PolicyRule,
    PolicySourceType,
    Scope,
    SkillsRegistry,
    StaleResolutionError,
)
from air_runtime.adapters.base import NativeAuthorityConflictError


def _write_skill(
    root: Path,
    skill_id: str,
    *,
    version: str = "1.0.0",
    description: str = "Test skill description.",
    body: str = "## Procedure\nFollow steps.",
    dependencies: list[str] | None = None,
    conflicts_with: list[str] | None = None,
) -> Path:
    sdir = root / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"name: {skill_id}",
        f"description: {description}",
        f"version: {version}",
    ]
    if dependencies:
        lines.append(f"dependencies: [{', '.join(dependencies)}]")
    if conflicts_with:
        lines.append(f"conflicts_with: [{', '.join(conflicts_with)}]")
    lines.extend(["---", "", body, ""])
    (sdir / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")
    return sdir


def _mcp_call(mcp: AIRMcpServer, name: str, arguments: dict) -> dict:
    resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert resp is not None
    return resp["result"]


class TestTrack1ContractFixes(unittest.TestCase):
    def test_defect1_load_skill_blocks_missing_forbidden_conflicting_deps_and_require_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "ws"
            src = tmp_path / "skills"

            _write_skill(src, "parent-missing-dep", dependencies=["nonexistent-dep"])
            _write_skill(src, "dep-forbidden", body="## Dep\nForbidden dep.")
            _write_skill(src, "parent-forbidden-dep", dependencies=["dep-forbidden"])
            _write_skill(src, "dep-a", body="## Dep A\nA")
            _write_skill(src, "dep-b", body="## Dep B\nB", conflicts_with=["dep-a"])
            _write_skill(src, "parent-conflict-deps", dependencies=["dep-a", "dep-b"])
            _write_skill(src, "solo-skill", body="## Solo\nIndependent")
            _write_skill(src, "req-skill", body="## Req\nRequired")

            core = AIRCore(ws, use_embeddings=False, source_skills_dir=src, auto_sync_interval_sec=0.0)
            core.sync_from_source_dir(trust_new=True, force=True)

            # 1a. Missing transitive dependency -> BlockedResolutionError with escalation_skill
            with self.assertRaises(BlockedResolutionError) as ctx_missing:
                core.load_skill("parent-missing-dep", session_id="t1-sess")
            self.assertEqual(ctx_missing.exception.escalation_skill, "instruction-conflict-resolution")

            # 1b. Forbidden transitive dependency -> BlockedResolutionError (and MCP surfaces escalation_skill)
            forbid_dep = PolicyRule(
                rule_id="forbid-dep",
                scope=Scope.PROJECT,
                modality=PolicyModality.FORBID,
                target_pattern="dep-forbidden",
                reason="Blocked dep",
            )
            with self.assertRaises(BlockedResolutionError):
                core.load_skill("parent-forbidden-dep", session_id="t1-sess", policies=[forbid_dep])

            core.policies = [forbid_dep]
            mcp = AIRMcpServer(core)
            mcp_res = _mcp_call(
                mcp,
                "air_load_skill",
                {"skill_id": "parent-forbidden-dep", "session_id": "t1-mcp"},
            )
            self.assertTrue(mcp_res["isError"])
            err_data = json.loads(mcp_res["content"][0]["text"])
            self.assertEqual(err_data["error_type"], "BlockedResolutionError")
            self.assertEqual(err_data["escalation_skill"], "instruction-conflict-resolution")

            # 1c. Conflicting transitive dependencies -> BlockedResolutionError
            core.policies = []
            with self.assertRaises(BlockedResolutionError):
                core.load_skill("parent-conflict-deps", session_id="t1-sess")

            # 1d. REQUIRE vs FORBID conflict -> BlockedResolutionError (or NativeAuthorityConflictError if native)
            req_rule = PolicyRule(
                rule_id="req-rule",
                scope=Scope.PROJECT,
                modality=PolicyModality.REQUIRE,
                target_pattern="req-skill",
                reason="Always required",
            )
            forbid_req = PolicyRule(
                rule_id="forbid-req",
                scope=Scope.PROJECT,
                modality=PolicyModality.FORBID,
                target_pattern="req-skill",
                reason="Forbidden",
            )
            with self.assertRaises(BlockedResolutionError):
                core.load_skill("solo-skill", session_id="t1-sess", policies=[req_rule, forbid_req])

            native_forbid = PolicyRule(
                rule_id="native-forbid-req",
                scope=Scope.GLOBAL,
                modality=PolicyModality.FORBID,
                target_pattern="req-skill",
                reason="Native forbid",
                source_type=PolicySourceType.NATIVE,
            )
            with self.assertRaises(NativeAuthorityConflictError):
                core.load_skill("solo-skill", session_id="t1-sess", policies=[req_rule, native_forbid])

            # 1e. Compatible REQUIRE rule auto-includes req-skill alongside solo-skill
            load_res, _, _ = core.load_skill("solo-skill", policies=[req_rule], session_id="s-req")
            loaded_ids = {s.skill_id for s in load_res.skills}
            self.assertEqual(loaded_ids, {"solo-skill", "req-skill"})

            # 1f. Conflict with already-loaded skill in session
            core.load_skill("dep-a", session_id="s-conflict")
            with self.assertRaises(BlockedResolutionError):
                core.load_skill("dep-b", session_id="s-conflict")

    def test_defect1_toctou_expected_content_hash_and_mcp_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "ws"
            src = tmp_path / "skills"
            sdir = _write_skill(src, "mutable-skill", body="## V1\nInitial body.")

            core = AIRCore(ws, use_embeddings=False, source_skills_dir=src, auto_sync_interval_sec=0.0)
            core.sync_from_source_dir(trust_new=True, force=True)
            mcp = AIRMcpServer(core)

            search_out = json.loads(_mcp_call(mcp, "air_search_skills", {"query": "mutable-skill"})["content"][0]["text"])
            cand_hash = search_out["candidates"][0]["content_hash"]

            # Mismatched expected_content_hash fails closed with StaleResolutionError
            with self.assertRaises(StaleResolutionError):
                core.load_skill("mutable-skill", session_id="toctou-sess", expected_content_hash="deadbeef")

            # Modify skill on disk after search; MCP air_load_skill auto-syncs and catches TOCTOU drift
            (sdir / "SKILL.md").write_text(
                "---\nname: mutable-skill\ndescription: Test skill description.\nversion: 1.0.0\n---\n\n## V2\nModified body.\n",
                encoding="utf-8",
            )
            mcp_load = _mcp_call(
                mcp,
                "air_load_skill",
                {
                    "skill_id": "mutable-skill",
                    "session_id": "toctou-mcp",
                    "expected_content_hash": cand_hash,
                },
            )
            self.assertTrue(mcp_load["isError"])
            err_data = json.loads(mcp_load["content"][0]["text"])
            self.assertEqual(err_data["error_type"], "StaleResolutionError")

    def test_defect2_overlay_scope_target_isolation_migration_and_global_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "ws"
            src = tmp_path / "skills"
            _write_skill(src, "scoped-skill", body="## Base\nBase body.")

            # Simulate legacy DB without scope_target column on overlays
            legacy_reg = SkillsRegistry(ws)
            with legacy_reg._connect() as conn:
                conn.execute("DROP TABLE overlays")
                conn.execute(
                    """
                    CREATE TABLE overlays (
                        overlay_id TEXT PRIMARY KEY,
                        skill_id TEXT NOT NULL,
                        scope TEXT NOT NULL,
                        extra_aliases_json TEXT NOT NULL DEFAULT '[]',
                        extra_exclusions_json TEXT NOT NULL DEFAULT '[]',
                        extra_instructions TEXT NOT NULL DEFAULT '',
                        disabled INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    )
                    """
                )

            core = AIRCore(ws, use_embeddings=False, source_skills_dir=src)
            core.sync_from_source_dir(trust_new=True, force=True)

            # Verify ALTER TABLE migration added scope_target
            with core.registry._connect() as conn:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(overlays)").fetchall()}
            self.assertIn("scope_target", cols)

            # Add GLOBAL, PROJECT (proj-A, proj-B disabled), AGENT (agent-X), and legacy PROJECT (None) overlays
            core.registry.add_overlay(
                "scoped-skill",
                scope=Scope.GLOBAL,
                extra_instructions="Global note.",
            )
            core.registry.add_overlay(
                "scoped-skill",
                scope=Scope.PROJECT,
                scope_target="proj-A",
                extra_aliases=["alias-proj-A"],
                extra_instructions="Project A only.",
            )
            core.registry.add_overlay(
                "scoped-skill",
                scope=Scope.PROJECT,
                scope_target="proj-B",
                disabled=True,
                extra_aliases=["leaked-alias-proj-B"],
                extra_instructions="Project B disabled.",
            )
            core.registry.add_overlay(
                "scoped-skill",
                scope=Scope.AGENT,
                scope_target="agent-X",
                extra_instructions="Agent X only.",
            )

            # proj-A sees Global + proj-A, NOT proj-B or agent-X
            eff_a = core.registry.get_effective_skill("scoped-skill", project_id="proj-A")
            self.assertIn("Global note.", eff_a.body)
            self.assertIn("Project A only.", eff_a.body)
            self.assertNotIn("Project B disabled.", eff_a.body)
            self.assertNotIn("Agent X only.", eff_a.body)
            self.assertFalse(eff_a.provenance["overlay_disabled"])
            self.assertIn("alias-proj-A", eff_a.aliases_ru_en)

            # proj-B sees disabled=True
            eff_b = core.registry.get_effective_skill("scoped-skill", project_id="proj-B")
            self.assertTrue(eff_b.provenance["overlay_disabled"])

            # agent-X sees Global + agent-X
            eff_agent = core.registry.get_effective_skill("scoped-skill", profile_id="agent-X")
            self.assertIn("Agent X only.", eff_agent.body)
            self.assertNotIn("Project A only.", eff_agent.body)

            # Shared index.sqlite must index ONLY GLOBAL view (proj-B disabled=True and proj-A alias must NOT leak)
            core.sync(use_embeddings=False)
            with core.index._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM skill_docs WHERE skill_id = ?",
                    ("scoped-skill",),
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertIn("Global note.", row["body"])
            self.assertNotIn("Project A only.", row["body"])
            self.assertNotIn("alias-proj-A", row["aliases"])
            self.assertNotIn("leaked-alias-proj-B", row["aliases"])

    def test_defect3_cross_root_move_updates_source_uri_without_version_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "ws"
            root_a = tmp_path / "skills"
            root_b = tmp_path / "skills-library"
            root_a.mkdir()
            root_b.mkdir()

            src_a = _write_skill(root_a, "movable-skill", version="1.0.0", body="## Body\nUnchanged content.")

            core = AIRCore(
                ws,
                use_embeddings=False,
                source_skills_dirs=[root_a, root_b],
                auto_sync_interval_sec=0.0,
            )
            first_sync = core.sync_from_source_dir(trust_new=True, force=True)
            self.assertEqual(first_sync.new_activated, ["movable-skill"])
            pkg_before = core.registry.get_skill("movable-skill")
            self.assertEqual(pkg_before.version, "1.0.0")
            self.assertEqual(Path(pkg_before.source_uri).resolve(), src_a.resolve())

            # Move skill directory from root_a to root_b with identical content_hash
            dst_b = root_b / "movable-skill"
            shutil.move(str(src_a), str(dst_b))

            second_sync = core.sync_from_source_dir(trust_new=True, force=True)
            self.assertEqual(second_sync.updated_active, [])
            self.assertEqual(second_sync.unchanged, 1)
            self.assertIsNone(second_sync.index_sync)

            pkg_after = core.registry.get_skill("movable-skill")
            self.assertEqual(pkg_after.version, "1.0.0")
            self.assertEqual(pkg_after.content_hash, pkg_before.content_hash)
            self.assertEqual(Path(pkg_after.source_uri).resolve(), dst_b.resolve())


if __name__ == "__main__":
    unittest.main()
