"""Selective Module Loader: revision-pinned loading of SKILL.md + top relevant references/."""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Sequence

from .embeddings import EmbeddingUnavailableError, OllamaEmbedClient, cosine_similarity
from .indexer import ModuleCandidate, SearchCandidate
from .models import Scope, SkillModule, SkillState, TraceEvent, TraceStage
from .parser import extract_markdown_sections
from .registry import SkillsRegistry

if TYPE_CHECKING:
    from .indexer import SkillIndex

_RRF_K = 60
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_MANDATORY_LINE_RE = re.compile(
    r"(?:required|mandatory|always\s+load|must\s+(?:read|load)|обязательно)",
    re.IGNORECASE,
)
_REF_PATH_RE = re.compile(r"(references/[A-Za-z0-9_./-]+\.md)")


def _detect_mandatory_refs(body: str, explicit_refs: Sequence[str] = ()) -> set[str]:
    """Identify reference paths explicitly marked mandatory in SKILL.md or passed via mandatory_refs."""
    mandatory: set[str] = {str(r).strip().lstrip("./") for r in explicit_refs if str(r).strip()}
    for line in body.splitlines():
        if _MANDATORY_LINE_RE.search(line):
            for match in _REF_PATH_RE.finditer(line):
                mandatory.add(match.group(1))
    return mandatory


def _tokenize(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN_RE.findall(text) if len(t) >= 2}


def _score_module(module: SkillModule, query_tokens: set[str]) -> tuple[int, int]:
    """Score a SkillModule against query tokens (heading matches weighted higher than body)."""
    if not query_tokens:
        return (0, 0)
    heading_tokens = _tokenize(module.heading)
    path_tokens = _tokenize(module.relative_path)
    body_tokens = _tokenize(module.text)

    heading_hits = len(query_tokens & (heading_tokens | path_tokens))
    body_hits = len(query_tokens & body_tokens)
    score = heading_hits * 3 + body_hits
    return (score, heading_hits)


def _lookup_section_dense_score(
    heading: str,
    section_dense_scores: dict[str, float] | None,
) -> float | None:
    """Look up cosine similarity for a SKILL.md section heading from section_dense_scores."""
    if not section_dense_scores:
        return None
    raw = heading.strip()
    norm = raw.lower()
    for key in (
        f"SKILL.md#{raw}",
        f"SKILL.md#{norm}",
        f"skill.md#{norm}",
        raw,
        norm,
    ):
        if key in section_dense_scores:
            return float(section_dense_scores[key])
    return None


