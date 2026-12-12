"""Tests for AIRCore, SessionStateStore, TraceLogger, unified CLI, and stdio MCP server."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from air_runtime import (
    AIRCore,
    AIRMcpServer,
    SelectionOutcome,
    SessionStateStore,
    TraceStage,
)
from air_runtime.cli import main as cli_main


def _create_sample_skill(
    root: Path,
    skill_id: str = "pdf-extractor",
    version: str = "1.0.0",
    secret_body_marker: str = "PRIVATE_SKILL_BODY_SECRET_TOKEN_98765",
    secret_ref_marker: str = "PRIVATE_REF_MODULE_SECRET_43210",
) -> Path:
    sdir = root / skill_id
    refs = sdir / "references"
    refs.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f"---\n"
        f"name: {skill_id}\n"
        f"description: Extract tables and text from PDF invoices accurately.\n"
        f"version: {version}\n"
        f"triggers:\n"
        f"  - extract pdf\n"
        f"  - parse invoice pdf\n"
        f"---\n\n"
        f"# {skill_id}\n\n"
        f"Use this skill to parse PDF documents.\n"
        f"Secret marker: {secret_body_marker}\n",
        encoding="utf-8",
    )
    (refs / "tables.md").write_text(
        f"# Table Extraction\n\nExtract invoice line items and totals.\n{secret_ref_marker}\n",
        encoding="utf-8",
    )
    (refs / "ocr.md").write_text(
        "# OCR Fallback\n\nUse optical character recognition for scanned pages.\n",
        encoding="utf-8",
    )
    return sdir


class TestSessionStateAndTrace(unittest.TestCase):
    def test_atomic_writes_generation_monotonicity_and_no_native_body_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStateStore(Path(tmp) / "sessions")
            s0 = store.load("sess-1")
            self.assertEqual(s0.generation, 0)
            self.assertEqual(s0.compaction_count, 0)

            s1 = store.set_directives("sess-1", [{"id": "d1", "rule": "prefer concise"}])
            self.assertEqual(s1.generation, 1)

            s2 = store.record_loaded_skills(
                "sess-1",
                loaded_skills=[
                    {
                        "skill_id": "pdf-extractor",
                        "version": "1.0.0",
                        "content_hash": "abc123",
                        "loaded_modules": ["references/tables.md#Table Extraction"],
                    }
                ],
                native_sources_seen=[
                    {
                        "source_id": "AGENTS.md",
                        "sha256": "deadbeef" * 8,
                        "body": "DO_NOT_STORE_NATIVE_BODY_TEXT",
                    }
                ],
            )
            self.assertEqual(s2.generation, 2)
            # Ensure no temp files left behind
            leftover_tmp = list((Path(tmp) / "sessions").glob("*.tmp"))
            self.assertEqual(leftover_tmp, [])

            raw_json = store._session_path("sess-1").read_text(encoding="utf-8")
            self.assertNotIn("DO_NOT_STORE_NATIVE_BODY_TEXT", raw_json)

            plan = store.record_compaction_and_recover("sess-1")
            self.assertEqual(plan.generation, 3)
            self.assertEqual(plan.compaction_count, 1)
            self.assertEqual(len(plan.skills_to_reexpose), 1)
            self.assertEqual(plan.skills_to_reexpose[0]["skill_id"], "pdf-extractor")
            self.assertEqual(plan.skills_to_reexpose[0]["version"], "1.0.0")
            self.assertEqual(plan.directives, [{"id": "d1", "rule": "prefer concise"}])
            self.assertEqual(plan.native_sources_seen[0]["source_id"], "AGENTS.md")


class TestAIRCoreEndToEnd(unittest.TestCase):
    def test_route_load_apply_and_privacy_safe_trace_plus_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skill_dir = _create_sample_skill(tmp_path / "src_skills")
            core = AIRCore(workspace_dir=tmp_path / "workspace", use_embeddings=False)
            core.registry.import_skill(skill_dir, activate=True)

            turn = core.route_and_load(
                query="extract pdf invoice tables",
                session_id="e2e-sess",
                max_ref_modules=1,
            )
            self.assertEqual(turn.outcome, SelectionOutcome.SELECT)
            self.assertTrue(turn.degraded_mode)  # FTS5-only mode
            self.assertEqual(len(turn.loaded_skills), 1)
            self.assertEqual(turn.loaded_skills[0].skill_id, "pdf-extractor")
            self.assertEqual(len(turn.loaded_skills[0].loaded_modules), 1)
            self.assertGreater(turn.char_savings["saved_chars"], 0)
            self.assertGreaterEqual(len(turn.trace_ids), 4)  # retrieved, selected, exposed, loaded

            # Mark applied (compliance_evidence separate from delivery_evidence)
            applied_ev = core.mark_applied(
                session_id="e2e-sess",
                skill_id="pdf-extractor",
                outcome_passed=True,
                note="PRIVATE_COMPLIANCE_NOTE_SECRET_555",
            )
            self.assertEqual(applied_ev["stage"], TraceStage.APPLIED.value)
            self.assertEqual(applied_ev["evidence_type"], "compliance_evidence")
            self.assertIsNone(applied_ev["delivery_evidence"])
            self.assertTrue(applied_ev["compliance_evidence"]["outcome_passed"])

            # Verify trace.jsonl has all 5 stages and ZERO private body/note text
            trace_text = (tmp_path / "workspace" / "trace.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE_SKILL_BODY_SECRET_TOKEN_98765", trace_text)
            self.assertNotIn("PRIVATE_REF_MODULE_SECRET_43210", trace_text)
            self.assertNotIn("PRIVATE_COMPLIANCE_NOTE_SECRET_555", trace_text)

            events = core.trace_logger.read_events(session_id="e2e-sess")
            stages = [e["stage"] for e in events]
            self.assertIn("retrieved", stages)
            self.assertIn("selected", stages)
            self.assertIn("exposed", stages)
            self.assertIn("loaded", stages)
            self.assertIn("applied", stages)

            # Recovery verifies pinned version exists in registry
            plan = core.recover_session("e2e-sess")
            self.assertEqual(plan.compaction_count, 1)
            self.assertEqual(len(plan.verified_skills), 1)
            self.assertEqual(plan.missing_skills, [])
            self.assertEqual(plan.verified_skills[0]["version"], "1.0.0")

            # Status reports registry counts and index revision
            st = core.status()
            self.assertEqual(st["registry"]["active"], 1)
            self.assertGreaterEqual(st["index"]["index_revision"], 1)
            self.assertFalse(st["embeddings"]["enabled"])


class TestUnifiedCLI(unittest.TestCase):
    def test_cli_subcommands_in_process_and_module_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skill_dir = _create_sample_skill(tmp_path / "src_skills")
            ws = str(tmp_path / "ws")

            def run_cli(*args: str) -> object:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["--root", ws, "--no-embeddings", "--json", *args])
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

            imp = run_cli("import", str(skill_dir), "--activate")
            self.assertEqual(imp["skill_id"], "pdf-extractor")

            ls = run_cli("list")
            self.assertEqual(len(ls), 1)

            sync_out = run_cli("sync")
            self.assertEqual(sync_out["indexed"], 1)

            route_out = run_cli("route", "extract pdf invoice tables", "--session-id", "cli-s1")
            self.assertEqual(route_out["outcome"], "SELECT")
            self.assertEqual(len(route_out["loaded_skills"]), 1)

            rec_out = run_cli("recover", "--session-id", "cli-s1")
            self.assertEqual(rec_out["compaction_count"], 1)
            self.assertEqual(len(rec_out["verified_skills"]), 1)

            trace_out = run_cli("trace", "--session-id", "cli-s1")
            self.assertGreaterEqual(len(trace_out), 4)

            # Subprocess check for `python -m air_runtime`
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            proc = subprocess.run(
                [sys.executable, "-m", "air_runtime", "--root", ws, "--no-embeddings", "status", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            status_data = json.loads(proc.stdout)
            self.assertEqual(status_data["registry"]["active"], 1)


class TestAIRMcpServer(unittest.TestCase):
    def _setup_core(self, tmp_path: Path) -> AIRCore:
        skill_dir = _create_sample_skill(tmp_path / "src_skills")
        core = AIRCore(workspace_dir=tmp_path / "ws", use_embeddings=False)
        core.registry.import_skill(skill_dir, activate=True)
        core.sync(use_embeddings=False)
        return core

    def test_mcp_newline_delimited_json_rpc_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            core = self._setup_core(Path(tmp))
            server = AIRMcpServer(core)

            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "air_search_skills",
                        "arguments": {"query": "extract pdf invoice tables", "top_k": 3},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "air_load_skill",
                        "arguments": {
                            "skill_id": "pdf-extractor",
                            "query": "tables",
                            "session_id": "mcp-s1",
                            "max_ref_modules": 1,
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "air_session_status",
                        "arguments": {"session_id": "mcp-s1"},
                    },
                },
            ]
            raw_in = io.BytesIO(
                "".join(json.dumps(r) + "\n" for r in requests).encode("utf-8")
            )
            raw_out = io.BytesIO()
            rc = server.serve_stdio(stdin=raw_in, stdout=raw_out)
            self.assertEqual(rc, 0)

            lines = [
                json.loads(line)
                for line in raw_out.getvalue().decode("utf-8").splitlines()
                if line.strip()
            ]
            # notifications/initialized emits no response -> 5 responses
            self.assertEqual(len(lines), 5)
            self.assertEqual(lines[0]["id"], 1)
            self.assertIn("tools", lines[0]["result"]["capabilities"])

            tools = [t["name"] for t in lines[1]["result"]["tools"]]
            self.assertEqual(
                tools,
                [
                    "air_search_skills",
                    "air_load_skill",
                    "air_session_status",
                    "air_sync_skills",
                    "air_evaluate_policy",
                ],
            )

            search_payload = json.loads(lines[2]["result"]["content"][0]["text"])
            self.assertEqual(search_payload["verdict"], "SELECT")
            self.assertEqual(search_payload["primary"]["skill_id"], "pdf-extractor")
            # Compact cards: no full body dumped in search response
            self.assertNotIn("body", search_payload["candidates"][0])

            load_payload = json.loads(lines[3]["result"]["content"][0]["text"])
            self.assertEqual(load_payload["skills"][0]["skill_id"], "pdf-extractor")
            self.assertEqual(len(load_payload["skills"][0]["loaded_modules"]), 1)

            status_payload = json.loads(lines[4]["result"]["content"][0]["text"])
            self.assertEqual(status_payload["session"]["session_id"], "mcp-s1")
            self.assertEqual(len(status_payload["session"]["loaded_skills"]), 1)

    def test_mcp_content_length_framing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            core = self._setup_core(Path(tmp))
            server = AIRMcpServer(core)

            msg = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}}).encode("utf-8")
            framed_in = io.BytesIO(
                f"Content-Length: {len(msg)}\r\n\r\n".encode("ascii") + msg
            )
            framed_out = io.BytesIO()
            rc = server.serve_stdio(stdin=framed_in, stdout=framed_out)
            self.assertEqual(rc, 0)

            out_bytes = framed_out.getvalue()
            self.assertTrue(out_bytes.startswith(b"Content-Length: "))
            header_part, body_part = out_bytes.split(b"\r\n\r\n", 1)
            declared_len = int(header_part.split(b":", 1)[1].strip())
            self.assertEqual(len(body_part), declared_len)
            parsed = json.loads(body_part.decode("utf-8"))
            self.assertEqual(parsed["id"], 10)
            self.assertEqual(len(parsed["result"]["tools"]), 5)


if __name__ == "__main__":
    unittest.main()
