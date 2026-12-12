"""Tests for Wave 4B: best_module_dense_score in SelectionGate and auto-enabled Arm C."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from air_runtime import (
    AIRCore,
    AIRMcpServer,
    EmbedResult,
    SearchCandidate,
    SearchResult,
    SelectionGate,
    SelectionOutcome,
    SkillState,
    TraceStage,
    normalize_vector,
)
from air_runtime.cli import main as cli_main


class _Wave4BMockEmbedClient:
    """Mock embedder where skill header has weak similarity (~0.40) and module has strong similarity (~0.89)."""

    def __init__(self, model: str = "mock-bge-m3") -> None:
        self.model = model

    @staticmethod
    def _vec_for_text(text: str) -> list[float]:
        low = text.lower()
        # Deep module & query share strong similarity on dim 0 (cosine=1.0)
        if "anti-slop calibration" in low:
            return [1.0, 0.0, 0.0]
        # Skill header/description: weak overlap with query (cosine=0.45 < 0.50)
        if "ziggurat" in low:
            return [0.45, 0.893, 0.0]
        return [0.0, 0.0, 1.0]

    def embed(self, texts: list[str]) -> EmbedResult:
        vecs = [normalize_vector(self._vec_for_text(t)) for t in texts]
        return EmbedResult(vectors=vecs, model_id=self.model, dim=3)


class TestWave4BArmCGate(unittest.TestCase):
    def test_gate_selects_weak_skill_dense_with_strong_module_dense_and_records_telemetry(
        self,
    ) -> None:
        gate = SelectionGate(abstain_threshold=0.015, min_dense_similarity=0.50)
        cand = SearchCandidate(
            skill_id="unslop-ui",
            version="1.0.0",
            name="unslop-ui",
            description="UI polish skill",
            state=SkillState.ACTIVE,
            score=0.04,
            dense_rank=3,
            dense_score=0.42,
            best_module_dense_score=0.62,
            matched_via=["dense", "module"],
        )
        sr = SearchResult(
            status="ok",
            candidates=[cand],
            error_detail=None,
            index_revision=1,
            embedding_model="mock-bge-m3",
            latency_ms=1.0,
        )
        decision = gate.select(sr)
        self.assertEqual(decision.outcome, SelectionOutcome.SELECT)
        self.assertIsNotNone(decision.primary)
        self.assertEqual(decision.primary.skill_id, "unslop-ui")

        retrieved_events = [
            e for e in decision.trace_events if e.stage == TraceStage.RETRIEVED
        ]
        self.assertEqual(len(retrieved_events), 1)
        meta = retrieved_events[0].metadata
        self.assertAlmostEqual(meta["dense_score"], 0.42, places=6)
        self.assertAlmostEqual(meta["best_module_dense_score"], 0.62, places=6)
        self.assertAlmostEqual(meta["effective_dense_score"], 0.62, places=6)

    def test_gate_abstains_when_both_skill_and_module_dense_below_threshold(self) -> None:
        gate = SelectionGate(abstain_threshold=0.015, min_dense_similarity=0.50)
        cand = SearchCandidate(
            skill_id="hard-negative-skill",
            version="1.0.0",
            name="hard-negative-skill",
            description="Unrelated skill",
            state=SkillState.ACTIVE,
            score=0.04,
            dense_rank=1,
            dense_score=0.40,
            best_module_dense_score=0.41,
            matched_via=["dense", "module"],
        )
        sr = SearchResult(
            status="ok",
            candidates=[cand],
            error_detail=None,
            index_revision=1,
            embedding_model="mock-bge-m3",
            latency_ms=1.0,
        )
        decision = gate.select(sr)
        self.assertEqual(decision.outcome, SelectionOutcome.NO_SKILL_NEEDED)
        self.assertEqual(len(decision.rejection_reasons), 1)
        rej = decision.rejection_reasons[0]
        self.assertEqual(rej["reason"], "below_dense_threshold")
        self.assertAlmostEqual(rej["dense_score"], 0.40, places=6)
        self.assertAlmostEqual(rej["best_module_dense_score"], 0.41, places=6)
        self.assertAlmostEqual(rej["effective_dense_score"], 0.41, places=6)

    def test_source_roots_embed_modules_persistence_and_auto_enable_arm_c(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws = tmp_path / "ws"
            ws.mkdir()
            src_root = tmp_path / "skills"
            sdir = src_root / "unslop-ui"
            (sdir / "references").mkdir(parents=True)
            (sdir / "SKILL.md").write_text(
                "---\n"
                "name: unslop-ui\n"
                "description: Ziggurat obsidian layout helper\n"
                "---\n\n"
                "# Overview\nZiggurat obsidian overview.\n",
                encoding="utf-8",
            )
            (sdir / "references" / "anti-slop.md").write_text(
                "# Reference Guide\n"
                "Detailed anti-slop calibration rules for craft and unslop UI audits.\n",
                encoding="utf-8",
            )
            (ws / "source_roots.json").write_text(
                json.dumps(
                    {
                        "source_dirs": [str(src_root)],
                        "embed_modules": True,
                    }
                ),
                encoding="utf-8",
            )

            core = AIRCore(workspace_dir=ws, use_embeddings=True)
            self.assertTrue(core.embed_modules)
            mock_embed = _Wave4BMockEmbedClient()
            core.embed_client = mock_embed
            core.index.embed_client = mock_embed
            core.loader.embed_client = mock_embed

            self.assertFalse(core.index.has_any_module_vectors())
            summary = core.sync_from_source_dir(trust_new=True, force=True)
            self.assertEqual(summary.new_activated, ["unslop-ui"])
            self.assertTrue(core.index.has_any_module_vectors())

            # Default search auto-enables Arm C because module_vectors exist
            sr_arm_c, dec_arm_c = core.search("run anti-slop calibration check")
            self.assertEqual(dec_arm_c.outcome, SelectionOutcome.SELECT)
            self.assertIsNotNone(dec_arm_c.primary)
            self.assertEqual(dec_arm_c.primary.skill_id, "unslop-ui")
            self.assertIn("module", sr_arm_c.candidates[0].matched_via)
            self.assertIsNotNone(sr_arm_c.candidates[0].best_module_dense_score)
            self.assertGreaterEqual(sr_arm_c.candidates[0].best_module_dense_score, 0.50)

            # Explicit enable_module_retrieval=False forces Arm A (no module retrieval)
            sr_arm_a, dec_arm_a = core.search(
                "run anti-slop calibration check",
                enable_module_retrieval=False,
            )
            if sr_arm_a.candidates:
                self.assertNotIn("module", sr_arm_a.candidates[0].matched_via)
                self.assertIsNone(sr_arm_a.candidates[0].best_module_dense_score)
            self.assertEqual(dec_arm_a.outcome, SelectionOutcome.NO_SKILL_NEEDED)

            # MCP tool auto-enables Arm C as well
            server = AIRMcpServer(core)
            mcp_res = server._tool_search_skills({"query": "run anti-slop calibration check"})
            self.assertEqual(mcp_res["verdict"], SelectionOutcome.SELECT.value)
            self.assertEqual(mcp_res["primary"]["skill_id"], "unslop-ui")

            # CLI flags --embed-modules and --no-module-retrieval / --module-retrieval
            rc_sync = cli_main(
                ["--root", str(ws), "--no-embeddings", "sync", "--embed-modules"]
            )
            self.assertEqual(rc_sync, 0)
            rc_route = cli_main(
                [
                    "--root",
                    str(ws),
                    "--no-embeddings",
                    "route",
                    "anti-slop calibration",
                    "--no-module-retrieval",
                    "--dry-run",
                ]
            )
            self.assertEqual(rc_route, 0)

    def test_gate_min_module_dense_score_selects_strong_module_match(self) -> None:
        gate = SelectionGate(
            abstain_threshold=0.015,
            min_dense_similarity=0.50,
            min_module_dense_score=0.55,
        )
        cand = SearchCandidate(
            skill_id="strong-module-skill",
            version="1.0.0",
            name="strong-module-skill",
            description="Monolithic/reference module match",
            state=SkillState.ACTIVE,
            score=0.04,
            dense_rank=4,
            dense_score=0.38,
            best_module_dense_score=0.61,
            matched_via=["dense", "module"],
        )
        sr = SearchResult(
            status="ok",
            candidates=[cand],
            error_detail=None,
            index_revision=1,
            embedding_model="mock-bge-m3",
            latency_ms=1.0,
        )
        decision = gate.select(sr)
        self.assertEqual(decision.outcome, SelectionOutcome.SELECT)
        self.assertIsNotNone(decision.primary)
        self.assertEqual(decision.primary.skill_id, "strong-module-skill")

    def test_gate_min_module_dense_score_rejects_noisy_module_match(self) -> None:
        gate = SelectionGate(
            abstain_threshold=0.015,
            min_dense_similarity=0.50,
            min_module_dense_score=0.55,
        )
        cand = SearchCandidate(
            skill_id="noisy-module-skill",
            version="1.0.0",
            name="noisy-module-skill",
            description="Noisy module chunk match",
            state=SkillState.ACTIVE,
            score=0.04,
            dense_rank=2,
            dense_score=0.35,
            best_module_dense_score=0.50,
            matched_via=["dense", "module"],
        )
        sr = SearchResult(
            status="ok",
            candidates=[cand],
            error_detail=None,
            index_revision=1,
            embedding_model="mock-bge-m3",
            latency_ms=1.0,
        )
        decision = gate.select(sr)
        self.assertEqual(decision.outcome, SelectionOutcome.NO_SKILL_NEEDED)
        self.assertEqual(len(decision.rejection_reasons), 1)
        rej = decision.rejection_reasons[0]
        self.assertEqual(rej["reason"], "below_dense_threshold")
        self.assertAlmostEqual(rej["min_module_dense_score"], 0.55, places=6)
