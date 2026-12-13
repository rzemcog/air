"""Tests for Wave 10: Compaction Death-Spiral Prevention (deduplication & monolithic slicing)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from air_runtime.core import AIRCore
from air_runtime.loader import SelectiveLoader
from air_runtime.mcp_server import AIRMcpServer


def _write_skill(
    root: Path,
    skill_id: str,
    body: str,
    description: str = "Test skill description",
) -> Path:
    sdir = root / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f"---\nname: {skill_id}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return sdir


def _build_monolithic_body() -> str:
    preamble = (
        "Always follow core safety and verification invariants before executing any workflow.\n"
        "Preserve all authoritative state and never fabricate test results."
    )
    topics = [
        ("Database Migration", "schema alembic postgres rollback transactional ddl lock"),
        ("OAuth Security", "pkce token refresh jwt signature scope validation"),
        ("GraphQL Caching", "dataloader persisted queries cdn cache invalidation"),
        ("Kubernetes Autoscaling", "hpa pod cpu memory metrics replica scaling"),
        ("Observability Tracing", "opentelemetry spans traceparent latency histogram"),
        ("Release Rollback", "canary deployment blue green healthcheck revert"),
    ]
    sections = [preamble]
    for title, keywords in topics:
        filler = f"Detailed guidance for {title} ({keywords}). " * 45
        sections.append(f"## {title}\n\n{filler}")
    return "\n\n".join(sections)


class TestWave10AntiloopLoading(unittest.TestCase):
    def test_mcp_air_load_skill_session_deduplication_and_force_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_dir = tmp_path / "src"
            _write_skill(
                src_dir,
                "alpha-skill",
                "Core preamble.\n\n## Workflow\n\nFollow steps.\n\n## Verification\n\nCheck outputs.",
            )
            core = AIRCore(
                tmp_path / "air",
                use_embeddings=False,
                source_skills_dir=src_dir,
                auto_sync_interval_sec=0.0,
            )
            core.sync_from_source_dir(trust_new=True, force=True)
            mcp = AIRMcpServer(core)

            def _call_load(arguments: dict[str, object]) -> dict[str, object]:
                resp = mcp.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "air_load_skill", "arguments": arguments},
                    }
                )
                assert resp is not None
                self.assertFalse(resp["result"].get("isError", False), resp)
                return json.loads(resp["result"]["content"][0]["text"])

            # 1st call: full load
            first = _call_load({"skill_id": "alpha-skill", "session_id": "thread-antiloop-1"})
            self.assertFalse(first.get("already_loaded", False))
            self.assertGreater(first["total_loaded_chars"], 0)
            self.assertIn("Core preamble.", first["skills"][0]["body"])

            # 2nd call in same session without force_reload or query: deduplicated
            second = _call_load({"skill_id": "alpha-skill", "session_id": "thread-antiloop-1"})
            self.assertTrue(second["already_loaded"])
            self.assertEqual(second["skill_id"], "alpha-skill")
            self.assertEqual(second["body"], "")
            self.assertEqual(second["total_loaded_chars"], 0)
            self.assertIn("Workflow", second["section_headings"])
            self.assertIn("no reload needed", second["message"])
            self.assertNotIn("force_reload=true", second["message"])

            # 3rd call with force_reload=True: reloads body
            forced = _call_load(
                {
                    "skill_id": "alpha-skill",
                    "session_id": "thread-antiloop-1",
                    "force_reload": True,
                }
            )
            self.assertFalse(forced.get("already_loaded", False))
            self.assertGreater(forced["total_loaded_chars"], 0)
            self.assertIn("Core preamble.", forced["skills"][0]["body"])

            # 4th call with specific query: proceeds with selective loading
            queried = _call_load(
                {
                    "skill_id": "alpha-skill",
                    "session_id": "thread-antiloop-1",
                    "query": "Verification",
                }
            )
            self.assertFalse(queried.get("already_loaded", False))
            self.assertGreater(queried["total_loaded_chars"], 0)

    def test_monolithic_skill_section_slicing_empty_query_targeted_query_and_full_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_dir = tmp_path / "src"
            mono_body = _build_monolithic_body()
            self.assertGreater(len(mono_body), 12000)
            _write_skill(src_dir, "mono-skill", mono_body)

            core = AIRCore(
                tmp_path / "air",
                use_embeddings=False,
                source_skills_dir=src_dir,
                auto_sync_interval_sec=0.0,
            )
            core.sync_from_source_dir(trust_new=True, force=True)
            loader = SelectiveLoader(core.registry)

            # Empty query: Preamble + initial sections within 6000 chars + TOC
            empty_res = loader.load(["mono-skill"], query="")
            loaded_empty = empty_res.skills[0]
            self.assertLess(len(loaded_empty.body), 8000)
            self.assertGreater(loaded_empty.saved_chars, 0)
            self.assertGreater(loaded_empty.full_skill_chars, 12000)
            self.assertEqual(empty_res.total_full_chars, loaded_empty.full_skill_chars)
            self.assertIn("Always follow core safety", loaded_empty.body)
            self.assertIn("## Available Sections", loaded_empty.body)
            self.assertIn("Release Rollback", loaded_empty.body)

            # Targeted query: Preamble + matching section + omitted TOC
            query_res = loader.load(["mono-skill"], query="Kubernetes Autoscaling hpa replica")
            loaded_query = query_res.skills[0]
            self.assertIn("Always follow core safety", loaded_query.body)
            self.assertIn("## Kubernetes Autoscaling", loaded_query.body)
            self.assertIn("hpa pod cpu memory metrics replica scaling", loaded_query.body)
            self.assertIn("## Available Sections (omitted", loaded_query.body)
            self.assertGreater(loaded_query.saved_chars, 0)
            self.assertLess(len(loaded_query.body), loaded_query.full_skill_chars)

            # full_body=True: returns complete un-sliced body
            full_res = loader.load(["mono-skill"], query="", full_body=True)
            loaded_full = full_res.skills[0]
            self.assertGreater(len(loaded_full.body), 12000)
            self.assertEqual(loaded_full.saved_chars, 0)
            self.assertEqual(loaded_full.loaded_chars, loaded_full.full_skill_chars)

    def test_mcp_air_load_skill_schema_requires_session_id_and_exposes_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            core = AIRCore(Path(tmp) / "air", use_embeddings=False)
            mcp = AIRMcpServer(core)
            tools_resp = mcp.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            )
            assert tools_resp is not None
            load_schema = next(
                t for t in tools_resp["result"]["tools"] if t["name"] == "air_load_skill"
            )
            input_schema = load_schema["inputSchema"]
            self.assertEqual(sorted(input_schema["required"]), ["session_id", "skill_id"])

            props = input_schema["properties"]
            self.assertIn("force_reload", props)
            self.assertEqual(props["force_reload"]["type"], "boolean")
            self.assertFalse(props["force_reload"]["default"])

            self.assertIn("full_body", props)
            self.assertEqual(props["full_body"]["type"], "boolean")
            self.assertFalse(props["full_body"]["default"])

            self.assertIn("non-default", props["session_id"]["description"])


class TestWave11PolicyStatusFingerprints(unittest.TestCase):
    def test_mcp_session_status_tracks_shared_policy_fingerprints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "ENTRYPOINT.md").write_text("# Entrypoint\nRule 1\n", encoding="utf-8")
            shared_dir = tmp_path / "shared"
            shared_dir.mkdir(parents=True, exist_ok=True)
            policy_file = shared_dir / "agent-policy.md"
            policy_file.write_text("# Agent Policy\nOriginal\n", encoding="utf-8")

            core = AIRCore(tmp_path / "air", use_embeddings=False)
            mcp = AIRMcpServer(core)

            def _call_status(session_id: str | None = None) -> dict[str, object]:
                args = {"session_id": session_id} if session_id is not None else {}
                resp = mcp.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "air_session_status", "arguments": args},
                    }
                )
                assert resp is not None
                self.assertFalse(resp["result"].get("isError", False), resp)
                return json.loads(resp["result"]["content"][0]["text"])

            # 1st call: records fingerprints
            s1 = _call_status("s-pol-1")
            ps1 = s1["policy_status"]
            self.assertEqual(ps1["dir"], str(shared_dir.resolve()))
            self.assertTrue(ps1["first_seen"])
            self.assertEqual(ps1["changed"], [])
            self.assertEqual(ps1["removed"], [])
            self.assertEqual(ps1["tracked_count"], 2)
            self.assertEqual(ps1["unchanged_count"], 2)

            # 2nd call with unchanged files
            s2 = _call_status("s-pol-1")
            ps2 = s2["policy_status"]
            self.assertFalse(ps2["first_seen"])
            self.assertEqual(ps2["changed"], [])
            self.assertEqual(ps2["removed"], [])
            self.assertEqual(ps2["unchanged_count"], 2)

            # Edit shared/agent-policy.md
            policy_file.write_text("# Agent Policy\nUpdated content\n", encoding="utf-8")
            s3 = _call_status("s-pol-1")
            ps3 = s3["policy_status"]
            self.assertFalse(ps3["first_seen"])
            self.assertEqual(ps3["changed"], ["shared/agent-policy.md"])
            self.assertEqual(ps3["removed"], [])
            self.assertEqual(ps3["unchanged_count"], 1)

            # Subsequent call with no further edits
            s4 = _call_status("s-pol-1")
            ps4 = s4["policy_status"]
            self.assertFalse(ps4["first_seen"])
            self.assertEqual(ps4["changed"], [])
            self.assertEqual(ps4["removed"], [])
            self.assertEqual(ps4["unchanged_count"], 2)

            # Remove shared/agent-policy.md
            policy_file.unlink()
            s5 = _call_status("s-pol-1")
            ps5 = s5["policy_status"]
            self.assertFalse(ps5["first_seen"])
            self.assertEqual(ps5["changed"], [])
            self.assertEqual(ps5["removed"], ["shared/agent-policy.md"])
            self.assertEqual(ps5["tracked_count"], 1)
            self.assertEqual(ps5["unchanged_count"], 1)

    def test_session_status_default_session_read_only_and_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            core_no_dir = AIRCore(tmp_path / "air_missing", use_embeddings=False)
            missing_status = core_no_dir.check_shared_policies("s-pol-missing")
            self.assertEqual(
                missing_status,
                {
                    "dir": None,
                    "tracked_count": 0,
                    "first_seen": False,
                    "changed": [],
                    "removed": [],
                    "unchanged_count": 0,
                },
            )

            shared_dir = tmp_path / "shared"
            shared_dir.mkdir(parents=True, exist_ok=True)
            (shared_dir / "rules.md").write_text("# Rules\n", encoding="utf-8")
            core = AIRCore(tmp_path / "air", use_embeddings=False, shared_policies_dir=shared_dir)
            ro_status = core.check_shared_policies("default")
            self.assertFalse(ro_status["tracking_active"])
            self.assertTrue(ro_status["first_seen"])
            self.assertEqual(ro_status["tracked_count"], 1)
            self.assertFalse(core.session_store._session_path("default").exists())


if __name__ == "__main__":
    unittest.main()
