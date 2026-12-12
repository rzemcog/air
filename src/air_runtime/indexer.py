"""Hybrid Full-Body Indexer (SQLite FTS5 + Dense Vectors + RRF Router)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .embeddings import (
    EmbeddingUnavailableError,
    OllamaEmbedClient,
    cosine_similarity,
    pack_vector,
    unpack_vector,
)
from .models import AgentProfile, Scope, SkillPackage, SkillState, utc_now_iso
from .registry import SkillsRegistry

_RRF_K = 60
_EXACT_MATCH_BOOST = 0.5
_PROFILE_PRIOR_BOOST = 0.005
_DOLLAR_SKILL_RE = re.compile(r"\$([A-Za-z0-9_.-]+)")
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _extract_domain_tags(pkg: SkillPackage) -> list[str]:
    fm = pkg.provenance.get("frontmatter", {}) if isinstance(pkg.provenance, dict) else {}
    raw_tags: list[str] = []
    for key in ("domain_tags", "tags", "domains", "category"):
        val = fm.get(key)
        if isinstance(val, list):
            raw_tags.extend(str(v).strip() for v in val if str(v).strip())
        elif isinstance(val, str) and val.strip():
            raw_tags.extend(p.strip() for p in val.split(",") if p.strip())
    nested = fm.get("metadata")
    if isinstance(nested, dict):
        for key in ("domain_tags", "tags", "domains", "category"):
            val = nested.get(key)
            if isinstance(val, list):
                raw_tags.extend(str(v).strip() for v in val if str(v).strip())
            elif isinstance(val, str) and val.strip():
                raw_tags.extend(p.strip() for p in val.split(",") if p.strip())
    seen: set[str] = set()
    out: list[str] = []
    for tag in raw_tags:
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            out.append(tag)
    return out


_STOPWORDS = frozenset(
    {
        # English function words
        "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
        "of", "on", "in", "to", "for", "with", "by", "from", "at", "as",
        "or", "and", "not", "no", "what", "which", "who", "whom", "how",
        "when", "where", "why", "this", "that", "these", "those", "it", "its",
        "do", "does", "did", "can", "could", "would", "should", "will", "into",
        "about", "between", "two", "three", "explain", "difference", "write",
        # Russian function words
        "и", "в", "во", "на", "по", "с", "со", "к", "ко", "от", "до", "из",
        "за", "для", "при", "без", "над", "под", "про", "о", "об", "не", "ни",
        "но", "а", "или", "ли", "же", "бы", "что", "как", "где", "когда",
        "почему", "зачем", "кто", "это", "то", "все", "всё", "так", "уже",
        "ещё", "еще", "нужны", "нужен", "нужна", "нужно", "сделай", "сделать",
        "напиши", "объясни", "посчитай", "нового",
    }
)


def _escape_fts5_query(query: str) -> str:
    """Convert arbitrary RU/EN user query into a safe FTS5 MATCH expression."""
    cleaned = _DOLLAR_SKILL_RE.sub(r"\1", query)
    tokens = _TOKEN_RE.findall(cleaned)
    if not tokens:
        return ""
    content_tokens = [t for t in tokens if t.lower() not in _STOPWORDS]
    effective_tokens = content_tokens if content_tokens else tokens
    terms: list[str] = []
    seen: set[str] = set()
    for tok in effective_tokens:
        low = tok.lower()
        if low in seen:
            continue
        seen.add(low)
        escaped = tok.replace('"', '""')
        if len(tok) >= 4:
            terms.append(f'"{escaped}"*')
        else:
            terms.append(f'"{escaped}"')
    return " OR ".join(terms)


def _build_embed_text(pkg: SkillPackage, ref_headings: str) -> str:
    parts = [
        pkg.name,
        pkg.description,
        " ".join(pkg.aliases_ru_en),
        ref_headings,
        pkg.body[:4000],
    ]
    return "\n".join(p for p in parts if p)


@dataclass(frozen=True)
class SyncReport:
    """Summary of an incremental registry-to-index synchronization."""

    indexed: int
    updated: int
    removed: int
    reembedded: int
    embedding_status: str  # "ok" | "degraded_fts_only" | "error"
    embedding_model: str | None
    index_revision: int
    error_detail: str | None = None


@dataclass(frozen=True)
class SearchCandidate:
    """Ranked skill candidate returned by SkillIndex.search()."""

    skill_id: str
    version: str
    name: str
    description: str
    state: SkillState
    score: float
    lexical_rank: int | None = None
    lexical_score: float | None = None
    dense_rank: int | None = None
    dense_score: float | None = None
    exact_match: bool = False
    profile_boost: float = 0.0
    domain_tags: list[str] = field(default_factory=list)
    matched_via: list[str] = field(default_factory=list)
    content_hash: str = ""


@dataclass(frozen=True)
class SearchResult:
    """Structured search outcome with explicit health/degradation status."""

    status: str  # "ok" | "degraded_fts_only" | "error"
    candidates: list[SearchCandidate]
    error_detail: str | None
    index_revision: int
    embedding_model: str | None
    latency_ms: float


class SkillIndex:
    """Embedded SQLite FTS5 + Dense Vector skill index with RRF fusion."""

    def __init__(
        self,
        db_path: Path | str,
        embed_client: OllamaEmbedClient | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.embed_client = embed_client
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS skill_docs (
                    skill_id TEXT PRIMARY KEY,
                    version TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    aliases TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    ref_headings TEXT NOT NULL DEFAULT '',
                    domain_tags TEXT NOT NULL DEFAULT '[]',
                    state TEXT NOT NULL,
                    indexed_at TEXT NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS skill_fts USING fts5(
                    skill_id UNINDEXED,
                    name,
                    aliases,
                    description,
                    body,
                    ref_headings,
                    tokenize='unicode61 remove_diacritics 2'
                );

                CREATE TABLE IF NOT EXISTS skill_vectors (
                    skill_id TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    embedding_model TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    vector_blob BLOB NOT NULL
                );

                CREATE TABLE IF NOT EXISTS index_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO index_meta (key, value) VALUES ('index_revision', '0')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO index_meta (key, value) VALUES ('embedding_model', '')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO index_meta (key, value) VALUES ('embedding_status', 'degraded_fts_only')"
            )

    def _get_meta(self, conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO index_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def sync_from_registry(
        self,
        registry: SkillsRegistry,
        use_embeddings: bool = True,
    ) -> SyncReport:
        """Incrementally sync active/stale/staged skills from SkillsRegistry.

        - Removes archived or overlay-disabled skills from the index.
        - Re-indexes only added or changed skills.
        - Automatically detects embedding_model changes and re-embeds all active skills.
        """
        indexed = 0
        updated = 0
        removed = 0
        reembedded = 0
        embedding_status = "degraded_fts_only"
        error_detail: str | None = None

        all_packages = registry.list_skills(include_archived=True)
        active_packages: dict[str, tuple[SkillPackage, str, str, list[str]]] = {}

        for pkg in all_packages:
            effective = registry.get_effective_skill(
                pkg.skill_id,
                scope_chain=(Scope.GLOBAL, Scope.PROJECT, Scope.AGENT),
                active_only=False,
                project_id=None,
                profile_id=None,
            )
            overlay_disabled = bool(effective.provenance.get("overlay_disabled", False))
            if effective.state not in (SkillState.ACTIVE, SkillState.STALE) or overlay_disabled:
                continue
            aliases_str = " | ".join(effective.aliases_ru_en)
            ref_headings = " | ".join(m.heading for m in effective.modules if m.heading)
            domain_tags = _extract_domain_tags(effective)
            active_packages[effective.skill_id] = (
                effective,
                aliases_str,
                ref_headings,
                domain_tags,
            )

        with self._connect() as conn:
            existing_rows = {
                r["skill_id"]: r
                for r in conn.execute("SELECT * FROM skill_docs").fetchall()
            }
            existing_ids = set(existing_rows.keys())
            target_ids = set(active_packages.keys())

            # Remove archived / disabled / deleted skills
            to_remove = sorted(existing_ids - target_ids)
            for sid in to_remove:
                conn.execute("DELETE FROM skill_docs WHERE skill_id = ?", (sid,))
                conn.execute("DELETE FROM skill_fts WHERE skill_id = ?", (sid,))
                conn.execute("DELETE FROM skill_vectors WHERE skill_id = ?", (sid,))
                removed += 1

            now = utc_now_iso()
            for sid, (effective, aliases_str, ref_headings, domain_tags) in active_packages.items():
                tags_json = json.dumps(domain_tags, ensure_ascii=False)
                prev = existing_rows.get(sid)
                if prev is None:
                    conn.execute(
                        """
                        INSERT INTO skill_docs (
                            skill_id, version, content_hash, name, description,
                            aliases, body, ref_headings, domain_tags, state, indexed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid,
                            effective.version,
                            effective.content_hash,
                            effective.name,
                            effective.description,
                            aliases_str,
                            effective.body,
                            ref_headings,
                            tags_json,
                            effective.state.value,
                            now,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO skill_fts (
                            skill_id, name, aliases, description, body, ref_headings
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid,
                            effective.name,
                            aliases_str,
                            effective.description,
                            effective.body,
                            ref_headings,
                        ),
                    )
                    indexed += 1
                else:
                    changed = (
                        prev["version"] != effective.version
                        or prev["content_hash"] != effective.content_hash
                        or prev["aliases"] != aliases_str
                        or prev["body"] != effective.body
                        or prev["ref_headings"] != ref_headings
                        or prev["domain_tags"] != tags_json
                        or prev["state"] != effective.state.value
                    )
                    if changed:
                        conn.execute(
                            """
                            UPDATE skill_docs
                            SET version = ?, content_hash = ?, name = ?, description = ?,
                                aliases = ?, body = ?, ref_headings = ?, domain_tags = ?,
                                state = ?, indexed_at = ?
                            WHERE skill_id = ?
                            """,
                            (
                                effective.version,
                                effective.content_hash,
                                effective.name,
                                effective.description,
                                aliases_str,
                                effective.body,
                                ref_headings,
                                tags_json,
                                effective.state.value,
                                now,
                                sid,
                            ),
                        )
                        conn.execute("DELETE FROM skill_fts WHERE skill_id = ?", (sid,))
                        conn.execute(
                            """
                            INSERT INTO skill_fts (
                                skill_id, name, aliases, description, body, ref_headings
                            ) VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                sid,
                                effective.name,
                                aliases_str,
                                effective.description,
                                effective.body,
                                ref_headings,
                            ),
                        )
                        updated += 1

            current_rev = int(self._get_meta(conn, "index_revision", "0") or "0")
            if indexed or updated or removed:
                current_rev += 1
                self._set_meta(conn, "index_revision", str(current_rev))

            stored_model = self._get_meta(conn, "embedding_model", "")
            target_model = self.embed_client.model if self.embed_client is not None else ""

            if use_embeddings and self.embed_client is not None:
                model_changed = bool(stored_model != target_model)
                if model_changed:
                    conn.execute("DELETE FROM skill_vectors")

                vec_rows = {
                    r["skill_id"]: r
                    for r in conn.execute(
                        "SELECT skill_id, content_hash, embedding_model FROM skill_vectors"
                    ).fetchall()
                }
                need_embed: list[tuple[str, str, str]] = []
                for sid, (effective, _, ref_headings, _) in active_packages.items():
                    embed_text = _build_embed_text(effective, ref_headings)
                    embed_hash = hashlib.sha256(embed_text.encode("utf-8")).hexdigest()
                    vrow = vec_rows.get(sid)
                    if (
                        vrow is None
                        or vrow["content_hash"] != embed_hash
                        or vrow["embedding_model"] != target_model
                    ):
                        need_embed.append((sid, embed_hash, embed_text))

                if not need_embed:
                    embedding_status = "ok"
                    self._set_meta(conn, "embedding_model", target_model)
                else:
                    # Clear stale vectors before re-embedding so failed re-embeds never serve stale embeddings
                    for sid, _, _ in need_embed:
                        conn.execute("DELETE FROM skill_vectors WHERE skill_id = ?", (sid,))
                    try:
                        actual_model = target_model
                        batch_size = 25
                        for start in range(0, len(need_embed), batch_size):
                            batch = need_embed[start : start + batch_size]
                            texts = [item[2] for item in batch]
                            embed_res = self.embed_client.embed(texts)
                            for (sid, ehash, _), vec in zip(batch, embed_res.vectors):
                                conn.execute(
                                    """
                                    INSERT INTO skill_vectors (
                                        skill_id, content_hash, embedding_model, dim, vector_blob
                                    ) VALUES (?, ?, ?, ?, ?)
                                    ON CONFLICT(skill_id) DO UPDATE SET
                                        content_hash = excluded.content_hash,
                                        embedding_model = excluded.embedding_model,
                                        dim = excluded.dim,
                                        vector_blob = excluded.vector_blob
                                    """,
                                    (sid, ehash, actual_model, len(vec), pack_vector(vec)),
                                )
                                reembedded += 1
                        self._set_meta(conn, "embedding_model", actual_model)
                        embedding_status = "ok"
                    except EmbeddingUnavailableError as exc:
                        embedding_status = "degraded_fts_only"
                        error_detail = str(exc)
            else:
                embedding_status = "degraded_fts_only"

            self._set_meta(conn, "embedding_status", embedding_status)
            final_rev = int(self._get_meta(conn, "index_revision", "0") or "0")
            final_model = self._get_meta(conn, "embedding_model", "") or None

        return SyncReport(
            indexed=indexed,
            updated=updated,
            removed=removed,
            reembedded=reembedded,
            embedding_status=embedding_status,
            embedding_model=final_model,
            index_revision=final_rev,
            error_detail=error_detail,
        )

    def _find_explicit_matches(
        self,
        query: str,
        docs_by_id: dict[str, sqlite3.Row],
    ) -> set[str]:
        """Detect explicit $skill_id or exact skill_id/name mentions in query."""
        explicit: set[str] = set()
        q_lower = query.lower()
        dollar_tokens = {m.lower() for m in _DOLLAR_SKILL_RE.findall(query)}

        for sid, row in docs_by_id.items():
            sid_low = sid.lower()
            name_low = str(row["name"]).lower()
            if sid_low in dollar_tokens or name_low in dollar_tokens:
                explicit.add(sid)
                continue
            if sid_low and re.search(rf"(?<!\w){re.escape(sid_low)}(?!\w)", q_lower):
                explicit.add(sid)
                continue
            if name_low and re.search(rf"(?<!\w){re.escape(name_low)}(?!\w)", q_lower):
                explicit.add(sid)
        return explicit

    def search(
        self,
        query: str,
        top_k: int = 10,
        profile: AgentProfile | None = None,
        use_embeddings: bool = True,
        allow_fts_fallback: bool = True,
    ) -> SearchResult:
        """Hybrid search combining exact-name boost, FTS5 BM25, dense cosine, and profile prior via RRF."""
        t0 = time.perf_counter()
        status = "ok"
        error_detail: str | None = None
        index_revision = 0
        embedding_model: str | None = None

        try:
            with self._connect() as conn:
                index_revision = int(self._get_meta(conn, "index_revision", "0") or "0")
                stored_model = self._get_meta(conn, "embedding_model", "")
                embedding_model = stored_model or (
                    self.embed_client.model if self.embed_client is not None else None
                )

                doc_rows = conn.execute("SELECT * FROM skill_docs").fetchall()
                docs_by_id = {str(r["skill_id"]): r for r in doc_rows}
                if not docs_by_id:
                    latency = (time.perf_counter() - t0) * 1000.0
                    return SearchResult(
                        status="ok",
                        candidates=[],
                        error_detail=None,
                        index_revision=index_revision,
                        embedding_model=embedding_model,
                        latency_ms=latency,
                    )

                explicit_ids = self._find_explicit_matches(query, docs_by_id)

                # Lexical FTS5 BM25
                lexical_ranks: dict[str, tuple[int, float]] = {}
                fts_expr = _escape_fts5_query(query)
                if fts_expr:
                    fts_rows = conn.execute(
                        """
                        SELECT skill_id, bm25(skill_fts, 4.0, 3.0, 2.0, 1.0, 1.5) AS bm25_score
                        FROM skill_fts
                        WHERE skill_fts MATCH ?
                        ORDER BY bm25_score ASC
                        LIMIT ?
                        """,
                        (fts_expr, max(top_k * 5, 50)),
                    ).fetchall()
                    rank_idx = 0
                    for r in fts_rows:
                        sid = str(r["skill_id"])
                        doc = docs_by_id.get(sid)
                        if doc is None:
                            continue
                        if doc["state"] == SkillState.STALE.value and sid not in explicit_ids:
                            continue
                        rank_idx += 1
                        lexical_ranks[sid] = (rank_idx, float(-r["bm25_score"]))

                # Dense cosine similarity
                dense_ranks: dict[str, tuple[int, float]] = {}
                if use_embeddings and self.embed_client is not None:
                    try:
                        q_embed = self.embed_client.embed([query])
                        q_vec = q_embed.vectors[0]
                        target_model = self.embed_client.model
                        vec_rows = conn.execute(
                            """
                            SELECT skill_id, embedding_model, vector_blob
                            FROM skill_vectors
                            WHERE embedding_model = ?
                            """,
                            (target_model,),
                        ).fetchall()
                        scored_dense: list[tuple[str, float]] = []
                        for vr in vec_rows:
                            sid = str(vr["skill_id"])
                            doc = docs_by_id.get(sid)
                            if doc is None:
                                continue
                            if doc["state"] == SkillState.STALE.value and sid not in explicit_ids:
                                continue
                            doc_vec = unpack_vector(vr["vector_blob"])
                            sim = cosine_similarity(q_vec, doc_vec)
                            scored_dense.append((sid, sim))
                        scored_dense.sort(key=lambda item: item[1], reverse=True)
                        for idx, (sid, sim) in enumerate(scored_dense, start=1):
                            dense_ranks[sid] = (idx, sim)
                        if not scored_dense:
                            status = "degraded_fts_only"
                            error_detail = "No dense vectors available for target embedding model"
                    except EmbeddingUnavailableError as exc:
                        if not allow_fts_fallback:
                            latency = (time.perf_counter() - t0) * 1000.0
                            return SearchResult(
                                status="error",
                                candidates=[],
                                error_detail=str(exc),
                                index_revision=index_revision,
                                embedding_model=embedding_model,
                                latency_ms=latency,
                            )
                        status = "degraded_fts_only"
                        error_detail = str(exc)
                elif use_embeddings and self.embed_client is None:
                    if not allow_fts_fallback:
                        latency = (time.perf_counter() - t0) * 1000.0
                        return SearchResult(
                            status="error",
                            candidates=[],
                            error_detail="Embedding client is not configured",
                            index_revision=index_revision,
                            embedding_model=None,
                            latency_ms=latency,
                        )
                    status = "degraded_fts_only"
                else:
                    status = "degraded_fts_only"

        except (sqlite3.DatabaseError, OSError, ValueError) as exc:
            latency = (time.perf_counter() - t0) * 1000.0
            return SearchResult(
                status="error",
                candidates=[],
                error_detail=f"Index database error: {exc}",
                index_revision=index_revision,
                embedding_model=embedding_model,
                latency_ms=latency,
            )

        # Combine candidates via RRF
        candidate_ids = set(lexical_ranks.keys()) | set(dense_ranks.keys()) | explicit_ids
        profile_tags = {t.lower() for t in profile.domain_tags} if profile else set()

        candidates: list[SearchCandidate] = []
        for sid in candidate_ids:
            doc = docs_by_id.get(sid)
            if doc is None:
                continue
            domain_tags: list[str] = json.loads(doc["domain_tags"])
            skill_tags_lower = {t.lower() for t in domain_tags}
            is_exact = sid in explicit_ids

            if (
                profile is not None
                and not profile.allow_out_of_profile
                and profile_tags
                and skill_tags_lower
                and not (profile_tags & skill_tags_lower)
                and not is_exact
            ):
                continue

            rrf_score = 0.0
            matched_via: list[str] = []

            lex_info = lexical_ranks.get(sid)
            if lex_info is not None:
                rrf_score += 1.0 / (_RRF_K + lex_info[0])
                matched_via.append("lexical")

            dense_info = dense_ranks.get(sid)
            if dense_info is not None:
                rrf_score += 1.0 / (_RRF_K + dense_info[0])
                if dense_info[1] >= 0.50:
                    rrf_score += (dense_info[1] - 0.50) * 0.15
                elif dense_info[1] < 0.45 and not is_exact:
                    # Penalize low-dense lexical-only noise so strong dense matches are not buried
                    rrf_score *= 0.30
                matched_via.append("dense")

            if is_exact:
                rrf_score += _EXACT_MATCH_BOOST
                matched_via.append("exact")

            profile_boost = 0.0
            if profile_tags and (profile_tags & skill_tags_lower):
                profile_boost = _PROFILE_PRIOR_BOOST
                rrf_score += profile_boost
                matched_via.append("profile")

            candidates.append(
                SearchCandidate(
                    skill_id=sid,
                    version=str(doc["version"]),
                    name=str(doc["name"]),
                    description=str(doc["description"]),
                    state=SkillState(str(doc["state"])),
                    score=rrf_score,
                    lexical_rank=lex_info[0] if lex_info else None,
                    lexical_score=lex_info[1] if lex_info else None,
                    dense_rank=dense_info[0] if dense_info else None,
                    dense_score=dense_info[1] if dense_info else None,
                    exact_match=is_exact,
                    profile_boost=profile_boost,
                    domain_tags=domain_tags,
                    matched_via=matched_via,
                    content_hash=str(doc["content_hash"]),
                )
            )

        candidates.sort(key=lambda c: (-c.score, c.skill_id))
        latency = (time.perf_counter() - t0) * 1000.0
        return SearchResult(
            status=status,
            candidates=candidates[:top_k],
            error_detail=error_detail,
            index_revision=index_revision,
            embedding_model=embedding_model,
            latency_ms=latency,
        )
