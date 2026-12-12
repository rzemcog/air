"""Unit and MCP integration tests for lazy mtime/hash auto-sync, sync-dir CLI, and air_sync_skills."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from air_runtime import AIRCore, AIRMcpServer, DirSyncSummary, SkillState
from air_runtime.cli import main as cli_main


def _write_skill(
    root: Path,
    skill_id: str,
    *,
    version: str = "0.1.0",
    description: str = "General utility skill.",
    body: str = "Default body instructions.",
    ref_text: str = "# Reference\n\nDefault reference content.\n",
) -> Path:
    sdir = root / skill_id
    refs = sdir / "references"
    refs.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f"---\n"
        f"name: {skill_id}\n"
        f"description: {description}\n"
        f"version: {version}\n"
        f"---\n\n"
        f"# {skill_id}\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    (refs / "guide.md").write_text(ref_text, encoding="utf-8")
    return sdir


def _bump_mtime(path: Path, delta_ns: int = 2_000_000_000) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns + delta_ns, st.st_mtime_ns + delta_ns))


class TestAutoSyncCore(unittest.TestCase):
    def test_noop_mtime_skip_and_throttle_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "source"
            ws = tmp_path / "workspace"
            _write_skill(src, "alpha-skill", version="0.1.0", body="Initial body.")

            core = AIRCore(
                workspace_dir=ws,
                use_embeddings=False,
                source_skills_dir=src,
                auto_sync_interval_sec=60.0,
            )
            self.assertEqual(core.status()["source_skills_dir"], str(src.resolve()))

            first = core.sync_from_source_dir(trust_new=True)
            self.assertIsInstance(first, DirSyncSummary)
            self.assertFalse(first.skipped_by_throttle)
            self.assertEqual(first.checked_dirs, 1)
            self.assertEqual(first.new_activated, ["alpha-skill"])

            # Rapid second call within auto_sync_interval_sec is throttled immediately
            throttled = core.sync_from_source_dir()
            self.assertTrue(throttled.skipped_by_throttle)
            self.assertEqual(throttled.checked_dirs, 0)

            # Force=True bypasses throttle, and unchanged mtime skips compute_dir_hash
            with mock.patch("air_runtime.core.compute_dir_hash") as mock_hash:
                # First test non-throttled mtime skip by setting interval=0
                core.auto_sync_interval_sec = 0.0
                noop = core.sync_from_source_dir()
                self.assertFalse(noop.skipped_by_throttle)
                self.assertEqual(noop.checked_dirs, 1)
                self.assertEqual(noop.unchanged, 1)
                mock_hash.assert_not_called()

    def test_edit_active_skill_auto_bumps_patch_reindexes_and_preserves_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "source"
            ws = tmp_path / "workspace"
            sdir = _write_skill(
                src,
                "invoice-parser",
                version="0.1.0",
                description="Parse invoice PDFs.",
                body="Original v0.1.0 instructions.",
            )

            core = AIRCore(
                workspace_dir=ws,
                use_embeddings=False,
                source_skills_dir=src,
                auto_sync_interval_sec=0.0,
            )
            s1 = core.sync_from_source_dir(trust_new=True)
            self.assertEqual(s1.new_activated, ["invoice-parser"])
            self.assertEqual(core.registry.get_skill("invoice-parser").version, "0.1.0")

            # Edit skill body and advance mtime
            _write_skill(
                src,
                "invoice-parser",
                version="0.1.0",
                description="Parse invoice PDFs.",
                body="Updated instructions with ZORBLAX_TOKEN_99.",
            )
            _bump_mtime(sdir / "SKILL.md")

            s2 = core.sync_from_source_dir()
            self.assertEqual(s2.updated_active, ["invoice-parser"])
            self.assertIsNotNone(s2.index_sync)

            active_pkg = core.registry.get_skill("invoice-parser")
            self.assertEqual(active_pkg.version, "0.1.1")
            self.assertEqual(active_pkg.state, SkillState.ACTIVE)
            self.assertIn("ZORBLAX_TOKEN_99", active_pkg.body)

            # Incremental index reflects the updated content
            res, _ = core.search("ZORBLAX_TOKEN_99", sync_if_needed=False)
            self.assertTrue(any(c.skill_id == "invoice-parser" and c.version == "0.1.1" for c in res.candidates))

            # Previous 0.1.0 snapshot remains immutable and available for rollback
            rolled = core.registry.rollback("invoice-parser")
            self.assertEqual(rolled.version, "0.1.0")
            self.assertNotIn("ZORBLAX_TOKEN_99", rolled.body)

    def test_new_skill_defaults_to_staged_unless_trust_new(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "source"
            ws = tmp_path / "workspace"
            _write_skill(src, "untrusted-skill", version="0.1.0", body="Staged by default.")

            core = AIRCore(
                workspace_dir=ws,
                use_embeddings=False,
                source_skills_dir=src,
                auto_sync_interval_sec=0.0,
            )
            s1 = core.sync_from_source_dir(trust_new=False)
            self.assertEqual(s1.new_staged, ["untrusted-skill"])
            self.assertEqual(s1.new_activated, [])
            self.assertIsNone(s1.index_sync)
            self.assertEqual(core.registry.get_skill("untrusted-skill", active_only=False).state, SkillState.STAGED)

            _write_skill(src, "trusted-skill", version="0.1.0", body="Activated immediately.")
            s2 = core.sync_from_source_dir(trust_new=True)
            self.assertEqual(s2.new_activated, ["trusted-skill"])
            self.assertIsNotNone(s2.index_sync)
            self.assertEqual(core.registry.get_skill("trusted-skill").state, SkillState.ACTIVE)

    def test_archived_and_stale_skills_not_reactivated_on_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "source"
            ws = tmp_path / "workspace"
            arch_dir = _write_skill(src, "archived-skill", version="0.1.0", body="v1")
            stale_dir = _write_skill(src, "stale-skill", version="0.1.0", body="v1")

            core = AIRCore(
                workspace_dir=ws,
                use_embeddings=False,
                source_skills_dir=src,
                auto_sync_interval_sec=0.0,
            )
            core.sync_from_source_dir(trust_new=True)
            core.registry.set_lifecycle_state("archived-skill", SkillState.ARCHIVED)
            core.registry.set_lifecycle_state("stale-skill", SkillState.STALE)

            _write_skill(src, "archived-skill", version="0.1.0", body="v2 edited")
            _write_skill(src, "stale-skill", version="0.1.0", body="v2 edited")
            _bump_mtime(arch_dir / "SKILL.md")
            _bump_mtime(stale_dir / "SKILL.md")

            summary = core.sync_from_source_dir()
            self.assertEqual(summary.updated_active, [])
            self.assertEqual(summary.new_activated, [])
            self.assertEqual(core.registry.get_skill("archived-skill", active_only=False).state, SkillState.ARCHIVED)
            self.assertEqual(core.registry.get_skill("stale-skill", active_only=False).state, SkillState.STALE)


class TestAutoSyncMcpAndCli(unittest.TestCase):
    def test_mcp_tools_list_search_lazy_sync_and_air_sync_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "source"
            ws = tmp_path / "workspace"
            sdir = _write_skill(
                src,
                "chart-maker",
                version="1.0.0",
                description="Generate SVG charts.",
                body="Initial chart instructions.",
            )

            core = AIRCore(
                workspace_dir=ws,
                use_embeddings=False,
                source_skills_dir=src,
                auto_sync_interval_sec=0.0,
            )
            core.sync_from_source_dir(trust_new=True)

            server = AIRMcpServer(core)
            list_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert list_resp is not None
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            self.assertIn("air_sync_skills", tool_names)

            # Edit active skill on disk; next air_search_skills should auto-sync and find new content
            _write_skill(
                src,
                "chart-maker",
                version="1.0.0",
                description="Generate SVG charts.",
                body="Updated chart instructions with QUARTZ_XY_777.",
            )
            _bump_mtime(sdir / "SKILL.md")

            search_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "air_search_skills",
                        "arguments": {"query": "QUARTZ_XY_777"},
                    },
                }
            )
            assert search_resp is not None
            self.assertFalse(search_resp["result"]["isError"])
            search_payload = json.loads(search_resp["result"]["content"][0]["text"])
            self.assertIn("auto_sync", search_payload)
            self.assertEqual(search_payload["auto_sync"]["updated_active"], ["chart-maker"])
            self.assertTrue(
                any(
                    c["skill_id"] == "chart-maker" and c["version"] == "1.0.1"
                    for c in search_payload["candidates"]
                )
            )

            # Add a brand new skill and activate it via air_sync_skills(trust_new=True)
            _write_skill(src, "brand-new-skill", version="0.1.0", body="Brand new capability.")
            sync_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "air_sync_skills",
                        "arguments": {"trust_new": True},
                    },
                }
            )
            assert sync_resp is not None
            self.assertFalse(sync_resp["result"]["isError"])
            sync_payload = json.loads(sync_resp["result"]["content"][0]["text"])
            self.assertEqual(sync_payload["new_activated"], ["brand-new-skill"])
            self.assertEqual(core.registry.get_skill("brand-new-skill").state, SkillState.ACTIVE)

    def test_cli_sync_dir_and_global_source_dir_option(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "source"
            ws = tmp_path / "workspace"
            _write_skill(src, "cli-skill", version="0.1.0", body="CLI sync test.")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--root",
                        str(ws),
                        "--source-dir",
                        str(src),
                        "--no-embeddings",
                        "--json",
                        "sync-dir",
                        "--trust-new",
                    ]
                )
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["new_activated"], ["cli-skill"])


if __name__ == "__main__":
    unittest.main()