def _slice_monolithic_body(
    body: str,
    *,
    query: str,
    query_tokens: set[str],
    threshold_chars: int = 10000,
    body_budget_chars: int = 6000,
    empty_query_budget_chars: int = 6000,
    section_dense_scores: dict[str, float] | None = None,
    min_module_similarity: float = 0.45,
) -> tuple[str, list[str]]:
    """Slice a monolithic SKILL.md body into Preamble + relevant sections + TOC."""
    sections = extract_markdown_sections(body, rel_path="SKILL.md")
    all_headings = [s.heading for s in sections]
    if len(body) <= threshold_chars or len(sections) < 3:
        return body, all_headings

    selected_indices: list[int] = [0]
    current_chars = len(sections[0].text)

    if query.strip():
        lex_scored: list[tuple[int, int, int]] = []
        for idx in range(1, len(sections)):
            sc, heading_hits = _score_module(sections[idx], query_tokens)
            if sc > 0:
                lex_scored.append((sc, heading_hits, idx))
        lex_scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
        lex_rank_by_idx: dict[int, int] = {
            idx: rank for rank, (_, _, idx) in enumerate(lex_scored, start=1)
        }

        dense_scored: list[tuple[float, int]] = []
        if section_dense_scores:
            for idx in range(1, len(sections)):
                dense_s = _lookup_section_dense_score(sections[idx].heading, section_dense_scores)
                if dense_s is not None and dense_s > 0.0:
                    dense_scored.append((dense_s, idx))
        dense_scored.sort(key=lambda x: (-x[0], x[1]))
        dense_rank_by_idx: dict[int, int] = {
            idx: rank for rank, (_, idx) in enumerate(dense_scored, start=1)
        }
        dense_score_by_idx: dict[int, float] = {idx: sc for sc, idx in dense_scored}

        fused_sections: list[tuple[float, int]] = []
        for idx in range(1, len(sections)):
            lex_r = lex_rank_by_idx.get(idx)
            dense_r = dense_rank_by_idx.get(idx)
            dense_s = dense_score_by_idx.get(idx)

            rrf = 0.0
            if lex_r is not None:
                rrf += 1.0 / (_RRF_K + lex_r)
            if dense_r is not None:
                rrf += 1.0 / (_RRF_K + dense_r)
                if dense_s is not None and dense_s >= 0.50:
                    rrf += (dense_s - 0.50) * 0.15
                elif dense_s is not None and dense_s < min_module_similarity:
                    rrf *= 0.30

            if rrf > 0.0:
                fused_sections.append((rrf, idx))

        fused_sections.sort(key=lambda x: (-x[0], x[1]))
        for _, idx in fused_sections:
            sec_len = len(sections[idx].text)
            if current_chars + sec_len + 2 <= body_budget_chars:
                selected_indices.append(idx)
                current_chars += sec_len + 2

        if selected_indices == [0] and fused_sections:
            top_idx = fused_sections[0][1]
            top_len = len(sections[top_idx].text)
            if current_chars + top_len + 2 <= max(body_budget_chars, 8000):
                selected_indices.append(top_idx)
                current_chars += top_len + 2

        toc_header = "## Available Sections (omitted — pass query or full_body=true)"
    else:
        empty_budget = min(empty_query_budget_chars, body_budget_chars)
        for idx in range(1, len(sections)):
            sec_len = len(sections[idx].text)
            if current_chars + sec_len + 2 <= empty_budget:
                selected_indices.append(idx)
                current_chars += sec_len + 2
            else:
                break
        toc_header = "## Available Sections (pass query to load specific sections, or full_body=true)"

    selected_indices.sort()
    selected_set = set(selected_indices)
    parts = [sections[idx].text for idx in selected_indices]
    omitted = [sections[idx] for idx in range(len(sections)) if idx not in selected_set]
    if omitted:
        toc_lines = [toc_header]
        for sec in omitted:
            toc_lines.append(f"- {sec.heading} (~{len(sec.text)} chars)")
        parts.append("\n".join(toc_lines))

    return "\n\n".join(parts), all_headings


@dataclass(frozen=True)
class LoadedSkill:
    """A revision-pinned skill with full SKILL.md body and selectively loaded reference modules."""

    skill_id: str
    version: str
    content_hash: str
    name: str
    description: str
    body: str
    loaded_modules: list[SkillModule] = field(default_factory=list)
    skipped_modules_count: int = 0
    loaded_chars: int = 0
    full_skill_chars: int = 0
    saved_chars: int = 0
    reduction_pct: float = 0.0
    loaded_sha256: str = ""
    abstained_reason: str | None = None
    module_scores: dict[str, float] = field(default_factory=dict)
    section_headings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LoadResult:
    """Aggregated result of SelectiveLoader.load() with char savings and SHA-256 trace events."""

    skills: list[LoadedSkill] = field(default_factory=list)
    total_loaded_chars: int = 0
    total_full_chars: int = 0
    saved_chars: int = 0
    reduction_pct: float = 0.0
    trace_events: list[TraceEvent] = field(default_factory=list)
    already_loaded: bool = False


