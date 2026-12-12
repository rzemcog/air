"""Tests for Model 2 Hermes -> AIR staging bridge (hermes_bridge.py)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from air_runtime.hermes_bridge import HermesProposalBridge, HermesSkillProposal
from air_runtime.models import SkillState
from air_runtime.registry import SkillNotFoundError, SkillsRegistry
from air_runtime.relations import DerivedLineageStore, TransformationOp

REAL_HERMES_SKILLS_DIR = Path(r"C:\Users\EgL\AppData\Local\hermes\skills")


def _write_skill_md(skill_dir: Path, name: str, description: str, extra_fm: str = "", body: str = "") -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    effective_body = body or f"# {name}\n\nInstructions for {name}."
    content = (
        f"---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        f"{extra_fm}"
        f"---\n\n"
        f"{effective_body}\n"
    )
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(content, encoding="utf-8")
    return skill_md


class TestHermesProposalBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.hermes_skills = self.root / "hermes" / "skills"
        self.hermes_skills.mkdir(parents=True, exist_ok=True)
        self.bridge = HermesProposalBridge()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_synthetic_profile(self) -> dict[str, Path]:
        # 1. Unmodified bundled skill (must NOT produce a proposal).
        unmodified_md = _write_skill_md(
            self.hermes_skills / "research" / "unmodified-bundled",
            "unmodified-bundled",
            "An unmodified bundled skill.",
        )
        unmodified_md5 = hashlib.md5(unmodified_md.read_bytes()).hexdigest()

        # 2. Patched bundled skill -> bundled_overlay + verified_ledger.
        patched_md = _write_skill_md(
            self.hermes_skills / "software-development" / "patched-bundled",
            "patched-bundled",
            "A locally patched bundled skill.",
            body="# Patched\n\nAdded local safety guard.",
        )
        stale_manifest_md5 = "0" * 32

        # 3. Newly authored skill -> new_authored + verified_ledger.
        _write_skill_md(
            self.hermes_skills / "authored-skill",
            "authored-skill",
            "A newly authored Hermes skill.",
        )

        # 4. Derived update skill -> derived_update + verified_ledger.
        _write_skill_md(
            self.hermes_skills / "software-development" / "my-derived-hermes",
            "my-derived-hermes",
            "Derived adapter skill.",
            extra_fm="universal_source: ~/.agents/skills-library/my-derived/SKILL.md\n",
        )

        # 5. Untracked skill with recent mtime -> unknown_provenance (NOT attributed by mtime).
        untracked_md = _write_skill_md(
            self.hermes_skills / "mystery-skill",
            "mystery-skill",
            "Skill with no ledger events.",
        )
        os.utime(untracked_md, None)

        # 6. Archived skill in .archive/ -> must be ignored.
        _write_skill_md(
            self.hermes_skills / ".archive" / "old-archived",
            "old-archived",
            "Archived skill.",
        )

        # Write .bundled_manifest
        manifest = self.hermes_skills / ".bundled_manifest"
        manifest.write_text(
            f"unmodified-bundled:{unmodified_md5}\n"
            f"patched-bundled:{stale_manifest_md5}\n",
            encoding="utf-8",
        )

        # Write .curator_ledger.jsonl
        ledger = self.hermes_skills / ".curator_ledger.jsonl"
        events = [
            {
                "id": "e1",
                "ts": "2026-10-10T01:00:00+00:00",
                "actor": "curator",
                "action": "patch",
                "skill": "patched-bundled",
            },
            {
                "id": "e2",
                "ts": "2026-10-11T02:00:00+00:00",
                "actor": "curator",
                "action": "patch",
                "skill": "patched-bundled",
            },
            {
                "id": "e3",
                "ts": "2026-10-12T03:00:00+00:00",
                "actor": "agent",
                "action": "create",
                "skill": "authored-skill",
            },
            {
                "id": "e4",
                "ts": "2026-10-12T04:00:00+00:00",
                "actor": "agent",
                "action": "patch",
                "skill": "my-derived-hermes",
            },
        ]
        ledger.write_text(
            "\n".join(json.dumps(ev) for ev in events) + "\n",
            encoding="utf-8",
        )
        return {"patched_md": patched_md, "untracked_md": untracked_md, "ledger": ledger}

    def test_scan_synthetic_profile_classification_and_provenance(self) -> None:
        self._build_synthetic_profile()
        proposals = self.bridge.scan_hermes_profile(self.hermes_skills, "synthetic")
        by_id = {p.skill_id: p for p in proposals}

        self.assertNotIn("unmodified-bundled", by_id)
        self.assertNotIn("old-archived", by_id)
        self.assertEqual(
            set(by_id.keys()),
            {"patched-bundled", "authored-skill", "my-derived-hermes", "mystery-skill"},
        )

        patched = by_id["patched-bundled"]
        self.assertEqual(patched.proposal_kind, "bundled_overlay")
        self.assertEqual(patched.provenance_status, "verified_ledger")
        self.assertEqual(patched.ledger_event_count, 2)
        self.assertEqual(patched.last_ledger_ts, "2026-10-11T02:00:00+00:00")

        authored = by_id["authored-skill"]
        self.assertEqual(authored.proposal_kind, "new_authored")
        self.assertEqual(authored.provenance_status, "verified_ledger")
        self.assertEqual(authored.ledger_event_count, 1)

        derived = by_id["my-derived-hermes"]
        self.assertEqual(derived.proposal_kind, "derived_update")
        self.assertEqual(derived.provenance_status, "verified_ledger")

        mystery = by_id["mystery-skill"]
        self.assertEqual(mystery.proposal_kind, "new_authored")
        self.assertEqual(mystery.provenance_status, "unknown_provenance")
        self.assertEqual(mystery.ledger_event_count, 0)
        self.assertIsNone(mystery.last_ledger_ts)
        self.assertFalse(mystery.trust_assessment.provenance_verified)

        for prop in proposals:
            self.assertIsInstance(prop, HermesSkillProposal)
            self.assertEqual(prop.hermes_profile, "synthetic")
            self.assertEqual(prop.trust_assessment.mutation_authority, "proposal_only")
            self.assertEqual(prop.trust_assessment.security_status, "unscanned")
            self.assertEqual(prop.trust_assessment.functional_validity, "unverified")

    def test_stage_proposal_into_air_never_activates_and_preserves_lkg_lineage(self) -> None:
        paths = self._build_synthetic_profile()
        proposals = {p.skill_id: p for p in self.bridge.scan_hermes_profile(self.hermes_skills, "sebas-p")}
        patched = proposals["patched-bundled"]

        before_bytes = paths["patched_md"].read_bytes()
        before_mtime = paths["patched_md"].stat().st_mtime_ns

        registry = SkillsRegistry(self.root / "air_registry")
        lineage = DerivedLineageStore(self.root / "air_lineage.sqlite")
        lineage.record_transformation(
            derived_id="patched-bundled",
            version="0.1.0",
            op=TransformationOp.REPAIR,
            source_hashes={"patched-bundled": "old_upstream_hash_123456"},
            patch_intents=[{"note": "existing canon"}],
            active_revision="rev-lkg-1",
            status="active",
        )

        dry = self.bridge.stage_proposal_into_air(
            patched, registry, lineage_store=lineage, dry_run=True
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["target_state"], SkillState.STAGED.value)
        with self.assertRaises(SkillNotFoundError):
            registry.get_skill("patched-bundled", active_only=False)

        result = self.bridge.stage_proposal_into_air(
            patched, registry, lineage_store=lineage, dry_run=False
        )
        self.assertEqual(result["target_state"], SkillState.STAGED.value)
        self.assertFalse(result["auto_activation_allowed"])
        self.assertEqual(result["lineage_status"], "staged_conflict")
        self.assertEqual(result["provenance"]["hermes_profile"], "sebas-p")
        self.assertEqual(result["provenance"]["ledger_event_count"], 2)
        self.assertEqual(result["provenance"]["provenance_status"], "verified_ledger")
        self.assertEqual(result["provenance"]["proposal_kind"], "bundled_overlay")

        # Must NEVER be active in AIR canon.
        with self.assertRaises(SkillNotFoundError):
            registry.get_skill("patched-bundled", active_only=True)

        staged_pkg = registry.get_skill("patched-bundled", active_only=False)
        self.assertEqual(staged_pkg.state, SkillState.STAGED)
        self.assertEqual(staged_pkg.provenance["hermes_profile"], "sebas-p")
        self.assertEqual(staged_pkg.provenance["ledger_event_count"], 2)
        self.assertEqual(staged_pkg.provenance["provenance_status"], "verified_ledger")
        self.assertEqual(staged_pkg.provenance["proposal_kind"], "bundled_overlay")
        self.assertEqual(staged_pkg.provenance["source_path"], str(patched.source_path))

        # Hermes source file must remain 100% untouched.
        self.assertEqual(paths["patched_md"].read_bytes(), before_bytes)
        self.assertEqual(paths["patched_md"].stat().st_mtime_ns, before_mtime)

        # DerivedLineageStore must preserve last-known-good active_revision.
        artifact = lineage.get_derived_artifact("patched-bundled")
        self.assertIsNotNone(artifact)
        assert artifact is not None
        self.assertEqual(artifact.status, "staged_conflict")
        self.assertEqual(artifact.active_revision, "rev-lkg-1")

    def test_scan_real_hermes_skills_read_only(self) -> None:
        if not REAL_HERMES_SKILLS_DIR.exists():
            self.skipTest(f"Real Hermes skills dir not found: {REAL_HERMES_SKILLS_DIR}")

        ledger_path = REAL_HERMES_SKILLS_DIR / ".curator_ledger.jsonl"
        manifest_path = REAL_HERMES_SKILLS_DIR / ".bundled_manifest"
        ledger_stat_before = ledger_path.stat() if ledger_path.exists() else None
        manifest_stat_before = manifest_path.stat() if manifest_path.exists() else None

        proposals = self.bridge.scan_hermes_profile(REAL_HERMES_SKILLS_DIR, "default")
        self.assertGreater(len(proposals), 0)

        for prop in proposals:
            self.assertEqual(prop.trust_assessment.mutation_authority, "proposal_only")
            self.assertEqual(prop.trust_assessment.security_status, "unscanned")
            self.assertEqual(prop.trust_assessment.functional_validity, "unverified")
            self.assertIn(prop.provenance_status, {"verified_ledger", "unknown_provenance"})

        if ledger_stat_before is not None:
            ledger_stat_after = ledger_path.stat()
            self.assertEqual(ledger_stat_after.st_mtime_ns, ledger_stat_before.st_mtime_ns)
            self.assertEqual(ledger_stat_after.st_size, ledger_stat_before.st_size)
        if manifest_stat_before is not None:
            manifest_stat_after = manifest_path.stat()
            self.assertEqual(manifest_stat_after.st_mtime_ns, manifest_stat_before.st_mtime_ns)
            self.assertEqual(manifest_stat_after.st_size, manifest_stat_before.st_size)

    def test_cli_hermes_scan_and_hermes_stage_on_fixture(self) -> None:
        import contextlib
        import io
        from air_runtime.cli import main as cli_main

        paths = self._build_synthetic_profile()
        before_bytes = paths["patched_md"].read_bytes()
        air_root = self.root / "air_cli_ws"
        hermes_home = self.root / "hermes"

        # 1. hermes-scan --json (strictly read-only)
        buf_scan = io.StringIO()
        with contextlib.redirect_stdout(buf_scan):
            rc_scan = cli_main(
                [
                    "--root",
                    str(air_root),
                    "--no-embeddings",
                    "hermes-scan",
                    "--hermes-home",
                    str(hermes_home),
                    "--json",
                ]
            )
        self.assertEqual(rc_scan, 0)
        scan_out = json.loads(buf_scan.getvalue())
        self.assertEqual(scan_out["count"], 4)
        scanned_ids = {p["skill_id"] for p in scan_out["proposals"]}
        self.assertEqual(
            scanned_ids,
            {"patched-bundled", "authored-skill", "my-derived-hermes", "mystery-skill"},
        )

        # 2. hermes-stage --dry-run --skill-id patched-bundled --json
        buf_dry = io.StringIO()
        with contextlib.redirect_stdout(buf_dry):
            rc_dry = cli_main(
                [
                    "--root",
                    str(air_root),
                    "--no-embeddings",
                    "hermes-stage",
                    "--hermes-home",
                    str(hermes_home),
                    "--skill-id",
                    "patched-bundled",
                    "--dry-run",
                    "--json",
                ]
            )
        self.assertEqual(rc_dry, 0)
        dry_out = json.loads(buf_dry.getvalue())
        self.assertTrue(dry_out["dry_run"])
        self.assertEqual(dry_out["staged_count"], 1)
        self.assertEqual(dry_out["results"][0]["target_state"], SkillState.STAGED.value)

        reg_check = SkillsRegistry(air_root)
        with self.assertRaises(SkillNotFoundError):
            reg_check.get_skill("patched-bundled", active_only=False)

        # 3. hermes-stage --skill-id authored-skill --json -> STAGED, never ACTIVE
        buf_stage = io.StringIO()
        with contextlib.redirect_stdout(buf_stage):
            rc_stage = cli_main(
                [
                    "--root",
                    str(air_root),
                    "--no-embeddings",
                    "hermes-stage",
                    "--hermes-home",
                    str(hermes_home),
                    "--skill-id",
                    "authored-skill",
                    "--json",
                ]
            )
        self.assertEqual(rc_stage, 0)
        stage_out = json.loads(buf_stage.getvalue())
        self.assertFalse(stage_out["dry_run"])
        self.assertEqual(stage_out["staged_count"], 1)
        self.assertEqual(stage_out["results"][0]["target_state"], SkillState.STAGED.value)
        self.assertFalse(stage_out["results"][0]["auto_activation_allowed"])

        reg_after = SkillsRegistry(air_root)
        with self.assertRaises(SkillNotFoundError):
            reg_after.get_skill("authored-skill", active_only=True)
        staged = reg_after.get_skill("authored-skill", active_only=False)
        self.assertEqual(staged.state, SkillState.STAGED)
        self.assertEqual(paths["patched_md"].read_bytes(), before_bytes)


if __name__ == "__main__":
    unittest.main()
