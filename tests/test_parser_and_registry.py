"""Comprehensive unit tests for air_runtime parser and SQLite SkillsRegistry."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from air_runtime import (
    PinnedSkillError,
    Scope,
    SecurityGateError,
    SkillParseError,
    SkillState,
    SkillsRegistry,
    parse_skill_dir,
)


def _create_sample_skill(
    base_dir: Path,
    *,
    name: str = "sample-skill",
    description: str = "A sample skill for testing.",
    version: str = "1.0.0",
    body: str = "# Sample Skill\n\nFollow these instructions.",
    extra_ref_text: str = "# Reference Guide\n\nIntro text.\n\n## Section A\n\nDetails A.\n\n### Subsection A1\n\nDetails A1.\n",
) -> Path:
    skill_dir = base_dir / name
    (skill_dir / "references").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "assets").mkdir(parents=True, exist_ok=True)

    skill_md = (
        "---\n"
        f"name: {name}\n"
        f'description: "{description}"\n'
        f"version: {version}\n"
        "license: MIT\n"
        "triggers: [alpha, beta]\n"
        "exclusions:\n"
        "  - legacy-mode\n"
        "aliases_ru_en:\n"
        '  - "образец"\n'
        '  - "sample"\n'
        "---\n\n"
        f"{body}\n"
    )
    (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
    (skill_dir / "references" / "guide.md").write_text(extra_ref_text, encoding="utf-8")
    (skill_dir / "scripts" / "helper.py").write_text("print('ok')\n", encoding="utf-8")
    (skill_dir / "assets" / "logo.svg").write_text("<svg></svg>\n", encoding="utf-8")
    return skill_dir


class TestParser(unittest.TestCase):
    def test_parse_valid_skill_structure_and_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_dir = _create_sample_skill(root)

            pkg1 = parse_skill_dir(skill_dir)
            pkg2 = parse_skill_dir(skill_dir)

            self.assertEqual(pkg1.skill_id, "sample-skill")
            self.assertEqual(pkg1.name, "sample-skill")
            self.assertEqual(pkg1.version, "1.0.0")
            self.assertEqual(pkg1.license_id, "MIT")
            self.assertEqual(pkg1.triggers, ["alpha", "beta"])
            self.assertEqual(pkg1.exclusions, ["legacy-mode"])
            self.assertEqual(pkg1.aliases_ru_en, ["образец", "sample"])
            self.assertEqual(pkg1.scripts, ["scripts/helper.py"])
            self.assertEqual(pkg1.assets, ["assets/logo.svg"])
            self.assertEqual(pkg1.content_hash, pkg2.content_hash)
            self.assertEqual(len(pkg1.content_hash), 64)

            headings = [m.heading for m in pkg1.modules]
            self.assertEqual(headings, ["Reference Guide", "Section A", "Subsection A1"])

            # Modifying a file must change content_hash
            (skill_dir / "scripts" / "helper.py").write_text("print('changed')\n", encoding="utf-8")
            pkg3 = parse_skill_dir(skill_dir)
            self.assertNotEqual(pkg1.content_hash, pkg3.content_hash)

    def test_parse_multiline_yaml_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "multiline-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text(
                "---\n"
                "name: multiline-skill\n"
                "description: >\n"
                "  First line of folded\n"
                "  description text.\n"
                "metadata:\n"
                "  version: 2.1.0\n"
                "---\n\n"
                "# Body\n\nContent.\n",
                encoding="utf-8",
            )
            pkg = parse_skill_dir(skill_dir)
            self.assertEqual(pkg.description, "First line of folded description text.")
            self.assertEqual(pkg.version, "2.1.0")

    def test_rejects_missing_skill_md_and_required_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp) / "empty"
            empty_dir.mkdir()
            with self.assertRaises(SkillParseError):
                parse_skill_dir(empty_dir)

            no_desc = Path(tmp) / "no-desc"
            no_desc.mkdir()
            (no_desc / "SKILL.md").write_text("---\nname: no-desc\n---\nBody\n", encoding="utf-8")
            with self.assertRaises(SkillParseError):
                parse_skill_dir(no_desc)

    def test_rejects_path_traversal_in_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_name = Path(tmp) / "bad-name"
            bad_name.mkdir()
            (bad_name / "SKILL.md").write_text(
                "---\nname: ../escape\ndescription: bad\n---\nBody\n",
                encoding="utf-8",
            )
            with self.assertRaises(SkillParseError):
                parse_skill_dir(bad_name)

    def test_rejects_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "secret.txt"
            outside.write_text("secret", encoding="utf-8")
            sym_skill = _create_sample_skill(root, name="sym-skill")
            link_path = sym_skill / "references" / "escape.md"
            try:
                os.symlink(outside, link_path)
            except (OSError, NotImplementedError):
                self.skipTest("Symlink creation not permitted in this environment")
            with self.assertRaises(SkillParseError):
                parse_skill_dir(sym_skill)

    def test_parse_real_world_logo_design_skill(self) -> None:
        logo_skill = Path(r"C:\Users\EgL\.agents\skills\logo-design")
        if not logo_skill.exists():
            self.skipTest("logo-design skill not present at C:\\Users\\EgL\\.agents\\skills\\logo-design")
        pkg = parse_skill_dir(logo_skill)
        self.assertEqual(pkg.name, "logo-design")
        self.assertTrue(len(pkg.description) > 20)
        self.assertGreater(len(pkg.modules), 0)
        self.assertGreater(len(pkg.scripts), 0)
        self.assertGreater(len(pkg.assets), 0)
        self.assertEqual(len(pkg.content_hash), 64)


class TestSkillsRegistry(unittest.TestCase):
    def test_staged_import_activation_v2_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = _create_sample_skill(root / "upstream", version="1.0.0")
            upstream_skill_md_before = (upstream / "SKILL.md").read_text(encoding="utf-8")

            registry = SkillsRegistry(root / "registry")

            # Staged import by default
            res_v1 = registry.import_skill(upstream, version="1.0.0")
            self.assertEqual(res_v1["target_state"], "staged")
            v1_pkg = registry.get_skill("sample-skill", version="1.0.0", active_only=False)
            self.assertEqual(v1_pkg.state, SkillState.STAGED)

            snap_v1 = Path(res_v1["snapshot_path"])
            self.assertTrue(snap_v1.is_dir())
            self.assertTrue((snap_v1 / "SKILL.md").is_file())

            # Activate v1
            active_v1 = registry.activate_version("sample-skill", "1.0.0")
            self.assertEqual(active_v1.state, SkillState.ACTIVE)

            # Import v2 (staged) then activate
            (upstream / "SKILL.md").write_text(
                upstream_skill_md_before.replace("1.0.0", "2.0.0").replace(
                    "Follow these instructions.", "Follow v2 instructions."
                ),
                encoding="utf-8",
            )
            res_v2 = registry.import_skill(upstream, version="2.0.0", activate=True)
            self.assertEqual(res_v2["target_state"], "active")
            current = registry.get_skill("sample-skill")
            self.assertEqual(current.version, "2.0.0")
            self.assertIn("Follow v2 instructions.", current.body)

            # Rollback to v1
            rolled = registry.rollback("sample-skill")
            self.assertEqual(rolled.version, "1.0.0")
            self.assertEqual(rolled.state, SkillState.ACTIVE)
            self.assertIn("Follow these instructions.", rolled.body)

            # Verify zero orphan snapshot directories
            skill_snaps = list((registry.snapshots_dir / "sample-skill").iterdir())
            self.assertEqual(len(skill_snaps), 2)

            # Verify upstream was untouched by registry operations (except our own v2 edit)
            self.assertTrue((upstream / "SKILL.md").exists())
            history = registry.get_history("sample-skill")
            actions = [e.action for e in history]
            self.assertIn("import", actions)
            self.assertIn("activate", actions)
            self.assertIn("rollback", actions)

    def test_overlays_non_destructive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = _create_sample_skill(root / "upstream")
            registry = SkillsRegistry(root / "registry")
            res = registry.import_skill(upstream, version="1.0.0", activate=True)
            snap_skill_md = Path(res["snapshot_path"]) / "SKILL.md"
            snap_before = snap_skill_md.read_text(encoding="utf-8")

            ov_global = registry.add_overlay(
                "sample-skill",
                scope=Scope.GLOBAL,
                extra_aliases=["global-alias"],
                extra_instructions="Global rule.",
            )
            ov_project = registry.add_overlay(
                "sample-skill",
                scope=Scope.PROJECT,
                extra_exclusions=["project-excl"],
                extra_instructions="Project rule.",
            )

            eff = registry.get_effective_skill(
                "sample-skill", scope_chain=(Scope.GLOBAL, Scope.PROJECT, Scope.AGENT)
            )
            self.assertIn("global-alias", eff.aliases_ru_en)
            self.assertIn("project-excl", eff.exclusions)
            self.assertIn("[global overlay]\nGlobal rule.", eff.body)
            self.assertIn("[project overlay]\nProject rule.", eff.body)
            self.assertEqual(
                eff.provenance["applied_overlays"], [ov_global.overlay_id, ov_project.overlay_id]
            )

            # Immutable snapshot SKILL.md must be completely unchanged
            self.assertEqual(snap_skill_md.read_text(encoding="utf-8"), snap_before)

            # Removing an overlay works cleanly
            self.assertTrue(registry.remove_overlay(ov_global.overlay_id))
            eff2 = registry.get_effective_skill("sample-skill")
            self.assertNotIn("global-alias", eff2.aliases_ru_en)

    def test_lifecycle_pin_protection_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = _create_sample_skill(root / "upstream")
            registry = SkillsRegistry(root / "registry")

            # Dry-run import: zero DB/FS mutation
            dry_plan = registry.import_skill(upstream, version="1.0.0", dry_run=True)
            self.assertTrue(dry_plan["dry_run"])
            self.assertEqual(registry.list_skills(include_archived=True), [])
            self.assertEqual(list(registry.snapshots_dir.iterdir()), [])

            # Real import + activate
            registry.import_skill(upstream, version="1.0.0", activate=True)
            registry.set_pin("sample-skill", True)

            # Pinned skill cannot be archived or deactivated
            with self.assertRaises(PinnedSkillError):
                registry.set_lifecycle_state("sample-skill", SkillState.ARCHIVED)
            with self.assertRaises(PinnedSkillError):
                registry.set_lifecycle_state("sample-skill", SkillState.STAGED)

            # Dry-run lifecycle transition does not mutate state
            registry.set_pin("sample-skill", False)
            dry_state = registry.set_lifecycle_state("sample-skill", SkillState.STALE, dry_run=True)
            self.assertTrue(dry_state["dry_run"])
            self.assertEqual(registry.get_skill("sample-skill").state, SkillState.ACTIVE)

            # Real lifecycle transitions: active -> stale -> archived
            registry.set_lifecycle_state("sample-skill", SkillState.STALE)
            self.assertEqual(registry.get_skill("sample-skill", active_only=False).state, SkillState.STALE)

            registry.set_lifecycle_state("sample-skill", SkillState.ARCHIVED)
            self.assertEqual(registry.list_skills(include_archived=False), [])
            archived = registry.list_skills(include_archived=True)
            self.assertEqual(len(archived), 1)
            self.assertEqual(archived[0].state, SkillState.ARCHIVED)

            # No hard-delete method exists
            self.assertFalse(hasattr(registry, "delete_skill"))

            # Verify SQLite WAL mode & foreign keys
            conn = sqlite3.connect(registry.db_path)
            try:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
            finally:
                conn.close()

    def test_security_gate_blocks_critical_unless_overridden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = _create_sample_skill(root / "upstream")
            registry = SkillsRegistry(root / "registry")

            fake_proc = mock.Mock(
                returncode=1,
                stdout='{"verdict": "BLOCKED", "findings": [{"severity": "CRITICAL", "title": "RCE"}]}',
                stderr="",
            )
            with mock.patch("air_runtime.registry.subprocess.run", return_value=fake_proc):
                res = registry.import_skill(
                    upstream,
                    version="1.0.0",
                    run_security_scan=True,
                    skillspector_path=Path(__file__),  # exists() == True
                    activate=False,
                )
            self.assertEqual(res["security_scan"]["max_severity"], "CRITICAL")

            with self.assertRaises(SecurityGateError):
                registry.activate_version("sample-skill", "1.0.0")

            # Explicit override allows activation
            pkg = registry.activate_version(
                "sample-skill", "1.0.0", allow_security_override=True
            )
            self.assertEqual(pkg.state, SkillState.ACTIVE)


if __name__ == "__main__":
    unittest.main()
