"""Comprehensive tests for Milestone 3: Embeddings, Hybrid Indexer, Selection Gate, and Selective Loader."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Sequence

from air_runtime import (
    AgentProfile,
    EmbedResult,
    EmbeddingUnavailableError,
    OllamaEmbedClient,
    PolicyModality,
    PolicyRule,
    PolicySourceType,
    Scope,
    SelectionGate,
    SelectionOutcome,
    SelectiveLoader,
    SkillIndex,
    SkillState,
    SkillsRegistry,
    TraceStage,
    cosine_similarity,
    normalize_vector,
    pack_vector,
    unpack_vector,
)


def _create_skill_dir(
    base: Path,
    name: str,
    description: str,
    body: str,
    *,
    version: str = "1.0.0",
    aliases_ru_en: Sequence[str] = (),
    domain_tags: Sequence[str] = (),
    dependencies: Sequence[str] = (),
    conflicts_with: Sequence[str] = (),
    duplicate_of: str = "",
    references: dict[str, str] | None = None,
) -> Path:
    sdir = base / name
    sdir.mkdir(parents=True, exist_ok=True)
    fm_lines = [
        "---",
        f"name: {name}",
        f"description: {description}",
        f"version: {version}",
    ]
    if aliases_ru_en:
        fm_lines.append("aliases_ru_en:")
        for a in aliases_ru_en:
            fm_lines.append(f"  - {a}")
    if domain_tags:
        fm_lines.append("domain_tags:")
        for t in domain_tags:
            fm_lines.append(f"  - {t}")
    if dependencies:
        fm_lines.append("dependencies:")
        for d in dependencies:
            fm_lines.append(f"  - {d}")
    if conflicts_with:
        fm_lines.append("conflicts_with:")
        for c in conflicts_with:
            fm_lines.append(f"  - {c}")
    if duplicate_of:
        fm_lines.append(f"duplicate_of: {duplicate_of}")
    fm_lines.append("---")

    (sdir / "SKILL.md").write_text("\n".join(fm_lines) + "\n\n" + body + "\n", encoding="utf-8")

    if references:
        ref_dir = sdir / "references"
        ref_dir.mkdir(parents=True, exist_ok=True)
        for rel_name, content in references.items():
            target = ref_dir / rel_name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    return sdir


class MockEmbedClient(OllamaEmbedClient):
    """Deterministic keyword-based mock embedder for offline unit tests."""

    def __init__(self, model: str = "mock-embed-v1") -> None:
        super().__init__(base_url="http://127.0.0.1:0", model=model, timeout_sec=1.0)
        self.calls: list[list[str]] = []

    def health_check(self) -> bool:
        return True

    def embed(self, texts: str | Sequence[str]) -> EmbedResult:
        inputs = [texts] if isinstance(texts, str) else list(texts)
        self.calls.append(inputs)
        vectors: list[list[float]] = []
        for text in inputs:
            low = text.lower()
            # 7-dim semantic space: [sql/db, docker/k8s, git, security, ui/css, ddl/fast, fallback]
            v = [
                1.0 if any(k in low for k in ("sql", "postgres", "migration", "миграц", "база")) else 0.0,
                1.0 if any(k in low for k in ("docker", "container", "compose", "контейнер")) else 0.0,
                1.0 if any(k in low for k in ("git", "rebase", "branch", "ветк")) else 0.0,
                1.0 if any(k in low for k in ("security", "audit", "cve", "безопасн")) else 0.0,
                1.0 if any(k in low for k in ("css", "layout", "grid", "верстк")) else 0.0,
                1.0 if any(k in low for k in ("ddl", "alter")) else 0.0,
                0.05,
            ]
            if sum(v[:-1]) == 0.0:
                # Out-of-domain query gets orthogonal noise dimension
                v = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0]
            vectors.append(normalize_vector(v))
        return EmbedResult(vectors=vectors, model_id=self.model, dim=7)


class FailingEmbedClient(OllamaEmbedClient):
    """Mock embedder that always raises EmbeddingUnavailableError."""

    def __init__(self, model: str = "bge-m3:latest") -> None:
        super().__init__(base_url="http://127.0.0.1:1", model=model, timeout_sec=0.2)

    def health_check(self) -> bool:
        return False

    def embed(self, texts: str | Sequence[str]) -> EmbedResult:
        raise EmbeddingUnavailableError("Simulated Ollama connection refused")


class TestEmbeddingsAndVectors(unittest.TestCase):
    def test_pack_unpack_and_cosine(self) -> None:
        v1 = normalize_vector([3.0, 4.0, 0.0])
        v2 = normalize_vector([3.0, 4.0, 0.0])
        v3 = normalize_vector([0.0, 0.0, 5.0])
        blob = pack_vector(v1)
        unpacked = unpack_vector(blob)
        self.assertAlmostEqual(cosine_similarity(v1, unpacked), 1.0, places=5)
        self.assertAlmostEqual(cosine_similarity(v1, v2), 1.0, places=5)
        self.assertAlmostEqual(cosine_similarity(v1, v3), 0.0, places=5)

    def test_zero_norm_rejected_never_fabricated(self) -> None:
        with self.assertRaises(EmbeddingUnavailableError):
            normalize_vector([0.0, 0.0, 0.0])


class TestIndexerAndFailVisible(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="air_m3_idx_"))
        self.skills_src = self.tmp / "src_skills"
        self.reg = SkillsRegistry(self.tmp / "registry")
        self.db_path = self.tmp / "index.sqlite"

        s1 = _create_skill_dir(
            self.skills_src,
            "postgres-migrations",
            "Safe zero-downtime PostgreSQL schema migrations",
            "## Procedure\nAlways run expand-and-contract migrations with lock_timeout.\n"
            "Use pg_repack for large table rewrites.",
            aliases_ru_en=["миграции postgres", "database schema migration"],
            domain_tags=["database", "backend"],
            references={
                "lock-timeout.md": "# Lock Timeout\nSet lock_timeout = '2s' before ALTER TABLE.\n",
            },
        )
        s2 = _create_skill_dir(
            self.skills_src,
            "docker-compose-ops",
            "Manage multi-container Docker Compose stacks",
            "## Healthchecks\nAlways define healthcheck probes and restart policies.",
            aliases_ru_en=["докер компоуз", "container orchestration"],
            domain_tags=["devops", "containers"],
        )
        s3 = _create_skill_dir(
            self.skills_src,
            "legacy-svn-helper",
            "Legacy Subversion helper",
            "## SVN\nRun svn update and svn commit.",
            domain_tags=["vcs"],
        )
        self.reg.import_skill(s1, activate=True)
        self.reg.import_skill(s2, activate=True)
        self.reg.import_skill(s3, activate=True)
        self.reg.set_lifecycle_state("legacy-svn-helper", SkillState.STALE, reason="dormant")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_incremental_sync_and_model_change_reembed(self) -> None:
        mock_v1 = MockEmbedClient(model="mock-embed-v1")
        idx = SkillIndex(self.db_path, embed_client=mock_v1)

        rep1 = idx.sync_from_registry(self.reg, use_embeddings=True)
        self.assertEqual(rep1.indexed, 3)
        self.assertEqual(rep1.reembedded, 3)
        self.assertEqual(rep1.embedding_status, "ok")
        self.assertEqual(rep1.embedding_model, "mock-embed-v1")

        # Second sync with no changes -> 0 indexed, 0 updated, 0 reembedded
        rep2 = idx.sync_from_registry(self.reg, use_embeddings=True)
        self.assertEqual((rep2.indexed, rep2.updated, rep2.reembedded), (0, 0, 0))

        # Switch embedding_model -> automatic re-embed of all active skills!
        mock_v2 = MockEmbedClient(model="mock-embed-v2")
        idx.embed_client = mock_v2
        rep3 = idx.sync_from_registry(self.reg, use_embeddings=True)
        self.assertEqual(rep3.reembedded, 3)
        self.assertEqual(rep3.embedding_model, "mock-embed-v2")
        self.assertEqual(rep3.embedding_status, "ok")

    def test_full_body_and_ref_headings_fts_and_stale_explicit_boost(self) -> None:
        idx = SkillIndex(self.db_path, embed_client=MockEmbedClient())
        idx.sync_from_registry(self.reg, use_embeddings=True)

        # Matches body keyword ("pg_repack") + punctuation safely
        res = idx.search("How to use pg_repack?! (zero-downtime)", use_embeddings=True)
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.candidates[0].skill_id, "postgres-migrations")

        # Stale skill is hidden from general search...
        res_general = idx.search("Subversion svn commit", use_embeddings=False)
        self.assertNotIn("legacy-svn-helper", [c.skill_id for c in res_general.candidates])

        # ...but found when explicitly named via $skill!
        res_explicit = idx.search("Run $legacy-svn-helper for this repo", use_embeddings=False)
        self.assertEqual(res_explicit.candidates[0].skill_id, "legacy-svn-helper")
        self.assertTrue(res_explicit.candidates[0].exact_match)

    def test_archived_and_overlay_disabled_removed_from_index(self) -> None:
        idx = SkillIndex(self.db_path, embed_client=MockEmbedClient())
        idx.sync_from_registry(self.reg, use_embeddings=True)

        self.reg.set_lifecycle_state("docker-compose-ops", SkillState.ARCHIVED, reason="retired")
        self.reg.add_overlay("postgres-migrations", scope=Scope.PROJECT, disabled=True)

        rep = idx.sync_from_registry(self.reg, use_embeddings=True)
        self.assertEqual(rep.removed, 2)

        res = idx.search("postgres docker", use_embeddings=False)
        self.assertEqual(res.candidates, [])

    def test_fail_visible_search_error_vs_controlled_degraded(self) -> None:
        idx_ok = SkillIndex(self.db_path, embed_client=MockEmbedClient())
        idx_ok.sync_from_registry(self.reg, use_embeddings=True)

        # Swap in failing Ollama client
        idx_ok.embed_client = FailingEmbedClient()

        # allow_fts_fallback=False -> SEARCH_ERROR (never NO_SKILL_NEEDED!)
        err_res = idx_ok.search("postgres migration", use_embeddings=True, allow_fts_fallback=False)
        self.assertEqual(err_res.status, "error")
        self.assertIsNotNone(err_res.error_detail)
        decision_err = SelectionGate().select(err_res)
        self.assertEqual(decision_err.outcome, SelectionOutcome.SEARCH_ERROR)
        self.assertNotEqual(decision_err.outcome, SelectionOutcome.NO_SKILL_NEEDED)

        # allow_fts_fallback=True -> degraded_fts_only
        deg_res = idx_ok.search("postgres migration", use_embeddings=True, allow_fts_fallback=True)
        self.assertEqual(deg_res.status, "degraded_fts_only")
        self.assertEqual(deg_res.candidates[0].skill_id, "postgres-migrations")
        decision_deg = SelectionGate().select(deg_res)
        self.assertEqual(decision_deg.outcome, SelectionOutcome.SELECT)
        self.assertTrue(decision_deg.degraded_mode)


class TestLiveOllamaIntegration(unittest.TestCase):
    def test_live_ollama_bge_m3_cross_lingual_ru_to_en(self) -> None:
        client = OllamaEmbedClient(
            base_url="http://127.0.0.1:11434",
            model="bge-m3:latest",
            timeout_sec=5.0,
        )
        if not client.health_check():
            self.skipTest("Ollama not reachable at http://127.0.0.1:11434")

        try:
            probe = client.embed("health probe")
        except EmbeddingUnavailableError as exc:
            self.skipTest(f"Ollama bge-m3:latest unavailable: {exc}")

        self.assertEqual(len(probe.vectors), 1)
        self.assertGreater(probe.dim, 100)

        with tempfile.TemporaryDirectory(prefix="air_m3_live_") as td:
            tmp = Path(td)
            reg = SkillsRegistry(tmp / "reg")
            src = tmp / "src"

            s1 = _create_skill_dir(
                src,
                "sql-migration-guard",
                "Zero-downtime PostgreSQL schema migrations and lock timeout safety",
                "Validate ALTER TABLE statements, set lock_timeout, and avoid full table locks.",
                domain_tags=["database"],
            )
            s2 = _create_skill_dir(
                src,
                "k8s-pod-debug",
                "Troubleshoot CrashLoopBackOff and OOMKilled Kubernetes pods",
                "Inspect pod events, container logs, and resource limits in Kubernetes.",
                domain_tags=["devops"],
            )
            reg.import_skill(s1, activate=True)
            reg.import_skill(s2, activate=True)

            idx = SkillIndex(tmp / "idx.sqlite", embed_client=client)
            rep = idx.sync_from_registry(reg, use_embeddings=True)
            self.assertEqual(rep.embedding_status, "ok")
            self.assertEqual(rep.reembedded, 2)

            # Pure Russian query with zero overlapping EN keywords -> should retrieve sql-migration-guard via bge-m3!
            res = idx.search("безопасное изменение схемы базы данных без блокировок", use_embeddings=True)
            self.assertEqual(res.status, "ok")
            self.assertGreaterEqual(len(res.candidates), 1)
            self.assertEqual(res.candidates[0].skill_id, "sql-migration-guard")
            self.assertIsNotNone(res.candidates[0].dense_score)


class TestSelectionGateAndLoader(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="air_m3_gate_"))
        self.src = self.tmp / "src"
        self.reg = SkillsRegistry(self.tmp / "reg")
        self.idx = SkillIndex(self.tmp / "idx.sqlite", embed_client=MockEmbedClient())

        s_primary = _create_skill_dir(
            self.src,
            "postgres-migrations",
            "PostgreSQL schema migration safety",
            "## Mandatory Invariants\n- NEVER drop columns without expand-contract.\n- ALWAYS set lock_timeout.",
            domain_tags=["database"],
            dependencies=["sql-lint-helper"],
            references={
                "lock-timeout.md": "# Lock Timeout Rules\n" + ("Set lock_timeout = '2s'.\n" * 40),
                "backfill.md": "# Batch Backfill\n" + ("Backfill in 1000-row batches.\n" * 60),
                "unrelated-tuning.md": "# Vacuum Autotuning\n" + ("Adjust autovacuum_naptime.\n" * 80),
            },
        )
        s_dep = _create_skill_dir(
            self.src,
            "sql-lint-helper",
            "Lint SQL DDL statements",
            "Check DDL statements for unsafe locks.",
            domain_tags=["database"],
        )
        s_dup = _create_skill_dir(
            self.src,
            "postgres-migrations-alt",
            "Alternative PostgreSQL migration guide",
            "PostgreSQL schema migration safety with lock_timeout.",
            domain_tags=["database"],
            duplicate_of="postgres-migrations",
        )
        s_conflict = _create_skill_dir(
            self.src,
            "unsafe-fast-ddl",
            "Fast DDL without locks check",
            "Run ALTER TABLE directly without lock_timeout.",
            domain_tags=["database"],
            conflicts_with=["postgres-migrations"],
        )
        s_out_of_profile = _create_skill_dir(
            self.src,
            "css-grid-layout",
            "Responsive CSS Grid layouts",
            "Build responsive CSS Grid layouts for web dashboards.",
            domain_tags=["frontend"],
        )

        for sd in (s_primary, s_dep, s_dup, s_conflict, s_out_of_profile):
            self.reg.import_skill(sd, activate=True)
        self.reg.set_pin("postgres-migrations", True, reason="canonical")
        self.idx.sync_from_registry(self.reg, use_embeddings=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_budget_dependencies_conflicts_and_duplicates(self) -> None:
        res = self.idx.search("postgres migration lock_timeout", top_k=10, use_embeddings=True)
        decision = SelectionGate().select(res, registry=self.reg)

        self.assertEqual(decision.outcome, SelectionOutcome.SELECT)
        self.assertIsNotNone(decision.primary)
        self.assertEqual(decision.primary.skill_id, "postgres-migrations")
        self.assertLessEqual(len(decision.supporting), 2)
        sup_ids = [s.skill_id for s in decision.supporting]
        self.assertIn("sql-lint-helper", sup_ids)
        self.assertNotIn("unsafe-fast-ddl", sup_ids)
        self.assertTrue(
            any(d["skill_id"] == "postgres-migrations-alt" for d in decision.suppressed_duplicates)
        )

    def test_near_miss_negative_abstains(self) -> None:
        res = self.idx.search("how to bake sourdough bread at home", top_k=5, use_embeddings=True)
        decision = SelectionGate().select(res, registry=self.reg)
        self.assertEqual(decision.outcome, SelectionOutcome.NO_SKILL_NEEDED)
        self.assertIsNone(decision.primary)
        self.assertEqual(decision.selected, [])

    def test_policy_forbid_and_conflict_escalation(self) -> None:
        res = self.idx.search("postgres migration lock_timeout", top_k=10, use_embeddings=True)

        # Managed forbid blocks postgres-migrations
        forbid_rule = PolicyRule(
            rule_id="p-forbid-pg",
            scope=Scope.PROJECT,
            modality=PolicyModality.FORBID,
            target_pattern="postgres-migrations",
            reason="Frozen during release window",
            source_type=PolicySourceType.MANAGED,
        )
        dec_forbid = SelectionGate().select(res, policies=[forbid_rule], registry=self.reg)
        self.assertTrue(any(b["skill_id"] == "postgres-migrations" for b in dec_forbid.policy_blocks))
        if dec_forbid.primary is not None:
            self.assertNotEqual(dec_forbid.primary.skill_id, "postgres-migrations")

        # Managed require + forbid -> BLOCKED_RESOLUTION with instruction-conflict-resolution
        req_rule = PolicyRule(
            rule_id="p-req-pg",
            scope=Scope.PROJECT,
            modality=PolicyModality.REQUIRE,
            target_pattern="postgres-migrations",
            reason="Required for DB changes",
            source_type=PolicySourceType.MANAGED,
        )
        dec_conflict = SelectionGate().select(res, policies=[forbid_rule, req_rule], registry=self.reg)
        self.assertEqual(dec_conflict.outcome, SelectionOutcome.BLOCKED_RESOLUTION)
        self.assertEqual(dec_conflict.escalation_skill, "instruction-conflict-resolution")

        # Native forbid + managed require -> BLOCKED_NATIVE_CONFLICT
        native_forbid = PolicyRule(
            rule_id="p-native-forbid",
            scope=Scope.GLOBAL,
            modality=PolicyModality.FORBID,
            target_pattern="postgres-migrations",
            reason="Native guardrail",
            source_type=PolicySourceType.NATIVE,
        )
        dec_native = SelectionGate().select(res, policies=[native_forbid, req_rule], registry=self.reg)
        self.assertEqual(dec_native.outcome, SelectionOutcome.BLOCKED_NATIVE_CONFLICT)

    def test_out_of_profile_discovery_within_permissions(self) -> None:
        db_profile_open = AgentProfile(
            profile_id="db-agent",
            name="DB Agent",
            domain_tags=["database"],
            allowed_scopes=[Scope.GLOBAL, Scope.PROJECT],
            allow_out_of_profile=True,
        )
        res_open = self.idx.search("responsive css grid layout", profile=db_profile_open, use_embeddings=True)
        dec_open = SelectionGate().select(res_open, profile=db_profile_open, registry=self.reg)
        self.assertEqual(dec_open.outcome, SelectionOutcome.SELECT)
        self.assertEqual(dec_open.primary.skill_id, "css-grid-layout")

        db_profile_closed = AgentProfile(
            profile_id="db-agent-strict",
            name="Strict DB Agent",
            domain_tags=["database"],
            allowed_scopes=[Scope.GLOBAL, Scope.PROJECT],
            allow_out_of_profile=False,
        )
        res_closed = self.idx.search("responsive css grid layout", profile=db_profile_closed, use_embeddings=True)
        dec_closed = SelectionGate().select(res_closed, profile=db_profile_closed, registry=self.reg)
        self.assertEqual(dec_closed.outcome, SelectionOutcome.NO_SKILL_NEEDED)

    def test_selective_loader_reduces_chars_and_preserves_invariants(self) -> None:
        self.reg.add_overlay(
            "postgres-migrations",
            scope=Scope.PROJECT,
            extra_instructions="Project invariant: require DBA sign-off.",
        )
        loader = SelectiveLoader(self.reg)
        load_res = loader.load(
            selections=[("postgres-migrations", "1.0.0")],
            query="How to configure lock_timeout for ALTER TABLE?",
            max_ref_modules=1,
        )

        self.assertEqual(len(load_res.skills), 1)
        loaded = load_res.skills[0]
        # Full SKILL.md + overlay preserved
        self.assertIn("NEVER drop columns without expand-contract.", loaded.body)
        self.assertIn("Project invariant: require DBA sign-off.", loaded.body)
        # Only 1 relevant reference module loaded out of 3
        self.assertEqual(len(loaded.loaded_modules), 1)
        self.assertEqual(loaded.loaded_modules[0].relative_path, "references/lock-timeout.md")
        self.assertGreater(loaded.saved_chars, 0)
        self.assertGreater(loaded.reduction_pct, 50.0)

        # Trace events contain EXPOSED and LOADED with SHA-256 and no body leak
        stages = [e.stage for e in load_res.trace_events]
        self.assertEqual(stages, [TraceStage.EXPOSED, TraceStage.LOADED])
        for ev in load_res.trace_events:
            self.assertNotIn("NEVER drop columns", ev.detail)
            self.assertTrue(
                "exposed_sha256" in ev.metadata or "loaded_sha256" in ev.metadata
            )


if __name__ == "__main__":
    unittest.main()
