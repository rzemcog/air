"""Selective Module Loader: revision-pinned loading of SKILL.md + top relevant references/."""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass, field
from typing import Sequence

from .embeddings import EmbeddingUnavailableError, OllamaEmbedClient, cosine_similarity
from .indexer import SearchCandidate
from .models import Scope, SkillModule, SkillState, TraceEvent, TraceStage
from .registry import SkillsRegistry

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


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


@dataclass(frozen=True)
class LoadResult:
    """Aggregated result of SelectiveLoader.load() with char savings and SHA-256 trace events."""

    skills: list[LoadedSkill] = field(default_factory=list)
    total_loaded_chars: int = 0
    total_full_chars: int = 0
    saved_chars: int = 0
    reduction_pct: float = 0.0
    trace_events: list[TraceEvent] = field(default_factory=list)


class SelectiveLoader:
    """Loads full SKILL.md (with overlays) + only top-K relevant reference modules."""

    def __init__(
        self,
        registry: SkillsRegistry,
        embed_client: OllamaEmbedClient | None = None,
    ) -> None:
        self.registry = registry
        self.embed_client = embed_client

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
    ) -> LoadResult:
        """Load selected skills pinned by version, selecting only relevant references/ modules."""
        query_tokens = _tokenize(query)
        loaded_skills: list[LoadedSkill] = []
        trace_events: list[TraceEvent] = []
        total_loaded = 0
        total_full = 0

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
            if max_ref_modules > 0 and all_modules:
                scored = [
                    (idx, mod, _score_module(mod, query_tokens))
                    for idx, mod in enumerate(all_modules)
                ]
                positive = [item_s for item_s in scored if item_s[2][0] > 0]
                positive.sort(key=lambda x: (-x[2][0], -x[2][1], x[0]))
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

            body_chars = len(pkg.body)
            all_mod_chars = sum(len(m.text) for m in all_modules)
            loaded_mod_chars = sum(len(m.text) for m in selected_mods)

            full_chars = body_chars + all_mod_chars
            loaded_chars = body_chars + loaded_mod_chars
            saved_chars = max(0, full_chars - loaded_chars)
            reduction_pct = (saved_chars / full_chars * 100.0) if full_chars > 0 else 0.0

            payload_for_hash = pkg.body + "\n" + "\n".join(m.content_hash for m in selected_mods)
            loaded_sha256 = hashlib.sha256(payload_for_hash.encode("utf-8")).hexdigest()

            loaded_skills.append(
                LoadedSkill(
                    skill_id=pkg.skill_id,
                    version=pkg.version,
                    content_hash=pkg.content_hash,
                    name=pkg.name,
                    description=pkg.description,
                    body=pkg.body,
                    loaded_modules=selected_mods,
                    skipped_modules_count=len(all_modules) - len(selected_mods),
                    loaded_chars=loaded_chars,
                    full_skill_chars=full_chars,
                    saved_chars=saved_chars,
                    reduction_pct=reduction_pct,
                    loaded_sha256=loaded_sha256,
                    abstained_reason=abstained_reason,
                    module_scores=module_scores,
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