class SelectiveLoader:
    """Loads SKILL.md (sliced when monolithic, unless full_body=True) + top-K relevant reference modules."""

    def __init__(
        self,
        registry: SkillsRegistry,
        embed_client: OllamaEmbedClient | None = None,
        index: SkillIndex | None = None,
        hybrid_mode: bool = False,
        monolith_threshold_chars: int = 10000,
    ) -> None:
        self.registry = registry
        self.embed_client = embed_client
        self.index = index
        self.hybrid_mode = bool(hybrid_mode)
        self.monolith_threshold_chars = int(monolith_threshold_chars)

    def load(
        self,
        selections: Sequence[SearchCandidate | tuple[str, str | None] | str],
        query: str,
        max_ref_modules: int = 2,
        scope_chain: Sequence[Scope | str] = (Scope.GLOBAL, Scope.PROJECT, Scope.AGENT),
        active_only: bool = True,
        min_module_similarity: float = 0.45,
        project_id: str | None = None,
        profile_id: str | None = None,
        hybrid_mode: bool | None = None,
        mandatory_refs: Sequence[str] = (),
        full_body: bool = False,
        monolith_threshold_chars: int | None = None,
        body_budget_chars: int = 6000,
    ) -> LoadResult:
        """Load selected skills pinned by version, selecting only relevant references/ modules."""
        query_tokens = _tokenize(query)
        loaded_skills: list[LoadedSkill] = []
        trace_events: list[TraceEvent] = []
        total_loaded = 0
        total_full = 0
        cached_query_vec: list[float] | None = None
        embed_attempted = False

        for item in selections:
            if isinstance(item, SearchCandidate):
                skill_id = item.skill_id
                version: str | None = item.version
            elif isinstance(item, tuple):
                skill_id, version = item[0], item[1]
            else:
                skill_id, version = str(item), None

            pkg = self.registry.get_effective_skill(
                skill_id,
                scope_chain=scope_chain,
                version=version,
                active_only=active_only,
                project_id=project_id,
                profile_id=profile_id,
            )
            if active_only and pkg.state != SkillState.ACTIVE:
                raise ValueError(f"Skill {skill_id} is not ACTIVE (state={pkg.state.value})")

            all_modules = list(pkg.modules)
            module_scores: dict[str, float] = {}
            abstained_reason: str | None = None
            mandatory_paths = _detect_mandatory_refs(pkg.body, mandatory_refs)
            effective_threshold = (
                self.monolith_threshold_chars
                if monolith_threshold_chars is None
                else int(monolith_threshold_chars)
            )
            use_hybrid = (
                hybrid_mode
                if hybrid_mode is not None
                else (
                    self.hybrid_mode
                    or (self.index is not None and self.index.has_module_vectors(pkg.skill_id))
                )
            )

            need_ref_cands = max_ref_modules > 0 and bool(all_modules)
            need_body_cands = (not full_body) and len(pkg.body) > effective_threshold
            mod_cands: list[ModuleCandidate] = []
            if use_hybrid and self.index is not None and query.strip() and (need_ref_cands or need_body_cands):
                if self.embed_client is not None and not embed_attempted:
                    embed_attempted = True
                    try:
                        embed_res = self.embed_client.embed([query])
                        if embed_res.vectors:
                            cached_query_vec = embed_res.vectors[0]
                    except EmbeddingUnavailableError:
                        cached_query_vec = None

                body_sec_count = len(pkg.body_sections) if pkg.body_sections else 0
                mod_cands = self.index.search_modules(
                    query,
                    skill_id=pkg.skill_id,
                    top_k=max(len(all_modules) * 3, body_sec_count * 2, 50),
                    use_embeddings=(cached_query_vec is not None),
                    query_vector=cached_query_vec,
                )

            if need_ref_cands:
                scored = [
                    (idx, mod, _score_module(mod, query_tokens))
                    for idx, mod in enumerate(all_modules)
                ]
                positive = [item_s for item_s in scored if item_s[2][0] > 0]
                positive.sort(key=lambda x: (-x[2][0], -x[2][1], x[0]))

                if use_hybrid and self.index is not None and query.strip():
                    lex_rank_by_idx: dict[int, int] = {
                        idx: rank for rank, (idx, _, _) in enumerate(positive, start=1)
                    }
                    ref_cands = [mc for mc in mod_cands if mc.section_kind == "reference"]
                    cand_by_key: dict[tuple[str, str], ModuleCandidate] = {
                        (mc.rel_path, mc.content_hash): mc for mc in ref_cands
                    }
                    cand_by_path: dict[str, ModuleCandidate] = {}
                    for mc in ref_cands:
                        cand_by_path.setdefault(mc.rel_path, mc)

                    fused_list: list[tuple[float, int, SkillModule]] = []
                    for idx, mod in enumerate(all_modules):
                        lex_r = lex_rank_by_idx.get(idx)
                        mc = cand_by_key.get((mod.relative_path, mod.content_hash)) or cand_by_path.get(
                            mod.relative_path
                        )
                        dense_r = mc.dense_rank if mc is not None else None
                        dense_s = mc.dense_score if mc is not None else None

                        rrf = 0.0
                        if lex_r is not None:
                            rrf += 1.0 / (_RRF_K + lex_r)
                        if dense_r is not None:
                            rrf += 1.0 / (_RRF_K + dense_r)
                            if dense_s is not None and dense_s >= 0.50:
                                rrf += (dense_s - 0.50) * 0.15
                            elif dense_s is not None and dense_s < min_module_similarity:
                                rrf *= 0.30

                        if rrf > 0.0:
                            module_scores[mod.relative_path] = max(
                                module_scores.get(mod.relative_path, 0.0),
                                round(rrf, 6),
                            )
                            fused_list.append((rrf, idx, mod))

                    fused_list.sort(key=lambda x: (-x[0], x[1]))
                    selected_mods = [m for _, _, m in fused_list[:max_ref_modules]]
                else:
                    selected_mods = [m for _, m, _ in positive[:max_ref_modules]]
                    for _, mod, sc in positive:
                        module_scores[mod.relative_path] = float(sc[0])

                    # Cross-lingual fallback: embed query + module headings in 1 batched call
                    if not selected_mods and query.strip() and self.embed_client is not None:
                        try:
                            mod_labels = [
                                f"{m.heading} ({m.relative_path})" if m.heading else m.relative_path
                                for m in all_modules
                            ]
                            embed_res = self.embed_client.embed([query] + mod_labels)
                            if len(embed_res.vectors) == 1 + len(all_modules):
                                q_vec = embed_res.vectors[0]
                                sem_scored = [
                                    (cosine_similarity(q_vec, embed_res.vectors[idx + 1]), idx, mod)
                                    for idx, mod in enumerate(all_modules)
                                ]
                                module_scores = {
                                    mod.relative_path: round(score, 6)
                                    for score, _, mod in sem_scored
                                }
                                qualified = [
                                    (score, idx, mod)
                                    for score, idx, mod in sem_scored
                                    if score >= min_module_similarity
                                ]
                                qualified.sort(key=lambda x: (-x[0], x[1]))
                                if qualified:
                                    selected_mods = [m for _, _, m in qualified[:max_ref_modules]]
                                else:
                                    selected_mods = []
                                    abstained_reason = "below_module_similarity_threshold"
                        except EmbeddingUnavailableError:
                            selected_mods = []
            else:
                selected_mods = []

            # Always include mandatory reference modules without duplicating
            if mandatory_paths and all_modules:
                selected_keys = {(m.relative_path, m.content_hash) for m in selected_mods}
                mandatory_mods = [
                    m for m in all_modules
                    if m.relative_path in mandatory_paths
                    and (m.relative_path, m.content_hash) not in selected_keys
                ]
                if mandatory_mods:
                    selected_mods = mandatory_mods + selected_mods

            # Exposed trace (metadata/description only, no private body)
            exposed_fp = hashlib.sha256(
                f"{pkg.skill_id}@{pkg.version}:{pkg.content_hash}:{pkg.description}".encode("utf-8")
            ).hexdigest()
            exposed_metadata: dict[str, object] = {
                "content_hash": pkg.content_hash,
                "exposed_sha256": exposed_fp,
            }
            if module_scores:
                exposed_metadata["module_scores"] = dict(module_scores)
            if abstained_reason is not None:
                exposed_metadata["abstained_reason"] = abstained_reason
            trace_events.append(
                TraceEvent(
                    trace_id=uuid.uuid4().hex,
                    stage=TraceStage.EXPOSED,
                    skill_id=pkg.skill_id,
                    version=pkg.version,
                    detail=f"exposed_sha256={exposed_fp}",
                    metadata=exposed_metadata,
                )
            )

            section_dense_scores: dict[str, float] = {}
            if need_body_cands and mod_cands:
                for mc in mod_cands:
                    if (
                        mc.section_kind == "body_section"
                        and mc.rel_path == "SKILL.md"
                        and mc.dense_score is not None
                    ):
                        norm_key = f"SKILL.md#{mc.heading.strip().lower()}"
                        prev = section_dense_scores.get(norm_key)
                        if prev is None or float(mc.dense_score) > prev:
                            section_dense_scores[norm_key] = float(mc.dense_score)

            if full_body:
                effective_body = pkg.body
                section_headings = [
                    s.heading for s in extract_markdown_sections(pkg.body, rel_path="SKILL.md")
                ]
            else:
                effective_body, section_headings = _slice_monolithic_body(
                    pkg.body,
                    query=query,
                    query_tokens=query_tokens,
                    threshold_chars=effective_threshold,
                    body_budget_chars=body_budget_chars,
                    section_dense_scores=section_dense_scores or None,
                    min_module_similarity=min_module_similarity,
                )

            full_body_chars = len(pkg.body)
            loaded_body_chars = len(effective_body)
            all_mod_chars = sum(len(m.text) for m in all_modules)
            loaded_mod_chars = sum(len(m.text) for m in selected_mods)

            full_chars = full_body_chars + all_mod_chars
            loaded_chars = loaded_body_chars + loaded_mod_chars
            saved_chars = max(0, full_chars - loaded_chars)
            reduction_pct = (saved_chars / full_chars * 100.0) if full_chars > 0 else 0.0

            payload_for_hash = effective_body + "\n" + "\n".join(m.content_hash for m in selected_mods)
            loaded_sha256 = hashlib.sha256(payload_for_hash.encode("utf-8")).hexdigest()

            loaded_skills.append(
                LoadedSkill(
                    skill_id=pkg.skill_id,
                    version=pkg.version,
                    content_hash=pkg.content_hash,
                    name=pkg.name,
                    description=pkg.description,
                    body=effective_body,
                    loaded_modules=selected_mods,
                    skipped_modules_count=len(all_modules) - len(selected_mods),
                    loaded_chars=loaded_chars,
                    full_skill_chars=full_chars,
                    saved_chars=saved_chars,
                    reduction_pct=reduction_pct,
                    loaded_sha256=loaded_sha256,
                    abstained_reason=abstained_reason,
                    module_scores=module_scores,
                    section_headings=section_headings,
                )
            )
            total_loaded += loaded_chars
            total_full += full_chars

            trace_events.append(
                TraceEvent(
                    trace_id=uuid.uuid4().hex,
                    stage=TraceStage.LOADED,
                    skill_id=pkg.skill_id,
                    version=pkg.version,
                    detail=(
                        f"loaded_sha256={loaded_sha256} "
                        f"modules={len(selected_mods)}/{len(all_modules)} "
                        f"chars={loaded_chars}/{full_chars}"
                    ),
                    metadata={
                        "content_hash": pkg.content_hash,
                        "loaded_sha256": loaded_sha256,
                        "loaded_modules": [m.relative_path + "#" + m.heading for m in selected_mods],
                        "loaded_chars": loaded_chars,
                        "full_skill_chars": full_chars,
                        "saved_chars": saved_chars,
                    },
                )
            )

        total_saved = max(0, total_full - total_loaded)
        total_reduction = (total_saved / total_full * 100.0) if total_full > 0 else 0.0
        return LoadResult(
            skills=loaded_skills,
            total_loaded_chars=total_loaded,
            total_full_chars=total_full,
            saved_chars=total_saved,
            reduction_pct=total_reduction,
            trace_events=trace_events,
        )
