"""Tests for Track B Wave 2: 2-level index, Hybrid SelectiveLoader, and Deterministic Enricher."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from air_runtime import (
    AIRCore,
    ApplicationAuthority,
    EmbedResult,
    SelectiveLoader,
    SkillIndex,
    SkillsRegistry,
    TrustTier,
    VerificationStatus,
    enrich_skill_deterministic,
    extract_markdown_sections,
    normalize_vector,
    parse_skill_dir,
)


class _MockSemanticEmbedClient:
    """Deterministic orthogonal-basis mock embedder for testing dense/hybrid retrieval."""

    def __init__(self, model: str = "mock-bge-m3", max_batch_seen: list[int] | None = None) -> None:
        self.model = model
        self.max_batch_seen = max_batch_seen if max_batch_seen is not None else []

    @staticmethod
    def _vec_for_text(text: str) -> list[float]:
        low = text.lower()
        # Dim 0: monolithic tail secret procedure ("quasar telemetry calibration")
        # Dim 1: reference-only deep guide ("bathyscaphe ballast purge")
        # Dim 2: generic skill header / filler ("widgets" / "boilerplate")
        # Dim 3: irrelevant decoy module ("legacy csv")
        v0 = 1.0 if ("quasar" in low or "telemetry" in low or "calibration" in low or "квазар" in low) else 0.0
        v1 = 1.0 if ("bathyscaphe" in low or "ballast" in low or "батискаф" in low) else 0.0
        v2 = 1.0 if ("widget" in low or "boilerplate" in low or "summary" in low) else 0.0
        v3 = 1.0 if ("legacy" in low or "csv" in low) else 0.0
        if v0 == 0.0 and v1 == 0.0 and v2 == 0.0 and v3 == 0.0:
            v2 = 0.2
        return [v0, v1, v2, v3]

    def embed(self, texts: list[str]) -> EmbedResult:
        self.max_batch_seen.append(len(texts))
        vecs = [normalize_vector(self._vec_for_text(t)) for t in texts]
        return EmbedResult(
            vectors=vecs,
            model_id=self.model,
            dim=4,
        )


def _write_skill(
    root: Path,
    name: str,
    description: str,
    body: str,
    refs: dict[str, str] | None = None,
) -> Path:
    sdir = root / name
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    if refs:
        rdir = sdir / "references"
        rdir.mkdir(parents=True, exist_ok=True)
        for rel, content in refs.items():
            (rdir / rel).write_text(content, encoding="utf-8")
    return sdir


class TestTwoLevelAndEnrichment(unittest.TestCase):
    def test_extract_markdown_sections_preserves_preamble_and_ignores_fences(self) -> None:
        text = (
            "Always verify invariants before acting.\n\n"
            "# Overview\n"
            "Intro paragraph.\n"
            "```markdown\n"
            "## Not A Real Heading\n"
            "```\n"
            "## Deep Procedure\n"
            "Actual steps here.\n"
            "### Edge Cases\n"
            "Handle nulls.\n"
        )
        sections = extract_markdown_sections(text, "SKILL.md")
        self.assertEqual(len(sections), 4)
        self.assertEqual(sections[0].heading, "Preamble")
        self.assertEqual(sections[0].relative_path, "SKILL.md")
        self.assertIn("invariants", sections[0].text)
        self.assertEqual([s.heading for s in sections[1:]], ["Overview", "Deep Procedure", "Edge Cases"])
        self.assertIn("## Not A Real Heading", sections[1].text)

    def test_monolithic_tail_section_discovered_by_two_level_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            filler = ("Standard widget boilerplate and routine configuration notes. " * 110).strip()
            self.assertGreater(len(filler), 5500)

            mono_body = (
                "Preamble invariants for widget assembly.\n\n"
                "# Widget Assembly\n"
                f"{filler}\n\n"
                "## Quasar Telemetry Calibration\n"
                "Run quasar telemetry calibration using phase-locked harmonic probes.\n"
            )
            mono_dir = _write_skill(
                skills_root,
                "monolithic-widgets",
                "General widget assembly and boilerplate configuration",
                mono_body,
            )
            other_dir = _write_skill(
                skills_root,
                "csv-helper",
                "Legacy CSV formatting helper",
                "# Legacy CSV\nFormat legacy CSV tables.\n",
            )

            reg = SkillsRegistry(tmp_path / "air_ws")
            reg.import_skill(mono_dir, activate=True)
            reg.import_skill(other_dir, activate=True)

            embedder = _MockSemanticEmbedClient()
            idx = SkillIndex(tmp_path / "air_ws" / "index.sqlite", embed_client=embedder)
            report = idx.sync_from_registry(reg, use_embeddings=True, index_modules=True, embed_modules=True)
            self.assertEqual(report.embedding_status, "ok")

            # Cross-lingual semantic query targeting the tail section (>5500 chars)
            # Arm A truncates SKILL.md at 4000 chars, so skill-level dense vector misses "quasar"
            arm_a = idx.search("калибровка квазар", top_k=5, enable_module_retrieval=False)
            arm_a_ids = [c.skill_id for c in arm_a.candidates]
            self.assertNotIn("monolithic-widgets", arm_a_ids[:1])

            # Arm B/C with 2-level module retrieval surfaces monolithic-widgets via its tail section!
            arm_b = idx.search("калибровка квазар", top_k=5, enable_module_retrieval=True)
            self.assertTrue(arm_b.candidates)
            top = arm_b.candidates[0]
            self.assertEqual(top.skill_id, "monolithic-widgets")
            self.assertIn("module", top.matched_via)
            self.assertTrue(any(m.heading == "Quasar Telemetry Calibration" for m in top.matched_modules))

    def test_reference_only_discovery_via_global_module_retrieval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            marine_dir = _write_skill(
                skills_root,
                "marine-ops",
                "General marine vessel checklists",
                "# Marine Ops\nStandard deck operations.\n",
                refs={
                    "deep-guide.md": "# Bathyscaphe Ballast Purge\nExecute bathyscaphe ballast purge at 4000m.\n"
                },
            )
            decoy_dir = _write_skill(
                skills_root,
                "generic-notes",
                "General notes and summaries",
                "# Summary\nWrite summary notes.\n",
            )

            reg = SkillsRegistry(tmp_path / "air_ws")
            reg.import_skill(marine_dir, activate=True)
            reg.import_skill(decoy_dir, activate=True)

            embedder = _MockSemanticEmbedClient()
            idx = SkillIndex(tmp_path / "air_ws" / "index.sqlite", embed_client=embedder)
            idx.sync_from_registry(reg, use_embeddings=True, index_modules=True, embed_modules=True)

            # Query only matches references/deep-guide.md semantically ("батискаф")
            res = idx.search("батискаф", top_k=5, enable_module_retrieval=True)
            self.assertTrue(res.candidates)
            self.assertEqual(res.candidates[0].skill_id, "marine-ops")
            self.assertTrue(
                any(m.rel_path == "references/deep-guide.md" for m in res.candidates[0].matched_modules)
            )

    def test_hybrid_selective_loader_rrf_beats_weak_lexical_and_keeps_mandatory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            sdir = _write_skill(
                skills_root,
                "deep-sea",
                "Deep sea engineering",
                (
                    "Required: always load references/mandatory-safety.md before operations.\n\n"
                    "# Overview\nDeep sea systems.\n"
                ),
                refs={
                    "legacy-csv.md": "# Legacy Export\nExport report data to legacy CSV format.\n",
                    "bathyscaphe-purge.md": "# Bathyscaphe Ballast Purge\nBathyscaphe ballast purge sequence.\n",
                    "mandatory-safety.md": "# Safety Invariants\nCheck hull pressure seals.\n",
                },
            )

            reg = SkillsRegistry(tmp_path / "air_ws")
            reg.import_skill(sdir, activate=True)

            embedder = _MockSemanticEmbedClient()
            idx = SkillIndex(tmp_path / "air_ws" / "index.sqlite", embed_client=embedder)
            idx.sync_from_registry(reg, use_embeddings=True, index_modules=True, embed_modules=True)

            loader = SelectiveLoader(reg, embed_client=embedder, index=idx)
            # Query has weak 1-token lexical overlap ("report") with legacy-csv.md,
            # while bathyscaphe-purge.md is strongly matched by precomputed dense vectors ("батискаф").
            result = loader.load(
                ["deep-sea"],
                query="батискаф report",
                max_ref_modules=1,
            )
            loaded = result.skills[0]
            loaded_paths = [m.relative_path for m in loaded.loaded_modules]
            self.assertIn("references/bathyscaphe-purge.md", loaded_paths)
            self.assertIn("references/mandatory-safety.md", loaded_paths)
            self.assertNotIn("references/legacy-csv.md", loaded_paths)

    def test_enrich_skill_deterministic_four_tier_provenance_and_immutability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sdir = _write_skill(
                tmp_path,
                "media-pipeline",
                "Transcode media and inspect browser output",
                (
                    "# Media Pipeline\n"
                    "See [codec guide](references/codecs.md) and scripts/transcode.py.\n\n"
                    "## Execution\n"
                    "Run `ffmpeg` and `playwright` with `git` status checks.\n\n"
                    "## Exclusions\n"
                    "Do NOT use when editing static SQLite schemas.\n"
                    "Не использовать для простых текстовых правок.\n"
                ),
                refs={
                    "codecs.md": "# Codec Matrix\nUse docker for isolated ffmpeg builds.\n"
                },
            )
            skill_md_path = sdir / "SKILL.md"
            before_bytes = skill_md_path.read_bytes()
            before_hash = hashlib.sha256(before_bytes).hexdigest()

            pkg = parse_skill_dir(sdir)
            enriched = enrich_skill_deterministic(pkg)

            # Upstream SKILL.md must never be mutated
            after_bytes = skill_md_path.read_bytes()
            self.assertEqual(hashlib.sha256(after_bytes).hexdigest(), before_hash)

            self.assertIn("Media Pipeline", enriched.heading_aliases)
            self.assertIn("Codec Matrix", enriched.heading_aliases)
            self.assertIn("references/codecs.md", enriched.reference_links)
            self.assertIn("scripts/transcode.py", enriched.reference_links)
            self.assertEqual(set(enriched.tool_hints), {"ffmpeg", "playwright", "git", "docker"})
            self.assertEqual(enriched.section_count, 4)
            self.assertEqual(len(enriched.negative_cues), 2)

            by_field = {r.field_name: r for r in enriched.records}
            self.assertEqual(by_field["heading_aliases"].trust_tier, TrustTier.DETERMINISTIC)
            self.assertEqual(by_field["heading_aliases"].verification_status, VerificationStatus.UNVERIFIED)
            self.assertEqual(by_field["reference_links"].trust_tier, TrustTier.DETERMINISTIC)
            self.assertEqual(by_field["tool_hints"].trust_tier, TrustTier.DETERMINISTIC)
            self.assertEqual(by_field["tool_hints"].application_authority, ApplicationAuthority.RANKING_HINT)

            # Negative cues must be inferred candidates, never hard gates
            neg_rec = by_field["exclusions"]
            self.assertEqual(neg_rec.trust_tier, TrustTier.INFERRED)
            self.assertEqual(neg_rec.verification_status, VerificationStatus.CANDIDATE)
            self.assertEqual(neg_rec.application_authority, ApplicationAuthority.RANKING_HINT)
            self.assertFalse(neg_rec.can_block_delivery)
            self.assertTrue(neg_rec.source_spans)
            self.assertTrue(neg_rec.source_skill_hash.startswith("sha256:"))

    def test_module_vector_batching_and_stale_cleanup_and_core_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            sections_body = "\n\n".join(f"# Section {i}\nBody {i}" for i in range(40))
            sdir = _write_skill(skills_root, "many-sections", "40 sections skill", sections_body)

            batch_sizes: list[int] = []
            embedder = _MockSemanticEmbedClient(model="model-v1", max_batch_seen=batch_sizes)
            reg = SkillsRegistry(tmp_path / "ws")
            reg.import_skill(sdir, activate=True)

            idx = SkillIndex(tmp_path / "ws" / "index.sqlite", embed_client=embedder)
            idx.sync_from_registry(reg, use_embeddings=True, index_modules=True, embed_modules=True)
            # Chunking of 32 must be respected for module embeddings
            self.assertTrue(any(b == 32 for b in batch_sizes))
            self.assertTrue(idx.has_module_vectors("many-sections"))

            # Model change clears stale vectors
            idx.embed_client = _MockSemanticEmbedClient(model="model-v2")
            idx.sync_from_registry(reg, use_embeddings=True, index_modules=True, embed_modules=True)
            with idx._connect() as conn:
                models = {
                    r["embedding_model"]
                    for r in conn.execute("SELECT DISTINCT embedding_model FROM module_vectors").fetchall()
                }
            self.assertEqual(models, {"model-v2"})

            # AIRCore wires index into SelectiveLoader
            core = AIRCore(tmp_path / "core_ws", use_embeddings=False)
            self.assertIs(core.loader.index, core.index)

    def test_import_skill_persists_enriched_metadata_across_registry_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            sdir = _write_skill(
                skills_root,
                "persisted-enrich",
                "Video transcoding skill",
                (
                    "# Overview\n"
                    "Use ffmpeg for transcoding. See [codecs](references/codecs.md).\n"
                    "## Troubleshooting\n"
                    "Do not use for audio-only podcasts.\n"
                ),
                refs={"codecs.md": "# Codecs\nH264 and VP9 notes.\n"},
            )
            ws = tmp_path / "air_ws"
            reg1 = SkillsRegistry(ws)
            reg1.import_skill(sdir, activate=True)

            # Reopen SkillsRegistry from disk to verify persistence in registry.sqlite
            reg2 = SkillsRegistry(ws)
            persisted = reg2.get_enriched_metadata("persisted-enrich")
            self.assertIsNotNone(persisted)
            assert persisted is not None
            self.assertEqual(persisted["skill_id"], "persisted-enrich")
            self.assertIn("ffmpeg", persisted["tool_hints"])
            self.assertIn("references/codecs.md", persisted["reference_links"])
            self.assertIn("Overview", persisted["heading_aliases"])
            self.assertEqual(len(persisted["negative_cues"]), 1)
            self.assertTrue(persisted["source_skill_hash"].startswith("sha256:"))


if __name__ == "__main__":
    unittest.main()
